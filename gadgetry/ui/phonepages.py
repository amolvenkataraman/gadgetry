"""The phone pages (adb): Overview, Apps, Debloat, App library, Settings profiles, Backup, Files, Tools and History.

Split out of ui/app.py, which re-exports every name here (gui.AppsPage, gui.PAGES, ...) and imports this module at its
end; import the pages through ui.app, as ui/devpages.py does. Same patterns as before: built on first show, reads in
the window's bg(), changes as jobs that honour the Preview/Live switch.
"""
from __future__ import annotations

import datetime as dt
from pathlib import Path

from gi.repository import GdkPixbuf, Gio, GLib, Gtk

from ..android import apklib, apps, backup, debloat, info, maint, settingsprof
from ..android.adbx import Device
from ..common import BadInput, home, safe_name, tilde
from ..undo import UndoLog, undo_records
from .app import (DEVKEY_WORDS, GREY, INSTALLERS, Page, devkey_kind, devpages, file_icon, flat, fmt_bytes, note,
                  one_ui, patch_age, pick_profile, plural, skin_label, spinner_row, uad, uad_oem_profile, user_label)
from .widgets import (ActionBar, ActionRow, BoxedList, Group, ListView, Segmented, avatar, avatar_spec, button, card,
                      clear, cls, combo, entry, esc, hbox, icon, label, mono_text, pill, scrolled, set_kind, vbox)


class OverviewPage(Page):
    title, icon, group = "Overview", "phone-symbolic", "PHONE"
    subtitle = "Reading the phone…"

    def build(self):
        self.d = None
        self._tok = None
        self.body = vbox(spacing=22)
        self.wl_box = vbox()
        return self.layout(self.body, self.wl_box,
                           actions=[button("Take backup", lambda: self.app.goto(BackupPage), style="suggested-action")])

    def refresh(self):
        clear(self.body)
        self.head_title.set_text(self.app.device_name(self.serial) or "Overview")
        self.head_sub.set_text("Reading the phone…")
        self.body.pack_start(spinner_row("Reading battery, storage and memory…"), False, False, 0)
        self.body.show_all()
        self._wireless()
        s = self.serial
        self.app.bg(lambda: info.dashboard(Device(s)), self.same_phone(self._show), self.same_phone(self._fail))

    def _fail(self, e):
        clear(self.body)
        self.body.pack_start(note(f"Could not read the phone: {e}", "bad"), False, False, 0)
        self.body.show_all()

    def _wireless(self):
        clear(self.wl_box)
        self.wl_box.pack_start(self.app.wireless_group(), False, False, 0)
        self.wl_box.show_all()

    def _show(self, d):
        self.d = d
        clear(self.body)
        name = d.get("name") or f"{(d.get('manufacturer') or '').title()} {d.get('model') or ''}".strip()
        self.app.set_device_info(self.serial, name=name, android=d.get("android"), wifi_ip=d.get("wifi_ip"))
        self.head_title.set_text(name or "Phone")
        self.head_sub.set_text(" · ".join(x for x in (
            f"{(d.get('manufacturer') or '').title()} {d.get('model') or ''}".strip(), self._android(d)) if x))
        self.body.pack_start(self._cards(d), False, False, 0)
        self.body.pack_start(self._health_group(d), False, False, 0)
        self.storage_box = vbox(spacing=22)
        self.storage_box.set_no_show_all(True)
        self.body.pack_start(self.storage_box, False, False, 0)
        self.body.pack_start(self._details(d), False, False, 0)
        self.body.show_all()
        self._wireless()
        self._health()

    def _android(self, d):
        """'One UI 6.1 · Android 14 (SDK 34)', from the capability probe when there is one."""
        cp = self.app.cp
        if cp is not None and cp.sdk:
            return f"{skin_label(cp)} (SDK {cp.sdk})"
        ui = one_ui(d.get("one_ui"))
        return " · ".join(x for x in (ui and f"One UI {ui}", f"Android {d.get('android')} (SDK {d.get('sdk')})") if x)

    def _cards(self, d):
        b = d.get("battery") or {}
        st = (d.get("storage") or [None])[0]
        mem = d.get("memory") or {}
        up = d.get("uptime_s")
        grid = Gtk.Grid(column_spacing=14, row_spacing=14, column_homogeneous=True)

        def stat(title, big, frac, cap, extra=None, warn_at=0.85, bad_at=0.95, invert=False):
            lv = Gtk.LevelBar(min_value=0, max_value=1, value=max(0.0, min(1.0, frac)))
            lv.set_mode(Gtk.LevelBarMode.CONTINUOUS)
            for k in ("low", "high", "full"):
                lv.remove_offset_value(k)
            lvl = (1 - frac) if invert else frac
            if lvl >= bad_at:
                cls(lv, "bad")
            elif lvl >= warn_at:
                cls(lv, "warn")
            c = card(label(title, css="pk-caption"), label(big, css="pk-big", ellipsize=True), lv,
                     label(cap, css="pk-caption", wrap=True), extra)
            return c
        lvl = b.get("level")
        parts = [(b.get("status") or "").capitalize(), f"{b['temp_c']:g} °C" if b.get("temp_c") is not None else "",
                 f"health {b['health'].lower()}" if b.get("health") else ""]
        grid.attach(stat("Battery", f"{lvl}%" if lvl is not None else "?", (lvl or 0) / 100,
                         " · ".join(p for p in parts if p), warn_at=0.8, bad_at=0.9, invert=True), 0, 0, 1, 1)
        if st:
            link = button("What's using it?", self._storage, flat=True, style="pk-link")
            link.set_halign(Gtk.Align.START)
            grid.attach(stat("Storage", f"{fmt_bytes(st['free'])} free", st["used"] / st["total"] if st["total"] else 0,
                             f"{fmt_bytes(st['used'])} used of {fmt_bytes(st['total'])}", link), 1, 0, 1, 1)
        if mem.get("total"):
            used = 1 - (mem.get("available") or 0) / mem["total"]
            up_s = f"up {int(up // 86400)} d {int(up % 86400 // 3600)} h" if up else ""
            cpu = f"CPU {d['cpu_temp_c']:g} °C" if d.get("cpu_temp_c") is not None else ""
            grid.attach(stat("Memory", f"{fmt_bytes(mem.get('available'))} free", used,
                             " · ".join(x for x in (f"of {fmt_bytes(mem['total'])}", up_s, cpu) if x),
                             warn_at=0.9, bad_at=0.97), 2, 0, 1, 1)
        return grid

    def _health_group(self, d):
        g = Group("Health check", "Things worth a look. Nothing is changed until you choose to.")
        pa = patch_age(d.get("security_patch"))
        if pa is None:
            g.add_row(ActionRow("Security patch level unknown", "ro.build.version.security_patch is empty",
                                prefix="dialog-question-symbolic", suffix=[pill("Unknown", "mute")]))
        else:
            date, months = pa
            when = f"{date.day} {date:%B %Y}"
            if months > 3:
                g.add_row(ActionRow(f"Security patch is {months} months old",
                                    f"{when} · check Settings › Software update", prefix="dialog-warning-symbolic",
                                    suffix=[pill("Attention", "warn")]))
            else:
                g.add_row(ActionRow("Security patch is recent" if months else "Security patch is from this month",
                                    when + (f" · {plural(months, 'month')} old" if months else ""),
                                    prefix="security-high-symbolic", suffix=[pill("OK", "ok")]))
        if d.get("bootloader_locked"):
            g.add_row(ActionRow("Verified boot", "Bootloader locked, system unmodified", prefix="security-high-symbolic",
                                suffix=[pill("OK", "ok")]))
        else:
            g.add_row(ActionRow("Verified boot is not green", "The bootloader is unlocked or the system was modified",
                                prefix="security-low-symbolic", suffix=[pill("Check", "warn")]))
        self.row_bloat = ActionRow("Looking for removable preinstalled apps…", "Compares a debloat profile with the "
                                   "phone", prefix="edit-clear-all-symbolic", suffix=[Gtk.Spinner(active=True)])
        self.row_apk = ActionRow("Checking your APK library…", tilde(self.app.apk_folder()),
                                 prefix="folder-download-symbolic", suffix=[Gtk.Spinner(active=True)])
        g.add_row(self.row_bloat, self.row_apk)
        return g

    def _health(self):
        """Removable bloat and outdated library APKs: read-only, in the background, after the dashboard."""
        s, folder, manu = self.serial, self.app.apk_folder(), (self.d.get("manufacturer") or "").lower()
        cp, u = self.app.cp, self.app.user
        tok = self._tok = object()

        def work():
            out = {}
            try:
                profs = debloat.load_profiles()
                pid = pick_profile(profs, cp, manu)
                if pid:
                    pv = debloat.preview(Device(s), profs[pid])
                    act = [r for r in pv["rows"] if r["actionable"]]
                    out["bloat"] = (pid, profs[pid]["name"], sum(r["risk"] == "safe" for r in act), len(act))
            except Exception as e:                                    # noqa: BLE001
                out["bloat_err"] = str(e)
            try:
                f = Path(folder)
                if f.is_dir() and any(f.iterdir()):
                    ents = apklib.compare(Device(s), apklib.scan(f), user=u)
                    out["apk"] = (sum(e.get("status") == "update" for e in ents),
                                  sum(e.get("status") == "missing" for e in ents), len(ents))
            except Exception as e:                                    # noqa: BLE001
                out["apk_err"] = str(e)
            return out
        self.app.bg(work, lambda r: tok is self._tok and self._health_done(r))

    def _health_done(self, r):
        rb, ra = self.row_bloat, self.row_apk
        if r.get("bloat"):
            pid, name, safe, act = r["bloat"]
            if safe:
                rb.set_title(f"{plural(safe, 'preinstalled app')} can be removed safely")
                rb.set_subtitle(f"{name} · reversible" + (f" · {act - safe} more to review" if act > safe else ""))
                rb.set_suffix(flat("Review", lambda: self.app.goto(DebloatPage, profile=pid)))
            else:
                rb.set_title("No known bloat left" if not act else f"{plural(act, 'preinstalled app')} could be removed")
                rb.set_subtitle(f"{name}" + (" · caution: review each one" if act else ""))
                rb.set_suffix(flat("Review", lambda: self.app.goto(DebloatPage, profile=pid)) if act
                              else pill("OK", "ok"))
        else:
            rb.set_title("Removable apps: not checked")
            rb.set_subtitle(r.get("bloat_err") or "No debloat profile matches this phone")
            rb.set_suffix(flat("Open Debloat", lambda: self.app.goto(DebloatPage)))
        folder = tilde(self.app.apk_folder())
        if r.get("apk"):
            upd, missing, total = r["apk"]
            extra = f" · {missing} not on this phone" if missing else ""
            if upd:
                ra.set_title(f"{plural(upd, 'app')} in your library {'is' if upd == 1 else 'are'} newer than the phone's")
                ra.set_subtitle(folder + extra)
                ra.set_suffix(flat("Update", lambda: self.app.goto(ApkPage)))
            else:
                ra.set_title("Your library has nothing newer")
                ra.set_subtitle(f"{plural(total, 'APK')} in {folder}{extra}")
                ra.set_suffix(pill("OK", "ok"))
        else:
            ra.set_title("APK library: " + ("could not read it" if r.get("apk_err") else "empty"))
            ra.set_subtitle(r.get("apk_err") or f"Put .apk files in {folder} to install or update them in one click")
            ra.set_suffix(flat("Open", lambda: self.app.goto(ApkPage)))

    def _details(self, d):
        b = d.get("battery") or {}
        conn = "Wi-Fi" if ":" in (self.serial or "") else "USB"
        cp = self.app.cp
        rows = [("Model", f"{d.get('model')} ({d.get('device')}) · {d.get('soc') or '?'} · {d.get('abi') or '?'}"
                 + (f" · {cp.device_type}" if cp is not None and cp.device_type != "phone" else "")),
                ("Android", self._android(d))]
        if cp is not None and len(cp.users) > 1:
            rows.append(("Users", " · ".join(f"{user_label(x)} ({x['id']})" + (", locked" if x.get("locked") else "")
                                             for x in cp.users)))
        rows += [
                ("Build", f"{d.get('build') or '?'} · patch {d.get('security_patch') or '?'}"),
                ("Screen", d.get("screen") or "?"),
                ("Battery", " · ".join(x for x in (f"{b['voltage_mv']} mV" if b.get("voltage_mv") else "",
                                                     b.get("technology") or "", f"plugged: {b.get('plugged')}"
                                                     if b.get("plugged") else "",
                                                     f"{b['cycles']} cycles" if b.get("cycles") else "") if x))]
        if d.get("temps"):
            rows.append(("Temperatures", " · ".join(f"{t['name']} {t['c']:g} °C" for t in d["temps"])))
        g = Group("Device details", "")
        for k, v in rows:
            g.add_row(ActionRow(k, v or "–", selectable_sub=True))
        g.add_row(ActionRow("Connection", " · ".join(x for x in (conn, f"serial {d.get('serialno') or self.serial}",
                                                                 f"Wi-Fi {d['wifi_ip']}" if d.get("wifi_ip") else "")
                                                     if x), selectable_sub=True,
                            suffix=[flat("Go wireless", self._to_wireless)] if conn == "USB" else ()))
        return g

    def _to_wireless(self):
        sw = self.view.scroller
        if sw is not None:
            sw.get_vadjustment().set_value(self.wl_box.get_allocation().y - 12)

    def _storage(self):
        s = self.serial
        box = self.storage_box
        clear(box)
        box.set_no_show_all(False)
        box.pack_start(spinner_row("Asking Android what uses storage…"), False, False, 0)
        box.show_all()

        def show(r):
            clear(box)
            cats = Group("What's using storage", f"App caches total {fmt_bytes(r['cache_total'])}. Android caches "
                         "these numbers, so they can be a little old. Folder sizes are under Tools.")
            for k, v in sorted(r["categories"].items(), key=lambda kv: -(kv[1] or 0)):
                cats.add_row(ActionRow(k, suffix=[label(fmt_bytes(v), dim=True)]))
            top = Group("Biggest apps", "Code + data")
            labels = {}
            for a in r["top_apps"]:
                labels[a["package"]] = apps.label_for(a["package"])[0]
                top.add_row(ActionRow(labels[a["package"]], a["package"], prefix=avatar(
                    avatar_spec(labels[a["package"]], a["package"]), 30), suffix=[label(fmt_bytes(a["total"]), dim=True)]))
            box.pack_start(cats, False, False, 0)
            box.pack_start(top, False, False, 0)
            box.show_all()
        self.app.bg(lambda: info.storage_summary(Device(s)), self.same_phone(show),
                    lambda e: (clear(box), box.pack_start(note(str(e), "bad"), False, False, 0), box.show_all()))


