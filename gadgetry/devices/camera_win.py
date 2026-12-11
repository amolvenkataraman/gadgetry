"""Windows: PTP cameras and MTP phones/GoPros through Windows Portable Devices (WPD), driven by PowerShell and the
Windows shell (Shell.Application), with nothing to install.

Why the shell and not the WPD COM API. The WPD API (PortableDeviceApi) is COM without IDispatch, so scripts can't
call it; from PowerShell it needs either an interop assembly made by tlbimp (Windows SDK, not on a normal PC) or
C# compiled at run time by Add-Type with hand-written [ComImport] declarations of a dozen interfaces (exact vtable
order, PROPVARIANT marshalling). Add-Type works with the C# compiler that ships with .NET Framework, but it is slow on
first use, it's blocked in PowerShell's Constrained Language Mode and by some anti-virus/AppLocker set-ups, and a
wrong declaration crashes rather than errors. The shell route uses the same WPD stack Explorer uses (what users
see in "This PC" is what we read), through documented, scriptable objects: Shell.Application.Namespace(17)
(ssfDRIVES, "This PC"), Folder.Items(), FolderItem.ExtendedProperty(), Folder.CopyHere() and
FolderItem.InvokeVerb(). Its costs: CopyHere is asynchronous with no completion signal, and delete is best effort.
  https://learn.microsoft.com/windows/win32/api/shldisp/ne-shldisp-shellspecialfolderconstants
  https://learn.microsoft.com/windows/win32/shell/folder-copyhere
  https://learn.microsoft.com/windows/win32/shell/shellfolderitem-extendedproperty
  https://learn.microsoft.com/archive/blogs/dimeby8/c-and-the-wpd-api   (WPD has no IDispatch; .NET needs interop)

How it runs. Three PowerShell scripts, kept here as constants and passed with -EncodedCommand (UTF-16LE base64, so
there is no command-line quoting at all). Data never goes into the script text as code: parameters travel as base64
of UTF-8 JSON (base64 has no quote characters), and every answer comes back as one marker line with base64 of UTF-8
JSON, so names in any script or with quotes survive both ways.
  ENUM_PS    one call: portable USB devices in This PC, their storages, and the parent USB instance id (for the serial)
  LIST_PS    one call per listing: every photo/video under DCIM, Pictures, ... of every storage, as JSON
  SERVER_PS  one long-running process per import (session()): copy and delete requests over stdin, one line each.
             A copy is CopyHere into an empty staging folder, then polling until the file has the expected size, has
             stopped growing and can be opened exclusively (CopyHere gives no completion signal).

Speed. PowerShell starts in about a second. Listing goes through the shell item by item: expect a few hundred files a
second, so a phone with 10,000 photos takes a minute or so. Copies run at Explorer's MTP speed (typically 10-40 MB/s
over USB 3) plus a fraction of a second per file for the shell's copy set-up and the completion polling. The copy
never spawns a process per file: the server stays up for the whole import.

Delete-after is best effort: InvokeVerb("delete") works on many phones and some cameras, Windows may ask for
confirmation in its own dialog, and many cameras refuse. A delete counts only when the file is gone afterwards; a
refusal turns deleting off for the rest of the session. media.py only asks after the copy was verified and the user
confirmed (confirm_delete).

The serial. A device that reports a USB serial number appears as \\\\?\\usb#vid_04a9&pid_32b4#<serial>#{guid}; a
composite device (most Android phones: MTP plus adb or other interfaces) appears as
\\\\?\\usb#vid_04e8&pid_6860&mi_00#6&2b4f8a2c&0&0000#{guid}, whose instance part is made up by Windows. Its serial is in
the parent device's instance id (USB\\VID_04E8&PID_6860\\<serial>), read with Get-PnpDeviceProperty
DEVPKEY_Device_Parent or, failing that, from the registry (the parent's ParentIdPrefix). The serial is what adb calls
the phone, so the GUI can hide the files-only entry of a phone that is also on adb.
"""
from __future__ import annotations

import base64
import json
import os
import queue
import re
import secrets
import shutil
import sys
import threading
import time
import urllib.parse
import weakref
from contextlib import contextmanager
from pathlib import Path

from . import camera
from .camera import HELP, KIND_HELP, MAX_DEPTH, MEDIA_DIRS, Cancelled, CameraDevice, CmdRunner
from ..common import BadInput, Ctx
from ..sources import MediaItem

