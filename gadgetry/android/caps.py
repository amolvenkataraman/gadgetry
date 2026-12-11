"""What this phone (and this laptop's adb) can do, probed once and cached per serial.

probe() runs one read-only `exec-out` script that prints sections (props, `cmd -l`, users, shell tools, ...),
so detection costs a single adb round-trip. Derived policies (how to restore, whether system apps can be
removed, ...) live on Caps so every module picks commands the same way. explain_error() turns the OEM/Android
refusals people actually hit into one plain instruction for this phone's skin.
"""
from __future__ import annotations

import os
import re
import shutil
import sys
from dataclasses import asdict, dataclass, field

from . import adbx
from ..common import BadInput

MARK = "==pk:"
TOOLS = ("pidof", "stat", "xargs", "du", "find", "timeout", "sed")
# One shell script, one round-trip. Each section starts with "==pk:<name>"; the fake adb answers per section.
SECTIONS = [
    ("props", "getprop"),
    ("cmd", "cmd -l 2>&1"),
    ("users", 'users=$(pm list users 2>&1); echo "$users"'),
    ("current", "am get-current-user 2>/dev/null"),
    ("tools", "for t in " + " ".join(TOOLS) + "; do command -v $t >/dev/null 2>&1 && echo $t; done"),
    # users the shell can't reach (Samsung Secure Folder is user 150): their package list is a SecurityException
    ("access", "for u in $(echo \"$users\" | sed -n 's/.*UserInfo{\\([0-9]*\\):.*/\\1/p'); do [ \"$u\" = 0 ] || "
               "echo \"$u $(pm list packages --user $u 2>&1 | head -n 1)\"; done"),
]
SCRIPT = "; ".join(f"echo {MARK}{name}; {body}" for name, body in SECTIONS)

SECURE_FOLDER_IDS = range(150, 161)


class UserLocked(BadInput):
    """The shell can't reach that Android user (Secure Folder, a locked work profile)."""


@dataclass
class Caps:
    serial: str = ""
    sdk: int = 0
    release: str = ""
    manufacturer: str = ""
    brand: str = ""
    model: str = ""
    skin: str = "stock"                     # One UI | MIUI | HyperOS | ColorOS | OxygenOS | realme UI | ...
    skin_version: str = ""
    family: str = "other"                   # samsung | xiaomi | oplus | vivo | huawei | other (for advice)
    device_type: str = "phone"              # phone | tv | watch | automotive
    characteristics: str = ""
    low_ram: bool = False
    has_cmd: bool = True
    services: list = field(default_factory=list)
    tools: list = field(default_factory=list)  # shell tools found, plus "logcat --pid" when supported
    users: list = field(default_factory=list)  # [{id, name, running, flags, kind, locked}]
    current_user: int = 0
    guards: dict = field(default_factory=dict)  # feature -> message, from OEM refusals seen this session

    # ---- derived policies ----
    @property
    def restore_cmd(self) -> str:
        return "cmd package install-existing" if self.has_cmd else "pm install-existing"

    @property
    def uninstall_mode(self) -> str:
        """For system apps: "uninstall" (pm uninstall --user), "disable" (Android 17+ refuses removal),
        "none" (removal refused and HyperOS refuses disable-user too)."""
        mode = "disable" if self.sdk >= 37 or "uninstall-system" in self.guards else "uninstall"
        return "none" if mode == "disable" and "disable" in self.guards else mode

    @property
    def bypass_low_target(self) -> bool:
        return self.sdk >= 34

    @property
    def cache_clear(self) -> bool:
        return self.sdk >= 34

    @property
    def archived_apps(self) -> bool:
        return self.sdk >= 35

    def has_tool(self, name: str) -> bool:
        return name in self.tools

    def user(self, uid: int) -> dict | None:
        return next((u for u in self.users if u["id"] == uid), None)

    def check_user(self, uid: int) -> None:
        u = self.user(uid)
        if u and u.get("locked"):
            raise UserLocked(f"user {uid} ({u.get('kind') or u.get('name')}) is locked: Android doesn't let adb "
                             "reach it. Use the apps inside it from the phone itself.")

    def note_guard(self, feature: str, message: str) -> None:
        self.guards[feature] = message

    def why_not(self, feature: str) -> str | None:
        """None if the feature should work here, else a short reason a UI can show next to a greyed-out control."""
        if feature in self.guards:
            return self.guards[feature]
        for need, why in FEATURES.get(feature, ()):
            if not need(self):
                return why
        return None

    def to_dict(self) -> dict:
        d = asdict(self)
        d.update(restore_cmd=self.restore_cmd, uninstall_mode=self.uninstall_mode,
                 bypass_low_target=self.bypass_low_target, cache_clear=self.cache_clear,
                 archived_apps=self.archived_apps,
                 unavailable={f: w for f in FEATURES if (w := self.why_not(f))})
        return d


