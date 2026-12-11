"""Auto-import on plug-in, as the desktop app runs it: the rules, without GTK, so they can be tested on their own.

The per-device switch ("Import automatically when this is connected") is stored as an automation rule with one
import task (automations.py, automations.json). The app runs such rules itself only while the background service
isn't running; when it is, the service owns automations and the app does nothing automatically.

Rules here (Tracker): one automatic import per device per connection. A device that stays connected (a card that
is unmounted and mounted again, a camera that is released and opened again) isn't imported again; one that was
removed and comes back is. Turning the switch on while the device is connected doesn't start an import: it counts
for the next connection. An automatic import never deletes from the device (job_options drops delete-after), and
it follows Preview/Live like every other job: in Preview it lists what would be copied and copies nothing.
"""
from __future__ import annotations

from ..automation import automations

KINDS = ("card", "camera", "gopro")                  # what the app imports from on its own (phones: the service)


def identity(kind: str, thing) -> str:
    """'card:<id>', 'camera:<id>', 'gopro:<id>' with automations.device_id ('' if unknown)."""
    dev = automations.device_id(kind, thing) if kind in KINDS else ""
    return f"{kind}:{dev}" if dev else ""


def split(ident: str) -> tuple[str, str]:
    kind, _, dev = ident.partition(":")
    return kind, dev


def simple_rules(data: dict) -> dict[str, dict]:
    """{identity: rule} of the enabled rules the app runs itself: a card, camera or GoPro with exactly one import
    task. Rules with more tasks are the background service's."""
    out = {}
    for r in data.get("rules") or []:
        m = r.get("match") if isinstance(r, dict) else None
        if not isinstance(m, dict) or m.get("kind") not in KINDS or not m.get("id") or not r.get("enabled", True):
            continue
        if automations.is_simple_import(r):
            out.setdefault(f"{m['kind']}:{m['id']}", r)
    return out


def job_options(task: dict, defaults: dict | None = None) -> dict:
    """The options an automatic import runs with: the rule's import task over the defaults, always verified, and
    never delete-after (even when the task or the last manual import had it on)."""
    o = dict(defaults or {})
    s = automations.task_settings(task or {})
    o.update({k: v for k, v in s.items() if v not in (None, "") or k == "kinds"})
    o.update(verify=True, delete_after=False, since=None, clock_offset=0)
    return o


def should_auto_import(ident: str, enabled_ids, done, ready: bool = True, daemon: bool = False) -> bool:
    """Start an automatic import for this device now? Only if it opted in, is ready (a card must be mounted),
    hasn't had one during this connection, and the background service isn't running (it would do it)."""
    return bool(ident) and not daemon and ready and ident in set(enabled_ids) and ident not in set(done)


class Tracker:
    """Which connected devices already had their automatic import (or were switched on while connected)."""

    def __init__(self):
        self.done: set[str] = set()

    def due(self, present, ready, enabled_ids, daemon: bool = False) -> list[str]:
        """After a scan: present = identities connected now, ready = those that can be imported from now (subset).
        Devices no longer present are forgotten, so they import again when they come back. Returns the
        identities to start, and counts them as done for this connection. With the background service running
        nothing starts, but connected devices still count as handled, so the app doesn't import them later in
        the same connection if the service stops."""
        present, ready = set(present), set(ready) & set(present)
        self.done &= present
        if daemon:
            self.done |= ready & set(enabled_ids)
            return []
        start = sorted(i for i in ready if should_auto_import(i, enabled_ids, self.done))
        self.done |= set(start)
        return start

    def mark_done(self, ident: str):
        """The switch was turned on while the device is connected: the next connection imports, not this one."""
        if ident:
            self.done.add(ident)