MARK = "@@GADGETRY@@"
STAGE_DIR = ".wpd-staging"           # inside the folder fetch() writes to (media.py's .import-tmp, removed after a run)
COPY_FLAGS = 4 | 16 | 512 | 1024     # CopyHere vOptions: no progress dialog, yes to all, no mkdir prompt, no error UI
MAX_CMDLINE = 32000                  # Windows command lines stop at 32767 characters

# \\?\usb#vid_04e8&pid_6860&mi_00#6&2b4f8a2c&0&0000#{6ac27878-a6fa-4155-ba85-f98f491d4f33}
DEVPATH_RE = re.compile(r"\\\\\?\\usb#vid_([0-9a-f]{4})&pid_([0-9a-f]{4})([^#]*)#([^#]*)#", re.I)

# HRESULT_FROM_WIN32 codes PowerShell shows in COM/IO errors -> camera.HELP keys
HRESULTS = {"80070005": "phone", "80070015": "asleep", "8007001f": "asleep", "80070079": "asleep",
            "80070020": "busy_app", "80070070": "dest_full", "8007048f": "gone", "80070490": "gone"}


def powershell_exe() -> str:
    """Windows PowerShell 5.1 (part of Windows 10/11), else PowerShell 7; $GADGETRY_POWERSHELL overrides."""
    if os.environ.get("GADGETRY_POWERSHELL"):
        return os.environ["GADGETRY_POWERSHELL"]
    exe = shutil.which("powershell.exe") or shutil.which("powershell")
    if not exe and sys.platform == "win32":
        p = Path(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
        exe = str(p) if p.is_file() else ""
    return exe or shutil.which("pwsh") or ""


# ---- encoding: nothing a device or user supplies is ever spliced into PowerShell code -------------------------
def b64json(obj) -> str:
    """base64 of UTF-8 JSON: ASCII only, no quotes, safe inside a PowerShell single-quoted string or a stdin line."""
    return base64.b64encode(json.dumps(obj, ensure_ascii=False).encode("utf-8")).decode("ascii")


def unb64json(s: str):
    return json.loads(base64.b64decode(s.strip()).decode("utf-8"))


def build_script(body: str, params=None) -> str:
    """PS_COMMON + `$P = <params>` + body. Params go in as one base64 literal and are decoded inside PowerShell."""
    return PS_COMMON + f"$P = FromB64 '{b64json(params if params is not None else {})}'\n" + body


def encode_command(script: str) -> str:
    """powershell -EncodedCommand wants base64 of the UTF-16LE script text."""
    return base64.b64encode(script.encode("utf-16-le")).decode("ascii")


def ps_argv(script: str, exe: str = "") -> list[str]:
    argv = [exe or powershell_exe() or "powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive",
            "-ExecutionPolicy", "Bypass", "-Sta", "-EncodedCommand", encode_command(script)]
    if sum(len(a) + 3 for a in argv) > MAX_CMDLINE:
        raise BadInput("internal error: PowerShell script too long for one command line")
    return argv


def parse_answers(text: str) -> list:
    """Every marker line of a PowerShell answer, decoded; other output (warnings, banners) is ignored."""
    out = []
    for ln in text.splitlines():
        i = ln.find(MARK)
        if i >= 0:
            try:
                out.append(unb64json(ln[i + len(MARK):]))
            except ValueError:
                continue
    return out


def explain_win(msg: str, action: str = "") -> str:
    low = (msg or "").lower()
    if low.startswith("nodelete") or (action == "delete" and "not supported" in low):
        return HELP["no_delete"]
    if low.startswith("gone"):
        return HELP["gone"]
    if low.startswith("timeout"):
        return HELP["asleep"]
    m = re.search(r"0x(8007[0-9a-f]{4})", low)
    if m and m[1] in HRESULTS:
        return HELP[HRESULTS[m[1]]]
    return camera.explain(msg, action)


def _err(what: str, msg: str, action: str = "") -> BadInput:
    hint = explain_win(msg, action)
    msg = re.sub(r"^(GONE|TIMEOUT|NODELETE): ", "", msg or "unknown error")
    return BadInput(f"{what}: {msg}" + (f"\n{hint}" if hint else ""))


def run_ps(script: str, runner=None, timeout: float = 120, cancel=None, exe: str = "") -> dict:
    """One-shot script -> its last answer (a dict)."""
    rc, out, err = (runner or CmdRunner()).run(ps_argv(script, exe), timeout=timeout, cancel=cancel)
    answers = [a for a in parse_answers(out) if isinstance(a, dict)]
    if not answers:
        tail = (err or out).strip()[-400:]
        raise BadInput(f"PowerShell gave no answer (exit code {rc})" + (f": {tail}" if tail else ""))
    return answers[-1]


# ---- discovery ------------------------------------------------------------------------------------------------
def parse_device_path(path: str, parent: str = "") -> dict:
    """vendor_id, product_id, serial (and interface) from a WPD device's shell path / parent instance id.
    The instance part is a serial unless it contains '&' (then Windows made it up: composite device or no serial)."""
    m = DEVPATH_RE.search(path or "")
    if not m:
        return {}
    inst = m[4]
    serial = inst if inst and "&" not in inst else ""
    if not serial and parent:
        last = parent.replace("/", "\\").rstrip("\\").rsplit("\\", 1)[-1]
        serial = last if "&" not in last and last.lower() != inst.lower() else ""
    mi = re.search(r"&mi_([0-9a-f]{2})", m[3], re.I)
    return {"vendor_id": m[1].lower(), "product_id": m[2].lower(), "serial": serial,
            "interface": mi[1] if mi else ""}


def _num(v) -> int | None:
    try:
        return int(float(v)) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def device_from_record(rec: dict) -> CameraDevice | None:
    path, name = rec.get("path") or "", (rec.get("name") or "").strip()
    usb = parse_device_path(path, rec.get("parent") or "")
    if not usb:
        return None
    kind = camera.classify("mtp://" + (name or "device"), name, (), usb["vendor_id"])
    storages = [{"name": s.get("name") or "", "free": _num(s.get("free")), "size": _num(s.get("size"))}
                for s in rec.get("storages") or [] if isinstance(s, dict)]
    help_ = KIND_HELP.get(kind, "")
    if not storages:
        help_ = HELP["phone"] if kind in ("phone", "mtp") else \
            "No storage visible: is a card in the camera, and is its USB mode PTP/MTP or \"PC connection\"?"
        if rec.get("error"):
            help_ += f" ({rec['error']})"
    return CameraDevice(uri=f"wpd://{urllib.parse.quote(path, safe='')}/", label=name or usb["vendor_id"], kind=kind,
                        protocol="ptp" if kind == "camera" else "mtp", icon="", mounted=False,
                        vendor_id=usb["vendor_id"], product_id=usb["product_id"], model=name, serial=usb["serial"],
                        help=help_, backend="wpd", path=path, storages=storages)


def list_devices(runner=None, exe: str = "", timeout: float = 60) -> list[CameraDevice]:
    """Portable USB devices in This PC (cameras, phones in file-transfer mode, GoPros in MTP mode). One PowerShell
    call, a second or two; run it off the GUI thread."""
    ans = run_ps(build_script(ENUM_PS), runner, timeout, exe=exe)
    return [d for d in (device_from_record(r) for r in ans.get("devices") or [] if isinstance(r, dict)) if d]


def source_for(dev: CameraDevice, ctx: Ctx | None = None, **kw) -> "WpdSource":
    return WpdSource(dev, ctx, **kw)


# ---- the long-running copy/delete helper --------------------------------------------------------------------------
class PSServer:
    """SERVER_PS over pipes. request() sends one base64 JSON line and collects answers until one says done."""

    def __init__(self, runner=None, exe: str = "", start_timeout: float = 60):
        self.runner, self.exe, self.start_timeout = runner or CmdRunner(), exe, start_timeout
        self.proc, self.q, self.n, self.tail = None, None, 0, []

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self):
        if self.alive():
            return
        self.proc = self.runner.spawn(ps_argv(build_script(SERVER_PS), self.exe))
        self.q, self.tail = queue.Queue(), []
        proc, q, tail = self.proc, self.q, self.tail

        def reader():
            try:
                for raw in proc.stdout:
                    ln = raw.decode("ascii", "replace") if isinstance(raw, bytes) else raw
                    got = parse_answers(ln)
                    if got:
                        for a in got:
                            q.put(a)
                    elif ln.strip():
                        tail.append(ln.strip())
                        del tail[:-20]
            except (OSError, ValueError):
                pass
            q.put(None)                                   # EOF: the helper exited
        threading.Thread(target=reader, daemon=True).start()
        self._fin = weakref.finalize(self, _kill, proc)
        first = self._get(self.start_timeout, None)
        if not (isinstance(first, dict) and first.get("ready")):
            self.kill()
            raise BadInput("PowerShell didn't start the device helper" + (f": {self.tail[-1]}" if self.tail else ""))

    def _get(self, timeout: float, cancel):
        end = time.monotonic() + timeout
        while True:
            if cancel and cancel():
                self.kill()
                raise Cancelled("cancelled")
            try:
                return self.q.get(timeout=0.25)
            except queue.Empty:
                if time.monotonic() > end:
                    self.kill()
                    raise BadInput(f"the device helper gave no answer in {timeout:.0f} s\n{HELP['asleep']}")

    def request(self, req: dict, on_msg=None, timeout: float = 180, cancel=None) -> list[dict]:
        """Answers for this request (the last one has done=True). timeout = longest silence allowed. Any exception
        (cancel, timeout, an on_msg callback raising) kills the helper, as it would still be mid-request."""
        self.start()
        self.n += 1
        rid = self.n
        out = []
        try:
            self.proc.stdin.write((b64json({**req, "id": rid}) + "\n").encode("ascii"))
            self.proc.stdin.flush()
            while True:
                a = self._get(timeout, cancel)
                if a is None:
                    raise BadInput("the device helper stopped" + (f": {self.tail[-1]}" if self.tail else ""))
                if a.get("id") != rid:
                    continue
                out.append(a)
                if on_msg:
                    on_msg(a)
                if a.get("done"):
                    return out
        except BaseException:
            self.kill()
            raise

    def kill(self):
        if self.proc is not None:
            _kill(self.proc)
        self.proc = None

    def close(self):
        if self.alive():
            try:
                self.proc.stdin.write((b64json({"op": "quit", "id": 0}) + "\n").encode("ascii"))
                self.proc.stdin.flush()
                self.proc.wait(timeout=3)
            except Exception:
                pass
        self.kill()


