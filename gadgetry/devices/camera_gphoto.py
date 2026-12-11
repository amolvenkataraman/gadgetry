"""Cameras (PTP) and phones/GoPros in file-transfer mode (MTP) through the gphoto2 command line: the macOS backend,
and an alternative on Windows (with a gphoto2 build) and Linux (instead of gvfs).

macOS has no built-in MTP, and Apple's ImageCaptureCore framework would need pyobjc. libgphoto2 speaks both PTP and
MTP (its ptp2 driver), and the gphoto2 command is free from Homebrew (`brew install gphoto2`). Google discontinued
its Android File Transfer app for the Mac in 2024; OpenMTP is a free, open-source app for browsing a phone, while this
backend is what Gadgetry imports through.

macOS gotcha: the system's ptpcamerad (Photos / Image Capture) claims a camera or phone the moment it is plugged in,
and gphoto2 then fails with "Could not claim the USB device" (-53). The status and error texts explain the fix
(quit Photos/Image Capture, Image Capture's "Connecting this device opens: No application", `killall ptpcamerad`);
Gadgetry never kills it itself. On Linux gvfs holds the device the same way while it is mounted; on Windows
libgphoto2 needs the WinUSB driver (Zadig), which takes the device away from Explorer, so WPD stays the default there.

Commands used (http://www.gphoto.org/doc/manual/ref-gphoto2-cli.html), always in the C locale and with the
settings options before the actions:
  --auto-detect                                         models and ports
  --port P --summary                                    maker, model, serial (MTP devices: vendor extension 0x6)
  --port P --storage-info                               storages: basedir, label, access, capacity, free (KB)
  --port P --quiet --no-recurse --folder F --list-folders     top folders of a storage
  --port P --recurse --folder F --list-files --parsable        FILENAME='...' FILESIZE= FILETYPE= FILEMTIME= lines
  --port P --filename OUT --force-overwrite --quiet --get-file /path    one file ('%' in OUT doubled: it's a pattern)
  --port P --delete-file /path                          one file (gphoto2 takes a name with a dot as a path)
Speed: every command opens the camera again, about a second over USB, so listing costs a handful of commands and
each copied file one command plus the transfer.
"""
from __future__ import annotations

import os
import re
import sys
import urllib.parse
from pathlib import Path

from . import camera
from .camera import HELP, KIND_HELP, MAX_DEPTH, MEDIA_DIRS, PORT_RE, Cancelled, CameraDevice, CmdRunner
from ..common import BadInput, Ctx
from ..sources import MediaItem

# First word of the maker/model -> USB vendor id, only to tell cameras from phones (gphoto2 doesn't show the id).
NAME_VENDOR = {"canon": "04a9", "nikon": "04b0", "fuji": "04cb", "fujifilm": "04cb", "olympus": "07b4",
               "panasonic": "04da", "pentax": "0a17", "ricoh": "05ca", "leica": "1a98", "sigma": "1003",
               "kodak": "040a", "casio": "07cf", "dji": "2ca3", "gopro": "2672", "google": "18d1", "samsung": "04e8",
               "xiaomi": "2717", "oneplus": "2a70", "motorola": "22b8", "lg": "1004", "htc": "0bb4", "lenovo": "17ef",
               "zte": "19d2", "asus": "0b05", "apple": "05ac", "fairphone": "2ae5", "huawei": "12d1", "sony": "054c"}
PARSABLE_RE = re.compile(r"^FILENAME='(.*)'(?: PERMS=(\S*))?(?: FILESIZE=(\d+))?(?: IMGWIDTH=\d+)?(?: IMGHEIGHT=\d+)?"
                         r"(?: FILETYPE=(\S+))?(?: FILEMTIME=(-?\d+))?\s*$")
VERBOSE_RE = re.compile(r"^#\d+\s+(\S.*?)\s+(?:([r-][d-])\s+)?(\d+) KB\b(?:.*?\s(\S+/\S+))?(?:\s+(\d{9,}))?\s*$")
FOLDER_HDR_RE = re.compile(r"^There (?:is|are) (?:no|\d+) files? in folder '(.*)'")


def vendor_guess(*names: str) -> str:
    for n in names:
        w = (n or "").strip().split()
        first = re.sub(r"[^a-z]", "", w[0].lower()) if w else ""
        if first in NAME_VENDOR:
            if first == "sony" and camera.PHONE_RE.search(" ".join(names)):
                return "0fce"                          # Sony Mobile
            return NAME_VENDOR[first]
    return ""


