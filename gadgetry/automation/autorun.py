"""Automations: run a list of tasks when a device is connected, unattended. The background service
(`gadgetry daemon`), its rules engine, device watcher and runner. No GTK in here (tray.py has the tray icon).

    plug in a phone, card or GoPro  ->  its rule's tasks run  ->  the light turns green  ->  unplug

Pieces, top to bottom:

  * Rules (automations.json, shared with the desktop app through automations.py). A rule matches a device by kind,
    stable id (or "*" for any device of that kind) and connection (phone over adb or mtp, GoPro over usb, wifi or
    mtp, camera over usb (PTP) or mtp, card as mass-storage). The first matching enabled rule wins; a rule for this
    very device beats a wildcard. validate_rule() refuses anything unsafe before it can run.
  * Tasks (TASKS): an allow-list. import, backup, set_clock, gopro_preset, screenshot, apk_backup, gpx,
    merge_chapters, eject. Each goes through the same core functions as the CLI (media.run_import, backup.run,
    gopro.apply, ...), so dry runs, the undo log and the import engine's delete gate work as usual. Never allowed:
    format, restore, debloat/uninstall, settings pushes, reboot, wipe (FORBIDDEN).
  * Runner: one run per connection (a re-plug runs again), a worker thread per device, a timeout per task, a crash
    in one task never stops the service. Phones that are locked, unauthorized or in the wrong USB mode put the
    device in `attention` with a plain message and are waited for. Every run goes to the run log
    (home()/autorun-runs.jsonl, last 200).
  * Status (indicator.py): idle / waiting / working / done / error / attention, per device and overall, shown by
    any number of sinks (tray icon, state file, LED hook, log, notifications).
  * Watcher: GTK-free hotplug. Linux: UDisks signals (cards), the GIO volume monitor (cameras, MTP phones), the GIO
    network monitor (GoPros) and `adb track-devices` (phones; a streamed, event-driven process, restarted if adb
    dies). Windows and macOS: storage.watch() and a modest camera poll. Idle CPU is ~0: nothing polls on Linux.
  * Daemon: the lock (home()/autorun.lock; while it is held the desktop app leaves automations to the service), a
    GLib main loop (or a small Python loop without PyGObject), the tray when there is a display.

The desktop app's Automations page uses the rules API near the end (list_rules, add_rule, update_rule, ...,
TASKS for the editor, describe_rule, recent_runs, preview).
"""
from __future__ import annotations

import collections
import copy
import importlib
import json
import os
import queue
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
import traceback
import types
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import automations, indicator
from ..common import PACKAGING_DIR, BadInput, Ctx, config_dir, home, now_iso, read_json, self_command

try:
    import fcntl
except ImportError:                                   # Windows
    fcntl = None
try:
    import msvcrt
except ImportError:
    msvcrt = None

KINDS = ("card", "camera", "gopro", "phone")
KIND_NAMES = {"card": "SD card or USB drive", "camera": "camera", "gopro": "GoPro", "phone": "phone"}
CONNECTIONS = {"phone": ("any", "adb", "mtp"), "gopro": ("any", "usb", "wifi", "mtp"),
               "camera": ("any", "usb", "mtp"), "card": ("any", "mass-storage")}
CONNECTION_NAMES = {"any": "any way", "adb": "USB debugging (adb)", "mtp": "file transfer (MTP)",
                    "usb": "USB", "wifi": "Wi-Fi", "mass-storage": "card reader / USB storage"}
RUNS_MAX = 200
WAIT_MINUTES = 10                                     # how long a phone may stay locked / unauthorized
SETTLE_S = 3.0                                        # let adb and MTP of one phone both show up first
POLL_S = 5.0                                          # re-check readiness while waiting (only while waiting)
DONE_LINGER_S = 300                                   # green stays this long after an ejected device vanished
ERROR_LINGER_S = 120                                  # red after a device was unplugged mid-run
SHUTDOWN_WAIT_S = 15                                  # on stop: how long running tasks get to cancel cleanly

# Never in an automation: destructive, irreversible or system-changing. A rule naming one is refused.
FORBIDDEN = {
    "format": "formatting erases the card",
    "restore": "restoring an image overwrites the card",
    "restore_image": "restoring an image overwrites the card",
    "captest": "the capacity test fills the card for hours",
    "debloat": "debloating removes apps",
    "uninstall": "uninstalling removes apps",
    "disable": "disabling apps changes the phone",
    "clear_data": "clearing app data can't be undone",
    "app": "app actions change the phone",
    "settings": "pushing settings changes the phone",
    "settings_push": "pushing settings changes the phone",
    "apply_settings": "pushing settings changes the phone",
    "reboot": "rebooting interrupts the phone",
    "wipe": "wiping erases data",
    "factory_reset": "a factory reset erases the phone",
    "delete": "deleting files can't be undone (use import with delete_after instead)",
    "install": "installing apps changes the phone",
    "push": "pushing files changes the phone",
    "undo": "undo changes the device",
    "shell": "shell commands can do anything",
}


class RuleError(BadInput):
    """A rule that can't be used: unknown or forbidden task, bad option, delete-after without its safeguards."""


class TaskUnavailable(BadInput):
    """A task whose module isn't there yet (gpx, merge_chapters)."""


# ---- devices ---------------------------------------------------------------------------------------------------
@dataclass
class Device:
    """One connected device as automations see it. Several connections of one physical device (a phone on adb and
    in MTP at once) are one Device with both in `connections`."""
    kind: str                                         # card | camera | gopro | phone
    id: str                                           # the stable id rules match (automations.device_id)
    label: str = ""
    connections: tuple = ()                           # adb, mtp, usb, wifi, mass-storage
    state: str = "ready"                              # phones: the adb state (device, unauthorized, offline...)
    aliases: tuple = ()                               # other ids that mean this device (a card's drive serial)
    raw: dict = field(default_factory=dict, repr=False)   # adb: dict, mtp/camera: CameraDevice, card, gopro: dict
    fake: bool = False                                # `rules test --device`: nothing is read from a device
    path: str = ""                                    # a fake device's folder (to preview an import)

    @property
    def key(self) -> str:
        return f"{self.kind}:{self.id}"

    @property
    def connection(self) -> str:
        return "+".join(self.connections) or "-"

    def as_dict(self) -> dict:
        return {"key": self.key, "kind": self.kind, "id": self.id, "label": self.label or self.id,
                "connections": list(self.connections), "state": self.state}


def device_from_adb(d: dict) -> Device:
    model = (d.get("model") or "").replace("_", " ")
    return Device("phone", automations.device_id("phone", d) or d["serial"], model or d["serial"], ("adb",), d.get("state", "device"), raw={"adb": d})


def device_from_camera(c) -> Device:
    """A camera.CameraDevice: a camera (PTP -> usb, MTP -> mtp), a phone in file-transfer mode, or a GoPro in MTP
    mode. Phones and GoPros take their USB serial as id, which is the adb serial / camera serial."""
    kind = getattr(c, "kind", "camera")
    if kind in ("phone", "gopro"):
        return Device(kind, automations.device_id(kind, c) or c.id, c.label, ("mtp",), raw={"mtp": c})
    conn = "usb" if getattr(c, "protocol", "ptp") == "ptp" else "mtp"
    return Device("camera", automations.device_id("camera", c) or c.id, c.label, (conn,), aliases=tuple(x for x in (getattr(c, "serial", ""),) if x),
                  raw={"camera": c})


def card_volume(drive: dict) -> dict | None:
    """The volume to import from: the mounted one, else the first mountable one (same as the app)."""
    vols = (drive or {}).get("volumes") or []
    return next((v for v in vols if v.get("mounts")), None) or next((v for v in vols if v.get("mountable")), None)


def device_from_card(d: dict) -> Device | None:
    if not d.get("media_available", True):
        return None
    ident = automations.device_id("card", d)
    if not ident:
        return None
    vol = card_volume(d) or {}
    aliases = tuple(x for x in {d.get("serial") or "", vol.get("uuid") or "", d.get("device") or ""} if x and x != ident)
    label = vol.get("label") or d.get("label") or "Card"
    return Device("card", ident, label, ("mass-storage",), aliases=aliases, raw={"card": d})


def device_from_gopro(g: dict) -> Device | None:
    ident = automations.device_id("gopro", g)
    if not ident:
        return None
    via = g.get("via") or ""
    if via not in ("usb", "wifi"):
        via = "wifi" if str(g.get("address", "")).startswith("10.5.5.") else "usb"
    model = g.get("model") or ""
    label = model if model.upper().startswith("GOPRO") else ("GoPro " + model).strip()
    return Device("gopro", ident, label, (via,), raw={"gopro": g})


def merge_devices(adb=(), cameras=(), cards=(), gopros=()) -> list[Device]:
    """Everything connected, one Device per physical device (same kind and id: connections merged)."""
    out: dict[str, Device] = {}
    order = [device_from_adb(d) for d in adb] + [device_from_camera(c) for c in cameras] + \
        [x for x in (device_from_card(d) for d in cards) if x] + [x for x in (device_from_gopro(g) for g in gopros) if x]
    for dv in order:
        have = out.get(dv.key)
        if have is None:
            out[dv.key] = dv
            continue
        have.connections = tuple(dict.fromkeys(have.connections + dv.connections))
        have.raw.update({k: v for k, v in dv.raw.items() if k not in have.raw})
        have.aliases = tuple(dict.fromkeys(have.aliases + dv.aliases))
        if "adb" not in dv.connections and have.label == have.id:
            have.label = dv.label
    return list(out.values())


# ---- tasks: specs (for validation and the editor) ------------------------------------------------------------
def _opt(type_, default=None, help_="", choices=None):
    return {"type": type_, "default": default, "help": help_, **({"choices": list(choices)} if choices else {})}


MEDIA_KINDS = ("photo", "raw", "video", "audio", "sidecar", "other")
BACKUP_PARTS = ("providers", "files", "messages", "calls", "contacts", "device", "recordings", "gadgetbridge",
                "whatsapp", "pictures", "movies", "download", "documents", "music", "voicerecorder", "organicmaps",
                "dcim", "other")
