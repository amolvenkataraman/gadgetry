"""Import the community debloat list of Universal Android Debloater Next Generation (UAD-ng) as gadgetry profiles.

uad_lists.json is GPL-3.0, so gadgetry never bundles it: the user imports a file they downloaded, or a URL they
confirmed, and the converted profiles are written to <home>/profiles/ (debloat.load_profiles() picks them up).
Format: {"com.x": {"list": "Oem", "description": "...", "dependencies": [...], "neededBy": [...], "labels": [...],
"removal": "Recommended"}}, list one of Aosp/Carrier/Google/Misc/Oem/Pending.

Mapping (conservative; UAD's own FAQ says "Recommended" isn't a recommendation): Recommended -> caution, Advanced
and Expert -> risky, always "disable" (reversible), nothing pre-ticked. Unsafe (and unknown levels) and gadgetry's
protected packages never become rows; they are listed under "excluded" with the reason.
"""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from pathlib import Path

from .apps import GMS, PROTECTED
from ..common import PKG_RE, BadInput, home, now_iso, safe_name, write_json

DEFAULT_URL = ("https://raw.githubusercontent.com/Universal-Debloater-Alliance/"
               "universal-android-debloater-next-generation/main/resources/assets/uad_lists.json")
LICENCE = "GPL-3.0 (UAD-ng)"
MAX_BYTES = 10 * 1024 * 1024
RISK = {"Recommended": "caution", "Advanced": "risky", "Expert": "risky"}
LISTS = ("Oem", "Aosp", "Google", "Carrier", "Misc", "Pending")
NOTE_MAX = 500
# UAD has no brand field: an OEM is taken from the labels, else from the package prefix.
OEM_PREFIXES = {
    "samsung": ("com.samsung.", "com.sec.", "com.sem."), "xiaomi": ("com.miui.", "com.xiaomi.", "com.mi."),
    "motorola": ("com.motorola.",), "sony": ("com.sonymobile.", "com.sony."),
    "oppo": ("com.oppo.", "com.coloros.", "com.heytap."), "realme": ("com.realme.",),
    "oneplus": ("com.oneplus.", "net.oneplus."), "huawei": ("com.huawei.",), "honor": ("com.hihonor.",),
    "vivo": ("com.vivo.", "com.bbk."), "asus": ("com.asus.",), "lg": ("com.lge.",),
    "nokia": ("com.hmdglobal.", "com.evenwell."), "transsion": ("com.transsion.",), "nothing": ("com.nothing.",),
    "fairphone": ("com.fairphone.",), "zte": ("com.zte.",), "lenovo": ("com.lenovo.",),
}


def _strs(v, what: str, p: str) -> list[str]:
    if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
        raise BadInput(f"not a UAD list: {p}: {what} must be a list of strings")
    return v


def parse(data) -> list[dict]:
    """Validate the UAD shape and return one entry per package (invalid package names are skipped)."""
    if not isinstance(data, dict) or not data:
        raise BadInput("not a UAD list: expected a non-empty JSON object keyed by package name")
    out = []
    for p, v in data.items():
        if not isinstance(v, dict) or not isinstance(v.get("list"), str) or not isinstance(v.get("removal"), str):
            raise BadInput(f"not a UAD list: {p!r} needs string 'list' and 'removal'")
        if not PKG_RE.match(p) or "." not in p:
            continue
        desc = v.get("description", "")
        out.append({"package": p, "list": v["list"], "removal": v["removal"],
                    "description": desc if isinstance(desc, str) else "",
                    "dependencies": _strs(v.get("dependencies", []), "dependencies", p),
                    "needed_by": _strs(v.get("neededBy", []), "neededBy", p),
                    "labels": _strs(v.get("labels", []), "labels", p)})
    if not out:
        raise BadInput("not a UAD list: no valid package entries")
    return out


def oem_of(e: dict) -> str:
    for lab in e["labels"]:
        if safe_name(lab.lower()) in OEM_PREFIXES:
            return safe_name(lab.lower())
    return next((b for b, pre in OEM_PREFIXES.items() if e["package"].startswith(pre)), "other")


def _note(e: dict) -> str:
    desc = re.sub(r"\s+", " ", e["description"]).strip()
    if len(desc) > NOTE_MAX:
        desc = desc[:NOTE_MAX - 1].rstrip() + "…"
    parts = [f"UAD {e['removal']}" + (f": {desc}" if desc else "")]
    if e["needed_by"]:
        parts.append("needed by: " + ", ".join(e["needed_by"]))
    if e["dependencies"]:
        parts.append("depends on: " + ", ".join(e["dependencies"]))
    return " | ".join(parts)