# ---- output parsers (pure; the tests feed them recorded output) ------------------------------------------------------
def parse_storage_info(text: str) -> list[dict]:
    """[{label, description, basedir, access, readonly, size, free}] from --storage-info (sizes in bytes)."""
    out, cur = [], None
    for ln in text.splitlines():
        ln = ln.strip()
        if re.match(r"^\[Storage \d+\]$", ln):
            cur = {"label": "", "description": "", "basedir": "", "access": None, "size": None, "free": None}
            out.append(cur)
            continue
        if cur is None or "=" not in ln:
            continue
        k, v = ln.split("=", 1)
        if k in ("label", "description", "basedir"):
            cur[k] = v
        elif k == "access":
            m = re.match(r"(\d+)", v)
            cur["access"] = int(m[1]) if m else None
        elif k in ("totalcapacity", "free"):
            m = re.match(r"(\d+)\s*KB", v)
            cur["size" if k == "totalcapacity" else "free"] = int(m[1]) * 1024 if m else None
    for s in out:
        s["readonly"] = s["access"] == 1               # 0 read-write, 1 read-only, 2 read-only with delete
    return out


def parse_folders(text: str) -> list[str]:
    """Folder paths from `--quiet --list-folders` ("/store_00010001/DCIM" per line)."""
    return [ln.strip() for ln in text.splitlines() if ln.strip().startswith("/")]


def parse_list_files(text: str) -> list[dict]:
    """[{path, perms, size, type, mtime}] from `--list-files --parsable`, or (older gphoto2 without --parsable) from
    the verbose listing, where sizes are rounded KB and so reported as -1."""
    out = []
    for ln in text.splitlines():
        m = PARSABLE_RE.match(ln.rstrip("\r"))
        if m:
            out.append({"path": m[1], "perms": m[2] or "", "size": int(m[3]) if m[3] else -1, "type": m[4] or "",
                        "mtime": int(m[5]) if m[5] else None})
    if out or "FILENAME=" in text:
        return out
    folder = ""
    for ln in text.splitlines():
        h = FOLDER_HDR_RE.match(ln)
        if h:
            folder = h[1].rstrip("/")
            continue
        m = VERBOSE_RE.match(ln.rstrip("\r"))
        if m:
            out.append({"path": f"{folder}/{m[1]}", "perms": m[2] or "", "size": -1, "type": m[4] or "",
                        "mtime": int(m[5]) if m[5] else None})
    return out


# ---- the command -----------------------------------------------------------------------------------------------------
class GPhotoCLI:
    """gphoto2 through an injectable runner (camera.CmdRunner by default; tests pass a fake)."""

    def __init__(self, exe: str = "", runner=None, timeout: float = 60):
        self.exe = exe or camera.gphoto2_bin()
        if not self.exe:
            raise BadInput(f"The gphoto2 command isn't installed: {camera.gphoto2_install_hint()}.")
        self.runner, self.timeout = runner or CmdRunner(), timeout

    def run(self, *args: str, port: str = "", timeout: float | None = None, cancel=None) -> str:
        if port and not PORT_RE.match(port):
            raise BadInput(f"invalid camera port: {port!r}")
        argv = [self.exe, *(["--port", port] if port else []), *args]
        rc, out, err = self.runner.run(argv, timeout=timeout or self.timeout, cancel=cancel,
                                       env={**os.environ, "LC_ALL": "C", "LANG": "C"})
        if rc != 0 or "*** Error" in err or "*** Error" in out:
            both = err + out
            msg = next((ln.strip(" *") for ln in both.splitlines() if "Error (" in ln), "") or both.strip()[-300:]
            raise BadInput(f"gphoto2: {msg}" + (f"\n{h}" if (h := explain_gp(both)) else ""))
        return out


def explain_gp(text: str, action: str = "") -> str:
    hint = camera.explain(text, action)
    if hint == HELP["busy_app"]:
        if sys.platform == "darwin":
            hint += " " + camera.PTPCAMERAD
        elif sys.platform.startswith("linux"):
            hint += " (gvfs holds a camera while it is mounted: eject it in the file manager first.)"
    return hint


