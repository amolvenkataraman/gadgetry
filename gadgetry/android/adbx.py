"""ADB access. Builds on phone_backup.Adb (same exec-out/reconnect behaviour), adds: a configurable adb binary
($GADGETRY_ADB), commands that need the exit code, and `change()` / `change_adb()`, the only two ways gadgetry
mutates a phone. Both honour the context's dry-run flag: in a dry run they log what they would do and issue nothing.
"""
from __future__ import annotations

import functools
import ntpath
import os
import posixpath
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field

from ..common import NO_WINDOW, Ctx, q
from . import phone_backup

ADB = os.environ.get("GADGETRY_ADB", "adb")

# What pm/cmd/am print when something went wrong, even with exit code 0 on old shells.
FAIL_RE = re.compile(r"^(Failure|Error|Exception|java\.|cmd: Failure|Security exception|Unknown package|"
                     r"Package not found|Bad component|adb: error|adb: failed|error:)", re.M | re.I)


def adb_candidates(platform: str | None = None, env: dict | None = None) -> list[str]:
    """Where platform-tools' adb usually is when it isn't on PATH (most of all for apps started from the Start menu
    or Finder, which don't see a shell's PATH). In order: $ANDROID_HOME / $ANDROID_SDK_ROOT, Android Studio's SDK,
    then the package managers. Linux: none (adb comes from the distribution, on PATH)."""
    env = os.environ if env is None else env
    plat = platform or sys.platform
    win = plat.startswith("win")
    if not win and plat != "darwin":
        return []
    exe = "adb.exe" if win else "adb"
    j = ntpath.join if win else posixpath.join
    home = env.get("USERPROFILE" if win else "HOME") or os.path.expanduser("~")
    out = [j(env[k], "platform-tools", exe) for k in ("ANDROID_HOME", "ANDROID_SDK_ROOT") if env.get(k)]
    if win:
        local = env.get("LOCALAPPDATA") or j(home, "AppData", "Local")
        out += [j(local, "Android", "Sdk", "platform-tools", exe),                   # Android Studio's default SDK
                j(env.get("ProgramFiles") or "C:\\Program Files", "platform-tools", exe),
                j(env.get("ProgramFiles(x86)") or "C:\\Program Files (x86)", "Android", "android-sdk",
                  "platform-tools", exe),
                j(env.get("SCOOP") or j(home, "scoop"), "shims", exe),              # scoop install adb
                j(env.get("ChocolateyInstall") or "C:\\ProgramData\\chocolatey", "bin", exe),   # choco install adb
                j(home, "platform-tools", exe), "C:\\platform-tools\\" + exe]    # the zip, unpacked by hand
    else:
        out += [j(home, "Library", "Android", "sdk", "platform-tools", exe),         # Android Studio's default SDK
                "/opt/homebrew/bin/adb", "/usr/local/bin/adb",                       # brew install --cask android-platform-tools
                j(home, "platform-tools", exe)]
    seen, res = set(), []
    for c in out:
        if c not in seen:
            seen.add(c)
            res.append(c)
    return res


_FOUND: dict[str, str] = {}


def find_adb(platform: str | None = None, env: dict | None = None, which=shutil.which, isfile=os.path.isfile) -> str:
    """"adb" when it's on PATH (as before), else the first adb in adb_candidates(), else "adb" (so the error says
    adb is missing)."""
    if which("adb"):
        return "adb"
    return next((c for c in adb_candidates(platform, env) if isfile(c)), "adb")


def adb_bin() -> str:
    """$GADGETRY_ADB, else adb on PATH, else (Windows/macOS) a usual platform-tools location. Looked up once per
    PATH value."""
    if os.environ.get("GADGETRY_ADB"):
        return os.environ["GADGETRY_ADB"]
    if ADB != "adb":
        return ADB
    key = os.environ.get("PATH", "")
    if key not in _FOUND:
        _FOUND[key] = find_adb() if sys.platform.startswith("win") or sys.platform == "darwin" else "adb"
    return _FOUND[key]


