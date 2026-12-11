"""Digital cameras over USB (PTP and MTP), plus MTP phones with USB debugging off, through GIO/gvfs.

gvfs shows a connected camera as gphoto2://<ID_SERIAL>/ (PTP, via libgphoto2) or mtp://<ID_SERIAL>/ (MTP, via
libmtp); the files live under one folder per card/storage (store_00010001/DCIM/100CANON/IMG_0001.CR3 on gphoto2,
"Internal shared storage/DCIM/Camera/..." on MTP). Everything here goes through GIO, so nothing extra is needed.
GIO file calls sit behind `GioFS` and discovery takes any volume-monitor-like object, so the tests run against
file:// temp trees and fake volumes.

The optional gphoto2 command (`GPhoto2`) adds a summary, battery level, config and setting the camera clock, the
one action here that changes the camera (dry-run aware). It needs the camera unmounted from gvfs first, because
gvfs keeps the USB interface claimed while mounted.

Backends. gvfs (above) is the Linux default and needs PyGObject; on Windows and macOS the module imports without it.
`default_backend()` picks per platform and $GADGETRY_CAMERA_BACKEND overrides it:
  gvfs     Linux: GIO volume monitor + gvfs (this file)
  wpd      Windows: Windows Portable Devices through the shell, driven by PowerShell (camera_win.py)
  gphoto2  macOS default; selectable anywhere gphoto2 is installed (camera_gphoto.py)
list_cameras(), find_camera(), mount(), camera_info() and CameraSource.from_device() dispatch on the backend, so callers
keep using one API. `platform_support()` says whether the current backend can work here, and why not.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

try:                                       # optional: only the gvfs backend needs PyGObject
    import gi

    gi.require_version("Gio", "2.0")
    from gi.repository import Gio, GLib  # noqa: E402
    GI_ERROR = ""
except (ImportError, ValueError) as _e:
    Gio = None

    class GLib:                            # placeholder so `except GLib.Error` / isinstance checks stay valid
        class Error(Exception):
            pass
    GI_ERROR = str(_e) or "PyGObject isn't installed"

from ..common import NO_WINDOW, BadInput, Ctx  # noqa: E402
from ..sources import MediaItem  # noqa: E402

from ..library.media import KIND_EXT  # noqa: E402  (one extension table for every backend)
EXT_KIND = {e: k for k, exts in KIND_EXT.items() for e in exts}
# Top-level media folders on a card/storage: DCIM (DCF standard), Sony PRIVATE/M4ROOT and PRIVATE/AVCHD,
# old Sony MP_ROOT, Panasonic/Canon AVCHD at the root, and what Android phones use besides DCIM.
MEDIA_DIRS = ("DCIM", "PRIVATE", "MP_ROOT", "AVCHD", "PICTURES", "MOVIES")
MAX_DEPTH = 6                                          # folder levels below a card; PRIVATE/AVCHD/BDMV/STREAM is 4
SCHEMES = {"gphoto2": "ptp", "mtp": "mtp"}
SYSFS = Path("/sys")

# USB vendor ids. Cameras win over the name heuristics; Sony cameras are 054c, Sony (Ericsson) phones 0fce.
CAMERA_VENDORS = {"04a9": "Canon", "04b0": "Nikon", "054c": "Sony", "04cb": "Fujifilm", "07b4": "Olympus",
                  "04da": "Panasonic", "0a17": "Pentax", "25fb": "Ricoh/Pentax", "05ca": "Ricoh", "1a98": "Leica",
                  "1003": "Sigma", "040a": "Kodak", "07cf": "Casio", "2ca3": "DJI"}
PHONE_VENDORS = {"18d1": "Google", "04e8": "Samsung", "2717": "Xiaomi", "2a70": "OnePlus", "22d9": "OPPO/realme",
                 "2d95": "vivo", "12d1": "Huawei", "22b8": "Motorola", "1004": "LG", "0bb4": "HTC",
                 "0fce": "Sony Mobile", "17ef": "Lenovo", "19d2": "ZTE", "0b05": "ASUS", "2e04": "HMD/Nokia",
                 "05ac": "Apple", "2ae5": "Fairphone"}
GOPRO_VENDOR = "2672"
PHONE_RE = re.compile(r"android|pixel|galaxy|iphone|ipad|xperia|redmi|oneplus|nexus|\bphone\b|smartphone|tablet",
                      re.I)
CAMERA_RE = re.compile(r"\b(eos|powershot|ixus|nikon|coolpix|lumix|ilce|dsc-|nex-|x-t\d|x-h\d|x-s\d|x100|gfx|"
                       r"om-\d|e-m\d|pen-f|pentax|ricoh|leica|sigma fp)", re.I)

CONFIG_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_/.\-]*$")
PORT_RE = re.compile(r"^usb:(\d{3},\d{3})?$")


class Cancelled(BadInput):
    pass


# ---- plain-language explanations ------------------------------------------------------------------------
HELP = {
    "busy_app": "Another program is using the camera (for example Shotwell, digiKam, darktable, Rapid Photo "
                "Downloader, the gphoto2 command, or the file manager's own connection to it). Close that program "
                "or eject the camera in the file manager, then try again.",
    "asleep": "The camera didn't answer. It has probably gone to sleep (auto power-off) or been switched off. Wake "
              "it (half-press the shutter), keep it on and try again. If it keeps happening, turn off auto "
              "power-off while importing, or try another cable or USB port.",
    "mode": "The camera refused access over USB. In its setup menu set the USB connection to PTP, MTP, \"PC "
            "connection\" or \"PC (Auto)\", not \"PC Remote\", \"Tethering\", \"Webcam\", \"Print\" (PictBridge) or "
            "\"Charge only\". Sony: USB Connection = MTP or Mass Storage. Some cameras ask for confirmation on "
            "their own screen.",
    "ptp_busy": "The camera is busy (a menu is open, it is still writing to the card, or it is showing a photo). "
                "Go back to shooting mode, wait a moment and try again.",
    "phone": "The phone didn't allow access. Unlock it, then in the USB notification choose \"File transfer\" / "
             "\"Transfer files (MTP)\" or \"Transfer photos (PTP)\" instead of \"Charging only\" / \"No data "
             "transfer\". Many phones need unlocking again after every reconnect.",
    "perm": "This user isn't allowed to open the USB device. libgphoto2 and libmtp ship udev rules for known "
            "models; a very new camera may need a newer libgphoto2, or reconnect it after logging in again.",
    "no_delete": "The camera won't delete files over USB. Many cameras don't allow it, and protected (locked) "
                 "photos can't be deleted. Delete them on the camera, or format the card there after importing.",
    "read_only": "The card is read-only: check the lock switch on the SD card, or the camera's own protect setting.",
    "gone": "The camera was disconnected (or switched off), or the file is no longer on it. Reconnect and rescan.",
    "dest_full": "There isn't enough space where the files are being saved.",
}
# libgphoto2 result codes (gphoto2-port-result.h, gphoto2-result.h) as they appear in gvfs and gphoto2 messages:
# "Error initializing camera: -53: Could not claim the USB device", "*** Error (-53: 'Could not claim...') ***".
GP_CODES = {-53: "busy_app", -60: "busy_app", -110: "ptp_busy", -52: "asleep", -7: "asleep", -10: "asleep",
            -31: "asleep", -34: "asleep", -35: "asleep", -108: "gone", -6: "no_delete"}
_PATTERNS = [
    (r"could not claim|claim the usb|resource busy|could not lock", "busy_app"),
    (r"ptp device busy|device busy|0x2019", "ptp_busy"),
    (r"access denied|0x200f|wrong usb mode", "mode"),
    (r"unable to open mtp|no mtp device|libmtp|no storage|device is locked|storage.*not available", "phone"),
    (r"could not find the requested device|no such device|i/o problem|timeout|timed out|did not respond", "asleep"),
    (r"no space|disk full", "dest_full"),
    (r"read-only|read only|write.?protect", "read_only"),
    (r"not supported", "no_delete"),
    (r"permission denied", "perm"),
]


def explain(err, action: str = "") -> str:
    """A plain-language hint for a GIO/gvfs/gphoto2 error ('' if there is nothing useful to add)."""
    msg = getattr(err, "message", None) or str(err)
    if Gio is not None and isinstance(err, GLib.Error) and err.domain == GLib.quark_to_string(Gio.io_error_quark()):
        e = Gio.IOErrorEnum
        if err.code in (e.NOT_SUPPORTED, e.PERMISSION_DENIED) and action == "delete":
            return HELP["no_delete"]
        if err.code == e.READ_ONLY:
            return HELP["read_only"]
        if err.code in (e.NOT_FOUND, e.NOT_MOUNTED, e.CLOSED):
            return HELP["gone"]
        if err.code == e.NO_SPACE:
            return HELP["dest_full"]
        if err.code == e.TIMED_OUT:
            return HELP["asleep"]
        if err.code == e.BUSY:
            return HELP["busy_app"]
    low = msg.lower()
    m = re.search(r"(?:^|[\s(])(-\d{1,3}): ?'?[A-Za-z]", msg)
    keys = [GP_CODES.get(int(m[1]), "")] if m else []
    for rx, key in [(None, k) for k in keys if k] + _PATTERNS:
        if (rx and not re.search(rx, low)) or (key == "no_delete" and action != "delete"):
            continue
        return HELP["no_delete" if key == "perm" and action == "delete" else key]
    return ""


def _fail(what: str, err, action: str = "") -> BadInput:
    msg = getattr(err, "message", None) or str(err)
    if _is_cancel(err):
        return Cancelled(f"{what}: cancelled")
    hint = explain(err, action)
    return BadInput(f"{what}: {msg}" + (f"\n{hint}" if hint else ""))


def _is_cancel(err) -> bool:
    return Gio is not None and isinstance(err, GLib.Error) and \
        err.matches(Gio.io_error_quark(), Gio.IOErrorEnum.CANCELLED)


def no_camera_help() -> list[str]:
    """Checklist for "my camera doesn't show up"."""
    return [
        "Switch the camera on and keep it awake (auto power-off disconnects it); some only connect in playback mode.",
        "Set the camera's USB mode to PTP, MTP, \"PC connection\" or \"PC (Auto)\" (not PC Remote/tethering, webcam, "
        "PictBridge or charge only). If it is in \"Mass Storage\" mode it appears as an ordinary card instead.",
        "Use a data cable: many short or bundled-with-chargers cables only carry power.",
        "Android phone: unlock it and pick \"File transfer\" or \"Transfer photos (PTP)\" in the USB notification "
        "instead of \"Charging only\".",
        "Close other photo apps (Shotwell, digiKam, darktable, Rapid Photo Downloader); only one program can talk to "
        "a camera at a time.",
        "Wi-Fi-only or app-only cameras, and cameras that only charge over USB, can't be reached this way; take the "
        "SD card out and use a card reader.",
    ]


# ---- discovery -------------------------------------------------------------------------------------------
@dataclass
class CameraDevice:
    uri: str                      # activation root, e.g. gphoto2://Canon_Inc._Canon_Digital_Camera_123/
    label: str
    kind: str                     # camera | phone | gopro | mtp (unknown MTP gadget)
    protocol: str                 # ptp | mtp
    icon: str = ""
    mounted: bool = False
    mount_uri: str = ""
    unix_device: str = ""         # /dev/bus/usb/001/005
    vendor_id: str = ""
    product_id: str = ""
    manufacturer: str = ""
    model: str = ""
    serial: str = ""
    help: str = ""
    volume: object = field(default=None, repr=False)
    mount: object = field(default=None, repr=False)
    backend: str = "gvfs"         # gvfs | wpd | gphoto2 (see default_backend)
    port: str = ""                # gphoto2 backend: the gphoto2 --port value (usb:BBB,DDD)
    path: str = ""                # wpd backend: the shell parsing name of the device in "This PC"
    storages: list = field(default_factory=list)   # wpd/gphoto2: [{name, free, size}] seen at discovery

    @property
    def id(self) -> str:
        """Stable across replugs when the camera reports a serial (the gphoto2 [usb:BBB,DDD] form is not)."""
        if self.vendor_id and self.serial:
            return f"{self.vendor_id}:{self.product_id}:{self.serial}"
        host = self.uri.split("://", 1)[-1].strip("/")
        if Gio is None:
            return urllib.parse.unquote(host) or self.uri
        return GLib.uri_unescape_string(host, None) or self.uri

    @property
    def usb_port(self) -> str:
        """gphoto2 --port form, usb:BBB,DDD."""
        if self.port:
            return self.port
        m = re.search(r"/(\d{3})/(\d{3})$", self.unix_device)
        return f"usb:{m[1]},{m[2]}" if m else ""

    def as_dict(self) -> dict:
        skip = ("volume", "mount") + (("backend", "port", "path", "storages") if self.backend == "gvfs" else ())
        d = {k: v for k, v in self.__dict__.items() if k not in skip}
        d.update(id=self.id, usb_port=self.usb_port)
        return d


def _icon_names(icon) -> list[str]:
    if icon is None:
        return []
    if isinstance(icon, Gio.ThemedIcon):
        return list(icon.get_names())
    try:
        return [icon.to_string() or ""]
    except Exception:
        return []


def usb_info(unix_device: str, sysfs: Path | None = None) -> dict:
    """vendor/product id, manufacturer, product and serial of /dev/bus/usb/BBB/DDD, read from sysfs (read-only)."""
    m = re.search(r"/(\d+)/(\d+)$", unix_device or "")
    if not m:
        return {}
    root = (sysfs or SYSFS) / "bus" / "usb" / "devices"
    try:
        entries = list(root.iterdir())
    except OSError:
        return {}

    def rd(d, n):
        try:
            return (d / n).read_text(errors="replace").strip()
        except OSError:
            return ""
    for d in entries:
        if rd(d, "busnum").isdigit() and rd(d, "devnum").isdigit() and \
                (int(rd(d, "busnum")), int(rd(d, "devnum"))) == (int(m[1]), int(m[2])):
            return {"vendor_id": rd(d, "idVendor").lower(), "product_id": rd(d, "idProduct").lower(),
                    "manufacturer": rd(d, "manufacturer"), "model": rd(d, "product"), "serial": rd(d, "serial")}
    return {}


def classify(uri: str, name: str = "", icons=(), vendor_id: str = "", unix_device: str = "") -> str:
    """camera | phone | gopro | mtp for gphoto2/mtp devices, storage for block devices (SD cards, USB drives;
    storage.py's job), '' for anything else (network shares, iPhone afc, ...)."""
    scheme = uri.split("://", 1)[0].lower() if "://" in uri else ""
    if scheme not in SCHEMES:
        return "storage" if scheme == "file" or re.match(r"/dev/(sd|mmcblk|nvme|vd)", unix_device or "") else ""
    vid = (vendor_id or "").lower()
    if vid == GOPRO_VENDOR or "gopro" in name.lower() or "gopro" in uri.lower():
        return "gopro"
    if vid in CAMERA_VENDORS:
        return "camera"
    if vid in PHONE_VENDORS or PHONE_RE.search(name) or PHONE_RE.search(uri) or "phone" in icons:
        return "phone"
    if CAMERA_RE.search(name) or CAMERA_RE.search(uri.replace("_", " ")):
        return "camera"
    return "camera" if scheme == "gphoto2" else "mtp"


KIND_HELP = {"phone": "A phone in file-transfer mode. Its photos and videos can be imported here; apps, backups "
                      "and settings need USB debugging on.",
             "gopro": "A GoPro in MTP mode. Photos and videos can be imported here; the GoPro page has more.",
             "mtp": "An MTP device (phone, tablet or media player). Its DCIM folder, if any, can be imported."}


def _device(uri: str, name: str, icon, unix_device: str, volume=None, mount=None, sysfs=None):
    icons = _icon_names(icon)
    usb = usb_info(unix_device, sysfs)
    kind = classify(uri, name, icons, usb.get("vendor_id", ""), unix_device)
    if kind not in ("camera", "phone", "gopro", "mtp"):
        return None
    return CameraDevice(uri=uri, label=name or usb.get("model") or uri, kind=kind, protocol=SCHEMES[uri.split(":")[0]],
                        icon=icons[0] if icons else "", mounted=mount is not None,
                        mount_uri=mount.get_root().get_uri() if mount is not None else "", unix_device=unix_device,
                        help=KIND_HELP.get(kind, ""), volume=volume, mount=mount, **usb)


def list_cameras(monitor=None, sysfs: Path | None = None, backend: str | None = None, **kw) -> list[CameraDevice]:
    """Camera-like devices known to the volume monitor (call from the main thread, as GIO requires).
    Includes MTP phones and GoPros (kind tells them apart); SD cards and network mounts are left out.
    Other backends (wpd, gphoto2) ignore `monitor`, run external commands (seconds, not milliseconds) and may be
    called from a worker thread; extra keyword arguments (runner=...) go to them."""
    b = backend or default_backend()
    if b != "gvfs":
        return _backend_module(b).list_devices(**kw)
    if Gio is None:
        raise BadInput(f"cameras need PyGObject with Gio (and gvfs) here: {GI_ERROR}")
    monitor = monitor or Gio.VolumeMonitor.get()
    out, seen = [], set()
    for v in monitor.get_volumes():
        mount = v.get_mount()
        root = v.get_activation_root() or (mount.get_default_location() if mount else None)
        if root is None:
            continue
        d = _device(root.get_uri(), v.get_name() or "", v.get_icon(), v.get_identifier("unix-device") or "",
                    v, mount, sysfs)
        if d:
            out.append(d)
            seen.add(d.uri.rstrip("/"))
            if mount is not None:
                seen.add(mount.get_root().get_uri().rstrip("/"))
    for m in monitor.get_mounts():                    # mounted by URI (gio mount gphoto2://...) without a volume
        uri = m.get_default_location().get_uri()
        if uri.rstrip("/") in seen or m.get_root().get_uri().rstrip("/") in seen:
            continue
        d = _device(uri, m.get_name() or "", m.get_icon(), "", None, m, sysfs)
        if d:
            out.append(d)
    return out


def find_camera(dev_id: str, monitor=None, **kw) -> CameraDevice:
    for d in list_cameras(monitor, **kw):
        if dev_id in (d.id, d.uri, d.serial) and dev_id:
            return d
    raise BadInput(f"no camera {dev_id!r} connected.\n" + "\n".join("- " + s for s in no_camera_help()))


def _run_async(start, finish, ctx: Ctx | None, timeout: float, what: str):
    """Run one async GIO call to completion on a private main context (usable from worker threads)."""
    mc = GLib.MainContext.new()
    mc.push_thread_default()
    try:
        cancel, out = Gio.Cancellable(), {}

        def done(_src, res, *_a):
            try:
                out["r"] = finish(res)
            except GLib.Error as e:
                out["e"] = e
        tick = GLib.timeout_source_new(200)
        tick.set_callback(lambda *_a: True)
        tick.attach(mc)
        start(done, cancel)
        deadline, gave_up = time.monotonic() + timeout, None
        while not out:
            mc.iteration(True)
            if gave_up is None and ((ctx and ctx.cancelled()) or time.monotonic() > deadline):
                cancel.cancel()
                gave_up = time.monotonic()
            elif gave_up is not None and time.monotonic() - gave_up > min(5.0, timeout):
                break                                 # backend ignores cancellation; stop waiting for it
        tick.destroy()
        user_cancel = bool(ctx and ctx.cancelled())
        if user_cancel and (not out or _is_cancel(out.get("e"))):
            raise Cancelled(f"{what}: cancelled")
        if not out or _is_cancel(out.get("e")):
            raise BadInput(f"{what}: no answer after {timeout:.0f} s\n{HELP['asleep']}")
        if "e" in out:
            if out["e"].matches(Gio.io_error_quark(), Gio.IOErrorEnum.ALREADY_MOUNTED):
                return None
            raise _fail(what, out["e"])
        return out["r"]
    finally:
        mc.pop_thread_default()


def mount(dev: CameraDevice, ctx: Ctx | None = None, timeout: float = 60) -> str:
    """Mount through gvfs if needed; returns the mount root URI. Not a camera change, so it runs in dry runs.
    wpd/gphoto2 devices need no mounting: their URI comes back unchanged."""
    if dev.backend != "gvfs":
        return dev.uri
    if dev.mounted and dev.mount_uri:
        return dev.mount_uri
    (ctx or Ctx(log=lambda m: None)).log(f"Connecting to {dev.label}…")
    f = Gio.File.new_for_uri(dev.uri)
    if dev.volume is not None:
        v = dev.volume
        _run_async(lambda cb, c: v.mount(Gio.MountMountFlags.NONE, None, c, cb), v.mount_finish, ctx, timeout,
                   f"Couldn't open {dev.label}")
        m = v.get_mount()
    else:
        _run_async(lambda cb, c: f.mount_enclosing_volume(Gio.MountMountFlags.NONE, None, c, cb),
                   f.mount_enclosing_volume_finish, ctx, timeout, f"Couldn't open {dev.label}")
        m = None
    if m is None:
        try:
            m = f.find_enclosing_mount(None)
        except GLib.Error as e:
            raise _fail(f"Couldn't open {dev.label}", e)
    dev.mount, dev.mounted, dev.mount_uri = m, True, m.get_root().get_uri()
    return dev.mount_uri


def unmount(dev: CameraDevice, ctx: Ctx | None = None, timeout: float = 30) -> None:
    """Release the camera from gvfs (the gphoto2 command can't claim it while it is mounted)."""
    if dev.mount is None:
        return
    m = dev.mount
    _run_async(lambda cb, c: m.unmount_with_operation(Gio.MountUnmountFlags.NONE, None, c, cb),
               m.unmount_with_operation_finish, ctx, timeout, f"Couldn't release {dev.label}")
    dev.mount, dev.mounted, dev.mount_uri = None, False, ""


# ---- file access ------------------------------------------------------------------------------------------
class GioFS:
    """The few GIO file calls used here; tests subclass it to inject device errors."""
    ATTRS = ("standard::name,standard::size,standard::type,standard::content-type,standard::is-hidden,"
             "time::modified,access::can-delete")

    def children(self, uri: str) -> list[dict]:
        f = Gio.File.new_for_uri(uri)
        en = f.enumerate_children(self.ATTRS, Gio.FileQueryInfoFlags.NOFOLLOW_SYMLINKS, None)
        out = []
        try:
            while True:
                i = en.next_file(None)
                if i is None:
                    break
                name = i.get_name()
                out.append({
                    "name": name, "uri": f.get_child(name).get_uri(),
                    "dir": i.get_file_type() == Gio.FileType.DIRECTORY,
                    "size": i.get_size() if i.has_attribute("standard::size") else -1,
                    "content_type": i.get_content_type() or "",
                    "mtime": float(i.get_attribute_uint64("time::modified")) if i.has_attribute("time::modified")
                    else None,
                    "hidden": i.get_is_hidden() or name.startswith("."),
                    "can_delete": i.get_attribute_boolean("access::can-delete")
                    if i.has_attribute("access::can-delete") else None})
        finally:
            en.close(None)
        return out

    def copy(self, uri: str, dest: Path, progress=None, cancellable=None) -> None:
        cb = (lambda cur, _tot, *_a: progress(cur)) if progress else None
        Gio.File.new_for_uri(uri).copy(Gio.File.new_for_path(str(dest)),
                                       Gio.FileCopyFlags.OVERWRITE | Gio.FileCopyFlags.NOFOLLOW_SYMLINKS,
                                       cancellable, cb, None)

    def delete(self, uri: str, cancellable=None) -> None:
        Gio.File.new_for_uri(uri).delete(cancellable)

    def fsinfo(self, uri: str) -> dict:
        i = Gio.File.new_for_uri(uri).query_filesystem_info(
            "filesystem::free,filesystem::size,filesystem::readonly,filesystem::type", None)
        g = lambda a: i.get_attribute_uint64(a) if i.has_attribute(a) else None  # noqa: E731
        return {"free": g("filesystem::free"), "size": g("filesystem::size"),
                "readonly": i.get_attribute_boolean("filesystem::readonly")
                if i.has_attribute("filesystem::readonly") else None,
                "fs_type": i.get_attribute_string("filesystem::type") or ""}


@contextmanager
def _cancel_link(ctx: Ctx | None):
    """A Gio.Cancellable that fires when ctx is cancelled (polled by a small thread while the call runs)."""
    c, done = Gio.Cancellable(), threading.Event()

    def watch():
        while not done.wait(0.25):
            if ctx is not None and ctx.cancelled():
                c.cancel()
                return
    t = threading.Thread(target=watch, daemon=True)
    t.start()
    try:
        yield c
    finally:
        done.set()


def kind_of(name: str, content_type: str = "") -> str:
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if ext in EXT_KIND:
        return EXT_KIND[ext]
    for prefix, k in (("image/", "photo"), ("video/", "video"), ("audio/", "audio")):
        if content_type.startswith(prefix):
            return k
    return "other"


def stem_of(name: str) -> str:
    """IMG_0001.CR3 / IMG_0001.JPG / IMG_0001.CR3.xmp -> IMG_0001 (case-insensitive grouping uses .upper())."""
    s = name.rsplit(".", 1)[0] if "." in name else name
    if "." in s and s.rsplit(".", 1)[1].lower() in EXT_KIND:
        s = s.rsplit(".", 1)[0]
    return s


class CameraSource:
    """sources.MediaSource for a mounted gphoto2://, mtp:// (or, in tests, file://) root.

    list_media() is lazy, one folder at a time. Items: id = full URI; folder = path below the card/storage
    ("DCIM/100CANON"); group = folder + stem, so RAW+JPG(+XMP/WAV) pairs share it, also across two card slots;
    extra = {uri, storage, content_type, can_delete}."""

    def __init__(self, root_uri: str, id: str = "", label: str = "", kind: str = "camera", ctx: Ctx | None = None,
                 fs: GioFS | None = None, max_depth: int = MAX_DEPTH, include_other: bool = False):
        self.root = root_uri if root_uri.endswith("/") else root_uri + "/"
        self.id = id or self.root
        self.label = label or "Camera"
        self.kind = kind if kind in ("camera", "phone", "gopro") else "camera"
        self.ctx = ctx or Ctx(log=lambda m: None)
        self.fs = fs or GioFS()
        self.max_depth, self.include_other = max_depth, include_other
        self._no_delete = False
        self._ro = None

    @classmethod
    def from_device(cls, dev: CameraDevice, ctx: Ctx | None = None, **kw):
        """The MediaSource for a device: a CameraSource for gvfs, camera_win.WpdSource / camera_gphoto.GPhotoSource
        for the other backends (same MediaSource contract, plus info() and session())."""
        if dev.backend != "gvfs":
            return _backend_module(dev.backend).source_for(dev, ctx, **kw)
        return cls(mount(dev, ctx), id=dev.id, label=dev.label, kind=dev.kind, ctx=ctx, **kw)

    def _children(self, uri: str, what: str) -> list[dict]:
        try:
            return self.fs.children(uri)
        except GLib.Error as e:
            raise _fail(f"Couldn't read {what} on {self.label}", e)

    def storages(self) -> list[tuple[str, str]]:
        """[(storage name, uri)]: the root itself if it has DCIM etc., else each child folder that has one."""
        top = self._children(self.root, "the card list")
        if any(c["dir"] and c["name"].upper() in MEDIA_DIRS for c in top):
            return [("", self.root)]
        out = []
        for c in top:
            if not c["dir"] or c["hidden"]:
                continue
            try:
                sub = self.fs.children(c["uri"])
            except GLib.Error as e:
                self.ctx.log(f"  skipped {c['name']}: {e.message}")
                continue
            if any(s["dir"] and s["name"].upper() in MEDIA_DIRS for s in sub):
                out.append((c["name"], c["uri"]))
        return out

    def list_media(self):
        for sname, suri in self.storages():
            for c in self._children(suri, sname or "the card"):
                if c["dir"] and c["name"].upper() in MEDIA_DIRS:
                    yield from self._walk(c["uri"], c["name"], sname, 1)

    def _walk(self, uri: str, rel: str, storage: str, depth: int):
        if self.ctx.cancelled():
            return
        try:
            entries = self.fs.children(uri)
        except GLib.Error as e:                       # one unreadable folder shouldn't hide the rest
            self.ctx.log(f"  skipped {rel}: {e.message}" + (f" ({explain(e)})" if explain(e) else ""))
            return
        for c in sorted((c for c in entries if not c["dir"] and not c["hidden"]), key=lambda c: c["name"]):
            k = kind_of(c["name"], c["content_type"])
            if k == "other" and not self.include_other:
                continue
            yield MediaItem(id=c["uri"], name=c["name"], size=c["size"], mtime=c["mtime"], kind=k, folder=rel,
                            group=f"{rel}/{stem_of(c['name']).upper()}",
                            extra={"uri": c["uri"], "storage": storage, "content_type": c["content_type"],
                                   "can_delete": c["can_delete"]})
        if depth < self.max_depth:
            for c in sorted((c for c in entries if c["dir"] and not c["hidden"]), key=lambda c: c["name"]):
                yield from self._walk(c["uri"], f"{rel}/{c['name']}", storage, depth + 1)

    def fetch(self, item: MediaItem, dest: Path, progress=None) -> None:
        """Copy to dest via dest.part + rename; progress(bytes copied so far). Raises Cancelled when ctx is."""
        dest = Path(dest)
        part = dest.with_name(dest.name + ".part")
        try:
            with _cancel_link(self.ctx) as c:
                if self.ctx.cancelled():
                    c.cancel()
                self.fs.copy(item.id, part, progress, c)
            got = part.stat().st_size
            if item.size >= 0 and got != item.size:
                raise BadInput(f"Couldn't copy {item.name}: got {got} of {item.size} bytes (the camera stopped "
                               f"sending?)\n{HELP['asleep']}")
            if item.mtime:
                os.utime(part, (item.mtime, item.mtime))
            os.replace(part, dest)
        except GLib.Error as e:
            raise _fail(f"Couldn't copy {item.name} from {self.label}", e)
        finally:
            if part.exists():
                part.unlink()

    def can_delete(self) -> bool:
        if self._no_delete:
            return False
        if self._ro is None:
            try:
                self._ro = bool(self.fs.fsinfo(self.root).get("readonly"))
            except GLib.Error:
                self._ro = False
        return not self._ro

    def delete(self, item: MediaItem) -> None:
        if self.ctx.dry_run:                          # media.py never asks in a dry run; belt and braces
            self.ctx.log(f"  [dry-run] delete {item.folder}/{item.name} from {self.label}")
            return
        if item.extra.get("can_delete") is False:
            raise BadInput(f"{self.label} won't delete {item.name}: it is protected on the camera.\n"
                           f"{HELP['no_delete']}")
        try:
            with _cancel_link(self.ctx) as c:
                self.fs.delete(item.id, c)
        except GLib.Error as e:
            if not _is_cancel(e) and explain(e, "delete") in (HELP["no_delete"], HELP["read_only"]):
                self._no_delete = True                # stop offering deletes for the rest of this session
            raise _fail(f"Couldn't delete {item.name} from {self.label}", e, "delete")
        self.ctx.log(f"  deleted {item.folder}/{item.name} from {self.label}")

    def info(self) -> dict:
        """Cheap read-only facts: storages with free/total bytes and read-only flag."""
        out = {"label": self.label, "id": self.id, "storages": []}
        for sname, suri in self.storages() or [("", self.root)]:
            try:
                out["storages"].append({"name": sname, "uri": suri, **self.fs.fsinfo(suri)})
            except GLib.Error as e:
                out["storages"].append({"name": sname, "uri": suri, "error": e.message})
        return out


def camera_info(dev: CameraDevice, ctx: Ctx | None = None, use_gphoto2: bool = False) -> dict:
    """Device facts (model, maker, USB ids, storages and their free space if mounted). Battery and firmware need
    the gphoto2 command and an unmounted camera, so they're only tried with use_gphoto2."""
    out = {k: v for k, v in dev.as_dict().items() if k != "help"}
    out.update(storages=[], battery=None, gphoto2=bool(gphoto2_bin()))
    if dev.backend != "gvfs":
        try:
            out["storages"] = CameraSource.from_device(dev, ctx).info()["storages"]
        except BadInput as e:
            out["storages_error"] = str(e)
    elif dev.mounted:
        out["storages"] = CameraSource(dev.mount_uri, dev.id, dev.label, ctx=ctx).info()["storages"]
    if use_gphoto2 and out["gphoto2"] and dev.kind == "camera":
        try:
            s = GPhoto2(dev.usb_port, ctx).summary()
            out.update({k: v for k, v in s.items() if v and k != "text"})
        except BadInput as e:
            out["gphoto2_error"] = str(e)
    return out


# ---- optional gphoto2 command ----------------------------------------------------------------------------
# Homebrew (Apple silicon, Intel) and MacPorts: apps started from Finder don't get the shell's PATH.
MAC_GPHOTO2_DIRS = ("/opt/homebrew/bin", "/usr/local/bin", "/opt/local/bin")


def gphoto2_bin() -> str:
    exe = os.environ.get("GADGETRY_GPHOTO2") or shutil.which("gphoto2") or ""
    if not exe and sys.platform == "darwin":
        exe = next((str(Path(d) / "gphoto2") for d in MAC_GPHOTO2_DIRS if os.access(Path(d) / "gphoto2", os.X_OK)), "")
    return exe


# macOS: the system's ptpcamerad (Image Capture / Photos) claims PTP and MTP devices as soon as they connect.
PTPCAMERAD = ("On a Mac the system's ptpcamerad service (used by Photos and Image Capture) takes the camera or "
              "phone as soon as it is plugged in. Quit Photos and Image Capture, set Image Capture's \"Connecting "
              "this device opens\" to \"No application\", then run `killall ptpcamerad` in Terminal and try again "
              "within a few seconds (macOS starts it again).")


def gphoto2_install_hint() -> str:
    if sys.platform == "darwin":
        return "install gphoto2 with Homebrew: brew install gphoto2"
    if sys.platform == "win32":
        return ("install a Windows build of gphoto2 and put it on PATH (or set GADGETRY_GPHOTO2); note that libgphoto2 "
                "on Windows needs the WinUSB driver (Zadig), which takes the device away from Explorer")
    return "install the gphoto2 package"


# ---- backends ---------------------------------------------------------------------------------------------
BACKENDS = ("gvfs", "wpd", "gphoto2")


def default_backend() -> str:
    """$GADGETRY_CAMERA_BACKEND if valid, else wpd on Windows, gphoto2 on macOS, gvfs elsewhere."""
    env = os.environ.get("GADGETRY_CAMERA_BACKEND", "").strip().lower()
    if env in BACKENDS:
        return env
    return {"win32": "wpd", "darwin": "gphoto2"}.get(sys.platform, "gvfs")


def _backend_module(backend: str):
    if backend == "wpd":
        from . import camera_win
        return camera_win
    if backend == "gphoto2":
        from . import camera_gphoto
        return camera_gphoto
    raise BadInput(f"unknown camera backend {backend!r} (use {', '.join(BACKENDS)})")


def platform_support(backend: str | None = None) -> tuple[bool, str]:
    """(usable, plain-language status) for the camera backend in use here. Cheap: looks for programs, runs nothing."""
    b = backend or default_backend()
    if b == "gvfs":
        if Gio is None:
            return False, f"Cameras are found through GIO/gvfs, which needs PyGObject (python3-gi): {GI_ERROR}"
        return True, ("Cameras and phones in file-transfer mode through GIO/gvfs (gvfs-backends: gphoto2 for PTP, "
                      "mtp for MTP).")
    if b == "wpd":
        from . import camera_win
        exe = camera_win.powershell_exe()
        if sys.platform != "win32" and not os.environ.get("GADGETRY_POWERSHELL"):
            return False, "The Windows Portable Devices backend only works on Windows."
        if not exe:
            return False, "Windows PowerShell (powershell.exe) wasn't found; it is part of Windows 10 and 11."
        return True, ("Cameras and phones in file-transfer mode through Windows Portable Devices (the same access "
                      "Explorer uses, driven by PowerShell); nothing to install.")
    if b == "gphoto2":
        exe = gphoto2_bin()
        if not exe:
            msg = f"Cameras and phones need the gphoto2 command: {gphoto2_install_hint()}."
            if sys.platform == "darwin":
                msg += (" (macOS has no built-in MTP. Google's Android File Transfer app was discontinued; OpenMTP "
                        "is a free alternative for browsing a phone, while Gadgetry imports through gphoto2.)")
            return False, msg
        msg = f"Cameras (PTP) and phones in file-transfer mode (MTP) through gphoto2 ({exe})."
        if sys.platform == "darwin":
            msg += " " + PTPCAMERAD
        elif sys.platform.startswith("linux"):
            msg += " gvfs must release a device first (eject it in the file manager)."
        return True, msg
    return False, f"unknown camera backend {b!r} (use {', '.join(BACKENDS)})"


class CmdRunner:
    """Runs the external commands of the wpd and gphoto2 backends. Tests pass a fake with the same two methods, so
    nothing there ever reaches PowerShell, gphoto2 or a real device."""

    def run(self, argv: list[str], *, timeout: float = 60, env: dict | None = None, cwd: str | None = None,
            input: str | None = None, cancel=None) -> tuple[int, str, str]:
        """(returncode, stdout, stderr). cancel() -> True kills the command (raises Cancelled); so does timeout
        (raises BadInput)."""
        try:
            p = subprocess.Popen(argv, stdin=subprocess.PIPE if input is not None else subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, cwd=cwd, **NO_WINDOW)
        except OSError as e:
            raise BadInput(f"couldn't run {Path(argv[0]).name}: {e}")
        end, first = time.monotonic() + timeout, True
        while True:
            try:
                out, err = p.communicate(input.encode("utf-8") if first and input is not None else None, timeout=0.25)
                break
            except subprocess.TimeoutExpired:
                first = False
                stop = "cancel" if cancel and cancel() else ("timeout" if time.monotonic() > end else "")
                if stop:
                    p.kill()
                    p.communicate()
                    if stop == "cancel":
                        raise Cancelled(f"{Path(argv[0]).name}: cancelled")
                    raise BadInput(f"{Path(argv[0]).name} gave no answer in {timeout:.0f} s\n{HELP['asleep']}")
        return p.returncode, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")

    def spawn(self, argv: list[str], *, env: dict | None = None):
        """A long-running helper with pipes: stdin for requests, stdout (stderr merged) for answers."""
        try:
            return subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    env=env, **NO_WINDOW)
        except OSError as e:
            raise BadInput(f"couldn't run {Path(argv[0]).name}: {e}")