TASKS: dict[str, dict] = {
    "import": {
        "label": "Import photos and videos", "kinds": ("card", "camera", "gopro", "phone"), "timeout": 8 * 3600,
        "options": {"dest": _opt("path", "~/Pictures", "library folder"),
                    "layout": _opt("str", "", "folder pattern, default {year}/{year}-{month}-{day}"),
                    "kinds": _opt("list", None, "only these kinds (default: all)", MEDIA_KINDS),
                    "verify": _opt("bool", True, "re-read and compare every copy"),
                    "delete_after": _opt("bool", False, "delete verified originals from the device (needs verify "
                                                        "and allow_delete_after on the rule)"),
                    "proxies": _opt("bool", False, "GoPro: also copy .LRV/.THM proxies"),
                    "merge_chapters": _opt("bool", False, "GoPro: join split recordings after the import"),
                    "gpx": _opt("bool", False, "GoPro: save GPS tracks (GPX) after the import")}},
    "backup": {
        "label": "Back up the phone", "kinds": ("phone",), "timeout": 8 * 3600,
        "options": {"only": _opt("list", None, "only these parts, e.g. messages,calls,contacts", BACKUP_PARTS),
                    "skip": _opt("list", None, "leave these parts out", BACKUP_PARTS),
                    "dest": _opt("path", None, "backup folder (default ~/PhoneBackups)")}},
    "set_clock": {"label": "Set the clock", "kinds": ("gopro", "camera"), "timeout": 120, "options": {}},
    "gopro_preset": {
        "label": "Apply GoPro settings", "kinds": ("gopro",), "timeout": 300,
        "options": {"preset": _opt("str", None, "a preset id (gadgetry gopro settings ADDR presets), a saved preset "
                                               "name in gopro-presets/, or a snapshot file")}},
    "screenshot": {"label": "Take a screenshot", "kinds": ("phone",), "timeout": 60, "options": {}},
    "apk_backup": {
        "label": "Back up apps (APKs)", "kinds": ("phone",), "timeout": 2 * 3600,
        "options": {"dest": _opt("path", None, "APK library folder (default: the app's APK library)")}},
    "gpx": {
        "label": "Export GoPro GPS tracks (GPX)", "kinds": ("gopro", "card", "camera"), "timeout": 2 * 3600,
        "options": {"dest": _opt("path", None, "folder for the .gpx files (default: next to each video)"),
                    "csv": _opt("bool", False, "also write a .csv of every GPS point")}},
    "merge_chapters": {
        "label": "Join GoPro video chapters", "kinds": ("gopro", "card", "camera"), "timeout": 4 * 3600,
        "options": {"dest": _opt("path", None, "folder for the joined videos (default: next to the chapters; the "
                                               "chapters themselves are always kept)")}},
    "eject": {"label": "Eject (safe to unplug)", "kinds": ("card", "camera", "gopro", "phone"), "timeout": 120,
              "options": {}},
}
COMMON_TASK_KEYS = {"do", "timeout", "note"}
RULE_KEYS = {"id", "name", "enabled", "match", "tasks", "created_by", "allow_delete_after", "wait_minutes",
             "stop_on_error", "dry_run", "wait_unlock"}


def task_needs(task: dict, kind: str, connections=()) -> set[str]:
    """What has to be true before this task can run: adb, unlocked (phone), mtp (phone import), http (GoPro)."""
    do = task.get("do")
    if kind == "phone":
        if do in ("backup", "screenshot"):
            return {"adb", "unlocked"}
        if do == "apk_backup":
            return {"adb"}
        if do == "import":
            return {"mtp"}
    if kind == "gopro" and do in ("set_clock", "gopro_preset"):
        return {"http"}
    return set()


def _norm_list(v):
    if v is None:
        return None
    if isinstance(v, str):
        v = [x for x in re.split(r"[,+\s]+", v) if x]
    return list(v) if isinstance(v, (list, tuple)) else v


def validate_task(task, kind: str, connection: str, rule: dict) -> list[str]:
    if not isinstance(task, dict) or not isinstance(task.get("do"), str):
        return ["a task must be an object with \"do\""]
    do = task["do"]
    if do in FORBIDDEN:
        return [f"\"{do}\" is never allowed in an automation ({FORBIDDEN[do]})"]
    spec = TASKS.get(do)
    if spec is None:
        return [f"unknown task \"{do}\" (allowed: {', '.join(TASKS)})"]
    errs = []
    if kind and kind not in spec["kinds"]:
        errs.append(f"\"{do}\" doesn't work for a {KIND_NAMES.get(kind, kind)} "
                    f"(only {', '.join(KIND_NAMES[k] for k in spec['kinds'])})")
    for k, o in spec["options"].items():
        if k not in task or task[k] is None:
            continue
        v = task[k]
        if o["type"] == "bool" and not isinstance(v, bool):
            errs.append(f"{do}.{k} must be true or false")
        elif o["type"] in ("str", "path") and not isinstance(v, str):
            errs.append(f"{do}.{k} must be text")
        elif o["type"] == "list":
            lst = _norm_list(v)
            if not isinstance(lst, list) or not all(isinstance(x, str) for x in lst):
                errs.append(f"{do}.{k} must be a list")
            elif o.get("choices") and any(x not in o["choices"] for x in lst):
                bad = [x for x in lst if x not in o["choices"]]
                errs.append(f"{do}.{k}: unknown {', '.join(bad)} (use {', '.join(o['choices'])})")
    if "timeout" in task and not (isinstance(task["timeout"], (int, float)) and not isinstance(task["timeout"], bool)
                                  and 5 <= task["timeout"] <= 7 * 86400):
        errs.append(f"{do}.timeout must be a number of seconds between 5 and 604800")
    needs = task_needs(task, kind)
    if connection not in ("", "any"):
        if "adb" in needs and connection != "adb":
            errs.append(f"\"{do}\" needs USB debugging (adb); this rule is for {CONNECTION_NAMES.get(connection)}")
        if "mtp" in needs and connection != "mtp":
            errs.append(f"\"{do}\" on a phone needs file transfer (MTP); this rule is for "
                        f"{CONNECTION_NAMES.get(connection)}")
        if "http" in needs and connection == "mtp":
            errs.append(f"\"{do}\" needs the GoPro in GoPro Connect mode (usb or wifi), not MTP")
    if do == "import" and task.get("delete_after"):
        if task.get("verify") is not True:
            errs.append("import.delete_after needs \"verify\": true on the task (only verified copies are deleted)")
        if rule.get("allow_delete_after") is not True:
            errs.append("import.delete_after needs \"allow_delete_after\": true on the rule (deleting from the "
                        "device can't be undone)")
    if do == "gopro_preset" and not task.get("preset"):
        errs.append("gopro_preset needs \"preset\"")
    return errs


def validate_rule(rule) -> list[str]:
    """Every reason this rule can't be used ([] = fine). Rules with errors are never run."""
    if not isinstance(rule, dict):
        return ["a rule must be an object"]
    errs = []
    m = rule.get("match")
    if not isinstance(m, dict):
        return ["the rule has no \"match\""]
    kind, conn = m.get("kind"), m.get("connection") or "any"
    if kind not in KINDS:
        errs.append(f"match.kind must be one of {', '.join(KINDS)}")
        kind = ""
    if not isinstance(m.get("id"), str) or not m.get("id"):
        errs.append("match.id must be a device id or \"*\"")
    if kind and conn not in CONNECTIONS[kind]:
        errs.append(f"match.connection for a {KIND_NAMES[kind]} must be one of {', '.join(CONNECTIONS[kind])}")
        conn = "any"
    tasks = rule.get("tasks")
    if not isinstance(tasks, list) or not tasks:
        errs.append("the rule has no tasks")
        tasks = []
    for t in tasks:
        errs += validate_task(t, kind, conn, rule)
    wm = rule.get("wait_minutes")
    if wm is not None and not (isinstance(wm, (int, float)) and not isinstance(wm, bool) and 0 <= wm <= 24 * 60):
        errs.append("wait_minutes must be between 0 and 1440")
    for k in ("enabled", "allow_delete_after", "stop_on_error", "dry_run", "wait_unlock"):
        if k in rule and not isinstance(rule[k], bool):
            errs.append(f"{k} must be true or false")
    return errs


def rule_warnings(rule: dict) -> list[str]:
    """Allowed, but worth saying."""
    out = []
    tasks = [t for t in rule.get("tasks") or [] if isinstance(t, dict)]
    kind = (rule.get("match") or {}).get("kind")
    dos = [t.get("do") for t in tasks]
    if kind == "card" and any(t.get("do") == "import" and t.get("delete_after") for t in tasks) and "eject" not in dos:
        out.append("files are deleted from the card: add an \"eject\" task so it's safe to unplug when the light "
                   "turns green")
    if "eject" in dos and dos.index("eject") != len(dos) - 1:
        out.append("tasks after \"eject\" can't reach the device any more")
    return out


def load_rules(data: dict | None = None) -> tuple[list[dict], dict[str, list[str]]]:
    """(usable rules in file order, {rule id: errors} for refused ones)."""
    data = automations.load() if data is None else data
    ok, bad = [], {}
    for i, r in enumerate(data.get("rules") or []):
        errs = validate_rule(r)
        rid = (r.get("id") if isinstance(r, dict) else None) or f"#{i + 1}"
        if errs:
            bad[rid] = errs
        else:
            ok.append(r)
    return ok, bad


# ---- matching --------------------------------------------------------------------------------------------------
def rule_matches(rule: dict, dev: Device, *, wildcard: bool | None = None) -> bool:
    m = rule.get("match") or {}
    if m.get("kind") != dev.kind:
        return False
    rid = m.get("id")
    if wildcard is True and rid != "*":
        return False
    if wildcard is False and rid == "*":
        return False
    if rid != "*" and rid != dev.id and rid not in dev.aliases:
        return False
    conn = m.get("connection") or "any"
    return conn == "any" or conn in dev.connections


def match_rule(rules: list[dict], dev: Device) -> dict | None:
    """The rule for this device: the first enabled, valid rule naming it, else the first enabled wildcard rule."""
    usable = [r for r in rules if r.get("enabled", True) and not validate_rule(r)]
    for wild in (False, True):
        for r in usable:
            if rule_matches(r, dev, wildcard=wild):
                return r
    return None


