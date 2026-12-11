"""Gadgetry desktop app: GTK 3 (PyGObject, already part of the desktop; nothing to install).

Phones over adb, cameras and MTP phones over PTP/MTP (GIO), GoPros over Open GoPro HTTP, and SD cards / USB drives
over UDisks. The header chip lists everything connected; the sidebar shows the pages for the kind of device picked.
The window shell, hotplug and the Page base class live here; the phone pages in ui/phonepages.py (re-exported here);
camera, GoPro, card and Import pages in ui/devpages.py (imported on first use).

Look: plain GTK 3 + our own CSS and widget patterns (ui/widgets.py, ui/style.css): a device chip in the header, a
green "Preview mode" / red "Live mode" banner, a grouped sidebar, pages made of headings, cards and boxed lists, and
confirmations that say in plain words what will happen with the exact commands one click away.

Low resource use by design:
  * one process, no web server, no browser; about 75-85 MB resident
  * pages are built the first time they're opened and only re-read the device when shown after a change
  * the storage / camera / gopro modules are imported only once a device of that kind may be there (cheap sysfs and
    volume-monitor checks first)
  * nothing polls while idle: adb devices refresh on Rescan or when the window regains focus (at most every 15 s);
    cards, cameras and GoPros arrive through signals (UDisks InterfacesAdded/Removed on D-Bus, the GIO volume
    monitor, the network monitor). The one timer is the GoPro keep-alive, every 3 s while a GoPro is selected
  * device reads run in worker threads so the window never freezes; results come back via GLib.idle_add
Same core and safety model as the CLI: preview (dry run) is on at start, every change goes through the undo log.
"""
from __future__ import annotations

import ctypes
import datetime as dt
import gc
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Gdk, Gio, GLib, Gtk  # noqa: E402

from .. import __version__  # noqa: E402
from ..android import apps, caps, maint  # noqa: E402,F401  (apps: gui.apps in the tests)
from ..library import autoimport  # noqa: E402
from ..android.adbx import (UDEV_FIX, Device, adb_caps, list_devices, mdns_services, no_device_checklist,  # noqa: E402
                            state_help, tcpip, wireless)
from ..common import (PACKAGING_DIR, SOURCE_ROOT, BadInput, Ctx, config_dir, desktop_entry_unsupported, feature_support,  # noqa: E402
                      home, open_with_system, read_json, safe_name, tilde, write_json, self_command)
from ..jobs import JobManager  # noqa: E402
from .widgets import (ActionRow, BoxedList, Group, ListView, button, clear, cls, copy_block, dot, entry,  # noqa: E402
                      esc, follow_system_scheme, hbox, icon, install_style, label, mono_text, page_head, page_layout,
                      pill, scrolled, set_kind, status_page, update_dark, vbox)

APP_ID = "com.amolven.gadgetry"
CONFIG = config_dir() / "gui.json"            # Linux: ~/.config/gadgetry; Windows: %APPDATA%\\Gadgetry; macOS: see common
LOG_MAX_LINES = 4000
GREY = "#77767b"
INSTALLERS = {"com.android.vending": "Play Store", "com.sec.android.app.samsungapps": "Galaxy Store",
              "org.fdroid.fdroid": "F-Droid", "com.aurora.store": "Aurora Store", "com.google.android.packageinstaller":
              "APK file", "com.android.packageinstaller": "APK file", "com.android.shell": "adb"}
JOB_STATES = {"queued": ("Queued", "mute"), "running": ("Running", "info"), "done": ("Done", "ok"),
              "failed": ("Failed", "bad"), "cancelled": ("Stopped", "warn")}


# ---- small helpers -----------------------------------------------------------------------------------------
def fmt_bytes(n) -> str:
    if n is None or n == "":
        return ""
    n, units, i = float(n), ["B", "KB", "MB", "GB", "TB"], 0
    while abs(n) >= 1024 and i < len(units) - 1:
        n /= 1024
        i += 1
    return f"{n:.1f} {units[i]}" if i else f"{n:.0f} B"


def plural(n, word, many=None) -> str:
    return f"{n} {word if n == 1 else (many or word + 's')}"


def spinner_row(text) -> Gtk.Box:
    b = hbox(Gtk.Spinner(active=True), label(text, dim=True), spacing=10)
    b.set_margin_top(6)
    return b


def note(text, kind="warn") -> Gtk.Box:
    n = cls(hbox(icon("dialog-warning-symbolic"), label(text, wrap=True, max_chars=70), spacing=10), "pk-note", kind)
    n.get_children()[0].set_valign(Gtk.Align.START)
    return n


def flat(text, cb, **kw) -> Gtk.Button:
    return button(text, cb, flat=True, **kw)


def patch_age(s):
    """'2026-05-01' -> (date, whole months old) or None."""
    try:
        d = dt.date.fromisoformat((s or "").strip())
    except ValueError:
        return None
    t = dt.date.today()
    return d, max(0, (t.year - d.year) * 12 + t.month - d.month - (1 if t.day < d.day else 0))


def one_ui(v) -> str:
    v = (v or "").strip()
    if not v.isdigit() or len(v) < 5:
        return v
    major, minor, patch = int(v[:-4]), int(v[-4:-2]), int(v[-2:])
    return f"{major}.{minor}" + (f".{patch}" if patch else "")


def file_icon(e) -> str:
    if e["dir"]:
        return "folder-symbolic"
    ext = e["name"].rsplit(".", 1)[-1].lower() if "." in e["name"] else ""
    for names, ic in ((("jpg", "jpeg", "png", "gif", "webp", "heic", "dng"), "image-x-generic-symbolic"),
                      (("mp4", "mkv", "webm", "3gp", "mov"), "video-x-generic-symbolic"),
                      (("mp3", "m4a", "ogg", "opus", "flac", "wav", "aac"), "audio-x-generic-symbolic"),
                      (("apk", "apks", "xapk", "zip", "7z", "gz", "tar"), "package-x-generic-symbolic"),
                      (("pdf", "txt", "md", "doc", "docx", "odt", "json", "csv"), "text-x-generic-symbolic")):
        if ext in names:
            return ic
    return "text-x-generic-symbolic"


_LIBC: list = []


def trim_memory():
    """Hand freed heap back to the OS. glibc keeps it after the worker threads' reads (about 10 MB once every page
    has loaded); called once when the app goes idle, never on a timer loop."""
    if not sys.platform.startswith("linux"):
        return
    try:
        if not _LIBC:
            _LIBC.append(ctypes.CDLL("libc.so.6"))
        gc.collect()
        _LIBC[0].malloc_trim(0)
    except (OSError, AttributeError):
        pass


def skin_label(cp) -> str:
    """'One UI 6.1 · Android 14' from the capability probe (no skin name on stock Android)."""
    if cp is None:
        return ""
    skin = "" if cp.skin == "stock" else f"{cp.skin} {cp.skin_version}".strip()
    return " · ".join(x for x in (skin, f"Android {cp.release}" if cp.release else "") if x)


def user_label(u) -> str:
    """'Owner', 'Dual Messenger', 'Secure Folder', 'Work profile', or the user's own name."""
    kind = u.get("kind") or "user"
    if kind in ("user", "guest"):
        return u.get("name") or kind.capitalize()
    return kind[0].upper() + kind[1:]


def uad():
    """gadgetry.android.uadimport, imported on first use: it pulls in urllib/ssl (several MB) that nothing else needs."""
    from ..android import uadimport
    return uadimport


def uad_oem_profile(cp, ids) -> str | None:
    """The imported UAD-ng profile for this phone's maker among `ids` ('uad-oem-xiaomi' for a Redmi), if any."""
    if cp is None:
        return None
    for n in (cp.manufacturer, cp.brand, cp.family):
        n = (n or "").strip().lower().split(" ")[0]
        if n and f"uad-oem-{n}" in ids:
            return f"uad-oem-{n}"
    return None


def pick_profile(profs: dict, cp, manu: str = "") -> str | None:
    """The debloat profile for this phone: a built-in one for its maker, else an imported UAD-ng list for that
    maker, else the generic one."""
    names = [n.lower() for n in ((cp.manufacturer, cp.brand) if cp else (manu,)) if n]
    builtin = {k: p for k, p in profs.items() if not k.startswith("uad-")}
    for n in names:
        if n in builtin:
            return n
        hit = next((k for k, p in builtin.items() if (p.get("vendor") or "").lower() == n), None)
        if hit:
            return hit
    return uad_oem_profile(cp, profs) or ("generic" if "generic" in profs else None)


TRIVIAL_NOTES = ("transient", "cache only", "APK saved for restore", "irreversible")


def result_messages(res) -> tuple[list[str], list[str]]:
    """(problems, notes) worth showing after a job: each refusal once, with how many items it hit (a blocked
    install switch skips every later app with the same reason), and notes such as "disabled instead"."""
    if not isinstance(res, dict):
        return [], []
    noun = "files" if "copied" in res else "settings" if "errors" in res else "apps"
    blocked = res.get("blocked")
    reasons = set(blocked.values()) if isinstance(blocked, dict) else {blocked} if blocked else set()
    whys = [r.get("why") or r.get("error") for r in (res.get("failed") or []) if isinstance(r, dict)]
    whys += [r.get("why") for r in (res.get("results") or []) if isinstance(r, dict) and not r.get("ok")]
    whys += list((res.get("errors") or {}).values())
    reasons |= {w for w in whys if w}
    count: dict[str, int] = {}
    for w in whys:
        if w:
            count[w] = count.get(w, 0) + 1
    skipped = res.get("skipped")
    for r in skipped if isinstance(skipped, list) else []:      # an import's "skipped" is a count
        if isinstance(r, dict) and r.get("reason") in reasons:
            count[r["reason"]] = count.get(r["reason"], 0) + 1
    for w in reasons:
        count.setdefault(w, 1)
    if res.get("why"):
        count[res["why"]] = 1
    for m in res.get("problems") or []:
        count[m] = 1
    notes: dict[str, int] = {}
    for r in list(res.get("done") or []) + [x for x in (res.get("results") or []) if isinstance(x, dict) and x.get("ok")]:
        n = r.get("note") if isinstance(r, dict) else None
        if n and not n.startswith(TRIVIAL_NOTES):
            notes[n] = notes.get(n, 0) + 1

    def fmt(d):
        return [m + (f" ({n} {noun})" if n > 1 else "") for m, n in d.items()]
    return fmt(count), fmt(notes)


def help_widgets(d, on_copied=None) -> list:
    """What a not-ready device's state means and how to fix it; a udev rule comes as a copyable command."""
    h = d.get("help") or state_help(d.get("state") or "")
    if not h:
        return []
    if UDEV_FIX in h:
        lines = [ln.strip() for ln in h.splitlines() if ln.strip() and UDEV_FIX not in ln]
        out = [label(lines[0], wrap=True, max_chars=60), copy_block(UDEV_FIX, on_copied)]
        if len(lines) > 1:
            out.append(label(" ".join(lines[1:]), wrap=True, css="pk-caption", max_chars=60))
        return out
    return [label(h, wrap=True, max_chars=60)]


STATE_TITLES = {"unauthorized": "Allow USB debugging on the phone", "authorizing": "Allow USB debugging on the phone",
                "no permissions": "Linux can't open the phone", "offline": "The phone is offline",
                "recovery": "The phone is in recovery", "sideload": "The phone is in recovery",
                "rescue": "The phone is in rescue mode", "bootloader": "The phone is in the bootloader",
                "connecting": "Still connecting…"}
STATE_SHORT = {"unauthorized": "waiting for permission", "authorizing": "waiting for permission",
               "no permissions": "needs a udev rule", "offline": "offline", "connecting": "connecting"}
if os.name == "nt":                                   # the same adb state means a missing USB driver there
    STATE_TITLES["no permissions"] = "Windows can't open the phone"
    STATE_SHORT["no permissions"] = "needs a USB driver"


# ---- cameras, GoPros, cards: cheap checks before their modules are imported ---------------------------------------
USB_NET_DRIVERS = ("cdc_ncm", "rndis_host", "cdc_ether")      # a GoPro in GoPro Connect mode (gopro.USB_DRIVERS)
UDISKS = "org.freedesktop.UDisks2"
KIND_ICONS = {"phone": "phone-symbolic", "camera": "camera-photo-symbolic", "gopro": "camera-video-symbolic",
              "card": "media-flash-symbolic", "drive": "drive-removable-media-symbolic", "mtp": "phone-symbolic"}