DevicePage = OverviewPage                                         # old name


# id: (button/menu label, confirm title with {n}, plain-language explanation, pill or None, destructive)
APP_ACTIONS = {
    "uninstall": ("Remove", "Remove {n}?", "Removed for your user only (pm uninstall -k --user 0). The app stays on the "
                  "system partition and can be restored in one click from History. Apps you installed yourself are "
                  "copied to the laptop first.", ("Reversible", "ok"), True),
    "disable": ("Disable", "Disable {n}?", "Disabled apps stay installed but can't run, notify or update until you "
                "enable them again.", ("Reversible", "ok"), True),
    "enable": ("Enable", "Enable {n}?", "They can run and update again.", ("Reversible", "ok"), False),
    "restore": ("Restore", "Restore {n}?", "Puts back apps that were removed for your user "
                "(cmd package install-existing).", ("Reversible", "ok"), False),
    "force-stop": ("Force stop", "Force stop {n}?", "Stops them right now. They can start again on their own.",
                   ("Final", "mute"), False),
    "clear-cache": ("Clear cache", "Clear the cache of {n}?", "Deletes temporary files; the apps rebuild them. Needs "
                    "Android 14 or newer.", ("Final", "mute"), False),
    "clear-data": ("Clear data…", "Clear all data of {n}?", "Deletes the app's files, logins and settings, like a "
                   "fresh install.", ("Permanent", "bad"), True),
    "grant": ("Grant a permission…", "Grant a permission to {n}?", "Gives a runtime permission, as if you allowed it "
              "on the phone.", ("Reversible", "ok"), False),
    "revoke": ("Revoke a permission…", "Revoke a permission from {n}?", "Takes a runtime permission away, as if you "
               "denied it on the phone.", ("Reversible", "ok"), False),
    "appops": ("Set an app-op…", "Change an app-op for {n}?", "App-ops are Android's finer switches, for example "
               "whether an app may run in the background.", ("Reversible", "ok"), False),
    "battery-unrestrict": ("Allow in background", "Let {n} run in the background?", "Adds them to the battery "
                           "optimisation whitelist, so Android doesn't put them to sleep.", ("Reversible", "ok"), False),
    "battery-restrict": ("Optimise battery", "Optimise battery for {n}?", "Removes them from the battery optimisation "
                         "whitelist.", ("Reversible", "ok"), False),
    "save-apk": ("Save APK to laptop", "Save the APK files of {n}?", "Copies them to the laptop. Nothing changes on "
                 "the phone.", None, False),
    "launch": ("Launch", "Launch {n}?", "Opens them on the phone.", None, False),
}
# which app states an action makes sense for (the rest of a mixed selection is left out, and the dialog says so)
APPLIES = {"uninstall": ("enabled", "disabled"), "disable": ("enabled",), "enable": ("disabled",),
           "restore": ("removed",)}
STATE_WORDS = {"removed": "already removed", "archived": "archived", "disabled": "already disabled",
               "enabled": "not disabled"}
CAPS_FEATURE = {"clear-cache": "clear-cache"}
MORE_ACTIONS = ("enable", "restore", "force-stop", "clear-cache", "clear-data", "grant", "revoke", "appops",
                "battery-unrestrict", "battery-restrict", "save-apk", "launch")