def run_adb(args: list[str], timeout: float = 60, input: bytes | None = None) -> subprocess.CompletedProcess:
    return subprocess.run([adb_bin(), *args], capture_output=True, timeout=timeout, input=input, **NO_WINDOW)


@functools.lru_cache(maxsize=1)
def adb_caps() -> dict:
    """Which adb features this binary has. platform-tools < 30 (e.g. Debian's 28.0.2) has no pair/mdns."""
    try:
        v = run_adb(["version"], timeout=10).stdout.decode(errors="replace")
        h = run_adb(["help"], timeout=10)
        helptext = (h.stdout + h.stderr).decode(errors="replace")
    except (OSError, subprocess.TimeoutExpired) as e:
        return {"ok": False, "error": str(e), "bin": adb_bin(), "version": "", "pair": False, "mdns": False}
    m = re.search(r"Version ([\w.\-]+)", v)
    return {"ok": True, "bin": adb_bin(), "version": m[1] if m else v.strip().splitlines()[0] if v else "?",
            "pair": bool(re.search(r"^\s*pair\b", helptext, re.M)),
            "mdns": bool(re.search(r"^\s*mdns\b", helptext, re.M))}


# Plain-language help for every `adb devices` state other than "device" (the only one gadgetry can use).
UDEV_FIX = ("echo 'SUBSYSTEM==\"usb\", ENV{ID_USB_INTERFACES}==\"*:ff420?:*\", MODE=\"0660\", TAG+=\"uaccess\"' "
            "| sudo tee /etc/udev/rules.d/51-android.rules && sudo udevadm control --reload-rules && "
            "sudo udevadm trigger")
STATE_HELP = {
    "device": "",
    "unauthorized": "Unlock the phone and tap Allow on the \"Allow USB debugging?\" prompt. No prompt? Unplug and "
                    "replug, or use Developer options > Revoke USB debugging authorisations and reconnect.",
    "offline": "adb lost the connection. Unplug and replug (try another cable or port), or run "
               "`adb reconnect offline`. Over Wi-Fi: reconnect, the phone may have changed IP or rebooted.",
    "no permissions": "Linux can't open the phone's USB device. Add a udev rule, then replug the phone:\n  "
                      + UDEV_FIX + "\n(Debian/Ubuntu also ship rules in android-sdk-platform-tools-common; older "
                      "setups use the plugdev group instead of TAG+=\"uaccess\".)",
    "recovery": "The phone is in recovery mode. Choose \"Reboot system now\" on it; gadgetry needs a normally "
                "booted phone.",
    "sideload": "The phone is waiting for `adb sideload` (recovery). Reboot it normally to use gadgetry.",
    "rescue": "The phone is in rescue mode (recovery). Reboot it normally to use gadgetry.",
    "bootloader": "The phone is in the bootloader (fastboot). Use the volume keys to choose Start / Reboot system.",
    "authorizing": "adb is still checking the phone's key. Wait a few seconds and rescan; if it stays, replug.",
    "connecting": "adb is still connecting. Rescan in a few seconds; over Wi-Fi check both are on the same network.",
    "host": "That's an adb host connection, not a phone.",
}
_WINDOWS_DRIVER = " On Windows also install the phone maker's USB driver (or Google USB Driver)."

# The "no phone found" checklist, per system. Google's pages: https://developer.android.com/studio/run/win-usb
# (Google USB Driver, Pixel/Nexus), https://developer.android.com/studio/run/oem-usb (other makers); Samsung's own
# driver: https://developer.samsung.com/android-usb-driver . macOS and Linux need no USB driver.
WINDOWS_DRIVER_HELP = [
    "Windows: Samsung phones need Samsung's Android USB Driver (developer.samsung.com/android-usb-driver). Pixel "
    "and Nexus phones need the Google USB Driver (developer.android.com/studio/run/win-usb). Other makers have "
    "their own driver (developer.android.com/studio/run/oem-usb). All are free. Replug the phone afterwards.",
    "Windows: in Device Manager the phone should appear as \"Android Composite ADB Interface\" (or \"ADB "
    "Interface\"), not with a yellow warning sign.",
]
MAC_HELP = [
    "macOS: no driver is needed. Quit Android File Transfer, OpenMTP or Smart Switch if they're open: they can hold "
    "the phone's USB connection.",
]