def _read(path) -> str:
    try:
        return Path(path).read_text().strip()
    except OSError:
        return ""


def _if_addr(ifname: str) -> str:
    """IPv4 address of one interface (SIOCGIFADDR), "" if none."""
    import fcntl
    import socket
    import struct
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as so:
        try:
            raw = fcntl.ioctl(so.fileno(), 0x8915, struct.pack("256s", ifname[:15].encode()))
        except OSError:
            return ""
    return socket.inet_ntoa(raw[20:24])


class Hotplug:
    """How the window notices cards, cameras and GoPros. storage / camera / gopro are only imported once these say
    such a device may be there. Tests swap them for fakes (and turn `watch` off: no real D-Bus or network signals)."""
    watch = True

    @staticmethod
    def volume_monitor():
        return Gio.VolumeMonitor.get()

    @staticmethod
    def cards_possible() -> bool:
        """A block device on USB/SD/MMC or with removable media (sysfs only)."""
        try:
            names = os.listdir("/sys/block")
        except OSError:
            return True
        for n in names:
            if n.startswith(("loop", "zram", "ram", "dm-", "md", "sr", "nbd", "nvme")):
                continue
            if n.startswith("mmcblk") or _read(f"/sys/block/{n}/removable") == "1" or \
                    "/usb" in os.path.realpath(f"/sys/block/{n}"):
                return True
        return False

    @staticmethod
    def cameras_possible(monitor) -> bool:
        """A PTP or MTP volume or mount in the GIO volume monitor."""
        roots = []
        for v in monitor.get_volumes():
            r = v.get_activation_root()
            roots.append(r.get_uri() if r else "")
        roots += [m.get_root().get_uri() for m in monitor.get_mounts()]
        return any(r.startswith(("gphoto2://", "mtp://")) for r in roots)

    @staticmethod
    def gopro_possible() -> bool:
        """A USB network device of the kind a GoPro makes, or an address on a GoPro network. Linux reads sysfs
        here; Windows and macOS have no sysfs, so the check (ipconfig / ifconfig, a process) runs in the scan's
        worker thread instead (scan_gopros)."""
        if not sys.platform.startswith("linux"):
            return True
        try:
            names = os.listdir("/sys/class/net")
        except OSError:
            return False
        for n in names:
            if os.path.basename(os.path.realpath(f"/sys/class/net/{n}/device/driver")) in USB_NET_DRIVERS:
                return True
            a = _if_addr(n)
            if a.startswith("10.5.5.") or re.match(r"^172\.2\d\.1\d\d\.", a):
                return True
        return False


def support(kind: str) -> tuple[bool, str]:
    """common.feature_support, except that on Linux it never imports storage / camera just to ask (they're
    imported only once such a device may be there); the scans report their own errors there, as before."""
    if sys.platform.startswith("linux") and f"{__package__.rpartition('.')[0]}.devices.{kind}" not in sys.modules:
        return True, ""
    return feature_support(kind)


def camera_backend() -> str:
    """camera.default_backend() without importing camera.py on a plain Linux start (gvfs, imported on demand)."""
    if sys.platform.startswith("linux") and not os.environ.get("GADGETRY_CAMERA_BACKEND"):
        return "gvfs"
    from ..devices import camera
    return camera.default_backend()


def devpages():
    """ui/devpages.py (camera, GoPro, card and Import pages), imported the first time such a device is picked."""
    from . import devpages as dp
    return dp


def autopage():
    """ui/autopage.py (the Automations page), imported when the sidebar is first filled."""
    from . import autopage as ap
    return ap


START_PAGES = {"automations": lambda: autopage().AutomationsPage}     # gadgetry gui --page NAME


def usb_port_of(devpath: str | None) -> str:
    """adb's `usb:1-4` -> the /dev/bus/usb/BBB/DDD node gvfs reports for the same USB device ('' if unknown)."""
    if not devpath or not re.fullmatch(r"[\d.-]+", devpath):
        return ""
    try:
        base = Path("/sys/bus/usb/devices") / devpath
        return f"/dev/bus/usb/{int((base / 'busnum').read_text()):03d}/{int((base / 'devnum').read_text()):03d}"
    except (OSError, ValueError):
        return ""


def card_volume(drive):
    """The volume of a card the pages work with: the mounted one, else the first mountable one."""
    vols = (drive or {}).get("volumes") or []
    return next((v for v in vols if v.get("mounts")), None) or next((v for v in vols if v.get("mountable")), None)


def card_kind(drive) -> str:
    return "card" if (drive.get("media") or "").startswith("flash") or drive.get("media_removable") else "drive"


def devkey_kind(k: str) -> str:
    return ("card" if k.startswith("storage-") else "import" if k.startswith("media-") else
            "gopro" if k.startswith("gopro-") else "phone")


DEVKEY_WORDS = {"card": "Card or drive", "import": "Imports from", "gopro": "GoPro", "phone": "Phone"}


# ---- pages ----------------------------------------------------------------------------------------------------
class Page(Gtk.Stack):
    """Built on first show; refresh() re-reads when the page is shown while stale (device changed, job done)."""
    title = ""
    subtitle = ""
    icon = ""
    group = "PHONE"
    needs_device = True
    feature = None                       # caps feature this page needs; greyed out with the reason when missing

    def __init__(self, app: "GadgetryWindow"):
        super().__init__()
        self.app = app
        self._built = False
        self.stale = True
        self._empty = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        looking = spinner_row("Looking for phones…")
        looking.set_halign(Gtk.Align.CENTER)
        looking.set_valign(Gtk.Align.CENTER)
        self._empty.pack_start(looking, True, True, 0)
        self.add_named(self._empty, "empty")

    @property
    def serial(self):
        return self.app.serial

    def same_phone(self, cb):
        """cb for app.bg(), dropped if another phone or Android user was picked meanwhile: a late answer about the
        old phone must not fill a page whose buttons now act on the new one."""
        key = (self.serial, self.app.user)
        return lambda r: cb(r) if (self.serial, self.app.user) == key else None

    def activate(self):
        if self.needs_device and not self.serial:
            self._show_empty()
            return
        if self.serial and not self.app.cp_ready:          # one capability probe first, then every page
            if self.needs_device:
                self._show_in_empty(spinner_row("Reading the phone…"), center=True)
                return
        why = self.feature and self.serial and self.app.why_not(self.feature)
        if why:
            self._show_in_empty(status_page("action-unavailable-symbolic", f"{self.title} isn't available here",
                                            why[0].upper() + why[1:] + "."))
            return
        self._show_main()

    def _show_main(self):
        if not self._built:
            self._built = True
            main = self.build()
            self.add_named(main, "main")
            main.show_all()
            self.after_build()
            self.caps_changed()
        self.set_visible_child_name("main")
        if self.stale:
            self.stale = False
            self.refresh()

    def _show_in_empty(self, w, center=False):
        clear(self._empty)
        if center:
            w.set_halign(Gtk.Align.CENTER)
            w.set_valign(Gtk.Align.CENTER)
            self._empty.pack_start(w, True, True, 0)
        else:
            sw = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
            sw.add(w)
            self._empty.pack_start(sw, True, True, 0)
        self._empty.show_all()
        self.set_visible_child_name("empty")

    def _show_empty(self):
        self._show_in_empty(self.app.no_phone_page())

    def caps_changed(self):
        """The phone's capabilities or the Android user changed: grey out what doesn't apply (built pages only)."""

    def layout(self, *kids, actions=(), fill=None, footer=None, scroll=True, title=None, subtitle=None):
        head, self.head_title, self.head_sub = page_head(title or self.title, subtitle or self.subtitle, actions)
        self.view = page_layout(head, *kids, fill=fill, footer=footer, scroll=scroll)
        return self.view

    def build(self) -> Gtk.Widget:
        raise NotImplementedError

    def after_build(self):
        pass

    def refresh(self):
        pass