def _host_pair(_c: Caps) -> bool:
    return bool(adbx.adb_caps().get("pair"))


# feature -> [(requirement, reason shown when it's unmet)]
FEATURES: dict[str, list] = {
    "pair": [(_host_pair, "needs platform-tools 30+ on this laptop (this adb has no 'pair'); set GADGETRY_ADB")],
    "wireless-debugging": [(lambda c: c.sdk >= 30, "needs Android 11+"),
                           (_host_pair, "needs platform-tools 30+ on this laptop; set GADGETRY_ADB")],
    "clear-cache": [(lambda c: c.cache_clear, "needs Android 14+ (use Trim caches instead)")],
    "roles": [(lambda c: c.sdk >= 29, "needs Android 10+")],
    "uninstall-system": [(lambda c: c.uninstall_mode == "uninstall",
                          "Android 17 doesn't allow removing system apps over adb; they are disabled instead")],
    "restore": [],
    "logcat-app": [(lambda c: c.has_tool("logcat --pid") or c.has_tool("pidof"), "needs Android 7+")],
    "screenrecord-long": [(lambda c: c.sdk >= 34, "recordings longer than 3 minutes need Android 14+")],
    "display-id": [(lambda c: c.sdk >= 29, "needs Android 10+")],
    "files": [(lambda c: all(c.has_tool(t) for t in ("find", "xargs", "stat")), "this phone's shell lacks find/stat")],
    "archived": [(lambda c: c.archived_apps, "app archiving needs Android 15+")],
    "phone-pages": [(lambda c: c.device_type == "phone", "not available on TV/watch/car devices")],
}


# ---- skin / device detection ------------------------------------------------------------------------------
def detect_skin(p: dict) -> tuple[str, str, str]:
    """(skin, version, family) from getprop. Order matters: HyperOS phones still carry MIUI props."""
    brand = (p.get("ro.product.brand", "") + " " + p.get("ro.product.manufacturer", "")).lower()
    if p.get("ro.build.version.oneui"):
        v = p["ro.build.version.oneui"]
        if v.isdigit() and len(v) >= 5:                  # 60100 -> 6.1
            v = f"{int(v) // 10000}.{int(v) % 10000 // 100}"
        return "One UI", v, "samsung"
    if p.get("ro.mi.os.version.name"):
        return "HyperOS", p["ro.mi.os.version.name"].removeprefix("OS"), "xiaomi"
    if p.get("ro.miui.ui.version.name"):
        return "MIUI", p["ro.miui.ui.version.name"].lstrip("V"), "xiaomi"
    if p.get("ro.build.version.oplusrom") or p.get("ro.build.version.opporom") or p.get("ro.oxygen.version"):
        v = (p.get("ro.build.version.oplusrom") or p.get("ro.build.version.opporom") or
             p.get("ro.oxygen.version", "")).lstrip("V")
        name = "OxygenOS" if "oneplus" in brand else "realme UI" if "realme" in brand else "ColorOS"
        return name, v, "oplus"
    if p.get("ro.vivo.os.version") or p.get("ro.vivo.os.name"):
        name = "OriginOS" if "origin" in p.get("ro.vivo.os.name", "").lower() else "Funtouch OS"
        return name, p.get("ro.vivo.os.version", ""), "vivo"
    if p.get("hw_sc.build.platform.version"):
        return "HarmonyOS", p["hw_sc.build.platform.version"], "huawei"
    if p.get("ro.build.version.emui"):
        return "EMUI", p["ro.build.version.emui"].split("_")[-1], "huawei"
    if "samsung" in brand:
        return "One UI", "", "samsung"
    if any(b in brand for b in ("xiaomi", "redmi", "poco")):
        return "MIUI", "", "xiaomi"
    if any(b in brand for b in ("oppo", "realme", "oneplus")):
        return ("OxygenOS" if "oneplus" in brand else "ColorOS"), "", "oplus"
    if any(b in brand for b in ("vivo", "iqoo")):
        return "Funtouch OS", "", "vivo"
    return "stock", "", "other"


