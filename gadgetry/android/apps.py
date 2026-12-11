"""Apps: listing (label best effort, version, installer, system/user, state, size), details, and the per-package
actions. Every action targets one Android user (0 unless asked), checks the current state first (so nothing is
done twice), refuses protected packages unless forced, and logs an undo record for whatever really ran.
Commands follow the phone's capabilities (caps.py): Android 17 system apps are disabled instead of removed,
phones without `cmd` restore with `pm install-existing`, and an OEM refusal stops the rest of a batch."""
from __future__ import annotations

import re
from pathlib import Path

from . import caps
from .adbx import Device
from ..common import (APPOPS_MODES, COMPONENT_RE, OP_RE, PERM_RE, BadInput, Ctx, check, home, pkg, q, safe_name, stamp,
                      user_id)
from .info import parse_diskstats
from ..undo import UndoLog

# Never removed/disabled/cleared without an explicit force: the phone stops booting, calling, installing, or
# showing a UI. com.google.android.gms/gsf are guarded separately (allow_gms), the launcher/keyboard/SMS/dialer
# in use are found at run time.
PROTECTED = {
    "android": "the OS framework",
    "com.android.systemui": "status bar, navigation, lock screen",
    "com.android.phone": "calls and mobile network",
    "com.android.server.telecom": "call routing",
    "com.android.settings": "Settings app",
    "com.android.shell": "ADB shell itself",
    "com.android.packageinstaller": "installing/uninstalling apps",
    "com.google.android.packageinstaller": "installing/uninstalling apps",
    "com.android.permissioncontroller": "permission dialogs",
    "com.google.android.permissioncontroller": "permission dialogs",
    "com.android.providers.settings": "settings storage (boot loop if removed)",
    "com.android.providers.telephony": "SMS/MMS/APN storage",
    "com.android.providers.contacts": "contacts and call log storage",
    "com.android.providers.media": "media storage",
    "com.android.providers.media.module": "media storage",
    "com.google.android.providers.media.module": "media storage",
    "com.android.providers.downloads": "download manager",
    "com.android.providers.calendar": "calendar storage",
    "com.android.providers.blockednumber": "blocked numbers",
    "com.android.bluetooth": "Bluetooth",
    "com.android.nfc": "NFC / contactless payments",
    "com.android.se": "secure element",
    "com.android.networkstack": "network connectivity",
    "com.google.android.networkstack": "network connectivity",
    "com.android.networkstack.tethering": "tethering",
    "com.google.android.networkstack.tethering": "tethering",
    "com.android.externalstorage": "shared storage access",
    "com.android.mtp": "USB file transfer",
    "com.android.keychain": "certificates",
    "com.android.location.fused": "location",
    "com.android.inputdevices": "keyboards/input devices",
    "com.android.ims": "VoLTE/Wi-Fi calling",
    "com.sec.imsservice": "VoLTE/Wi-Fi calling (Samsung)",
    "com.android.extservices": "system services module",
    "com.google.android.ext.services": "system services module",
    "com.google.android.webview": "WebView (many apps break without it)",
    "com.android.webview": "WebView (many apps break without it)",
    "com.android.cellbroadcastreceiver": "emergency alerts",
    "com.google.android.cellbroadcastreceiver": "emergency alerts",
    "com.android.cellbroadcastservice": "emergency alerts",
    "com.google.android.cellbroadcastservice": "emergency alerts",
    "com.android.emergency": "emergency information",
    "com.android.vending": "Play Store (updates for all apps)",
    "com.android.wifi.resources": "Wi-Fi",
    "com.google.android.wifi.resources": "Wi-Fi",
    "com.android.wifi.dialog": "Wi-Fi",
    "com.samsung.android.providers.context": "Samsung core context provider",
    "com.samsung.android.biometrics.app.setting": "fingerprint/face unlock",
    "com.sec.android.app.SecSetupWizard": "setup wizard",
    "com.google.android.setupwizard": "setup wizard",
}
GMS = {"com.google.android.gms": "Google Play services", "com.google.android.gsf": "Google services framework"}