class AppsPage(Page):
    title, icon, group = "Apps", "view-app-grid-symbolic", "PHONE"
    subtitle = "Loading…"

    def build(self):
        self.rows: dict[str, dict] = {}
        self.loaded_for = None                         # (serial, user) the rows were read from
        self.bloat: set[str] = set()
        self.search = Gtk.SearchEntry(placeholder_text="Search name or package")
        self.search.set_width_chars(30)
        self.search.connect("search-changed", lambda *_: self._refilter())
        self.filt = Segmented([("all", "All"), ("user", "Mine"), ("system", "Preinstalled"), ("disabled", "Disabled"),
                               ("removed", "Removed"), ("archived", "Archived")], on_change=lambda _id: self._refilter())
        self.user_btn = self.app.user_button()
        self.count = label("", css="pk-caption")
        # view menu: sort + select shown / none
        ag = Gio.SimpleActionGroup()
        sort = Gio.SimpleAction.new_stateful("sort", GLib.VariantType.new("s"), GLib.Variant.new_string("name"))
        sort.connect("activate", lambda a, v: (a.set_state(v), self._sort(v.get_string())))
        ag.add_action(sort)
        for name, cb in (("select-shown", lambda: self._select(True)), ("select-none", lambda: self._select(False)),
                         ("reload", self.refresh)):
            a = Gio.SimpleAction.new(name, None)
            a.connect("activate", lambda *_a, cb=cb: cb())
            ag.add_action(a)
        self.insert_action_group("apps", ag)
        menu, sec1, sec2 = Gio.Menu(), Gio.Menu(), Gio.Menu()
        for t, v in (("Name", "name"), ("Size (largest first)", "size"), ("Version", "version")):
            sec1.append(t, f"apps.sort::{v}")
        sec2.append("Select all shown", "apps.select-shown")
        sec2.append("Select none", "apps.select-none")
        sec2.append("Reload list", "apps.reload")
        menu.append_section("Sort by", sec1)
        menu.append_section(None, sec2)
        view = Gtk.MenuButton(menu_model=menu, image=icon("view-more-symbolic"), tooltip_text="Sort and select")
        tools = hbox(self.search, self.filt, spacing=8)
        tools.pack_end(view, False, False, 0)
        tools.pack_end(self.user_btn, False, False, 0)
        tools.pack_end(self.count, False, False, 0)
        self.table = ListView(check=True, prefix="avatar", chevron=True, sorts=("size", "version"),
                              on_toggle=lambda *_: self._sel_changed(), on_activate=self._detail,
                              empty=("No apps match", "Try another filter or search."))
        self.table.visible = self._match
        # bottom bar for the selection
        more = Gtk.MenuButton(label="More", tooltip_text="Other actions for the selected apps")
        pop = Gtk.Popover()
        mb = vbox(spacing=0, border=6)
        self.more_btns = {}
        for a in MORE_ACTIONS:
            b = self.more_btns[a] = Gtk.ModelButton(text=APP_ACTIONS[a][0])
            b.connect("clicked", lambda _b, a=a: self._run(a))
            mb.pack_start(b, False, False, 0)
        mb.show_all()
        pop.add(mb)
        more.set_popover(pop)
        self.b_disable = button("Disable", lambda: self._run(self._disable_action()))
        self.b_remove = button("Remove", lambda: self._run(self._remove_action()), style="destructive-action")
        self.b_restore = button("Restore", lambda: self._run("restore"), tooltip="Put back the selected apps that "
                                "were removed")
        self.b_restore.set_no_show_all(True)
        self.bar = ActionBar(button("Clear", lambda: self._select(False, shown=False)), more, self.b_disable,
                             self.b_restore, self.b_remove)
        return self.layout(tools, fill=self.table.widget, footer=self.bar, scroll=False,
                           actions=[button("", self.refresh, icon="view-refresh-symbolic", tooltip="Reload the list")])

    def caps_changed(self):
        for a, feat in CAPS_FEATURE.items():
            why = self.app.why_not(feat)
            self.more_btns[a].set_sensitive(not why)
            self.more_btns[a].set_tooltip_text(why and why[0].upper() + why[1:])
        why = self.app.why_not("archived")
        b = self.filt.buttons["archived"]
        b.set_sensitive(not why)
        b.set_tooltip_text(why and why[0].upper() + why[1:] or "Apps Android archived to save space (Android 15+)")
        if why and self.filt.get_active_id() == "archived":
            self.filt.set_active_id("all")

    # ---- filter / selection ----
    def _match(self, pkg):
        r = self.rows.get(pkg)
        if not r:
            return False
        f = self.filt.get_active_id()
        q = self.search.get_text().strip().lower()
        if f == "user" and r["system"] or f == "system" and not r["system"]:
            return False
        if f in ("disabled", "removed", "archived") and r["state"] != f:
            return False
        return not q or q in pkg.lower() or q in (r.get("label") or "").lower()

    def _refilter(self):
        self.table.refilter()
        n = len(self.table.shown_keys())
        self.count.set_text("" if n == len(self.rows) else f"{n} of {len(self.rows)} shown")

    def _sort(self, how):
        self.table.set_sort(how, descending=how in ("size", "version"))

    def _select(self, val, shown=True):
        self.table.set_checked(self.table.shown_keys() if shown else list(self.rows), val)
        self._sel_changed()

    def _picked_rows(self):
        return [self.rows[p] for p in self.table.checked() if p in self.rows]

    @staticmethod
    def split(act, rows):
        """(rows the action makes sense for, the rest): Remove skips apps already removed, Restore skips installed
        ones, and so on. Most actions need the app installed."""
        ok_states = APPLIES.get(act, ("enabled", "disabled"))
        return [r for r in rows if r.get("state", "enabled") in ok_states], \
               [r for r in rows if r.get("state", "enabled") not in ok_states]

    @staticmethod
    def skip_text(rest):
        by: dict[str, int] = {}
        for r in rest:
            w = STATE_WORDS.get(r.get("state"), r.get("state") or "")
            by[w] = by.get(w, 0) + 1
        return ", ".join(f"{n} {w}" for w, n in by.items())

    def _remove_action(self):
        rows = self._picked_rows()
        return "uninstall" if not rows or self.split("uninstall", rows)[0] or not self.split("restore", rows)[0] \
            else "restore"

    def _disable_action(self):
        rows = self._picked_rows()
        return "disable" if not rows or self.split("disable", rows)[0] or not self.split("enable", rows)[0] \
            else "enable"

    def _sel_changed(self):
        rows = self._picked_rows()
        n = len(rows)
        if not n:
            self.bar.hide()
            return
        prot = sum(1 for r in rows if r.get("protected"))
        cap = (f"{prot} protected: needs an extra tick" if prot else
               "reversible" if n == 1 else "both reversible" if n == 2 else "all reversible")
        self.bar.set_text(f"<b>{n} selected</b>", cap)
        kinds = ("suggested-action", "destructive-action")
        ra = self._remove_action()
        ok, rest = self.split(ra, rows)
        tail = f" ({self.skip_text(rest)})" if rest and ok else ""
        if ra == "restore":
            self.b_remove.set_label(f"Restore {plural(len(ok), 'app')}…{tail}")
            set_kind(self.b_remove, "suggested-action", kinds)
        else:
            self.b_remove.set_label(f"Remove {plural(len(ok), 'app')}…{tail}" if ok else "Remove")
            set_kind(self.b_remove, "destructive-action", kinds)
        self.b_remove.set_sensitive(bool(ok))
        back = self.split("restore", rows)[0] if ra == "uninstall" and ok else []
        self.b_restore.set_label(f"Restore {len(back)}…")
        self.b_restore.set_visible(bool(back))
        da = self._disable_action()
        dok, drest = self.split(da, rows)
        self.b_disable.set_label(("Enable" if da == "enable" else "Disable") + (f" {len(dok)}" if drest and dok else ""))
        self.b_disable.set_sensitive(bool(dok))
        self.b_disable.set_tooltip_text(f"Leaves out {self.skip_text(drest)}" if drest and dok else None)
        self.bar.show()

    # ---- data ----
    def refresh(self):
        self.head_sub.set_text("Loading the app list…")
        s, u = self.serial, self.app.user

        def work():
            bloat = {r["package"] for p in debloat.load_profiles().values() for r in p["packages"]
                     if r["risk"] != "risky"}
            return apps.list_apps(Device(s), user=u), bloat
        if self.loaded_for != (s, u):                  # another phone or user: never act on the old list
            self.loaded_for = None
            self.rows = {}
            self.table.set_rows([])
            self._sel_changed()
        self.app.bg(work, self.same_phone(self._fill), self.same_phone(
            lambda e: (self.head_sub.set_text("Could not read the app list"), self.app.toast(str(e), True))))

    def _fill(self, res):
        rows, self.bloat = res
        self.loaded_for = (self.serial, self.app.user)
        keep = set(self.table.checked())
        self.rows = {r["package"]: r for r in rows}
        out = []
        for r in rows:
            p = r["package"]
            name = r.get("label") or p
            size = (r.get("size_code") or 0) + (r.get("size_data") or 0)
            inst = INSTALLERS.get(r.get("installer") or "", r.get("installer") or "")
            meta = [esc(p), "Preinstalled" if r["system"] else "Yours", fmt_bytes(size) if size else "",
                    f"v{r['version_code']}" if r.get("version_code") else "",
                    f"from {esc(inst)}" if inst and not r["system"] else ""]
            pills = []
            if r["state"] == "removed":
                pills.append(("Removed", "mute"))
            elif r["state"] == "archived":
                pills.append(("Archived", "info"))
            elif r["state"] == "disabled":
                pills.append(("Disabled", "mute"))
            if r.get("protected"):
                pills.append(("Protected", "info"))
            elif p in self.bloat and r["state"] not in ("removed", "archived"):
                pills.append(("Bloat", "warn"))
            spec = avatar_spec(name, p)
            out.append({"key": p, "check": p in keep, "pills": pills, "sortname": name,
                        "title": f"<i>{esc(name)}</i>" if r.get("label_guess") else esc(name),
                        "subtitle": " · ".join(m for m in meta if m),
                        "avatar": spec.split("|")[0] + "|" + GREY if r.get("protected") else spec,
                        "sort": {"size": size, "version": r.get("version_code") or 0},
                        "tooltip": (f"Protected: {r['protected']}" if r.get("protected") else
                                    "Archived by Android to save space: tap its icon on the phone or reinstall it "
                                    "from the store" if r["state"] == "archived" else
                                    "Label guessed from the package name" if r.get("label_guess") else None)})
        self.table.set_rows(out)
        mine = sum(1 for r in rows if not r["system"])
        removed = sum(1 for r in rows if r["state"] == "removed")
        archived = sum(1 for r in rows if r["state"] == "archived")
        u = self.app.user
        who = f"{user_label(self.app.user_info(u))} (user {u}) · " if u else ""
        self.head_sub.set_text(f"{who}{plural(len(rows), 'app')} · {mine} installed by you · {len(rows) - mine} came "
                               "with the phone" + (f" · {removed} removed" if removed else "")
                               + (f" · {archived} archived" if archived else ""))
        self._refilter()
        self._sel_changed()

    # ---- actions ----
    def _run(self, act):
        picked = self.table.checked()
        if not picked:
            return self.app.toast("Select some apps first")
        why = CAPS_FEATURE.get(act) and self.app.why_not(CAPS_FEATURE[act])
        if why:
            return self.app.toast(f"{APP_ACTIONS[act][0].rstrip('…')}: {why}", True)
        lab, title, expl, tag, danger = APP_ACTIONS[act]
        u = self.app.user
        expl = expl.replace("--user 0", f"--user {u}") + (f" Only Android user {u} "
                                                           f"({user_label(self.app.user_info(u))}) is affected."
                                                           if u else "")
        rows, rest = self.split(act, [self.rows.get(p, {"package": p, "label": p}) for p in picked])
        if not rows:
            return self.app.toast(f"{lab.rstrip('…')} doesn't apply to the selected apps ({self.skip_text(rest)})")
        pk = [r["package"] for r in rows]
        what = (rows[0].get("label") or pk[0]) if len(pk) == 1 else plural(len(pk), "app")
        notes, extra_w = [], []
        if rest:
            notes.append(f"Leaving out {plural(len(rest), 'app')} ({self.skip_text(rest)}): "
                         f"“{lab.rstrip('…')}” doesn't apply to {'it' if len(rest) == 1 else 'them'}.")
        perm = entry("android.permission.CAMERA", width=30)
        op, mode = entry("RUN_ANY_IN_BACKGROUND", width=24), combo([(m, m) for m in ("allow", "ignore", "deny",
                                                                                    "default", "foreground")])
        if act in ("grant", "revoke"):
            extra_w.append(ActionRow("Permission", "Full name, e.g. android.permission.CAMERA", suffix=[perm]))
        if act == "appops":
            extra_w.append(ActionRow("App-op and mode", "e.g. RUN_ANY_IN_BACKGROUND", suffix=[op, mode]))
        force = Gtk.CheckButton(label="Include protected packages")
        prot = [r for r in rows if r.get("protected")]
        if prot:
            notes.append(f"{plural(len(prot), 'selected app is', 'selected apps are')} protected ("
                         f"{', '.join(r.get('label') or r['package'] for r in prot[:3])}"
                         f"{'…' if len(prot) > 3 else ''}). They are skipped unless you tick the box below: removing "
                         "core packages can stop the phone from booting or calling.")
            extra_w.append(ActionRow("Include protected packages", "Can make the phone unusable", suffix=[force]))
        if act == "clear-data":
            notes.append("Clearing data deletes the app's files, logins and settings. It cannot be undone.")
        extra = None
        if extra_w:
            extra = BoxedList(*extra_w)

        def params():
            pr = {"force": force.get_active()}
            if act in ("grant", "revoke"):
                pr["permission"] = perm.get_text().strip()
            if act == "appops":
                pr["op"], pr["mode"] = op.get_text().strip(), mode.get_active_id()
            if act == "clear-data":
                pr["confirm_irreversible"] = True
            return pr
        s = self.app.serial
        items = [(r.get("label") or r["package"], r["package"],
                  ("Protected", "info") if r.get("protected") and tag else tag) for r in rows]
        if not self.app.ask(title.format(n=what), expl, items=items, notes=notes, danger=danger, extra=extra,
                            ok=f"{lab.rstrip('…')} {what}" if act in ("uninstall", "disable", "restore", "enable")
                            else lab.rstrip("…"),
                            commands=None if act in ("save-apk",) else
                            lambda: (lambda ctx, pr=params(): apps.run_action(Device(s, ctx), ctx, act, pk, pr,
                                                                              user=u))):
            return
        pr = params()

        def done(sm):
            if not sm["dry_run"]:
                self.table.set_checked(pk, False)
                self._sel_changed()
                self.app.mark_stale(AppsPage, UndoPage, DebloatPage)
        self.app.run_job(f"{apps.ACTIONS[act]}: {plural(len(pk), 'app')}" + (f" (user {u})" if u else ""),
                         lambda ctx: apps.run_action(Device(s, ctx), ctx, act, pk, pr, user=u), kind="apps",
                         on_done=done)

    def _detail(self, pkg):
        r = self.rows.get(pkg, {"label": pkg, "package": pkg})
        name = r.get("label") or pkg
        dlg = Gtk.Dialog(title="App details", transient_for=self.app, modal=False)
        dlg.add_button("Close", Gtk.ResponseType.CLOSE)
        dlg.connect("response", lambda d, _r: d.destroy())
        dlg.set_default_size(620, 640)
        head = hbox(avatar(avatar_spec(name, pkg), 48),
                    vbox(label(name, css="pk-dialog-title"), label(pkg, css="pk-caption", selectable=True), spacing=2),
                    spacing=14)
        body = vbox(head, spinner_row("Reading the app…"), spacing=18)
        for m in ("top", "bottom", "start", "end"):
            getattr(body, f"set_margin_{m}")(20)
        dlg.get_content_area().pack_start(scrolled(body), True, True, 0)
        dlg.show_all()
        s, u = self.serial, self.app.user

        def act(action, params):
            dlg.destroy()
            self.app.run_job(f"{apps.ACTIONS[action]}: {pkg}",
                             lambda ctx: apps.run_action(Device(s, ctx), ctx, action, [pkg], params, user=u),
                             kind="apps",
                             on_done=lambda sm: sm["dry_run"] or self.app.mark_stale(AppsPage, UndoPage))

        def show(d):
            for c in body.get_children()[1:]:
                body.remove(c)
                c.destroy()
            det = Group("Details")
            for k, v in (("Version", f"{d.get('versionName') or '?'} ({d.get('versionCode') or r.get('version_code') or '?'})"),
                         ("Target SDK", d.get("targetSdk")), ("Installed", d.get("firstInstallTime")),
                         ("Updated", d.get("lastUpdateTime")),
                         ("Installer", d.get("installerPackageName") or r.get("installer")),
                         ("Battery whitelist", d.get("battery_whitelist") or "no"),
                         ("APK files", len(d.get("paths") or [])), ("Protected", r.get("protected") or "no")):
                det.add_row(ActionRow(k, "–" if v in (None, "") else str(v), selectable_sub=True))
            perms = Group("Runtime permissions", "Grant or revoke like the phone's own permission screen.",
                          placeholder="No runtime permissions.")
            for n, p in (d.get("permissions") or {}).items():
                if not p.get("runtime"):
                    continue
                g = p.get("granted")
                perms.add_row(ActionRow(n.replace("android.permission.", ""), n, suffix=[
                    pill("Allowed" if g else "Denied", "ok" if g else "mute"),
                    flat("Revoke" if g else "Grant", lambda n=n, g=g: act("revoke" if g else "grant",
                                                                          {"permission": n}))]))
            ops = d.get("appops") or {}
            opg = Group("App-ops", "", ActionRow("  ·  ".join(f"{k}: {v}" for k, v in ops.items()) or "None reported.",
                                                 selectable_sub=True))
            btns = hbox(button("Launch", lambda: act("launch", {})), button("Force stop", lambda: act("force-stop", {})),
                        button("Save APK to laptop", lambda: act("save-apk", {})), spacing=8)
            for w in (det, perms, opg, btns):
                body.pack_start(w, False, False, 0)
            body.show_all()
        self.app.bg(lambda: apps.app_detail(Device(s), pkg, user=u), show,
                    lambda e: (body.pack_start(note(str(e), "bad"), False, False, 0), body.show_all()))