def _kill(proc):
    try:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
    except Exception:
        pass


# ---- the MediaSource ------------------------------------------------------------------------------------------------
class WpdSource:
    """sources.MediaSource for a WPD device. Item ids are "<storage>/<folder>/<name>" (stable across runs, so a re-run
    skips what was imported); extra = {storage, content_type, can_delete, wpd: {storage, folder, name}}.

    There is deliberately no local_path(): media.py treats sources that have one as directly readable (it then skips
    re-reading capture dates from the downloaded copy). fetch() stages each file next to `dest` and moves it there,
    so media.py checks size and hash and files it exactly as for a gvfs camera."""

    def __init__(self, dev: CameraDevice, ctx: Ctx | None = None, runner=None, exe: str = "",
                 include_other: bool = False, max_depth: int = MAX_DEPTH, stall: float = 120, delete_wait: float = 90,
                 list_timeout: float = 1800, reply_timeout: float | None = None):
        self.dev = dev
        self.id, self.label = dev.id, dev.label
        self.kind = dev.kind if dev.kind in ("camera", "phone", "gopro") else "camera"
        self.ctx = ctx or Ctx(log=lambda m: None)
        self.runner, self.exe = runner or CmdRunner(), exe
        self.include_other, self.max_depth = include_other, max_depth
        self.stall, self.delete_wait, self.list_timeout = stall, delete_wait, list_timeout
        self.reply_timeout = reply_timeout if reply_timeout is not None else stall + 60   # longest helper silence
        self._srv: PSServer | None = None
        self._no_delete = False

    # listing
    def list_script(self) -> str:
        return build_script(LIST_PS, {"path": self.dev.path, "dirs": list(MEDIA_DIRS), "depth": self.max_depth})

    def list_media(self):
        ans = run_ps(self.list_script(), self.runner, self.list_timeout, self.ctx.cancelled, self.exe)
        if not ans.get("ok"):
            raise _err(f"Couldn't read {self.label}", ans.get("error") or "")
        for s in ans.get("skipped") or []:
            self.ctx.log(f"  skipped {s.get('f')}: {s.get('e')}")
        for f in sorted(ans.get("files") or [], key=lambda f: (f.get("s") or "", f.get("f") or "", f.get("n") or "")):
            name, folder, storage = f.get("n") or "", f.get("f") or "", f.get("s") or ""
            if not name or name.startswith("."):
                continue
            k = camera.kind_of(name)
            if k == "other" and not self.include_other:
                continue
            size = _num(f.get("z"))
            mt = f.get("t")
            yield MediaItem(id="/".join(x for x in (storage, folder, name) if x), name=name,
                            size=size if size is not None else -1,
                            mtime=float(mt) if isinstance(mt, (int, float)) and mt > 0 else None, kind=k,
                            folder=folder, group=f"{folder}/{camera.stem_of(name).upper()}",
                            extra={"storage": storage, "content_type": "", "can_delete": None,
                                   "wpd": {"storage": storage, "folder": folder, "name": name}})

    # copy / delete through the helper
    def _server(self) -> PSServer:
        if self._srv is None:
            self._srv = PSServer(self.runner, self.exe)
        return self._srv

    def _ref(self, item: MediaItem) -> dict:
        w = item.extra.get("wpd") or {}
        return {"path": self.dev.path, "storage": w.get("storage", item.extra.get("storage", "")),
                "folder": w.get("folder", item.folder), "name": w.get("name", item.name)}

    def copy_request(self, items: list[tuple[MediaItem, Path]]) -> dict:
        """One request copying several items, each into its own (empty) staging folder."""
        return {"op": "copy", "items": [{**self._ref(it), "key": str(i), "size": it.size, "dest": str(d),
                                         "stall": self.stall} for i, (it, d) in enumerate(items)]}

    def fetch(self, item: MediaItem, dest: Path, progress=None) -> None:
        """Copy to dest: CopyHere into <dest's folder>/.wpd-staging/<random>/, wait until complete, check the size,
        move into place. progress(bytes so far) while the shell writes. Raises Cancelled when ctx is."""
        dest = Path(dest)
        if self.ctx.cancelled():
            raise Cancelled(f"Couldn't copy {item.name}: cancelled")
        stage_root = dest.parent / STAGE_DIR
        stage = stage_root / secrets.token_hex(6)
        stage.mkdir(parents=True)
        try:
            def on_msg(a):
                if progress and "progress" in a:
                    progress(int(a["progress"]))
            msgs = self._server().request(self.copy_request([(item, stage)]), on_msg, self.reply_timeout,
                                          self.ctx.cancelled)
            res = next((a for a in msgs if a.get("key") == "0" and "ok" in a), None) or msgs[-1]
            if not res.get("ok"):
                raise _err(f"Couldn't copy {item.name} from {self.label}", res.get("error") or "")
            files = [p for p in stage.iterdir() if p.is_file()]
            if len(files) != 1:
                raise BadInput(f"Couldn't copy {item.name} from {self.label}: expected one file in the staging "
                               f"folder, found {len(files)}")
            got = files[0].stat().st_size
            if item.size >= 0 and got != item.size:
                raise BadInput(f"Couldn't copy {item.name}: got {got} of {item.size} bytes (the device stopped "
                               f"sending?)\n{HELP['asleep']}")
            if item.mtime:
                os.utime(files[0], (item.mtime, item.mtime))
            os.replace(files[0], dest)
            if progress:
                progress(got)
        finally:
            shutil.rmtree(stage, ignore_errors=True)
            try:
                stage_root.rmdir()
            except OSError:
                pass

    def can_delete(self) -> bool:
        return not self._no_delete

    def delete(self, item: MediaItem) -> None:
        if self.ctx.dry_run:                          # media.py never asks in a dry run; belt and braces
            self.ctx.log(f"  [dry-run] delete {item.folder}/{item.name} from {self.label}")
            return
        if self._no_delete:
            raise BadInput(f"{self.label} won't delete files over USB.\n{HELP['no_delete']}")
        msgs = self._server().request({"op": "delete", "item": {**self._ref(item), "wait": self.delete_wait}},
                                      timeout=self.delete_wait + 60, cancel=self.ctx.cancelled)
        res = msgs[-1]
        if not res.get("ok"):
            err = res.get("error") or ""
            if err.startswith("NODELETE") or explain_win(err, "delete") == HELP["no_delete"]:
                self._no_delete = True                # stop offering deletes for the rest of this session
            raise _err(f"Couldn't delete {item.name} from {self.label}", err, "delete")
        self.ctx.log(f"  deleted {item.folder}/{item.name} from {self.label}")

    def info(self) -> dict:
        """Storages with free/total bytes as Windows reported them at discovery (no device access)."""
        return {"label": self.label, "id": self.id,
                "storages": [{"name": s.get("name", ""), "uri": self.dev.uri + urllib.parse.quote(s.get("name", "")),
                              "free": s.get("free"), "size": s.get("size"), "readonly": None, "fs_type": "wpd"}
                             for s in self.dev.storages]}

    @contextmanager
    def session(self):
        """media.run_import wraps a live import in this: one helper process for all copies and deletes."""
        try:
            yield self
        finally:
            self.close()

    def close(self):
        if self._srv is not None:
            self._srv.close()
            self._srv = None