def no_device_checklist(platform: str | None = None) -> list[str]:
    """caps.NO_DEVICE_CHECKLIST with only this system's lines: the udev line on Linux, the driver lines on
    Windows, the macOS line on macOS."""
    from . import caps
    plat = platform or sys.platform
    win, mac = plat.startswith("win"), plat == "darwin"
    out = [c for c in caps.NO_DEVICE_CHECKLIST
           if not (c.startswith("Linux:") and (win or mac)) and not (c.startswith("Windows:") and not win)]
    if win:
        out = [c for c in out if not c.startswith("Windows:")] + WINDOWS_DRIVER_HELP
    elif mac:
        out += MAC_HELP
    return out


def state_help(state: str, platform: str | None = None) -> str:
    """'' for a usable phone, else what the state means and how to fix it."""
    platform = platform or sys.platform
    win = platform.startswith("win")
    if state == "no permissions" and win:
        return ("Windows can't open the phone: install the phone maker's USB driver (Samsung: Samsung Android USB "
                "Driver; Pixel: Google USB Driver), then replug it.")
    h = STATE_HELP.get(state)
    if h is None:
        return f"adb reports the phone as '{state}'; gadgetry only works with a phone in the 'device' state."
    return h + (_WINDOWS_DRIVER if win and state in ("unauthorized", "offline") else "")


LAST_HOST_STDERR: dict[str, str] = {"text": ""}         # for caps.host_info(): "server version doesn't match"
_KV_RE = re.compile(r"^[a-z_]+:\S")


def parse_devices(text: str) -> list[dict]:
    """`adb devices -l` text -> [{serial, state, usable, help, model, product, device, transport_id, usb,
    wireless}]. The state may be several words ("no permissions (...udev rules...); see [url]"): it runs up to
    the first key:value token."""
    devs = []
    for line in text.splitlines():
        if not line.strip() or line.startswith(("List of devices", "*", "adb server", "adb: ")):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        i = 1
        while i < len(parts) and not _KV_RE.match(parts[i]):
            i += 1
        raw = " ".join(parts[1:i])
        state = "no permissions" if raw.startswith("no permissions") else raw
        d = {"serial": parts[0], "state": state}
        if raw != state:
            d["state_detail"] = raw
        for kv in parts[i:]:
            if ":" in kv:
                k, v = kv.split(":", 1)
                d[k] = v
        d["wireless"] = bool(re.match(r"^[\d.]+:\d+$", d["serial"]) or "._adb-tls-connect" in d["serial"])
        d["usable"] = state == "device"
        d["help"] = state_help(state)
        devs.append(d)
    return devs


def list_devices() -> list[dict]:
    """`adb devices -l` -> see parse_devices."""
    p = run_adb(["devices", "-l"], timeout=15)
    LAST_HOST_STDERR["text"] = p.stderr.decode(errors="replace") + "\n".join(
        ln for ln in p.stdout.decode(errors="replace").splitlines() if ln.startswith(("*", "adb server")))
    return parse_devices(p.stdout.decode(errors="replace"))


@dataclass
class Res:
    ok: bool
    out: str = ""
    dry: bool = False
    cmd: list = field(default_factory=list)


_SERIALNO: dict[str, str] = {}


