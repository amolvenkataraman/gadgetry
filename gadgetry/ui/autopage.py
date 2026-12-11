"""The Automations page: the background service's status, the rules (list, editor, preview), recent runs and the
status light settings. Every read and write goes through autorun.py's rules API, so the page, the CLI (`gadgetry
rules ...`) and the service always agree; the per-device "Import automatically" switches write the same file.

Imported by gui.autopage() the first time the sidebar is filled."""
from __future__ import annotations

import copy
import datetime as dt
import os
import shlex
import subprocess
import time

from gi.repository import GLib, Gtk

from ..common import BadInput, self_command
from .app import Page, fmt_bytes, note, plural
from .widgets import (ActionBar, ActionRow, Group, button, clear, cls, combo, entry, esc, hbox, icon, is_dark, label,
                      mono_text, page_head, page_layout, pill, scrolled, vbox)

STATE_PILL = {"idle": "mute", "waiting": "info", "working": "info", "done": "ok", "error": "bad", "attention": "warn"}
LIGHT_STATES = ("waiting", "working", "done", "error", "attention", "idle")       # what "Test light" cycles through


# ---- pure helpers (tested without GTK) ---------------------------------------------------------------------------
def daemon_argv() -> list[str]:
    """How to start the background service: the installed command, or this checkout (as install_autostart does)."""
    return self_command("daemon")


def spawn_detached(argv):
    """Start a process that outlives this window (only ever on a click)."""
    kw = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True)
    if os.name == "nt":
        kw["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess,
                                                                                            "CREATE_NO_WINDOW", 0)
    else:
        kw["start_new_session"] = True
    return subprocess.Popen(argv, **kw)


def allowed_tasks(kind: str, connection: str = "any") -> list[str]:
    """The tasks the editor offers for this kind and connection: never a forbidden one, never one the connection
    can't do (a phone backup needs adb, a phone import needs MTP, GoPro settings need GoPro Connect)."""
    from ..automation import autorun
    out = []
    for do, spec in autorun.TASKS.items():
        if do in autorun.FORBIDDEN or kind not in spec["kinds"]:
            continue
        needs = autorun.task_needs({"do": do}, kind)
        if connection not in ("", "any") and (("adb" in needs and connection != "adb")
                                               or ("mtp" in needs and connection != "mtp")
                                               or ("http" in needs and connection == "mtp")):
            continue
        out.append(do)
    return out


def new_task(do: str) -> dict:
    """A task with the options a person would expect filled in (import verifies; nothing deletes)."""
    t = {"do": do}
    if do == "import":
        t.update(verify=True, delete_after=False)
    return t


def option_title(key: str) -> str:
    return {"dest": "Folder", "kinds": "Only these kinds", "delete_after": "Delete from the device after a verified "
            "copy", "verify": "Verify every copy", "proxies": "Include GoPro proxies (.LRV/.THM)", "csv": "Also write "
            "a CSV", "only": "Only these parts", "skip": "Leave out", "preset": "Preset", "layout": "Folder layout"
            }.get(key, key.replace("_", " ").capitalize())


def when_text(ts: str) -> str:
    try:
        t = dt.datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return str(ts or "")
    if t.tzinfo is not None:
        t = t.astimezone()
    return t.strftime("%a %d %b, %H:%M")


def run_result(rec: dict) -> tuple[str, str]:
    """(pill text, pill kind) for a run record."""
    if rec.get("result") == "ok":
        return ("Preview", "info") if rec.get("dry_run") else ("Done", "ok")
    return ("Unplugged", "warn") if rec.get("unplugged") else ("Failed", "bad")


def task_lines(rec: dict) -> list[str]:
    from ..automation import autorun
    out = []
    for t in rec.get("tasks") or []:
        name = autorun.TASKS.get(t.get("do"), {}).get("label", t.get("do"))
        word = "ok" if t.get("ok") else t.get("status") or "failed"
        msg = t.get("message") or t.get("detail") or ""
        out.append(f"{name}: {word}" + (f" ({msg})" if msg else ""))
    return out