# ---- PowerShell ------------------------------------------------------------------------------------------------------
# Shared helpers. Emit writes one marker line: MARK + base64(UTF-8 JSON). FromB64 is its inverse for parameters and
# requests. FileName: FolderItem.Name hides known extensions when Explorer does, so System.FileName comes first.
# ExtendedProperty('System.DateModified') is read as UTC (property store FILETIME); FolderItem.ModifyDate is local.
PS_COMMON = r"""$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
function Emit($o) {
  $j = ConvertTo-Json -InputObject $o -Depth 8 -Compress
  [Console]::Out.WriteLine('@@GADGETRY@@' + [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($j)))
  [Console]::Out.Flush()
}
function FromB64($s) { ConvertFrom-Json ([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($s))) }
function Prop($it, $name) { try { return $it.ExtendedProperty($name) } catch { return $null } }
function FileName($it) {
  $n = Prop $it 'System.FileName'
  if (-not $n) {
    $n = [string]$it.Name
    $x = Prop $it 'System.FileExtension'
    if ($x -and -not $n.EndsWith([string]$x, [StringComparison]::OrdinalIgnoreCase)) { $n = $n + [string]$x }
  }
  return [string]$n
}
function Epoch($it) {
  $d = Prop $it 'System.DateModified'
  if ($d -is [DateTime]) { $u = [DateTime]::SpecifyKind($d, [DateTimeKind]::Utc) }
  else { try { $u = ([DateTime]$it.ModifyDate).ToUniversalTime() } catch { return $null } }
  if ($u.Year -lt 1971) { return $null }
  return [Math]::Floor(($u - (New-Object DateTime 1970, 1, 1, 0, 0, 0, ([DateTimeKind]::Utc))).TotalSeconds)
}
function Size($it) {
  $z = Prop $it 'System.Size'
  if ($null -eq $z -or "$z" -eq '') { return -1 }
  return [int64]$z
}
function FindDevice($shell, $path) {
  foreach ($d in @($shell.Namespace(17).Items())) { if ([string]$d.Path -eq $path) { return $d } }
  return $null
}
"""

