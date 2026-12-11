"""Status of the background service (autorun.py) and where it is shown: a tray icon, a state file, an LED hook...

One global state plus one state per connected device:

    idle       nothing connected (or nothing to do)               LED off
    waiting    a device was seen; getting ready                   LED blinking / dim
    working    tasks are running: don't unplug                    LED blinking yellow or blue
    done       finished: safe to unplug                           LED solid green
    error      something failed (the message says what)           LED solid red
    attention  the person has to do something (unlock, Allow)     LED blinking red

The global state is the most urgent device state (error > attention > working > waiting > done > idle), so one
light is enough: green only once every device is done.

Sinks get every change; any number can be attached at once:
  * StateFileSink  writes one line of JSON, atomically (temp file + rename), for scripts and the desktop app
  * CommandSink    runs a hook (`indicator.command` in automations.json) with the state as its last argument and
                   GADGETRY_STATE / GADGETRY_DEVICE / GADGETRY_MESSAGE in the environment; debounced, never blocks,
                   and the previous hook (which may loop to blink an LED) is stopped first
  * LogSink        one line per change, for headless runs (journalctl shows it)
  * NotifySink     a desktop notification (Gio.Notification) on done / error / attention; optional
  * the tray icon (tray.py) is a sink too

Pure Python; Gio is imported only by NotifySink. No GPIO code here: an LED is driven by the hook
(see packaging/sbc/led-hook.example.sh).
"""
from __future__ import annotations

import json
import os
import shlex
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Callable

from ..common import NO_WINDOW, home, now_iso

STATES = ("idle", "waiting", "working", "done", "error", "attention")
PRIORITY = {"idle": 0, "done": 1, "waiting": 2, "working": 3, "attention": 4, "error": 5}

# Short words for a person looking at a light or an icon.
LABELS = {
    "idle": "Nothing connected",
    "waiting": "Getting ready…",
    "working": "Working: don't unplug",
    "done": "Done: safe to unplug",
    "error": "Something went wrong",
    "attention": "Needs you",
}
# Standard freedesktop / Adwaita symbolic icon names (always available); tray.py prefers the coloured SVGs in
# packaging/icons/status/ when it can find them.
ICONS = {
    "idle": "media-removable-symbolic",
    "waiting": "content-loading-symbolic",
    "working": "emblem-synchronizing-symbolic",
    "done": "emblem-ok-symbolic",
    "error": "dialog-error-symbolic",
    "attention": "dialog-warning-symbolic",
    "paused": "media-playback-pause-symbolic",
}


def state_file_default() -> Path:
    """The service always writes its state here too, so the desktop app can show it."""
    return home() / "autorun-state.json"


def check_state(state: str) -> str:
    if state not in STATES:
        raise ValueError(f"unknown state {state!r} (use {', '.join(STATES)})")
    return state


class Status:
    """The global and per-device state. Thread-safe: workers call set()/remove(); every change goes to the sinks
    (in the calling thread; sinks that need the GTK thread hop over themselves)."""

    def __init__(self, sinks=()):
        self._lock = threading.RLock()
        self._emit_lock = threading.RLock()            # sinks see changes one at a time, in order
        self._devices: dict[str, dict] = {}            # key -> {key, label, state, message, ts}
        self._order: list[str] = []
        self.sinks: list = list(sinks)
        self.paused = False
        self.note = ""                                 # global message when no device says anything (e.g. stopped)

    def add_sink(self, sink) -> None:
        with self._lock:
            self.sinks.append(sink)
        self._emit_to(sink)

    def remove_sink(self, sink) -> None:
        with self._lock:
            if sink in self.sinks:
                self.sinks.remove(sink)

    def set(self, key: str, state: str, message: str = "", label: str | None = None, **extra) -> None:
        check_state(state)
        with self._lock:
            d = self._devices.get(key)
            if d is None:
                d = self._devices[key] = {"key": key, "label": label or key}
                self._order.append(key)
            if label:
                d["label"] = label
            new = {"state": state, "message": message, **extra}
            if all(d.get(k) == v for k, v in new.items()):
                return
            d.update(new, ts=now_iso())
        self._emit()

    def remove(self, key: str) -> None:
        with self._lock:
            if self._devices.pop(key, None) is None:
                return
            self._order.remove(key)
        self._emit()

    def get(self, key: str) -> dict | None:
        with self._lock:
            d = self._devices.get(key)
            return dict(d) if d else None

    def set_paused(self, paused: bool) -> None:
        with self._lock:
            if self.paused == bool(paused):
                return
            self.paused = bool(paused)
        self._emit()

    def set_note(self, note: str) -> None:
        with self._lock:
            self.note = note
        self._emit()

    def snapshot(self) -> dict:
        """{state, message, device, devices: [...], paused, ts}. `device` and `message` come from the device that
        decides the global state (the most urgent, then the most recent)."""
        with self._lock:
            devs = [dict(self._devices[k]) for k in self._order]
            paused, note = self.paused, self.note
        top = max(devs, key=lambda d: (PRIORITY[d["state"]], d.get("ts", ""))) if devs else None
        state = top["state"] if top else "idle"
        if top is not None and state != "idle":
            message = top.get("message") or LABELS[state]
            device = top.get("label", "")
        else:
            message = note or ("Automations paused" if paused else LABELS["idle"])
            device = ""
        return {"state": state, "message": message, "device": device, "devices": devs, "paused": paused,
                "ts": now_iso()}

    def _emit(self) -> None:
        with self._emit_lock:
            snap = self.snapshot()
            for s in list(self.sinks):
                _safe_update(s, snap)

    def _emit_to(self, sink) -> None:
        with self._emit_lock:
            _safe_update(sink, self.snapshot())