RISK_PILLS = {"safe": ("Safe", "ok"), "caution": ("Caution", "warn"), "risky": ("Risky", "bad")}


def debloat_status_pill(status):
    s = status.split(":")[0].split(" (")[0]
    return {"will uninstall": ("Will remove", "info"), "will disable": ("Will disable", "info"),
            "will disable instead": ("Will disable instead", "warn"), "not possible over adb": ("Not possible", "bad"),
            "already removed": ("Removed", "mute"), "already disabled": ("Disabled", "mute"),
            "not installed": ("Not installed", "mute"), "protected": ("Protected", "mute"),
            "risky": ("Needs ‘Include risky’", "mute")}.get(s, (s, "mute"))


class DebloatPage(Page):
    title, icon, group = "Debloat", "edit-clear-all-symbolic", "PHONE"
    subtitle = "Remove preinstalled apps you don't use, from a curated profile. Every change can be undone from History."

    def build(self):
        self.profiles = {}
        self.preview_data = None
        self.prof = Gtk.ComboBoxText()
        self.prof.connect("changed", lambda *_: self._desc())
        self.risky, self.gms = Gtk.Switch(), Gtk.Switch()
        self.risky.connect("notify::active", lambda *_: self.preview_data and self.preview())
        self.gms.connect("notify::active", lambda *_: self.preview_data and self.preview())
        self.row_prof = ActionRow("Profile", "", prefix="view-list-symbolic",
                                  suffix=[self.prof, button("Preview", self.preview, style="suggested-action")])
        opts = Group("Profile", "Compare a profile with this phone, untick anything you want to keep, then apply it as "
                     "one undoable batch.", self.row_prof,
                     ActionRow("Include risky apps", "Risky apps can break features you use; they're never ticked for "
                               "you", prefix="dialog-warning-symbolic", suffix=[self.risky]),
                     ActionRow("Allow Google Play services", "Lets a profile touch Play services and the services "
                               "framework. Almost never wise", prefix="security-medium-symbolic", suffix=[self.gms]))
        self.table = ListView(check=True, prefix="avatar", on_toggle=lambda *_: self._n(), scroll=False, fill=False,
                              empty=("Pick a profile and press Preview", "Nothing changes until you apply."))
        self.counts = label("", css="pk-group-desc", wrap=True)
        self.user_note = note("Debloat profiles apply to the phone's owner (user 0). For another user, select apps on "
                              "the Apps page.", "info")
        self.user_note.set_no_show_all(True)
        rows = vbox(vbox(label("What will happen", css="pk-group-title"), self.counts, spacing=2), self.user_note,
                    self.table.widget, spacing=8)
        self.apply_btn = button("Apply", self._apply, style="destructive-action")
        self.bar = ActionBar(button("Safe only", self._safe_only), button("Clear", lambda: (
            self.table.set_checked(self.table.checked(), False), self._n())), self.apply_btn)
        return self.layout(opts, rows, footer=self.bar,
                           actions=[button("Import community list (UAD-ng)…", self._import_dialog,
                                           tooltip="Turn UAD-ng's community debloat list into profiles"),
                                    button("New profile…", self._new_profile, tooltip="Make a profile from a list "
                                                                                       "of packages")])

    def caps_changed(self):
        self.user_note.set_visible(bool(self.app.user))

    def refresh(self):
        self._load_profiles()

    def _load_profiles(self):
        cur = self.prof.get_active_id()
        self.profiles = debloat.load_profiles()
        self.prof.remove_all()
        for pid, p in self.profiles.items():
            self.prof.append(pid, f"{p['name']} ({len(p['packages'])})")
        self.prof.set_active_id(cur if cur in self.profiles else next(iter(self.profiles), None))
        self._desc()

    def select_profile(self, pid):
        if pid in self.profiles:
            self.prof.set_active_id(pid)
            self.preview()

    def _desc(self):
        p = self.profiles.get(self.prof.get_active_id() or "")
        self.row_prof.set_subtitle(p["description"] if p else "")
        self.preview_data = None
        self.table.set_rows([])
        self.table.set_empty("Press Preview to compare this profile with the phone", "Nothing changes until you apply.")
        self.counts.set_text("")
        self._n()

    def preview(self):
        pid = self.prof.get_active_id()
        if not pid:
            return
        self.counts.set_text("Comparing with the phone…")
        s, risky, gms = self.serial, self.risky.get_active(), self.gms.get_active()
        self.app.bg(lambda: debloat.preview(Device(s), debloat.get_profile(pid), include_risky=risky, allow_gms=gms),
                    self.same_phone(self._show), lambda e: (self.counts.set_text(""), self.app.toast(str(e), True)))

    def _show(self, pv):
        self.preview_data = pv
        c = pv["counts"]
        self.counts.set_text(" · ".join(f"{v} {k}" for k, v in c.items()) + (
            ". Safe rows are ticked for you." if any(r["selected"] for r in pv["rows"]) else
            ". Nothing is ticked for you: review each row." if any(r["actionable"] for r in pv["rows"]) else "."))
        rows = []
        for r in sorted(pv["rows"], key=lambda r: not r["actionable"]):    # what can happen first
            name = r.get("label") or r["package"]
            rows.append({"key": r["package"], "check": r["selected"], "sensitive": r["actionable"],
                         "title": esc(name), "subtitle": " · ".join(x for x in (esc(r["package"]), esc(r.get("note")))
                                                                     if x),
                         "avatar": avatar_spec(name, r["package"]),
                         "pills": [debloat_status_pill(r["status"]), RISK_PILLS.get(r["risk"], (r["risk"], "mute"))],
                         "tooltip": r["status"] + (f"\n{r['note']}" if r.get("note") else "")})
        self.table.set_empty("Nothing in this profile is on the phone", "")
        self.table.set_rows(rows)
        self._n()

    def _n(self):
        pk = self.table.checked()
        n = len(pk)
        if not n:
            self.bar.hide()
            return
        acts = {r["package"]: self._act(r) for r in (self.preview_data or {}).get("rows", [])}
        dis = sum(acts.get(p) == "disable" for p in pk)
        self.apply_btn.set_label(f"Disable {plural(n, 'app')}…" if dis == n else
                                 f"Remove {plural(n, 'app')}…" if not dis else f"Apply to {plural(n, 'app')}…")
        self.bar.set_text(f"<b>{n} selected</b>", "reversible" if n == 1 else "both reversible" if n == 2
                          else "all reversible")
        self.bar.show()

    @staticmethod
    def _act(r):
        """What will really happen to a row: Android 17 disables system apps a profile says to remove."""
        return "disable" if r["action"] == "disable" or r.get("status", "").startswith("will disable") else "uninstall"

    def _safe_only(self):
        if not self.preview_data:
            return
        self.table.set_checked(self.table.checked(), False)
        self.table.set_checked([r["package"] for r in self.preview_data["rows"] if r["actionable"] and r["risk"] == "safe"])
        self._n()

    def _apply(self):
        pk = self.table.checked()
        if not pk or not self.preview_data:
            return
        prof = debloat.get_profile(self.prof.get_active_id())
        by = {r["package"]: r for r in self.preview_data["rows"]}
        dis = [p for p in pk if p in by and self._act(by[p]) == "disable"]
        rem = len(pk) - len(dis)
        parts = ([f"{plural(rem, 'app')} will be removed for your user"] if rem else []) + \
                ([f"{plural(len(dis), 'app')} disabled"] if dis else [])
        items = [(by.get(p, {}).get("label") or p, p + (" · disable" if p in dis else ""), ("Reversible", "ok"))
                 for p in pk]
        inst = sorted({by[p]["note"] for p in pk if p in by and by[p].get("note") and
                       by[p].get("status", "").endswith("instead")})
        s, risky, gms = self.serial, self.risky.get_active(), self.gms.get_active()
        fn = (lambda ctx: debloat.apply(Device(s, ctx), ctx, prof, pk, include_risky=risky, allow_gms=gms))
        if not self.app.ask(f"Apply “{prof['name']}”?", " and ".join(parts) + ". Each one can be put back from "
                            "History, one by one or all at once.", items=items, danger=True, notes=inst,
                            ok=self.apply_btn.get_label().rstrip("…"), commands=lambda: fn):
            return

        def done(sm):
            if not sm["dry_run"]:
                self.app.mark_stale(AppsPage, UndoPage)
                self.preview()
        self.app.run_job(f"Debloat: {prof['name']}", fn, kind="debloat", on_done=done)

    def _new_profile(self):
        dlg = Gtk.Dialog(title="New debloat profile", transient_for=self.app, modal=True)
        dlg.add_button("Cancel", Gtk.ResponseType.CANCEL)
        dlg.add_button("Save profile", Gtk.ResponseType.OK).get_style_context().add_class("suggested-action")
        dlg.set_default_size(560, -1)
        ta = mono_text("")
        ta.set_editable(True)
        ta.set_cursor_visible(True)
        pid, pname = entry("my-phone", width=18), entry("My phone", width=24)
        pact = combo([("uninstall", "Remove"), ("disable", "Disable")])
        area = dlg.get_content_area()
        area.set_spacing(12)
        area.set_border_width(18)
        area.pack_start(label("Make a profile from a list", css="pk-dialog-title"), False, False, 0)
        area.pack_start(label("One package per line. “package:” prefixes and trailing text are ignored, so the output "
                              "of `pm list packages` works as is.", wrap=True, css="pk-sub"), False, False, 0)
        area.pack_start(cls(vbox(scrolled(ta, min_h=200, vexpand=False)), "pk-logframe"), False, False, 0)
        area.pack_start(BoxedList(ActionRow("Id", "File name, letters and dashes", suffix=[pid]),
                                  ActionRow("Name", suffix=[pname]), ActionRow("Action", "For every package",
                                                                                suffix=[pact])), False, False, 0)
        dlg.show_all()
        if dlg.run() == Gtk.ResponseType.OK:
            buf = ta.get_buffer()
            self._save(buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False), pid.get_text(),
                       pname.get_text(), pact.get_active_id())
        dlg.destroy()

    def _save(self, text, pid, name, action):
        try:
            prof = debloat.profile_from_list(text, pid=pid or "custom", name=name or "Custom", action=action)
            f = debloat.save_user_profile(prof)
        except (BadInput, OSError) as e:
            return self.app.toast(str(e), True)
        self.app.toast(f"Saved {f}")
        self._load_profiles()
        self.prof.set_active_id(f.stem)

    # ---- UAD-ng community list ----
    def _import_dialog(self):
        uadimport = uad()
        dlg = Gtk.Dialog(title="Import community list", transient_for=self.app, modal=True)
        dlg.add_button("Cancel", Gtk.ResponseType.CANCEL)
        dlg.add_button("Import", Gtk.ResponseType.OK).get_style_context().add_class("suggested-action")
        dlg.set_default_size(600, -1)
        area = dlg.get_content_area()
        area.set_spacing(12)
        area.set_border_width(18)
        area.pack_start(label("Import the UAD-ng community list", css="pk-dialog-title"), False, False, 0)
        area.pack_start(label("Universal Android Debloater Next Generation (UAD-ng) keeps a large community list of "
                              "preinstalled packages. Gadgetry turns it into debloat profiles: one per phone maker, "
                              "plus Google, carrier and other lists. To stay safe every row only disables (reversible), "
                              "nothing is ticked for you, and UAD-ng's “Unsafe” entries and Gadgetry's protected "
                              "packages are left out.", wrap=True, css="pk-sub", max_chars=72), False, False, 0)
        rb_file = Gtk.RadioButton()
        rb_url = Gtk.RadioButton.new_from_widget(rb_file)
        chooser = Gtk.FileChooserButton(title="uad_lists.json", action=Gtk.FileChooserAction.OPEN)
        flt = Gtk.FileFilter()
        flt.set_name("UAD-ng list (JSON)")
        flt.add_pattern("*.json")
        chooser.add_filter(flt)
        chooser.set_width_chars(18)
        chooser.connect("file-set", lambda *_: rb_file.set_active(True))
        only = Gtk.Switch(active=bool(self.serial), sensitive=bool(self.serial))
        area.pack_start(BoxedList(
            ActionRow("A file I downloaded", "uad_lists.json from the UAD-ng project", prefix=rb_file,
                      suffix=[chooser]),
            ActionRow("Download it from GitHub", uadimport.DEFAULT_URL.split("//", 1)[-1].split("/")[0] + " · the "
                      "UAD-ng repository", prefix=rb_url, tooltip=uadimport.DEFAULT_URL)), False, False, 0)
        area.pack_start(BoxedList(ActionRow("Only apps on this phone", "Leaves out packages this phone doesn't have"
                                            if self.serial else "Connect a phone to filter by its apps",
                                            suffix=[only])), False, False, 0)
        area.pack_start(note(f"The list is GPL-3.0 and maintained by UAD-ng; Gadgetry doesn't ship it. Only the "
                             f"converted profiles are saved, in {tilde(home() / 'profiles')}.", "info"), False, False, 0)
        dlg.show_all()
        r = dlg.run()
        src, path, filt = ("file" if rb_file.get_active() else "url"), chooser.get_filename(), only.get_active()
        dlg.destroy()
        if r == Gtk.ResponseType.OK:
            self.import_uad(src, path, filt)

    def import_uad(self, src, path=None, only_installed=True):
        """src "file" (path) or "url" (uadimport.DEFAULT_URL, after asking). Runs in the background."""
        uadimport = uad()
        if src == "file" and not path:
            return self.app.toast("Pick the uad_lists.json file first")
        if src == "url" and not self.app.ask(
                "Download the UAD-ng list from GitHub?",
                f"Gadgetry downloads uad_lists.json from GitHub ({uadimport.DEFAULT_URL}). The list is GPL-3.0, "
                "maintained by the UAD-ng project (Universal Android Debloater Next Generation). Only the converted "
                "profiles are kept on this laptop.", ok="Download", show_dry=False):
            return
        s = self.serial if only_installed else None
        self.counts.set_text("Importing the UAD-ng list…")

        def work():
            installed = set(apps.device_state(Device(s))["all"]) if s else None
            if src == "url":
                return uadimport.import_url(installed=installed)
            return uadimport.import_file(path, installed=installed)
        self.app.bg(work, self._imported, lambda e: (self.counts.set_text(""),
                                                     self.app.toast(f"Import failed: {e}", True)))

    def _imported(self, r):
        self.last_import = r
        self._load_profiles()
        ids = [p["id"] for p in r["profiles"]]
        pick = uad_oem_profile(self.app.cp, ids)
        self.app.mark_stale(AppsPage)                          # its "Bloat" pills come from the profiles
        self.app.toast(f"Imported {plural(len(ids), 'profile')} from UAD-ng ({r['licence']})"
                       + (f"; showing {self.profiles[pick]['name']}" if pick and pick in self.profiles else ""))
        if pick and self.serial:
            self.select_profile(pick)
        elif ids and ids[0] in self.profiles:
            self.prof.set_active_id(ids[0])