def parse_autodetect(out: str) -> list[dict]:
    """[{model, port}] from `gphoto2 --auto-detect` output (two columns after a dashed rule)."""
    rows = []
    body = out.split("---", 1)[1].partition("\n")[2] if "---" in out else ""     # no camera: may end at the rule
    for ln in body.splitlines():
        m = re.match(r"^(.*\S)\s{2,}(\S+)\s*$", ln)
        if m:
            rows.append({"model": m[1], "port": m[2]})
    return rows


def parse_summary(t: str) -> dict:
    """Maker, model, firmware, serial and battery from `gphoto2 --summary` output (C locale)."""
    g = lambda rx: (re.search(rx, t, re.M | re.I) or [None, ""])[1].strip()  # noqa: E731
    return {"text": t, "manufacturer": g(r"^\s*Manufacturer:\s*(.+)$"), "model": g(r"^\s*Model:\s*(.+)$"),
            "firmware": g(r"^\s*(?:Device )?Version:\s*(.+)$"), "serial": g(r"^\s*Serial Number:\s*(.+)$"),
            "battery": g(r"Battery Level\(0x5001\).*?value:\s*([^\n(]+?)\s*(?:\(|$)")}


class GPhoto2:
    """The gphoto2 command line (http://www.gphoto.org/doc/manual/ref-gphoto2-cli.html). Reads run in dry runs;
    set_config()/set_clock() only log there. Output is parsed in the C locale (gphoto2 translates its labels)."""

    def __init__(self, port: str = "", ctx: Ctx | None = None, timeout: float = 30):
        if port and not PORT_RE.match(port):
            raise BadInput(f"invalid camera port: {port!r}")
        self.exe = gphoto2_bin()
        if not self.exe:
            raise BadInput("The gphoto2 command isn't installed (package \"gphoto2\"); battery level, camera "
                           "settings and setting the clock need it. Importing works without it.")
        self.port, self.ctx, self.timeout = port, ctx or Ctx(log=lambda m: None), timeout

    def cmd(self, *args: str) -> list[str]:
        return [self.exe, *(["--port", self.port] if self.port else []), *args]

    def run(self, *args: str, change: bool = False) -> str:
        cmd = self.cmd(*args)
        shown = " ".join(["gphoto2", *cmd[1:]])
        if change:
            if self.ctx.dry_run:
                self.ctx.log(f"  [dry-run] {shown}")
                return ""
            self.ctx.log(f"  $ {shown}")
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=self.timeout,
                               env={**os.environ, "LC_ALL": "C", "LANG": "C"}, **NO_WINDOW)
        except subprocess.TimeoutExpired:
            raise BadInput(f"gphoto2 got no answer from the camera in {self.timeout:.0f} s\n{HELP['asleep']}")
        except OSError as e:
            raise BadInput(f"couldn't run gphoto2: {e}")
        if p.returncode != 0 or "*** Error" in p.stderr or "*** Error" in p.stdout:
            msg = next((ln.strip(" *") for ln in (p.stderr + p.stdout).splitlines() if "Error (" in ln), "") or \
                (p.stderr or p.stdout).strip()[-300:]
            hint = explain(p.stderr + p.stdout)
            if HELP["busy_app"] == hint:
                hint += (" " + PTPCAMERAD) if sys.platform == "darwin" else \
                    " (gvfs holds a camera while it is mounted: use \"release camera\" first.)"
            raise BadInput(f"gphoto2: {msg}" + (f"\n{hint}" if hint else ""))
        return p.stdout

    def autodetect(self) -> list[dict]:
        """[{model, port}] from `gphoto2 --auto-detect` (two columns after a dashed rule)."""
        return parse_autodetect(self.run("--auto-detect"))

    def summary(self) -> dict:
        return parse_summary(self.run("--summary"))

    def list_config(self) -> list[str]:
        return [ln.strip() for ln in self.run("--list-config").splitlines() if ln.startswith("/")]

    def get_config(self, name: str) -> dict:
        """{label, readonly, type, current, printable, choices} from `--get-config NAME`."""
        out = self.run("--get-config", self._name(name))
        d = {"name": name, "choices": []}
        for ln in out.splitlines():
            k, _, v = ln.partition(":")
            k, v = k.strip().lower(), v.strip()
            if k == "choice":
                d["choices"].append(v.split(" ", 1)[1] if re.match(r"^\d+ ", v) else v)
            elif k in ("label", "type", "current", "printable", "readonly", "bottom", "top", "step"):
                d[k] = v == "1" if k == "readonly" else v
        return d

    def battery(self) -> str | None:
        """'100%', 'Full', '50%'... PTP property 0x5001; gphoto2 calls it batterylevel on most drivers."""
        try:
            return self.get_config("batterylevel").get("current") or None
        except BadInput:
            return self.summary()["battery"] or None

    def set_config(self, name: str, value: str) -> None:
        if not isinstance(value, str) or any(c in value for c in "\x00\r\n") or len(value) > 200:
            raise BadInput(f"invalid config value: {value!r}")
        self.run("--set-config", f"{self._name(name)}={value}", change=True)

    def clock_entry(self) -> tuple[str, str]:
        """(config entry, value) that sets the camera clock to now: datetime (most drivers), datetimeutc (newer
        Canon), or the Canon/Nikon "sync with PC" toggle."""
        entries = {e.rsplit("/", 1)[-1]: e for e in self.list_config()}
        for name, value in (("datetime", "now"), ("datetimeutc", "now"), ("syncdatetime", "1"),
                            ("syncdatetimeutc", "1")):
            if name in entries:
                return name, value
        raise BadInput("This camera doesn't let a computer set its clock over USB; set it in the camera's menu.")

    def set_clock(self) -> str:
        """Set the camera clock to this computer's time. The one camera-changing action; dry-run aware."""
        name, value = self.clock_entry()
        self.ctx.log(f"Setting the camera clock to this computer's time ({time.strftime('%Y-%m-%d %H:%M:%S')}) "
                     f"via {name}")
        self.set_config(name, value)
        return name

    @staticmethod
    def _name(name: str) -> str:
        if not isinstance(name, str) or not CONFIG_RE.match(name.lstrip("/")) or ".." in name:
            raise BadInput(f"invalid config name: {name!r}")
        return name