# Small built-in label table; debloat profiles add more (their "label" fields).
LABELS = {
    "com.whatsapp": "WhatsApp", "com.android.chrome": "Chrome", "com.google.android.youtube": "YouTube",
    "com.google.android.gm": "Gmail", "com.google.android.apps.maps": "Google Maps",
    "com.google.android.apps.photos": "Google Photos", "com.android.vending": "Play Store",
    "com.google.android.gms": "Google Play services", "com.android.settings": "Settings",
    "com.android.systemui": "System UI", "com.android.phone": "Phone services",
    "com.google.android.dialer": "Phone", "com.google.android.apps.messaging": "Messages",
    "com.sec.android.app.launcher": "One UI Home", "com.samsung.android.honeyboard": "Samsung Keyboard",
    "com.google.android.inputmethod.latin": "Gboard", "org.thoughtcrime.securesms": "Signal",
    "org.telegram.messenger": "Telegram", "com.spotify.music": "Spotify", "com.facebook.katana": "Facebook",
    "com.instagram.android": "Instagram", "com.sec.android.app.camera": "Camera",
    "com.samsung.android.dialer": "Phone (Samsung)", "com.samsung.android.messaging": "Samsung Messages",
    "com.sec.android.gallery3d": "Gallery", "com.samsung.android.app.notes": "Samsung Notes",
    "com.sec.android.app.myfiles": "My Files", "com.google.android.googlequicksearchbox": "Google",
    "com.google.android.apps.nexuslauncher": "Pixel Launcher", "org.mozilla.firefox": "Firefox",
    "com.termux": "Termux", "nodomain.freeyourgadget.gadgetbridge": "Gadgetbridge",
    "com.dimowner.audiorecorder": "Audio Recorder", "app.organicmaps": "Organic Maps",
}

_profile_labels: dict | None = None


def label_for(p: str) -> tuple[str, bool]:
    """(label, guessed)."""
    global _profile_labels
    if _profile_labels is None:
        from .debloat import all_profile_labels
        _profile_labels = all_profile_labels()
    if p in LABELS:
        return LABELS[p], False
    if p in _profile_labels:
        return _profile_labels[p], False
    segs = [s for s in p.split(".") if s not in ("com", "android", "app", "apps", "google", "samsung", "sec",
                                                    "org", "net", "io", "de", "me", "service", "services")]
    guess = (segs[-1] if segs else p.split(".")[-1]).replace("_", " ")
    return guess[:1].upper() + guess[1:], True


# ---- parsing ---------------------------------------------------------------------------------------------
LIST_RE = re.compile(r"^package:(\S+)=(\S+)\s*(.*)$")


def parse_pm_list(txt: str) -> dict[str, dict]:
    """`pm list packages -f -i -U --show-versioncode` lines:
    package:/data/app/~~x==/com.foo-y==/base.apk=com.foo versionCode:12 installer=com.android.vending uid:10234"""
    apps = {}
    for line in txt.splitlines():
        m = LIST_RE.match(line.strip())
        if not m:
            continue
        kv = dict(re.findall(r"(\w+)[:=](\S+)", m[3]))
        inst = kv.get("installer")
        apps[m[2]] = {"package": m[2], "path": m[1], "version_code": int(kv["versionCode"])
                      if kv.get("versionCode", "").isdigit() else None,
                      "installer": None if inst in (None, "null") else inst, "uid": kv.get("uid")}
    return apps


def names(txt: str) -> set[str]:
    return {ln.strip()[8:].split()[0] for ln in txt.splitlines() if ln.strip().startswith("package:") and
            len(ln.strip()) > 8}


LIST_VARIANTS = ("-f -i -U -u --show-versioncode", "-f -i -U -u", "-f -i -u")   # Android 9+, 8, older