APK_PILLS = {"missing": ("Not installed", "info"), "update": ("Update", "warn"), "same": ("Up to date", "ok"),
             "newer-on-phone": ("Newer on phone", "mute"), "superseded": ("Older copy", "mute"),
             "removed-for-user": ("Removed", "mute"), "unknown": ("Unknown", "mute")}


class ApkPage(Page):
    title, icon, group, needs_device = "App library", "folder-download-symbolic", "PHONE", False
    subtitle = ("Install or update apps from .apk, .apks, .xapk and split-APK folders on this laptop. Nothing is ever "
                "downgraded.")

    def build(self):
        self.folder = Gtk.FileChooserButton(title="APK folder", action=Gtk.FileChooserAction.SELECT_FOLDER)
        f = Path(self.app.apk_folder())
        if f.is_dir():
            self.folder.set_filename(str(f))
        self.folder.set_width_chars(28)
        self.folder.connect("file-set", lambda *_: self.refresh())
        self.status = label("", css="pk-group-desc")
        self.errors = vbox()
        self.table = ListView(check=True, prefix="avatar", on_toggle=lambda *_: self._n(),
                              empty=("No APKs here yet", "Pick a folder with .apk, .apks or .xapk files."))
        self.inst_all = button("Install updates", lambda: self._install(None), style="suggested-action",
                               tooltip="Install or update everything that is missing or older on the phone")
        self.inst_sel = button("Install selected", lambda: self._install(self.table.checked()), style="suggested-action")
        self.bar = ActionBar(button("Clear", lambda: (self.table.set_checked(self.table.checked(), False), self._n())),
                             self.inst_sel)
        self.user_btn = self.app.user_button()
        top = Group("", "", ActionRow("Folder", "Package and version are read from each manifest (no aapt needed)",
                                      prefix="folder-symbolic",
                                      suffix=[self.user_btn, self.folder,
                                              button("", self.refresh, icon="view-refresh-symbolic",
                                                     tooltip="Scan again")]))
        head = vbox(label("Library", css="pk-group-title"), self.status, spacing=2)
        return self.layout(top, self.errors, head, fill=self.table.widget, footer=self.bar, scroll=False,
                           actions=[self.inst_all])

    def refresh(self):
        folder = self.folder.get_filename()
        if not folder:
            self.status.set_text("Pick a folder.")
            return
        self.app.cfg["apk_folder"] = folder
        self.app.save_cfg()
        self.status.set_text("Reading APKs…")
        s, u = self.serial, self.app.user

        def work():
            lib = apklib.scan(folder)
            if s:
                lib["entries"] = apklib.compare(Device(s), lib, user=u)
            return lib
        self.app.bg(work, self.same_phone(self._show), lambda e: (self.status.set_text(""), self.app.toast(str(e), True)))

    def _show(self, lib):
        ents = lib["entries"]
        upd = sum(e.get("status") == "update" for e in ents)
        miss = sum(e.get("status") == "missing" for e in ents)
        self.status.set_text(f"{plural(len(ents), 'entry', 'entries')}" + (f" · {upd} newer than the phone's" if upd else "")
                             + (f" · {miss} not on the phone" if miss else "")
                             + ("" if self.serial else " · connect a phone to compare and install"))
        rows = []
        for e in ents:
            st = e.get("status") or ""
            name = e.get("label") or e["package"]
            dv = e.get("device_version")
            rows.append({"key": e["id"], "check": e.get("wanted"), "avatar": avatar_spec(name, e["package"]),
                         "sensitive": bool(self.serial) and st not in ("newer-on-phone", "superseded"),
                         "title": esc(name), "sortname": name,
                         "subtitle": " · ".join(x for x in (
                             esc(e["package"]), f"library {esc(e.get('version_name') or '')} ({e['version_code']})",
                             f"phone {dv}" if dv is not None else "", esc(e["kind"]),
                             plural(len(e["splits"]), "split") if e.get("splits") else "") if x),
                         "pills": [APK_PILLS.get(st, (st, "mute"))] if st else [], "tooltip": e["path"]})
        self.table.set_rows(rows)
        clear(self.errors)
        errs = lib.get("errors") or []
        if errs:
            self.errors.pack_start(note("Couldn't read: " + "; ".join(f"{Path(x['path']).name}: {x['error']}"
                                                                      for x in errs[:6])
                                        + (f" (+{len(errs) - 6} more)" if len(errs) > 6 else "")), False, False, 0)
            self.errors.show_all()
        self.inst_all.set_sensitive(bool(self.serial))
        self._n()

    def _n(self):
        n = len(self.table.checked())
        if not n or not self.serial:
            self.bar.hide()
            return
        self.inst_sel.set_label(f"Install {n} selected…")
        self.bar.set_text(f"<b>{n} selected</b>", "fresh installs can be undone; updates are kept")
        self.bar.show()

    def _install(self, only):
        if only is not None and not only:
            return self.app.toast("Nothing selected")
        what = (f"Installs or updates {plural(len(only), 'selected entry', 'selected entries')}." if only else
                "Installs every app that is missing on the phone and updates every one that is older than the "
                "library copy.")
        s, folder, u = self.serial, self.folder.get_filename(), self.app.user     # what the dialog names
        if not self.app.ask("Install from your library?", what + (f" For Android user {u} "
                            f"({user_label(self.app.user_info(u))})." if u else "") + " Fresh installs can be undone "
                            "from History; updates are kept (a downgrade would lose app data).", ok="Install"):
            return
        self.app.run_job(f"APK library: install {'selected' if only else 'missing/older'}"
                         + (f" (user {u})" if u else ""),
                         lambda ctx: apklib.install_all(Device(s, ctx), ctx, folder, only, user=u), kind="apk",
                         on_done=lambda sm: sm["dry_run"] or (self.app.mark_stale(AppsPage, UndoPage), self.refresh()))


SETTINGS_PILLS = {"change": ("Change", "info"), "add": ("New", "info"), "blocked-soft": ("Device-specific", "warn"),
                  "blocked-hard": ("Never pushed", "mute"), "same": ("Same", "mute")}