def device_type(p: dict) -> str:
    ch = p.get("ro.build.characteristics", "")
    for t in ("tv", "watch", "automotive"):
        if t in ch.split(","):
            return t
    return "phone"


USER_RE = re.compile(r"UserInfo\{(\d+):(.*):([0-9a-fA-F]+)\}\s*(running)?")


def parse_users(txt: str, access: str = "", samsung: bool = False) -> list[dict]:
    """`pm list users` -> [{id, name, flags, running, kind, locked}]; `access` = "<id> <first line of pm list
    packages --user id>" per non-zero user (a SecurityException there means the shell can't reach it)."""
    denied = {int(m[1]) for m in re.finditer(r"^(\d+) .*(SecurityException|does not have permission|"
                                              r"not allowed to access)", access, re.M)}
    reached = {int(m[1]) for m in re.finditer(r"^(\d+) package:", access, re.M)}
    out = []
    for m in USER_RE.finditer(txt):
        uid, name, flags = int(m[1]), m[2], int(m[3], 16)
        kind = ("owner" if uid == 0 else "Secure Folder" if "secure folder" in name.lower() or
                (samsung and uid in SECURE_FOLDER_IDS) else "work profile" if flags & 0x20 else
                "Dual Messenger" if uid == 95 or "dual" in name.lower() else
                "dual apps" if uid == 999 or name.lower() in ("xspace", "second space") else
                "guest" if flags & 0x4 else "user")
        out.append({"id": uid, "name": name, "flags": flags, "running": bool(m[4]), "kind": kind,
                    "locked": uid in denied or (kind == "Secure Folder" and uid not in reached)})
    return out or [{"id": 0, "name": "Owner", "flags": 0, "running": True, "kind": "owner", "locked": False}]


def split_sections(txt: str) -> dict[str, str]:
    out, cur = {}, None
    for line in txt.splitlines(keepends=True):
        if line.startswith(MARK):
            cur = line[len(MARK):].strip()
            out[cur] = ""
        elif cur:
            out[cur] += line
    return out


def from_output(serial: str, txt: str) -> tuple[Caps, dict]:
    s = split_sections(txt)
    p = dict(re.findall(r"^\[([^\]]+)\]: \[(.*)\]$", s.get("props", ""), re.M))
    try:
        sdk = int(p.get("ro.build.version.sdk", "0"))
    except ValueError:
        sdk = 0
    skin, ver, fam = detect_skin(p)
    cmd_out = s.get("cmd", "")
    has_cmd = not re.search(r"not found|inaccessible|No such file", cmd_out)
    services = [ln.strip() for ln in cmd_out.splitlines()
                if ln.strip() and not ln.startswith("Currently running")] if has_cmd else []
    tools = [t for t in s.get("tools", "").split() if t in TOOLS]
    if sdk >= 24:
        tools.append("logcat --pid")
    cur = s.get("current", "").strip()
    c = Caps(serial=serial, sdk=sdk, release=p.get("ro.build.version.release", ""),
             manufacturer=p.get("ro.product.manufacturer", ""), brand=p.get("ro.product.brand", ""),
             model=p.get("ro.product.model", ""), skin=skin, skin_version=ver, family=fam,
             device_type=device_type(p), characteristics=p.get("ro.build.characteristics", ""),
             low_ram=p.get("ro.config.low_ram", "") == "true", has_cmd=has_cmd, services=services, tools=tools,
             users=parse_users(s.get("users", ""), s.get("access", ""), fam == "samsung"),
             current_user=int(cur) if cur.isdigit() else 0)
    return c, p