# ---- task implementations ---------------------------------------------------------------------------------------
class Ops:
    """Everything that touches a real device, in one place, so tests swap in fakes. Each method is what the CLI does
    for the same action."""

    # -- readiness ----
    def readiness(self, dev: Device, needs: set, wait_unlock: bool = True) -> tuple[str, str]:
        """("ready", "") or (state, plain message): attention = the person must act, waiting = give it a moment,
        error = waiting won't help."""
        if dev.fake:
            return "ready", ""
        if dev.kind == "phone":
            if "adb" in needs:
                if "adb" not in dev.connections:
                    return "attention", ("Turn on USB debugging on the phone (Settings > Developer options), then "
                                         "tap Allow when it asks.")
                st = dev.state
                if st == "unauthorized":
                    return "attention", "Unlock the phone and tap Allow on the \"Allow USB debugging?\" prompt."
                if st in ("authorizing", "connecting"):
                    return "waiting", "The phone is connecting…"
                if st == "offline":
                    return "attention", "The phone stopped answering. Unplug it and plug it in again."
                if st == "no permissions":
                    return "error", "This computer may not open the phone's USB connection (udev rule missing)."
                if st in ("recovery", "sideload", "rescue", "bootloader"):
                    return "attention", "Restart the phone normally."
                if st != "device":
                    return "waiting", f"The phone is {st}…"
                if "unlocked" in needs and wait_unlock and self.phone_locked(dev):
                    return "attention", "Unlock the phone."
            if "mtp" in needs:
                if "mtp" not in dev.connections:
                    return "attention", ("On the phone, choose \"File transfer\" for USB (pull down from the top of "
                                         "the screen and tap the USB notification).")
                if not self.mtp_ready(dev):
                    return "attention", "Unlock the phone so its photos can be read."
        if dev.kind == "gopro" and "http" in needs and not ({"usb", "wifi"} & set(dev.connections)):
            return "attention", "On the GoPro, set Preferences > Connections > USB Connection to GoPro Connect."
        return "ready", ""

    def phone_locked(self, dev: Device) -> bool:
        """Best effort: the keyguard flags in `dumpsys window policy` (they differ between Android versions)."""
        from ..android.adbx import Device as AdbDevice
        a = AdbDevice(dev.id)
        txt = a.read("dumpsys window policy") or a.read("dumpsys window")
        return bool(re.search(r"\b(mShowingLockscreen|mDreamingLockscreen|isKeyguardShowing|mKeyguardShowing|"
                              r"mInputRestricted)=true\b", txt))

    def mtp_ready(self, dev: Device) -> bool:
        """A locked phone in file-transfer mode shows no storage."""
        cd = dev.raw.get("mtp")
        if cd is None or getattr(cd, "backend", "gvfs") != "gvfs":
            return True
        try:
            from ..devices import camera
            return bool(camera.CameraSource.from_device(cd, Ctx(log=lambda m: None)).storages())
        except Exception:                                  # noqa: BLE001
            return False

    # -- sources ----
    def import_source(self, dev: Device, ctx: Ctx, task: dict):
        from ..devices import storage
        if dev.fake:
            if not dev.path:
                raise BadInput("to preview an import on a made-up device, give its folder (--path)")
            src = storage.StorageSource(dev.path, id=dev.id, label=dev.label or dev.id)
            if not src._dirs():
                src.whole_card = True
            return src
        if dev.kind == "card":
            d = dev.raw["card"]
            vol = card_volume(d)
            if vol is None:
                raise BadInput(f"{dev.label} has no volume that can be read")
            where = (vol.get("mounts") or [None])[0]
            if not where:
                # Mounting changes nothing on the card, so it happens in a preview too (as in the CLI).
                where = storage.mount(Ctx(log=ctx.log), vol.get("block") or vol["device"])
            src = storage.StorageSource(where, id=vol.get("uuid") or None, label=vol.get("label") or d.get("label"))
            if not src._dirs():
                ctx.log(f"{dev.label} has no DCIM or other camera folder: importing every photo and video on it")
                src.whole_card = True
            return src
        cd = dev.raw.get("mtp") or dev.raw.get("camera")
        if cd is not None:
            from ..devices import camera
            return camera.CameraSource.from_device(cd, ctx)
        if dev.kind == "gopro":
            from ..devices import gopro
            g = dev.raw["gopro"]
            return gopro.GoProSource(gopro.GoPro(g["address"], ctx), include_proxies=bool(task.get("proxies")),
                                     ctx=ctx)
        raise BadInput("importing from a phone over USB debugging isn't supported: set the phone's USB mode to File "
                       "transfer")

    def gopro(self, dev: Device, ctx: Ctx):
        from ..devices import gopro
        g = dev.raw.get("gopro")
        if not g:
            raise BadInput("the GoPro isn't in GoPro Connect mode (USB or Wi-Fi)")
        return gopro.GoPro(g["address"], ctx)

    # -- actions ----
    def phone_backup(self, dev: Device, ctx: Ctx, task: dict) -> dict:
        from ..android import backup
        opts = {"only": ",".join(_norm_list(task.get("only")) or []), "skip": ",".join(_norm_list(task.get("skip")) or []),
                "dest": task.get("dest")}
        return backup.run(ctx, "pull", dev.id, opts)

    def set_clock(self, dev: Device, ctx: Ctx) -> dict:
        if dev.kind == "gopro":
            return self.gopro(dev, ctx).set_datetime()
        from ..devices import camera
        cd = dev.raw.get("camera")
        if cd is None:
            raise BadInput("set_clock works for GoPros and cameras")
        if cd.backend == "wpd":
            raise BadInput("the camera clock goes through gphoto2, which Windows Portable Devices doesn't offer")
        g = camera.GPhoto2(cd.usb_port, ctx)
        if cd.backend == "gvfs" and cd.mounted:
            ctx.log(f"releasing {cd.label} from the file manager so gphoto2 can reach it")
            camera.unmount(cd, ctx)
        return {"set": g.set_clock()}

    def gopro_preset(self, dev: Device, ctx: Ctx, task: dict) -> dict:
        from ..devices import gopro
        name = task["preset"]
        if name in {p["id"] for p in gopro.PRESETS}:
            target = gopro.preset_changes(name)
        else:
            p = Path(name).expanduser()
            if not p.is_file():
                p = home() / "gopro-presets" / (name if name.endswith(".json") else name + ".json")
            target = gopro.load_profile(str(p))
        return gopro.apply(self.gopro(dev, ctx), ctx, target, label=Path(name).stem)

    def screenshot(self, dev: Device, ctx: Ctx) -> str:
        from ..android import maint
        from ..android.adbx import Device as AdbDevice
        if ctx.dry_run:
            ctx.log("[dry-run] would save a screenshot of the phone's screen")
            return ""
        return str(maint.screenshot(AdbDevice(dev.id, ctx)))

    def apk_backup(self, dev: Device, ctx: Ctx, task: dict) -> dict:
        """Every user app's APK(s) into the APK library (<library>/<package>/<versionCode>/), skipping versions
        already there. Read-only for the phone."""
        from ..android import apps
        from ..android.adbx import Device as AdbDevice
        lib = Path(task.get("dest") or (read_json(config_dir() / "gui.json", {}) or {}).get("apk_folder")
                   or home() / "apks").expanduser()
        a = AdbDevice(dev.id, ctx)
        rows = [r for r in apps.list_apps(a) if not r["system"] and r["state"] in ("enabled", "disabled")]
        saved = skipped = files = size = 0
        for r in rows:
            if ctx.cancelled():
                break
            target = lib / r["package"] / str(r.get("version_code") or "unknown")
            if target.is_dir() and any(target.glob("*.apk")):
                skipped += 1
                continue
            got = apps.save_apk(a, r["package"], ctx, dest=target)
            if got:
                saved += 1
                files += len(got)
                size += sum(Path(f).stat().st_size for f in got)
        ctx.log(f"{len(rows)} user app(s): {saved} saved, {skipped} already in {lib}")
        return {"files": files, "bytes": size, "detail": f"{saved} saved, {skipped} already there"}

    def eject(self, dev: Device, ctx: Ctx) -> dict:
        if dev.fake:
            ctx.log(f"[dry-run] would eject {dev.label}")
            return {}
        if dev.kind == "card":
            from ..devices import storage
            return storage.eject(ctx, dev.raw["card"]["drive"])
        cd = dev.raw.get("mtp") or dev.raw.get("camera")
        if cd is not None and getattr(cd, "backend", "") == "gvfs":
            from ..devices import camera
            if ctx.dry_run:
                ctx.log(f"[dry-run] would release {cd.label} from the file manager")
            elif cd.mount is not None:
                camera.unmount(cd, ctx)
                ctx.log(f"released {cd.label}: safe to unplug")
            return {}
        ctx.log("nothing to eject: safe to unplug")
        return {}

    # -- file tools imported on first use (tests swap in fakes) ----
    def optional(self, name: str):
        try:
            return importlib.import_module(f"..library.{name}", __package__)
        except ImportError:
            return None


@dataclass
class TaskEnv:
    device: Device
    ctx: Ctx
    ops: Ops
    rule: dict
    state: dict                                       # shared by the tasks of one run: imported files, ejected


def _t_import(env: TaskEnv, task: dict) -> dict:
    from ..library import media
    dev, ctx = env.device, env.ctx
    src = env.ops.import_source(dev, ctx, task)
    dest = Path(task.get("dest") or TASKS["import"]["options"]["dest"]["default"]).expanduser()
    plan = media.plan_import(src, dest, layout=task.get("layout") or media.DEFAULT_LAYOUT,
                             kinds=_norm_list(task.get("kinds")) or None)
    verify = task.get("verify", True) is not False
    delete = bool(task.get("delete_after")) and verify and env.rule.get("allow_delete_after") is True
    if delete and not src.can_delete():
        ctx.log(f"{src.label} doesn't allow deleting: importing without deleting")
        delete = False
    sm = plan.summary()
    ctx.log(f"{sm['source']} -> {sm['library']}: {sm['copy']} new file(s), {sm['duplicate']} already in the library, "
            f"{sm['imported']} imported earlier")
    res = media.run_import(plan, ctx, verify=verify, delete_after=delete, confirm_delete=delete and not ctx.dry_run)
    failed = {f["id"] for f in res["failed"]}
    if not ctx.dry_run:
        env.state.setdefault("imported", []).extend(
            dest / e.target for e in plan.entries if e.action == "copy" and e.item.id not in failed
            and (dest / e.target).exists())
    n = len(res["would_copy"]) if ctx.dry_run else res["copied"]
    detail = (f"would copy {n}" if ctx.dry_run else f"copied {n}") + f", {res['duplicates'] + res['skipped']} " \
        "already there" + (f", {res['deleted']} deleted from the device" if delete and not ctx.dry_run else "") \
        + (f", {len(res['failed'])} failed" if res["failed"] else "")
    out = {"files": n, "bytes": res["bytes"] if not ctx.dry_run else sum(max(w["size"], 0) for w in res["would_copy"]),
           "detail": detail}
    if res["failed"]:
        out.update(ok=False, message=f"{len(res['failed'])} file(s) couldn't be imported: {res['failed'][0]['error']}")
    if res.get("cancelled"):
        out.update(ok=False, message="stopped before the end; it continues next time")
        return out
    # The app's Import page stores its "after import" GoPro switches on the import task itself; honour them here
    # unless the rule also has the stand-alone task (which then does the work, once).
    dos = {t.get("do") for t in env.rule.get("tasks") or [] if isinstance(t, dict)}
    for key, fn in (("merge_chapters", _t_merge_chapters), ("gpx", _t_gpx)):
        if task.get(key) and key not in dos:
            try:
                r = fn(env, {})
            except TaskUnavailable as e:
                r = {"ok": False, "message": str(e)}
            except Exception as e:                                 # the import itself succeeded; report, don't fail it
                r = {"ok": False, "message": f"{key}: {e}"}
            out["detail"] += f"; {r.get('detail') or r.get('message', '')}"
            if r.get("ok") is False:
                out.update(ok=False, message=r.get("message") or f"{key} failed")
    return out


def _cap(text: str) -> str:
    """Upper-case the first letter only ('SD card…' stays 'SD card…', 'any…' becomes 'Any…')."""
    return text[:1].upper() + text[1:]


def _t_backup(env, task):
    r = env.ops.phone_backup(env.device, env.ctx, task)
    return {"detail": "preview of the existing backup" if env.ctx.dry_run else "backup finished", "rc": (r or {}).get("rc")}


def _t_set_clock(env, task):
    env.ops.set_clock(env.device, env.ctx)
    return {"detail": "clock would be set" if env.ctx.dry_run else "clock set to this computer's time"}


def _t_gopro_preset(env, task):
    r = env.ops.gopro_preset(env.device, env.ctx, task) or {}
    out = {"detail": f"{len(r.get('done', []))} setting(s) changed, {len(r.get('skipped', []))} skipped"}
    if r.get("failed"):
        out.update(ok=False, message=f"{len(r['failed'])} setting(s) were refused by the camera")
    return out