# Portable USB devices in This PC: name, shell path, storages (free/capacity), and for composite devices the parent
# USB instance id (the serial lives there): Get-PnpDeviceProperty, else the registry's ParentIdPrefix.
ENUM_PS = r"""function ParentOf($iid) {
  try {
    $v = (Get-PnpDeviceProperty -InstanceId $iid -KeyName 'DEVPKEY_Device_Parent' -ErrorAction Stop).Data
    if ($v) { return [string]$v }
  } catch {}
  try {
    $parts = $iid.Split('\')
    $prefix = $parts[2].Substring(0, $parts[2].LastIndexOf('&'))
    $hw = $parts[1] -replace '(?i)&mi_[0-9a-f]{2}$', ''
    foreach ($k in @(Get-ChildItem -LiteralPath ('HKLM:\SYSTEM\CurrentControlSet\Enum\USB\' + $hw) -ErrorAction Stop)) {
      $pp = (Get-ItemProperty -LiteralPath $k.PSPath -Name ParentIdPrefix -ErrorAction SilentlyContinue).ParentIdPrefix
      if ($pp -and ($pp -ieq $prefix)) { return 'USB\' + $hw + '\' + $k.PSChildName }
    }
  } catch {}
  return ''
}
$shell = New-Object -ComObject Shell.Application
$out = New-Object System.Collections.ArrayList
foreach ($d in @($shell.Namespace(17).Items())) {
  $p = [string]$d.Path
  if ($p -notmatch '(?i)\\\\\?\\usb#vid_[0-9a-f]{4}&pid_[0-9a-f]{4}') { continue }
  $rec = [ordered]@{ name = [string]$d.Name; path = $p; type = [string]$d.Type; parent = ''; error = ''; storages = @() }
  try {
    $st = New-Object System.Collections.ArrayList
    foreach ($s in @($d.GetFolder.Items())) {
      if (-not $s.IsFolder) { continue }
      [void]$st.Add([ordered]@{ name = [string]$s.Name; free = (Prop $s 'System.FreeSpace'); size = (Prop $s 'System.Capacity') })
    }
    $rec.storages = $st
  } catch { $rec.error = $_.Exception.Message }
  if ($p -match '(?i)\\\\\?\\(usb#[^#]+#([^#]+))#\{') {
    if ($Matches[2].Contains('&')) { $rec.parent = ParentOf ($Matches[1] -replace '#', '\') }
  }
  [void]$out.Add($rec)
}
Emit @{ devices = $out }
"""

