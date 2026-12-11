"""Tray icon for the background service (`gadgetry daemon` on a desktop). A status sink like the others in
indicator.py: the icon follows the overall state, the menu lists each device's state.

Backends, first that works: AyatanaAppIndicator3 (GNOME with the AppIndicator extension, KDE, XFCE...), then
Gtk.StatusIcon (old X11 trays), then none (the service runs on without an icon). The menu is described by
menu_model(), plain data, so it can be checked without GTK; build_menu() turns it into a Gtk.Menu.

Menu: one line per device ("✔ Grandma's phone: Done: safe to unplug"), Pause automations (a toggle, saved in
automations.json), Open Gadgetry, Recent runs (the last 10, with result icons), Edit automations… (`gadgetry gui
--page automations`), Quit.
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
import warnings
from pathlib import Path

from . import indicator
from ..common import NO_WINDOW, PACKAGING_DIR, self_command

MARKS = {"idle": "·", "waiting": "…", "working": "⟳", "done": "✔", "error": "✖", "attention": "!"}
RUN_ICONS = {"ok": "emblem-ok-symbolic", "error": "dialog-error-symbolic", "cancelled": "process-stop-symbolic"}
RUN_MARKS = {"ok": "✔", "error": "✖", "cancelled": "■"}
STATUS_ICON_DIRS = (PACKAGING_DIR / "icons" / "status", Path("/usr/share/gadgetry/icons/status"))


def status_icon_dir() -> Path | None:
    """The folder with the coloured status icons (gadgetry-status-<state>.svg), if this install has it."""
    for d in STATUS_ICON_DIRS:
        if (d / "gadgetry-status-done.svg").is_file():
            return d
    return None


def icon_for(snap: dict, custom: bool) -> str:
    st = snap.get("state", "idle")
    if snap.get("paused") and st == "idle":
        return "gadgetry-status-paused" if custom else indicator.ICONS["paused"]
    return f"gadgetry-status-{st}" if custom else indicator.ICONS[st]


def tooltip(snap: dict) -> str:
    st = snap.get("state", "idle")
    head = "Gadgetry: " + ("automations paused" if snap.get("paused") and st == "idle" else indicator.LABELS[st])
    lines = [head] + [f"{d.get('label')}: {d.get('message') or indicator.LABELS[d['state']]}"
                      for d in snap.get("devices", []) if d.get("state") != "idle"]
    return "\n".join(lines)


def run_label(rec: dict) -> str:
    try:
        when = time.strftime("%d %b %H:%M", time.strptime(rec.get("ts", "")[:19], "%Y-%m-%dT%H:%M:%S"))
    except ValueError:
        when = rec.get("ts", "")
    who = (rec.get("rule") or {}).get("name") or (rec.get("device") or {}).get("label") or "device"
    mark = RUN_MARKS.get(rec.get("result"), "?")
    msg = rec.get("message") or ""
    return f"{mark} {when}  {who}: {msg}" + ("  (preview)" if rec.get("dry_run") else "")


def menu_model(snap: dict, runs: list[dict], paused: bool) -> list[dict]:
    """[{id?, label, sensitive?, icon?, toggle?, active?, children?}] or {"separator": True}."""
    items: list[dict] = []
    devs = snap.get("devices") or []
    if devs:
        for d in devs:
            st = d.get("state", "idle")
            items.append({"label": f"{MARKS.get(st, '')} {d.get('label')}: {d.get('message') or indicator.LABELS[st]}",
                          "sensitive": False, "icon": indicator.ICONS.get(st)})
    else:
        items.append({"label": snap.get("message") or indicator.LABELS["idle"], "sensitive": False})
    items.append({"separator": True})
    items.append({"id": "pause", "label": "Pause automations", "toggle": True, "active": bool(paused)})
    items.append({"id": "open", "label": "Open Gadgetry"})
    children = [{"id": f"run:{r.get('id', '')}", "label": run_label(r), "icon": RUN_ICONS.get(r.get("result"))}
                for r in runs[:10]]
    items.append({"id": "runs", "label": "Recent runs…",
                  "children": children or [{"label": "No runs yet", "sensitive": False}]})
    items.append({"id": "edit", "label": "Edit automations…"})
    items.append({"separator": True})
    items.append({"id": "quit", "label": "Quit"})
    return items


def gui_command(page: str | None = None) -> list[str]:
    """How to start the desktop app from here: `gadgetry gui` for a system install, this checkout otherwise."""
    return self_command("gui", *(["--page", page] if page else []))


def _recent_runs() -> list:
    from . import autorun                                  # imported late: the tray must start fast
    return autorun.recent_runs(10)


def launch_gui(page: str | None = None, popen=None) -> None:
    kw = {"start_new_session": True} if os.name != "nt" else dict(NO_WINDOW)
    (popen or subprocess.Popen)(gui_command(page), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, **kw)


def pick_backend(prefer: str | None = None) -> str:
    """appindicator | statusicon | none."""
    if prefer in ("appindicator", "statusicon", "none"):
        return prefer
    try:
        import gi
        gi.require_version("AyatanaAppIndicator3", "0.1")
        from gi.repository import AyatanaAppIndicator3  # noqa: F401
        return "appindicator"
    except (ImportError, ValueError):
        pass
    try:
        import gi
        gi.require_version("AppIndicator3", "0.1")
        from gi.repository import AppIndicator3  # noqa: F401
        return "appindicator"
    except (ImportError, ValueError):
        pass
    return "statusicon"


class Tray:
    """The tray icon of one Daemon (or anything with set_paused(bool), quit(), runner.paused). backend: None picks
    one; "none" builds the menu but shows no icon (tests). Thread-safe update(): changes hop to the GTK thread."""

    def __init__(self, daemon, backend: str | None = None, runs=None, launch=None):
        import gi
        gi.require_version("Gtk", "3.0")
        from gi.repository import GLib, Gtk
        if not Gtk.init_check(sys.argv[:1])[0]:
            raise RuntimeError("no display for a tray icon")
        self.Gtk, self.GLib = Gtk, GLib
        self.daemon = daemon
        self.runs = runs or _recent_runs
        self.launch = launch or launch_gui
        self.backend = pick_backend(backend)
        self.icon_dir = status_icon_dir()
        self.snap = {"state": "idle", "message": indicator.LABELS["idle"], "devices": [], "paused": False}
        self.menu = None
        self.model: list[dict] = []
        self.ind = self.icon = None
        self._app = None
        self._building = False
        if self.backend == "appindicator":
            try:
                self._make_indicator()
            except Exception:                              # noqa: BLE001
                self.backend = "statusicon"
        if self.backend == "statusicon":
            self._make_status_icon()
        self.rebuild()

    # -- backends ----
    def _make_indicator(self):
        import gi
        try:
            gi.require_version("AyatanaAppIndicator3", "0.1")
            from gi.repository import AyatanaAppIndicator3 as AI
        except (ImportError, ValueError):
            gi.require_version("AppIndicator3", "0.1")
            from gi.repository import AppIndicator3 as AI
        self.AI = AI
        self.ind = AI.Indicator.new("gadgetry-daemon", icon_for(self.snap, bool(self.icon_dir)),
                                    AI.IndicatorCategory.HARDWARE)
        if self.icon_dir:
            self.ind.set_icon_theme_path(str(self.icon_dir))
        self.ind.set_title("Gadgetry automations")
        self.ind.set_status(AI.IndicatorStatus.ACTIVE)

    def _make_status_icon(self):
        Gtk = self.Gtk
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            try:
                self.icon = Gtk.StatusIcon.new_from_icon_name(indicator.ICONS["idle"])
            except Exception:                              # noqa: BLE001
                self.icon, self.backend = None, "none"
                return
        self.icon.set_title("Gadgetry automations")
        self.icon.connect("popup-menu", lambda icon, button, t: self.menu.popup(
            None, None, Gtk.StatusIcon.position_menu, icon, button, t))
        self.icon.connect("activate", lambda *_: self.menu.popup(None, None, Gtk.StatusIcon.position_menu, self.icon,
                                                                 0, Gtk.get_current_event_time()))

    # -- the sink ----
    def update(self, snap: dict) -> None:
        self.GLib.idle_add(lambda: (self.apply(snap), False)[1])

    def apply(self, snap: dict) -> None:
        self.snap = snap
        custom = bool(self.icon_dir)
        name = icon_for(snap, custom)
        tip = tooltip(snap)
        if self.ind is not None:
            self.ind.set_icon_full(name, tip.splitlines()[0])
        if self.icon is not None:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                if custom:
                    self.icon.set_from_file(str(self.icon_dir / f"{name}.svg"))
                else:
                    self.icon.set_from_icon_name(name)
                self.icon.set_tooltip_text(tip)
        self.rebuild()

    def paused(self) -> bool:
        r = getattr(self.daemon, "runner", None)
        return bool(r.paused) if r is not None else bool(self.snap.get("paused"))

    def rebuild(self) -> None:
        try:
            runs = self.runs()
        except Exception:                                  # noqa: BLE001
            runs = []
        self.model = menu_model(self.snap, runs, self.paused())
        self.menu = self.build_menu(self.model)
        if self.ind is not None:
            self.ind.set_menu(self.menu)

    def build_menu(self, model: list[dict]):
        Gtk = self.Gtk
        menu = Gtk.Menu()
        self._building = True
        for it in model:
            menu.append(self._item(it))
        self._building = False
        menu.show_all()
        return menu

    def _item(self, it: dict):
        Gtk = self.Gtk
        if it.get("separator"):
            return Gtk.SeparatorMenuItem()
        if it.get("toggle"):
            mi = Gtk.CheckMenuItem(label=it["label"])
            mi.set_active(bool(it.get("active")))
        elif it.get("icon"):
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                mi = Gtk.ImageMenuItem(label=it["label"])
                mi.set_image(Gtk.Image.new_from_icon_name(it["icon"], Gtk.IconSize.MENU))
                mi.set_always_show_image(True)
        else:
            mi = Gtk.MenuItem(label=it["label"])
        mi.set_sensitive(it.get("sensitive", True))
        if it.get("children"):
            sub = Gtk.Menu()
            for ch in it["children"]:
                sub.append(self._item(ch))
            mi.set_submenu(sub)
        elif it.get("id"):
            sig = "toggled" if it.get("toggle") else "activate"
            mi.connect(sig, lambda w, i=it["id"]: self.on_action(i, w))
        return mi

    def on_action(self, action: str, widget=None) -> None:
        if self._building:
            return
        if action == "pause":
            self.daemon.set_paused(bool(widget.get_active()) if widget is not None else not self.paused())
        elif action == "open":
            self.launch(None)
        elif action == "edit" or action.startswith("run:"):
            self.launch("automations")
        elif action == "quit":
            self.daemon.quit()

    def notifier(self):
        """A NotifySink using a registered Gio.Application (desktop notifications), or None."""
        try:
            from gi.repository import Gio
            app = Gio.Application(application_id="com.amolven.gadgetry.daemon",
                                  flags=Gio.ApplicationFlags.NON_UNIQUE)
            app.register(None)
            self._app = app
            return indicator.NotifySink(app, idle_add=self.GLib.idle_add)
        except Exception:                                  # noqa: BLE001
            return None

    def close(self) -> None:
        if self.ind is not None:
            self.ind.set_status(self.AI.IndicatorStatus.PASSIVE)
        if self.icon is not None:
            self.icon.set_visible(False)