def _t_screenshot(env, task):
    p = env.ops.screenshot(env.device, env.ctx)
    return {"detail": p or "would take a screenshot", "files": 1 if p else 0}


def _t_apk_backup(env, task):
    return env.ops.apk_backup(env.device, env.ctx, task) or {}


def _imported_or_note(env, what: str):
    """The files this run's import tasks copied (gpx / merge_chapters work on those), or a result saying why not."""
    files = list(env.state.get("imported", []))
    if files:
        return files, None
    if env.ctx.dry_run:
        env.ctx.log(f"[dry-run] would {what} for the GoPro videos this run imports")
        return [], {"detail": f"would {what} after the import"}
    return [], {"detail": "no new videos in this run"}


def _t_gpx(env, task):
    """gpmf.export_gpx_for on the videos just imported: one .gpx per GoPro recording."""
    mod = env.ops.optional("gpmf")
    if mod is None or not hasattr(mod, "export_gpx_for"):
        raise TaskUnavailable("GoPro GPS export isn't available yet (gpmf.py)")
    files, note = _imported_or_note(env, "export GPS tracks")
    if note:
        return note
    dest = Path(task["dest"]).expanduser() if task.get("dest") else None
    if dest and not env.ctx.dry_run:
        dest.mkdir(parents=True, exist_ok=True)
    res = mod.export_gpx_for(files, dest=dest, csv=bool(task.get("csv")), ctx=env.ctx)
    written = [r for r in res if r.get("status") == "written"]
    errors = [r for r in res if r.get("status") == "error"]
    out = {"files": len(written), "detail": f"{len(written)} GPX file(s) written"
           + (f", {len(res) - len(written) - len(errors)} recording(s) without GPS" if len(res) > len(written) + len(errors)
              else "")}
    if errors:
        out.update(ok=False, message=f"{len(errors)} recording(s) failed: {errors[0].get('message', '')}")
    return out


def _t_merge_chapters(env, task):
    """chapters.plan_merges + merge_all on the videos just imported: one joined file per multi-chapter recording,
    chapters kept."""
    mod = env.ops.optional("chapters")
    if mod is None or not hasattr(mod, "plan_merges"):
        raise TaskUnavailable("joining GoPro chapters isn't available yet (chapters.py)")
    files, note = _imported_or_note(env, "join video chapters")
    if note:
        return note
    dest = Path(task["dest"]).expanduser() if task.get("dest") else None
    if dest and not env.ctx.dry_run:
        dest.mkdir(parents=True, exist_ok=True)
    plans = mod.plan_merges(files, out_dir=dest)
    if not plans:
        return {"detail": "no recording with several chapters"}
    res = mod.merge_all(plans, env.ctx)
    merged = [r for r in res if r.get("status") == "merged"]
    failed = [r for r in res if r.get("status") in ("failed", "cancelled")]
    skipped = [r for r in res if r.get("status") == "skipped"]
    out = {"files": len(merged), "bytes": sum(int(r.get("size") or 0) for r in merged),
           "detail": (f"would join {len(res)}" if env.ctx.dry_run else f"{len(merged)} video(s) joined")
           + (f", {len(skipped)} skipped ({skipped[0].get('error', '')})" if skipped else "")}
    if failed:
        out.update(ok=False, message=f"{len(failed)} join(s) failed: {failed[0].get('error', failed[0].get('status'))}")
    return out


def _t_eject(env, task):
    env.state["ejecting"] = True
    env.ops.eject(env.device, env.ctx)
    env.state["ejected"] = not env.ctx.dry_run
    return {"detail": "would eject" if env.ctx.dry_run else "safe to unplug"}


TASK_FUNCS: dict[str, Callable[[TaskEnv, dict], dict]] = {
    "import": _t_import, "backup": _t_backup, "set_clock": _t_set_clock, "gopro_preset": _t_gopro_preset,
    "screenshot": _t_screenshot, "apk_backup": _t_apk_backup, "gpx": _t_gpx, "merge_chapters": _t_merge_chapters,
    "eject": _t_eject,
}


def describe_task(task: dict) -> str:
    do = task.get("do", "?")
    spec = TASKS.get(do)
    if spec is None:
        return do
    bits = []
    if do == "import":
        bits.append(f"to {task.get('dest') or spec['options']['dest']['default']}")
        if task.get("kinds"):
            bits.append(f"({', '.join(_norm_list(task['kinds']))})")
        if task.get("delete_after"):
            bits.append("then delete the verified originals")
    elif do == "backup" and (task.get("only") or task.get("skip")):
        bits.append(f"({'only ' + ', '.join(_norm_list(task['only'])) if task.get('only') else ''}"
                    f"{'; ' if task.get('only') and task.get('skip') else ''}"
                    f"{'not ' + ', '.join(_norm_list(task['skip'])) if task.get('skip') else ''})")
    elif do == "gopro_preset":
        bits.append(f"\"{task.get('preset')}\"")
    return " ".join([spec["label"]] + bits)


def describe_rule(rule: dict) -> str:
    """One sentence for a person: 'Any SD card or USB drive (any way): Import photos and videos to ~/Pictures, then
    Eject (safe to unplug).'"""
    m = rule.get("match") or {}
    kind = KIND_NAMES.get(m.get("kind"), m.get("kind") or "?")
    who = f"Any {kind}" if m.get("id") == "*" else f"{_cap(kind)} {m.get('id')}"
    conn = CONNECTION_NAMES.get(m.get("connection") or "any", m.get("connection"))
    tasks = [describe_task(t) for t in rule.get("tasks") or [] if isinstance(t, dict)]
    return f"{who} ({conn}): " + ", then ".join(tasks) + "."


# ---- run log ---------------------------------------------------------------------------------------------------
def runs_path() -> Path:
    return home() / "autorun-runs.jsonl"


class RunLog:
    """The last RUNS_MAX runs, one JSON object per line, oldest first."""

    def __init__(self, path=None, cap: int = RUNS_MAX):
        self.path = Path(path) if path else runs_path()
        self.cap = cap
        self._lock = threading.Lock()

    def append(self, rec: dict) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
            lines = self.path.read_text(encoding="utf-8").splitlines()
            if len(lines) > self.cap:
                tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
                tmp.write_text("\n".join(lines[-self.cap:]) + "\n", encoding="utf-8")
                os.replace(tmp, self.path)

    def recent(self, n: int = 20) -> list[dict]:
        """Newest first."""
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        out = []
        for ln in reversed(lines):
            try:
                out.append(json.loads(ln))
            except ValueError:
                continue
            if len(out) >= n:
                break
        return out


def recent_runs(n: int = 20) -> list[dict]:
    return RunLog().recent(n)


# ---- runner ----------------------------------------------------------------------------------------------------
class Conn:
    """One connection of one device: from plug-in to unplug."""

    def __init__(self, dev: Device):
        self.id = uuid.uuid4().hex[:10]
        self.device = dev
        self.key = dev.key
        self.rule: dict | None = None
        self.gone = False
        self.changed = threading.Event()
        self.thread: threading.Thread | None = None
        self.state: dict = {}
        self.result: dict | None = None
        self.finished = False
        self.since = time.monotonic()