class Device(phone_backup.Adb):
    """One phone. Read helpers run immediately; change()/change_adb() respect ctx.dry_run."""

    def __init__(self, serial: str, ctx: Ctx | None = None):
        super().__init__(serial)
        self.ctx = ctx or Ctx()
        self._props: dict | None = None

    # phone_backup.Adb hard-codes "adb"; route everything through the configurable binary.
    def _cmd(self, *args):
        return [adb_bin(), "-s", self.serial, *args]

    def alive(self) -> bool:
        p = subprocess.run(self._cmd("get-state"), capture_output=True, text=True, **NO_WINDOW)
        return p.stdout.strip() == "device"

    def wait_back(self, timeout=120):
        self.ctx.log(f"  phone disconnected; waiting up to {timeout}s for it to come back...")
        try:
            subprocess.run(self._cmd("wait-for-device"), timeout=timeout, capture_output=True, **NO_WINDOW)
        except subprocess.TimeoutExpired:
            raise RuntimeError("phone did not come back")
        time.sleep(2)

    # ---- read-only ----
    def read(self, cmd: str, check: bool = False) -> str:
        """Run a read-only shell command (exec-out), return its text. check=False: errors give ''."""
        try:
            return self.text(cmd) if check else self.out(cmd, check=False).decode("utf-8", errors="replace")
        except RuntimeError:
            if check:
                raise
            return ""

    def sh(self, cmd: str, timeout: float = 300) -> tuple[int, str]:
        """`adb shell cmd` with exit code (shell v2) and stdout+stderr merged."""
        p = subprocess.run(self._cmd("shell", cmd), capture_output=True, timeout=timeout, **NO_WINDOW)
        return p.returncode, (p.stdout + p.stderr).decode("utf-8", errors="replace")

    def props(self, refresh: bool = False) -> dict:
        if self._props is None or refresh:
            txt = self.read("getprop")
            self._props = dict(re.findall(r"^\[([^\]]+)\]: \[(.*)\]$", txt, re.M))
        return self._props

    def key(self) -> str:
        """Stable id for undo logs etc.: ro.serialno (the same over USB and Wi-Fi), else the adb serial."""
        if self.serial not in _SERIALNO:
            sn = self.props().get("ro.serialno", "").strip()
            _SERIALNO[self.serial] = sn or self.serial
        return _SERIALNO[self.serial]

    def sdk(self) -> int:
        try:
            return int(self.props().get("ro.build.version.sdk", "0"))
        except ValueError:
            return 0

    # ---- mutating: the only two entry points ----
    def change(self, cmd: str, timeout: float = 300) -> Res:
        shown = f"adb -s {self.serial} shell {cmd}"
        if self.ctx.dry_run:
            self.ctx.log(f"  [dry-run] {shown}")
            return Res(True, "", dry=True, cmd=["shell", cmd])
        try:
            rc, out = self.sh(cmd, timeout=timeout)
        except subprocess.TimeoutExpired:
            self.ctx.log(f"  timed out: {shown}")
            return Res(False, "timed out", cmd=["shell", cmd])
        ok = rc == 0 and not FAIL_RE.search(out)
        self.ctx.log(f"  {'ok' if ok else 'FAILED'}: {cmd}" + (f"  -> {out.strip()[:300]}" if out.strip() else ""))
        return Res(ok, out, cmd=["shell", cmd])

    def change_adb(self, args: list[str], timeout: float = 600) -> Res:
        shown = "adb -s " + self.serial + " " + " ".join(q(a) for a in args)
        if self.ctx.dry_run:
            self.ctx.log(f"  [dry-run] {shown}")
            return Res(True, "", dry=True, cmd=list(args))
        try:
            p = subprocess.run(self._cmd(*args), capture_output=True, timeout=timeout, **NO_WINDOW)
        except subprocess.TimeoutExpired:
            self.ctx.log(f"  timed out: {shown}")
            return Res(False, "timed out", cmd=list(args))
        out = (p.stdout + p.stderr).decode("utf-8", errors="replace")
        ok = p.returncode == 0 and not FAIL_RE.search(out)
        self.ctx.log(f"  {'ok' if ok else 'FAILED'}: {shown}" + (f"  -> {out.strip()[-300:]}" if out.strip() else ""))
        return Res(ok, out, cmd=list(args))

    def pull(self, remote: str, local: str, timeout: float = 3600) -> Res:
        """Copy phone -> laptop. Not a phone mutation, so it runs in dry runs too only when asked to (callers decide)."""
        p = subprocess.run(self._cmd("pull", remote, local), capture_output=True, timeout=timeout, **NO_WINDOW)
        out = (p.stdout + p.stderr).decode("utf-8", errors="replace")
        # not a plain "error" substring test: "/sdcard/error.log: 1 file pulled." is a success
        return Res(p.returncode == 0 and not FAIL_RE.search(out), out, cmd=["pull", remote, local])