_CACHE: dict[str, Caps] = {}


def probe(dev) -> Caps:
    """One read-only round-trip. Also primes dev.props() so callers don't fetch getprop again."""
    c, p = from_output(dev.serial, dev.read(SCRIPT))
    if p and getattr(dev, "_props", None) is None:
        dev._props = p
    return c


def get(dev, refresh: bool = False) -> Caps:
    """Cached per adb serial for this process; refresh=True re-probes (and forgets OEM refusals seen so far).
    A probe that got no answer (phone gone for a moment) isn't cached."""
    if refresh or dev.serial not in _CACHE:
        c = probe(dev)
        if not c.sdk:
            return c
        _CACHE[dev.serial] = c
    return _CACHE[dev.serial]


def clear(serial: str | None = None) -> None:
    if serial is None:
        _CACHE.clear()
    else:
        _CACHE.pop(serial, None)


# ---- host side ---------------------------------------------------------------------------------------------
MISMATCH_RE = re.compile(r"doesn't match this client|server version|server is out of date", re.I)


def mismatch_message(text: str) -> str | None:
    if not text or not MISMATCH_RE.search(text):
        return None
    return ("Two different adb versions are fighting over the adb server (\"server version doesn't match this "
            "client\"); each one restarts it and drops the phone. Use one adb everywhere: point GADGETRY_ADB and "
            "scrcpy's ADB environment variable at the same binary (platform-tools 30 or newer is best), and close "
            "Android Studio's adb, or run `adb kill-server` once with the one you keep.")


def host_info() -> dict:
    """{bin, path, ok, version, major, pair, mdns, problem, env_adb}. Reads `adb version` / `adb help` (cached in
    adbx.adb_caps) and the last `adb devices` stderr for the server-mismatch warning."""
    c = adbx.adb_caps()
    m = re.match(r"(\d+)", c.get("version") or "")
    major = int(m[1]) if m else 0
    text = str(c.get("error") or "") + " " + adbx.LAST_HOST_STDERR.get("text", "")
    problem = mismatch_message(text)
    env_adb = os.environ.get("ADB", "")
    if not problem and env_adb and os.path.realpath(shutil.which(env_adb) or env_adb) != \
            os.path.realpath(shutil.which(c.get("bin") or "adb") or c.get("bin") or "adb"):
        problem = (f"$ADB (used by scrcpy) is {env_adb} but gadgetry uses {c.get('bin')}: two adb versions can kill "
                   "each other's server. Set GADGETRY_ADB and ADB to the same binary.")
    if not problem and c.get("ok") and major and major < 30:
        note = f"adb {c.get('version')} is old: wireless pairing needs platform-tools 30+."
    else:
        note = ""
    return {"bin": c.get("bin"), "path": shutil.which(c.get("bin") or "adb") or c.get("bin"), "ok": c.get("ok"),
            "version": c.get("version"), "major": major, "pair": c.get("pair"), "mdns": c.get("mdns"),
            "problem": problem, "note": note, "env_adb": env_adb, "error": c.get("error", "")}


# ---- OEM / Android refusals ----------------------------------------------------------------------------------
NO_DEVICE_CHECKLIST = [
    "USB debugging is on (Settings > About phone > tap Build number 7 times, then Developer options).",
    "The cable carries data (try another cable or port; some are charge-only).",
    "The phone is unlocked and you tapped Allow on the USB debugging prompt.",
    "Samsung (One UI 6+): Settings > Security and privacy > Auto Blocker is off; it blocks USB commands.",
    "Linux: a udev rule lets you open the device (see 'no permissions').",
    "Windows: the phone maker's USB driver (or Google USB Driver) is installed.",
]