class Runner:
    """Decides what runs when, and runs it. on_devices() gets the full list of connected devices after every change
    (from the Watcher, on the main loop); arrivals start a worker thread for their rule, removals end the
    connection. Status goes to an indicator.Status, finished runs to the RunLog."""

    def __init__(self, status: indicator.Status | None = None, *, ops: Ops | None = None, runlog: RunLog | None = None,
                 rules=None, dry_run: bool = False, settle_s: float = SETTLE_S, poll_s: float = POLL_S,
                 done_linger_s: float = DONE_LINGER_S, error_linger_s: float = ERROR_LINGER_S,
                 log: Callable[[str], None] | None = None, paused: bool | None = None):
        self.status = status or indicator.Status()
        self.ops = ops or Ops()
        self.runlog = runlog or RunLog()
        self._rules = rules                            # None: read automations.json at every arrival
        self.dry_run = dry_run
        self.settle_s, self.poll_s = settle_s, poll_s
        self.done_linger_s, self.error_linger_s = done_linger_s, error_linger_s
        self.log = log or (lambda m: None)
        self.conns: dict[str, Conn] = {}
        self.workers: dict[str, Conn] = {}            # key -> the newest connection whose worker hasn't ended
        self._ctxs: set = set()                       # the Ctx of every task running now (shutdown cancels them)
        self.lingering: dict[str, threading.Timer] = {}
        self._lock = threading.RLock()
        self.paused = paused if paused is not None else is_paused()
        self.status.set_paused(self.paused)
        self.stopping = False

    # -- rules ----
    def rules(self) -> list[dict]:
        if self._rules is not None:
            return self._rules() if callable(self._rules) else self._rules
        ok, bad = load_rules()
        for rid, errs in bad.items():
            self.log(f"rule {rid} refused: {'; '.join(errs)}")
        return ok

    def set_paused(self, paused: bool) -> None:
        self.paused = bool(paused)
        self.status.set_paused(self.paused)

    # -- devices ----
    def on_devices(self, devices: list[Device]) -> None:
        now = {d.key: d for d in devices}
        with self._lock:
            for key in [k for k in self.conns if k not in now]:
                self._removed(self.conns.pop(key))
            for key, dev in now.items():
                c = self.conns.get(key)
                if c is None:
                    self._arrived(dev)
                else:
                    c.device = dev
                    c.changed.set()
                    if c.rule is None and c.thread is None:
                        self.status.set(key, "idle", "No automation for this device", dev.label)

    def _arrived(self, dev: Device) -> None:
        c = Conn(dev)
        self.conns[dev.key] = c
        for k in list(self.lingering):                 # a new device: the old green/red light has done its job
            self.lingering.pop(k).cancel()
            if k not in self.conns:
                self.status.remove(k)
        if self.paused:
            self.log(f"{dev.label} connected; automations are paused")
            self.status.set(dev.key, "idle", "Automations are paused", dev.label)
            return
        try:
            rule = match_rule(self.rules(), dev)
        except Exception as e:                         # noqa: BLE001  (a broken rules file: say so, keep going)
            self.log(f"couldn't read the automations: {e}")
            rule = None
        if rule is None:
            self.status.set(dev.key, "idle", "No automation for this device", dev.label)
            return
        c.rule = copy.deepcopy(rule)
        self.log(f"{dev.label} ({dev.kind} {dev.id}, {dev.connection}) connected: rule \"{rule.get('name') or rule.get('id')}\"")
        self.status.set(dev.key, "waiting", "Getting ready…", self._label(c))
        prev = self.workers.get(dev.key)              # unplugged and back while its last run is still ending
        c.thread = threading.Thread(target=self._work, args=(c, prev), name=f"autorun-{dev.key}", daemon=True)
        self.workers[dev.key] = c
        c.thread.start()

    def _removed(self, c: Conn) -> None:
        c.gone = True
        c.changed.set()
        self.log(f"{c.device.label} disconnected")
        if c.thread is not None and not c.finished:
            return                                     # the worker decides what the light says when it ends
        self._after_gone(c)

    def _after_gone(self, c: Conn) -> None:
        if self.conns.get(c.key) not in (None, c):
            return                                     # already plugged in again: its new connection owns the light
        res = c.result or {}
        if res.get("result") == "ok" and c.state.get("ejected"):
            self._linger(c.key, self.done_linger_s)
        elif res and res.get("result") != "ok" and res.get("unplugged"):
            self._linger(c.key, self.error_linger_s)
        else:
            self.status.remove(c.key)

    def _linger(self, key: str, seconds: float) -> None:
        if seconds <= 0:
            self.status.remove(key)
            return

        def clear():
            with self._lock:
                if self.lingering.pop(key, None) is not None and key not in self.conns:
                    self.status.remove(key)
        t = threading.Timer(seconds, clear)
        t.daemon = True
        with self._lock:
            old = self.lingering.pop(key, None)
            if old:
                old.cancel()
            self.lingering[key] = t
        t.start()

    @staticmethod
    def _label(c: Conn) -> str:
        return (c.rule or {}).get("name") or c.device.label or c.device.id

    # -- one run ----
    def _work(self, c: Conn, prev: Conn | None = None) -> None:
        try:
            if prev is not None and prev.thread is not None and prev.thread.is_alive():
                # never two runs of one device at once (two imports, two backups): the old one stops after its
                # current task (it sees the unplug), then this one starts
                self.status.set(c.key, "waiting", "Finishing the previous run…", self._label(c))
                prev.thread.join()
                self.status.set(c.key, "waiting", "Getting ready…", self._label(c))
            c.result = self.execute(c)
        except Exception as e:                         # noqa: BLE001  (never let a run take the service down)
            self.log(f"run for {c.device.label} crashed: {e}\n{traceback.format_exc(limit=4)}")
            self.status.set(c.key, "error", f"Internal error: {e}", self._label(c))
            c.result = {"result": "error", "message": str(e)}
        finally:
            with self._lock:
                c.finished = True
                if self.workers.get(c.key) is c:
                    del self.workers[c.key]
                if c.gone:
                    self._after_gone(c)

    def execute(self, c: Conn, *, write_log: bool = True, wait: bool = True) -> dict:
        """Wait until the device is ready, run the rule's tasks in order, record the run. Returns the record."""
        rule, label = c.rule or {}, self._label(c)
        dry = bool(self.dry_run or rule.get("dry_run"))
        t0, started = time.monotonic(), now_iso()
        lines: collections.deque = collections.deque(maxlen=60)

        def log(m):
            for ln in str(m).splitlines() or [""]:
                lines.append(ln[:300])
                self.log(f"  [{label}] {ln}")
        rec = {"id": uuid.uuid4().hex[:12], "ts": started, "device": {**c.device.as_dict(), "connection": c.device.connection},
               "rule": {"id": rule.get("id"), "name": rule.get("name")}, "dry_run": dry, "conn": c.id, "tasks": []}

        def finish(result, message, state, **extra):
            rec.update(result=result, message=message, ended=now_iso(), duration_s=round(time.monotonic() - t0, 1),
                       bytes=sum(t.get("bytes") or 0 for t in rec["tasks"]),
                       files=sum(t.get("files") or 0 for t in rec["tasks"]), log=list(lines), **extra)
            if write_log:
                try:
                    self.runlog.append(rec)
                except OSError as e:
                    self.log(f"couldn't write the run log: {e}")
            self.status.set(c.key, state, message, label)
            return rec

        # 1. settle (a phone's adb and MTP connections arrive a moment apart), then readiness
        if wait and self.settle_s > 0:
            c.changed.wait(self.settle_s)
        needs = set()
        for t in rule.get("tasks") or []:
            needs |= task_needs(t, c.device.kind)
        wait_s = 60 * float(rule.get("wait_minutes", WAIT_MINUTES)) if wait else 0
        deadline = time.monotonic() + wait_s
        while True:
            if c.gone:
                return finish("error", "Unplugged before it was ready", "error", unplugged=True)
            if self.stopping:
                return finish("error", "The background service stopped", "error")
            st, msg = self.ops.readiness(c.device, needs, rule.get("wait_unlock", True))
            if st == "ready":
                break
            if st == "error" or time.monotonic() >= deadline:
                log(msg)
                return finish("error", msg if st == "error" else f"Gave up waiting: {msg}" if wait
                              else f"Not ready: {msg}", "error")
            self.status.set(c.key, st, msg, label)
            c.changed.clear()
            c.changed.wait(min(self.poll_s, max(0.05, deadline - time.monotonic())))

        # 2. the tasks
        tasks = rule.get("tasks") or []
        n = len(tasks)
        ctx_state: dict = {}
        c.state = ctx_state
        first_error = ""
        for i, task in enumerate(tasks, 1):
            spec = TASKS.get(task.get("do"), {})
            if self.stopping:
                first_error = first_error or "The background service stopped"
                break
            if c.gone and not ctx_state.get("ejecting"):
                rec["tasks"].append({"do": task.get("do"), "status": "skipped", "ok": False,
                                     "message": "the device was unplugged"})
                first_error = first_error or "Unplugged before it finished"
                return finish("error", first_error, "error", unplugged=True)
            self.status.set(c.key, "working", f"{spec.get('label', task.get('do'))}… ({i} of {n})"
                            + (" — preview" if dry else ""), label)
            log(f"{'[preview] ' if dry else ''}task {i}/{n}: {describe_task(task)}")
            r = self.run_task(c, task, dry, log, ctx_state)
            rec["tasks"].append(r)
            if not r["ok"]:
                first_error = first_error or f"{spec.get('label', task.get('do'))}: {r['message']}"
                if rule.get("stop_on_error"):
                    break
            if self.stopping:                          # its task was cancelled: whatever it returned, not done
                first_error = first_error or "The background service stopped"
                break
        if first_error:
            return finish("error", first_error, "error", unplugged=c.gone and not ctx_state.get("ejecting"))
        if dry:
            return finish("ok", "Preview finished: nothing was changed", "done")
        return finish("ok", "Done: safe to unplug" if ctx_state.get("ejected") or c.device.kind != "card"
                      else "Done", "done")

    def run_task(self, c: Conn, task: dict, dry: bool, log, shared: dict) -> dict:
        """One task in its own thread with a timeout. Never raises."""
        do = task.get("do")
        fn = TASK_FUNCS.get(do)
        timeout = float(task.get("timeout") or TASKS.get(do, {}).get("timeout", 3600))
        job = types.SimpleNamespace(procs=[])
        ctx = Ctx(log=log, dry_run=dry, job=job)
        env = TaskEnv(c.device, ctx, self.ops, c.rule or {}, shared)
        box: dict = {}
        t0 = time.monotonic()
        with self._lock:
            self._ctxs.add(ctx)
            if self.stopping:                          # shutdown began between the check and here
                ctx.cancel_event.set()

        def body():
            try:
                box["res"] = fn(env, task) or {}
            except TaskUnavailable as e:
                box["err"], box["status"] = str(e), "unavailable"
            except Exception as e:                     # noqa: BLE001
                box["err"] = str(e) or type(e).__name__
                if not isinstance(e, BadInput):
                    box["tb"] = traceback.format_exc(limit=4)
        if fn is None:
            box["err"] = f"unknown task {do!r}"
        else:
            th = threading.Thread(target=body, name=f"task-{do}", daemon=True)
            th.start()
            th.join(timeout)
            if th.is_alive():
                _cancel(ctx)
                th.join(15)
                box.clear()
                box["err"], box["status"] = f"took longer than {timeout:.0f} s and was stopped", "timeout"
        with self._lock:
            self._ctxs.discard(ctx)
        res = box.get("res") or {}
        ok = "err" not in box and res.get("ok", True) is not False
        out = {"do": do, "ok": ok, "status": box.get("status") or ("ok" if ok else "failed"),
               "message": box.get("err") or res.get("message") or res.get("detail") or "",
               "duration_s": round(time.monotonic() - t0, 1), "bytes": int(res.get("bytes") or 0),
               "files": int(res.get("files") or 0)}
        if res.get("detail"):
            out["detail"] = res["detail"]
        log(("ok: " if ok else "FAILED: ") + out["message"])
        if box.get("tb"):
            log(box["tb"])
        return out

    # -- helpers ----
    def wait_idle(self, timeout: float = 30) -> bool:
        """Tests and shutdown: wait for every running worker (also those of devices already unplugged)."""
        end = time.monotonic() + timeout
        with self._lock:
            conns = list(self.conns.values()) + list(self.workers.values())
        for c in conns:
            if c.thread is not None:
                c.thread.join(max(0.0, end - time.monotonic()))
        return all(c.thread is None or not c.thread.is_alive() for c in conns)

    def shutdown(self, wait: float = 0) -> bool:
        """Stop: no new task starts, running ones are cancelled (an import stops between files, ffmpeg is
        terminated), workers waiting for a device give up. With wait > 0, waits that long for them to end, so
        nothing is cut off half-way by the process exiting. Returns True if every worker ended."""
        self.stopping = True
        with self._lock:
            for t in self.lingering.values():
                t.cancel()
            self.lingering.clear()
            ctxs = list(self._ctxs)
            conns = list(self.conns.values()) + list(self.workers.values())
        for ctx in ctxs:
            _cancel(ctx)
        for c in conns:
            c.changed.set()
        return self.wait_idle(wait) if wait > 0 else True


def _cancel(ctx: Ctx) -> None:
    """Cancel a running task: its cancel flag, and SIGTERM to the programs it started (ffmpeg...)."""
    ctx.cancel_event.set()
    for p in list(getattr(ctx.job, "procs", None) or []):
        try:
            p.terminate()
        except OSError:
            pass


def preview(rule: dict, dev: Device, *, ops: Ops | None = None, log=None) -> dict:
    """`rules test`: run a rule once against one device as a dry run, without waiting for readiness and without
    writing the run log. Returns the run record (its "message" says why it couldn't run, if it couldn't)."""
    r = Runner(indicator.Status(), ops=ops, runlog=RunLog(os.devnull), rules=[rule], dry_run=True, settle_s=0,
               log=log or (lambda m: None), paused=False)
    c = Conn(dev)
    c.rule = copy.deepcopy(rule)
    return r.execute(c, write_log=False, wait=False)


# ---- hotplug: GTK-free (the desktop app's Hotplug equivalent, usable from it too) --------------------------------
USB_NET_DRIVERS = ("cdc_ncm", "rndis_host", "cdc_ether")      # a GoPro in GoPro Connect mode (gopro.USB_DRIVERS)
UDISKS = "org.freedesktop.UDisks2"


def _read(path) -> str:
    try:
        return Path(path).read_text().strip()
    except OSError:
        return ""


def _if_addr(ifname: str) -> str:
    """IPv4 address of one interface (Linux SIOCGIFADDR), "" if none."""
    if fcntl is None:
        return ""
    import socket
    import struct
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as so:
        try:
            raw = fcntl.ioctl(so.fileno(), 0x8915, struct.pack("256s", ifname[:15].encode()))
        except OSError:
            return ""
    return socket.inet_ntoa(raw[20:24])