# ---- main window ----------------------------------------------------------------------------------------------
class GadgetryWindow(Gtk.ApplicationWindow):
    def __init__(self, application):
        super().__init__(application=application, title="Gadgetry")
        self.cfg = read_json(CONFIG, {}) or {}
        self.set_default_size(*self.cfg.get("size", (1180, 800)))
        self.icon = app_icon_name()
        self.set_icon_name(self.icon)
        self.jobs = JobManager()
        self.devices: list[dict] = []
        self.dev_info: dict[str, dict] = {}
        self.adbcaps: dict = {}                                # this laptop's adb (adbx.adb_caps)
        self.host: dict = {}                                   # caps.host_info(): version mismatch etc.
        self.cp = None                                         # caps.Caps of the selected phone, None if unknown
        self.cp_ready = True                                   # False while the selected phone is being probed
        self.user = 0                                          # Android user the Apps / APK pages act on
        self._user_btns: list = []
        self.serial = ""
        self._last_scan = 0.0
        self._job = None
        self._job_last = 0
        self._job_done_cb = None
        self._tick = None
        self._toast_id = None
        self._trim_id = None
        self.inflight = 0                                      # background reads not yet delivered
        # every kind of device: which one the sidebar is showing, and what's connected
        self.kind = "phone"                                    # phone | card | camera | gopro
        self.cards: list[dict] = []                            # storage.list_removable()
        self.cards_error = ""
        self.cameras: list = []                                # camera.CameraDevice (cameras, MTP phones/GoPros)
        self.gopros: list[dict] = []                           # gopro.discover() cameras that answered
        self.gopro_hints: list[str] = []
        self.card_id = self.camera_id = self.gopro_addr = ""
        self.gp = None                                         # gopro.GoPro client of the selected GoPro
        self.keepalive_ok = None                               # last keep-alive answered (None: not running)
        self._ka_id = None
        self._ka_busy = False
        self._adb_scanned = False
        self._seen: set = set()
        self._debounce: dict[str, int] = {}
        self._watch_ids: list = []
        self.vmon = None
        self._card_stop = None                                 # storage.watch()'s stop (macOS/Windows), see below
        self._cam_busy = False                                 # a wpd/gphoto2 camera listing is running
        self.auto = autoimport.Tracker()                       # automatic imports done during this connection
        self.transfer_trouble: dict[str, str] = {}             # camera id -> last MTP/PTP trouble (ui/mtphelp.py)

        install_style()
        self._scheme = follow_system_scheme()
        st = Gtk.Settings.get_default()
        self._theme_ids = [st.connect(f"notify::{p}", lambda *_: GLib.idle_add(update_dark, self))
                           for p in ("gtk-theme-name", "gtk-application-prefer-dark-theme")]
        self.connect("realize", lambda *_: update_dark(self))
        self.connect("destroy", lambda *_: [st.disconnect(i) for i in self._theme_ids])

        self.set_titlebar(self._header())
        self._actions()

        # safety banner
        self.banner_icon = icon("security-high-symbolic")
        self.banner_lbl = label("", markup=True, wrap=True, max_chars=200)
        self.banner = cls(hbox(self.banner_icon, spacing=10), "pk-banner", "safe")
        self.banner.pack_start(self.banner_lbl, True, True, 0)
        self._mode_changed()
        self.host_lbl = label("", wrap=True, max_chars=200, selectable=True)
        self.host_banner = cls(hbox(icon("dialog-warning-symbolic"), spacing=10), "pk-banner", "warn")
        self.host_banner.pack_start(self.host_lbl, True, True, 0)
        self.host_banner.set_no_show_all(True)

        # sidebar + pages
        self.stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.NONE)
        self.pages = {}
        for c in PAGES:
            self.page(c)
        self._stack_handler = self.stack.connect("notify::visible-child", lambda *_: self._page_shown())
        body = Gtk.Box()
        body.pack_start(self._sidebar(), False, False, 0)
        body.pack_start(self.stack, True, True, 0)

        # job log panel
        self.job_state = pill("", "info")
        self.job_dry = pill("Preview", "ok")
        self.job_title = label("", css="pk-group-title", ellipsize=True)
        self.job_stop = button("Stop", self._stop_job, style="destructive-action")
        self.log_view = mono_text("")
        self.log_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self.log_buf = self.log_view.get_buffer()
        self.log_end = self.log_buf.create_mark("end", self.log_buf.get_end_iter(), False)
        self.log_scroll = scrolled(self.log_view, min_h=120)
        head = hbox(self.job_state, self.job_dry, spacing=8)
        head.pack_start(self.job_title, True, True, 0)
        head.pack_end(button("", self._close_log, icon="window-close-symbolic", tooltip="Hide log", flat=True),
                      False, False, 0)
        head.pack_end(self.job_stop, False, False, 0)
        self.job_result = cls(vbox(spacing=6), "pk-result")         # refusals / notes from the job's result
        self.log_panel = cls(vbox(head, self.job_result, spacing=8), "pk-logpanel")
        self.log_panel.pack_start(cls(vbox(self.log_scroll, spacing=0), "pk-logframe"), True, True, 0)
        self.log_panel.set_no_show_all(True)

        # toast overlay (over the pages only, so it never covers the job log)
        self.toast_lbl = label("", wrap=True, max_chars=80)
        self.toast_btn = cls(Gtk.Button(relief=Gtk.ReliefStyle.NONE), "pk-toast-btn")
        self.toast_btn.connect("clicked", lambda *_: self._toast_action())
        self.toast_btn.set_no_show_all(True)
        self._toast_cb = None
        self.toast_box = cls(hbox(self.toast_lbl, self.toast_btn, spacing=12), "pk-toast")
        self.toast_rev = Gtk.Revealer(transition_type=Gtk.RevealerTransitionType.CROSSFADE, halign=Gtk.Align.CENTER,
                                      valign=Gtk.Align.END, margin_bottom=74)      # clear of the action bars
        self.toast_rev.add(self.toast_box)
        self.toast_rev.set_no_show_all(True)
        self.toast_rev.connect("notify::child-revealed",
                               lambda r, _p: r.get_child_revealed() or r.hide())   # fully gone when faded out
        ov = Gtk.Overlay()
        ov.add(body)
        ov.add_overlay(self.toast_rev)
        ov.set_overlay_pass_through(self.toast_rev, True)
        paned = Gtk.Paned(orientation=Gtk.Orientation.VERTICAL)
        paned.pack1(ov, True, False)
        paned.pack2(self.log_panel, False, True)
        self.paned = paned

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        root.pack_start(self.banner, False, False, 0)
        root.pack_start(self.host_banner, False, False, 0)
        root.pack_start(paned, True, True, 0)
        self.add(root)

        self.connect("key-press-event", self._keys)
        self.connect("focus-in-event", lambda *_: self._focus())
        self.connect("delete-event", lambda *_: self._quit())
        self.connect("destroy", lambda *_: self._unwatch())
        self.show_all()
        self._watch()
        self._update_chip()
        self.rescan(first=True)
        self.open_start_page(os.environ.get("GADGETRY_START_PAGE"))

    def open_start_page(self, name):
        """`gadgetry gui --page automations` (the tray's "Edit automations…"): open that page first."""
        make = START_PAGES.get((name or "").strip().lower())
        if make is None:
            if name:
                print(f"gadgetry: no page {name!r} (known: {', '.join(START_PAGES)})", file=sys.stderr)
            return None
        c = make()
        self.goto(c)
        return self.page(c)

    # ---- chrome ----
    def _header(self):
        hb = Gtk.HeaderBar(show_close_button=True, title="Gadgetry")
        if sys.platform == "darwin":                        # window buttons on the left, as macOS has them
            hb.set_decoration_layout("close,minimize,maximize:")
        hb.pack_start(button("", self.rescan, icon="view-refresh-symbolic", tooltip="Rescan devices (Ctrl+R)"))
        self.chip_dot = dot()
        self.chip_name = label("No phone", css="pk-devname", ellipsize=True, max_chars=24)
        self.chip_sub = label("", css="pk-devsub", ellipsize=True, max_chars=34)
        self.chip = cls(Gtk.MenuButton(tooltip_text="Device: switch, or connect one"), "pk-devchip")
        self.chip_icon = icon("phone-symbolic")
        self.chip.add(hbox(self.chip_dot, self.chip_icon, self.chip_name, self.chip_sub, icon("pan-down-symbolic"),
                           spacing=8))
        self.dev_pop = Gtk.Popover()
        self.dev_menu = vbox(spacing=10, border=12)
        self.dev_menu.set_size_request(420, -1)
        sw = scrolled(self.dev_menu, max_h=620, vexpand=False)
        sw.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        sw.set_min_content_width(444)
        acts = hbox(button("Rescan", lambda: (self.dev_pop.popdown(), self.rescan())),
                    button("Phone over Wi-Fi…", lambda: (self.dev_pop.popdown(), self.show_wireless())),
                    button("Find a GoPro…", lambda: (self.dev_pop.popdown(), self.find_gopro())), spacing=8)
        acts.set_border_width(12)
        acts.set_margin_top(0)
        outer = vbox(sw, acts, spacing=0)
        outer.show_all()                                    # a popover's child isn't reached by the window's show_all
        self.dev_pop.add(outer)
        self.chip.set_popover(self.dev_pop)
        self.dev_pop.connect("show", lambda *_: (self._card_watch_update(), camera_backend() != "gvfs" and
                                                  self.scan_cameras()))
        self.dev_pop.connect("closed", lambda *_: self._card_watch_update())
        hb.set_custom_title(self.chip)
        menu = Gio.Menu()
        menu.append("Keyboard shortcuts", "win.shortcuts")
        if sys.platform.startswith("linux"):                # Windows/macOS: the installer / the .app does it
            menu.append("Add Gadgetry to the app menu", "win.install-desktop")
        menu.append("About Gadgetry", "win.about")
        hb.pack_end(Gtk.MenuButton(menu_model=menu, image=icon("open-menu-symbolic"), tooltip_text="Menu"))
        hb.pack_end(button("", self.show_jobs, icon="document-open-recent-symbolic", tooltip="Recent jobs"))
        self.mode_lbl = label("Preview only", css="pk-modelabel")
        self.live_switch = cls(Gtk.Switch(active=False, valign=Gtk.Align.CENTER), "pk-live")
        self.live_switch.set_tooltip_text("Off: preview only (list the commands, change nothing). "
                                          "On: Live, apply changes to the device.")
        self.live_switch.connect("notify::active", lambda *_: self._mode_changed())
        hb.pack_end(hbox(self.mode_lbl, self.live_switch, spacing=8))
        self.hb = hb
        return hb

    def _actions(self):
        for name, cb in (("shortcuts", self.show_shortcuts), ("install-desktop", self._install_desktop),
                         ("about", self.show_about)):
            a = Gio.SimpleAction.new(name, None)
            a.connect("activate", lambda *_a, cb=cb: cb())
            self.add_action(a)

    def _sidebar(self):
        side = cls(Gtk.Box(orientation=Gtk.Orientation.VERTICAL), "pk-side")
        side.set_size_request(220, -1)
        t = label("Gadgetry", css="pk-side-title")
        t.set_margin_top(16)
        t.set_margin_start(18)
        s = label("Phones, cameras & cards", css="pk-side-sub")
        s.set_margin_start(18)
        s.set_margin_bottom(4)
        self.nav = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE)
        self.nav_rows = {}
        self._nav_handler = self.nav.connect("row-selected", self._nav_selected)
        self._fill_nav()
        sw = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
        sw.add(self.nav)
        self.side_foot = label("", css="pk-caption", wrap=True)
        for m in ("start", "end"):
            getattr(self.side_foot, f"set_margin_{m}")(18)
        self.side_foot.set_margin_bottom(12)
        for w, exp in ((t, False), (s, False), (sw, True), (self.side_foot, False)):
            side.pack_start(w, exp, exp, 0)
        return side

    def nav_groups(self):
        """[(section, [page classes])] for the kind of device picked."""
        auto = [("AUTOMATIONS", [autopage().AutomationsPage])]          # whatever device is on show
        if self.kind == "phone":
            return [(g, [c for c in PAGES if c.group == g]) for g in GROUPS] + auto
        return devpages().nav_groups(self) + auto

    def nav_pages(self) -> list:
        return [c for _g, cs in self.nav_groups() for c in cs]

    def _fill_nav(self):
        """Rebuild the sidebar for the current kind of device (phone pages, or a card's / camera's / GoPro's)."""
        with self.nav.handler_block(self._nav_handler):
            clear(self.nav)
            self.nav_rows = {}
            for g, classes in self.nav_groups():
                h = cls(Gtk.ListBoxRow(selectable=False, activatable=False), "pk-side-head")
                h.add(label(g, css="pk-section"))
                self.nav.add(h)
                for c in classes:
                    self.page(c)
                    r = Gtk.ListBoxRow()
                    r.page_cls = c
                    r.add(hbox(icon(c.icon), label(c.title), spacing=12))
                    self.nav.add(r)
                    self.nav_rows[c] = r
            self.nav.show_all()
            cur = self.stack.get_visible_child() if self.pages else None
            row = self.nav_rows.get(type(cur)) or next(iter(self.nav_rows.values()), None)
            if row is not None:
                self.nav.select_row(row)
        if self.kind == "phone":
            for c, row in self.nav_rows.items():
                why = c.feature and self.serial and self.why_not(c.feature)
                row.set_sensitive(not why)
                row.set_tooltip_text(why and why[0].upper() + why[1:] or None)

    def page(self, c):
        """The page of class c, created (not built) on first use."""
        p = self.pages.get(c)
        if p is None:
            p = self.pages[c] = c(self)
            self.stack.add_named(p, c.__name__)
            p.show_all()
        return p

    def _nav_selected(self, _lb, row):
        if row is not None and hasattr(row, "page_cls"):
            self.stack.set_visible_child(self.page(row.page_cls))

    def goto(self, page_cls, **kw):
        self.stack.set_visible_child(self.page(page_cls))
        if kw.get("profile") and page_cls is DebloatPage and self.serial:
            self.pages[DebloatPage].select_profile(kw["profile"])

    # ---- threads ----
    def bg(self, fn, ok, err=None):
        """Run fn() in a worker thread; ok(result) / err(exc) run on the GTK thread."""
        self.inflight += 1

        def deliver(cb, val):
            self.inflight -= 1
            cb(val)
            if not self.inflight:
                self._idle_trim()
            return False

        def run():
            try:
                r = fn()
            except Exception as e:                                    # noqa: BLE001
                GLib.idle_add(deliver, err or (lambda x: self.toast(str(x), True)), e)
                return
            GLib.idle_add(deliver, ok, r)
        threading.Thread(target=run, daemon=True).start()

    def _idle_trim(self):
        """Trim the heap 3 s after the last background read or job (one-shot; restarted by new activity)."""
        if self._trim_id:
            GLib.source_remove(self._trim_id)

        def run():
            self._trim_id = None
            if not self.inflight and (self._job is None or self._job.done):
                trim_memory()
            return False
        self._trim_id = GLib.timeout_add_seconds(3, run)

    # ---- config ----
    def save_cfg(self):
        try:
            write_json(CONFIG, self.cfg)
        except OSError:
            pass

    def apk_folder(self) -> str:
        f = self.cfg.get("apk_folder")
        if f and Path(f).is_dir():
            return f
        d = home() / "apks"
        try:
            d.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        return str(d)

    def _quit(self):
        w, h = self.get_size()
        self.cfg["size"] = [w, h]
        self.save_cfg()
        self.jobs.stop_all()
        maint.scrcpy_stop_all()
        self._unwatch()
        return False

    # ---- devices ----
    def rescan(self, first=False, adb_only=False):
        """adb devices, and (unless adb_only) cards, cameras and GoPros too: the Rescan button and Ctrl+R."""
        self._last_scan = time.monotonic()
        if not adb_only:
            self.scan_cards()
            self.scan_cameras()
            self.scan_gopros()

        def work():
            ac = adb_caps() if first or not self.adbcaps else self.adbcaps
            devs = list_devices()
            return ac, devs, caps.host_info()            # after list_devices: it reads that call's stderr
        self.bg(work, self._devices_loaded, lambda e: self.toast(f"adb: {e}", True))

    def _focus(self):
        if time.monotonic() - self._last_scan > 15:
            self.rescan(adb_only=True)                 # the other kinds come by signal
        return False

    def _devices_loaded(self, r):
        self.adbcaps, self.devices, self.host = r
        self._adb_scanned = True
        self._merge_mtp()
        ready = [d["serial"] for d in self.devices if d.get("usable", d.get("state") == "device")]
        want = self.serial or self.cfg.get("serial", "")
        new = want if want in ready else (ready[0] if ready else "")
        ac, host = self.adbcaps or {}, self.host or {}
        self.side_foot.set_text(f"adb {ac.get('version') or '?'}" + ("" if ac.get("ok", True) else " · not working")
                                + (" · old" if host.get("note") else ""))
        self.side_foot.set_tooltip_text(" ".join(x for x in (host.get("path"), host.get("note")) if x) or None)
        self.host_lbl.set_markup(f"<b>adb problem:</b> {esc(host['problem'])}" if host.get("problem") else "")
        if host.get("problem"):
            self.host_banner.set_no_show_all(False)
            self.host_banner.show_all()
        else:
            self.host_banner.hide()
        if new != self.serial:
            self._set_serial(new)
        else:
            if new:
                self._probe(new)
            self._update_chip()
            self._page_shown()
        self._devices_changed()

    def device_name(self, serial):
        d = next((x for x in self.devices if x["serial"] == serial), {})
        return self.dev_info.get(serial, {}).get("name") or (d.get("model") or "").replace("_", " ")

    def set_device_info(self, serial, **kw):
        self.dev_info.setdefault(serial, {}).update({k: v for k, v in kw.items() if v})
        self._update_chip()

    def why_not(self, feature):
        """None when the selected phone (and this laptop's adb) can do it, else the reason to show."""
        if self.cp is not None:
            return self.cp.why_not(feature)
        if feature == "pair" and self.adbcaps and not self.adbcaps.get("pair"):
            return "needs platform-tools 30+ on this laptop (this adb has no 'pair'); set GADGETRY_ADB"
        return None

    def _probe(self, s):
        """caps.get(refresh=True) in the background: one adb round-trip; pages wait for the first one."""
        def done(c):
            if s != self.serial:
                return
            self.cp = c if c is not None and c.sdk else None
            self.cp_ready = True
            if self.cp is None or not self.cp.user(self.user) or self.cp.user(self.user).get("locked"):
                self.user = 0
            self._update_chip()
            self._apply_caps()
            self._page_shown()
        self.bg(lambda: caps.get(Device(s), refresh=True), done, lambda _e: done(None))

    def _apply_caps(self):
        for c, row in self.nav_rows.items():
            why = c.feature and self.serial and self.why_not(c.feature)
            row.set_sensitive(not why)
            row.set_tooltip_text(why and why[0].upper() + why[1:] or None)
        self._update_user_buttons()
        for p in self.pages.values():
            if p._built:
                p.caps_changed()

    # ---- Android users (owner, work profile, Dual Messenger, Secure Folder) ----
    def user_info(self, uid):
        return (self.cp.user(uid) if self.cp else None) or {"id": uid, "name": "", "kind": "owner" if not uid
                                                             else "user"}

    def set_user(self, uid) -> bool:
        """Switch the Android user the Apps and APK pages act on. A locked user (Secure Folder) is refused."""
        if self.cp is not None:
            try:
                self.cp.check_user(uid)
            except caps.UserLocked as e:
                self.toast(str(e)[0].upper() + str(e)[1:], True)
                return False
        if uid != self.user:
            self.user = uid
            self._update_chip()
            self._apply_caps()
            self.mark_stale(AppsPage, ApkPage)
        return True

    def user_rows(self, on_pick):
        lb = BoxedList()
        for u in (self.cp.users if self.cp else []):
            locked = bool(u.get("locked"))
            sub = f"user {u['id']}" + (f" · {u['name']}" if u.get("name") and u["name"] != user_label(u) else "")
            if locked:
                try:
                    self.cp.check_user(u["id"])
                except caps.UserLocked as e:
                    sub += f" · locked: {str(e).split(': ', 1)[-1]}"
            row = ActionRow(user_label(u), sub, prefix="avatar-default-symbolic" if not locked else
                            "changes-prevent-symbolic", chevron=False,
                            suffix=[icon("object-select-symbolic")] if u["id"] == self.user else (),
                            on_activate=None if locked else (lambda uid=u["id"]: on_pick(uid)))
            row.set_sensitive(not locked)
            lb.add(row)
        return lb

    def user_button(self) -> Gtk.MenuButton:
        """A compact "Owner ▾" picker, shown only when the phone has more than one Android user."""
        lbl = label("")
        mb = Gtk.MenuButton(tooltip_text="Android user (work profile, dual apps, …) these actions apply to")
        mb.add(hbox(icon("system-users-symbolic"), lbl, icon("pan-down-symbolic"), spacing=6))
        pop = Gtk.Popover()
        box = vbox(spacing=8, border=10)
        box.set_size_request(340, -1)
        pop.add(box)
        mb.set_popover(pop)

        def fill(*_):
            clear(box)
            box.pack_start(label("Android user", css="pk-group-title"), False, False, 0)
            box.pack_start(self.user_rows(lambda uid: (pop.popdown(), self.set_user(uid))), False, False, 0)
            box.show_all()
        pop.connect("show", fill)
        mb.user_lbl = lbl
        mb.set_no_show_all(True)
        self._user_btns.append(mb)
        self._update_user_buttons()
        return mb

    def _update_user_buttons(self):
        multi = self.cp is not None and len(self.cp.users) > 1
        for mb in self._user_btns:
            mb.user_lbl.set_text(user_label(self.user_info(self.user)))
            mb.set_no_show_all(not multi)                     # show_all() skips a no_show_all widget
            if multi:
                mb.show_all()
            else:
                mb.hide()

    def _update_chip(self):
        cur = self.current()
        k = self.kind
        if k != "phone" and cur is not None:
            name, sub, ic = self.thing_text(k, cur)
            self.chip_name.set_text(name)
            self.chip_sub.set_text(sub)
            self.chip_icon.set_from_icon_name(ic, Gtk.IconSize.BUTTON)
            set_kind(self.chip_dot, "ok")
            self._fill_device_menu()
            return
        self.chip_icon.set_from_icon_name("phone-symbolic", Gtk.IconSize.BUTTON)
        d = next((x for x in self.devices if x["serial"] == self.serial), None)
        if d:
            inf = self.dev_info.get(self.serial, {})
            self.chip_name.set_text(self.device_name(self.serial) or self.serial)
            self.chip_sub.set_text(" · ".join(x for x in (
                skin_label(self.cp) or (f"Android {inf['android']}" if inf.get("android") else ""),
                user_label(self.user_info(self.user)) if self.user else "",
                "Wi-Fi" if d.get("wireless") else "USB") if x))
            set_kind(self.chip_dot, "ok")
        else:
            waiting = [x for x in self.devices if not x.get("usable", x.get("state") == "device")]
            others = len(self.cards) + len(self.cameras) + len(self.gopros)
            self.chip_name.set_text("No phone" if waiting or others else "No device")
            st = waiting[0].get("state") if waiting else ""
            self.chip_sub.set_text(STATE_SHORT.get(st, st) if waiting else
                                   f"{plural(others, 'other device')} connected" if others else "connect by USB")
            set_kind(self.chip_dot, "warn" if waiting else "")
        self._fill_device_menu()

    def thing_text(self, kind, t) -> tuple[str, str, str]:
        """(name, details, icon name) of a connected card, camera or GoPro, for the chip and the picker."""
        if kind == "card":
            v = card_volume(t)
            name = (v or {}).get("label") or t["label"]
            fs = {"vfat": "FAT32", "exfat": "exFAT", "ntfs": "NTFS"}.get((v or {}).get("fstype"), (v or {}).get("fstype"))
            sub = " · ".join(x for x in (t["label"] if name != t["label"] else "", fs, t["device"],
                                         "" if t.get("media_available") else "empty slot") if x)
            return name, sub, KIND_ICONS[card_kind(t)]
        if kind == "camera":
            what = {"camera": "Camera", "phone": "Phone, files only (MTP)", "gopro": "GoPro, files only (MTP)",
                    "mtp": "Media device (MTP)"}.get(t.kind, "Camera")
            return t.label, f"{what} · {t.protocol.upper()}", KIND_ICONS.get(t.kind, "camera-photo-symbolic")
        name = t.get("model") or "GoPro"
        name = name if name.upper().startswith("GOPRO") else f"GoPro {name}"
        return name, " · ".join(x for x in ("USB" if t.get("via") == "usb" else "Wi-Fi" if t.get("via") == "wifi"
                                            else t.get("address"), t.get("firmware")) if x), KIND_ICONS["gopro"]

    def _fill_device_menu(self):
        clear(self.dev_menu)
        mtp = [c for c in self.cameras if c.kind in ("phone", "mtp")]
        helps = []

        def group(title, rows, empty, extra=()):
            self.dev_menu.pack_start(label(title, css="pk-group-title"), False, False, 0)
            lb = BoxedList(*rows, placeholder=empty)
            self.dev_menu.pack_start(lb, False, False, 0)
            for w in extra:
                self.dev_menu.pack_start(w, False, False, 0)

        def row(kind, ident, t, *, title=None, sub=None, ok=True, help_text=""):
            name, details, ic = (title, sub, KIND_ICONS.get(kind, "phone-symbolic")) if title else self.thing_text(kind, t)
            picked = self.kind == kind and ident == self._ident(kind)
            r = ActionRow(name, details + (f"\n{help_text}" if help_text else ""),
                          prefix=hbox(dot("ok" if ok else "warn"), icon(ic), spacing=8),
                          suffix=[icon("object-select-symbolic")] if picked else (),
                          on_activate=(lambda: self.select(kind, ident)) if ok else None, chevron=False,
                          selectable_sub=not ok)
            return r

        phones = []
        for d in self.devices:
            ready = d.get("usable", d.get("state") == "device")
            sub = f"{d['serial']} · {'Wi-Fi' if d.get('wireless') else 'USB'}"
            if ready and d["serial"] == self.serial and self.cp is not None:
                sub += f" · {skin_label(self.cp)}"
            h = ""
            if not ready:
                sub += f" · {d.get('state')}"
                h = d.get("help") or state_help(d.get("state") or "")
                if h and UDEV_FIX in h:
                    helps.append(d)
                    h = ""
            r = ActionRow(self.device_name(d["serial"]) or d["serial"], sub + (f"\n{h}" if h else ""),
                          prefix=hbox(dot("ok" if ready else "warn"), icon("phone-symbolic"), spacing=8),
                          suffix=[icon("object-select-symbolic")] if self.kind == "phone" and d["serial"] == self.serial
                          else (), on_activate=(lambda s=d["serial"]: self._pick_device(s)) if ready else None,
                          chevron=False, selectable_sub=not ready)
            if not ready:
                r.set_tooltip_text("Not ready: Gadgetry can't use a phone in this state yet")
            phones.append(r)
        for c in mtp:
            phones.append(row("camera", c.id, c, help_text=c.help or "Files only: photos and videos can be imported. "
                              "For apps and settings, turn on USB debugging."))
        extra = []
        for d in helps[:1]:
            ws = help_widgets(d, lambda: self.toast("Copied the command"))
            ws[0].set_text(f"{d['serial']}: {ws[0].get_text()}")
            extra += ws
        if self.cp is not None and len(self.cp.users) > 1 and self.kind == "phone":
            extra += [label("Android user", css="pk-group-title"),
                      self.user_rows(lambda uid: (self.dev_pop.popdown(), self.set_user(uid)))]
        group("Phones", phones, "No phones found. Plug one in with USB debugging on.", extra)
        cam_ok, cam_why = support("camera")
        cam_empty = "No camera found. Switch it on and set its USB mode to PTP, MTP or “PC connection”."
        if not cam_ok:
            cam_empty = cam_why
        elif camera_backend() != "gvfs":                 # wpd / gphoto2: say how cameras are reached (and the Mac's
            cam_empty += " " + cam_why                   # ptpcamerad hint); there's no hotplug, so Rescan after
            cam_empty += " Press Rescan after plugging one in."
        group("Cameras", [row("camera", c.id, c) for c in self.cameras if c.kind == "camera"], cam_empty)
        gps = [row("gopro", g["address"], g) for g in self.gopros]
        gps += [row("camera", c.id, c, help_text="In MTP mode: files only. For battery, presets and the clock set "
                    "Preferences › Connections › USB Connection to GoPro Connect.") for c in self.cameras
                if c.kind == "gopro"]
        hint = [label(self.gopro_hints[0], css="pk-caption", wrap=True, max_chars=60)] \
            if self.gopro_hints and not gps else []
        group("GoPros", gps, "No GoPro found. Connect it by USB in GoPro Connect mode, or join its Wi-Fi.", hint)
        cards = [row("card", d["drive"], d, ok=bool(d.get("media_available") and d.get("volumes") is not None))
                 for d in self.cards]
        group("Cards & drives", cards, "No SD card or USB drive. Insert one; the disk the system runs from is never "
              "listed." + (f" ({self.cards_error})" if self.cards_error else ""))
        self.dev_menu.show_all()

    def _pick_device(self, s):
        self.dev_pop.popdown()
        d = next((x for x in self.devices if x["serial"] == s), None)
        if not d or not d.get("usable", d.get("state") == "device"):
            self.toast("That phone isn't ready: " + ((d or {}).get("help") or "unlock it and accept the USB debugging "
                                                     "prompt.").split("\n")[0], True)
            return
        if s != self.serial:
            self._set_serial(s)
        if self.kind != "phone":
            self.select("phone", s)

    def _set_serial(self, s):
        self.serial = s
        self.cp, self.cp_ready, self.user = None, not s, 0
        if s:
            self.cfg["serial"] = s
            self.save_cfg()
            self._probe(s)
        self._update_chip()
        self._apply_caps()
        self.mark_stale(*PAGES)

    def mark_stale(self, *classes):
        for c in classes:
            if c in self.pages:                       # a page not made yet reads fresh when first shown anyway
                self.pages[c].stale = True
        self._page_shown()

    def _page_shown(self):
        p = self.stack.get_visible_child()
        if p is None:
            return
        if type(p) not in self.nav_rows and self.nav_rows:            # a page of another kind of device
            with self.stack.handler_block(self._stack_handler):
                p = self.page(self.nav_pages()[0])
                self.stack.set_visible_child(p)
        row = self.nav_rows.get(type(p))
        if row is not None and self.nav.get_selected_row() is not row:
            with self.nav.handler_block(self._nav_handler):
                self.nav.select_row(row)
        p.activate()

    def no_phone_page(self):
        """The empty state every phone page shows when no phone is ready: what adb sees and how to fix it."""
        ac, host = self.adbcaps or {}, self.host or {}
        waiting = [d for d in self.devices if not d.get("usable", d.get("state") == "device")]
        btns = [button("Check again", self.rescan, style=["suggested-action", "pill"]),
                button("Connect over Wi-Fi…", self.show_wireless, style="pill")]
        foot = [label(f"adb {ac.get('version') or ''} · {host.get('path') or ac.get('bin') or 'adb'}",
                      css="pk-caption", xalign=0.5)]                # an adb version clash shows in the top banner
        copied = (lambda: self.toast("Copied"))
        if ac and not ac.get("ok", True):
            return status_page("dialog-error-symbolic", "adb isn't working",
                               f"{ac.get('error') or 'adb could not be started'}. Install adb (platform-tools) or point "
                               "GADGETRY_ADB at one.", buttons=btns[:1], extra=foot)
        if waiting:
            d = waiting[0]
            st = d.get("state") or "?"
            name = self.device_name(d["serial"]) or d["serial"]
            extra = []
            if st in ("unauthorized", "authorizing"):
                steps = ["Unlock the phone.", "Tap <b>Allow</b> on the “Allow USB debugging?” prompt. Tick “Always allow "
                         "from this computer” to skip this next time.", "Press <b>Check again</b>."]
                desc = f"{name} is connected but {st}. No prompt? Unplug and replug, or use Developer options › " \
                       "Revoke USB debugging authorisations and reconnect."
            else:
                steps = []
                ws = help_widgets(d, copied)
                desc = f"{name} is connected but adb reports it as “{st}”."
                for w in ws:
                    w.set_halign(Gtk.Align.CENTER)
                extra = ws
            more = [x for x in waiting[1:]]
            if more:
                extra.append(label("Also seen: " + ", ".join(f"{x['serial']} ({x.get('state')})" for x in more),
                                   css="pk-caption", xalign=0.5, wrap=True))
            return status_page("dialog-password-symbolic" if st in ("unauthorized", "authorizing") else
                               "dialog-warning-symbolic", STATE_TITLES.get(st, f"The phone is “{st}”"), desc,
                               steps=steps, body=extra, buttons=btns, extra=foot)
        check = vbox(label("Still nothing? Check that:", css="pk-group-title"), spacing=6)
        checklist = no_device_checklist()
        for c in checklist:
            check.pack_start(label("•  " + esc(c), markup=True, wrap=True, max_chars=70), False, False, 0)
        if sys.platform.startswith("linux"):
            check.pack_start(copy_block(UDEV_FIX, copied, max_chars=62), False, False, 0)
        cb = flat("Copy this checklist", lambda: (Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD).set_text(
            "\n".join("- " + c for c in checklist), -1), copied()))
        cb.set_halign(Gtk.Align.START)
        check.pack_start(cb, False, False, 0)
        check.set_margin_top(10)
        return status_page("phone-symbolic", "Connect your phone", "Gadgetry talks to the phone over USB debugging. "
                           "Cameras, GoPros, SD cards and USB drives show up by themselves when plugged in.",
                           steps=["On the phone, open Settings › About phone and tap <b>Build number</b> 7 times.",
                                  "In Developer options, turn on <b>USB debugging</b>.",
                                  "Plug in the cable and tap <b>Allow</b> on the phone."], buttons=btns,
                           extra=[check, self.other_devices_help()] + foot)

    # ---- cards, cameras, GoPros: signals, scans, picking ----
    def _watch(self):
        """Hotplug by signal, never by polling: UDisks InterfacesAdded/Removed (and mount changes) on the system
        bus, the GIO volume monitor for PTP/MTP cameras, the network monitor for GoPros."""
        try:
            self.vmon = Hotplug.volume_monitor()
        except GLib.Error:
            self.vmon = None
        if not Hotplug.watch:
            return
        if self.vmon is not None:
            for sig in ("volume-added", "volume-removed", "volume-changed", "mount-added", "mount-removed"):
                self._watch_ids.append((self.vmon, self.vmon.connect(sig, lambda *_: self.later("cameras", 400,
                                                                                               self.scan_cameras))))
        try:
            self._sysbus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
            on = (lambda *_: self.later("cards", 500, self.scan_cards))
            self._dbus_subs = [
                self._sysbus.signal_subscribe(UDISKS, "org.freedesktop.DBus.ObjectManager", None,
                                              "/org/freedesktop/UDisks2", None, Gio.DBusSignalFlags.NONE, on),
                self._sysbus.signal_subscribe(UDISKS, "org.freedesktop.DBus.Properties", "PropertiesChanged", None,
                                              None, Gio.DBusSignalFlags.NONE, self._udisks_props)]
        except GLib.Error:
            self._sysbus, self._dbus_subs = None, []
        nm = Gio.NetworkMonitor.get_default()
        self._watch_ids.append((nm, nm.connect("network-changed", lambda *_: self.later("gopro", 2000,
                                                                                         self.scan_gopros))))

    def _udisks_props(self, _c, _sender, _path, _iface, _sig, params):
        iface = params.unpack()[0] if params is not None else ""
        if iface in ("org.freedesktop.UDisks2.Filesystem", "org.freedesktop.UDisks2.Drive"):
            self.later("cards", 500, self.scan_cards)            # mounted, unmounted, card in/out of a reader

    def _card_watch_update(self, force_off=False):
        """macOS / Windows have no UDisks signals: storage.watch() polls a cheap in-process fingerprint (no command
        run) every 3 s, but only while the card pages or the device list are on screen. On Linux it returns None
        and the UDisks signals above do the work."""
        if sys.platform.startswith("linux"):
            return
        want = not force_off and (self.kind == "card" or self.dev_pop.get_visible() or self._auto_cards())
        if want and self._card_stop is None:
            if not feature_support("storage")[0]:
                return
            from ..devices import storage
            w = getattr(storage, "watch", None)
            stop = w(lambda: self.later("cards", 300, self.scan_cards), interval_s=3) if w else None
            self._card_stop = stop or False                      # False: running nothing, but don't ask again
            if stop:
                self.later("cards", 100, self.scan_cards)        # what changed while nobody was watching
        elif not want and self._card_stop is not None:
            if self._card_stop:
                self._card_stop()
            self._card_stop = None

    def _auto_cards(self) -> bool:
        """A card or drive has an automatic import: then the macOS/Windows card watch keeps running (a cheap
        in-process check every 3 s), so the card is noticed when it's plugged in."""
        from ..automation import automations
        return any(i.startswith("card:") for i in autoimport.simple_rules(automations.load()))

    def _unwatch(self):
        self._card_watch_update(force_off=True)
        self._keepalive(False)
        for obj, hid in self._watch_ids:
            obj.disconnect(hid)
        self._watch_ids = []
        for sid in getattr(self, "_dbus_subs", []):
            self._sysbus.signal_unsubscribe(sid)
        self._dbus_subs = []
        for t in self._debounce.values():
            GLib.source_remove(t)
        self._debounce.clear()
        for attr in ("_tick", "_toast_id", "_trim_id"):    # the log pump, toast fade, heap trim: no window to update
            if getattr(self, attr, None):
                GLib.source_remove(getattr(self, attr))
                setattr(self, attr, None)

    def later(self, key, ms, fn):
        """Run fn once, ms after the last of a burst of signals (a card brings several InterfacesAdded)."""
        if key in self._debounce:
            GLib.source_remove(self._debounce[key])

        def run():
            self._debounce.pop(key, None)
            fn()
            return False
        self._debounce[key] = GLib.timeout_add(ms, run)

    def scan_cards(self):
        ok, why = (True, "") if sys.platform.startswith("linux") else feature_support("storage")
        if not ok:                                           # e.g. no backend for this system yet: say so, once
            if self.cards or self.cards_error != why:
                self.cards, self.cards_error = [], why
                self._devices_changed()
            return
        if not self.cards and not Hotplug.cards_possible():
            return
        from ..devices import storage

        def done(r):
            self.cards, self.cards_error = r
            self._devices_changed()
        self.bg(lambda: (storage.list_removable(), ""), done, lambda e: done(([], str(e))))

    def scan_cameras(self):
        """PTP/MTP devices. gvfs (Linux): from the volume monitor, on the GTK thread (GIO wants that). The wpd
        (Windows) and gphoto2 (macOS) backends run commands that take seconds and send no hotplug signal, so they
        are listed in a worker thread, on Rescan, at start and whenever the device list is opened."""
        if camera_backend() != "gvfs":
            return self._scan_cameras_cmd()
        if self.vmon is None or (not self.cameras and not Hotplug.cameras_possible(self.vmon)):
            return
        if not support("camera")[0]:
            return
        from ..devices import camera
        try:
            cams = camera.list_cameras(self.vmon)
        except (GLib.Error, BadInput) as e:
            cams = []
            self.toast(f"Couldn't list cameras: {e}", True)
        self._raw_cameras = cams
        self._merge_mtp()
        self._devices_changed()

    def _scan_cameras_cmd(self):
        from ..devices import camera
        if not support("camera")[0]:                      # camera is imported now, so this asks the backend
            if getattr(self, "_raw_cameras", None) or self.cameras:
                self._raw_cameras = []
                self._merge_mtp()
                self._devices_changed()
            return
        if self._cam_busy:
            return
        self._cam_busy = True

        def done(cams):
            self._cam_busy = False
            self._raw_cameras = cams
            self._merge_mtp()
            self._devices_changed()

        def failed(e):
            self._cam_busy = False
            self.toast(f"Couldn't list cameras: {e}", True)
        self.bg(lambda: camera.list_cameras(None), done, failed)

    def _merge_mtp(self):
        """A phone with USB debugging on usually also shows up as a files-only (MTP/PTP) device. When it does, the
        debugging connection wins: the files-only entry is hidden, and if it was on show, _devices_changed then
        switches to the phone pages. Same device = same USB serial, or the same USB port as adb reports it."""
        ready = [d for d in self.devices if d.get("usable", d.get("state") == "device")]
        serials = {d["serial"].lower() for d in ready}            # WPD / gphoto2 may report another case
        ports = {usb_port_of(d.get("usb")) for d in ready} - {""}    # Linux only (sysfs); fine elsewhere
        self.cameras = [c for c in getattr(self, "_raw_cameras", self.cameras)
                        if not ((c.serial and c.serial.lower() in serials) or
                                (c.unix_device and c.unix_device in ports))]

    def scan_gopros(self):
        """Open GoPro discovery: on Rescan, at start and when the network changes (never on a timer)."""
        manual = [a for a in self.cfg.get("gopro_addrs", []) if a]
        if not manual and not Hotplug.gopro_possible():
            if self.gopros or self.gopro_hints:
                self.gopros, self.gopro_hints = [], []
                self._devices_changed()
            return

        def work():
            from ..devices import gopro
            if sys.platform.startswith("linux"):
                return gopro.discover(manual)
            ifaces = gopro.interfaces()                     # Windows / macOS: the cheap check, off the GTK thread
            if not manual and not gopro.possible(ifaces):
                return {"cameras": [], "hints": []}
            return gopro.discover(manual, ifaces=ifaces)

        def done(r):
            self.gopros = [c for c in r.get("cameras", []) if c.get("ok")]
            self.gopro_hints = r.get("hints", [])
            self._devices_changed()
        self.bg(work, done, lambda e: done({"cameras": [], "hints": [str(e)]}))

    def find_gopro(self):
        """Manual address (a GoPro on another network, or Wi-Fi without auto-detection), plus the troubleshooting."""
        from ..devices import gopro
        dlg = Gtk.Dialog(title="Find a GoPro", transient_for=self, modal=True)
        dlg.add_button("Cancel", Gtk.ResponseType.CANCEL)
        dlg.add_button("Look for it", Gtk.ResponseType.OK)
        dlg.set_default_size(600, -1)
        area = dlg.get_content_area()
        area.set_spacing(10)
        area.set_border_width(18)
        area.pack_start(label("Find a GoPro", css="pk-dialog-title"), False, False, 0)
        for h in (self.gopro_hints or gopro.TROUBLESHOOT)[:6]:
            area.pack_start(label("•  " + h, wrap=True, max_chars=70), False, False, 0)
        e = entry("10.5.5.9 or 172.2X.1YZ.51", ", ".join(self.cfg.get("gopro_addrs", [])), width=30)
        area.pack_start(BoxedList(ActionRow("Camera address", "Wi-Fi: 10.5.5.9 once joined to the camera's network. "
                                            "USB: found by itself.", prefix="network-wired-symbolic", suffix=[e])),
                        False, False, 0)
        dlg.show_all()
        r = dlg.run()
        addrs = [a.strip() for a in e.get_text().split(",") if a.strip()]
        dlg.destroy()
        if r == Gtk.ResponseType.OK:
            try:
                for a in addrs:
                    gopro.base_url(a)
            except BadInput as ex:
                return self.toast(str(ex), True)
            self.cfg["gopro_addrs"] = addrs
            self.save_cfg()
            self.scan_gopros()

    def _ident(self, kind):
        return {"phone": self.serial, "card": self.card_id, "camera": self.camera_id, "gopro": self.gopro_addr}[kind]

    def current(self, kind=None):
        """The selected device of `kind` (default: the kind on show) if still connected, else None."""
        k = kind or self.kind
        if k == "phone":
            return self.serial or None
        if k == "card":
            return next((d for d in self.cards if d["drive"] == self.card_id and d.get("media_available")), None)
        if k == "camera":
            return next((c for c in self.cameras if c.id == self.camera_id), None)
        return next((g for g in self.gopros if g["address"] == self.gopro_addr), None)

    def current_name(self) -> str:
        cur = self.current()
        if cur is None:
            return ""
        return (self.device_name(cur) or cur) if self.kind == "phone" else self.thing_text(self.kind, cur)[0]

    def select(self, kind, ident):
        """Show this device: its pages in the sidebar. Phones keep their own selection (self.serial)."""
        self.dev_pop.popdown()
        old = (self.kind, self._ident(self.kind))
        if kind == "phone":
            if ident and ident != self.serial:
                self._set_serial(ident)
        elif kind == "card":
            self.card_id = ident
        elif kind == "camera":
            self.camera_id = ident
        else:
            from ..devices import gopro
            if ident != self.gopro_addr or self.gp is None:
                self.gp = gopro.GoPro(ident)
            self.gopro_addr = ident
        self.kind = kind
        if (kind, ident) != old:
            self.cfg["last"] = [kind, ident]
            self.save_cfg()
            for c, pg in self.pages.items():
                if c not in PAGES or c is UndoPage:
                    pg.stale = True
        self._keepalive(kind == "gopro" and self.current("gopro") is not None)
        self._card_watch_update()
        self._fill_nav()
        self._update_chip()
        self._page_shown()

    def _devices_changed(self):
        """After any scan: keep the device on show while it's there; else show the next one connected. Then start
        the automatic imports that are due."""
        try:
            self._show_devices()
        finally:
            self._auto_import_check()

    def _show_devices(self):
        found = {("card", d["drive"]) for d in self.cards if d.get("media_available")} | \
            {("camera", c.id) for c in self.cameras} | {("gopro", g["address"]) for g in self.gopros}
        new = found - self._seen
        first = not self._seen
        self._seen = found
        if self.current() is None and (self.kind != "phone" or self._adb_scanned):
            last = tuple(self.cfg.get("last") or ())
            pick = None
            if self.kind != "phone" and self.serial:
                pick = ("phone", self.serial)
            elif last in found:
                pick = last
            elif found:
                order = {"camera": 0, "gopro": 1, "card": 2}
                mounted = {d["drive"] for d in self.cards if (card_volume(d) or {}).get("mounts")}
                pick = min(found, key=lambda x: (order[x[0]], x[1] not in mounted, x[1]))
            if pick:
                return self.select(*pick)
            if self.kind != "phone":                          # everything unplugged: back to the phone pages
                return self.select("phone", "")
        elif new and not first and self.current() is not None:
            k, i = sorted(new)[0]
            t = self._thing(k, i)
            if t is not None:
                self.toast(f"Connected: {self.thing_text(k, t)[0]}. Pick it from the device menu at the top.")
        if self.kind == "gopro":
            self._keepalive(self.current("gopro") is not None)
        self._update_chip()
        self._page_shown()

    def _auto_import_check(self):
        """Start the automatic import of each connected device that opted in, once per connection (autoimport.py).
        When the background service runs, it owns automations: nothing starts here."""
        from ..automation import automations
        rules = autoimport.simple_rules(automations.load())
        if not rules and not self.auto.done:
            return
        present, ready, things = set(), set(), {}
        for kind, items in (("card", [d for d in self.cards if d.get("media_available")]), ("camera", self.cameras),
                            ("gopro", self.gopros)):
            for t in items:
                i = autoimport.identity(kind, t)
                if not i:
                    continue
                present.add(i)
                things[i] = (kind, t)
                if kind != "card" or (card_volume(t) or {}).get("mounts"):
                    ready.add(i)                         # a card is imported from once it's mounted
        paused = bool(rules) and bool(automations.load().get("paused"))       # "Pause automations": nothing starts
        daemon = bool(rules) and (paused or automations.daemon_running())
        for i in self.auto.due(present, ready, set(rules), daemon=daemon):
            devpages().start_auto_import(self, i, *things[i], rules[i])

    def auto_changed(self):
        """An auto-import switch changed: every built page showing one reads it again."""
        for p in self.pages.values():
            if p._built and hasattr(p, "sync"):
                p.sync()
            imp = getattr(p, "imp", None)
            if p._built and imp is not None:
                imp.sync()
        self._card_watch_update()

    def _thing(self, kind, ident):
        return next((t for t in {"card": self.cards, "camera": self.cameras, "gopro": self.gopros}[kind]
                     if (t["drive"] if kind == "card" else t.id if kind == "camera" else t["address"]) == ident), None)

    def devkeys_now(self):
        """(undo-log keys of the device on show, {key: (kind, id)} of connected devices whose changes can be
        undone). Runs in a worker thread: a phone's key needs one adb call, a GoPro's one HTTP request."""
        here, connected = [], {}
        if self.serial:
            try:
                k = Device(self.serial).key()
                connected[k] = ("phone", self.serial)
                if self.kind == "phone":
                    here.append(k)
            except Exception:                                        # noqa: BLE001
                pass
        cur = self.current()
        if self.kind == "card" and cur:
            here.append("storage-" + safe_name(cur.get("serial") or cur.get("device") or cur["drive"]))
            here += ["media-" + safe_name(v["uuid"]) for v in cur.get("volumes", []) if v.get("uuid")]
        elif self.kind == "camera" and cur:
            here.append("media-" + safe_name(cur.id))
        elif self.kind == "gopro" and cur and self.gp is not None:
            try:
                k = self.gp.key()
                here += [k, "media-" + safe_name(k)]
                connected[k] = ("gopro", self.gopro_addr)
            except BadInput:
                pass
        return [safe_name(k) for k in here], connected

    def _keepalive(self, on: bool):
        """Open GoPro keep-alive every 3 s (spec: OGP_KEEP_ALIVE), only while a GoPro is on show."""
        if on and not self._ka_id:
            self._ka_id = GLib.timeout_add_seconds(3, self._keepalive_tick)
            self._keepalive_tick()
        elif not on and self._ka_id:
            GLib.source_remove(self._ka_id)
            self._ka_id = None
            self.keepalive_ok = None

    def _keepalive_tick(self):
        cam = self.gp
        if self._ka_busy or cam is None:
            return True
        self._ka_busy = True

        def done(ok):
            self._ka_busy = False
            changed, self.keepalive_ok = ok != self.keepalive_ok, ok if self._ka_id else None
            p = self.pages.get(getattr(devpages(), "GoProOverviewPage", None))
            if changed and p is not None and p._built:
                p.keepalive_changed()
            return False
        threading.Thread(target=lambda: GLib.idle_add(done, cam.keep_alive()), daemon=True).start()
        return True

    def gone_page(self):
        """Shown by a camera / GoPro / card page whose device was just unplugged."""
        return status_page("media-eject-symbolic", "Not connected any more",
                           "Plug it back in, or pick another device from the menu at the top.",
                           buttons=[button("Rescan", self.rescan, style=["suggested-action", "pill"])])

    def other_devices_help(self):
        """The no-device page's "Not a phone?" part: cameras, GoPros, cards (help loaded when opened)."""
        box = vbox(label("Not a phone?", css="pk-group-title"), spacing=6)
        box.set_margin_top(10)

        def section(title, fill):
            exp = Gtk.Expander(label=title)
            inner = vbox(spacing=4)
            inner.set_margin_start(18)
            exp.add(inner)

            def opened(*_):
                if exp.get_expanded() and not inner.get_children():
                    for w in fill():
                        inner.pack_start(w, False, False, 0)
                    inner.show_all()
            exp.connect("notify::expanded", opened)
            box.pack_start(exp, False, False, 0)
            return exp

        def bullets(lines):
            return [label("•  " + esc(x), markup=True, wrap=True, max_chars=68) for x in lines]

        def cam():
            ok, why = support("camera")
            if not ok:
                return bullets([why])
            from ..devices import camera
            return bullets(camera.no_camera_help())

        def gp():
            from ..devices import gopro
            b = flat("Enter a GoPro's address…", self.find_gopro)
            b.set_halign(Gtk.Align.START)
            return bullets((self.gopro_hints or gopro.TROUBLESHOOT)[:5]) + [b]
        section("A camera, or a phone in file-transfer mode", cam)
        section("A GoPro", gp)
        section("An SD card or USB drive", lambda: bullets(([] if support("storage")[0] else
                                                            [support("storage")[1]]) + [
            "Insert the card into a reader (built-in or USB), or plug in the drive. It shows up by itself.",
            "Only removable cards and drives are listed. The disk the system runs from is never offered, so it "
            "can't be formatted or overwritten by mistake.",
            "A card that doesn't appear may be in a reader the system can't see: try another reader or port."]))
        return box

    # ---- wireless ----
    def wireless_group(self):
        ac = self.adbcaps or {}
        g = Group("Wireless ADB", "Use the phone without a cable. Classic TCP/IP mode is unencrypted on your network "
                  "and stays on until the phone reboots.")
        host_why = None if ac.get("pair") else "needs platform-tools 30 or newer on this laptop"
        if host_why:
            g.add_row(ActionRow(f"This adb ({ac.get('version') or '?'}) can't pair over Wi-Fi",
                                "Android 11+ pairing needs platform-tools 30 or newer. Use the classic route below, or "
                                "start gadgetry with GADGETRY_ADB=/path/to/newer/adb.",
                                prefix="dialog-information-symbolic"))
        port = Gtk.SpinButton.new_with_range(1024, 65535, 1)
        port.set_value(5555)
        en = button("Enable", lambda: self.tcpip(int(port.get_value())))
        en.set_sensitive(bool(self.serial))
        g.add_row(ActionRow("Turn on Wi-Fi debugging", "Over USB first: switches adb on the phone to TCP/IP on this port",
                            prefix="phone-symbolic", suffix=[port, en]))
        ip = self.dev_info.get(self.serial, {}).get("wifi_ip")
        hp = entry("192.168.1.20:5555", f"{ip}:5555" if ip else "", width=20)
        g.add_row(ActionRow("Connect over Wi-Fi", f"This phone is at {ip}" if ip else "The phone's IP is in Settings › "
                            "About phone › Status", prefix="network-wireless-symbolic",
                            suffix=[hp, button("Connect", lambda: self.wl("connect", hp.get_text())),
                                    flat("Disconnect", lambda: self.wl("disconnect", hp.get_text()))]))
        if not host_why:
            why = self.serial and self.cp is not None and self.cp.why_not("wireless-debugging")
            code = entry("pairing code", width=10)
            pb = button("Pair", lambda: self.wl("pair", hp.get_text(), code.get_text()))
            row = ActionRow("Pair (Android 11+)", f"This phone: {why}. Use Turn on Wi-Fi debugging instead" if why else
                            "Developer options › Wireless debugging › Pair with code; use the pairing address above",
                            prefix="dialog-password-symbolic", suffix=[code, pb])
            if why:
                code.set_sensitive(False)
                pb.set_sensitive(False)
                pb.set_tooltip_text(why[0].upper() + why[1:])
            g.add_row(row)
        if ac.get("mdns"):
            def disc():
                def show(svcs):
                    if not svcs:
                        self.toast("Nothing found. On the phone: Developer options › Wireless debugging.")
                    for sv in svcs:
                        g.add_row(ActionRow(sv["addr"], f"{sv['kind']} · {sv['name']}", prefix="network-wireless-symbolic",
                                            suffix=[flat("Use", lambda a=sv["addr"]: hp.set_text(a))]))
                self.bg(mdns_services, show)
            g.add_row(ActionRow("Find phones on this network", "mDNS", prefix="system-search-symbolic",
                                suffix=[button("Discover", disc)]))
        return g

    def show_wireless(self):
        dlg = Gtk.Dialog(title="Connect over Wi-Fi", transient_for=self, modal=True)
        dlg.add_button("Close", Gtk.ResponseType.CLOSE)
        dlg.set_default_size(720, 380)
        area = dlg.get_content_area()
        area.set_border_width(18)
        area.pack_start(self.wireless_group(), False, False, 0)
        dlg.show_all()
        dlg.run()
        dlg.destroy()

    def tcpip(self, port):
        s = self.serial
        self.run_job(f"adb tcpip {port}", lambda ctx: tcpip(Device(s, ctx), port).__dict__, kind="wireless",
                     on_done=lambda _s: self.rescan())

    def wl(self, op, hostport, code=""):
        self.run_job(f"adb {op} {hostport}", lambda ctx: wireless(ctx, op, hostport, code).__dict__,
                     kind="wireless", serial=None, on_done=lambda _s: self.rescan())

    # ---- preview / live ----
    @property
    def dry(self) -> bool:
        return not self.live_switch.get_active()

    def _mode_changed(self):
        live = not self.dry
        self.mode_lbl.set_text("Live" if live else "Preview only")
        set_kind(self.mode_lbl, "live" if live else None, ("live",))
        set_kind(self.banner, "live" if live else "safe", ("live", "safe"))
        self.banner_icon.set_from_icon_name("dialog-warning-symbolic" if live else "security-high-symbolic",
                                            Gtk.IconSize.BUTTON)
        self.banner_lbl.set_markup(
            "<b>Live mode:</b> changes are applied to the device. Undo is in History." if live else
            "<b>Preview mode.</b> Nothing on the device changes; every action shows the exact commands first. Turn on "
            "<i>Live</i> to apply. Everything you change can be undone from History.")

    # ---- dialogs / toasts ----
    def build_confirm(self, title, text="", *, ok="Continue", danger=False, items=None, notes=(), extra=None,
                      show_dry=True, commands=None) -> Gtk.Dialog:
        """The confirmation: heading, plain words, what will happen (with Reversible/Permanent pills), notes, and
        "Show the exact commands" (computed by a dry run of the same action, only when expanded)."""
        dlg = Gtk.Dialog(title="", transient_for=self, modal=True)
        dlg.set_default_size(580, -1)
        dlg.add_button("Cancel", Gtk.ResponseType.CANCEL)
        okb = dlg.add_button("Show commands" if show_dry and self.dry else ok, Gtk.ResponseType.OK)
        okb.get_style_context().add_class("destructive-action" if danger and not self.dry else "suggested-action")
        dlg.set_default_response(Gtk.ResponseType.CANCEL)
        aa = okb.get_parent()
        aa.set_spacing(8)
        for m in ("start", "end", "bottom"):
            getattr(aa, f"set_margin_{m}")(14)
        area = dlg.get_content_area()
        area.set_spacing(12)
        area.set_border_width(10)
        for m in ("start", "end"):
            getattr(area, f"set_margin_{m}")(14)
        area.pack_start(label(title, css="pk-dialog-title", wrap=True, max_chars=50), False, False, 0)
        if text:
            area.pack_start(label(text, wrap=True, css="pk-sub", max_chars=70, selectable=True), False, False, 0)
        if show_dry:
            live = not self.dry
            area.pack_start(cls(hbox(icon("dialog-warning-symbolic" if live else "security-high-symbolic"),
                                     label("<b>Live.</b> This changes the device. Reversible changes can be undone from "
                                           "History." if live else "<b>Preview.</b> Nothing on the device changes; the "
                                           "exact commands are listed in the job log.", markup=True, wrap=True,
                                           max_chars=70), spacing=10),
                                "pk-banner", "inline", "live" if live else "safe"), False, False, 0)
        if items:
            rows = []
            for it in items:
                t, sub, tag = (it, "", None) if isinstance(it, str) else (tuple(it) + (None, None))[:3]
                rows.append(ActionRow(t, sub, suffix=[pill(*tag)] if tag else (), wrap=False))
            area.pack_start(label("What will happen", css="pk-group-title"), False, False, 0)
            sw = scrolled(BoxedList(*rows), max_h=260, vexpand=False)
            sw.set_min_content_height(min(260, 54 * len(rows) + 2))
            sw.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
            area.pack_start(sw, False, False, 0)
        for n in notes:
            area.pack_start(note(n), False, False, 0)
        if extra is not None:
            area.pack_start(extra, False, False, 0)
        if commands is not None:
            exp = Gtk.Expander(label="Show the exact commands")
            tv = mono_text("Working out the commands (a dry run, nothing is sent)…")
            exp.add(cls(vbox(scrolled(tv, max_h=200, vexpand=False), spacing=0), "pk-logframe"))
            state = {"started": False, "alive": True}
            dlg.connect("destroy", lambda *_: state.update(alive=False))

            def load(*_):
                if not exp.get_expanded() or state["started"]:
                    return
                state["started"] = True
                fn, lines = commands(), []

                def run():
                    fn(Ctx(log=lines.append, dry_run=True))
                    return [ln.strip().replace("[dry-run] ", "") for ln in lines if "[dry-run]" in ln]

                def show(cmds):
                    if state["alive"]:
                        tv.get_buffer().set_text("\n".join(cmds) or "No command would run: nothing to change.")
                self.bg(run, show, lambda e: show([f"Could not work them out: {e}"]))
            exp.connect("notify::expanded", load)
            area.pack_start(exp, False, False, 0)
            dlg.commands_expander, dlg.commands_view = exp, tv
        return dlg

    def ask(self, title, text="", **kw) -> bool:
        dlg = self.build_confirm(title, text, **kw)
        dlg.show_all()
        r = dlg.run()
        extra = kw.get("extra")
        if extra is not None and extra.get_parent() is not None:
            extra.get_parent().remove(extra)                  # keep its widgets readable after the dialog closes
        dlg.destroy()
        return r == Gtk.ResponseType.OK

    def run_dialog(self, dlg) -> int:
        """dlg.run(); tests replace this to answer a dialog (type a confirm token, press OK)."""
        return dlg.run()

    def choose_path(self, title, *, save=False, folder=False, name="", start=None) -> str | None:
        """A file or folder chooser (only ever on a click); tests replace this."""
        action = (Gtk.FileChooserAction.SAVE if save else Gtk.FileChooserAction.SELECT_FOLDER if folder
                  else Gtk.FileChooserAction.OPEN)
        dlg = Gtk.FileChooserNative.new(title, self, action, "Save" if save else "Choose", "Cancel")
        if save:
            dlg.set_do_overwrite_confirmation(True)
            dlg.set_current_name(name)
        if start and Path(start).expanduser().is_dir():
            dlg.set_current_folder(str(Path(start).expanduser()))
        ok = dlg.run() == Gtk.ResponseType.ACCEPT
        path = dlg.get_filename() if ok else None
        dlg.destroy()
        return path

    def toast(self, msg, err=False, action=None):
        """A short message over the pages. action=(label, callback) adds a button (e.g. Stop)."""
        self.toast_lbl.set_text(str(msg))
        ctx = self.toast_box.get_style_context()
        (ctx.add_class if err else ctx.remove_class)("err")
        self._toast_cb = action[1] if action else None
        self.toast_btn.set_label(action[0] if action else "")
        self.toast_btn.set_visible(bool(action))
        self.toast_rev.show()
        self.toast_box.show()
        self.toast_lbl.show()
        self.toast_rev.set_reveal_child(True)
        if self._toast_id:
            GLib.source_remove(self._toast_id)

        def hide():
            self.toast_rev.set_reveal_child(False)
            self._toast_id = None
            return False
        self._toast_id = GLib.timeout_add(7000 if err or action else 3500, hide)

    def _toast_action(self):
        cb, self._toast_cb = self._toast_cb, None
        self.toast_rev.set_reveal_child(False)
        if cb:
            cb()

    def open_path(self, path):
        """Open a capture / folder with the desktop's default app (only ever on a click). Linux: GIO (as before);
        Windows: os.startfile; macOS: `open` (GIO has no reliable default-app lookup there)."""
        if not sys.platform.startswith("linux"):
            err = open_with_system(path)
            return self.toast(err, True) if err else None
        try:
            Gio.AppInfo.launch_default_for_uri(Path(path).resolve().as_uri(), None)
        except GLib.Error as e:
            self.toast(str(e), True)

    def _install_desktop(self):
        try:
            msg = install_desktop_entry()
        except OSError as e:
            return self.toast(str(e), True)
        self.toast(msg)

    def show_about(self):
        dlg = Gtk.AboutDialog(transient_for=self, modal=True, program_name="Gadgetry", version=__version__,
                              logo_icon_name=self.icon, comments="Phones, cameras, GoPros, SD cards and USB drives: import "
                              "photos and videos, debloat and back up Android phones, GoPro presets, card health, "
                              "format and images. Preview first, undo where possible.")
        dlg.connect("response", lambda d, _r: d.destroy())
        dlg.show()

    def show_shortcuts(self):
        win = Gtk.ShortcutsWindow(transient_for=self, modal=True)
        sec = Gtk.ShortcutsSection(visible=True, section_name="main")
        grp = Gtk.ShortcutsGroup(visible=True, title="General")
        for acc, t in (("<ctrl>r", "Rescan devices"), ("F5", "Reload the current page"),
                       ("<ctrl>f", "Search the app list")):
            grp.add(Gtk.ShortcutsShortcut(visible=True, accelerator=acc, title=t))
        sec.add(grp)
        win.add(sec)
        win.show_all()

    def _keys(self, _w, ev):
        ctrl = ev.state & Gdk.ModifierType.CONTROL_MASK
        k = Gdk.keyval_name(ev.keyval)
        if ctrl and k in ("r", "R"):
            self.rescan()
            return True
        if k == "F5":
            p = self.stack.get_visible_child()
            p.stale = True
            p.activate()
            return True
        if ctrl and k in ("f", "F") and isinstance(self.stack.get_visible_child(), AppsPage):
            self.pages[AppsPage].search.grab_focus()
            return True
        return False

    # ---- jobs ----
    def run_job(self, title, fn, *, kind="task", serial="__current__", exclusive=True, dry=None, on_done=None):
        s = self.serial if serial == "__current__" else serial
        if serial == "__current__" and not s:
            return self.toast("Connect a phone first")
        job = self.jobs.start(title, fn, serial=s, dry_run=self.dry if dry is None else dry, kind=kind,
                              exclusive=exclusive)
        self.follow(job, on_done)
        return job

    def follow(self, job, on_done=None):
        prev, prev_cb = self._job, self._job_done_cb
        if prev is job and on_done is None:
            on_done = prev_cb                            # shown again from Recent jobs: keep its follow-up
        elif prev is not None and prev is not job and prev_cb is not None:
            self._when_done(prev, prev_cb)               # still called when the log shows another job meanwhile
        self._job, self._job_last, self._job_done_cb = job, 0, on_done
        self.log_buf.set_text("")
        clear(self.job_result)
        if job.done:
            self._show_result(job.summary())
        self.job_title.set_text(job.title)
        self.log_panel.set_no_show_all(False)
        self.log_panel.show_all()
        self.job_dry.set_visible(job.dry_run)
        if self.paned.get_position() > self.get_size()[1] - 220:
            self.paned.set_position(max(200, self.get_size()[1] - 320))
        if self._tick:
            GLib.source_remove(self._tick)
        self._tick = GLib.timeout_add(200, self._pump)
        self._pump()

    def _when_done(self, job, cb):
        """cb(summary) once a job that isn't shown in the log panel any more has finished."""
        def check():
            if not job.done:
                return True
            cb(job.summary())
            return False
        GLib.timeout_add(300, check)

    def _set_state(self, st):
        text, kind = JOB_STATES.get(st, (st, "mute"))
        self.job_state.set_text(text)
        set_kind(self.job_state, kind)
        self.job_stop.set_visible(st in ("queued", "running"))

    def _pump(self):
        job = self._job
        if job is None:
            self._tick = None
            return False
        lines, done = job.wait_lines(self._job_last, timeout=0)
        if lines:
            adj = self.log_scroll.get_vadjustment()
            at_bottom = adj.get_value() >= adj.get_upper() - adj.get_page_size() - 30
            self._job_last = lines[-1][0]
            self.log_buf.insert(self.log_buf.get_end_iter(), "".join(line + "\n" for _, line in lines))
            extra = self.log_buf.get_line_count() - LOG_MAX_LINES
            if extra > 0:
                self.log_buf.delete(self.log_buf.get_start_iter(), self.log_buf.get_iter_at_line(extra))
            if at_bottom:
                self.log_view.scroll_to_mark(self.log_end, 0, False, 0, 1)
        self._set_state(job.state)
        if done and job.seq <= self._job_last:
            self._tick = None
            sm = job.summary()
            problems, _notes = self._show_result(sm)
            if sm["state"] == "failed":
                self.toast(f"Job failed: {sm.get('error') or ''}", True)
            elif sm["dry_run"] and sm["state"] == "done" and job.kind not in ("logcat", "storage", "files"):
                self.toast("Preview finished: the commands are in the log. Nothing was changed.")
            elif problems:
                self.toast(problems[0] + (f" (+{len(problems) - 1} more above the log)" if len(problems) > 1 else ""),
                           True)
            cb, self._job_done_cb = self._job_done_cb, None
            if cb:
                cb(sm)
            self._idle_trim()
            return False
        return True

    def _show_result(self, sm):
        """Refusals (each reason once) and notes from a finished job, above its log."""
        problems, notes = result_messages(sm.get("result"))
        clear(self.job_result)
        for m in problems[:4]:
            self.job_result.pack_start(note(m, "bad"), False, False, 0)
        for m in notes[:3]:
            self.job_result.pack_start(note(m, "info"), False, False, 0)
        self.job_result.show_all()
        return problems, notes

    def _stop_job(self):
        if self._job:
            self._job.stop()

    def _close_log(self):
        if self._job and self._job.kind == "logcat" and not self._job.done:
            self._job.stop()                                   # a hidden logcat would just burn CPU
        self.log_panel.hide()

    def show_jobs(self):
        dlg = Gtk.Dialog(title="Recent jobs", transient_for=self, modal=True)
        dlg.add_button("Close", Gtk.ResponseType.CLOSE)
        dlg.set_default_size(660, 440)
        t = ListView(chevron=True, empty=("No jobs yet", "Actions you run show up here with their log."),
                     on_activate=lambda jid: (dlg.response(Gtk.ResponseType.CLOSE), self.follow(self.jobs.get(jid))))
        t.set_rows([{"key": j["id"], "title": esc(j["title"]),
                     "subtitle": f"{j['created'].replace('T', ' ')[:19]} · {esc(j['kind'])}",
                     "pills": ([("Preview", "ok")] if j["dry_run"] else []) + [JOB_STATES.get(j["state"],
                                                                                          (j["state"], "mute"))]}
                    for j in self.jobs.list()])
        area = dlg.get_content_area()
        area.set_spacing(10)
        area.set_border_width(16)
        area.pack_start(label("Click a job to show its log again.", css="pk-sub"), False, False, 0)
        area.pack_start(t.widget, True, True, 0)
        dlg.show_all()
        dlg.run()
        dlg.destroy()


