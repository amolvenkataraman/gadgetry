"""APK library: a folder of .apk / .apks / .xapk files and split-APK folders. Reads package + versionCode with
the built-in AXML parser, compares with the phone, installs what's missing or older (never downgrades).

  .apk          single APK (or one split, grouped with its siblings in the same folder by package)
  .apks         zip of APKs (bundletool / SAI). Splits are chosen for the phone: base + feature splits +
                the best ABI + nearest density + all languages.
  .xapk         zip of APKs plus optional Android/obb/<pkg>/*.obb (pushed to /sdcard/Android/obb/<pkg>/)
  folder        a directory holding base.apk + split_*.apk of one package
"""
from __future__ import annotations

import os
import re
import secrets
import shutil
import tempfile
import zipfile
from pathlib import Path

from . import caps
from .adbx import Device, Res
from .apps import device_state
from .axml import AxmlError, apk_manifest
from ..common import Ctx, home, q, safe_name, stamp, user_id
from ..undo import UndoLog

DENSITIES = {"ldpi": 120, "mdpi": 160, "tvdpi": 213, "hdpi": 240, "xhdpi": 320, "xxhdpi": 480, "xxxhdpi": 640}
ABIS = ("arm64_v8a", "armeabi_v7a", "armeabi", "x86_64", "x86", "mips", "mips64")

INSTALL_ERRORS = {
    "INSTALL_FAILED_UPDATE_INCOMPATIBLE": "signature mismatch: the installed app was signed by someone else "
                                          "(uninstall it first, which deletes its data)",
    "INSTALL_FAILED_VERSION_DOWNGRADE": "downgrade refused: the phone has a newer version",
    "INSTALL_FAILED_OLDER_SDK": "the phone's Android is too old for this APK",
    "INSTALL_FAILED_NO_MATCHING_ABIS": "no native code for this phone's CPU in the chosen APKs",
    "INSTALL_FAILED_INSUFFICIENT_STORAGE": "not enough storage on the phone",
    "INSTALL_FAILED_MISSING_SPLIT": "a required split APK is missing",
    "INSTALL_FAILED_ALREADY_EXISTS": "already installed (and -r not honoured)",
    "INSTALL_FAILED_DUPLICATE_PERMISSION": "another app already defines one of its permissions",
    "INSTALL_FAILED_INVALID_APK": "the APK is invalid or corrupt",
    "INSTALL_PARSE_FAILED_NO_CERTIFICATES": "the APK isn't signed",
    "INSTALL_FAILED_TEST_ONLY": "test-only APK (needs -t)",
    "INSTALL_FAILED_USER_RESTRICTED": "installs over USB are blocked on the phone (Xiaomi/Oppo: enable "
                                      "'Install via USB' in developer options)",
    "INSTALL_FAILED_VERIFICATION_FAILURE": "Play Protect / package verifier rejected it",
    "INSTALL_FAILED_DEPRECATED_SDK_VERSION": "the app targets a very old Android version (below 6.0 or 7.0), which "
                                             "Android 14+ refuses to install by default",
}
BYPASS_NOTE = "installed with --bypass-low-target-sdk-block (the app targets a very old Android version)"


def explain_install(out: str, cp: caps.Caps | None = None) -> str:
    for code, msg in INSTALL_ERRORS.items():
        if code in out:
            if code == "INSTALL_FAILED_USER_RESTRICTED":       # the switch to flip depends on the phone's skin
                msg = caps.explain_error(out, cp) or msg
            return f"{code}: {msg}"
    m = re.search(r"(INSTALL_[A-Z_]+)", out)
    return m[1] if m else (out.strip().splitlines() or ["unknown error"])[-1][:200]