def device_state(dev: Device, user: int = 0) -> dict:
    """Everything the actions need to know before touching a package (5 read-only calls; 6 on Android 15+)."""
    u = user_id(user)
    if u:
        caps.get(dev).check_user(u)
    full = ""
    for flags in LIST_VARIANTS:                                # older pm lacks --show-versioncode / -U
        full = dev.read(f"pm list packages {flags} --user {u}")
        if "package:" in full:
            break
    allp = parse_pm_list(full)
    installed = names(dev.read(f"pm list packages --user {u}"))
    disabled = names(dev.read(f"pm list packages -d --user {u}"))
    system = names(dev.read(f"pm list packages -s -u --user {u}"))
    archived: set[str] = set()
    if dev.sdk() >= 35:                                        # archived apps would otherwise look "removed" (verify)
        archived = names(dev.read(f"pm list packages --show-archived --user {u}")) - installed
    for p in installed - set(allp):                            # tolerate odd lines
        allp[p] = {"package": p, "path": "", "version_code": None, "installer": None, "uid": None}
    return {"all": allp, "installed": installed, "disabled": disabled, "system": system, "archived": archived,
            "user": u}


HOME_CMD = "cmd package resolve-activity --brief --user {u} -a android.intent.action.MAIN -c android.intent.category.HOME"


def _last_component(out: str) -> str:
    for line in reversed(out.strip().splitlines()):
        if COMPONENT_RE.match(line.strip()):
            return line.strip()
    return ""


def dynamic_protected(dev: Device, user: int = 0) -> dict[str, str]:
    """Launcher, keyboard, SMS app and dialer currently in use."""
    out: dict[str, str] = {}
    u = user_id(user)
    if caps.get(dev).has_cmd:
        comp = _last_component(dev.read(HOME_CMD.format(u=u)))
    else:                                                      # Android 6: no `cmd`; the home stack is #0 (verify)
        acts = dev.read("dumpsys activity activities")
        stack0 = acts.split("Stack #0", 1)[1].split("Stack #1", 1)[0] if "Stack #0" in acts else ""
        m = re.search(r"ActivityRecord\{\S+ u\d+ ([\w.]+/[\w.$]+)", stack0)
        comp = m[1] if m else ""
    if comp:
        out[comp.split("/")[0]] = "launcher in use"
    ime = dev.read("settings get secure default_input_method").strip()
    if "/" in ime:
        out[ime.split("/")[0]] = "keyboard in use"
    if dev.sdk() >= 29:
        for role, why in (("SMS", "default SMS app"), ("DIALER", "default phone app")):
            for p in re.findall(r"[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+",
                                dev.read(f"cmd role get-role-holders android.app.role.{role}")):
                out.setdefault(p, why)
    return out


def protected_map(dev: Device | None, allow_gms: bool = False, user: int = 0) -> dict[str, str]:
    m = dict(PROTECTED)
    if not allow_gms:
        m.update(GMS)
    if dev is not None:
        m.update(dynamic_protected(dev, user))
    return m


def list_apps(dev: Device, user: int = 0) -> list[dict]:
    """Rows with state enabled | disabled | removed | archived (Android 15+), for one user."""
    st = device_state(dev, user)
    sizes = parse_diskstats(dev.read("dumpsys diskstats"))["apps"]
    prot = protected_map(dev, user=st["user"])
    rows = []
    for p, a in st["all"].items():
        label, guessed = label_for(p)
        state = ("archived" if p in st["archived"] else "removed" if p not in st["installed"] else
                 "disabled" if p in st["disabled"] else "enabled")
        sz = sizes.get(p, {})
        rows.append({**a, "label": label, "label_guess": guessed, "system": p in st["system"], "state": state,
                     "size_code": sz.get("code"), "size_data": sz.get("data"), "size_cache": sz.get("cache"),
                     "protected": prot.get(p), "user": st["user"]})
    rows.sort(key=lambda r: (r["label"].lower(), r["package"]))
    return rows