class Probe:
    """Cheap "could such a device be here?" checks (sysfs, the volume monitor), so storage / camera / gopro are only
    imported and scanned when it's worth it. Same rules as the desktop app's Hotplug."""

    @staticmethod
    def cards_possible() -> bool:
        if not sys.platform.startswith("linux"):
            return True
        try:
            names = os.listdir("/sys/block")
        except OSError:
            return True
        for n in names:
            if n.startswith(("loop", "zram", "ram", "dm-", "md", "sr", "nbd", "nvme")):
                continue
            if n.startswith("mmcblk") or _read(f"/sys/block/{n}/removable") == "1" or \
                    "/usb" in os.path.realpath(f"/sys/block/{n}"):
                return True
        return False

    @staticmethod
    def cameras_possible(monitor) -> bool:
        roots = []
        for v in monitor.get_volumes():
            r = v.get_activation_root()
            roots.append(r.get_uri() if r else "")
        roots += [m.get_root().get_uri() for m in monitor.get_mounts()]
        return any(r.startswith(("gphoto2://", "mtp://")) for r in roots)

    @staticmethod
    def gopro_possible() -> bool:
        if not sys.platform.startswith("linux"):
            return True
        try:
            names = os.listdir("/sys/class/net")
        except OSError:
            return False
        for n in names:
            if os.path.basename(os.path.realpath(f"/sys/class/net/{n}/device/driver")) in USB_NET_DRIVERS:
                return True
            a = _if_addr(n)
            if a.startswith("10.5.5.") or re.match(r"^172\.2\d\.1\d\d\.", a):
                return True
        return False


# ---- main loops ------------------------------------------------------------------------------------------------
class GLibLoop:
    def __init__(self):
        from gi.repository import GLib
        self.GLib = GLib
        self.loop = GLib.MainLoop()

    def timeout_add(self, ms: int, fn) -> int:
        return self.GLib.timeout_add(int(ms), fn)

    def idle_add(self, fn) -> int:
        return self.GLib.idle_add(lambda: (fn(), False)[1])

    def source_remove(self, sid) -> None:
        try:
            self.GLib.source_remove(sid)
        except Exception:                              # noqa: BLE001
            pass

    def run(self) -> None:
        self.loop.run()

    def quit(self) -> None:
        self.loop.quit()

    def on_signals(self, fn) -> None:
        if os.name == "nt":
            signal.signal(signal.SIGINT, lambda *_: self.idle_add(fn))
            return
        for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            self.GLib.unix_signal_add(self.GLib.PRIORITY_HIGH, s, lambda *_: (fn(), False)[1])


class PyLoop:
    """The same calls without PyGObject: one queue, timers are threads that post to it. GLib semantics: a timeout
    callback that returns True runs again."""

    def __init__(self):
        self.q: queue.Queue = queue.Queue()
        self._ids = 0
        self._timers: dict[int, threading.Timer] = {}
        self._running = False
        self._lock = threading.Lock()

    def timeout_add(self, ms: int, fn) -> int:
        with self._lock:
            self._ids += 1
            sid = self._ids
        self._arm(sid, ms, fn)
        return sid

    def _arm(self, sid, ms, fn):
        def fire():
            self.q.put(lambda: self._tick(sid, ms, fn))
        t = threading.Timer(ms / 1000, fire)
        t.daemon = True
        with self._lock:
            self._timers[sid] = t
        t.start()

    def _tick(self, sid, ms, fn):
        with self._lock:
            if sid not in self._timers:
                return
        if fn():
            self._arm(sid, ms, fn)
        else:
            with self._lock:
                self._timers.pop(sid, None)

    def idle_add(self, fn) -> int:
        self.q.put(fn)
        return 0

    def source_remove(self, sid) -> None:
        with self._lock:
            t = self._timers.pop(sid, None)
        if t:
            t.cancel()

    def run(self) -> None:
        self._running = True
        while self._running:
            fn = self.q.get()
            if fn is None:
                break
            try:
                fn()
            except Exception:                          # noqa: BLE001
                traceback.print_exc()

    def quit(self) -> None:
        self._running = False
        self.q.put(None)

    def pump(self, timeout: float = 0.0) -> int:
        """Tests: run what's queued (waiting up to `timeout` for the first item). Returns how many ran."""
        n = 0
        try:
            fn = self.q.get(timeout=timeout) if timeout else self.q.get_nowait()
        except queue.Empty:
            return 0
        while fn is not None:
            fn()
            n += 1
            try:
                fn = self.q.get_nowait()
            except queue.Empty:
                break
        return n

    def on_signals(self, fn) -> None:
        for s in (signal.SIGTERM, signal.SIGINT):
            signal.signal(s, lambda *_: self.idle_add(fn))


def make_loop():
    try:
        import gi
        gi.require_version("GLib", "2.0")
        return GLibLoop()
    except (ImportError, ValueError):
        return PyLoop()


# ---- watcher ---------------------------------------------------------------------------------------------------
class Watcher:
    """Collects what the sources report (per family: adb, cameras, cards, gopros) and hands the merged device list to
    on_devices() on the main loop. Sources are pluggable; tests inject fake ones or call emit() directly."""
    FAMILIES = ("adb", "cameras", "cards", "gopros")

    def __init__(self, on_devices: Callable[[list], None], loop=None, sources=None, log=None):
        self.on_devices = on_devices
        self.loop = loop or make_loop()
        self.log = log or (lambda m: None)
        self.raw: dict[str, list] = {f: [] for f in self.FAMILIES}
        self.sources = default_sources() if sources is None else list(sources)
        self._debounce: dict[str, int] = {}
        self._scans: dict[str, int] = {}               # family -> number of the newest scan started / applied
        self._applied: dict[str, int] = {}
        self.stopped = False

    def start(self) -> None:
        for s in self.sources:
            try:
                s.start(self)
            except Exception as e:                     # noqa: BLE001  (one missing backend doesn't stop the rest)
                self.log(f"{type(s).__name__} not watching: {e}")

    def stop(self) -> None:
        self.stopped = True
        for s in self.sources:
            try:
                s.stop()
            except Exception:                          # noqa: BLE001
                pass
        for sid in self._debounce.values():
            self.loop.source_remove(sid)
        self._debounce.clear()

    def emit(self, family: str, items) -> None:
        """From any thread."""
        items = list(items)
        self.loop.idle_add(lambda: self.set(family, items))

    def set(self, family: str, items) -> None:
        """On the main loop."""
        if self.stopped:
            return
        self.raw[family] = list(items)
        self.on_devices(self.devices())

    def devices(self) -> list[Device]:
        return merge_devices(self.raw["adb"], self.raw["cameras"], self.raw["cards"], self.raw["gopros"])

    def later(self, key: str, ms: int, fn) -> None:
        """Run fn once, ms after the last of a burst of signals."""
        if key in self._debounce:
            self.loop.source_remove(self._debounce.pop(key))

        def run():
            self._debounce.pop(key, None)
            fn()
            return False
        self._debounce[key] = self.loop.timeout_add(ms, run)

    def bg(self, work, done, family: str = "") -> None:
        """work() in a thread; done(result) on the main loop. Errors are logged. Scans of one family may overlap
        (a burst of signals): a scan that ends after a newer one already reported is dropped, so an old list can't
        bring back a device that was just unplugged (or hide one just plugged in) and start its rule again."""
        n = self._scans[family] = self._scans.get(family, 0) + 1

        def finish(r):
            if n < self._applied.get(family, 0):
                return
            self._applied[family] = n
            done(r)

        def body():
            try:
                r = work()
            except Exception as e:                     # noqa: BLE001
                self.log(f"{family or 'scan'} failed: {e}")
                return
            self.loop.idle_add(lambda: finish(r))
        threading.Thread(target=body, name=f"scan-{family}", daemon=True).start()


def parse_track_frames(buf: bytes) -> tuple[list[str], bytes]:
    """`adb track-devices` writes each update as 4 hex digits (the length) and that many bytes of `adb devices`
    text. Returns (complete payloads, the incomplete rest)."""
    out = []
    while len(buf) >= 4:
        try:
            n = int(buf[:4], 16)
        except ValueError:                             # not a frame start: drop up to the next line
            nl = buf.find(b"\n")
            buf = buf[nl + 1:] if nl >= 0 else b""
            continue
        if len(buf) < 4 + n:
            break
        out.append(buf[4:4 + n].decode("utf-8", errors="replace"))
        buf = buf[4 + n:]
    return out, buf


