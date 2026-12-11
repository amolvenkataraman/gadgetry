"""Settings profiles: snapshot `settings list system|secure|global` to JSON, diff a profile against the phone,
push the chosen changes. A denylist keeps device-unique and dangerous keys out unless explicitly chosen;
a few keys (ids, adb, provisioning) can never be pushed. Every push records the previous values for undo.

Snapshot / profile format: {"meta": {...}, "system": {k: v}, "secure": {...}, "global": {...}}
"""
from __future__ import annotations

import fnmatch
import re
from pathlib import Path

from . import caps
from .adbx import Device
from ..common import (KEY_RE, NAMESPACES, BadInput, Ctx, check, device_dir, home, now_iso, q, read_json, safe_name,
                      stamp, write_json)
from ..undo import UndoLog

# Never pushed, even if chosen: identity, provisioning, and ADB itself (pushing adb_enabled=0 cuts us off).
HARD_DENY = {
    "android_id", "bluetooth_address", "adb_enabled", "adb_wifi_enabled", "development_settings_enabled",
    "device_provisioned", "user_setup_complete", "boot_count", "secure_frp_mode", "lock_screen_owner_info",
}
# Skipped unless chosen key by key: device-unique, account/SIM-bound, security-relevant, or volatile.
SOFT_DENY = [
    ("device_name", "device-unique name"), ("bluetooth_name", "device-unique name"),
    ("*_uuid", "device-unique id"), ("*advertising_id*", "device-unique id"),
    ("enabled_accessibility_services", "grants full screen control to apps"),
    ("accessibility_enabled", "goes with accessibility services"),
    ("enabled_notification_listeners", "lets apps read notifications"),
    ("enabled_notification_assistant", "lets apps read notifications"),
    ("default_input_method", "keyboard may not be installed: no keyboard"),
    ("enabled_input_methods", "keyboard may not be installed"), ("selected_input_method_subtype", "keyboard"),
    ("install_non_market_apps", "security"), ("package_verifier_*", "security"),
    ("verifier_verify_adb_installs", "security"), ("mock_location", "developer option"),
    ("debug_app", "developer option"), ("wait_for_debugger", "developer option"),
    ("hidden_api_policy*", "developer option"), ("lockscreen.*", "lock screen security"),
    ("lock_screen_*", "lock screen security"), ("lock_pattern_*", "lock screen security"),
    ("airplane_mode_on", "needs a broadcast; set it on the phone"), ("mobile_data*", "SIM-specific"),
    ("data_roaming*", "SIM-specific"), ("multi_sim_*", "SIM-specific"), ("*_subscription*", "SIM-specific"),
    ("wifi_on", "radio state"), ("bluetooth_on", "radio state"), ("nfc_*", "radio state"),
    ("*_time", "timestamp"), ("*_timestamp", "timestamp"), ("last_*", "volatile"), ("*_count", "counter"),
    ("*_counter", "counter"), ("*boot*", "boot state"), ("*_version", "managed by the system"),
    ("database_*", "managed by the system"), ("*_config_*", "managed by the system"),
    ("sysui_*", "managed by System UI"), ("*_token", "secret"), ("*password*", "secret"),
    ("location_providers_allowed", "use the location toggle"), ("location_mode", "use the location toggle"),
    ("skip_first_use_hints", "harmless but noisy"), ("assistant", "app may not be installed"),
    ("voice_interaction_service", "app may not be installed"), ("voice_recognition_service", "app may not be installed"),
    ("autofill_service", "app may not be installed"), ("default_*", "app may not be installed"),
]