class GadgetryApp(Gtk.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.FLAGS_NONE)
        self.win = None

    def do_activate(self):
        if self.win is None:
            self.win = GadgetryWindow(self)
        self.win.present()


def app_icon_name() -> str:
    """The app ID icon. Installed builds put it in the hicolor theme; a source checkout on Windows/macOS (or a frozen
    build whose theme has no index) finds it as an unthemed icon in packaging/icons or <bundle>/share/icons."""
    theme = Gtk.IconTheme.get_default()
    if not theme.has_icon(APP_ID):
        for d in (PACKAGING_DIR / "icons", Path(getattr(sys, "_MEIPASS", SOURCE_ROOT)) / "share" / "icons"):
            if d.is_dir():
                theme.append_search_path(str(d))
    return APP_ID if theme.has_icon(APP_ID) else "applications-utilities"


_INSTANCE_LOCK: list = []


def single_instance() -> bool:
    """False if another Gadgetry window is already open on this computer. On Linux Gtk.Application's unique ID
    (D-Bus) already does this and raises the open window. Windows and macOS have no session bus, where GApplication
    quietly runs non-unique, so a lock on <config>/gui.lock does it there (msvcrt / flock; freed when the process
    ends, even if it crashes)."""
    if sys.platform.startswith("linux"):
        return True
    path = CONFIG.with_name("gui.lock")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        f = open(path, "a+")
    except OSError:
        return True
    try:
        if os.name == "nt":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return False
    _INSTANCE_LOCK.append(f)
    return True


