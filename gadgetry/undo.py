"""Per-device undo log: append-only JSONL at <home>/devices/<serial>/undo.jsonl.

Every mutating action that really ran (never a dry run) appends one record:
  {"id", "ts", "batch", "action", "target", "detail", "did": [step...], "undo": [step...] | null,
   "reversible": bool, "note", "user"?}
A step is {"op": "shell", "cmd": "..."} (optionally with "fallback": step), {"op": "install", "files": [...],
"user"?}, or {"op": "push", "local": "...", "remote": "..."}. Package commands carry their own `--user N`; records
from before users were tracked have no "user" and mean user 0. Undoing appends {"type": "undone", "ref": id, "ok": bool}.
Nothing is ever rewritten, so the log doubles as an audit trail.
"""
from __future__ import annotations

import json
import os
import secrets
import threading
from pathlib import Path

from .common import Ctx, device_dir, now_iso

_LOCK = threading.Lock()
REMOVAL_ACTIONS = ("uninstall", "disable")          # what "restore everything I removed" reverts


class UndoLog:
    def __init__(self, devkey: str):
        self.devkey = devkey
        self.path: Path = device_dir(devkey) / "undo.jsonl"

    def add(self, action: str, target: str, did: list, undo: list | None, *, batch: str = "",
            detail: str = "", note: str = "", ok: bool = True, user: int | None = None) -> str:
        rec = {"id": secrets.token_hex(6), "ts": now_iso(), "batch": batch, "action": action, "target": target,
               "detail": detail, "did": did, "undo": undo or None, "reversible": bool(undo), "ok": ok,
               "note": note}
        if user is not None:
            rec["user"] = int(user)
        self._append(rec)
        return rec["id"]

    def _append(self, rec: dict):
        with _LOCK:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                f.flush()
                os.fsync(f.fileno())

    def raw(self) -> list[dict]:
        if not self.path.exists():
            return []
        out = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                continue                                  # a torn last line after a crash: ignore
        return out

    def entries(self) -> list[dict]:
        """Action records, newest first, each with 'undone' (timestamp or None)."""
        recs = self.raw()
        undone = {r["ref"]: r for r in recs if r.get("type") == "undone" and r.get("ok")}
        acts = [dict(r, undone=undone[r["id"]]["ts"] if r.get("id") in undone else None)
                for r in recs if r.get("type") != "undone"]
        return list(reversed(acts))

    def pending_removals(self) -> list[dict]:
        """Removals (uninstall/disable) that worked and haven't been undone, newest first. When the same
        package was removed more than once for the same Android user, only the newest record counts (the same
        package removed for user 0 and for user 10 is two removals)."""
        seen, out = set(), []
        for r in self.entries():
            if r["action"] in REMOVAL_ACTIONS and r.get("ok") and r["reversible"] and not r["undone"]:
                key = (r["target"], int(r.get("user") or 0))
                if key not in seen:
                    seen.add(key)
                    out.append(r)
        return out

    def mark_undone(self, ref: str, ok: bool, out: str = ""):
        self._append({"type": "undone", "ref": ref, "ts": now_iso(), "ok": ok, "out": out[-500:]})


def run_steps(dev, steps: list[dict], user: int = 0) -> tuple[bool, str]:
    """Execute undo steps on a Device (respects its ctx.dry_run). `user` is the record's user (old records: 0)."""
    outs, ok_all = [], True
    for st in steps:
        ok, out = _run_step(dev, st, user)
        if not ok and st.get("fallback"):
            dev.ctx.log(f"  first attempt failed; trying fallback ({st['fallback']['op']})")
            ok, out = _run_step(dev, st["fallback"], user)
        outs.append(out)
        ok_all = ok_all and ok
    return ok_all, "\n".join(o for o in outs if o)


def _run_step(dev, st: dict, user: int = 0) -> tuple[bool, str]:
    op = st.get("op")
    if op == "shell":
        cmd = st["cmd"]
        if cmd.startswith("cmd package "):                 # a phone without `cmd` (Android 6): same verb via pm
            from .android import caps
            if not caps.get(dev).has_cmd:
                cmd = "pm " + cmd[len("cmd package "):]
        r = dev.change(cmd)
        # install-existing prints "Package X installed for user: 0"; anything else (e.g. NameNotFound) is a miss
        if r.ok and not r.dry and "install-existing" in cmd and "installed for user" not in r.out:
            return False, r.out
        return r.ok, r.out
    if op == "install":
        from .android.apklib import (install_apks)                  # same path as the library: low-target-SDK retry included
        files = [f for f in st["files"] if Path(f).exists()]
        if not files:
            return False, "saved APK files are gone: " + ", ".join(st["files"])
        r, note = install_apks(dev, files, user=st.get("user", user))
        return r.ok, (r.out + ("\n" + note if note else "")).strip()
    if op == "push":
        if not Path(st["local"]).exists():
            return False, f"trash copy missing: {st['local']}"
        r = dev.change_adb(["push", st["local"], st["remote"]])
        return r.ok, r.out
    return False, f"unknown undo step {op!r}"


def undo_records(dev, log: UndoLog, ids: list[str], ctx: Ctx) -> dict:
    """Undo the given record ids (in the order given). Returns counts."""
    dev.ctx = ctx                                     # one context: dry-run/log/cancel agree
    by_id = {r["id"]: r for r in log.entries()}
    done = failed = skipped = 0
    for rid in ids:
        if ctx.cancelled():
            ctx.log("cancelled")
            break
        r = by_id.get(rid)
        if not r or not r["reversible"] or r["undone"]:
            skipped += 1
            ctx.log(f"skip {rid}: {'not found' if not r else 'already undone' if r['undone'] else 'not reversible'}")
            continue
        ctx.log(f"undo {r['action']} {r['target']}")
        ok, out = run_steps(dev, r["undo"], int(r.get("user") or 0))
        if ctx.dry_run:
            continue
        log.mark_undone(rid, ok, out)
        if ok:
            done += 1
        else:
            failed += 1
            ctx.log(f"  could not undo {r['target']}: {out.strip()[:300]}")
    return {"undone": done, "failed": failed, "skipped": skipped}