class SettingsPage(Page):
    title, icon, group = "Settings profiles", "emblem-system-symbolic", "DATA"
    subtitle = "Save this phone's settings, or apply a preset or profile. You see exactly what changes first."

    def build(self):
        self.diff_table = None
        presets = Group("Quick presets", "Each one shows the changes before anything is pushed.")
        for p in settingsprof.PRESETS:
            inputs = [(x["name"], entry(x["label"], width=14)) for x in p.get("params") or []]
            presets.add_row(ActionRow(p["label"], p.get("desc") or "", suffix=[w for _, w in inputs] + [
                button("Preview", lambda p=p, inputs=inputs: self.diff_for(
                    {"preset": p["id"], "params": {n: w.get_text().strip() for n, w in inputs}}, p["label"]))]))
        self.snap_name = entry("name (optional)", width=18)
        self.prof_group = Group("Snapshots and profiles", f"Your own profiles: JSON files in {tilde(home())}/settings-profiles/"
                                " (same format as a snapshot; include only the keys you want).")
        self.diff_box = vbox()
        return self.layout(self.diff_box, presets, self.prof_group,
                           actions=[button("Save snapshot", self._snap, style="suggested-action",
                                           tooltip="Save every setting of this phone to the laptop")])

    def refresh(self):
        if getattr(self, "_phone", None) != self.serial:     # a diff worked out against another phone: gone
            self._phone = self.serial
            clear(self.diff_box)
        g = self.prof_group
        g.clear()
        g.add_row(ActionRow("New snapshot", "Saves system, secure and global settings to the laptop",
                            prefix="document-save-symbolic", suffix=[self.snap_name, button("Save", self._snap)]))
        for p in settingsprof.list_profiles():
            g.add_row(ActionRow(p["name"], f"{p.get('model') or ''} {p.get('device') or ''} · {p['keys']} keys".strip(),
                                prefix="document-properties-symbolic", tooltip=p["path"],
                                suffix=[button("Compare", lambda p=p: self.diff_for({"path": p["path"]}, p["name"]))]))

    def _snap(self):
        s, name = self.serial, self.snap_name.get_text()

        def ok(f):
            self.app.toast(f"Saved {f}")
            self.refresh()
        self.app.bg(lambda: settingsprof.save_snapshot(Device(s), name), ok)

    @staticmethod
    def _target(t):
        if t.get("preset"):
            return settingsprof.preset_changes(t["preset"], t.get("params") or {}), t["preset"]
        return settingsprof.load_profile(t["path"]), Path(t["path"]).stem

    def diff_for(self, target, title, allow=None):
        allow = set(allow or ())
        clear(self.diff_box)
        self.diff_box.pack_start(spinner_row(f"Comparing “{title}” with the phone…"), False, False, 0)
        self.diff_box.show_all()
        if self.view.scroller is not None:
            self.view.scroller.get_vadjustment().set_value(0)
        s = self.serial

        def work():
            tgt, lab = self._target(target)
            return settingsprof.diff(settingsprof.snapshot(Device(s)), tgt, list(allow)), lab
        self.app.bg(work, self.same_phone(lambda r: self._show(target, title, allow, *r)),
                    lambda e: (clear(self.diff_box), self.app.toast(str(e), True)))

    def _show(self, target, title, allow, rows, lab):
        clear(self.diff_box)
        diff = [r for r in rows if r["status"] != "same"]
        state = {"allow": allow}
        by = {f"{x['ns']}/{x['key']}": x for x in diff}

        def toggled(key, val):
            if by[key]["status"] == "blocked-soft":                  # ticking a soft-blocked key = allow it, re-diff
                (state["allow"].add if val else state["allow"].discard)(key)
                self.diff_for(target, title, state["allow"])
        t = self.diff_table = ListView(check=True, on_toggle=toggled, fill=False, max_h=380,
                                       empty=("Nothing to change", "The phone already matches."))
        t.set_rows([{"key": k, "check": r["status"] in ("change", "add"), "sensitive": r["status"] != "blocked-hard",
                     "title": f"<tt>{esc(k)}</tt>",
                     "subtitle": f"now {esc(r.get('current') if r.get('current') is not None else '(unset)')}  →  "
                                 f"{esc(r.get('value'))}" + (f" · {esc(r['reason'])}" if r.get("reason") else ""),
                     "pills": [SETTINGS_PILLS.get(r["status"], (r["status"], "mute"))],
                     "tooltip": r.get("reason") and (r["reason"] + (" (tick to allow)" if r["status"] == "blocked-soft"
                                                                    else ""))} for k, r in by.items()])

        def push():
            pick = [k for k in t.checked() if by[k]["status"] not in ("blocked-soft", "blocked-hard")]
            if not pick:
                return self.app.toast("Nothing selected")
            s = self.serial
            tgt, _ = self._target(target)
            fn = (lambda ctx: settingsprof.apply(Device(s, ctx), ctx, tgt, allow=list(state["allow"]), only=pick,
                                                 label=lab))
            if not self.app.ask(f"Change {plural(len(pick), 'setting')}?", "Each old value is kept in History, so you "
                                "can put it back.", items=[(k, f"{by[k].get('current') or '(unset)'} → "
                                                              f"{by[k].get('value')}", ("Reversible", "ok"))
                                                           for k in pick], ok="Push", commands=lambda: fn):
                return
            self.app.run_job(f"Settings: {lab}", fn, kind="settings", on_done=lambda sm: sm["dry_run"] or
                             (self.app.mark_stale(UndoPage), self.diff_for(target, title, state["allow"])))
        head = Gtk.Box(spacing=12)
        head.pack_start(vbox(label(f"Changes: {title}", css="pk-group-title"),
                             label(f"{len(rows) - len(diff)} keys already match. Device-specific keys are pushed only "
                                   "if you tick them.", wrap=True, css="pk-group-desc"), spacing=2), True, True, 0)
        if diff:
            b = button("Push selected…", push, style="suggested-action")
            b.set_valign(Gtk.Align.END)
            head.pack_start(b, False, False, 0)
        close = button("", lambda: clear(self.diff_box), icon="window-close-symbolic", flat=True, tooltip="Close")
        close.set_valign(Gtk.Align.START)
        head.pack_start(close, False, False, 0)
        self.diff_box.pack_start(vbox(head, t.widget, spacing=8), False, False, 0)
        self.diff_box.show_all()


EXPORT_WORDS = (("contacts", "contact"), ("messages", "message"), ("calls", "call"))


def export_text(exports: dict) -> str:
    """'Exports: 312 contacts (contacts-20261205.vcf) · 530 calls' from backup.existing_backups()'s exports."""
    parts = []
    for part, word in EXPORT_WORDS:
        e = exports.get(part)
        if e:
            parts.append(plural(e.get("rows") or 0, word) + (f" ({Path(e['file']).name})" if part == "contacts" else ""))
    return "Exports: " + " · ".join(parts) if parts else ""


class BackupPage(Page):
    title, icon, group, needs_device = "Backup", "drive-harddisk-symbolic", "DATA", False
    feature = "phone-pages"                                   # messages, calls, WhatsApp: phones only
    subtitle = "Incremental backups with phone_backup.py: messages, calls, contacts, app list, shared folders and WhatsApp."

    def build(self):
        self.mode = combo([("pull", "Back up now"), ("push-dry-run", "Show what a restore would put back"),
                           ("devices", "List phones and owners")])
        self.only = entry("e.g. messages,calls,contacts", width=24)
        self.skip = entry("e.g. whatsapp,other", width=24)
        self.key = entry("optional", width=28)
        self.dest = entry("", tilde(backup.default_dest()), width=28)
        self.checks = {k: Gtk.Switch() for k in ("dcim", "no_whatsapp_trigger", "no_lock", "keep_versions")}
        sw_rows = [("dcim", "Include camera photos (DCIM)", "Can be large"),
                   ("no_whatsapp_trigger", "Don't ask WhatsApp for a fresh backup", "Uses the last one on the phone"),
                   ("no_lock", "Don't lock the phone afterwards", ""),
                   ("keep_versions", "Keep old versions of changed files", "")]
        what = Group("What to do", "", ActionRow("Action", "With Preview on, a backup only prints its command and shows "
                                                 "what the existing backup holds", prefix="drive-harddisk-symbolic",
                                                 suffix=[self.mode]))
        opts = Group("Options", "Parts: " + ", ".join(backup.PARTS) + ".",
                     ActionRow("Only these parts", "Comma-separated; empty means everything", suffix=[self.only]),
                     ActionRow("Skip these parts", "", suffix=[self.skip]),
                     *[ActionRow(t, sub, suffix=[self.checks[k]]) for k, t, sub in sw_rows],
                     ActionRow("WhatsApp key file", "For decrypting crypt15 backups", suffix=[self.key]),
                     ActionRow("Backup folder", "", suffix=[self.dest]))
        self.list_group = Group("Existing backups", f"In {tilde(backup.default_dest())}",
                                placeholder=f"No backups under {backup.default_dest()} yet.")
        return self.layout(what, opts, self.list_group,
                           actions=[button("Run", self._run, style="suggested-action")])

    def refresh(self):
        def show(bs):
            self.list_group.clear()
            for x in bs:
                sub = " · ".join(str(v) for v in (x.get("user"), plural(x.get("files") or 0, "file"),
                                                  fmt_bytes(x.get("bytes")),
                                                  f"last run {(x.get('finished') or '')[:16].replace('T', ' ')}"
                                                  if x.get("finished") else "unfinished run") if v)
                ex = export_text(x.get("exports") or {})
                if ex:
                    sub += "\n" + ex
                self.list_group.add_row(ActionRow(x.get("label") or x["name"], sub, prefix="folder-symbolic",
                                                  tooltip=x["path"],
                                                  suffix=[flat("Open", lambda p=x["path"]: self.app.open_path(p))]))
        self.app.bg(backup.existing_backups, show)

    def _run(self):
        mode = self.mode.get_active_id()
        if mode != "devices" and not self.serial:
            return self.app.toast("Connect a phone first")
        opts = {"only": self.only.get_text(), "skip": self.skip.get_text(), "wa_key_file": self.key.get_text(),
                "dest": self.dest.get_text(), **{k: c.get_active() for k, c in self.checks.items()}}
        try:
            backup.build_args(mode, self.serial, opts)
        except BadInput as e:
            return self.app.toast(str(e), True)
        s = self.serial
        if mode == "pull" and not self.app.ask("Back up the phone?", "Keep the phone unlocked if you want a fresh "
                                               "WhatsApp backup. The run takes a few minutes and only copies from the "
                                               "phone.", ok="Start backup"):
            return
        self.app.run_job(f"Backup: {mode}", lambda ctx: backup.run(ctx, mode, s, opts), kind="backup",
                         on_done=lambda _s: self.refresh())


class FilesPage(Page):
    title, icon, group = "Files", "folder-symbolic", "DATA"
    feature = "files"

    @property
    def subtitle(self):                                # at run time: home() can change (GADGETRY_HOME) after import
        return f"Shared storage on the phone (/sdcard). Pulled files go to {tilde(home())}/downloads/."

    def build(self):
        self.cwd = "/sdcard"
        self.entries = {}
        self.entries_for = None                        # the phone the listing came from
        self.crumbs = hbox(spacing=0)
        self.table = ListView(prefix="icon", on_activate=self._open, on_select=lambda _k: self._sel(),
                              empty=("This folder is empty", ""))
        tools = hbox(button("", self._up, icon="go-up-symbolic", tooltip="Up one folder"), self.crumbs, spacing=8)
        tools.pack_end(button("", self.refresh, icon="view-refresh-symbolic", tooltip="Reload"), False, False, 0)
        self.bar = ActionBar(button("Pull to laptop", self._pull), button("Delete…", self._delete,
                                                                         style="destructive-action"))
        return self.layout(tools, fill=self.table.widget, footer=self.bar, scroll=False,
                           actions=[button("Upload here…", self._upload)])

    def refresh(self):
        if self.entries_for not in (None, self.serial):
            self.cwd = "/sdcard"                       # another phone: start at the top again
        self.go(self.cwd)

    def _crumbs(self, path, busy=False):
        clear(self.crumbs)
        parts = path.strip("/").split("/")
        for i, p in enumerate(parts):
            if i:
                self.crumbs.pack_start(label("›", dim=True), False, False, 2)
            target = "/" + "/".join(parts[:i + 1])
            if i == len(parts) - 1:
                self.crumbs.pack_start(label(f"<b>{esc(p)}</b>", markup=True), False, False, 6)
            else:
                self.crumbs.pack_start(flat(p, lambda t=target: self.go(t)), False, False, 0)
        if busy:
            self.crumbs.pack_start(Gtk.Spinner(active=True), False, False, 8)
        self.crumbs.show_all()

    def go(self, path):
        self.cwd = path
        self._crumbs(path, busy=True)
        s = self.serial
        if self.entries_for != s:                      # never offer another phone's files for Delete
            self.entries_for, self.entries = None, {}
            self.table.set_rows([])
            self._sel()

        def show(es):
            self._crumbs(path)
            self.entries_for = s
            self.entries = {e["path"]: e for e in es}
            rows = []
            for e in es:
                when = dt.datetime.fromtimestamp(e["mtime"]).strftime("%Y-%m-%d %H:%M") if e.get("mtime") else ""
                rows.append({"key": e["path"], "icon": file_icon(e), "title": esc(e["name"]), "sortname": e["name"],
                             "subtitle": " · ".join(x for x in ("Folder" if e["dir"] else fmt_bytes(e["size"]), when) if x)})
            self.table.set_rows(rows)
            self._sel()
        self.app.bg(lambda: maint.ls(Device(s), path), self.same_phone(show),
                    lambda e: (self._crumbs(path), self.app.toast(str(e), True)))

    def _sel(self):
        k = self.table.selected_keys()
        e = self.entries.get(k[0]) if k else None
        if not e:
            self.bar.hide()
            return
        self.bar.set_text(f"<b>{esc(e['name'])}</b>", "folder" if e["dir"] else fmt_bytes(e["size"]))
        self.bar.show()

    def _up(self):
        if self.cwd not in ("/sdcard", "/"):
            self.go(self.cwd.rsplit("/", 1)[0] or "/sdcard")

    def _open(self, path):
        e = self.entries.get(path)
        if e and e["dir"]:
            self.go(path)

    def _picked(self):
        k = self.table.selected_keys()
        if not k:
            self.app.toast("Select a file or folder first")
        return k[0] if k else None

    def _pull(self):
        p = self._picked()
        if not p:
            return
        s = self.serial
        self.app.run_job(f"Pull {p}", lambda ctx: str(maint.pull(Device(s, ctx), ctx, p)), kind="files",
                         exclusive=False, dry=False,
                         on_done=lambda sm: sm.get("result") and self.app.toast(f"Saved to {sm['result']}"))

    def _upload(self):
        dlg = Gtk.FileChooserNative(title="Upload to phone", transient_for=self.app, action=Gtk.FileChooserAction.OPEN)
        ok = dlg.run() == Gtk.ResponseType.ACCEPT
        local = dlg.get_filename() if ok else None
        dlg.destroy()
        s, cwd = self.serial, self.cwd
        if not local or not self.app.ask("Upload to the phone?", f"Copies {Path(local).name} "
                                         f"({fmt_bytes(Path(local).stat().st_size)}) into {self.cwd}. Undo removes it "
                                         "again.", ok="Upload"):
            return
        self.app.run_job(f"Upload {Path(local).name} -> {cwd}", lambda ctx: maint.push(Device(s, ctx), ctx, local, cwd),
                         kind="files", on_done=lambda _s: self.go(cwd))

    def _delete(self):
        p = self._picked()
        if not p:
            return
        perm = Gtk.CheckButton(label="Delete permanently (no trash copy)")
        s, cwd = self.serial, self.cwd                 # the phone the listing is from, not one picked meanwhile
        e = self.entries.get(p) or {}
        if not self.app.ask(f"Delete {e.get('name') or p}?", "A copy is pulled to the Gadgetry trash on the laptop first "
                            "(up to 2 GB), so History can put it back.",
                            items=[(e.get("name") or p, p, ("Reversible", "ok"))], extra=perm, ok="Delete", danger=True):
            return
        permanent = perm.get_active()
        self.app.run_job(f"Delete {p}", lambda ctx: maint.delete(Device(s, ctx), ctx, p, permanent), kind="files",
                         on_done=lambda sm: (self.go(cwd), sm["dry_run"] or self.app.mark_stale(UndoPage)))