PRESETS = [
    {"id": "anim-half", "label": "Animations 0.5x", "desc": "Snappier feel; developer-option animation scales.",
     "changes": [{"ns": "global", "key": k, "value": "0.5"} for k in
                 ("window_animation_scale", "transition_animation_scale", "animator_duration_scale")]},
    {"id": "anim-off", "label": "Animations off", "desc": "No animations at all.",
     "changes": [{"ns": "global", "key": k, "value": "0"} for k in
                 ("window_animation_scale", "transition_animation_scale", "animator_duration_scale")]},
    {"id": "anim-default", "label": "Animations 1x (default)", "desc": "Back to normal.",
     "changes": [{"ns": "global", "key": k, "value": "1.0"} for k in
                 ("window_animation_scale", "transition_animation_scale", "animator_duration_scale")]},
    {"id": "stay-awake", "label": "Stay awake while charging", "desc": "Screen stays on while plugged in (AC/USB/wireless).",
     "changes": [{"ns": "global", "key": "stay_on_while_plugged_in", "value": "7"}]},
    {"id": "stay-awake-off", "label": "Stay awake: off", "desc": "Normal screen timeout while charging.",
     "changes": [{"ns": "global", "key": "stay_on_while_plugged_in", "value": "0"}]},
    {"id": "private-dns", "label": "Private DNS host", "desc": "e.g. dns.quad9.net, one.one.one.one, dns.adguard-dns.com",
     "params": [{"name": "host", "label": "DNS-over-TLS host", "pattern": r"^[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$"}],
     "changes": [{"ns": "global", "key": "private_dns_mode", "value": "hostname"},
                 {"ns": "global", "key": "private_dns_specifier", "value": "{host}"}]},
    {"id": "private-dns-auto", "label": "Private DNS: automatic", "desc": "Android default (opportunistic).",
     "changes": [{"ns": "global", "key": "private_dns_mode", "value": "opportunistic"}]},
    {"id": "screen-timeout", "label": "Screen timeout", "desc": "Seconds before the screen turns off.",
     "params": [{"name": "seconds", "label": "seconds", "pattern": r"^\d{1,5}$"}],
     "changes": [{"ns": "system", "key": "screen_off_timeout", "value": "{seconds}000"}]},
    {"id": "show-touches", "label": "Show touches", "desc": "Dots where you touch (good for screen recordings).",
     "changes": [{"ns": "system", "key": "show_touches", "value": "1"}]},
    {"id": "show-touches-off", "label": "Show touches: off", "desc": "",
     "changes": [{"ns": "system", "key": "show_touches", "value": "0"}]},
    {"id": "battery-percent", "label": "Battery percentage in status bar", "desc": "AOSP key; Samsung uses display_battery_percentage.",
     "changes": [{"ns": "system", "key": "status_bar_show_battery_percent", "value": "1"},
                 {"ns": "system", "key": "display_battery_percentage", "value": "1"}]},
    {"id": "font-scale", "label": "Font size", "desc": "1.0 normal, 0.85 small, 1.15 large.",
     "params": [{"name": "scale", "label": "scale", "pattern": r"^[0-2](\.\d{1,2})?$"}],
     "changes": [{"ns": "system", "key": "font_scale", "value": "{scale}"}]},
]


def deny_reason(key: str) -> tuple[str, str] | None:
    """('hard'|'soft', reason) or None."""
    if key in HARD_DENY:
        return "hard", "never pushed (identity / provisioning / ADB)"
    for pat, why in SOFT_DENY:
        if fnmatch.fnmatchcase(key, pat):
            return "soft", why
    return None


def _parse_list(txt: str) -> tuple[dict, list[str]]:
    """`settings list` -> ({key: value}, keys whose value may span several lines). A line that doesn't start
    with a valid key= is a continuation of the previous value, so that key is re-read on its own."""
    out: dict = {}
    suspicious: list[str] = []
    last = None
    for line in txt.splitlines():
        k, sep, v = line.partition("=")
        if sep and KEY_RE.match(k) and k not in out:
            out[k] = v
            last = k
        elif last and line.strip():
            out[last] += "\n" + line
            if last not in suspicious:
                suspicious.append(last)
    return out, suspicious


def parse_settings_list(txt: str) -> dict:
    return _parse_list(txt)[0]


def read_namespace(dev: Device, ns: str) -> dict:
    """`settings list ns`, with multi-line values re-read one by one via `settings get` (exact, not guessed)."""
    vals, suspicious = _parse_list(dev.read(f"settings list {ns}"))
    for k in suspicious:
        v = dev.read(f"settings get {ns} {k}")
        vals[k] = v[:-1] if v.endswith("\n") else v
    return vals


def snapshot(dev: Device) -> dict:
    p = dev.props()
    snap = {"meta": {"serial": dev.key(), "model": p.get("ro.product.model", ""),
                     "android": p.get("ro.build.version.release", ""), "taken": now_iso(), "kind": "snapshot"}}
    for ns in NAMESPACES:
        snap[ns] = read_namespace(dev, ns)
    return snap


def save_snapshot(dev: Device, name: str = "") -> Path:
    snap = snapshot(dev)
    f = device_dir(dev.key()) / "settings" / f"{stamp()}{('-' + safe_name(name)) if name else ''}.json"
    write_json(f, snap)
    return f


def list_profiles() -> list[dict]:
    """Saved snapshots (all devices) and user profiles in <home>/settings-profiles/."""
    out = []
    for f in sorted(home().glob("devices/*/settings/*.json"), reverse=True) + \
            sorted((home() / "settings-profiles").glob("*.json")):
        d = read_json(f, {})
        meta = d.get("meta", {}) if isinstance(d, dict) else {}
        out.append({"path": str(f), "name": f.stem, "device": meta.get("serial", ""), "model": meta.get("model", ""),
                    "taken": meta.get("taken", ""), "keys": sum(len(d.get(ns, {})) for ns in NAMESPACES)})
    return out


def load_profile(path: str) -> dict:
    p = Path(path).expanduser().resolve()
    if not p.is_file():
        raise BadInput(f"no such profile file: {path}")
    d = read_json(p)
    if not isinstance(d, dict) or not any(isinstance(d.get(ns), dict) for ns in NAMESPACES):
        raise BadInput("not a settings profile (needs system/secure/global objects)")
    return d