def parse_dumpsys_package(txt: str, p: str, user: int | None = None) -> dict:
    """user: take runtime permissions from that user's "User N:" block only (each user has its own grants;
    None = all blocks, the last one wins)."""
    start = txt.find(f"Package [{p}]")
    block = txt[start:] if start >= 0 else ""
    nxt = re.search(r"\n\s*Package \[", block[10:])
    if nxt:
        block = block[: nxt.start() + 10]
    d: dict = {}
    for k in ("versionName", "versionCode", "minSdk", "targetSdk", "firstInstallTime", "lastUpdateTime",
              "installerPackageName", "codePath", "dataDir", "primaryCpuAbi"):
        m = re.search(rf"\b{k}=([^\s,]+(?: [\d:]+)?)", block)
        if m:
            d[k] = m[1]
    perms: dict[str, dict] = {}
    section, in_user = "", None
    for line in block.splitlines():
        s = line.strip()
        mu = re.match(r"^User (\d+):", s)
        if mu:
            in_user = int(mu[1])
        if s.endswith("permissions:"):
            section = s[:-1]
            continue
        m = re.match(r"^([\w.]+): granted=(true|false)(?:, flags=\[(.*)\])?", s)
        if m and section == "runtime permissions" and user is not None and in_user != user:
            continue                                               # another user's grant
        if m and section in ("install permissions", "runtime permissions"):
            perms[m[1]] = {"granted": m[2] == "true", "runtime": section == "runtime permissions",
                           "flags": (m[3] or "").split()}
        elif section == "requested permissions" and re.match(r"^[\w.]+(:.*)?$", s):
            perms.setdefault(s.split(":")[0], {"granted": False, "runtime": False, "flags": [], "requested": True})
    d["permissions"] = perms
    return d


def parse_appops(txt: str) -> dict[str, str]:
    return {m[1]: m[2] for m in re.finditer(r"^\s*([A-Z_0-9]+|[a-z:_]+): ([a-z]+)", txt, re.M)}


def idle_whitelist(dev: Device) -> dict[str, str]:
    """dumpsys deviceidle whitelist -> {pkg: 'user'|'system'|'system-excidle'}"""
    out = {}
    for line in dev.read("dumpsys deviceidle whitelist").splitlines():
        p = line.strip().split(",")
        if len(p) >= 2:
            out[p[1]] = "user" if p[0] == "user" else (out.get(p[1]) or p[0])
    return out


def app_detail(dev: Device, p: str, user: int = 0) -> dict:
    pkg(p)
    u = user_id(user)
    d = parse_dumpsys_package(dev.read(f"dumpsys package {p}"), p, user=u)
    d["package"] = p
    d["label"] = label_for(p)[0]
    d["appops"] = parse_appops(dev.read(f"appops get --user {u} {p}"))
    d["battery_whitelist"] = idle_whitelist(dev).get(p)
    d["paths"] = [ln[8:].strip() for ln in dev.read(f"pm path --user {u} {p}").splitlines() if ln.startswith("package:")]
    d["user"] = u
    return d


# ---- actions ---------------------------------------------------------------------------------------------
ACTIONS = {
    "uninstall": "Uninstall for user 0 (keeps data; reversible)",
    "restore": "Restore (re-install an app removed for user 0)",
    "disable": "Disable",
    "enable": "Enable",
    "force-stop": "Force stop",
    "clear-cache": "Clear cache (Android 14+)",
    "clear-data": "Clear data (irreversible)",
    "grant": "Grant runtime permission",
    "revoke": "Revoke runtime permission",
    "appops": "Set app-op mode",
    "battery-unrestrict": "Allow background (battery optimisation whitelist)",
    "battery-restrict": "Remove from battery whitelist",
    "save-apk": "Save APK to laptop",
    "launch": "Launch",
}
NEEDS_GUARD = {"uninstall", "disable", "clear-data", "clear-cache", "revoke", "appops", "force-stop"}
IRREVERSIBLE = {"clear-data"}


A17_NOTE = "will be disabled instead: Android 17 doesn't allow removing system apps over adb"
NONE_NOTE = ("not possible over plain adb on this phone: Android 17 doesn't allow removing system apps and this "
             "phone refuses to disable them")