# ---- the page ------------------------------------------------------------------------------------------------------
class AutomationsPage(Page):
    title, icon, group, needs_device = "Automations", "system-run-symbolic", "AUTOMATIONS", False
    subtitle = ("Tasks that run by themselves when a device is plugged in: import a card, back up a phone, set a "
                "GoPro's clock. Run by the background service (and the simple imports by this app while it's open).")
    light_step = 1.5                                  # seconds per state in "Test light" (tests make it 0)

    def build(self):
        self.devices = None                           # autorun.scan_once() result, read when the editor opens
        self.rule_rows = {}
        self._tick = None
        self._sync = False
        # status card
        self.svc_pill = pill("", "mute")
        self.svc_row = ActionRow("Background service", "", prefix="system-run-symbolic", suffix=[self.svc_pill])
        self.start_btn = button("Start background service", self._start_daemon, style="suggested-action")
        self.autostart_btn = button("Start automatically at login", self._autostart)
        self.pause_sw = Gtk.Switch(valign=Gtk.Align.CENTER)
        self.pause_sw.connect("notify::active", lambda *_: self._pause_toggled())
        self.pause_row = ActionRow("Pause automations", "Nothing runs when a device is plugged in, neither in the "
                                   "background service nor in this app, until this is off again.",
                                   prefix="media-playback-pause-symbolic", suffix=[self.pause_sw])
        self.status_g = Group("Status", "", self.svc_row, self.pause_row,
                              ActionRow("", "", suffix=[self.autostart_btn, self.start_btn], chevron=False))
        self.dev_rows = []
        # rules
        self.add_btn = button("Add rule…", lambda: self.edit(None), style="suggested-action")
        self.rules_g = Group("Rules", "When a device is plugged in, the first enabled rule naming it runs, otherwise "
                             "the first enabled “any” rule for its kind. The arrows change the order.",
                             suffix=[self.add_btn])
        # recent runs
        self.runs_g = Group("Recent runs", "The last 20, newest first.")
        # status light
        self.cmd_e = entry("a program that gets the state as its last argument", width=34)
        self.sf_e = entry("a file that always holds the current state", width=34)
        self.light_g = Group(
            "Status light", "For a USB light or an LED on a single-board computer: a hook program run on every change "
            "(idle, waiting, working, done, error, attention), and/or a state file kept up to date. The app always "
            "reads the service's own state file.",
            ActionRow("Command", "", prefix="utilities-terminal-symbolic",
                      suffix=[self.cmd_e, button("Choose…", lambda: self._choose_into(self.cmd_e, False))]),
            ActionRow("State file", "", prefix="text-x-generic-symbolic",
                      suffix=[self.sf_e, button("Choose…", lambda: self._choose_into(self.sf_e, True))]),
            ActionRow("", "", chevron=False, suffix=[button("Test light", self.test_light),
                                                     button("Save", self._save_light)]))
        self.list_view = self.layout(self.status_g, self.rules_g, self.runs_g, self.light_g)
        self.editor = RuleEditor(self)
        self.inner = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE)
        self.inner.add_named(self.list_view, "list")
        self.inner.add_named(self.editor.view, "edit")
        return self.inner

    def activate(self):
        super().activate()
        if self._built:
            self._start_tick()

    def refresh(self):
        from ..automation import autorun
        self.reload_rules()
        self.reload_runs()
        self.status_tick()
        cfg = autorun.indicator_config()
        cmd = cfg.get("command")
        self.cmd_e.set_text(shlex.join(cmd) if isinstance(cmd, list) else cmd or "")
        self.sf_e.set_text(cfg.get("state_file") or "")

    def back(self):
        self.inner.set_visible_child_name("list")
        self.refresh()

    # -- status card
    def _start_tick(self):
        if self._tick is None:
            self._tick = GLib.timeout_add(2000, self._tick_cb)

    def _tick_cb(self):
        if self.app.stack.get_visible_child() is not self or not self.get_mapped():
            self._tick = None
            return False
        self.status_tick()
        return True

    def status_tick(self):
        """Service running or not (its lock), its state (its state file), one line per device it's handling."""
        from ..automation import autorun, automations, indicator
        running = automations.daemon_running()
        snap = indicator.read_state_file() if running else None
        paused = autorun.is_paused()
        self._sync = True
        self.pause_sw.set_active(paused)
        self._sync = False
        if running:
            st = (snap or {}).get("state", "idle")
            msg = (snap or {}).get("message") or indicator.LABELS.get(st, st)
            self.svc_pill.set_text("Paused" if paused and st == "idle" else indicator.LABELS.get(st, st))
            for k in STATE_PILL.values():
                self.svc_pill.get_style_context().remove_class(k)
            cls(self.svc_pill, "mute" if paused and st == "idle" else STATE_PILL.get(st, "mute"))
            self.svc_row.set_title("Background service: running")
            self.svc_row.set_subtitle(msg + (" · since " + when_text(snap["ts"]) if snap and snap.get("ts") else ""))
        else:
            self.svc_pill.set_text("Not running")
            for k in STATE_PILL.values():
                self.svc_pill.get_style_context().remove_class(k)
            cls(self.svc_pill, "mute")
            self.svc_row.set_title("Background service: not running")
            self.svc_row.set_subtitle("Rules run only while the service runs. This app runs the simple "
                                      "“Import automatically” switches itself while it's open.")
        self.start_btn.set_visible(not running)
        for r in self.dev_rows:
            self.status_g.list.remove(r)
            r.destroy()
        self.dev_rows = []
        for i, d in enumerate((snap or {}).get("devices") or []):
            st = d.get("state", "idle")
            r = ActionRow(d.get("label") or d.get("key") or "?", d.get("message") or indicator.LABELS.get(st, st),
                          prefix=icon(indicator.ICONS.get(st, "media-removable-symbolic"), css="pk-rowicon"),
                          suffix=[pill(indicator.LABELS.get(st, st), STATE_PILL.get(st, "mute"))])
            self.status_g.list.insert(r, 1 + i)
            r.show_all()
            self.dev_rows.append(r)
        return running

    def _start_daemon(self):
        from ..automation import automations
        if automations.daemon_running():
            return self.app.toast("The background service is already running")
        argv = daemon_argv()
        try:
            spawn_detached(argv)
        except OSError as e:
            return self.app.toast(f"Couldn't start the background service: {e}", True)
        self.app.toast("Starting the background service (it shows an icon in the top bar when there is one)")
        GLib.timeout_add(1500, lambda: (self.status_tick(), False)[1])

    def _autostart(self):
        from ..automation import autorun
        self.app.bg(autorun.install_autostart, lambda msg: self.app.toast(msg),
                    lambda e: self.app.toast(f"Couldn't set it up: {e}", True))

    def _pause_toggled(self):
        if self._sync:
            return
        from ..automation import autorun
        on = self.pause_sw.get_active()
        try:
            autorun.set_paused(on)
        except OSError as e:
            return self.app.toast(f"Couldn't save: {e}", True)
        self.app.auto_changed()
        self.app.toast("Automations paused: nothing runs when a device is plugged in" if on else
                       "Automations on again (from the next time a device is plugged in)")
        self.status_tick()

    # -- rules list
    def reload_rules(self):
        from ..automation import autorun
        try:
            rules = autorun.list_rules()
        except (OSError, ValueError) as e:
            rules = []
            self.app.toast(f"Couldn't read the automations: {e}", True)
        self.rules_g.clear()
        self.rule_rows = {}
        bad, warn = ("#ff7b7b", "#f5c46b") if is_dark(self) else ("#c01c28", "#a86c00")
        for i, r in enumerate(rules):
            rid = r.get("id") or ""
            sw = Gtk.Switch(active=bool(r.get("enabled", True)) and not r["errors"], valign=Gtk.Align.CENTER)
            sw.set_sensitive(not r["errors"] or bool(r.get("enabled", True)))
            sw.connect("notify::active", lambda s, _p, rid=rid: self._toggle(rid, s.get_active()))
            up = button("", lambda rid=rid: self.move(rid, -1), icon="go-up-symbolic", flat=True, tooltip="Earlier")
            down = button("", lambda rid=rid: self.move(rid, 1), icon="go-down-symbolic", flat=True, tooltip="Later")
            up.set_sensitive(i > 0)
            down.set_sensitive(i < len(rules) - 1)
            ed = button("", lambda rid=rid: self.edit(rid), icon="document-edit-symbolic", flat=True, tooltip="Edit")
            rm = button("", lambda rid=rid, n=r.get("name"): self.delete(rid, n), icon="user-trash-symbolic",
                        flat=True, tooltip="Delete")
            title = f"<b>{esc(r.get('name') or 'Rule')}</b>"
            if r.get("created_by") == "gui":
                title += "  <span size='small'>· from a device's “Import automatically” switch</span>"
            sub = esc(r["summary"])
            sub += "".join(f"\n<span foreground='{bad}'>Refused: {esc(e)}</span>" for e in r["errors"])
            sub += "".join(f"\n<span foreground='{warn}'>{esc(w)}</span>" for w in r["warnings"])
            row = ActionRow(title, sub, markup=True, suffix=[up, down, ed, rm, sw], chevron=False)
            self.rules_g.add_row(row)
            self.rule_rows[rid] = {"row": row, "switch": sw, "up": up, "down": down, "edit": ed, "delete": rm}
        if not rules:
            self.rules_g.add_row(ActionRow("No automations yet", "Add a rule, or turn on “Import automatically” on a "
                                           "card's, camera's or GoPro's page.", prefix="list-add-symbolic"))

    def _toggle(self, rid, on):
        from ..automation import autorun
        try:
            autorun.set_enabled(rid, on)
        except (BadInput, OSError) as e:
            self.app.toast(str(e).splitlines()[0], True)
        GLib.idle_add(lambda: (self.reload_rules(), False)[1])
        self.app.auto_changed()

    def move(self, rid, delta):
        from ..automation import autorun
        try:
            autorun.move_rule(rid, delta)
        except (BadInput, OSError) as e:
            return self.app.toast(str(e), True)
        self.reload_rules()
        self.app.auto_changed()

    def delete(self, rid, name):
        from ..automation import autorun
        if not self.app.ask(f"Delete the automation “{name}”?", "Nothing will run for it when the device is plugged "
                            "in. The files it imported or backed up stay where they are.", ok="Delete",
                            danger=True, show_dry=False):
            return
        try:
            autorun.remove_rule(rid)
        except (BadInput, OSError) as e:
            return self.app.toast(str(e), True)
        self.reload_rules()
        self.app.auto_changed()
        self.app.toast(f"Deleted “{name}”")

    def edit(self, rid):
        """Open the editor on a rule (None: a new one)."""
        from ..automation import autorun
        try:
            rule = autorun.get_rule(rid) if rid else None
        except BadInput as e:
            return self.app.toast(str(e), True)
        self.editor.open(rule)
        self.inner.set_visible_child_name("edit")
        if self.devices is None:
            self.scan()
        return self.editor

    def scan(self):
        """Connected devices for the editor's device picker and Preview (read-only; only on opening the editor or
        "Look again")."""
        from ..automation import autorun
        self.editor.scan_btn.set_sensitive(False)

        def ok(devs):
            self.devices = list(devs)
            self.editor.scan_btn.set_sensitive(True)
            self.editor.devices_changed()

        def fail(e):
            self.devices = []
            self.editor.scan_btn.set_sensitive(True)
            self.app.toast(f"Couldn't look for devices: {e}", True)
        self.app.bg(lambda: autorun.scan_once(), ok, fail)

    # -- recent runs
    def reload_runs(self):
        from ..automation import autorun
        self.runs_g.clear()
        recs = autorun.recent_runs(20)
        for rec in recs:
            dev, rule = rec.get("device") or {}, rec.get("rule") or {}
            text, kind = run_result(rec)
            lines = [f"{when_text(rec.get('ts'))} · {rec.get('message') or ''}"] + task_lines(rec)
            extra = [x for x in (plural(rec["files"], "file") if rec.get("files") else "",
                                 fmt_bytes(rec["bytes"]) if rec.get("bytes") else "") if x]
            if extra:
                lines[0] += " · " + ", ".join(extra)
            self.runs_g.add_row(ActionRow(f"{dev.get('label') or dev.get('key') or '?'} · {rule.get('name') or 'rule'}",
                                          "\n".join(lines), prefix="document-open-recent-symbolic",
                                          suffix=[pill(text, kind)]))
        if not recs:
            self.runs_g.add_row(ActionRow("Nothing has run yet", "Runs of the background service show up here."))

    # -- status light
    def _choose_into(self, e, save):
        p = self.app.choose_path("State file" if save else "Light command", save=save, start=e.get_text() or None)
        if p:
            e.set_text(p)

    def _save_light(self):
        from ..automation import autorun
        cmd, sf = self.cmd_e.get_text().strip(), self.sf_e.get_text().strip()
        try:
            autorun.set_indicator_config(command=cmd or None, state_file=sf or None)
        except OSError as e:
            return self.app.toast(f"Couldn't save: {e}", True)
        self.app.toast("Saved. The background service uses it from its next start." if cmd or sf else
                       "Saved: no light command or extra state file")

    def test_light(self):
        """Cycle the light through every state with the saved settings (what `gadgetry indicator test` does, state
        by state), then back to idle. Changes no device."""
        from ..automation import autorun, indicator
        cfg = autorun.indicator_config()
        sinks = indicator.sinks_from_config(cfg, write_default=False)
        if not sinks:
            return self.app.toast("Set a command or a state file first, and save", True)
        step = self.light_step

        def run():
            st = indicator.Status(sinks)
            for s in LIGHT_STATES:
                if s == "idle":
                    st.remove("test")
                else:
                    st.set("test", s, indicator.LABELS[s], "Test light")
                time.sleep(step)
            snap = st.snapshot()
            for s in sinks:
                if isinstance(s, indicator.CommandSink):
                    s.close(snap, wait=2.0)
            return len(LIGHT_STATES)
        self.app.toast("Testing the light: " + ", ".join(LIGHT_STATES))
        self.app.bg(run, lambda n: self.app.toast(f"Light test done: {n} states, ending with idle"),
                    lambda e: self.app.toast(f"The light test failed: {e}", True))