def _safe_update(sink, snap: dict) -> None:
    try:
        sink.update(snap)
    except Exception as e:                              # noqa: BLE001  (a broken sink never stops the service)
        try:
            print(f"gadgetry: status sink {type(sink).__name__} failed: {e}", file=sys.stderr, flush=True)
        except OSError:
            pass


# ---- sinks ------------------------------------------------------------------------------------------------------
def one_line(snap: dict) -> str:
    """The state file's content: one line of JSON (no newlines inside), then a newline."""
    keep = {k: snap.get(k) for k in ("state", "message", "device", "paused", "ts")}
    keep["devices"] = [{k: d.get(k) for k in ("key", "label", "state", "message")} for d in snap.get("devices", [])]
    return json.dumps(keep, ensure_ascii=False, separators=(",", ":")) + "\n"


class StateFileSink:
    """Writes the state as one line of JSON, atomically, whenever it changes."""

    def __init__(self, path):
        self.path = Path(path).expanduser()
        self._last = None

    def update(self, snap: dict) -> None:
        line = one_line(snap)
        core = json.loads(line)
        core.pop("ts", None)
        if core == self._last:
            return
        self._last = core
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
        tmp.write_text(line, encoding="utf-8")
        os.replace(tmp, self.path)


def read_state_file(path=None) -> dict | None:
    try:
        return json.loads(Path(path or state_file_default()).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


class CommandSink:
    """Runs the hook with the state as its last argument, debounced (a burst of changes sends only the last one,
    `debounce_s` after it) and never waiting for it. A hook that is still running when the next state goes out is
    stopped first (SIGTERM to its process group), so a hook can loop forever to blink an LED.

    command: a string (split like a shell would, no shell involved) or a list."""

    def __init__(self, command, debounce_s: float = 0.4, spawn=None, timer=threading.Timer, env: dict | None = None):
        self.argv = shlex.split(command) if isinstance(command, str) else [str(a) for a in command]
        if not self.argv:
            raise ValueError("empty indicator command")
        self.argv[0] = os.path.expanduser(self.argv[0])
        self.debounce_s = debounce_s
        self.spawn = spawn or self._popen
        self.timer = timer
        self.base_env = env
        self._lock = threading.Lock()
        self._pending: dict | None = None
        self._t = None
        self._sent = None
        self.proc = None
        self.calls: deque = deque(maxlen=100)            # (argv, GADGETRY_* env) of the last hooks started (bounded:
                                                         # the service runs for months)

    @staticmethod
    def _popen(argv, env):
        kw = {"start_new_session": True} if os.name != "nt" else dict(NO_WINDOW)
        return subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, **kw)

    def update(self, snap: dict) -> None:
        key = (snap["state"], snap.get("device", ""), snap.get("message", ""))
        with self._lock:
            self._pending = dict(snap, _key=key)
            if self.debounce_s > 0:
                if self._t is not None:
                    self._t.cancel()
                self._t = self.timer(self.debounce_s, self.flush)
                self._t.daemon = True
                self._t.start()
                return
        self.flush()

    def flush(self) -> None:
        with self._lock:
            snap, self._pending, self._t = self._pending, None, None
            if snap is None or snap["_key"] == self._sent:
                return
            self._sent = snap["_key"]
            self._stop_previous()
            env = dict(os.environ if self.base_env is None else self.base_env)
            extra = {"GADGETRY_STATE": snap["state"], "GADGETRY_DEVICE": snap.get("device", "") or "",
                     "GADGETRY_MESSAGE": snap.get("message", "") or ""}
            env.update(extra)
            argv = self.argv + [snap["state"]]
            self.calls.append((argv, extra))
            try:
                self.proc = self.spawn(argv, env)
            except OSError as e:
                self.proc = None
                print(f"gadgetry: indicator command failed: {argv[0]}: {e}", file=sys.stderr, flush=True)

    def _stop_previous(self) -> None:
        p, self.proc = self.proc, None
        if p is None or not hasattr(p, "poll") or p.poll() is not None:
            return
        try:
            if os.name != "nt":
                os.killpg(p.pid, signal.SIGTERM)
            else:
                p.terminate()
        except (OSError, ProcessLookupError):
            pass
        try:
            p.wait(2)
        except Exception:                                # noqa: BLE001
            try:
                os.killpg(p.pid, signal.SIGKILL) if os.name != "nt" else p.kill()
            except (OSError, ProcessLookupError):
                pass

    def close(self, final: dict | None = None, wait: float = 3.0) -> None:
        """Send `final` (if given) right away, give that hook `wait` seconds to finish, then stop it."""
        with self._lock:
            if self._t is not None:
                self._t.cancel()
                self._t = None
        if final is not None:
            with self._lock:
                self._pending = dict(final, _key=(final["state"], final.get("device", ""), final.get("message", "")))
            self.flush()
        p = self.proc
        if p is not None and hasattr(p, "wait"):
            try:
                p.wait(wait)
            except Exception:                            # noqa: BLE001  (a looping hook: stop it)
                with self._lock:
                    self._stop_previous()