def uninstall_plan(cp: caps.Caps, is_system: bool) -> tuple[str, str]:
    """What "uninstall" really does for one package here: ("uninstall" | "disable" | "none", note).
    A preview can show the note ("will be disabled instead: ...") before anything runs."""
    if not is_system:
        return "uninstall", ""
    mode = cp.uninstall_mode
    return mode, A17_NOTE if mode == "disable" else NONE_NOTE if mode == "none" else ""


def launcher_component(dev: Device, p: str, user: int = 0, cp: caps.Caps | None = None) -> str:
    """The app's launcher activity (LEANBACK_LAUNCHER first on a TV), or '' when it has none / no `cmd`."""
    cp = cp or caps.get(dev)
    if not cp.has_cmd:
        return ""
    cats = ("LEANBACK_LAUNCHER", "LAUNCHER") if cp.device_type == "tv" else ("LAUNCHER", "LEANBACK_LAUNCHER")
    for cat in cats:
        comp = _last_component(dev.read(f"cmd package resolve-activity --brief --user {user_id(user)} "
                                        f"-a android.intent.action.MAIN -c android.intent.category.{cat} {p}"))
        if comp and comp.split("/")[0] == p:
            return comp
    return ""


def save_apk(dev: Device, p: str, ctx: Ctx, dest: Path | None = None, user: int = 0) -> list[str]:
    """Pull the package's APK(s) (base + splits) to the laptop. Read-only for the phone."""
    u = user_id(user)
    paths = [ln[8:].strip() for ln in dev.read(f"pm path --user {u} {p}").splitlines() if ln.startswith("package:")]
    if not paths:                                     # removed for this user: the APK may still be on /system
        paths = [ln[8:].strip() for ln in dev.read(f"pm path {p}").splitlines() if ln.startswith("package:")]
    if not paths:
        ctx.log(f"  {p}: no APK path reported")
        return []
    vc = (parse_pm_list(dev.read(f"pm list packages -f --show-versioncode --user {u} {p}")).get(p) or {}
          ).get("version_code")
    dest = dest or home() / "apk-backups" / safe_name(dev.key()) / p / str(vc or stamp())
    if ctx.dry_run:
        ctx.log(f"  [dry-run] would save {len(paths)} APK file(s) of {p} to {dest}")
        return []
    dest.mkdir(parents=True, exist_ok=True)
    files = []
    for rp in paths:
        name = Path(rp).name if Path(rp).name.endswith(".apk") else Path(rp).name + ".apk"
        local = dest / name
        r = dev.pull(rp, str(local))
        if not r.ok:
            ctx.log(f"  could not pull {rp}: {r.out.strip()[:200]}")
            return []
        files.append(str(local))
    ctx.log(f"  saved {len(files)} APK file(s) -> {dest}")
    return files


def _feature(act: str) -> str:
    """The capability an action exercises: one OEM refusal stops that capability for the rest of the batch."""
    return {"revoke": "grant", "restore": "install"}.get(act, act)


