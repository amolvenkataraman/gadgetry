"""Shared bits: data paths, input validation, the action context (log / dry-run / cancel)."""
from __future__ import annotations

import datetime as dt
import importlib
import json
import os
import re
import shlex
import subprocess
import sys
import threading
from pathlib import Path, PurePosixPath

PKG_DIR = Path(__file__).resolve().parent                # the `gadgetry` package
SOURCE_ROOT = PKG_DIR.parent                              # repository checkout (or /usr/lib/gadgetry when installed)
PACKAGING_DIR = SOURCE_ROOT / "packaging"                 # desktop files and icons; only present in a checkout
SYSTEM_LIB = Path("/usr/lib/gadgetry")                    # where the .deb puts the package


def is_system_install() -> bool:
    """Installed from the .deb: `gadgetry` is on PATH and the package lives in /usr/lib/gadgetry."""
    return SOURCE_ROOT == SYSTEM_LIB


def self_command(*args: str) -> list[str]:
    """argv that runs this Gadgetry with `args`: the installed command, a frozen build's own executable, or this
    checkout (running the package folder, whose __main__ puts it on sys.path)."""
    if is_system_install():
        return ["gadgetry", *args]
    if getattr(sys, "frozen", False):
        return [sys.executable, *args]
    return [sys.executable, str(PKG_DIR), *args]


def _platform(platform: str | None = None) -> str:
    """'linux' | 'windows' | 'mac' (anything that isn't Windows or macOS counts as Linux: the BSDs use XDG too)."""
    p = platform or sys.platform
    return "windows" if p.startswith(("win", "cygwin", "msys")) else "mac" if p in ("darwin", "mac") else "linux"


def home(platform: str | None = None, env: dict | None = None) -> Path:
    """Where gadgetry keeps undo logs, snapshots, captures, APK backups. $GADGETRY_HOME overrides everywhere.
    Linux: $XDG_DATA_HOME/gadgetry (~/.local/share/gadgetry). Windows: %LOCALAPPDATA%\\Gadgetry (machine-local:
    APK backups and captures are big, they shouldn't roam). macOS: ~/Library/Application Support/Gadgetry."""
    env = os.environ if env is None else env
    if env.get("GADGETRY_HOME"):
        return Path(env["GADGETRY_HOME"])
    plat = _platform(platform)
    if plat == "windows":
        base = env.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "Gadgetry"
    if plat == "mac":
        return Path.home() / "Library" / "Application Support" / "Gadgetry"
    base = env.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "gadgetry"


def config_dir(platform: str | None = None, env: dict | None = None) -> Path:
    """Settings (gui.json). Not moved by $GADGETRY_HOME, as before. Linux: $XDG_CONFIG_HOME/gadgetry (~/.config/
    gadgetry, what GLib.get_user_config_dir() gives). Windows: %APPDATA%\\Gadgetry (roams with the profile).
    macOS: the same folder as the data, ~/Library/Application Support/Gadgetry. ~/Library/Preferences is for
    plist files that cfprefsd manages; Apple asks apps not to put other files there."""
    env = os.environ if env is None else env
    plat = _platform(platform)
    if plat == "windows":
        base = env.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base) / "Gadgetry"
    if plat == "mac":
        return Path.home() / "Library" / "Application Support" / "Gadgetry"
    base = env.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "gadgetry"


def migrate_legacy_dirs() -> list[str]:
    """The app was called phonekit until 2026-12. On start-up (not in tests: skipped when $GADGETRY_HOME is set),
    move ~/.local/share/phonekit and ~/.config/phonekit to the new names with one same-folder rename each.
    If the new folder already exists, or the rename fails, nothing is moved. Returns what was moved.
    Linux only: phonekit never ran anywhere else."""
    if os.environ.get("GADGETRY_HOME") or _platform() != "linux":
        return []
    moved = []
    for new in (home(), config_dir()):
        old = new.with_name("phonekit")
        if not new.exists() and old.is_dir():
            try:
                old.rename(new)
                moved.append(f"{old} -> {new}")
            except OSError:
                pass
    return moved


def tilde(path) -> str:
    """A path for display: under the user's home it starts with ~ (shorter, and keeps the username out of
    screenshots). Anything else is returned as is."""
    s = str(path)
    try:
        rel = Path(s).relative_to(Path.home())
    except ValueError:
        return s
    return "~" if rel == Path(".") else str(Path("~") / rel)


def device_dir(devkey: str) -> Path:
    return home() / "devices" / safe_name(devkey)