def preset_changes(pid: str, params: dict | None = None) -> list[dict]:
    pr = next((p for p in PRESETS if p["id"] == pid), None)
    if not pr:
        raise BadInput(f"no such preset: {pid}")
    params = params or {}
    for spec in pr.get("params", []):
        v = str(params.get(spec["name"], ""))
        if not re.match(spec["pattern"], v):
            raise BadInput(f"{pr['label']}: invalid {spec['label']}: {v!r}")
    return [{**c, "value": c["value"].format(**{k: str(v) for k, v in params.items()})} for c in pr["changes"]]


def diff(current: dict, target: list[dict] | dict, allow: list[str] | None = None) -> list[dict]:
    """target: a profile dict, or a list of {ns, key, value}. Returns rows with
    status: change | add | same | blocked-hard | blocked-soft (allowed soft keys become change/add)."""
    allow = set(allow or [])
    if isinstance(target, dict):
        changes = [{"ns": ns, "key": k, "value": v} for ns in NAMESPACES for k, v in (target.get(ns) or {}).items()]
    else:
        changes = target
    rows = []
    for c in changes:
        ns, key, val = c["ns"], c["key"], c["value"]
        # A hand-written profile may hold JSON numbers/booleans ("font_scale": 1.15, "show_touches": true); the
        # phone stores strings. Compare and push them as the phone would ("1.15", "1"); anything else is skipped.
        if isinstance(val, bool):
            val = "1" if val else "0"
        elif isinstance(val, (int, float)):
            val = str(val)
        if ns not in NAMESPACES or not isinstance(key, str) or not KEY_RE.match(key) or not isinstance(val, str) \
                or val == "null":
            continue
        cur = (current.get(ns) or {}).get(key)
        base = "same" if cur == val else ("change" if cur is not None else "add")
        row = {"ns": ns, "key": key, "value": val, "current": cur, "status": base, "reason": ""}
        if base != "same":
            dr = deny_reason(key)
            if dr and dr[0] == "hard":
                row["status"], row["reason"] = "blocked-hard", dr[1]
            elif dr and f"{ns}/{key}" not in allow and key not in allow:
                row["status"], row["reason"] = "blocked-soft", dr[1]
        rows.append(row)
    order = {"change": 0, "add": 1, "blocked-soft": 2, "blocked-hard": 3, "same": 4}
    rows.sort(key=lambda r: (order[r["status"]], r["ns"], r["key"]))
    return rows


def apply(dev: Device, ctx: Ctx, target, *, allow: list[str] | None = None, only: list[str] | None = None,
          label: str = "settings") -> dict:
    """Push the change/add rows (optionally only the 'ns/key' ids in `only`). Undo restores old values.
    -> {batch, done: [ns/key], failed: [ns/key], errors: {ns/key: why}, skipped: [{key, reason}]}. After the
    phone refuses one write with an OEM guard (Xiaomi/Oppo security switches) the rest are skipped."""
    dev.ctx = ctx                                     # one context: dry-run/log/cancel agree
    cur = {ns: read_namespace(dev, ns) for ns in NAMESPACES}
    rows = [r for r in diff(cur, target, allow) if r["status"] in ("change", "add")]
    if only is not None:
        rows = [r for r in rows if f"{r['ns']}/{r['key']}" in set(only)]
    log = UndoLog(dev.key())
    batch = f"settings-{safe_name(label)}-{stamp()}"
    res = {"batch": batch, "done": [], "failed": [], "errors": {}, "skipped": []}
    blocked = ""
    for r in rows:
        if ctx.cancelled():
            break
        ns, key = check(r["ns"], re.compile(r"^(system|secure|global)$"), "namespace"), check(r["key"], KEY_RE, "key")
        if blocked:
            res["skipped"].append({"key": f"{ns}/{key}", "reason": blocked})
            continue
        cmd = f"settings put {ns} {key} {q(r['value'])}"
        undo = [{"op": "shell", "cmd": f"settings put {ns} {key} {q(r['current'])}" if r["current"] is not None
                 else f"settings delete {ns} {key}"}]
        res_ = dev.change(cmd)
        if res_.dry:
            res["done"].append(f"{ns}/{key}")
            continue
        log.add("setting", f"{ns}/{key}", [{"op": "shell", "cmd": cmd}], undo if res_.ok else None, batch=batch,
                detail=f"{r['current']!r} -> {r['value']!r}", ok=res_.ok)
        (res["done"] if res_.ok else res["failed"]).append(f"{ns}/{key}")
        if not res_.ok:
            info = caps.classify(res_.out, caps.get(dev))
            why = info["message"] if info else (res_.out.strip().splitlines() or ["failed"])[-1][:200]
            res["errors"][f"{ns}/{key}"] = why
            ctx.log(f"  {ns}/{key}: {why}")
            if info and info["feature"]:
                blocked = why
                caps.get(dev).note_guard("settings", why)
    ctx.log(f"settings: {len(res['done'])} pushed, {len(res['failed'])} failed"
            + (f", {len(res['skipped'])} skipped" if res["skipped"] else ""))
    return res