def run_action(dev: Device, ctx: Ctx, action: str, packages: list[str], params: dict | None = None, *,
               user: int | None = None) -> dict:
    """Apply one action to many packages for one Android user (kwarg or params["user"], default 0).
    params: force, allow_gms, backup_apk (default True for user apps), confirm_irreversible, permission, op,
    mode, batch, dest. Returns {done, skipped, failed, batch, user, blocked}; failed rows carry "why" when the
    refusal is a known OEM/Android guard, and "blocked" maps a capability to the reason the rest were skipped."""
    dev.ctx = ctx                                     # one context: dry-run/log/cancel agree
    params = params or {}
    if action not in ACTIONS:
        raise BadInput(f"unknown action {action!r}")
    packages = [pkg(p) for p in dict.fromkeys(packages)]
    if action in ("grant", "revoke"):
        check(params.get("permission", ""), PERM_RE, "permission")
    if action == "appops":
        check(params.get("op", ""), OP_RE, "app-op")
        if params.get("mode") not in APPOPS_MODES:
            raise BadInput(f"mode must be one of {APPOPS_MODES}")
    if action in IRREVERSIBLE and not params.get("confirm_irreversible") and not ctx.dry_run:
        raise BadInput(f"{action} cannot be undone; pass confirm_irreversible to proceed")
    u = user_id(user if user is not None else params.get("user", 0))

    cp = caps.get(dev)
    cp.check_user(u)
    st = device_state(dev, u)
    prot = protected_map(dev, allow_gms=bool(params.get("allow_gms")), user=u) if action in NEEDS_GUARD else {}
    log = UndoLog(dev.key())
    batch = params.get("batch") or f"{action}-{stamp()}"
    wl = idle_whitelist(dev) if action.startswith("battery-") else {}
    us = f"--user {u}"
    res = {"done": [], "skipped": [], "failed": [], "batch": batch, "user": u, "blocked": {}}
    blocked: dict[str, str] = res["blocked"]

    def skip(p, why):
        ctx.log(f"skip {p}: {why}")
        res["skipped"].append({"package": p, "reason": why})

    def plan(act: str, p: str):
        """-> (cmd, undo, note) or a str: the reason to skip."""
        installed = p in st["installed"]
        if act == "uninstall":
            if not installed:
                return f"already removed for user {u}"
            undo_step = {"op": "shell", "cmd": f"{cp.restore_cmd} {us} {p}"}
            note = ""
            if p not in st["system"] and params.get("backup_apk", True):
                files = save_apk(dev, p, ctx, user=u)               # safety net for user apps
                if files:
                    undo_step["fallback"] = {"op": "install", "files": files, "user": u}
                    note = "APK saved for restore"
            return f"pm uninstall -k {us} {p}", [undo_step], note
        if act == "restore":
            if installed:
                return "already installed"
            if p in st["archived"]:
                return "archived by Android: tap its icon on the phone or reinstall it from the store"
            return f"{cp.restore_cmd} {us} {p}", [{"op": "shell", "cmd": f"pm uninstall -k {us} {p}"}], ""
        if act == "disable":
            if not installed:
                return f"removed for user {u}"
            if p in st["disabled"]:
                return "already disabled"
            return f"pm disable-user {us} {p}", [{"op": "shell", "cmd": f"pm enable {us} {p}"}], ""
        if act == "enable":
            if p not in st["disabled"]:
                return "not disabled"
            return f"pm enable {us} {p}", [{"op": "shell", "cmd": f"pm disable-user {us} {p}"}], ""
        if act == "force-stop":
            return f"am force-stop {us} {p}", None, "transient"
        if act == "launch":
            comp = launcher_component(dev, p, u, cp)
            if comp:
                return f"am start {us} -n {q(comp)}", None, "transient"
            cat = "LEANBACK_LAUNCHER" if cp.device_type == "tv" else "LAUNCHER"
            return f"monkey -p {p} -c android.intent.category.{cat} 1", None, "transient"
        if act == "clear-cache":
            if not cp.cache_clear:
                return "per-app cache clearing needs Android 14+; use Tools > Trim caches"
            return f"pm clear --cache-only {us} {p}", None, "cache only"
        if act == "clear-data":
            return f"pm clear {us} {p}", None, "irreversible: app data deleted"
        if act in ("grant", "revoke"):
            perm = params["permission"]
            cur = parse_dumpsys_package(dev.read(f"dumpsys package {p}"), p, user=u)["permissions"].get(perm)
            if cur and cur["granted"] == (act == "grant"):
                return f"{perm} already {'granted' if act == 'grant' else 'revoked'}"
            other = "revoke" if act == "grant" else "grant"
            return f"pm {act} {us} {p} {perm}", [{"op": "shell", "cmd": f"pm {other} {us} {p} {perm}"}], ""
        if act == "appops":
            op, mode = params["op"], params["mode"]
            prev = parse_appops(dev.read(f"appops get {us} {p} {op}")).get(op, "default")
            if prev == mode:
                return f"{op} already {mode}"
            return (f"appops set {us} {p} {op} {mode}", [{"op": "shell", "cmd": f"appops set {us} {p} {op} {prev}"}],
                    "")
        if act == "battery-unrestrict":
            if wl.get(p):
                return f"already whitelisted ({wl[p]})"
            return f"dumpsys deviceidle whitelist +{p}", [{"op": "shell", "cmd": f"dumpsys deviceidle whitelist -{p}"}], ""
        if act == "battery-restrict":
            if wl.get(p) != "user":
                return "not in the user whitelist" if not wl.get(p) else "system whitelist entry (can't remove)"
            return f"dumpsys deviceidle whitelist -{p}", [{"op": "shell", "cmd": f"dumpsys deviceidle whitelist +{p}"}], ""
        raise BadInput(f"unknown action {act!r}")

    for p in packages:
        if ctx.cancelled():
            ctx.log("cancelled")
            break
        if p in prot and not params.get("force"):
            skip(p, f"protected ({prot[p]}); needs force")
            continue
        if p not in st["all"] and action != "save-apk":
            skip(p, "not on this phone" if not u else f"not installed for user {u}")
            continue
        if action == "save-apk":
            files = save_apk(dev, p, ctx, Path(params["dest"]) / p if params.get("dest") else None, user=u)
            (res["done"] if files or ctx.dry_run else res["failed"]).append({"package": p, "files": files})
            continue
        act, conv = action, ""
        if action == "uninstall":
            mode, conv = uninstall_plan(cp, p in st["system"])
            if mode == "none":
                skip(p, NONE_NOTE)
                continue
            act = "disable" if mode == "disable" else "uninstall"
        while True:                                   # at most twice: an Android 17 refusal retries as disable
            feat = _feature(act)
            if "*" in blocked or feat in blocked:
                skip(p, blocked.get("*") or blocked[feat])
                break
            pl = plan(act, p)
            if isinstance(pl, str):
                skip(p, pl + (f" ({conv.split(': ', 1)[-1]})" if conv and act != action else ""))
                break
            cmd, undo, note = pl
            if conv and act != action:
                note = conv
                ctx.log(f"  {p}: {conv}")
            ctx.log(f"{act} {p}")
            r = dev.change(cmd)
            if r.dry:
                res["done"].append({"package": p, "cmd": cmd, "dry": True, **({"note": note} if note else {})})
                break
            ok = r.ok and not (act == "restore" and "installed for user" not in r.out)
            log.add(act, p, [{"op": "shell", "cmd": cmd}], undo if ok else None, batch=batch,
                    detail=" ".join(str(params.get(k)) for k in ("permission", "op", "mode") if params.get(k)),
                    note=note, ok=ok, user=u)
            if ok:
                res["done"].append({"package": p, "cmd": cmd, "out": r.out.strip()[:300],
                                    **({"note": note} if note else {})})
                break
            info = caps.classify(r.out, cp)
            if info and info["code"] == "system-uninstall-refused" and act == "uninstall":
                cp.note_guard("uninstall-system", info["message"])
                mode, conv = uninstall_plan(cp, True)
                if mode == "disable":
                    act = "disable"
                    continue
            row = {"package": p, "cmd": cmd, "out": r.out.strip()[:300]}
            if info:
                row["why"] = info["message"]
                ctx.log(f"  {p}: {info['message']}")
                if info["feature"]:
                    key = "*" if info["feature"] == "*" else feat
                    blocked[key] = info["message"]
                    cp.note_guard({"guard": feat, "*": "user"}.get(info["feature"], info["feature"]), info["message"])
            res["failed"].append(row)
            break
    ctx.log(f"{action}: {len(res['done'])} done, {len(res['skipped'])} skipped, {len(res['failed'])} failed")
    return res


def removed_on_device(dev: Device, user: int = 0) -> list[str]:
    """System packages currently uninstalled for the user (restorable with install-existing), from device state."""
    st = device_state(dev, user)
    return sorted(p for p in st["all"] if p not in st["installed"] and p not in st["archived"])
