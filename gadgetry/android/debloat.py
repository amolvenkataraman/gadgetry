"""One-click debloat. A profile is a JSON list of packages with an action, a risk level and a note:

  {"id": "samsung", "name": "...", "description": "...",
   "packages": [{"package": "com.x", "label": "X", "action": "uninstall" | "disable",
                 "risk": "safe" | "caution" | "risky", "note": "why / what breaks"}]}

Built-in profiles live in gadgetry/profiles/, your own in <home>/profiles/ (same format; same id overrides).
preview() compares a profile with the phone; apply() runs the chosen rows as one undo batch.
Safe rows are pre-selected (a profile's "preselect" can add caution), caution rows are offered unticked, risky rows need include_risky.
Protected packages (core, launcher/keyboard/SMS/dialer in use, Play services unless allow_gms) are never touched.
"""
from __future__ import annotations

import re
from pathlib import Path

from . import apps, caps
from .adbx import Device
from ..common import PKG_DIR, PKG_RE, BadInput, Ctx, home, pkg, read_json, safe_name, stamp, write_json

RISKS = ("safe", "caution", "risky")
ACTION_ALIASES = {"uninstall-user": "uninstall", "uninstall": "uninstall", "disable": "disable",
                  "disable-user": "disable"}


def profile_dirs() -> list[Path]:
    return [PKG_DIR / "profiles", home() / "profiles"]


def normalise(prof: dict, source: str) -> dict:
    rows = []
    for e in prof.get("packages", []):
        if isinstance(e, str):
            e = {"package": e}
        p = e.get("package", "")
        if not isinstance(p, str) or not PKG_RE.match(p):
            continue
        rows.append({"package": p, "label": e.get("label", ""),
                     "action": ACTION_ALIASES.get(e.get("action", "uninstall"), "uninstall"),
                     "risk": e.get("risk") if e.get("risk") in RISKS else "caution", "note": e.get("note", "")})
    return {"id": prof.get("id") or Path(source).stem, "name": prof.get("name") or Path(source).stem,
            "description": prof.get("description", ""), "vendor": prof.get("vendor", ""),
            "preselect": [r for r in prof.get("preselect", ["safe"]) if r in RISKS],
            "source": source, "builtin": source.startswith(str(PKG_DIR)), "packages": rows}


def load_profiles() -> dict[str, dict]:
    out: dict[str, dict] = {}
    for d in profile_dirs():
        if d.is_dir():
            for f in sorted(d.glob("*.json")):
                data = read_json(f)
                if isinstance(data, dict):
                    pr = normalise(data, str(f))
                    out[pr["id"]] = pr
    return out


def all_profile_labels() -> dict[str, str]:
    return {r["package"]: r["label"] for pr in load_profiles().values() for r in pr["packages"] if r["label"]}


def get_profile(pid: str) -> dict:
    prof = load_profiles().get(pid)
    if not prof:
        raise BadInput(f"no such profile: {pid}")
    return prof


def save_user_profile(prof: dict) -> Path:
    pid = safe_name(prof.get("id") or prof.get("name") or "custom")
    prof = {**prof, "id": pid}
    f = home() / "profiles" / f"{pid}.json"
    write_json(f, prof)
    return f


def profile_from_list(text: str, *, pid: str, name: str, action: str = "uninstall", risk: str = "caution",
                      note: str = "") -> dict:
    """Build a profile from a plain package list (one per line, 'package:' prefixes and junk ignored)."""
    rows, seen = [], set()
    for line in text.splitlines():
        m = re.search(r"(?:package:)?([A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)+)", line)
        if m and m[1] not in seen:
            seen.add(m[1])
            rows.append({"package": m[1], "action": action, "risk": risk, "note": note})
    return {"id": pid, "name": name, "packages": rows}


def preview(dev: Device, prof: dict, *, include_risky: bool = False, allow_gms: bool = False) -> dict:
    """Profile vs phone. Each row gets status + whether it is actionable and selected by default."""
    st = apps.device_state(dev)
    prot = apps.protected_map(dev, allow_gms=allow_gms)
    cp = caps.get(dev)
    rows = []
    for e in prof["packages"]:
        p, act = e["package"], e["action"]
        label = e["label"] or apps.label_for(p)[0]
        r = {**e, "label": label, "actionable": False, "selected": False}
        if p not in st["all"]:
            r["status"] = "not installed"
        elif p in prot:
            r["status"] = f"protected: {prot[p]}"
        elif p not in st["installed"]:
            r["status"] = "already removed"
        elif act == "disable" and p in st["disabled"]:
            r["status"] = "already disabled"
        elif e["risk"] == "risky" and not include_risky:
            r["status"] = f"risky: tick 'include risky' to {act}"
        else:
            mode, note = apps.uninstall_plan(cp, p in st["system"]) if act == "uninstall" else ("disable", "")
            if mode == "none":
                r["status"], r["note"] = "not possible over adb", note
                rows.append(r)
                continue
            if act == "uninstall" and mode == "disable" and p in st["disabled"]:
                r["status"] = "already disabled"
                rows.append(r)
                continue
            r["status"] = "will uninstall" if mode == "uninstall" else "will disable"
            if note:
                r["status"] += " instead"
                r["note"] = f"{note} {r.get('note') or ''}".strip()
            if mode == "uninstall" and p in st["disabled"]:
                r["status"] += " (currently disabled)"
            r["actionable"] = True
            r["selected"] = e["risk"] in prof.get("preselect", ["safe"])
        rows.append(r)
    counts: dict[str, int] = {}
    for r in rows:
        k = r["status"].split(":")[0].split(" (")[0]
        counts[k] = counts.get(k, 0) + 1
    return {"profile": {k: prof[k] for k in ("id", "name", "description")}, "rows": rows, "counts": counts}


def apply(dev: Device, ctx: Ctx, prof: dict, packages: list[str] | None = None, *, include_risky: bool = False,
          allow_gms: bool = False) -> dict:
    """Run the profile on the phone. packages: the rows to apply (default: the pre-selected 'safe' ones).
    Only actionable rows are ever applied, whatever is asked for."""
    pv = preview(dev, prof, include_risky=include_risky, allow_gms=allow_gms)
    actionable = {r["package"]: r for r in pv["rows"] if r["actionable"]}
    want = [pkg(p) for p in packages] if packages is not None else [p for p, r in actionable.items() if r["selected"]]
    not_ok = [p for p in want if p not in actionable]
    for p in not_ok:
        row = next((r for r in pv["rows"] if r["package"] == p), None)
        ctx.log(f"skip {p}: {row['status'] if row else 'not in this profile'}")
    batch = f"debloat-{prof['id']}-{stamp()}"
    res = {"batch": batch, "skipped": [{"package": p, "reason": "not actionable"} for p in not_ok],
           "done": [], "failed": []}
    for act in ("disable", "uninstall"):
        group = [p for p in want if p in actionable and actionable[p]["action"] == act]
        if not group:
            continue
        ctx.log(f"{act}: {len(group)} package(s)")
        r = apps.run_action(dev, ctx, act, group, {"batch": batch, "allow_gms": allow_gms, "backup_apk": True})
        for k in ("done", "skipped", "failed"):
            res[k] += r[k]
    ctx.log(f"debloat {prof['id']}: {len(res['done'])} done, {len(res['skipped'])} skipped, "
            f"{len(res['failed'])} failed (undo batch {batch})")
    return res