def to_profiles(data, *, oem: str | None = None, installed: set[str] | None = None,
                source: str = "", imported: str | None = None) -> dict[str, dict]:
    """Convert to gadgetry profiles: one per UAD list, the Oem list split by brand (oem= keeps one brand only).
    installed: keep only these packages. Protected packages are always dropped."""
    want = safe_name(oem.lower()) if oem else None
    imported = imported or now_iso()
    prot = {**PROTECTED, **GMS}
    profs: dict[str, dict] = {}
    for e in parse(data):
        if installed is not None and e["package"] not in installed:
            continue
        lst = e["list"] if e["list"] in LISTS else "Other"
        brand = oem_of(e) if lst == "Oem" else ""
        if want and lst == "Oem" and brand != want:
            continue
        pid = f"uad-oem-{brand}" if brand else f"uad-{lst.lower()}"
        if pid not in profs:
            title = f"{brand.capitalize()} (OEM)" if brand else lst
            profs[pid] = {
                "id": pid, "name": f"UAD-ng: {title}", "vendor": brand or ("google" if lst == "Google" else ""),
                "description": (f"Community list from UAD-ng ({LICENCE}, not bundled with gadgetry), imported "
                                f"{imported[:10]}. Disable only; Recommended = caution, Advanced/Expert = risky. "
                                f"Nothing is pre-ticked: UAD's 'Recommended' is not advice, so read each note."
                                + (" Pending entries are not yet reviewed by UAD." if lst == "Pending" else "")),
                "preselect": [],
                "import": {"source": source, "licence": LICENCE, "date": imported, "list": lst, "oem": brand},
                "packages": [], "excluded": []}
        prof = profs[pid]
        if e["package"] in prot:
            prof["excluded"].append({"package": e["package"], "removal": e["removal"],
                                     "reason": f"protected in gadgetry: {prot[e['package']]}"})
        elif e["removal"] not in RISK:
            why = "UAD Unsafe: can break vital parts of the OS" if e["removal"] == "Unsafe" else "unknown UAD level"
            prof["excluded"].append({"package": e["package"], "removal": e["removal"], "reason": why,
                                     "note": _note(e)})
        else:
            prof["packages"].append({"package": e["package"], "label": "", "action": "disable",
                                     "risk": RISK[e["removal"]], "note": _note(e)})
    for prof in profs.values():
        prof["packages"].sort(key=lambda r: (r["risk"] != "caution", r["package"]))
    return {k: profs[k] for k in sorted(profs) if profs[k]["packages"]}


def _load_bytes(raw: bytes, source: str):
    if len(raw) > MAX_BYTES:
        raise BadInput(f"{source}: bigger than {MAX_BYTES // (1024 * 1024)} MB, not a UAD list")
    try:
        return json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError) as e:
        raise BadInput(f"{source}: not valid JSON ({e})") from None


def _write(data, source: str, dest_dir, oem, installed) -> dict:
    profs = to_profiles(data, oem=oem, installed=installed, source=source)
    if not profs:
        raise BadInput("nothing to import: no selectable packages (check the oem / installed filters)")
    d = Path(dest_dir) if dest_dir else home() / "profiles"
    out = []
    for pid, prof in profs.items():
        f = d / f"{safe_name(pid)}.json"
        write_json(f, prof)
        out.append({"id": pid, "name": prof["name"], "path": str(f), "rows": len(prof["packages"]),
                    "excluded": len(prof["excluded"])})
    return {"source": source, "licence": LICENCE, "profiles": out}


def import_file(path, dest_dir=None, *, oem: str | None = None, installed: set[str] | None = None) -> dict:
    """Convert a uad_lists.json the user downloaded. Returns {"source", "licence", "profiles": [{id, path, rows..}]}."""
    p = Path(path).expanduser()
    try:
        if p.stat().st_size > MAX_BYTES:
            raise BadInput(f"{p}: bigger than {MAX_BYTES // (1024 * 1024)} MB, not a UAD list")
        raw = p.read_bytes()
    except OSError as e:
        raise BadInput(f"cannot read {p}: {e.strerror or e}") from None
    return _write(_load_bytes(raw, str(p)), str(p.resolve()), dest_dir, oem, installed)


def import_url(url: str = DEFAULT_URL, dest_dir=None, *, timeout: float = 30, oem: str | None = None,
               installed: set[str] | None = None) -> dict:
    """Fetch the list over HTTPS and convert it. Only call this after the user confirmed the URL; nothing is
    saved but the converted profiles."""
    if not isinstance(url, str) or not url.lower().startswith("https://"):
        raise BadInput(f"only https:// URLs can be imported, not {url!r}")
    req = urllib.request.Request(url, headers={"User-Agent": "gadgetry", "Accept": "application/json, text/plain"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if not resp.geturl().lower().startswith("https://"):
                raise BadInput(f"refusing redirect to a non-https URL: {resp.geturl()}")
            if int(resp.headers.get("Content-Length") or 0) > MAX_BYTES:
                raise BadInput(f"{url}: bigger than {MAX_BYTES // (1024 * 1024)} MB, not a UAD list")
            raw = resp.read(MAX_BYTES + 1)
    except BadInput:
        raise
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise BadInput(f"download failed: {getattr(e, 'reason', None) or e}") from None
    return _write(_load_bytes(raw, url), url, dest_dir, oem, installed)