class LogSink:
    """One line per change of global state or message: `[12:03:04] working  Grandma's phone: Backing up…`."""

    def __init__(self, write: Callable[[str], None] | None = None):
        self.write = write or (lambda s: print(s, flush=True))
        self._last = None

    def update(self, snap: dict) -> None:
        key = (snap["state"], snap.get("device"), snap.get("message"), snap.get("paused"))
        if key == self._last:
            return
        self._last = key
        who = f"{snap['device']}: " if snap.get("device") else ""
        self.write(f"[{time.strftime('%H:%M:%S')}] {snap['state']:<9} {who}{snap.get('message', '')}"
                   + ("  (paused)" if snap.get("paused") else ""))


class NotifySink:
    """A desktop notification when a device is done, failed or needs the person (Gio.Notification through a
    registered Gio.Application). Changes to the same device replace its notification."""
    NOTIFY = ("done", "error", "attention")

    def __init__(self, app, idle_add=None):
        self.app = app
        self.idle_add = idle_add
        self._last: dict[str, str] = {}

    def update(self, snap: dict) -> None:
        for d in snap.get("devices", []):
            st = d.get("state")
            if self._last.get(d["key"]) == st:
                continue
            self._last[d["key"]] = st
            if st in self.NOTIFY:
                self._send(d)
        gone = set(self._last) - {d["key"] for d in snap.get("devices", [])}
        for k in gone:
            self._last.pop(k, None)

    def _send(self, d: dict) -> None:
        def go():
            from gi.repository import Gio
            n = Gio.Notification.new(f"{d.get('label') or 'Device'}: {LABELS[d['state']]}")
            n.set_body(d.get("message") or "")
            n.set_icon(Gio.ThemedIcon.new(ICONS[d["state"]]))
            if d["state"] in ("error", "attention"):
                n.set_priority(Gio.NotificationPriority.HIGH)
            self.app.send_notification("gadgetry-" + d["key"], n)
            return False
        (self.idle_add or (lambda f: f()))(go)


def sinks_from_config(cfg: dict | None, *, log: bool = False, write_default: bool = True,
                      write=None) -> list:
    """Sinks for the indicator settings in automations.json: {"command": str|list|null, "state_file": str|null,
    "debounce_s": float}. Always the default state file (for the desktop app) unless write_default is False."""
    cfg = cfg if isinstance(cfg, dict) else {}
    out: list = []
    if write_default:
        out.append(StateFileSink(state_file_default()))
    if cfg.get("state_file"):
        out.append(StateFileSink(cfg["state_file"]))
    if cfg.get("command"):
        try:
            d = cfg.get("debounce_s")
            out.append(CommandSink(cfg["command"], debounce_s=float(0.4 if d is None else d)))
        except (ValueError, TypeError) as e:           # a typo in automations.json mustn't stop the service
            print(f"gadgetry: indicator command not used ({e}): {cfg['command']!r}", file=sys.stderr, flush=True)
    if log:
        out.append(LogSink(write))
    return out