def install_apks(dev: Device, files: list[str], *, user: int = 0, cp: caps.Caps | None = None,
                 timeout: float = 1200) -> tuple[Res, str]:
    """`adb install[-multiple] -r --user N` (never -d). On INSTALL_FAILED_DEPRECATED_SDK_VERSION, on Android 14+,
    retry once with --bypass-low-target-sdk-block through `pm install` (adb 28's install may not pass unknown
    flags on): push the APKs to /data/local/tmp, install, delete them. Returns (result, note)."""
    u = user_id(user)
    args = (["install-multiple"] if len(files) > 1 else ["install"]) + ["-r", "--user", str(u), *files]
    r = dev.change_adb(args, timeout=timeout)
    if r.dry or "INSTALL_FAILED_DEPRECATED_SDK_VERSION" not in r.out:
        return r, ""
    cp = cp or caps.get(dev)
    if not cp.bypass_low_target:
        return r, ""
    dev.ctx.log("  the app targets a very old Android; retrying once with --bypass-low-target-sdk-block")
    tag = f"/data/local/tmp/gadgetry-{stamp()}-{secrets.token_hex(3)}"
    remotes: list[str] = []
    try:
        for i, f in enumerate(files):
            pr = dev.change_adb(["push", f, f"{tag}-{i}.apk"], timeout=timeout)
            if not pr.ok:
                return pr, "could not copy the APK to the phone for the low-target-SDK retry"
            remotes.append(f"{tag}-{i}.apk")
        r2 = dev.change(f"pm install -r --bypass-low-target-sdk-block --user {u} " + " ".join(remotes),
                        timeout=timeout)
    finally:
        if remotes:
            dev.change("rm -f " + " ".join(remotes))
    return r2, BYPASS_NOTE if r2.ok and "Success" in r2.out else ""


def _entry(kind, path, apks, info, extra=None):
    return {"id": str(path), "kind": kind, "path": str(path), "package": info["package"],
            "version_code": info["version_code"], "version_name": info["version_name"],
            "label": info.get("label"), "min_sdk": info.get("min_sdk"),
            "splits": [a["split"] for a in apks if a["split"]], "files": apks, **(extra or {})}


def _zip_apks(path: Path) -> tuple[list[dict], list[str]]:
    """Manifests of the APKs inside an .apks/.xapk; also OBB member names."""
    apks, obbs = [], []
    with zipfile.ZipFile(path) as z:
        for n in z.namelist():
            if n.lower().endswith(".apk") and not n.startswith("standalones/"):
                try:
                    if z.getinfo(n).compress_type == zipfile.ZIP_STORED:   # usual: seek inside, no copy
                        with z.open(n) as f:
                            info = apk_manifest(zipfile.ZipFile(f))
                    else:
                        with z.open(n) as f, tempfile.TemporaryFile(dir=_tmp_dir()) as tmp:
                            shutil.copyfileobj(f, tmp)
                            tmp.seek(0)
                            info = apk_manifest(zipfile.ZipFile(tmp))
                except (AxmlError, zipfile.BadZipFile):
                    continue
                apks.append({"member": n, **info})
            elif n.lower().endswith(".obb"):
                obbs.append(n)
    return apks, obbs


def scan(folder: str | Path) -> dict:
    """-> {"entries": [...], "errors": [{path, error}]}. Never raises on a bad file."""
    folder = Path(folder).expanduser()
    entries, errors = [], []
    if not folder.is_dir():
        return {"entries": [], "errors": [{"path": str(folder), "error": "not a folder"}], "folder": str(folder)}
    loose: dict[tuple[Path, str], list[dict]] = {}
    for root, dirs, files in os.walk(folder):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for fn in sorted(files):
            p = Path(root) / fn
            low = fn.lower()
            try:
                if low.endswith(".apk"):
                    info = apk_manifest(p)
                    loose.setdefault((p.parent, info["package"]), []).append({"file": str(p), **info})
                elif low.endswith((".apks", ".xapk", ".apkm")):
                    apks, obbs = _zip_apks(p)
                    if not apks:
                        raise AxmlError("no readable APKs inside")
                    base = next((a for a in apks if not a["split"]), apks[0])
                    entries.append(_entry(low.rsplit(".", 1)[1], p, apks, base, {"obbs": obbs}))
            except (AxmlError, zipfile.BadZipFile, OSError) as e:
                errors.append({"path": str(p), "error": str(e)})
    for (d, pk), apks in loose.items():
        bases = [a for a in apks if not a["split"]]
        splits = [a for a in apks if a["split"]]
        if not bases:
            errors.append({"path": str(d), "error": f"{pk}: splits without a base APK"})
            continue
        for base in bases:                                     # several versions side by side: one entry each
            mine = [s for s in splits if s["version_code"] == base["version_code"]]
            if mine:
                entries.append(_entry("split-folder", d, [base, *mine], base))
            else:
                entries.append(_entry("apk", base["file"], [base], base))
    entries.sort(key=lambda e: (e["package"], -e["version_code"]))
    return {"folder": str(folder), "entries": entries, "errors": errors}