# Every file under the media folders (P.dirs) of each storage, P.depth folder levels deep, hidden names skipped.
# Short keys keep a 10,000-file answer small: s storage, f folder below it, n name, z size, t mtime (epoch, UTC).
LIST_PS = r"""$shell = New-Object -ComObject Shell.Application
$dev = FindDevice $shell ([string]$P.path)
if ($null -eq $dev) { Emit @{ ok = $false; error = 'GONE: the device is no longer connected' }; exit 0 }
$dirs = @($P.dirs | ForEach-Object { ([string]$_).ToUpperInvariant() })
$files = New-Object System.Collections.ArrayList
$skipped = New-Object System.Collections.ArrayList
function IsMedia($it) { return ($it.IsFolder -and ($dirs -contains ([string]$it.Name).ToUpperInvariant())) }
function Walk($folder, $rel, $storage, $depth) {
  try { $items = @($folder.Items()) } catch { [void]$skipped.Add(@{ f = $rel; e = $_.Exception.Message }); return }
  foreach ($it in $items) {
    if ($it.IsFolder) {
      $n = [string]$it.Name
      if ($n.StartsWith('.') -or $depth -ge [int]$P.depth) { continue }
      try { Walk $it.GetFolder ($rel + '/' + $n) $storage ($depth + 1) }
      catch { [void]$skipped.Add(@{ f = $rel + '/' + $n; e = $_.Exception.Message }) }
    } else {
      $n = FileName $it
      if ($n.StartsWith('.')) { continue }
      [void]$files.Add(@{ s = $storage; f = $rel; n = $n; z = (Size $it); t = (Epoch $it) })
    }
  }
}
$root = $dev.GetFolder
$top = @($root.Items())
$stores = @()
if (@($top | Where-Object { IsMedia $_ }).Count -gt 0) { $stores = @(@{ name = ''; folder = $root }) }
else {
  foreach ($s in $top) {
    if ($s.IsFolder -and -not ([string]$s.Name).StartsWith('.')) { $stores += @{ name = [string]$s.Name; folder = $s.GetFolder } }
  }
}
foreach ($st in $stores) {
  try { $kids = @($st.folder.Items()) } catch { [void]$skipped.Add(@{ f = $st.name; e = $_.Exception.Message }); continue }
  foreach ($c in $kids) { if (IsMedia $c) { Walk $c.GetFolder ([string]$c.Name) $st.name 1 } }
}
Emit @{ ok = $true; files = $files; skipped = $skipped }
"""

