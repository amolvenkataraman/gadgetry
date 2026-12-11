"""Backup/restore: runs phone_backup.py (next to this file) as a child process with its output streamed into the job log.
Nothing is reimplemented here; flags are passed through after validation."""
from __future__ import annotations

import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

from .adbx import adb_bin
from ..common import NO_WINDOW, BadInput, Ctx, read_json

SCRIPT = Path(__file__).resolve().with_name("phone_backup.py")
PARTS = ("providers", "files", "messages", "calls", "contacts", "device", "recordings", "gadgetbridge", "whatsapp",
         "pictures", "movies", "download", "documents", "music", "voicerecorder", "organicmaps", "dcim", "other")


def _low_priority() -> dict:
    """Run the backup below normal priority without blocking the app. Windows: a creation flag. POSIX: see
    _renice (not preexec_fn, which the Python docs call unsafe in a program with threads: it can deadlock)."""
    if os.name == "nt":
        return {"creationflags": subprocess.BELOW_NORMAL_PRIORITY_CLASS | NO_WINDOW["creationflags"]}
    return {}


def _renice(pid: int, by: int = 5) -> None:
    """POSIX: lower a started child's priority (5 steps below ours). Best effort."""
    if os.name == "nt":
        return
    try:
        os.setpriority(os.PRIO_PROCESS, pid, min(19, os.getpriority(os.PRIO_PROCESS, 0) + by))
    except (OSError, AttributeError):
        pass


def default_dest() -> Path:
    return Path(os.environ.get("PHONE_BACKUP_DEST", Path.home() / "PhoneBackups"))


def build_args(mode: str, serial: str | None, opts: dict) -> list[str]:
    """mode: pull | push-dry-run | devices. opts: only, skip (comma lists), dcim, no_whatsapp_trigger, no_lock,
    keep_versions, wa_key_file, dest."""
    args = [sys.executable, "-u", str(SCRIPT)]
    if opts.get("dest"):
        args += ["--dest", str(Path(opts["dest"]).expanduser())]
    if serial:
        args += ["--serial", serial]
    if mode == "devices":
        return args + ["devices"]
    if mode == "push-dry-run":
        return args + ["push", "--dry-run"]
    if mode != "pull":
        raise BadInput(f"unknown backup mode {mode!r}")
    args.append("pull")
    for k in ("only", "skip"):
        v = (opts.get(k) or "").strip()
        if v:
            items = [x.strip() for x in v.split(",") if x.strip()]
            bad = [x for x in items if x not in PARTS]
            if bad:
                raise BadInput(f"unknown part(s) for --{k}: {', '.join(bad)}")
            args += [f"--{k}", ",".join(items)]
    if opts.get("dcim"):
        args += ["--with", "dcim"]
    for k in ("no_whatsapp_trigger", "no_lock", "keep_versions"):
        if opts.get(k):
            args.append("--" + k.replace("_", "-"))
    if opts.get("wa_key_file"):
        kf = Path(opts["wa_key_file"]).expanduser()
        if not kf.is_file():
            raise BadInput(f"WhatsApp key file not found: {kf}")
        args += ["--wa-key-file", str(kf)]
    return args


def run(ctx: Ctx, mode: str, serial: str | None, opts: dict) -> dict:
    """Run phone_backup.py; returns {"rc": int}. A real pull is the only mode that touches the phone, so in a
    dry run it's replaced by `push --dry-run` plus a printout of the command."""
    args = build_args(mode, serial, opts)
    if ctx.dry_run and mode == "pull":
        ctx.log("[dry-run] would run: " + " ".join(args[1:]))
        ctx.log("(phone_backup pull has no dry run of its own; showing what the existing backup holds instead)")
        args = build_args("push-dry-run", serial, opts)
    env = dict(os.environ)
    if os.sep in adb_bin():                                    # make phone_backup's plain "adb" the same binary
        env["PATH"] = str(Path(adb_bin()).parent) + os.pathsep + env.get("PATH", "")
    # UTF-8 both ways: on Windows a pipe defaults to the ANSI code page, so the child would crash printing a
    # non-ASCII path (a user name, a phone model) and this side would crash decoding it.
    env["PYTHONIOENCODING"] = "utf-8"
    ctx.log("$ " + " ".join(args[1:]))
    p = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env, text=True, bufsize=1,
                         encoding="utf-8", errors="replace", cwd=str(SCRIPT.parent), **_low_priority())
    _renice(p.pid)
    if ctx.job:
        ctx.job.procs.append(p)
    for line in p.stdout:
        ctx.log(line.rstrip("\n"))
    rc = p.wait()
    p.stdout.close()
    ctx.log(f"phone_backup exited with {rc}")
    if rc != 0 and not ctx.cancelled() and args[-2:] != ["push", "--dry-run"]:   # a preview with no backup is fine
        raise RuntimeError(f"phone_backup.py exited with {rc}")
    return {"rc": rc}


def existing_backups(dest: Path | None = None) -> list[dict]:
    """What's already in ~/PhoneBackups: devices.json plus each manifest's last run (read-only)."""
    dest = dest or default_dest()
    reg = read_json(dest / "devices.json", {}) or {}
    out = []
    for man in sorted(dest.glob("*/*/manifest.sqlite")):
        info = {"path": str(man.parent), "user": man.parent.parent.name, "name": man.parent.name}
        m = re.search(r"-([^-]+)$", man.parent.name)
        if m and m[1] in reg:
            info["label"] = reg[m[1]].get("label")
        try:
            db = sqlite3.connect(f"file:{man}?mode=ro", uri=True)
            r = db.execute("SELECT id, finished FROM run ORDER BY id DESC LIMIT 1").fetchone()
            n = db.execute("SELECT count(*), coalesce(sum(size),0) FROM file").fetchone()
            db.close()
            info.update(last_run=r[0] if r else None, finished=r[1] if r else None, files=n[0], bytes=n[1])
        except sqlite3.Error as e:
            info["error"] = str(e)
        info["exports"] = _exports(man)
        out.append(info)
    return out


def _exports(man: Path) -> dict:
    """{part: {"file", "rows"}} of the latest exports (contacts .vcf, calls, messages...) in a manifest; {} for a
    backup made before exports existed."""
    try:
        db = sqlite3.connect(f"file:{man}?mode=ro", uri=True)
        try:
            rows = db.execute("SELECT part, file, rows FROM export ORDER BY run").fetchall()
        finally:
            db.close()
    except sqlite3.Error:
        return {}
    return {part: {"file": f, "rows": n} for part, f, n in rows if (man.parent / f).exists()}