def _windows_app_id():
    """Windows groups taskbar buttons by AppUserModelID; use the same one as the Start-menu shortcut
    (packaging/windows/gadgetry.iss), so the running window shows the shortcut's icon and pins correctly."""
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_ID)
    except (AttributeError, OSError):
        pass


def main() -> int:
    GLib.set_prgname("gadgetry")
    GLib.set_application_name("Gadgetry")
    if os.name == "nt":
        _windows_app_id()
    if not single_instance():
        dlg = Gtk.MessageDialog(message_type=Gtk.MessageType.INFO, buttons=Gtk.ButtonsType.OK,
                                text="Gadgetry is already open",
                                secondary_text="Switch to its window (it may be minimised).")
        dlg.run()
        dlg.destroy()
        return 0
    return GadgetryApp().run([])


DESKTOP = """[Desktop Entry]
Type=Application
Name=Gadgetry
GenericName=Device Manager
Comment=Phones, cameras, GoPros and SD cards: import photos, debloat, back up, preview first and undo
Exec=gadgetry gui
Icon=com.amolven.gadgetry
Terminal=false
Categories=Utility;
StartupNotify=true
StartupWMClass=gadgetry
"""
SYSTEM_DESKTOP = Path("/usr/share/applications") / f"{APP_ID}.desktop"
STALE_IDS = ("dev.nilaya.gadgetry", "dev.nilaya.phonekit")        # earlier app IDs: their menu entries and icons go
FLATPAK_INFO = Path("/.flatpak-info")