# ---- discovery -------------------------------------------------------------------------------------------------------
def device_from(row: dict, summary: dict | None, err: str = "") -> CameraDevice:
    s = summary or {}
    model = s.get("model") or row["model"]
    text = s.get("text") or ""
    mtp = bool(re.search(r"\bMTP\b", row["model"]) or re.search(r"Vendor Extension ID:\s*0x0*6\b", text)
               or "microsoft.com" in text.lower())
    maker = (s.get("manufacturer") or "").strip()
    if not s.get("model"):
        name = row["model"]
    elif not maker or model.lower().startswith(maker.lower().split()[0]):
        name = model
    else:
        name = f"{maker.split()[0]} {model}"
    vid = vendor_guess(s.get("manufacturer") or "", model, row["model"])
    kind = camera.classify(("mtp://" if mtp else "gphoto2://") + name, name, (), vid)
    serial = (s.get("serial") or "").strip()
    host = serial or f"{row['model']}@{row['port']}"
    help_ = KIND_HELP.get(kind, "")
    if err:
        help_ = (help_ + " " if help_ else "") + err
    return CameraDevice(uri=f"gphoto2cli://{urllib.parse.quote(host, safe='')}/", label=name, kind=kind,
                        protocol="mtp" if mtp else "ptp", manufacturer=s.get("manufacturer") or "", model=model,
                        serial=serial, help=help_, backend="gphoto2", port=row["port"])


def list_devices(runner=None, exe: str = "", summary: bool = True) -> list[CameraDevice]:
    """`--auto-detect`, then `--summary` per device for its serial (best effort: a busy device is still listed,
    with the reason in its help text)."""
    cli = GPhotoCLI(exe, runner)
    out = []
    for row in camera.parse_autodetect(cli.run("--auto-detect")):
        if not PORT_RE.match(row["port"]):
            continue
        s, err = None, ""
        if summary:
            try:
                s = camera.parse_summary(cli.run("--summary", port=row["port"], timeout=30))
            except BadInput as e:
                err = str(e)
        out.append(device_from(row, s, err))
    return out


def source_for(dev: CameraDevice, ctx: Ctx | None = None, **kw) -> "GPhotoSource":
    return GPhotoSource(dev, ctx, **kw)