# ---- wireless --------------------------------------------------------------------------------------------
def mdns_services() -> list[dict]:
    if not adb_caps()["mdns"]:
        return []
    out = run_adb(["mdns", "services"], timeout=15).stdout.decode(errors="replace")
    res = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 3 and "._tcp" in parts[1]:
            res.append({"name": parts[0], "type": parts[1].rstrip("."), "addr": parts[2],
                        "kind": "pairing" if "pairing" in parts[1] else "connect"})
    return res


HOSTPORT_RE = re.compile(r"^[A-Za-z0-9.\-:\[\]]+(:\d{1,5})?$")


def _hostport(hp: str) -> str:
    if not isinstance(hp, str) or not HOSTPORT_RE.match(hp):
        raise ValueError(f"invalid host[:port]: {hp!r}")
    return hp


def wireless(ctx: Ctx, op: str, hostport: str, code: str = "") -> Res:
    """pair / connect / disconnect. These change adb's connection list, not the phone, but are still logged."""
    hp = _hostport(hostport)
    if op == "pair":
        if not adb_caps()["pair"]:
            return Res(False, f"this adb ({adb_caps()['version']}) has no 'pair' command: Android 11+ wireless "
                              "pairing needs platform-tools 30+ (set GADGETRY_ADB to a newer adb). The legacy "
                              "route still works: USB first, then 'adb tcpip 5555' and connect.")
        if not re.match(r"^\d{6}$", code or ""):
            return Res(False, "pairing code must be the 6 digits shown on the phone")
        args = ["pair", hp, code]
    elif op in ("connect", "disconnect"):
        args = [op, hp]
    else:
        raise ValueError(op)
    if ctx.dry_run:
        ctx.log(f"  [dry-run] adb {' '.join(args[:2])}{' ******' if op == 'pair' else ''}")
        return Res(True, "", dry=True)
    p = run_adb(args, timeout=30)
    out = (p.stdout + p.stderr).decode(errors="replace").strip()
    ok = p.returncode == 0 and not re.search(r"fail|unable|cannot|error", out, re.I)
    ctx.log(f"  adb {op} {hp}: {out}")
    return Res(ok, out)


def wifi_ip(dev: Device) -> str:
    """The phone's LAN address: wlan0 first, else any up interface that isn't loopback or mobile data
    (TVs use eth0, some phones name Wi-Fi differently)."""
    m = re.search(r"inet (\d+\.\d+\.\d+\.\d+)", dev.read("ip -f inet addr show wlan0"))
    if m:
        return m[1]
    best = ""
    for m in re.finditer(r"inet (\d+\.\d+\.\d+\.\d+)\S* .*?(\S+)$", dev.read("ip -f inet addr show"), re.M):
        ip, ifc = m[1], m[2]
        if ip.startswith("127.") or re.match(r"(lo|rmnet|ccmni|dummy|tun|v4-|clat|ifb|r_rmnet)", ifc):
            continue
        if re.match(r"(wlan|eth|wifi|en)", ifc):
            return ip
        best = best or ip
    return best


def tcpip(dev: Device, port: int = 5555) -> Res:
    """Legacy wireless (any Android): over USB, restart adbd on TCP, then `adb connect ip:port`."""
    port = int(port)
    if not 1024 <= port <= 65535:
        raise ValueError("port must be 1024-65535")
    ip = wifi_ip(dev)
    r = dev.change_adb(["tcpip", str(port)], timeout=30)
    r.out = (r.out + f"\nphone Wi-Fi IP: {ip or 'unknown (is Wi-Fi on?)'}; next: connect {ip or '<ip>'}:{port}").strip()
    return r