_SECURITY_SWITCH = {
    "xiaomi": 'On Xiaomi/Redmi/POCO turn on Developer options > "USB debugging (Security settings)" (it needs a '
              'Mi account signed in, and on some models a SIM card), then reconnect.',
    "oplus": 'On Oppo/realme/OnePlus turn on Developer options > "Disable permission monitoring", then reconnect.',
    "vivo": 'On Vivo/iQOO look in Developer options for "USB debugging (Security settings)" or a similar '
            'permission-monitoring switch and turn it on (unverified on Vivo).',
    "samsung": "On Samsung this is usually Knox or a work-profile policy; it can't be changed over adb.",
    "other": 'The phone blocked this adb command. Look in Developer options for a security switch for USB debugging '
             '(Xiaomi: "USB debugging (Security settings)"; Oppo/realme/OnePlus: "Disable permission monitoring").',
}
_INSTALL_SWITCH = {
    "xiaomi": 'On Xiaomi/Redmi/POCO turn on Developer options > "Install via USB" (needs a Mi account; some models '
              'also need a SIM card) and accept the prompt on the phone.',
    "oplus": 'On Oppo/realme/OnePlus accept the install prompt on the phone and turn on Developer options > '
             '"Disable permission monitoring".',
    "vivo": 'On Vivo/iQOO turn on Developer options > "Install via USB" and accept the prompt (unverified on Vivo).',
    "samsung": "Installs over USB are blocked by a device policy (Knox, work profile or Auto Blocker).",
    "other": 'Installs over USB are blocked on the phone. Look in Developer options for "Install via USB" '
             '(Xiaomi, Vivo) or "Disable permission monitoring" (Oppo/realme/OnePlus).',
}

# (regex, code, feature it blocks for the rest of a batch or None, message or callable(caps) -> message)
_RULES: list[tuple[re.Pattern, str, str | None, object]] = [
    (re.compile(r"Shell does not have permission to access user|not allowed to access user", re.I),
     "user-locked", "*", lambda c: "That Android user is locked (Secure Folder or a work profile): adb can't reach "
                                   "it. Use the apps inside it from the phone itself."),
    (re.compile(r"only root can delete system app", re.I), "system-uninstall-refused", "uninstall-system",
     lambda c: "Android 17 doesn't allow removing system apps over adb; disable it instead."),
    (re.compile(r"Cannot disable system packages", re.I), "disable-refused", "disable",
     lambda c: "Disabling system apps is not possible over plain adb on this phone" +
               (" (HyperOS refuses it)." if c and c.skin == "HyperOS" else ".") +
               ("" if c and c.sdk >= 37 else " Uninstalling for the user still works.")),
    (re.compile(r"INSTALL_FAILED_DEPRECATED_SDK_VERSION", re.I), "deprecated-sdk", None,
     lambda c: "The app targets a very old Android version, which this phone refuses to install"
               + (" (gadgetry retries with --bypass-low-target-sdk-block)." if c and c.bypass_low_target else ".")),
    (re.compile(r"INSTALL_FAILED_USER_RESTRICTED", re.I), "install-restricted", "install",
     lambda c: _INSTALL_SWITCH.get(c.family if c else "other", _INSTALL_SWITCH["other"])),
    (re.compile(r"GRANT_RUNTIME_PERMISSIONS|REVOKE_RUNTIME_PERMISSIONS|WRITE_SECURE_SETTINGS|INJECT_EVENTS|"
                r"MANAGE_APP_OPS_MODES|UPDATE_APP_OPS_STATS", re.I), "security-switch", "guard",
     lambda c: _SECURITY_SWITCH.get(c.family if c else "other", _SECURITY_SWITCH["other"])),
    (re.compile(r"no devices/emulators found|device '.*' not found", re.I), "no-device", None,
     lambda c: "No phone found. Check: " + " ".join(NO_DEVICE_CHECKLIST)),
]


def classify(output: str, caps: Caps | None = None) -> dict | None:
    """{"code", "feature", "message"} for a known refusal in adb output, else None. feature: what to stop
    retrying for the rest of a batch ("*" = everything; "guard" = the action that hit it; None = nothing)."""
    if not output:
        return None
    for rx, code, feature, msg in _RULES:
        if rx.search(output):
            return {"code": code, "feature": feature, "message": msg(caps) if callable(msg) else msg}
    return None


def explain_error(output: str, caps: Caps | None = None) -> str | None:
    r = classify(output, caps)
    return r["message"] if r else None


def platform_name() -> str:
    return "windows" if sys.platform.startswith("win") else "mac" if sys.platform == "darwin" else "linux"