MAINT = {"trim-caches": ("Clear all app caches", "Android deletes cached files of every app. Harmless; apps rebuild "
                         "them.", "Clear"),
         "kill-all": ("Kill background apps", "Stops background processes (not the app on screen).", "Kill"),
         "batterystats-reset": ("Reset battery stats", "Clears the battery usage history.", "Reset"),
         "media-rescan": ("Rescan media", "Makes new photos and music show up in apps.", "Rescan"),
         "wake": ("Wake the screen", "", "Wake"), "lock": ("Lock the phone", "Turns the screen off.", "Lock")}


class ToolsPage(Page):
    title, icon, group = "Tools", "applications-utilities-symbolic", "MORE"
    subtitle = "Screenshots, recording, mirroring, logs, maintenance and a look at apps with special access."

    def build(self):
        self.shot = Gtk.Image()
        self.shot_path = None
        self.secs = Gtk.SpinButton.new_with_range(1, 180, 1)
        self.secs.set_value(30)
        self.disp = Gtk.SpinButton.new_with_range(0, 9, 1)
        self.disp.set_tooltip_text("Which display to record: 0 is the main screen (foldables and external screens "
                                   "have more)")
        self.shot_row = ActionRow("Last screenshot", "", prefix=self.shot,
                                  suffix=[button("Open", lambda: self.shot_path and self.app.open_path(self.shot_path))])
        self.shot_row.set_no_show_all(True)
        screen = Group("Screen", "Captures are saved on the laptop.",
                       ActionRow("Screenshot", "", prefix="camera-photo-symbolic",
                                 suffix=[button("Take screenshot", self._shot, style="suggested-action")]),
                       self.shot_row,
                       self._rec_row(),
                       ActionRow("Mirror", "A scrcpy window (1280 px, 30 fps). Uses noticeable CPU while open",
                                 prefix="video-display-symbolic",
                                 suffix=[button("Start", self._mirror), button("Stop", self._mirror_stop)]))
        self.lpkg, self.lgrep = entry("package (optional)", width=20), entry("text", width=10)
        self.lprio = combo([(p, p) for p in "VDIWEF"], "I")
        logcat = Group("Logcat", "Streams into the job panel; stop it there. The package filter follows the app's "
                       "current process, so the app must be running.",
                       ActionRow("Live log", "Package, lowest priority, text", prefix="utilities-terminal-symbolic",
                                 suffix=[self.lpkg, self.lprio, self.lgrep, button("Start", self._logcat)]))
        mt = Group("Maintenance", "")
        for what, (lab, warn, verb) in MAINT.items():
            mt.add_row(ActionRow(lab, warn, suffix=[button(verb, lambda w=what, l=lab, m=warn: self._simple(w, l, m))]))
        rb = Group("Restart", "", *[ActionRow(t, sub, suffix=[button(v, lambda m=m: self._reboot(m),
                                                                     style=None if m == "system" else "destructive-action")])
                                    for m, t, sub, v in (("system", "Restart the phone", "", "Restart"),
                                                         ("recovery", "Restart into recovery", "You'll need the phone's "
                                                          "buttons to get out", "Recovery"),
                                                         ("bootloader", "Restart into the bootloader", "You'll need the "
                                                          "phone's buttons to get out", "Bootloader"))])
        self.txt, self.url = entry("text to type on the phone", width=24), entry("https://…", width=24)
        send = Group("Send to phone", "",
                     ActionRow("Type text", "Into whatever field has focus", prefix="input-keyboard-symbolic",
                               suffix=[self.txt, button("Type", self._type)]),
                     ActionRow("Open a link", "In the phone's browser", prefix="web-browser-symbolic",
                               suffix=[self.url, button("Open", self._url)]),
                     ActionRow("Folder sizes in /sdcard", "Listed in the job panel", prefix="drive-harddisk-symbolic",
                               suffix=[button("Measure", self._sizes)]))
        self.listen = Group("Apps with special access", "Accessibility services can read and control the screen; "
                            "notification listeners read every notification. Review anything you don't recognise.")
        self.captures = Group("Recent screenshots and recordings", "", placeholder="None yet.")
        return self.layout(screen, logcat, self.listen, mt, rb, send, self.captures)

    def _rec_row(self):
        self.rec_row = ActionRow("Record the screen", "", prefix="media-record-symbolic",
                                 suffix=[self.secs, label("s", dim=True), label("display", dim=True), self.disp,
                                         button("Record", self._record)])
        return self.rec_row

    def caps_changed(self):
        long_why, disp_why = self.app.why_not("screenrecord-long"), self.app.why_not("display-id")
        limit = 180 if long_why or not self.app.cp else 1800
        self.secs.set_range(1, limit)
        self.secs.set_tooltip_text(f"Up to {limit // 60} minutes" + (f" ({long_why})" if long_why else ""))
        self.rec_row.set_subtitle(f"Up to {limit // 60} minutes" + (f" ({long_why})" if long_why else "")
                                  + "; pulled to the laptop, then deleted from the phone")
        self.disp.set_sensitive(not disp_why)
        if disp_why:
            self.disp.set_value(0)
            self.disp.set_tooltip_text(f"Choosing a display {disp_why}")
        why = self.app.why_not("logcat-app")
        self.lpkg.set_sensitive(not why)
        self.lpkg.set_tooltip_text(f"Filtering by app {why}" if why else "Only this app's lines (it must be running)")

    def refresh(self):
        s = self.serial
        self.listen.clear()
        self.listen.add_row(ActionRow("Loading…", prefix=Gtk.Spinner(active=True)))

        def show(lst):
            self.listen.clear()
            for kind, title in (("accessibility", "Accessibility"), ("notification", "Notification listener"),
                                ("device_admin", "Device admin")):
                for c in lst.get(kind) or []:
                    tail = (label("remove in Settings › Security", css="pk-caption") if kind == "device_admin" else
                            button("Turn off", lambda k=kind, c=c: self._listener(k, c)))
                    self.listen.add_row(ActionRow(c.split("/")[0], c, suffix=[pill(title, "warn" if kind ==
                                                                                   "accessibility" else "mute"), tail],
                                                  prefix=avatar(avatar_spec(apps.label_for(c.split("/")[0])[0],
                                                                            c.split("/")[0]), 30),
                                                  selectable_sub=True))
            if not any(lst.get(k) for k in ("accessibility", "notification", "device_admin")):
                self.listen.add_row(ActionRow("No app has special access", prefix="security-high-symbolic",
                                              suffix=[pill("OK", "ok")]))
        self.app.bg(lambda: maint.listeners(Device(s)), self.same_phone(show))
        self._captures()

    def _captures(self):
        s = self.serial

        def work():
            folder = home() / "captures" / safe_name(Device(s).key())
            fs = sorted(folder.glob("*"), key=lambda f: f.stat().st_mtime, reverse=True)[:15] if folder.is_dir() else []
            return folder, [(f, f.stat().st_size) for f in fs]

        def show(r):
            folder, fs = r
            self.captures.clear()
            for f, size in fs:
                self.captures.add_row(ActionRow(f.name, fmt_bytes(size), prefix="image-x-generic-symbolic" if
                                            f.suffix.lower() == ".png" else "video-x-generic-symbolic",
                                            suffix=[flat("Open", lambda f=f: self.app.open_path(f))]))
            if folder.is_dir():
                self.captures.add_row(ActionRow("Captures folder", str(folder), prefix="folder-symbolic",
                                            suffix=[flat("Open folder", lambda: self.app.open_path(folder))]))
        self.app.bg(work, self.same_phone(show))

    def _shot(self):
        s = self.serial

        def show(path):
            self.shot_path = path
            try:
                self.shot.set_from_pixbuf(GdkPixbuf.Pixbuf.new_from_file_at_scale(str(path), -1, 240, True))
            except GLib.Error:
                self.shot.clear()
            self.shot_row.set_subtitle(str(path))
            self.shot_row.set_no_show_all(False)
            self.shot_row.show_all()
            self.app.toast(f"Saved {tilde(path)}")
            self._captures()
        self.app.bg(lambda: maint.screenshot(Device(s)), show)

    def _record(self):
        s, secs = self.serial, int(self.secs.get_value())
        disp = int(self.disp.get_value()) if self.disp.get_sensitive() and self.disp.get_value() else None

        def done(sm):
            if sm.get("result") and sm["result"] != "None":
                self.app.toast(f"Saved {sm['result']}")
            self._captures()
        self.app.run_job(f"Screen record {secs}s" + (f" (display {disp})" if disp else ""),
                         lambda ctx: str(maint.screenrecord(Device(s, ctx), ctx, secs, 6, display_id=disp)),
                         kind="record", on_done=done)

    def _mirror(self):
        s = self.serial
        self.app.bg(lambda: maint.scrcpy_start(s, 1280, 30, False), lambda _r: self.app.toast("Mirroring window opened"))

    def _mirror_stop(self):
        s = self.serial
        self.app.bg(lambda: maint.scrcpy_stop(s), lambda _r: self.app.toast("Mirroring stopped"))

    def _logcat(self):
        s, pkg, prio, grep = self.serial, self.lpkg.get_text().strip(), self.lprio.get_active_id(), self.lgrep.get_text()
        self.app.run_job(f"logcat {pkg or 'all'} {prio}+", lambda ctx: maint.logcat(Device(s, ctx), ctx, pkg, prio, grep),
                         kind="logcat", exclusive=False, dry=False)

    def _simple(self, what, lab, warn):
        s = self.serial
        fn = (lambda ctx: maint.simple(Device(s, ctx), ctx, what))
        if not self.app.ask(f"{lab}?", warn, ok=lab, commands=lambda: fn):
            return
        self.app.run_job(maint.SIMPLE[what][1], fn, kind="tool")

    def _reboot(self, mode):
        msg = "The phone restarts." if mode == "system" else f"The phone restarts into {mode}. You'll need its buttons " \
                                                             "to get out."
        s = self.serial
        fn = (lambda ctx: maint.reboot(Device(s, ctx), ctx, mode))
        if not self.app.ask("Restart the phone?" if mode == "system" else f"Restart into {mode}?", msg, ok="Restart",
                            danger=True, commands=lambda: fn):
            return
        self.app.run_job(f"Reboot ({mode})", fn, kind="tool")

    def _type(self):
        s, t = self.serial, self.txt.get_text()
        self.app.run_job("Type text on phone", lambda ctx: maint.send_text(Device(s, ctx), ctx, t), kind="tool")

    def _url(self):
        s, u = self.serial, self.url.get_text()
        self.app.run_job("Open URL on phone", lambda ctx: maint.open_url(Device(s, ctx), ctx, u), kind="tool")

    def _sizes(self):
        s = self.serial

        def run(ctx):
            rows = info.sdcard_usage(Device(s, ctx))
            for r in rows:
                ctx.log(f"{r['bytes'] / 1e6:>10.1f} MB  {r['path']}")
            return rows
        self.app.run_job("Folder sizes in /sdcard", run, kind="storage", exclusive=False, dry=False)

    def _listener(self, kind, comp):
        s = self.serial
        fn = (lambda ctx: maint.set_listener(Device(s, ctx), ctx, kind, comp, False))
        if not self.app.ask(f"Turn off {kind} access?", f"{comp} loses its {kind} access. You can turn it back on from "
                            "History or in the phone's settings.", items=[(comp.split("/")[0], comp,
                                                                           ("Reversible", "ok"))],
                            ok="Turn off", commands=lambda: fn):
            return
        self.app.run_job(f"Disable {kind} {comp}", fn, kind="tool",
                         on_done=lambda sm: sm["dry_run"] or (self.app.mark_stale(UndoPage), self.refresh()))