def safe_name(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", s).strip("_") or "x"


def now_iso() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


def stamp() -> str:
    return dt.datetime.now().strftime("%Y%m%d-%H%M%S")


def write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(obj, indent=1, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def read_json(path: Path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


# ---- validation: everything below ends up inside a shell command on the phone ----------------------------
PKG_RE = re.compile(r"^[A-Za-z0-9_]+(\.[A-Za-z0-9_]+)*$")
PERM_RE = re.compile(r"^[A-Za-z0-9_.]+$")
OP_RE = re.compile(r"^[A-Za-z0-9_:.]+$")
KEY_RE = re.compile(r"^[A-Za-z0-9_.:\-]+$")
COMPONENT_RE = re.compile(r"^[A-Za-z0-9_.]+/[A-Za-z0-9_.$]+$")
NAMESPACES = ("system", "secure", "global")
APPOPS_MODES = ("allow", "ignore", "deny", "default", "foreground")
SDCARD_ROOTS = ("/sdcard", "/storage/emulated/0", "/storage/self/primary")


class BadInput(ValueError):
    pass


def check(value: str, rx: re.Pattern, what: str) -> str:
    if not isinstance(value, str) or not rx.match(value):
        raise BadInput(f"invalid {what}: {value!r}")
    return value


def pkg(value: str) -> str:
    return check(value, PKG_RE, "package name")


def user_id(value) -> int:
    """An Android user id (0 = the owner; 10+ secondary users and work profiles, 95 Dual Messenger, 150 Secure
    Folder, 999 Xiaomi dual apps)."""
    try:
        u = int(value if value is not None else 0)
    except (TypeError, ValueError):
        raise BadInput(f"invalid user id: {value!r}")
    if not 0 <= u < 100000 or isinstance(value, bool):
        raise BadInput(f"invalid user id: {value!r}")
    return u


def sdcard_path(p: str) -> str:
    """Normalise a phone path and refuse anything outside shared storage."""
    if not isinstance(p, str) or not p.startswith("/") or "\x00" in p or "\n" in p:
        raise BadInput(f"invalid phone path: {p!r}")
    parts = []
    for seg in PurePosixPath(p).parts[1:]:
        if seg == "..":
            raise BadInput("'..' is not allowed in phone paths")
        if seg != ".":
            parts.append(seg)
    norm = "/" + "/".join(parts)
    if not any(norm == r or norm.startswith(r + "/") for r in SDCARD_ROOTS):
        raise BadInput(f"only shared storage (/sdcard) is allowed, not {norm}")
    return norm


q = shlex.quote


# ---- action context -------------------------------------------------------------------------------------
class Ctx:
    """Passed to every action: where log lines go, whether this is a dry run, and a cancel flag.
    The CLI prints; a UI job appends to its log buffer."""

    def __init__(self, log=None, dry_run: bool = False, cancel: threading.Event | None = None, job=None):
        self._log = log or (lambda m: print(m, flush=True))
        self.dry_run = dry_run
        self.cancel_event = cancel or threading.Event()
        self.job = job
        self.result = None

    def log(self, msg: str) -> None:
        self._log(str(msg))

    def cancelled(self) -> bool:
        return self.cancel_event.is_set()


# Windows: keep adb/scrcpy from flashing a console window for every call ({} elsewhere).
NO_WINDOW: dict = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}


# ---- file names on Windows -------------------------------------------------------------------------------
# Windows refuses < > : " / \ | ? * and control characters in a file name, drops trailing dots and spaces, and
# reserves CON PRN AUX NUL COM1-9 LPT1-9 (also with an extension: "aux.txt"). See "Naming Files, Paths, and
# Namespaces": https://learn.microsoft.com/windows/win32/fileio/naming-a-file . Names from phones and cameras can
# hold any of these ("Screenshot 10:30.png", "what?.mp4"). win_name() maps them deterministically to look-alike
# full-width characters (":" -> U+FF1A), so the result is still readable, different inputs stay different, and
# the same input always gives the same name (the import index and a re-run agree). Used on Windows only.
_WIN_BAD = '<>:"/\\|?*'
_WIN_MAP = {ord(c): chr(ord(c) + 0xFEE0) for c in _WIN_BAD}                  # full-width forms U+FF01..U+FF5E
_WIN_MAP.update({c: chr(0x2400 + c) for c in range(32)})                    # control chars -> control pictures
WIN_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10)),
                "COM\u00b9", "COM\u00b2", "COM\u00b3", "LPT\u00b9", "LPT\u00b2", "LPT\u00b3", "CONIN$", "CONOUT$"}