def compare(dev: Device, lib: dict, user: int = 0) -> list[dict]:
    """Add 'device_version' and 'status' (missing | update | same | newer-on-phone | removed-for-user)."""
    st = device_state(dev, user)
    best: dict[str, dict] = {}
    for e in lib["entries"]:                                   # newest file per package wins
        if e["package"] not in best or e["version_code"] > best[e["package"]]["version_code"]:
            best[e["package"]] = e
    rows = []
    for e in lib["entries"]:
        p = e["package"]
        a = st["all"].get(p)
        dv = a["version_code"] if a else None
        if e is not best[p]:
            status = "superseded"                              # an older copy in the library
        elif not a:
            status = "missing"
        elif p not in st["installed"]:
            status = "removed-for-user"
        elif dv is None:
            status = "unknown"
        elif e["version_code"] > dv:
            status = "update"
        elif e["version_code"] == dv:
            status = "same"
        else:
            status = "newer-on-phone"
        rows.append({**e, "device_version": dv, "status": status, "wanted": status in ("missing", "update")})
    return rows


def _density_bucket(dpi: int) -> str:
    return min(DENSITIES, key=lambda k: (abs(DENSITIES[k] - dpi), -DENSITIES[k]))


def choose_splits(apks: list[dict], abilist: list[str], dpi: int) -> list[dict]:
    """base + feature splits + best ABI config + nearest density config + all language configs."""
    base = [a for a in apks if not a["split"]]
    configs = [a for a in apks if a["split"] and (a["split"].startswith("config.") or a.get("config_for_split"))]
    features = [a for a in apks if a["split"] and a not in configs]
    chosen = base + features
    names = {a["split"].split("config.", 1)[-1]: a for a in configs}
    abi_names = [x.replace("-", "_") for x in abilist]
    abi = next((names[n] for n in abi_names if n in names), None)
    if abi:
        chosen.append(abi)
    dens = [n for n in names if n in DENSITIES]
    if dens:
        want = _density_bucket(dpi)
        chosen.append(names[min(dens, key=lambda n: abs(DENSITIES[n] - DENSITIES[want]))])
    for n, a in names.items():
        if n not in DENSITIES and n not in ABIS and a not in chosen:
            chosen.append(a)                                   # languages (and unknown configs): harmless
    return chosen


def _device_traits(dev: Device) -> tuple[list[str], int]:
    p = dev.props()
    abis = [x for x in p.get("ro.product.cpu.abilist", p.get("ro.product.cpu.abi", "")).split(",") if x]
    try:
        dpi = int(p.get("ro.sf.lcd_density") or re.findall(r"(\d+)", dev.read("wm density"))[-1])
    except (IndexError, ValueError):
        dpi = 420
    return abis, dpi


def install_entry(dev: Device, ctx: Ctx, e: dict, *, device_version, batch: str, log: UndoLog,
                  user: int = 0, cp: caps.Caps | None = None) -> dict:
    """Install one library entry. Splits go through install-multiple; never with -d (no downgrades).
    -> {package, ok, dry?, error?, why?, note?}"""
    u = user_id(user)
    work = None
    try:
        if e["kind"] in ("apk",):
            files = [e["files"][0]["file"]]
        elif e["kind"] == "split-folder":
            abis, dpi = _device_traits(dev)
            files = [a["file"] for a in choose_splits(e["files"], abis, dpi)]
        else:                                                  # .apks / .xapk / .apkm: extract the chosen splits
            abis, dpi = _device_traits(dev)
            chosen = choose_splits(e["files"], abis, dpi)
            if not ctx.dry_run:
                work = Path(tempfile.mkdtemp(prefix="gadgetry-apk-", dir=_tmp_dir()))
            files = []
            with zipfile.ZipFile(e["path"]) as z:
                for i, a in enumerate(chosen):
                    dst = (work or Path("(extracted)")) / f"{e['package']}-{i:02d}-{safe_name(Path(a['member']).stem)}.apk"
                    if work:
                        with z.open(a["member"]) as src, open(dst, "wb") as out:
                            shutil.copyfileobj(src, out)
                    files.append(str(dst))
        args = (["install-multiple"] if len(files) > 1 else ["install"]) + ["-r", "--user", str(u)]
        ctx.log(f"install {e['package']} {e.get('version_name') or ''} ({e['version_code']}) from "
                f"{Path(e['path']).name}: {len(files)} APK file(s)")
        r, note = install_apks(dev, files, user=u, cp=cp)
        if r.dry:
            return {"package": e["package"], "ok": True, "dry": True, "files": len(files)}
        ok = r.ok and "Success" in r.out
        if ok and e.get("obbs"):
            _push_obbs(dev, ctx, e, work)
        # Only a fresh install can be undone by uninstalling. "Not on the phone" comes from compare()'s status:
        # device_version is also None for an installed app whose version pm didn't print (Android 8 and older),
        # and uninstalling that one would delete the user's app and data.
        fresh = e.get("status", "missing" if device_version is None else "") == "missing"
        undo = [{"op": "shell", "cmd": f"pm uninstall --user {u} {e['package']}"}] if fresh else None
        log.add("install", e["package"], [{"op": "adb", "args": args + [Path(f).name for f in files]}],
                undo if ok else None, batch=batch,
                detail=f"{'new' if fresh else device_version or 'installed'} -> {e['version_code']}",
                note="; ".join(x for x in (note, "" if fresh else
                                           "update: older version can't be put back without data loss") if x),
                ok=ok, user=u)
        if not ok:
            why = explain_install(r.out, cp)
            ctx.log(f"  {e['package']}: {why}")
            row = {"package": e["package"], "ok": False, "error": why}
            info = caps.classify(r.out, cp)
            if info:
                row["why"] = info["message"]
                row["guard"] = info["feature"]
            return row
        return {"package": e["package"], "ok": True, **({"note": note} if note else {})}
    finally:
        if work:
            shutil.rmtree(work, ignore_errors=True)