def undo_icon(action):
    a = (action or "").lower()
    for keys, ic in ((("uninstall", "remove", "delete"), "user-trash-symbolic"),
                     (("disable",), "action-unavailable-symbolic"), (("enable", "restore"), "object-select-symbolic"),
                     (("setting",), "emblem-system-symbolic"), (("install", "push", "upload"), "folder-download-symbolic"),
                     (("grant", "revoke", "appops", "listener", "battery"), "security-medium-symbolic")):
        if any(k in a for k in keys):
            return ic
    return "document-edit-symbolic"


class UndoPage(Page):
    title, icon, group = "History & undo", "edit-undo-symbolic", "MORE"
    subtitle = ("Every change Gadgetry made, newest first: phones, cards and drives, imports and GoPros. "
                "Previews are not recorded.")
    needs_device = False

    def build(self):
        self.pending = None
        self.phone_key = None                      # undo-log key of the selected phone, when it is shown
        self.devkey_of: dict[str, str] = {}        # record id -> its device's undo-log key
        self.dev_combo = Gtk.ComboBoxText(tooltip_text="Whose history to show")
        self.dev_combo.append("__here__", "This device")
        self.dev_combo.append("__all__", "All devices")
        self.dev_combo.set_active_id("__here__")
        self._combo_id = self.dev_combo.connect("changed", lambda *_: self.refresh())
        self.restore_all = button("Restore everything I removed", self._restore_all, style="suggested-action")
        self.batch = Gtk.ComboBoxText()
        self.path = label("", css="pk-caption", selectable=True, ellipsize=True)
        self.table = ListView(check=True, prefix="icon", on_toggle=lambda *_: self._n(),
                              empty=("No changes yet", "Changes made in Live mode show up here, each with a way back "
                                     "where there is one."))
        self.batch_row = BoxedList(ActionRow("Undo a whole batch", "A debloat run or a bulk action, in one go",
                                             prefix="edit-undo-symbolic",
                                             suffix=[self.batch, button("Undo batch", self._undo_batch)]))
        self.undo_btn = button("Undo", self._undo_sel, style="suggested-action")
        self.bar = ActionBar(button("Clear", lambda: (self.table.set_checked(self.table.checked(), False), self._n())),
                             self.undo_btn)
        self.final_note = label("Entries marked Final (formatting, restoring an image, deleting after an import, "
                                "setting a clock) can't be undone; they're listed so you can see what happened.",
                                css="pk-caption", wrap=True)
        head = vbox(label("Changes", css="pk-group-title"), self.path, self.final_note, spacing=2)
        return self.layout(self.batch_row, head, fill=self.table.widget, footer=self.bar, scroll=False,
                           actions=[self.dev_combo, self.restore_all])

    def refresh(self):
        sel = self.dev_combo.get_active_id() or "__here__"
        app = self.app

        def work():
            here, connected = app.devkeys_now()
            d = home() / "devices"
            known = sorted(x.name for x in d.iterdir() if (x / "undo.jsonl").is_file()) if d.is_dir() else []
            keys = (here or known) if sel == "__here__" else known if sel == "__all__" else [sel]
            entries = []
            for k in dict.fromkeys(keys):
                for e in UndoLog(k).entries()[:2000]:
                    entries.append(dict(e, devkey=k))
            entries.sort(key=lambda e: e.get("ts") or "", reverse=True)
            phone = next((k for k in keys if k in connected and connected[k][0] == "phone"), None)
            pending = len(UndoLog(phone).pending_removals()) if phone else 0
            paths = [str(UndoLog(k).path) for k in dict.fromkeys(keys)]
            return entries[:3000], pending, paths, known, here, connected, phone

        def show(r):
            entries, pending, paths, known, here, connected, phone = r
            self.pending, self.phone_key, self.connected = pending, phone, connected
            with self.dev_combo.handler_block(self._combo_id):
                self.dev_combo.remove_all()
                self.dev_combo.append("__here__", f"This device: {app.current_name()}" if here else "This device")
                self.dev_combo.append("__all__", "All devices")
                for k in known:
                    self.dev_combo.append(k, f"{DEVKEY_WORDS[devkey_kind(k)]} {k.split('-', 1)[-1] if devkey_kind(k) != 'phone' else k}")
                if not self.dev_combo.set_active_id(sel):
                    self.dev_combo.set_active_id("__here__")
            self.restore_all.set_visible(bool(phone))
            self.restore_all.set_label(f"Restore everything I removed ({pending})" if pending else
                                       "Nothing removed to restore")
            self.restore_all.set_sensitive(pending > 0)
            self.path.set_text("Log file: " + ", ".join(paths) if len(paths) < 3 else f"{len(paths)} log files under "
                               f"{tilde(home() / 'devices')}")
            self.batch.remove_all()
            for b in dict.fromkeys(e["batch"] for e in entries if e.get("reversible") and not e.get("undone")
                                   and e["devkey"] == phone):
                if b:
                    self.batch.append(b, b)
            self.batch.set_active(0)
            self.batch_row.set_visible(self.batch.get_active_id() is not None)
            many = len({e["devkey"] for e in entries}) > 1
            rows, self.devkey_of = [], {}
            for e in entries:
                k = e["devkey"]
                self.devkey_of[e["id"]] = k
                can = bool(e.get("reversible") and not e.get("undone") and k in connected)
                st = (("Failed", "bad") if not e.get("ok") else ("Undone", "mute") if e.get("undone")
                      else ("Reversible", "ok") if e.get("reversible") else ("Final", "mute"))
                tip = None
                if e.get("reversible") and not e.get("undone") and k not in connected:
                    tip = "Connect this device to undo it"
                who = f"{DEVKEY_WORDS[devkey_kind(k)]} {k}" if many else ""
                rows.append({"key": e["id"], "sensitive": can, "tooltip": tip,
                             "icon": "edit-undo-symbolic" if e.get("undone") else undo_icon(e["action"]),
                             "title": f"{esc(e['action'])}  <b>{esc(e['target'])}</b>",
                             "subtitle": " · ".join(esc(x) for x in (e["ts"].replace("T", " ")[:19], who, e.get("detail"),
                                                                     e.get("note"), e.get("batch")) if x),
                             "pills": [st]})
            self.table.set_rows(rows)
            self._n()
        self.app.bg(work, show)

    def _n(self):
        n = len(self.table.checked())
        if not n:
            self.bar.hide()
            return
        self.undo_btn.set_label(f"Undo {plural(n, 'change')}…")
        self.bar.set_text(f"<b>{n} selected</b>", "newest first")
        self.bar.show()

    def _undo_job(self, title, groups):
        """groups: [(devkey, ids or pick(log))]. Phones go through undo.undo_records, GoPros through gopro.undo."""
        connected = dict(self.connected)

        def run(ctx):
            res = {"undone": 0, "failed": 0, "skipped": 0}
            for k, ids in groups:
                kind, ident = connected.get(k, (None, None))
                log = UndoLog(k)
                ids = ids(log) if callable(ids) else ids
                ctx.log(f"{len(ids)} change(s) to undo")
                if kind == "phone":
                    r = undo_records(Device(ident, ctx), log, ids, ctx)
                elif kind == "gopro":
                    from ..devices import gopro
                    r = gopro.undo(gopro.GoPro(ident, ctx), ctx, ids)
                else:
                    ctx.log(f"skip {len(ids)}: {k} isn't connected")
                    r = {"skipped": len(ids)}
                for x in res:
                    res[x] += r.get(x, 0)
            return res
        def done(sm):
            if sm["dry_run"]:
                return
            stale = [AppsPage, DebloatPage]
            if any(connected.get(k, ("",))[0] == "gopro" for k, _ in groups):
                stale.append(devpages().GoProSettingsPage)        # its pickers re-read the camera when shown
            self.app.mark_stale(*stale)
            self.refresh()
        self.app.run_job(title, run, kind="undo", serial=None, on_done=done)
        return run

    def _job(self, title, pick):
        return self._undo_job(title, [(self.phone_key, pick)])

    def _restore_all(self):
        if self.app.ask("Restore everything you removed?", f"Re-installs and re-enables {plural(self.pending, 'package')}"
                        " removed or disabled with Gadgetry, newest first.", ok="Restore"):
            self._job("Undo everything removed", lambda log: [r["id"] for r in log.pending_removals()])

    def _undo_sel(self):
        ids = self.table.checked()
        if not ids:
            return self.app.toast("Tick entries first")
        if self.app.ask(f"Undo {plural(len(ids), 'change')}?", "Each one is put back the way it was, newest first.",
                        ok="Undo"):
            groups: dict[str, list] = {}
            for i in ids:
                groups.setdefault(self.devkey_of.get(i, self.phone_key), []).append(i)
            self._undo_job("Undo", list(groups.items()))

    def _undo_batch(self):
        b = self.batch.get_active_id()
        if b and self.app.ask("Undo this batch?", f"Every reversible change in {b}.", ok="Undo"):
            self._job(f"Undo batch {b}", lambda log: [r["id"] for r in log.entries() if r["batch"] == b])


PAGES = [OverviewPage, AppsPage, DebloatPage, ApkPage, SettingsPage, BackupPage, FilesPage, ToolsPage, UndoPage]
GROUPS = ("PHONE", "DATA", "MORE")