def win_name(name: str) -> str:
    """One path segment made safe for NTFS/exFAT/FAT on Windows. Unchanged when it already is."""
    s = str(name).translate(_WIN_MAP)
    n = len(s.rstrip(". "))
    s = s[:n] + s[n:].replace(".", "\uff0e").replace(" ", "\u3000")    # trailing dots/spaces: keep them visible
    stem, dot, ext = s.partition(".")
    if stem.upper().rstrip(" ") in WIN_RESERVED:
        s = stem + "_" + dot + ext                                           # CON.txt -> CON_.txt
    return s or "_"


def is_windows(platform: str | None = None) -> bool:
    return _platform(platform) == "windows"


# ---- what this computer can do -----------------------------------------------------------------------------
def host_os(platform: str | None = None) -> str:
    """'linux' | 'windows' | 'mac'."""
    return _platform(platform)


OS_NAMES = {"linux": "Linux", "windows": "Windows", "mac": "macOS"}

# Used until storage.py / camera.py offer platform_support() themselves (their own answer always wins).
_FALLBACK_WHY = {
    "storage": "SD card and USB drive management (list, format, check, images) uses UDisks2, which only Linux has. "
               "It isn't available on {os} yet: a native backend is being written. Importing photos from a card "
               "still works: import the card's {where} as a folder.",
    "camera": "Cameras and phones in file-transfer mode (PTP/MTP) are read through gvfs, which only Linux has. It "
              "isn't available on {os} yet: a native backend is being written. Meanwhile copy the files off with "
              "{tool}, or put the card in a card reader and import that folder.",
}


def feature_support(kind: str, platform: str | None = None) -> tuple[bool, str]:
    """(usable?, plain reason if not) for "storage" or "camera" on this computer. Asks the module's own
    platform_support() when it has one; otherwise Linux is assumed to work and other systems not."""
    try:
        mod = importlib.import_module(f".devices.{kind}", __package__)
    except Exception as e:                     # noqa: BLE001  (a backend that can't even load: say why, don't crash)
        return False, f"{kind} support couldn't be loaded on this computer: {e}"
    fn = getattr(mod, "platform_support", None)
    if callable(fn):
        try:
            ok, why = fn()
            return bool(ok), str(why or "")
        except Exception as e:                 # noqa: BLE001
            return False, f"{kind} support isn't working on this computer: {e}"
    plat = _platform(platform)
    if plat == "linux":
        return True, ""
    return False, _FALLBACK_WHY[kind].format(
        os=OS_NAMES[plat], where="drive letter (for example E:\\)" if plat == "windows" else "volume (/Volumes/…)",
        tool="File Explorer" if plat == "windows" else "Image Capture")


def open_with_system(path, platform: str | None = None, run=None, startfile=None) -> str:
    """Open a file or folder with the system's default app, without a console window. '' on success, else why.
    Windows: os.startfile; macOS: `open`; Linux: `gio open`, else xdg-open (the GUI uses GIO directly there).
    `run` (argv -> None) and `startfile` are for tests."""
    p = os.path.abspath(os.fspath(path))
    if not os.path.exists(p):
        return f"{p} doesn't exist (any more)"
    plat = _platform(platform)
    try:
        if plat == "windows":
            (startfile or os.startfile)(p)                    # noqa: S606  (exists on Windows only)
            return ""
        import shutil as _sh
        cmd = ["open", p] if plat == "mac" else ["gio", "open", p] if _sh.which("gio") else ["xdg-open", p]
        (run or (lambda c: subprocess.Popen(c, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                            start_new_session=True, **NO_WINDOW)))(cmd)
        return ""
    except (OSError, AttributeError) as e:
        return f"couldn't open {p}: {e}"


def desktop_entry_unsupported(platform: str | None = None) -> str:
    """What `install-desktop` says off Linux, where there is no freedesktop app menu to add to."""
    plat = _platform(platform)
    if plat == "windows":
        return ("Nothing to do on Windows: the installer (gadgetry-<version>-setup.exe) adds Gadgetry to the Start "
                "menu. With the zip, right-click gadgetry.exe > Pin to Start, or make a shortcut to it.")
    if plat == "mac":
        return "Nothing to do on macOS: drag gadgetry.app into Applications; Launchpad and Spotlight find it there."
    return "Nothing to do: install-desktop only knows the Linux (freedesktop) app menu."