def _push_obbs(dev: Device, ctx: Ctx, e: dict, work: Path | None):
    if not work:
        return
    remote_dir = f"/sdcard/Android/obb/{e['package']}"
    dev.change(f"mkdir -p {q(remote_dir)}")
    with zipfile.ZipFile(e["path"]) as z:
        for n in e["obbs"]:
            local = work / Path(n).name
            with z.open(n) as src, open(local, "wb") as out:
                shutil.copyfileobj(src, out)
            dev.change_adb(["push", str(local), f"{remote_dir}/{Path(n).name}"], timeout=3600)


def _tmp_dir() -> str:
    d = home() / "tmp"
    d.mkdir(parents=True, exist_ok=True)
    return str(d)


def install_all(dev: Device, ctx: Ctx, folder: str, only: list[str] | None = None, *, user: int = 0) -> dict:
    """Install/update everything missing or older (or just the ids/packages in `only`) for one user.
    After the phone refuses installs over USB once (Xiaomi "Install via USB" etc.) the rest are skipped."""
    dev.ctx = ctx                                     # one context: dry-run/log/cancel agree
    u = user_id(user)
    cp = caps.get(dev)
    cp.check_user(u)
    rows = compare(dev, scan(folder), user=u)
    picked = [r for r in rows if (not only or r["id"] in only or r["package"] in only) and r["status"] != "superseded"]
    log = UndoLog(dev.key())
    batch = f"apk-install-{stamp()}"
    res = {"batch": batch, "results": [], "skipped": [], "user": u, "blocked": None}
    reasons = {"newer-on-phone": "downgrade", "same": "same version",
               "removed-for-user": f"removed for user {u}: use Apps > Restore (keeps the original signature)"}
    for r in picked:
        if r["status"] in reasons or (not only and not r["wanted"]):
            why = reasons.get(r["status"], r["status"])
            if r["status"] == "newer-on-phone":
                ctx.log(f"skip {r['package']}: phone has a newer version ({r['device_version']} > {r['version_code']})")
            res["skipped"].append({"package": r["package"], "reason": why})
            continue
        if ctx.cancelled():
            break
        if res["blocked"]:
            ctx.log(f"skip {r['package']}: {res['blocked']}")
            res["skipped"].append({"package": r["package"], "reason": res["blocked"]})
            continue
        out = install_entry(dev, ctx, r, device_version=r["device_version"], batch=batch, log=log, user=u, cp=cp)
        res["results"].append(out)
        if out.get("guard"):                                   # an OEM switch: every other install fails the same way
            res["blocked"] = out["why"]
            cp.note_guard("install", out["why"])
    ok = sum(1 for x in res["results"] if x["ok"])
    ctx.log(f"APK library: {ok} installed/updated, {len(res['results']) - ok} failed, {len(res['skipped'])} skipped")
    return res