# Long-running helper. Requests (one base64 JSON line each on stdin):
#   {id, op: "copy", items: [{key, path, storage, folder, name, size, dest, stall}]}
#       -> {id, key, progress} ..., {id, key, ok, file|error} per item, then {id, done}
#   {id, op: "delete", item: {path, storage, folder, name, wait}}  -> {id, ok, error?, done}
#   {id, op: "ping"} -> {id, ok, done};  {id, op: "quit"} -> exits
# Errors start with GONE: / TIMEOUT: / NODELETE: so Python can explain them.
SERVER_PS = r"""$shell = New-Object -ComObject Shell.Application
$cache = @{}
function Resolve-Folder($r, $fresh) {
  $key = [string]$r.path + '|' + [string]$r.storage + '|' + [string]$r.folder
  if (-not $fresh -and $cache.ContainsKey($key)) { return $cache[$key] }
  $dev = FindDevice $shell ([string]$r.path)
  if ($null -eq $dev) { throw 'GONE: the device is no longer connected' }
  $f = $dev.GetFolder
  $parts = @()
  if ([string]$r.storage) { $parts += [string]$r.storage }
  $parts += @(([string]$r.folder).Split('/') | Where-Object { $_ -ne '' })
  foreach ($n in $parts) {
    $next = $null
    foreach ($c in @($f.Items())) { if ($c.IsFolder -and ([string]$c.Name -ceq $n)) { $next = $c.GetFolder; break } }
    if ($null -eq $next) { throw ('GONE: folder not found: ' + $n) }
    $f = $next
  }
  $cache[$key] = $f
  return $f
}
function Resolve-Item($r, $fresh) {
  $f = Resolve-Folder $r $fresh
  foreach ($c in @($f.Items())) { if (-not $c.IsFolder -and ((FileName $c) -ceq [string]$r.name)) { return $c } }
  return $null
}
function Do-Copy($id, $r) {
  $it = $null
  try { $it = Resolve-Item $r $false } catch {}
  if ($null -eq $it) { $it = Resolve-Item $r $true }
  if ($null -eq $it) { Emit @{ id = $id; key = $r.key; ok = $false; error = 'GONE: the file is no longer on the device' }; return }
  $dest = [string]$r.dest
  [void][IO.Directory]::CreateDirectory($dest)
  $df = $shell.Namespace($dest)
  if ($null -eq $df) { throw ('cannot open the staging folder ' + $dest) }
  $df.CopyHere($it, __COPY_FLAGS__)
  $want = [int64]$r.size
  $last = [int64]-2; $stable = 0; $changed = [DateTime]::UtcNow; $sent = [int64]-1
  while ($true) {
    Start-Sleep -Milliseconds 250
    $f = @(Get-ChildItem -LiteralPath $dest -File -Force -ErrorAction SilentlyContinue)
    $len = [int64]-1
    if ($f.Count -eq 1) { $f[0].Refresh(); $len = [int64]$f[0].Length }
    if ($len -ne $last) { $last = $len; $stable = 0; $changed = [DateTime]::UtcNow } else { $stable++ }
    if ($len -ge 0 -and $len -ne $sent) { Emit @{ id = $id; key = $r.key; progress = $len }; $sent = $len }
    if ($len -ge 0 -and ($want -lt 0 -or $len -eq $want) -and $stable -ge 2) {
      $free = $false
      try { $fs = [IO.File]::Open($f[0].FullName, 'Open', 'Read', 'None'); $fs.Close(); $free = $true } catch {}
      if ($free) { Emit @{ id = $id; key = $r.key; ok = $true; file = $f[0].FullName; size = $len }; return }
    }
    if (([DateTime]::UtcNow - $changed).TotalSeconds -gt [double]$r.stall) {
      Emit @{ id = $id; key = $r.key; ok = $false; error = ('TIMEOUT: no progress for ' + $r.stall + ' s (' + $len + ' of ' + $want + ' bytes)') }
      return
    }
  }
}
function Do-Delete($id, $r) {
  $it = Resolve-Item $r $true
  if ($null -eq $it) { Emit @{ id = $id; ok = $false; error = 'GONE: the file is no longer on the device'; done = $true }; return }
  $it.InvokeVerb('delete')
  $deadline = [DateTime]::UtcNow.AddSeconds([double]$r.wait)
  while ([DateTime]::UtcNow -lt $deadline) {
    Start-Sleep -Milliseconds 300
    $still = $null
    try { $still = Resolve-Item $r $true }
    catch { if ($_.Exception.Message -like 'GONE: the device*') { throw } }
    if ($null -eq $still) { Emit @{ id = $id; ok = $true; done = $true }; return }
  }
  Emit @{ id = $id; ok = $false; error = 'NODELETE: the file is still on the device (deleting was refused or not confirmed)'; done = $true }
}
Emit @{ ready = $true }
while ($true) {
  $line = [Console]::In.ReadLine()
  if ($null -eq $line) { break }
  $line = $line.Trim()
  if ($line -eq '') { continue }
  $id = 0
  try {
    $req = FromB64 $line
    $id = $req.id
    switch ([string]$req.op) {
      'copy' {
        foreach ($r in @($req.items)) {
          try { Do-Copy $id $r } catch { Emit @{ id = $id; key = $r.key; ok = $false; error = $_.Exception.Message } }
        }
        Emit @{ id = $id; done = $true }
      }
      'delete' { Do-Delete $id $req.item }
      'ping' { Emit @{ id = $id; ok = $true; done = $true } }
      'quit' { exit 0 }
      default { Emit @{ id = $id; ok = $false; error = 'unknown request'; done = $true } }
    }
  } catch { Emit @{ id = $id; ok = $false; error = $_.Exception.Message; done = $true } }
}
""".replace("__COPY_FLAGS__", str(COPY_FLAGS))