# ---- the MediaSource -------------------------------------------------------------------------------------------------
class GPhotoSource:
    """sources.MediaSource over gphoto2. Item ids are camera paths ("/store_00010001/DCIM/100CANON/IMG_0001.JPG");
    folder is the path below the storage, storage the store_XXXXXXXX folder (as gvfs names it)."""

    def __init__(self, dev: CameraDevice, ctx: Ctx | None = None, runner=None, exe: str = "",
                 include_other: bool = False, max_depth: int = MAX_DEPTH, cli: GPhotoCLI | None = None):
        self.dev, self.port = dev, dev.port or dev.usb_port
        self.id, self.label = dev.id, dev.label
        self.kind = dev.kind if dev.kind in ("camera", "phone", "gopro") else "camera"
        self.ctx = ctx or Ctx(log=lambda m: None)
        self.cli = cli or GPhotoCLI(exe, runner)
        self.include_other, self.max_depth = include_other, max_depth
        self._storages: list[dict] | None = None
        self._no_delete = False

    def _run(self, *args, **kw) -> str:
        return self.cli.run(*args, port=self.port, cancel=self.ctx.cancelled, **kw)

    def storages(self) -> list[dict]:
        if self._storages is None:
            try:
                self._storages = parse_storage_info(self._run("--storage-info"))
            except BadInput as e:
                if "not supported" not in str(e).lower():
                    raise
                self._storages = []
        return self._storages

    def _roots(self) -> list[tuple[str, str]]:
        """[(storage name, base folder)]: each storage's basedir, or "/" when the camera has no storage info."""
        bases = [s["basedir"] for s in self.storages() if s.get("basedir")] or ["/"]
        return [(b.strip("/").split("/")[-1] if b != "/" else "", b) for b in bases]

    def list_media(self):
        for sname, base in self._roots():
            try:
                folders = parse_folders(self._run("--quiet", "--no-recurse", "--folder", base, "--list-folders"))
            except BadInput as e:
                self.ctx.log(f"  skipped {sname or base}: {e}")
                continue
            media = [f for f in folders if f.rstrip("/").rsplit("/", 1)[-1].upper() in MEDIA_DIRS]
            if not media and base != "/" and sname.upper() in MEDIA_DIRS:
                media = [base]
            for top in sorted(media):
                if self.ctx.cancelled():
                    return
                try:
                    rows = parse_list_files(self._run("--recurse", "--folder", top, "--list-files", "--parsable",
                                                      timeout=1800))
                except BadInput as e:
                    self.ctx.log(f"  skipped {top}: {e}")
                    continue
                prefix = base.rstrip("/") + "/" if base != "/" else "/"
                for r in sorted(rows, key=lambda r: r["path"]):
                    it = self._item(r, sname, prefix)
                    if it is not None:
                        yield it

    def _item(self, r: dict, storage: str, prefix: str) -> MediaItem | None:
        path = r["path"]
        if not path.startswith(prefix):
            return None
        rel_parts = path[len(prefix):].split("/")
        name, folder_parts = rel_parts[-1], rel_parts[:-1]
        if not name or not folder_parts or any(p.startswith(".") for p in rel_parts):
            return None
        if len(folder_parts) > self.max_depth:
            return None
        k = camera.kind_of(name, r.get("type") or "")
        if k == "other" and not self.include_other:
            return None
        folder = "/".join(folder_parts)
        perms = r.get("perms") or ""
        mtime = float(r["mtime"]) if r.get("mtime") else None
        return MediaItem(id=path, name=name, size=r.get("size", -1), mtime=mtime,
                         kind=k, folder=folder, group=f"{folder}/{camera.stem_of(name).upper()}",
                         extra={"storage": storage, "content_type": r.get("type") or "",
                                "can_delete": ("d" in perms) if perms else None, "path": path})

    def fetch(self, item: MediaItem, dest: Path, progress=None) -> None:
        """One `--get-file` into dest.part, size check, rename. gphoto2 reports no progress: progress() gets the
        total at the end. Raises Cancelled when ctx is (the command is killed)."""
        dest = Path(dest)
        part = dest.with_name(dest.name + ".part")
        if self.ctx.cancelled():
            raise Cancelled(f"Couldn't copy {item.name}: cancelled")
        timeout = 120 + max(item.size, 0) / 2_000_000              # 2 MB/s worst case
        try:
            self._run("--filename", str(part).replace("%", "%%"), "--force-overwrite", "--quiet", "--get-file",
                      item.id, timeout=timeout)
            if not part.is_file():
                raise BadInput(f"Couldn't copy {item.name} from {self.label}: gphoto2 wrote no file\n{HELP['gone']}")
            got = part.stat().st_size
            if item.size >= 0 and got != item.size:
                raise BadInput(f"Couldn't copy {item.name}: got {got} of {item.size} bytes (the camera stopped "
                               f"sending?)\n{HELP['asleep']}")
            if item.mtime:
                os.utime(part, (item.mtime, item.mtime))
            os.replace(part, dest)
            if progress:
                progress(got)
        finally:
            if part.exists():
                part.unlink()

    def can_delete(self) -> bool:
        if self._no_delete:
            return False
        try:
            st = self.storages()
        except BadInput:
            return False
        return not (st and all(s["readonly"] for s in st))

    def delete(self, item: MediaItem) -> None:
        if self.ctx.dry_run:
            self.ctx.log(f"  [dry-run] delete {item.folder}/{item.name} from {self.label}")
            return
        if item.extra.get("can_delete") is False:
            raise BadInput(f"{self.label} won't delete {item.name}: it is protected on the camera.\n"
                           f"{HELP['no_delete']}")
        if "." not in item.id.rsplit("/", 1)[-1]:
            raise BadInput(f"Couldn't delete {item.name}: gphoto2 can only delete files whose name has an extension")
        try:
            self._run("--delete-file", item.id)
        except BadInput as e:
            hint = explain_gp(str(e), "delete")
            if hint in (HELP["no_delete"], HELP["read_only"]):
                self._no_delete = True                # stop offering deletes for the rest of this session
            raise BadInput(f"Couldn't delete {item.name} from {self.label}: {e}"
                           + (f"\n{hint}" if hint and hint not in str(e) else ""))
        self.ctx.log(f"  deleted {item.folder}/{item.name} from {self.label}")

    def info(self) -> dict:
        out = {"label": self.label, "id": self.id, "storages": []}
        for s in self.storages():
            out["storages"].append({"name": s["label"] or s["basedir"].strip("/"), "uri": s["basedir"],
                                    "free": s["free"], "size": s["size"], "readonly": s["readonly"], "fs_type": ""})
        return out