# ---- the rule editor ----------------------------------------------------------------------------------------------
class RuleEditor:
    """A sub-page of the Automations page: device, connection, ordered tasks with their options, safeguards, live
    validation (autorun.validate_rule), Preview on a connected device, Save."""

    def __init__(self, page: AutomationsPage):
        from ..automation import autorun
        self.page, self.app = page, page.app
        self.rid, self.rule, self.tasks, self._busy = None, {}, [], False
        self.name_e = entry("e.g. Holiday SD card", width=30)
        self.name_e.connect("changed", lambda *_: self.validate())
        self.kind_c = combo([(k, autorun.KIND_NAMES[k][0].upper() + autorun.KIND_NAMES[k][1:]) for k in autorun.KINDS])
        self.kind_c.connect("changed", lambda *_: self._kind_changed())
        self.dev_c = Gtk.ComboBoxText()
        self.dev_c.connect("changed", lambda *_: self.validate())
        self.scan_btn = button("Look again", self.page.scan)
        self.conn_c = Gtk.ComboBoxText()
        self.conn_c.connect("changed", lambda *_: self._conn_changed())
        self.tasks_box = vbox(spacing=10)
        self.add_c = Gtk.ComboBoxText()
        self.add_btn = button("Add task", self._add_task)
        self.stop_cb = Gtk.CheckButton(label="Stop at the first task that fails")
        self.stop_cb.connect("toggled", lambda *_: self.validate())
        self.allow_cb = Gtk.CheckButton(label="Allow deleting from the device after import")
        self.allow_cb.connect("toggled", lambda *_: self._allow_toggled())
        self.allow_note = note("Deleting from the device can't be undone. Only copies that were verified are "
                               "deleted, so the import task must keep “Verify every copy” on, and its “Delete from "
                               "the device” option must be turned on as well. Preview never deletes.", "bad")
        self.allow_note.set_no_show_all(True)
        self.problems = label("", markup=True, wrap=True)
        self.prev_lbl = label("", markup=True, wrap=True, selectable=True)
        self.prev_log = mono_text("")
        self.prev_box = vbox(self.prev_lbl, scrolled(self.prev_log, min_h=120, max_h=260, frame=True), spacing=8)
        self.prev_box.set_no_show_all(True)
        self.test_btn = button("Test (Preview)", self.preview)
        self.save_btn = button("Save", self.save, style="suggested-action")
        self.bar = ActionBar(button("Cancel", self.page.back), self.test_btn, self.save_btn)
        head, self.head_title, self.head_sub = page_head("New automation", "", [button("Back", self.page.back,
                                                                                       icon="go-previous-symbolic")])
        devg = Group("Device", "", ActionRow("Name", "", suffix=[self.name_e]),
                     ActionRow("Kind", "", suffix=[self.kind_c]),
                     ActionRow("Which one", "A device connected now, or any of this kind", suffix=[self.dev_c,
                                                                                                   self.scan_btn]),
                     ActionRow("Connected as", "", suffix=[self.conn_c]))
        addrow = hbox(self.add_c, self.add_btn, spacing=8)
        taskg = vbox(label("Tasks", css="pk-group-title"),
                     label("Run in this order. Formatting, restoring, deleting files, debloating, uninstalling and "
                           "settings changes are never offered: they don't run unattended.", css="pk-group-desc",
                           wrap=True),
                     self.tasks_box, addrow, spacing=8)
        optg = Group("Safeguards", "", ActionRow("", "", suffix=[self.stop_cb], chevron=False),
                     ActionRow("", "", suffix=[self.allow_cb], chevron=False))
        self.view = page_layout(head, devg, taskg, optg, self.allow_note, self.problems,
                                label("Preview", css="pk-group-title"), self.prev_box, footer=self.bar)
        self.bar.show()

    # -- open / fields
    def open(self, rule):
        from ..automation import autorun
        self._busy = True
        self.rid = rule.get("id") if rule else None
        self.rule = copy.deepcopy(rule) if rule else autorun.new_rule("card", "*", [new_task("import")])
        m = self.rule.get("match") or {}
        self.tasks = [dict(t) for t in self.rule.get("tasks") or [] if isinstance(t, dict)]
        self.head_title.set_text("Edit automation" if self.rid else "New automation")
        self.head_sub.set_text("Saved into automations.json; the background service reads it at every connection.")
        self.name_e.set_text(self.rule.get("name") or "")
        self.kind_c.set_active_id(m.get("kind") or "card")
        self._fill_devices(m.get("id") or "*")
        self._fill_conns(m.get("connection") or "any")
        self.stop_cb.set_active(bool(self.rule.get("stop_on_error")))
        self.allow_cb.set_active(self.rule.get("allow_delete_after") is True)
        self.prev_box.hide()
        self._busy = False
        self._allow_toggled(ask=False)                   # a saved rule's own setting: already agreed to
        self._fill_add()
        self.build_tasks()

    def kind(self) -> str:
        return self.kind_c.get_active_id() or "card"

    def _kind_changed(self):
        if self._busy:
            return
        self._busy = True
        self._fill_devices("*")
        self._fill_conns("any")
        self._busy = False
        self._fill_add()
        self.build_tasks()

    def _conn_changed(self):
        if not self._busy:
            self._fill_add()
            self.validate()

    def _fill_devices(self, want):
        from ..automation import autorun
        kind = self.kind()
        self.dev_c.remove_all()
        self.dev_c.append("*", f"Any {autorun.KIND_NAMES[kind]}")
        ids = {"*"}
        for d in self.page.devices or []:
            if d.kind == kind and d.id not in ids:
                self.dev_c.append(d.id, f"{d.label or d.id} · connected now")
                ids.add(d.id)
        if want not in ids:
            self.dev_c.append(want, f"{want} (not connected)")
        self.dev_c.set_active_id(want)

    def devices_changed(self):
        self._busy = True
        self._fill_devices(self.dev_c.get_active_id() or "*")
        self._busy = False
        self.validate()

    def _fill_conns(self, want):
        from ..automation import autorun
        self.conn_c.remove_all()
        conns = autorun.CONNECTIONS[self.kind()]
        for c in conns:
            self.conn_c.append(c, autorun.CONNECTION_NAMES.get(c, c))
        self.conn_c.set_active_id(want if want in conns else "any")

    def allowed(self) -> list[str]:
        return allowed_tasks(self.kind(), self.conn_c.get_active_id() or "any")

    def _fill_add(self):
        from ..automation import autorun
        self.add_c.remove_all()
        for do in self.allowed():
            self.add_c.append(do, autorun.TASKS[do]["label"])
        self.add_c.set_active(0)

    def _allow_toggled(self, ask=True):
        on = self.allow_cb.get_active()
        if on and ask and not self._busy and not self.app.ask(
                "Allow this automation to delete from the device?", "When it runs, unattended, an import task with "
                "“Delete from the device” on deletes each original once its copy is verified. This can't be undone.",
                ok="Allow deleting", danger=True, show_dry=False):
            self.allow_cb.set_active(False)                # fires this again, with on=False
            return
        self.allow_note.set_no_show_all(not on)
        self.allow_note.show_all() if on else self.allow_note.hide()
        if not on:
            for t in self.tasks:
                if t.get("do") == "import" and t.get("delete_after"):
                    t["delete_after"] = False
        if not self._busy:
            self.build_tasks()

    # -- tasks
    def _add_task(self):
        do = self.add_c.get_active_id()
        if do:
            self.tasks.append(new_task(do))
            self.build_tasks()

    def move_task(self, i, delta):
        j = max(0, min(len(self.tasks) - 1, i + delta))
        self.tasks.insert(j, self.tasks.pop(i))
        self.build_tasks()

    def remove_task(self, i):
        self.tasks.pop(i)
        self.build_tasks()

    def build_tasks(self):
        """One card per task: its name, reorder/remove, and a form generated from autorun.TASKS' option specs."""
        from ..automation import autorun
        clear(self.tasks_box)
        self.option_widgets = []
        for i, t in enumerate(self.tasks):
            spec = autorun.TASKS.get(t.get("do"), {"label": t.get("do"), "options": {}})
            up = button("", lambda i=i: self.move_task(i, -1), icon="go-up-symbolic", flat=True, tooltip="Earlier")
            down = button("", lambda i=i: self.move_task(i, 1), icon="go-down-symbolic", flat=True, tooltip="Later")
            rm = button("", lambda i=i: self.remove_task(i), icon="list-remove-symbolic", flat=True, tooltip="Remove")
            up.set_sensitive(i > 0)
            down.set_sensitive(i < len(self.tasks) - 1)
            head = Gtk.Box(spacing=8)
            head.pack_start(label(f"<b>{i + 1}. {esc(spec['label'])}</b>", markup=True), True, True, 0)
            for b in (up, down, rm):
                head.pack_start(b, False, False, 0)
            rows = [self._option_row(t, k, o) for k, o in spec["options"].items()]
            g = Group("", "", *(rows or [ActionRow("No options", "", chevron=False)]))
            self.tasks_box.pack_start(vbox(head, g, spacing=4), False, False, 0)
        if not self.tasks:
            self.tasks_box.pack_start(label("No tasks yet: add one below.", css="pk-caption"), False, False, 0)
        self.tasks_box.show_all()
        self.validate()

    def _option_row(self, t, key, o):
        val = t.get(key, o.get("default"))
        typ = o["type"]
        widgets = []
        if typ == "bool":
            w = Gtk.Switch(active=bool(val), valign=Gtk.Align.CENTER)
            w.connect("notify::active", lambda s, _p: self._set(t, key, s.get_active()))
            if t.get("do") == "import" and key == "delete_after":
                w.set_sensitive(self.allow_cb.get_active())     # gated: the rule must allow it first
                if not self.allow_cb.get_active():
                    o = {**o, "help": "Tick “Allow deleting from the device after import” below first"}
            widgets.append(w)
        elif typ == "list" and o.get("choices"):
            fb = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, max_children_per_line=6, column_spacing=6)
            have = set(autorun_list(val) or [])
            for ch in o["choices"]:
                cb = Gtk.CheckButton(label=ch, active=ch in have)
                cb.connect("toggled", lambda _c, fb=fb: self._set(t, key, [c.get_child().get_label() for c in
                                                                         (x.get_child() for x in fb.get_children())
                                                                         if c.get_active()] or None))
                fb.add(cb)
            w = fb
            widgets.append(fb)
        else:
            text = ", ".join(val) if isinstance(val, list) else ("" if val is None else str(val))
            w = entry(str(o.get("default") or "") if o.get("default") is not None else "", text if key in t else "",
                      width=26)
            if typ == "list":
                w.connect("changed", lambda e: self._set(t, key, [x.strip() for x in e.get_text().split(",")
                                                                  if x.strip()] or None))
            else:
                w.connect("changed", lambda e: self._set(t, key, e.get_text().strip() or None))
            widgets.append(w)
            if typ == "path":
                widgets.append(button("Choose…", lambda e=w: self._choose(e)))
        self.option_widgets.append((t.get("do"), key, w))
        if typ == "list" and o.get("choices"):          # a long list of choices goes under the title
            row = ActionRow(option_title(key), o.get("help") or "", chevron=False)
            row.title_lbl.get_parent().pack_start(w, False, False, 4)
            return row
        return ActionRow(option_title(key), o.get("help") or "", suffix=widgets, chevron=False)

    def _choose(self, e):
        p = self.app.choose_path("Folder", folder=True, start=e.get_text() or None)
        if p:
            e.set_text(p)

    def _set(self, t, key, val):
        if val is None:
            t.pop(key, None)
        else:
            t[key] = val
        self.validate()

    def widget(self, do, key):
        """The form widget of a task option (tests)."""
        return next(w for d, k, w in self.option_widgets if d == do and k == key)

    # -- rule, validation, preview, save
    def current_rule(self) -> dict:
        from ..automation import autorun
        kind = self.kind()
        dev = self.dev_c.get_active_id() or "*"
        conn = self.conn_c.get_active_id() or "any"
        r = copy.deepcopy(self.rule)
        r["name"] = self.name_e.get_text().strip() or autorun.new_rule(kind, dev, [])["name"]
        r["match"] = {**(r.get("match") or {}), "kind": kind, "id": dev, "connection": conn}
        r["tasks"] = [dict(t) for t in self.tasks]
        r["stop_on_error"] = self.stop_cb.get_active()
        r["allow_delete_after"] = self.allow_cb.get_active()
        return r

    def errors(self) -> list[str]:
        from ..automation import autorun
        return autorun.validate_rule(self.current_rule())

    def validate(self):
        if self._busy:
            return
        from ..automation import autorun
        r = self.current_rule()
        errs, warns = autorun.validate_rule(r), autorun.rule_warnings(r)
        bad, warn = ("#ff7b7b", "#f5c46b") if is_dark(self.page) else ("#c01c28", "#a86c00")
        lines = [f"<span foreground='{bad}'>• {esc(e)}</span>" for e in errs]
        lines += [f"<span foreground='{warn}'>• {esc(w)}</span>" for w in warns]
        self.problems.set_markup("\n".join(lines) if lines else f"<b>Ready.</b> {esc(autorun.describe_rule(r))}")
        self.save_btn.set_sensitive(not errs)
        dev = self.test_device()
        self.test_btn.set_sensitive(not errs and dev is not None)
        self.test_btn.set_tooltip_text(f"Run it once on {dev.label or dev.id} as a preview: nothing is changed"
                                       if dev is not None else "Connect a matching device to test the rule")
        self.bar.set_text("<b>Can't be saved yet</b>" if errs else "<b>Ready to save</b>",
                          plural(len(errs), "problem") if errs else f"{plural(len(self.tasks), 'task')}")
        return errs

    def test_device(self):
        from ..automation import autorun
        r = self.current_rule()
        return next((d for d in self.page.devices or [] if autorun.rule_matches(r, d)), None)

    def preview(self):
        from ..automation import autorun
        rule, dev = self.current_rule(), self.test_device()
        if dev is None:
            return self.app.toast("Connect a matching device first", True)
        self.prev_box.set_no_show_all(False)
        self.prev_box.show_all()
        self.prev_lbl.set_markup(f"Running a preview on {esc(dev.label or dev.id)}… nothing is changed.")
        self.prev_log.get_buffer().set_text("")
        self.test_btn.set_sensitive(False)

        def done(rec):
            self.test_btn.set_sensitive(True)
            self.show_preview(rec)

        def fail(e):
            self.test_btn.set_sensitive(True)
            self.prev_lbl.set_text(f"The preview couldn't run: {e}")
        self.app.bg(lambda: autorun.preview(rule, dev), done, fail)

    def show_preview(self, rec):
        text, _kind = run_result(rec)
        lines = [f"<b>{esc(text)}</b>: {esc(rec.get('message') or '')}"] + [esc(x) for x in task_lines(rec)]
        self.prev_lbl.set_markup("\n".join(lines))
        self.prev_log.get_buffer().set_text("\n".join(rec.get("log") or []))
        self.last_preview = rec

    def save(self):
        from ..automation import autorun
        rule = self.current_rule()
        try:
            if self.rid:
                autorun.update_rule(self.rid, **{k: v for k, v in rule.items() if k != "id"})
            else:
                autorun.add_rule(rule)
        except (BadInput, OSError) as e:
            return self.app.toast(str(e).splitlines()[0] + " (see the problems listed)", True)
        self.app.toast(f"Saved “{rule['name']}”")
        self.page.back()
        self.app.auto_changed()
        return rule


def autorun_list(v):
    from ..automation import autorun
    return autorun._norm_list(v)
