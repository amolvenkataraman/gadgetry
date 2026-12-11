"""Per-device automations: what runs when a device is connected. Pure (no GTK); shared by the desktop app and the
background service (autorun.py).

File: common.config_dir() / "automations.json"

    {"version": 1,
     "rules": [{"id": "<uuid4>", "name": "Anna's SD card", "enabled": true,
                "match": {"kind": "card|camera|gopro|phone", "id": "<device_id()>", "connection": "any|adb|mtp|..."},
                "tasks": [{"do": "import", "dest": "...", "layout": "...", "kinds": ["photo", "video"],
                           "verify": true, "delete_after": false}],
                "created_by": "gui"}],
     "indicator": {}}

The file is always read, changed and written whole, atomically (temp file + os.replace), and unknown keys and
other rules are kept as they are: the background service and the user may add tasks of their own.

The app's "Import automatically when this is connected" switch is a rule with exactly one import task
(set_simple_import). Off = enabled false; the rule is kept. While the background service runs it holds an
exclusive lock on common.home() / "autorun.lock" and owns automations; daemon_running() checks that lock.
"""
from __future__ import annotations

import json
import os
import uuid
from pathlib import Path

from ..common import config_dir, home

try:
    import fcntl
except ImportError:                                   # Windows
    fcntl = None
try:
    import msvcrt
except ImportError:
    msvcrt = None

VERSION = 1
MEDIA_KINDS = ["photo", "raw", "video", "audio"]


def path() -> Path:
    return config_dir() / "automations.json"


def lock_path() -> Path:
    return home() / "autorun.lock"


def _empty() -> dict:
    return {"version": VERSION, "rules": [], "indicator": {}}


def load() -> dict:
    """The whole file (a fresh one when missing or unreadable). 'rules' is always a list."""
    try:
        data = json.loads(path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return _empty()
    if not isinstance(data, dict):
        return _empty()
    if not isinstance(data.get("rules"), list):
        data["rules"] = []
    data.setdefault("version", VERSION)
    return data


def save(data: dict) -> None:
    """Write the whole file atomically."""
    p = path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, p)


def device_id(kind: str, thing) -> str:
    """The stable id used in match.id. card: the volume serial (filesystem UUID), else the drive serial (a USB card
    reader reports one drive serial for every card put in it, so that alone can't tell cards apart); camera: its
    stable id (vendor:product:serial); gopro: its serial; phone: the adb serial."""
    if thing is None:
        return ""
    if kind == "card":
        u = next((v.get("uuid") for v in thing.get("volumes") or [] if v.get("uuid")), "")
        return u or thing.get("serial") or thing.get("device") or ""
    if kind == "camera":
        return getattr(thing, "id", "") or getattr(thing, "serial", "") or ""
    if kind == "gopro":
        if not isinstance(thing, dict):                # a GoPro in MTP mode (camera.CameraDevice): its USB serial
            return getattr(thing, "serial", "") or getattr(thing, "id", "") or ""
        return thing.get("serial") or thing.get("ap_ssid") or thing.get("address") or ""
    if kind == "phone":
        if isinstance(thing, str):
            return thing
        if not isinstance(thing, dict):                # a phone in file-transfer mode: its USB serial = adb serial
            return getattr(thing, "serial", "") or getattr(thing, "id", "") or ""
        return thing.get("serial") or ""
    return ""


def _matches(rule: dict, kind: str, dev_id: str) -> bool:
    m = rule.get("match") if isinstance(rule, dict) else None
    return isinstance(m, dict) and m.get("kind") == kind and m.get("id") == dev_id


def rule_for(kind: str, dev_id: str, data: dict | None = None) -> dict | None:
    """The first rule for this device (enabled or not), or None."""
    if not dev_id:
        return None
    data = load() if data is None else data
    return next((r for r in data.get("rules") or [] if _matches(r, kind, dev_id)), None)


def is_simple_import(rule: dict | None) -> bool:
    """A rule the app's switch can show and change: exactly one task, an import."""
    tasks = (rule or {}).get("tasks")
    return isinstance(tasks, list) and len(tasks) == 1 and isinstance(tasks[0], dict) and tasks[0].get("do") == "import"


def import_task(settings: dict) -> dict:
    """App import settings {library, layout, kinds (None = all), proxies, merge_chapters, gpx} -> an import task.
    Never delete-after. merge_chapters / gpx: after the import, join GoPro chapters (chapters.py) / save GPS tracks
    (gpmf.py) for the newly imported videos; off unless set."""
    kinds = settings.get("kinds")
    kinds = list(MEDIA_KINDS) if not kinds else [k for k in kinds if k in MEDIA_KINDS]
    t = {"do": "import", "dest": str(settings.get("library") or ""), "layout": settings.get("layout") or "",
         "kinds": kinds, "verify": True, "delete_after": False,
         "merge_chapters": bool(settings.get("merge_chapters")), "gpx": bool(settings.get("gpx"))}
    if settings.get("proxies"):
        t["proxies"] = True
    return t


def task_settings(task: dict) -> dict:
    """An import task -> the app's import settings (kinds None = every kind)."""
    kinds = [k for k in task.get("kinds") or [] if k in MEDIA_KINDS]
    return {"library": task.get("dest") or "", "layout": task.get("layout") or "",
            "kinds": None if not kinds or set(kinds) == set(MEDIA_KINDS) else kinds,
            "proxies": bool(task.get("proxies")), "merge_chapters": bool(task.get("merge_chapters")),
            "gpx": bool(task.get("gpx"))}


def set_simple_import(kind: str, dev_id: str, name: str, settings: dict | None, enabled: bool) -> dict:
    """The app's switch. On: the device's rule becomes enabled with one import task made from settings (created
    if missing). Off: enabled false, the rule is kept. A rule with other tasks is left alone (returned as it is).
    Settings None keeps the rule's current task. Writes the file; returns the rule."""
    if not dev_id:
        raise ValueError("no device id")
    data = load()
    rule = rule_for(kind, dev_id, data)
    if rule is not None and rule.get("tasks") and not is_simple_import(rule):
        return rule
    if rule is None:
        if not enabled:
            return {}
        rule = {"id": str(uuid.uuid4()), "name": name or dev_id, "enabled": True,
                "match": {"kind": kind, "id": dev_id, "connection": "any"}, "tasks": [], "created_by": "gui"}
        data["rules"].append(rule)
    rule["enabled"] = bool(enabled)
    if name and not rule.get("name"):
        rule["name"] = name
    if settings is not None:
        old = rule["tasks"][0] if rule.get("tasks") else {}
        rule["tasks"] = [{**old, **import_task(settings)}]           # keeps unknown keys of the task
    elif not rule.get("tasks"):
        rule["tasks"] = [import_task({})]
    save(data)
    return rule


def daemon_running() -> bool:
    """True if the background service holds its lock (it then runs automations, and the app doesn't)."""
    p = lock_path()
    if not p.exists():
        return False
    try:
        f = open(p, "a+")
    except OSError:
        return False
    try:
        if fcntl:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(f, fcntl.LOCK_UN)
        elif msvcrt:
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        return False
    except OSError:
        return True
    finally:
        f.close()