class AdbSource:
    """Phones: a long-running `adb track-devices` (the adb server pushes every change; the process sleeps in between,
    so this costs nothing while idle). Restarted with back-off when adb dies; if this adb can't track at all, `adb
    devices` is asked every `poll_s` seconds instead."""

    def __init__(self, spawn=None, details=None, poll_s: float = 15, backoff=(1, 2, 5, 10, 30, 60)):
        self.spawn = spawn or self._spawn
        self.details = details                         # serial -> {model...}; default: `adb devices -l`
        self.poll_s, self.backoff = poll_s, backoff
        self._stop = threading.Event()
        self.proc = None
        self.thread = None
        self.w = None

    @staticmethod
    def _spawn():
        from ..android.adbx import adb_bin
        from ..common import NO_WINDOW
        return subprocess.Popen([adb_bin(), "track-devices"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                stdin=subprocess.DEVNULL, **NO_WINDOW)

    def start(self, w: Watcher) -> None:
        self.w = w
        self.thread = threading.Thread(target=self._run, name="adb-track", daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self._stop.set()
        p = self.proc
        if p is not None and p.poll() is None:
            try:
                p.terminate()
            except OSError:
                pass

    def _enrich(self, devs: list[dict]) -> list[dict]:
        if not devs:
            return devs
        try:
            if self.details is not None:
                more = self.details()
            else:
                from ..android.adbx import list_devices
                more = list_devices()
            by = {d["serial"]: d for d in more}
            return [{**d, **{k: v for k, v in by.get(d["serial"], {}).items() if k in ("model", "product", "device",
                                                                                     "usb", "transport_id")}}
                    for d in devs]
        except Exception:                              # noqa: BLE001
            return devs

    def _run(self) -> None:
        from ..android.adbx import parse_devices
        fails, mode = 0, "track"
        while not self._stop.is_set():
            if mode == "poll":
                self.w.emit("adb", self._enrich(self._poll()))
                self._stop.wait(self.poll_s)
                continue
            try:
                self.proc = self.spawn()
            except OSError as e:
                self.w.log(f"adb isn't available ({e}); phones won't be noticed")
                return
            t0, frames, buf = time.monotonic(), 0, b""
            out = self.proc.stdout
            while not self._stop.is_set():
                chunk = out.read1(4096) if hasattr(out, "read1") else os.read(out.fileno(), 4096)
                if not chunk:
                    break
                payloads, buf = parse_track_frames(buf + chunk)
                for p in payloads:
                    frames += 1
                    self.w.emit("adb", self._enrich(parse_devices(p)))
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
            try:
                out.close()
            except OSError:
                pass
            if self._stop.is_set():
                return
            # adb died or the server restarted: the last known list stays until the new process reports
            fails = 0 if time.monotonic() - t0 > 60 or frames else fails + 1
            if fails >= 3 and not frames:
                self.w.log("this adb can't track devices; asking it every "
                           f"{self.poll_s:.0f} s instead")
                mode = "poll"
                continue
            self._stop.wait(self.backoff[min(fails, len(self.backoff) - 1)])

    def _poll(self) -> list[dict]:
        try:
            from ..android.adbx import list_devices
            return list_devices()
        except Exception:                              # noqa: BLE001
            return []


class CardSource:
    """SD cards and USB drives. Linux: UDisks InterfacesAdded/Removed and mount/media PropertiesChanged on the system
    bus (signals; nothing polls). macOS / Windows: storage.watch() compares a cheap in-process fingerprint every
    `interval_s` seconds."""

    def __init__(self, interval_s: int = 5):
        self.interval_s = interval_s
        self._subs, self._bus, self._stop_watch = [], None, None
        self.w = None

    def start(self, w: Watcher) -> None:
        self.w = w
        from ..common import feature_support
        if sys.platform.startswith("linux"):
            from gi.repository import Gio
            self._bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
            on = (lambda *_: w.later("cards", 500, self.scan))
            self._subs = [
                self._bus.signal_subscribe(UDISKS, "org.freedesktop.DBus.ObjectManager", None,
                                           "/org/freedesktop/UDisks2", None, Gio.DBusSignalFlags.NONE, on),
                self._bus.signal_subscribe(UDISKS, "org.freedesktop.DBus.Properties", "PropertiesChanged", None,
                                           None, Gio.DBusSignalFlags.NONE, self._props)]
        else:
            if not feature_support("storage")[0]:
                return
            from ..devices import storage
            self._stop_watch = storage.watch(lambda: w.later("cards", 300, self.scan), interval_s=self.interval_s,
                                             timeout_add=lambda s, f: w.loop.timeout_add(s * 1000, f),
                                             source_remove=w.loop.source_remove)
        self.scan()

    def _props(self, _c, _sender, _path, _iface, _sig, params):
        iface = params.unpack()[0] if params is not None else ""
        if iface in ("org.freedesktop.UDisks2.Filesystem", "org.freedesktop.UDisks2.Drive"):
            self.w.later("cards", 500, self.scan)

    def scan(self) -> None:
        if not self.w.raw["cards"] and not Probe.cards_possible():
            return

        def work():
            from ..devices import storage
            return storage.list_removable()
        self.w.bg(work, lambda r: self.w.set("cards", r), "cards")

    def stop(self) -> None:
        for sid in self._subs:
            self._bus.signal_unsubscribe(sid)
        self._subs = []
        if self._stop_watch:
            self._stop_watch()
            self._stop_watch = None


class CameraWatch:
    """Cameras, phones in file-transfer mode and GoPros in MTP mode. gvfs (Linux): the GIO volume monitor's signals,
    listed on the main loop as GIO wants. Windows (WPD) / macOS (gphoto2) send no signal: listed in a worker every
    `poll_s` seconds (they take seconds to list, so not more often)."""

    def __init__(self, poll_s: int = 30, monitor=None, lister=None):
        self.poll_s = poll_s
        self.vmon = monitor
        self.lister = lister                           # tests: (monitor) -> [CameraDevice]
        self._ids, self._timer = [], None
        self.w = None
        self._busy = False

    def start(self, w: Watcher) -> None:
        self.w = w
        from ..common import feature_support
        from ..devices import camera
        if camera.default_backend() == "gvfs":
            if self.vmon is None:
                from gi.repository import Gio
                self.vmon = Gio.VolumeMonitor.get()
            for sig in ("volume-added", "volume-removed", "volume-changed", "mount-added", "mount-removed"):
                self._ids.append(self.vmon.connect(sig, lambda *_: w.later("cameras", 400, self.scan)))
            self.scan()
            return
        if not feature_support("camera")[0]:
            return
        self._timer = w.loop.timeout_add(self.poll_s * 1000, lambda: (self.scan(), True)[1])
        self.scan()

    def scan(self) -> None:
        from ..devices import camera
        if camera.default_backend() == "gvfs":
            if not self.w.raw["cameras"] and not Probe.cameras_possible(self.vmon):
                return
            try:
                cams = (self.lister or camera.list_cameras)(self.vmon)
            except Exception as e:                     # noqa: BLE001
                self.w.log(f"couldn't list cameras: {e}")
                cams = []
            self.w.set("cameras", cams)
            return
        if self._busy:
            return
        self._busy = True

        def done(r):
            self._busy = False
            self.w.set("cameras", r)
        self.w.bg(lambda: camera.list_cameras(None), done, "cameras")

    def stop(self) -> None:
        for hid in self._ids:
            self.vmon.disconnect(hid)
        self._ids = []
        if self._timer is not None:
            self.w.loop.source_remove(self._timer)
            self._timer = None


class GoProWatch:
    """GoPros: looked for when the network changes (a GoPro in GoPro Connect mode is a new USB network device; joining
    its Wi-Fi changes the network), never on a timer. Only camera-shaped networks are probed."""

    def __init__(self, monitor=None, manual=None):
        self.nmon = monitor
        self.manual = manual
        self._id = None
        self.w = None

    def start(self, w: Watcher) -> None:
        self.w = w
        if self.nmon is None:
            from gi.repository import Gio
            self.nmon = Gio.NetworkMonitor.get_default()
        self._id = self.nmon.connect("network-changed", lambda *_: w.later("gopro", 2000, self.scan))
        self.scan()

    def _manual(self) -> list[str]:
        if self.manual is not None:
            return list(self.manual)
        return [a for a in (read_json(config_dir() / "gui.json", {}) or {}).get("gopro_addrs", []) if a]

    def scan(self) -> None:
        manual = self._manual()
        if not manual and not Probe.gopro_possible():
            if self.w.raw["gopros"]:
                self.w.set("gopros", [])
            return

        def work():
            from ..devices import gopro
            return [c for c in gopro.discover(manual, timeout=1.5)["cameras"] if c.get("ok")]
        self.w.bg(work, lambda r: self.w.set("gopros", r), "gopros")

    def stop(self) -> None:
        if self._id is not None:
            self.nmon.disconnect(self._id)
            self._id = None


def default_sources() -> list:
    return [AdbSource(), CardSource(), CameraWatch(), GoProWatch()]


def scan_once(log=None) -> list[Device]:
    """Everything connected right now (for `rules test` and the editor's device picker). Read-only."""
    log = log or (lambda m: None)
    adb, cams, cards, gps = [], [], [], []
    try:
        from ..android.adbx import list_devices
        adb = list_devices()
    except Exception as e:                             # noqa: BLE001
        log(f"phones: {e}")
    from ..common import feature_support
    try:
        if feature_support("storage")[0]:
            from ..devices import storage
            cards = storage.list_removable()
    except Exception as e:                             # noqa: BLE001
        log(f"cards: {e}")
    try:
        from ..devices import camera
        if camera.default_backend() == "gvfs":
            from gi.repository import Gio, GLib
            mon = Gio.VolumeMonitor.get()
            mc, end = GLib.MainContext.default(), time.monotonic() + 1.0
            while mc.pending() and time.monotonic() < end:
                mc.iteration(False)
            cams = camera.list_cameras(mon)
        elif feature_support("camera")[0]:
            cams = camera.list_cameras(None)
    except Exception as e:                             # noqa: BLE001
        log(f"cameras: {e}")
    try:
        from ..devices import gopro
        gps = [c for c in gopro.discover(timeout=0.8)["cameras"] if c.get("ok")]
    except Exception as e:                             # noqa: BLE001
        log(f"GoPros: {e}")
    return merge_devices(adb, cams, cards, gps)


# ---- the lock: one service at a time; the desktop app checks it (automations.daemon_running) -------------------
class DaemonLock:
    def __init__(self, path=None):
        self.path = Path(path) if path else automations.lock_path()
        self.f = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        f = open(self.path, "a+")
        try:
            if fcntl:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            elif msvcrt:
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            f.close()
            return False
        self.f = f
        if fcntl:                                      # who holds it (informational; Windows locks byte 0)
            f.seek(0)
            f.truncate()
            f.write(f"{os.getpid()}\n")
            f.flush()
        return True

    def holder(self) -> str:
        return _read(self.path).split("\n")[0]

    def release(self) -> None:
        f, self.f = self.f, None
        if f is None:
            return
        try:
            if fcntl:
                fcntl.flock(f, fcntl.LOCK_UN)
            elif msvcrt:
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        f.close()


# ---- rules API (CLI and the desktop app's Automations page) ----------------------------------------------------
def is_paused(data: dict | None = None) -> bool:
    data = automations.load() if data is None else data
    return bool(data.get("paused"))


def set_paused(paused: bool) -> None:
    data = automations.load()
    data["paused"] = bool(paused)
    automations.save(data)


def indicator_config(data: dict | None = None) -> dict:
    data = automations.load() if data is None else data
    cfg = data.get("indicator")
    return dict(cfg) if isinstance(cfg, dict) else {}


def set_indicator_config(**changes) -> dict:
    """command=..., state_file=..., debounce_s=... (None clears). Other keys are kept."""
    data = automations.load()
    cfg = data.get("indicator") if isinstance(data.get("indicator"), dict) else {}
    for k, v in changes.items():
        if v is None:
            cfg.pop(k, None)
        else:
            cfg[k] = v
    data["indicator"] = cfg
    automations.save(data)
    return cfg


def list_rules(data: dict | None = None) -> list[dict]:
    """Every rule in file order, each a copy with "errors" (refused if any), "warnings" and "summary" added."""
    data = automations.load() if data is None else data
    out = []
    for r in data.get("rules") or []:
        if not isinstance(r, dict):
            continue
        out.append({**copy.deepcopy(r), "errors": validate_rule(r), "warnings": rule_warnings(r),
                    "summary": describe_rule(r)})
    return out


def find_rule(rid: str, data: dict) -> dict:
    """By id, or by a unique id prefix (as `rules show 3f2a`)."""
    rules = [r for r in data.get("rules") or [] if isinstance(r, dict)]
    exact = [r for r in rules if r.get("id") == rid]
    if exact:
        return exact[0]
    pre = [r for r in rules if str(r.get("id", "")).startswith(rid)] if rid else []
    if len(pre) == 1:
        return pre[0]
    raise BadInput(f"no rule {rid!r}" if not pre else f"{rid!r} matches {len(pre)} rules: give more of the id")


def get_rule(rid: str) -> dict:
    return copy.deepcopy(find_rule(rid, automations.load()))


def new_rule(kind: str, dev_id: str, tasks: list[dict], *, name: str = "", connection: str = "any",
             enabled: bool = True, created_by: str = "user", **extra) -> dict:
    rule = {"id": str(uuid.uuid4()), "name": name or (f"Any {KIND_NAMES.get(kind, kind)}" if dev_id == "*"
                                                     else f"{_cap(KIND_NAMES.get(kind, kind))} {dev_id}"),
            "enabled": bool(enabled), "match": {"kind": kind, "id": dev_id, "connection": connection or "any"},
            "tasks": tasks, "created_by": created_by}
    rule.update({k: v for k, v in extra.items() if v is not None})
    return rule


def add_rule(rule: dict, *, position: int | None = None) -> dict:
    """Validate and save a new rule (refused with RuleError, listing every problem). Returns it."""
    errs = validate_rule(rule)
    if errs:
        raise RuleError("this rule can't be used:\n  - " + "\n  - ".join(errs))
    data = automations.load()
    if any(isinstance(r, dict) and r.get("id") == rule.get("id") for r in data["rules"]):
        raise RuleError(f"a rule with id {rule['id']} already exists")
    if position is None:
        data["rules"].append(rule)
    else:
        data["rules"].insert(position, rule)
    automations.save(data)
    return rule


def update_rule(rid: str, **changes) -> dict:
    """Change fields of a rule (match, tasks, name, enabled, ...); the result must validate. Unknown keys of the
    rule are kept. Returns the new rule."""
    data = automations.load()
    r = find_rule(rid, data)
    new = {**copy.deepcopy(r), **changes}
    errs = validate_rule(new)
    if errs:
        raise RuleError("this change would make the rule unusable:\n  - " + "\n  - ".join(errs))
    r.clear()
    r.update(new)
    automations.save(data)
    return copy.deepcopy(r)


def set_enabled(rid: str, enabled: bool) -> dict:
    data = automations.load()
    r = find_rule(rid, data)
    if enabled:
        errs = validate_rule(r)
        if errs:
            raise RuleError("this rule can't be turned on:\n  - " + "\n  - ".join(errs))
    r["enabled"] = bool(enabled)
    automations.save(data)
    return copy.deepcopy(r)


def remove_rule(rid: str) -> dict:
    data = automations.load()
    r = find_rule(rid, data)
    data["rules"] = [x for x in data["rules"] if x is not r]
    automations.save(data)
    return r


def move_rule(rid: str, delta: int) -> int:
    """Move a rule up (delta < 0) or down; order decides which rule wins. Returns the new position."""
    data = automations.load()
    r = find_rule(rid, data)
    rules = data["rules"]
    i = rules.index(r)
    j = max(0, min(len(rules) - 1, i + delta))
    rules.insert(j, rules.pop(i))
    automations.save(data)
    return j


def _value(v: str):
    low = v.lower()
    if low in ("true", "yes", "on"):
        return True
    if low in ("false", "no", "off"):
        return False
    if re.fullmatch(r"-?\d+", v):
        return int(v)
    return v


def parse_task(spec: str) -> dict:
    """CLI task syntax: `do[:key=value,key=value]` or a JSON object. A part without '=' continues the previous value,
    so `import:kinds=photo,video,dest=~/Pictures` gives kinds "photo,video". Lists may also use '+'."""
    spec = spec.strip()
    if spec.startswith("{"):
        try:
            t = json.loads(spec)
        except ValueError as e:
            raise BadInput(f"task JSON: {e}")
        if not isinstance(t, dict):
            raise BadInput("a task must be a JSON object")
        return t
    do, _, rest = spec.partition(":")
    task: dict = {"do": do.strip()}
    last = None
    for part in rest.split(",") if rest else []:
        if "=" in part:
            k, v = part.split("=", 1)
            last = k.strip()
            task[last] = v.strip()
        elif last is not None:
            task[last] = f"{task[last]},{part.strip()}"
        elif part.strip():
            raise BadInput(f"task option {part!r} needs key=value")
    for k, v in list(task.items()):
        if k == "do":
            continue
        spec_ = TASKS.get(task["do"], {}).get("options", {}).get(k, {})
        if spec_.get("type") == "list":
            task[k] = _norm_list(v)
        elif spec_.get("type") in ("str", "path"):
            task[k] = v
        else:
            task[k] = _value(v)
    return task


def parse_device(spec: str) -> Device:
    """`rules test --device KIND:ID[:CONNECTION]`: a made-up device (nothing is read from it)."""
    parts = spec.split(":")
    if len(parts) < 2 or parts[0] not in KINDS:
        raise BadInput(f"--device KIND:ID[:CONNECTION], KIND one of {', '.join(KINDS)}")
    kind = parts[0]
    conn = parts[2] if len(parts) > 2 else {"phone": "adb", "card": "mass-storage", "camera": "usb",
                                            "gopro": "usb"}[kind]
    if conn not in CONNECTIONS[kind] or conn == "any":
        raise BadInput(f"connection for a {KIND_NAMES[kind]}: {', '.join(c for c in CONNECTIONS[kind] if c != 'any')}")
    return Device(kind, parts[1], f"{KIND_NAMES[kind]} {parts[1]}", (conn,), "device", fake=True)


# ---- the service -----------------------------------------------------------------------------------------------
def has_display() -> bool:
    if sys.platform.startswith(("win", "darwin")):
        return True
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


class Daemon:
    """`gadgetry daemon`: lock, status sinks, runner, watcher, optional tray; runs until stopped."""

    def __init__(self, *, headless: bool = False, tray: bool = True, dry_run: bool = False, log=None, loop=None,
                 sources=None, ops: Ops | None = None, lock: DaemonLock | None = None, runner_kw: dict | None = None):
        self.headless = headless
        self.runner_kw = runner_kw or {}
        self.want_tray = tray and not headless
        self.dry_run = dry_run
        self.log = log or (lambda m: print(m, flush=True))
        self.loop = loop
        self.sources = sources
        self.ops = ops
        self.lock = lock or DaemonLock()
        self.status = indicator.Status()
        self.runner = None
        self.watcher = None
        self.tray = None
        self.sinks: list = []
        self._monitor = None

    def already_running_message(self) -> str:
        pid = self.lock.holder()
        return (f"Gadgetry's background service is already running{f' (pid {pid})' if pid else ''}. Only one can run "
                "at a time: stop it first (systemctl --user stop gadgetry-daemon, or Quit in its tray menu).")

    def _setup_sinks(self) -> None:
        for s in self.sinks:
            self.status.remove_sink(s)
            if isinstance(s, indicator.CommandSink):
                s.close()
        self.sinks = indicator.sinks_from_config(indicator_config(), log=self.headless, write=self.log)
        for s in self.sinks:
            self.status.add_sink(s)

    def reload_config(self) -> None:
        """automations.json changed (the app, the CLI or an editor): pick up pause and indicator settings. Rules
        are read at every connection anyway."""
        data = automations.load()
        if bool(data.get("paused")) != self.runner.paused:
            self.runner.set_paused(bool(data.get("paused")))
            self.log("automations " + ("paused" if self.runner.paused else "resumed"))
        if indicator_config(data) != getattr(self, "_ind_cfg", None):
            self._ind_cfg = indicator_config(data)
            self._setup_sinks()

    def set_paused(self, paused: bool) -> None:
        set_paused(paused)
        self.runner.set_paused(paused)

    def quit(self) -> None:
        self.loop.quit()

    def _watch_config(self) -> None:
        try:
            from gi.repository import Gio
        except ImportError:
            return
        f = Gio.File.new_for_path(str(automations.path()))
        try:
            self._monitor = f.monitor_file(Gio.FileMonitorFlags.WATCH_MOVES, None)
        except Exception:                              # noqa: BLE001
            return
        self._monitor.connect("changed", lambda *_: self.watcher.later("config", 300, self.reload_config))

    def run(self) -> int:
        if not self.lock.acquire():
            print(self.already_running_message(), file=sys.stderr)
            return 1
        try:
            return self._run()
        finally:
            self.lock.release()

    def _run(self) -> int:
        if self.want_tray and has_display():
            try:
                from . import tray
                self.tray = tray.Tray(self)
            except Exception as e:                     # noqa: BLE001  (no GTK, no display: carry on without)
                self.log(f"no tray icon: {e}")
                self.tray = None
        self.loop = self.loop or make_loop()
        self._ind_cfg = indicator_config()
        self._setup_sinks()
        if self.tray is not None:
            self.status.add_sink(self.tray)
            n = self.tray.notifier()
            if n is not None:
                self.status.add_sink(n)
        self.runner = Runner(self.status, ops=self.ops, dry_run=self.dry_run, log=self.log, **self.runner_kw)
        self.watcher = Watcher(self.runner.on_devices, self.loop, self.sources, log=self.log)
        self.loop.on_signals(self.quit)
        self._watch_config()
        self.log(f"Gadgetry background service started ({'preview: nothing is changed' if self.dry_run else 'live'}"
                 f"{', paused' if self.runner.paused else ''}). Rules: {automations.path()}")
        ok, bad = load_rules()
        self.log(f"{len(ok)} rule(s) ready" + (f", {len(bad)} refused (see `gadgetry rules list`)" if bad else ""))
        self.watcher.start()
        try:
            self.loop.run()
        except KeyboardInterrupt:
            pass
        finally:
            self.log("stopping")
            self.watcher.stop()
            if not self.runner.shutdown(wait=SHUTDOWN_WAIT_S):
                self.log("a task didn't stop in time; it is cut off (an import resumes next time)")
            self.status.set_note("Service stopped")
            for k in [d["key"] for d in self.status.snapshot()["devices"]]:
                self.status.remove(k)
            final = self.status.snapshot()
            for s in self.sinks:
                if isinstance(s, indicator.CommandSink):
                    s.close(final)
            if self.tray is not None:
                self.tray.close()
        return 0


# ---- XDG autostart (desktop tray at log-in; opt-in) --------------------------------------------------------------
AUTOSTART_ID = "com.amolven.gadgetry.daemon"


def autostart_entry_text(exec_line: str) -> str:
    src = next((p for p in (PACKAGING_DIR / f"{AUTOSTART_ID}.desktop",
                            Path("/usr/share/gadgetry") / f"{AUTOSTART_ID}.desktop") if p.is_file()), None)
    text = src.read_text(encoding="utf-8") if src else (
        "[Desktop Entry]\nType=Application\nName=Gadgetry automations\n"
        "Comment=Runs your device automations when a phone, card or GoPro is plugged in\n"
        "Exec=gadgetry daemon\nIcon=com.amolven.gadgetry\nTerminal=false\nNoDisplay=true\n"
        "X-GNOME-Autostart-enabled=true\n")
    return re.sub(r"(?m)^Exec=.*$", lambda _m: exec_line, text)


def install_autostart(env: dict | None = None) -> str:
    """Start the service with its tray icon at log-in: ~/.config/autostart/com.amolven.gadgetry.daemon.desktop.
    Linux only. A system install (/usr/bin/gadgetry) runs `gadgetry daemon`; a checkout runs this checkout."""
    env = os.environ if env is None else env
    if not sys.platform.startswith("linux"):
        return ("Nothing to do here: start `gadgetry daemon` at log-in with your system's own tool (Task Scheduler on "
                "Windows, Login Items on macOS).")
    exec_line = "Exec=" + " ".join(shlex.quote(a) for a in self_command("daemon"))
    base = Path(env.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "autostart"
    base.mkdir(parents=True, exist_ok=True)
    dest = base / f"{AUTOSTART_ID}.desktop"
    dest.write_text(autostart_entry_text(exec_line), encoding="utf-8")
    return f"Gadgetry's background service will start at log-in ({dest}). Remove that file to stop it."