def _desktop_arg(a: str) -> str:
    """Quote one Exec= argument (Desktop Entry spec: double quotes; backslash-escape " ` $ \\, then escape \\ again
    for the string value)."""
    if not re.search(r'[\s"\'\\`$<>~|&;*?#()]', a):
        return a
    inner = re.sub(r'(["`$\\])', r"\\\1", a)
    return '"' + inner.replace("\\", "\\\\") + '"'


def install_desktop_entry() -> str:
    """Add Gadgetry to this user's app menu: ~/.local/share/applications/com.amolven.gadgetry.desktop (from
    packaging/, Exec pointing at this checkout) and the icons in ~/.local/share/icons/hicolor. Removes the entries
    and icons of the app's earlier names (phonekit.desktop and the STALE_IDS). Does nothing in a system install, a
    Flatpak or a frozen build, which bring their own. Returns what it did, as a sentence."""
    if not sys.platform.startswith("linux"):
        return desktop_entry_unsupported()
    if getattr(sys, "frozen", False):
        return "Nothing to do: this build of Gadgetry added itself to the app menu when it was installed."
    if FLATPAK_INFO.exists():
        return "Nothing to do: the Flatpak already adds Gadgetry to the app menu."
    if SYSTEM_DESKTOP.exists():
        return f"Nothing to do: Gadgetry is already installed system-wide ({SYSTEM_DESKTOP})."
    data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    pkg = PACKAGING_DIR
    src = pkg / f"{APP_ID}.desktop"
    text = src.read_text(encoding="utf-8") if src.is_file() else DESKTOP
    exec_line = "Exec=" + " ".join(_desktop_arg(a) for a in self_command("gui"))
    text = re.sub(r"(?m)^Exec=.*$", lambda _m: exec_line, text)
    apps_dir = data / "applications"
    apps_dir.mkdir(parents=True, exist_ok=True)
    dest = apps_dir / f"{APP_ID}.desktop"
    dest.write_text(text, encoding="utf-8")
    hicolor = data / "icons" / "hicolor"
    for name, sub in ((f"{APP_ID}.svg", "scalable"), (f"{APP_ID}-symbolic.svg", "symbolic")):
        if (pkg / "icons" / name).is_file():
            d = hicolor / sub / "apps"
            d.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(pkg / "icons" / name, d / name)
    stale = [apps_dir / "phonekit.desktop"]
    for old_id in STALE_IDS:
        stale += [apps_dir / f"{old_id}.desktop", hicolor / "scalable" / "apps" / f"{old_id}.svg",
                  hicolor / "symbolic" / "apps" / f"{old_id}-symbolic.svg"]
    for f in stale:
        if f.is_file():
            f.unlink()
    tool = shutil.which("update-desktop-database")
    if tool:
        try:
            subprocess.run([tool, str(apps_dir)], capture_output=True, timeout=20)
        except (OSError, subprocess.SubprocessError):
            pass
    return f"Added Gadgetry to the app menu ({tilde(dest)})"


# The phone pages, in ui/phonepages.py (imported last: it takes Page and the helpers above from here).
from .phonepages import (  # noqa: E402,F401
    OverviewPage, DevicePage, APP_ACTIONS, APPLIES, STATE_WORDS, CAPS_FEATURE, MORE_ACTIONS, AppsPage, RISK_PILLS,
    debloat_status_pill, DebloatPage, APK_PILLS, ApkPage, SETTINGS_PILLS, SettingsPage, EXPORT_WORDS, export_text,
    BackupPage, FilesPage, MAINT, ToolsPage, undo_icon, UndoPage, PAGES, GROUPS)
