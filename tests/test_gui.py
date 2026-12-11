"""The desktop app, driven headlessly: GTK's Broadway backend renders into a private broadwayd (nothing appears
on the desktop) and the fake adb answers. Skipped when broadwayd or PyGObject isn't available.
Set GADGETRY_SHOTS=/some/dir to also save a PNG of every page."""
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))       # works from tools/gadgetry and from tests/
from harness import SCRATCH, FakeAdb, device_rules  # noqa: E402

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "uad_lists_sample.json"
SER = "R5CT00FAKE"
NOT_READY = ("List of devices attached\n"
             "0123ABCDEF             no permissions (user in plugdev group; are your udev rules wrong?); see "
             "[http://developer.android.com/tools/device.html] usb:1-1 transport_id:3\n"
             "0123AUTH               unauthorized usb:1-3 transport_id:5\n")
MISMATCH = "adb server version (41) doesn't match this client (39); killing...\n"
U95 = [[r"^sh pm list packages -f -i -U -u --show-versioncode --user 95$",
        {"out": "package:/data/app/w/base.apk=com.whatsapp versionCode:231234 installer=com.android.vending "
                "uid:9510300\npackage:/system/app/G/G.apk=com.samsung.android.game.gos versionCode:1 installer=null "
                "uid:9510301\n"}],
       [r"^sh pm list packages --user 95$", {"out": "package:com.whatsapp\npackage:com.samsung.android.game.gos\n"}],
       [r"^sh pm list packages -d --user 95$", {"out": ""}],
       [r"^sh pm list packages -s -u --user 95$", {"out": "package:com.samsung.android.game.gos\n"}],
       [r"^sh pm (disable-user|enable) --user 95 ", {"out": "Package new state: x\n"}]]
HYPER_DISABLE = ("Exception occurred while executing 'disable-user':\njava.lang.SecurityException: Cannot disable "
                 "system packages.\n")

BROADWAY = shutil.which("broadwayd")


def _port_open(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.2)
        return s.connect_ex(("127.0.0.1", port)) == 0


def _broadway_sockets(n: int) -> list:
    """The Unix sockets GTK clients use for display :n (GTK 3 names it broadway<n+1>.socket in the runtime dir)."""
    run = Path(os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir())
    return [run / f"broadway{n + 1}.socket", run / f"broadway{n}.socket"]


def start_broadway(exe: str, first: int | None = None, tries: int = 40):
    """A private broadwayd on a free display: (process, ":N"), or (None, "") when none would start.
    Parallel suites used to collide on one display ("Unable to write to server"). Here a display is taken only when
    its HTTP port (8080+N) answers nobody and no socket for it exists; then broadwayd must still be running and
    serving its port, else (another suite won the race) the next display is tried."""
    first = 40 + (os.getpid() % 50) if first is None else first
    for i in range(tries):
        n = 40 + (first - 40 + i) % 150
        if _port_open(8080 + n) or any(p.exists() for p in _broadway_sockets(n)):
            continue
        proc = subprocess.Popen([exe, "--address", "127.0.0.1", f":{n}"], stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)
        end = time.monotonic() + 5
        while time.monotonic() < end and proc.poll() is None and not _port_open(8080 + n):
            time.sleep(0.05)
        time.sleep(0.1)                                   # a loser of a bind race exits right after trying
        if proc.poll() is None and _port_open(8080 + n):
            return proc, f":{n}"
        if proc.poll() is None:
            proc.terminate()
            proc.wait(5)
    return None, ""


_proc, _DISPLAY = None, ""
if BROADWAY:
    _proc, _DISPLAY = start_broadway(BROADWAY)
    if _proc is None:
        BROADWAY = None
if BROADWAY:
    _cfg = tempfile.mkdtemp(prefix="pk-gui-cfg-", dir=SCRATCH if os.path.isdir(SCRATCH) else None)
    os.environ.update(GDK_BACKEND="broadway", BROADWAY_DISPLAY=_DISPLAY, XDG_CONFIG_HOME=_cfg,
                      GTK_THEME="Adwaita", NO_AT_BRIDGE="1")
try:
    import gi
    gi.require_version("Gtk", "3.0")
    from gi.repository import Gtk
    from gadgetry.ui import app as gui
    from test_camera import FakeMonitor, FakeMount, FakeVolume  # noqa: E402,F401
    import test_gopro  # noqa: E402,F401  (its guard: camera HTTP only to the local fake, no real interfaces)
    OK = BROADWAY is not None and Gtk.init_check(sys.argv)[0]
    # no real hotplug in tests: no D-Bus / volume / network signals, no real cards, cameras or GoPros
    gui.Hotplug.watch = False
    gui.Hotplug.cards_possible = staticmethod(lambda: False)
    gui.Hotplug.gopro_possible = staticmethod(lambda: False)
    gui.Hotplug.volume_monitor = staticmethod(lambda: FakeMonitor())
except (ImportError, ValueError):
    OK = False


def tearDownModule():
    if _proc:
        _proc.terminate()
        _proc.wait(5)


def spin(cond, timeout=30.0):
    end = time.time() + timeout
    while time.time() < end:
        while Gtk.events_pending():
            Gtk.main_iteration_do(False)
        if cond():
            return True
        time.sleep(0.02)
    raise AssertionError("timed out waiting for the UI")


def texts(w) -> str:
    """Every label's text (and copy blocks' text) under a widget, for asserting what the user sees."""
    out = []
    if hasattr(w, "copy_text"):
        out.append(w.copy_text)
    if isinstance(w, Gtk.Label):
        out.append(w.get_text())
    if isinstance(w, Gtk.Button) and w.get_label():
        out.append(w.get_label())
    if isinstance(w, Gtk.Container):
        for c in w.get_children():
            out.append(texts(c))
    return "\n".join(x for x in out if x)


def pills(table, key) -> str:
    return next((r[table.C_PILLS] for r in table.store if r[table.C_KEY] == key), "")


@unittest.skipUnless(OK, "needs broadwayd and PyGObject GTK 3")
class GuiTest(unittest.TestCase):
    def setUp(self):
        self.fa = FakeAdb().__enter__()
        self.win = gui.GadgetryWindow(None)
        self.win.ask = lambda *a, **k: True                   # confirm every dialog
        spin(lambda: self.win.serial == SER and self.win.inflight == 0)

    def tearDown(self):
        self.win.jobs.stop_all()
        self.win.destroy()
        spin(lambda: True, 1)
        self.fa.__exit__(None, None, None)

    def show(self, cls):
        p = self.win.pages[cls]
        self.win.stack.set_visible_child(p)
        spin(lambda: self.win.inflight == 0 and p._built)
        spin(lambda: self.win.inflight == 0)
        return p

    def phone(self, rules, until):
        """Swap the fake phone (SDK level, skin, users, device list) and rescan, as after replugging."""
        self.fa.set_rules(rules)
        self.win.rescan()
        spin(lambda: self.win.inflight == 0 and until())
        self.win.mark_stale(*gui.PAGES)
        spin(lambda: self.win.inflight == 0)

    def wait_job(self):
        spin(lambda: self.win._job is not None and self.win._job.done and self.win._tick is None)
        b = self.win.log_buf
        return self.win._job.summary(), b.get_text(b.get_start_iter(), b.get_end_iter(), False)

    def test_every_page_builds_and_renders(self):
        shots = os.environ.get("GADGETRY_SHOTS")
        for cls in gui.PAGES:
            p = self.show(cls)
            self.assertEqual(p.get_visible_child_name(), "main", cls.__name__)
            if shots:
                import cairo
                from gi.repository import Gdk
                css = Gtk.CssProvider()                     # no CSD shadow in the PNG (else a pale frame shows)
                css.load_from_data(b"decoration { box-shadow: none; margin: 0; border: none; }")
                Gtk.StyleContext.add_provider_for_screen(Gdk.Screen.get_default(), css, 900)
                self.win.resize(1180, 800)
                spin(lambda: True, 0.4)
                w, h = self.win.get_allocated_width(), self.win.get_allocated_height()
                surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, w, h)
                self.win.draw(cairo.Context(surf))
                surf.write_to_png(os.path.join(shots, f"{gui.PAGES.index(cls)}-{cls.__name__}.png"))
        # Overview health check -> "Review" opens Debloat with that profile previewed
        self.win.goto(gui.DebloatPage, profile="samsung")
        d = self.win.pages[gui.DebloatPage]
        spin(lambda: self.win.inflight == 0 and d.preview_data is not None)
        self.assertEqual(d.prof.get_active_id(), "samsung")
        self.assertGreater(len(d.table), 0)
        self.assertEqual(self.fa.mutating(), [])

    def test_apps_dry_run_changes_nothing(self):
        p = self.show(gui.AppsPage)
        self.assertGreater(len(p.table), 10)
        p.search.set_text("bixby")
        spin(lambda: len(p.table.shown_keys()) >= 1, 5)
        p.table.set_checked(["com.samsung.android.bixby.agent"])
        p._sel_changed()
        self.assertTrue(p.bar.get_visible())
        self.assertTrue(self.win.dry)
        self.assertIn("safe", self.win.banner.get_style_context().list_classes())
        # "Show the exact commands" in the confirmation: worked out by a dry run, so still nothing is sent
        dlg = self.win.build_confirm("Remove?", items=["com.samsung.android.bixby.agent"], danger=True,
                                     commands=lambda: (lambda ctx: gui.apps.run_action(
                                         gui.Device("R5CT00FAKE", ctx), ctx, "uninstall",
                                         ["com.samsung.android.bixby.agent"], {})))
        dlg.commands_expander.set_expanded(True)
        buf = dlg.commands_view.get_buffer()
        spin(lambda: "pm uninstall" in buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False))
        dlg.destroy()
        p._run(p._remove_action())
        sm, log = self.wait_job()
        self.assertEqual(sm["state"], "done")
        self.assertIn("[dry-run] adb -s R5CT00FAKE shell pm uninstall -k --user 0 com.samsung.android.bixby.agent", log)
        self.assertEqual(self.fa.mutating(), [])

    def test_live_debloat_then_restore_everything(self):
        self.win.live_switch.set_active(True)
        self.assertFalse(self.win.dry)
        self.assertIn("live", self.win.banner.get_style_context().list_classes())
        p = self.show(gui.DebloatPage)
        p.prof.set_active_id("samsung")
        p.preview()
        spin(lambda: self.win.inflight == 0 and len(p.table) > 0)
        p.table.set_checked(p.table.checked(), False)
        p.table.set_checked(["com.samsung.android.bixby.agent"])
        p._apply()
        sm, _ = self.wait_job()
        self.assertEqual(sm["state"], "done", sm)
        self.assertEqual(self.fa.shell_cmds(), ["pm uninstall -k --user 0 com.samsung.android.bixby.agent"])
        u = self.show(gui.UndoPage)
        spin(lambda: self.win.inflight == 0 and getattr(u, "pending", None) == 1)
        u._restore_all()
        sm, _ = self.wait_job()
        self.assertEqual(sm["result"], {"undone": 1, "failed": 0, "skipped": 0})
        self.assertEqual(self.fa.shell_cmds()[-1], "cmd package install-existing --user 0 com.samsung.android.bixby.agent")

    def test_settings_preset_diff_and_screenshot_and_files(self):
        s = self.show(gui.SettingsPage)
        s.diff_for({"preset": "anim-half", "params": {}}, "Animations 0.5x")
        spin(lambda: self.win.inflight == 0)
        self.assertGreater(len(s.diff_table), 0)
        self.assertGreater(len(s.diff_table.checked()), 0)
        t = self.show(gui.ToolsPage)
        t._shot()
        spin(lambda: self.win.inflight == 0 and t.shot_path is not None)
        with open(t.shot_path, "rb") as fh:
            self.assertTrue(fh.read(8).startswith(b"\x89PNG"))
        f = self.show(gui.FilesPage)
        spin(lambda: self.win.inflight == 0 and len(f.table) == 2)
        self.assertEqual(self.fa.mutating(), [])

    # ---- device compatibility wiring ----
    def test_device_states_help_and_host_problem(self):
        self.phone([[r"^devices -l$", {"out": NOT_READY, "err": MISMATCH}]], lambda: self.win.serial == "")
        self.assertEqual(self.win.chip_sub.get_text(), "needs a udev rule")
        self.assertTrue(self.win.host_banner.get_visible())
        self.assertIn("server version", self.win.host_lbl.get_text())
        p = self.win.pages[gui.OverviewPage]
        self.win.stack.set_visible_child(p)
        spin(lambda: self.win.inflight == 0)
        self.assertEqual(p.get_visible_child_name(), "empty")
        page = texts(p._empty)
        self.assertIn("Linux can't open the phone", page)
        self.assertIn(gui.UDEV_FIX, page)                       # copyable udev rule
        menu = texts(self.win.dev_menu)
        self.assertIn("Allow", menu)                            # unauthorized: tap Allow
        self.assertIn(gui.UDEV_FIX, menu)
        self.win._pick_device("0123AUTH")                       # not usable: refused with its help
        self.assertEqual(self.win.serial, "")
        self.assertIn("Allow", self.win.toast_lbl.get_text())
        # nothing attached: the checklist (incl. Samsung Auto Blocker), copyable
        self.phone([[r"^devices -l$", {"out": "List of devices attached\n\n"}]], lambda: not self.win.devices)
        self.win.pages[gui.OverviewPage].activate()
        self.assertIn("Auto Blocker", texts(p._empty))
        self.assertFalse(self.win.host_banner.get_visible())
        self.assertEqual(self.fa.mutating(), [])

    def test_android6_greys_out_what_it_lacks(self):
        self.phone(device_rules(sdk=23), lambda: self.win.cp is not None and self.win.cp.sdk == 23)
        self.assertIn("Android 6.0", self.win.chip_sub.get_text())
        self.assertIn("One UI", self.win.chip_sub.get_text())
        a = self.show(gui.AppsPage)
        cc = a.more_btns["clear-cache"]
        self.assertFalse(cc.get_sensitive())
        self.assertIn("Android 14", cc.get_tooltip_text())
        self.assertFalse(a.filt.buttons["archived"].get_sensitive())
        t = self.show(gui.ToolsPage)
        self.assertEqual(t.secs.get_adjustment().get_upper(), 180)
        self.assertFalse(t.disp.get_sensitive())                # display ids need Android 10
        self.assertIn("Android 14", t.rec_row.sub_lbl.get_text())
        o = self.show(gui.OverviewPage)
        self.assertIn("SDK 23", o.head_sub.get_text())
        # Android 14: all of it is available, recordings up to 30 minutes
        self.phone(device_rules(sdk=34), lambda: self.win.cp is not None and self.win.cp.sdk == 34)
        self.assertTrue(cc.get_sensitive())
        self.assertEqual(t.secs.get_adjustment().get_upper(), 1800)
        self.assertTrue(t.disp.get_sensitive())
        self.assertEqual(self.fa.mutating(), [])

    def test_tv_hides_phone_only_pages(self):
        self.phone(device_rules(sdk=34, skin="tv"), lambda: self.win.cp is not None and self.win.cp.device_type == "tv")
        self.assertFalse(self.win.nav_rows[gui.BackupPage].get_sensitive())
        b = self.win.pages[gui.BackupPage]
        self.win.stack.set_visible_child(b)
        spin(lambda: self.win.inflight == 0)
        self.assertEqual(b.get_visible_child_name(), "empty")
        self.assertIn("TV", texts(b._empty))

    def test_android17_debloat_disables_instead(self):
        self.phone(device_rules(sdk=37), lambda: self.win.cp is not None and self.win.cp.sdk == 37)
        d = self.show(gui.DebloatPage)
        d.prof.set_active_id("samsung")
        d.preview()
        spin(lambda: self.win.inflight == 0 and d.preview_data is not None)
        row = next(r for r in d.preview_data["rows"] if r["package"] == "com.samsung.android.bixby.agent")
        self.assertEqual(row["status"], "will disable instead")
        self.assertIn("Will disable instead", pills(d.table, "com.samsung.android.bixby.agent"))
        d.table.set_checked(d.table.checked(), False)
        d.table.set_checked(["com.samsung.android.bixby.agent"])
        d._n()
        self.assertEqual(d.apply_btn.get_label(), "Disable 1 app…")

    def test_user_picker_passes_user_and_refuses_locked(self):
        self.phone(device_rules(users=True) + U95, lambda: self.win.cp is not None and len(self.win.cp.users) == 3)
        a = self.show(gui.AppsPage)
        self.assertTrue(a.user_btn.get_visible())
        rows = {r.title_lbl.get_text(): r for r in self.win.user_rows(lambda u: None).get_children()}
        self.assertFalse(rows["Secure Folder"].get_sensitive())
        self.assertIn("locked", rows["Secure Folder"].sub_lbl.get_text())
        self.assertFalse(self.win.set_user(150))                # Secure Folder: refused, stays on the owner
        self.assertEqual(self.win.user, 0)
        self.assertIn("locked", self.win.toast_lbl.get_text())
        self.assertTrue(self.win.set_user(95))
        spin(lambda: self.win.inflight == 0 and set(a.rows) == {"com.whatsapp", "com.samsung.android.game.gos"})
        self.assertIn("Dual Messenger", self.win.chip_sub.get_text())
        self.assertTrue(any("--user 95" in " ".join(c) for c in self.fa.calls()))
        self.win.live_switch.set_active(True)
        a.table.set_checked(["com.samsung.android.game.gos"])
        a._sel_changed()
        a._run(a._disable_action())
        sm, _ = self.wait_job()
        self.assertEqual(sm["result"]["user"], 95)
        self.assertEqual(self.fa.shell_cmds(), ["pm disable-user --user 95 com.samsung.android.game.gos"])

    def test_mixed_selection_and_blocked_reason_once(self):
        a = self.show(gui.AppsPage)
        a.table.set_checked(["com.samsung.android.bixby.agent", "com.facebook.appmanager"])
        a._sel_changed()
        self.assertEqual(a.b_remove.get_label(), "Remove 1 app… (1 already removed)")
        self.assertTrue(a.b_restore.get_visible())
        self.assertEqual(a.b_restore.get_label(), "Restore 1…")
        a._run("uninstall")
        sm, log = self.wait_job()
        self.assertIn("pm uninstall -k --user 0 com.samsung.android.bixby.agent", log)
        self.assertNotIn("com.facebook.appmanager", log.replace("skip", ""))
        # a phone that refuses disable-user: the reason shows once, with how many apps it hit
        self.fa.set_rules([[r"^sh pm disable-user --user 0 ", {"out": HYPER_DISABLE, "rc": 255}]])
        self.win.live_switch.set_active(True)
        pk = ["com.samsung.android.bixby.agent", "com.samsung.android.game.gos", "com.microsoft.skydrive"]
        a.table.set_checked(a.table.checked(), False)
        a.table.set_checked(pk)
        a._run("disable")
        sm, _ = self.wait_job()
        notes = [texts(c) for c in self.win.job_result.get_children()]
        self.assertEqual(len(notes), 1, notes)
        self.assertIn("not possible over plain adb", notes[0])
        self.assertIn("(3 apps)", notes[0])
        self.assertIn("not possible", self.win.toast_lbl.get_text())

    def test_uad_import_from_file(self):
        d = self.show(gui.DebloatPage)
        from gadgetry.android import uadimport
        with mock.patch.object(uadimport, "import_url", side_effect=AssertionError("no network in tests")):
            d.import_uad("file", str(FIXTURE), True)
            spin(lambda: self.win.inflight == 0 and "uad-oem-samsung" in d.profiles)
            spin(lambda: self.win.inflight == 0 and d.preview_data is not None)
        self.assertEqual(d.prof.get_active_id(), "uad-oem-samsung")
        self.assertTrue((self.fa.home / "profiles" / "uad-oem-samsung.json").is_file())
        self.assertNotIn("uad-oem-xiaomi", d.profiles)           # "only apps on this phone"
        self.assertEqual(d.last_import["licence"], uadimport.LICENCE)
        self.assertEqual(self.fa.mutating(), [])
        # the Health check prefers an imported list for a maker the built-in profiles don't cover
        from gadgetry.android.caps import Caps
        profs = {"generic": {}, "samsung": {}, "uad-oem-xiaomi": {}, "uad-oem-samsung": {}}
        self.assertEqual(gui.pick_profile(profs, Caps(manufacturer="Xiaomi", brand="Redmi", family="xiaomi")),
                         "uad-oem-xiaomi")
        self.assertEqual(gui.pick_profile(profs, Caps(manufacturer="samsung", brand="samsung")), "samsung")
        self.assertEqual(gui.pick_profile(profs, Caps(manufacturer="Google", brand="google")), "generic")

    def test_backup_list_shows_the_contacts_export(self):
        import sqlite3
        from gadgetry.android import phone_backup as pb
        root = Path(os.environ["PHONE_BACKUP_DEST"]) / "anna" / f"SM-S911B-{SER}"
        (root / "exports").mkdir(parents=True)
        (root / "exports" / "contacts-20261205.vcf").write_text("BEGIN:VCARD\nEND:VCARD\n" * 3)
        db = sqlite3.connect(root / "manifest.sqlite")
        db.executescript(pb.SCHEMA)
        db.execute("INSERT INTO run VALUES ('r1', '2026-12-05T10:00:00', '2026-12-05T10:05:00', '{}')")
        db.execute("INSERT INTO export VALUES ('r1', 'contacts', 'exports/contacts-20261205.vcf', 'abc', 312)")
        db.execute("INSERT INTO export VALUES ('r1', 'calls', 'exports/calls-20261205.json', 'def', 530)")
        db.commit()
        db.close()
        b = self.show(gui.BackupPage)
        spin(lambda: self.win.inflight == 0 and "contacts" in texts(b.list_group))
        self.assertIn("Exports: 312 contacts (contacts-20261205.vcf)", texts(b.list_group))
        self.assertNotIn("530 calls", texts(b.list_group))               # its file isn't there any more
        self.assertEqual(gui.export_text({}), "")

    def test_another_phone_picked_never_gets_the_first_ones_lists(self):
        a = self.show(gui.AppsPage)
        self.assertGreater(len(a.rows), 10)
        late, old = a.same_phone(a._fill), (list(a.rows.values()), a.bloat)
        f = self.show(gui.FilesPage)
        spin(lambda: self.win.inflight == 0 and len(f.table) == 2)
        f.table.view.get_selection().select_path(Gtk.TreePath.new_first())
        picked = f._picked()
        self.assertTrue(picked)

        def ask(*_a, **_k):                                  # another phone is picked while the dialog is open
            self.win._set_serial("0123OTHER")
            return True
        self.win.ask = ask
        f._delete()
        sm, log = self.wait_job()
        self.assertIn(f"[dry-run] adb -s {SER} shell rm -rf", log)    # the phone the listing came from
        self.assertNotIn("0123OTHER", log)
        self.assertEqual(self.win.serial, "0123OTHER")
        a = self.show(gui.AppsPage)
        late(old)                                            # the first phone's app list arriving late: dropped
        self.assertNotEqual(a.loaded_for, (SER, 0))
        self.assertEqual(self.fa.mutating(), [])

    def test_icon_buttons_and_row_controls_have_accessible_names(self):
        b = gui.button("", lambda: None, icon="view-refresh-symbolic", tooltip="Reload the list")
        self.assertEqual(b.get_accessible().get_name(), "Reload the list")
        sw = Gtk.Switch()
        row = gui.ActionRow("Include risky apps", "sub", suffix=[sw])
        self.assertEqual(sw.get_accessible().get_name(), "Include risky apps")
        d = self.show(gui.DebloatPage)                         # and in a real page
        self.assertEqual(d.risky.get_accessible().get_name(), "Include risky apps")
        row.destroy()

    def test_recent_jobs_reopening_a_running_job_keeps_its_follow_up(self):
        done = []
        job = self.win.run_job("slow", lambda ctx: time.sleep(0.3), kind="tool", dry=True,
                               on_done=lambda sm: done.append(sm["state"]))
        self.win.follow(self.win.jobs.get(job.id))           # clicked in Recent jobs while it runs
        self.wait_job()
        spin(lambda: done == ["done"], 5)

    def test_result_messages(self):
        install = {"results": [{"package": "a", "ok": False, "why": "Turn on Install via USB"}],
                   "skipped": [{"package": "b", "reason": "Turn on Install via USB"},
                               {"package": "c", "reason": "same version"}], "blocked": "Turn on Install via USB"}
        self.assertEqual(gui.result_messages(install), (["Turn on Install via USB (2 apps)"], []))
        settings = {"done": [], "failed": ["secure/x"], "errors": {"secure/x": "Security switch"},
                    "skipped": [{"key": "secure/y", "reason": "Security switch"}]}
        self.assertEqual(gui.result_messages(settings)[0], ["Security switch (2 settings)"])
        a17 = {"done": [{"package": "p", "note": "disabled instead"}, {"package": "q", "note": "disabled instead"},
                        {"package": "r", "note": "transient"}], "failed": [], "skipped": [], "blocked": {}}
        self.assertEqual(gui.result_messages(a17), ([], ["disabled instead (2 apps)"]))
        imp = {"copied": 1, "duplicates": 0, "skipped": 3, "failed": [{"id": "x", "error": "size mismatch"}]}
        self.assertEqual(gui.result_messages(imp), (["size mismatch"], []))      # "skipped" is a count here


def photo_tree(root: Path, files: dict) -> Path:
    """{relative path: (bytes, mtime)} -> files under root (a fake camera card)."""
    for rel, (data, mtime) in files.items():
        f = root / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(data)
        os.utime(f, (mtime, mtime))
    return root


T0 = 1720950000                                              # 2024-07-14, mid-afternoon in every time zone
CARD_FILES = {"DCIM/100CANON/IMG_0001.JPG": (os.urandom(3000), T0), "DCIM/100CANON/IMG_0002.CR3": (os.urandom(5000), T0),
              "DCIM/100CANON/IMG_0002.JPG": (os.urandom(2000), T0), "DCIM/101CANON/MVI_0003.MP4": (os.urandom(9000),
                                                                                             T0 + 86400)}


@unittest.skipUnless(OK, "needs broadwayd and PyGObject GTK 3")
class DeviceGuiTest(unittest.TestCase):
    """Cards (fake UDisks bus from the test_storage fixture), cameras (fake volume monitor + a file:// DCIM tree, as in
    test_camera) and GoPros (the fake Open GoPro server from test_gopro), with no phone attached."""

    def setUp(self):
        import json
        from test_storage import FakeBus
        from gadgetry.devices import storage
        from gadgetry.ui import devpages
        self.dp = devpages
        self.fa = FakeAdb([[r"^devices -l$", {"out": "List of devices attached\n\n"}]]).__enter__()
        self.tmp = self.fa.dir
        self.card = photo_tree(self.tmp / "card", CARD_FILES)
        self.lib = self.tmp / "Library"
        objs = json.loads((Path(__file__).resolve().parent / "fixtures" / "udisks_objects.json").read_text())
        objs["/org/freedesktop/UDisks2/block_devices/sdb1"]["org.freedesktop.UDisks2.Filesystem"]["MountPoints"] = \
            [str(self.card)]
        self.bus = FakeBus(objs, can={"exfat": (False, "mkfs.exfat")})
        self.patches = [mock.patch.object(storage, "_BUS", self.bus),
                        mock.patch.object(gui.Hotplug, "cards_possible", staticmethod(lambda: True))]
        for p in self.patches:
            p.start()
        cfg = gui.read_json(gui.CONFIG, {}) or {}
        cfg["library"] = str(self.lib)                  # never the real ~/Pictures, not even to read its index
        for k in ("merge_chapters", "gpx", "gopro_seen", "gopro_folder"):     # GoPro options start off
            cfg.pop(k, None)
        gui.write_json(gui.CONFIG, cfg)
        self.win = gui.GadgetryWindow(None)
        self.win.ask = lambda *a, **k: True
        spin(lambda: self.win._adb_scanned and self.win.inflight == 0)

    def tearDown(self):
        from gadgetry.automation import automations
        automations.path().unlink(missing_ok=True)      # the next test starts without automatic imports
        self.win.jobs.stop_all()
        self.win._keepalive(False)
        for k in ("gopro_addrs", "last"):              # the next window must not look for this test's fake camera
            self.win.cfg.pop(k, None)
        self.win.save_cfg()
        self.win.destroy()
        spin(lambda: True, 1)
        for p in reversed(self.patches):
            p.stop()
        self.fa.__exit__(None, None, None)
        self.assertEqual(test_gopro.BLOCKED, [], "a test tried to reach something other than the fake camera")

    def show(self, cls):
        p = self.win.page(cls)
        self.win.stack.set_visible_child(p)
        spin(lambda: self.win.inflight == 0 and p._built)
        spin(lambda: self.win.inflight == 0)
        return p

    def wait_job(self):
        spin(lambda: self.win._job is not None and self.win._job.done and self.win._tick is None, 60)
        b = self.win.log_buf
        return self.win._job.summary(), b.get_text(b.get_start_iter(), b.get_end_iter(), False)

    def nav_titles(self):
        """The device's own pages (Automations, shown for every device, is checked on its own)."""
        return [r.page_cls for r in self.win.nav_rows.values() if r.page_cls.__name__ != "AutomationsPage"]

    # ---- SD card ----
    def test_card_picker_overview_format_token_and_capacity_optin(self):
        dp, win, SD = self.dp, self.win, "/org/freedesktop/UDisks2/drives/Generic_STORAGE_DEVICE_000000001536_0_1"
        spin(lambda: win.kind == "card" and win.inflight == 0)          # no phone: the card is shown by itself
        self.assertEqual(win.card_id, SD)
        menu = texts(win.dev_menu)
        for want in ("Phones", "Cameras", "GoPros", "Cards & drives", "EOS_DIGITAL", "STORAGE DEVICE 64 GB SD card"):
            self.assertIn(want, menu)
        self.assertNotIn("T7", menu)                                    # the drive holding /home is never offered
        self.assertNotIn("NVMe", menu)
        self.assertEqual(self.nav_titles(), [dp.CardOverviewPage, dp.ImportPage, dp.CardHealthPage,
                                             dp.CardFormatPage, gui.UndoPage])
        self.assertEqual(win.chip_name.get_text(), "EOS_DIGITAL")
        o = self.show(dp.CardOverviewPage)
        spin(lambda: o.summary_data is not None)
        page = texts(o)
        for want in ("3 photos" if False else "2 photos", "1 RAW file", "1 video", "Canon", "used of", "exFAT",
                     "never offered"):
            self.assertIn(want, page)
        self.assertEqual(o.summary_data["files"], 4)
        # Format: the dry run's problems are shown and, in Live mode, OK only wakes up for the exact token
        f = self.show(dp.CardFormatPage)
        win.live_switch.set_active(True)
        seen = {}

        def answer(dlg):
            seen["start"] = dlg.ok_button.get_sensitive()
            dlg.token_entry.set_text("000000001536")
            seen["wrong"] = dlg.ok_button.get_sensitive()
            dlg.token_entry.set_text("000000001536-0:1")
            seen["right"] = dlg.ok_button.get_sensitive()
            seen["text"] = texts(dlg.get_content_area())
            return Gtk.ResponseType.CANCEL
        win.run_dialog = answer
        self.bus.calls.clear()
        f.fs.set_active_id("exfat")
        f._format()
        self.assertEqual((seen["start"], seen["wrong"], seen["right"]), (False, False, True))
        self.assertIn("needs mkfs.exfat", seen["text"])                 # format_card's dry-run problems
        self.assertIn("Permanent", seen["text"])
        self.assertEqual(self.bus.mutating(), [])                       # cancelled: nothing sent
        # Preview: a dry-run format issues no bus calls that change anything
        win.live_switch.set_active(False)
        f.fs.set_active_id("vfat")
        win.run_dialog = lambda dlg: Gtk.ResponseType.OK
        f._format()
        sm, log = self.wait_job()
        self.assertEqual(sm["state"], "done", sm)
        self.assertTrue(sm["result"]["dry_run"])
        self.assertIn("[dry-run] would format", log)
        self.assertEqual(self.bus.mutating(), [])
        # Live with the token typed: the format goes through and History lists it as Final
        win.live_switch.set_active(True)
        win.run_dialog = lambda dlg: (dlg.token_entry.set_text("000000001536-0:1"), Gtk.ResponseType.OK)[1]
        f._format()
        sm, _ = self.wait_job()
        self.assertEqual(sm["state"], "done", sm)
        self.assertIn("CreatePartitionAndFormat", [c[2] for c in self.bus.mutating()])
        u = self.show(gui.UndoPage)
        spin(lambda: win.inflight == 0 and len(u.table) >= 1)
        keys = [r[u.table.C_KEY] for r in u.table.store]
        self.assertIn("Final", pills(u.table, keys[0]))
        self.assertTrue(any(k.startswith("storage-") for k in u.devkey_of.values()))
        self.assertTrue(texts(u).count("format"))
        # Health: the capacity test needs the explicit opt-in (and shows the warning first)
        win.live_switch.set_active(False)
        h = self.show(dp.CardHealthPage)
        from gadgetry.devices import storage
        self.assertIn(storage.CAPACITY_WARNING[:40], texts(h))
        self.assertFalse(h.cap_btn.get_sensitive())
        h.optin.set_active(True)
        self.assertTrue(h.cap_btn.get_sensitive())
        h.limit.set_active_id("1")
        h._capacity()
        sm, log = self.wait_job()
        self.assertTrue(sm["result"]["dry_run"], sm)
        self.assertIn("[dry-run] would write", log)

    # ---- the Import page (on the card) ----
    def test_import_plan_run_and_delete_after_needs_its_own_confirmation(self):
        dp, win = self.dp, self.win
        spin(lambda: win.kind == "card" and win.inflight == 0)
        i = self.show(dp.ImportPage)
        i.lib.set_text(str(self.lib))
        i.layout_c.get_child().set_text("{year}/{nope}")
        self.assertIn("unknown layout field", i.example.sub_lbl.get_text())
        i.layout_c.get_child().set_text("{year}/{year}-{month}-{day}")
        self.assertIn("2026/2026-07-14/IMG_0001.CR3", i.example.sub_lbl.get_text())
        self.assertEqual(win.cfg["layout"], "{year}/{year}-{month}-{day}")
        i.preview()
        spin(lambda: win.inflight == 0 and i.plan is not None)
        self.assertEqual(i.plan.summary()["copy"], 4)
        folders = [r[i.plan_table.C_KEY] for r in i.plan_table.store]
        self.assertEqual(len(folders), 2)                              # two capture days
        self.assertTrue(all(f.startswith("2024/2024-07-1") for f in folders), folders)
        self.assertIn("4 new", i.summary.get_text())
        # delete-after: off by default; turning it on asks separately, and saying no turns it back off
        self.assertFalse(i.delete.get_active())
        asked = []
        win.ask = lambda title, *a, **k: (asked.append(title), False)[1]
        i.delete.set_active(True)
        self.assertFalse(i.delete.get_active())
        self.assertFalse(i.confirm_delete)
        self.assertIn("Delete from the device", asked[0])
        win.ask = lambda *a, **k: True
        i.delete.set_active(True)
        self.assertTrue(i.confirm_delete)
        self.assertIn("verified", i.del_note.get_text())
        # Preview: nothing copied, nothing deleted
        i._import()
        sm, log = self.wait_job()
        self.assertTrue(sm["result"]["dry_run"])
        self.assertEqual(len(sm["result"]["would_delete"]), 4)
        self.assertFalse(self.lib.exists() and any(self.lib.rglob("*.JPG")))
        self.assertTrue((self.card / "DCIM/100CANON/IMG_0001.JPG").exists())
        # Live: copied, verified, then deleted from the card; History shows the delete as Final
        win.live_switch.set_active(True)
        i._import()
        sm, log = self.wait_job()
        r = sm["result"]
        self.assertEqual((r["copied"], r["deleted"], r["failed"]), (4, 4, []), log)
        self.assertEqual(len(list(self.lib.rglob("IMG_*"))), 3)
        self.assertFalse((self.card / "DCIM/100CANON/IMG_0001.JPG").exists())
        self.assertIn("Copied 4 files", i.prog_lbl.get_text())
        u = self.show(gui.UndoPage)
        spin(lambda: win.inflight == 0 and len(u.table) >= 1)
        self.assertTrue(any(k.startswith("media-") for k in u.devkey_of.values()))
        choices = [r[0] for r in u.dev_combo.get_model()]                # filter by device
        self.assertTrue(any(c.startswith("Imports from") for c in choices), choices)
        self.assertIn("This device: EOS_DIGITAL", choices)
        self.assertIn("Final", pills(u.table, next(iter(u.devkey_of))))
        # importing again copies nothing (resumable: what's done is skipped)
        i.preview()
        spin(lambda: win.inflight == 0 and i.plan is not None)
        self.assertEqual(i.plan.summary()["copy"], 0)

    def test_delete_after_confirmed_for_a_card_is_not_used_for_a_camera(self):
        dp, win = self.dp, self.win
        spin(lambda: win.kind == "card" and win.inflight == 0)
        i = self.show(dp.ImportPage)
        i.lib.set_text(str(self.lib))
        i.delete.set_active(True)                                       # asked, and confirmed for this card
        self.assertTrue(i.confirm_delete)
        cam_dir = photo_tree(self.tmp / "cam", {"DCIM/100CANON/IMG_0100.JPG": (os.urandom(4000), T0)})
        win.vmon = FakeMonitor([FakeVolume("gphoto2://Canon_Inc._Canon_Digital_Camera/", "Canon EOS R6",
                                           unix_device="", mount=None, mount_to=cam_dir.as_uri())])
        win.scan_cameras()
        win.select("camera", win.cameras[0].id)
        i = self.show(dp.ImportPage)                                    # the same page, now for the camera
        self.assertFalse(i.delete.get_active())
        self.assertFalse(i.confirm_delete)
        win.live_switch.set_active(True)
        i._import()
        sm, log = self.wait_job()
        self.assertEqual(sm["result"]["copied"], 1, log)
        self.assertFalse(sm["result"].get("deleted"))
        self.assertTrue((cam_dir / "DCIM/100CANON/IMG_0100.JPG").exists())

    # ---- automatic import on plug-in, and the new-vs-existing counts ----
    def unplug_and_replug_card(self):
        win = self.win
        cards = win.cards
        win.cards = []
        win._devices_changed()                                          # removed...
        spin(lambda: win.inflight == 0)
        n = len(win.jobs.jobs)
        win.cards = cards
        win._devices_changed()                                          # ...and back
        spin(lambda: win.inflight == 0)
        return n

    def test_auto_import_switch_plug_in_preview_and_live(self):
        from gadgetry.automation import automations
        dp, win = self.dp, self.win
        spin(lambda: win.kind == "card" and win.inflight == 0)
        o = self.show(dp.CardOverviewPage)
        spin(lambda: o.summary_data is not None and o.imp.count_row.get_visible())
        self.assertIn("4 new: nothing imported from it yet", texts(o.imp))
        self.assertIn(dp.AUTO_TITLE, texts(o.imp))
        self.assertFalse(o.imp.auto_sw.get_active())                    # off by default
        i = self.show(dp.ImportPage)
        spin(lambda: win.inflight == 0 and i.plan is not None)          # counted on showing the page, nothing copied
        self.assertIn("4 new", i.summary.get_text())
        self.assertIn("0 already in your library", i.summary.get_text())
        self.assertIn("Nothing has been copied yet", i.summary.get_text())
        self.assertFalse(self.lib.exists() and any(self.lib.rglob("*.JPG")))
        # the switch: saved as an automation rule for this card; the overview's switch follows
        n0 = len(win.jobs.jobs)
        i.auto_sw.set_active(True)
        card = win.current("card")
        dev = automations.device_id("card", card)
        rule = automations.rule_for("card", dev)
        self.assertTrue(rule["enabled"])
        self.assertEqual(rule["tasks"][0]["dest"], str(self.lib))
        self.assertFalse(rule["tasks"][0]["delete_after"])
        self.assertTrue(o.imp.auto_sw.get_active())
        self.assertIn(str(self.lib), o.imp.auto_row.sub_lbl.get_text())
        self.assertEqual(len(win.jobs.jobs), n0)                        # switched on while connected: next time
        # delete-after on for manual imports must not carry over
        i.delete.set_active(True)
        self.assertTrue(i.confirm_delete)
        # plugged in again, Preview: a job lists what would be imported and copies nothing
        self.assertTrue(win.dry)
        n = self.unplug_and_replug_card()
        spin(lambda: len(win.jobs.jobs) == n + 1)
        self.assertIn("automatically", win.toast_lbl.get_text())
        self.assertTrue(win.toast_btn.get_visible())
        self.assertEqual(win.toast_btn.get_label(), "Stop")
        sm, log = self.wait_job()
        self.assertEqual(sm["state"], "done", log)
        self.assertTrue(sm["dry_run"])
        self.assertEqual(len(sm["result"]["would_copy"]), 4)
        self.assertEqual(sm["result"]["would_delete"], [])
        self.assertIn("Nothing was copied", win.toast_lbl.get_text())
        self.assertFalse(self.lib.exists() and any(self.lib.rglob("*.JPG")))
        # a rescan while it stays connected (or a remount) doesn't import again
        win._devices_changed()
        win.scan_cards()
        spin(lambda: win.inflight == 0)
        self.assertEqual(len(win.jobs.jobs), n + 1)
        # removed and plugged in again, Live: copied, verified, never deleted from the card
        win.live_switch.set_active(True)
        n = self.unplug_and_replug_card()
        spin(lambda: len(win.jobs.jobs) == n + 1)
        sm, log = self.wait_job()
        r = sm["result"]
        self.assertEqual((r["copied"], r["deleted"], r["failed"]), (4, 0, []), log)
        self.assertEqual(len(list(self.lib.rglob("IMG_*"))), 3)
        self.assertTrue((self.card / "DCIM/100CANON/IMG_0001.JPG").exists())
        self.assertIn("Imported 4 new files", win.toast_lbl.get_text())
        o = self.show(dp.CardOverviewPage)
        spin(lambda: win.inflight == 0 and "Nothing new since the last import" in texts(o.imp))
        # the background service holds its lock: it runs automations, the app doesn't
        lock = automations.lock_path()
        lock.parent.mkdir(parents=True, exist_ok=True)
        import fcntl
        with open(lock, "a+") as f:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            n = self.unplug_and_replug_card()
            spin(lambda: True, 0.3)
            self.assertEqual(len(win.jobs.jobs), n)
            win.auto_changed()
            self.assertIn("background service", o.imp.auto_row.sub_lbl.get_text())
        # off: the rule stays (disabled) and nothing starts any more
        o.imp.auto_sw.set_active(False)
        self.assertFalse(automations.rule_for("card", dev)["enabled"])
        n = self.unplug_and_replug_card()
        spin(lambda: True, 0.3)
        self.assertEqual(len(win.jobs.jobs), n)

    def test_bigger_automation_is_shown_not_switched(self):
        from gadgetry.automation import automations
        dp, win = self.dp, self.win
        spin(lambda: win.kind == "card" and win.inflight == 0)
        dev = automations.device_id("card", win.current("card"))
        automations.save({"version": 1, "rules": [{"id": "r1", "name": "SD", "enabled": True,
                                                   "match": {"kind": "card", "id": dev, "connection": "any"},
                                                   "tasks": [{"do": "import", "dest": str(self.lib)},
                                                             {"do": "eject"}]}]})
        o = self.show(dp.CardOverviewPage)
        o.imp.sync()
        self.assertFalse(o.imp.auto_sw.get_visible())
        self.assertIn("Automation: 2 tasks (edit in Automations)", texts(o.imp))
        n = self.unplug_and_replug_card()                               # the service's rule: the app leaves it
        spin(lambda: True, 0.3)
        self.assertEqual(len(win.jobs.jobs), n)

    def test_mtp_help_bar_on_a_typical_error(self):
        from gadgetry.devices import camera
        dp, win = self.dp, self.win
        cam_dir = photo_tree(self.tmp / "mtp", {"DCIM/Camera/IMG_1.JPG": (os.urandom(100), T0)})
        win.vmon = FakeMonitor([FakeVolume("mtp://SAMSUNG_SAMSUNG_Android_R5CT00MTP/", "Galaxy S23", icon="phone",
                                           mount_to=cam_dir.as_uri())])
        win.scan_cameras()
        win.select("camera", win.cameras[0].id)
        err = gui.BadInput("Couldn't read the card list on Galaxy S23: Unable to open MTP device '[usb:001,007]'")
        with mock.patch.object(camera.CameraSource, "from_device", side_effect=err):
            i = self.show(dp.ImportPage)
            spin(lambda: win.inflight == 0 and i.help_bar.get_visible())     # the plan on showing the page failed
            bar = texts(i.help_bar)
            self.assertIn("didn't open for file transfer", bar)
            self.assertIn("Turn on USB debugging", bar)                 # no phone on adb here
            self.assertIn("File transfer", bar)
            self.assertIn("Shotwell", bar)
            self.assertFalse(i.help_bar.btns.get_visible())
            i.help_bar.dismiss()
            self.assertFalse(i.help_bar.get_visible())
            win.live_switch.set_active(True)
            i._import()                                                 # the import job fails the same way
            sm, _ = self.wait_job()
            self.assertEqual(sm["state"], "failed")
            self.assertTrue(i.help_bar.get_visible())
        self.assertFalse(self.lib.exists() and any(self.lib.rglob("*.JPG")))

    # ---- camera ----
    # ---- GoPro videos: merge chapters and save GPS tracks after an import, and for a folder ----
    def gopro_card(self):
        """A GoPro card: a 2-chapter recording with GPS (GX010123 + GX020123, tiny PNG video + tmcd + gpmd) and a
        one-chapter video whose telemetry has no GPS (GX010124), synthesized by test_gpmf's builder."""
        from test_chapters import chapter_files
        from test_gpmf import accl_payload, build_mp4
        d = self.card / "DCIM" / "100GOPRO"
        chapter_files(d, n=2)
        build_mp4(d / "GX010124.MP4", [accl_payload(), accl_payload()], video=True, tmcd=True)
        return d

    def test_gopro_after_import_merge_and_gpx_preview_then_live(self):
        from gadgetry.automation import automations
        from gadgetry.library import chapters
        from test_gpmf import HAS_FFMPEG
        dp, win = self.dp, self.win
        d = self.gopro_card()
        before = sorted(p.name for p in d.iterdir())
        spin(lambda: win.kind == "card" and win.inflight == 0)
        i = self.show(dp.ImportPage)
        spin(lambda: win.inflight == 0 and i.plan is not None)
        self.assertTrue(i.gopro_after.get_visible())                   # the card has GoPro videos
        self.assertTrue(win.cfg.get("gopro_seen"))
        self.assertFalse(i.merge_sw.get_active() or i.gpx_sw.get_active())     # off by default
        i.gpx_sw.set_active(True)
        if HAS_FFMPEG:
            self.assertTrue(i.merge_sw.get_sensitive())
            i.merge_sw.set_active(True)
        self.assertTrue(win.cfg["gpx"])                                # remembered
        # Preview: the ffmpeg command and the GPX files that would be written; nothing is written anywhere
        i._import()
        sm, log = self.wait_job()
        r = sm["result"]
        self.assertTrue(r["dry_run"])
        self.assertIn("would write", log)
        self.assertIn("GX010123.gpx", log)
        self.assertIn("no GPS track for GX010124", log)
        if HAS_FFMPEG:
            self.assertEqual([m["status"] for m in r["after"]["merges"]], ["dry-run"], log)
            self.assertIn("[dry-run] ", log)
            self.assertIn("GX010123-merged.MP4", log)
            self.assertIn("-f concat", log)
            self.assertIn(str(self.lib), r["after"]["merges"][0]["cmd"])       # runs on the copies, in the library
        self.assertFalse(self.lib.exists() and any(self.lib.rglob("*.*")), list(self.lib.rglob("*")))
        self.assertEqual(sorted(p.name for p in d.iterdir()), before)  # the card: untouched
        self.assertIn("would save 1 GPS track", i.app.toast_lbl.get_text())
        # Live: imported, then merged (with ffmpeg) and one GPX; the card still untouched
        win.live_switch.set_active(True)
        i._import()
        sm, log = self.wait_job()
        r = sm["result"]
        self.assertEqual((r["copied"], r["failed"]), (7, []), log)              # 4 Canon files + 3 GoPro
        gpx = list(self.lib.rglob("GX010123.gpx"))
        self.assertEqual(len(gpx), 1, log)
        self.assertIn("<trkpt", gpx[0].read_text())
        self.assertFalse(list(self.lib.rglob("GX010124.gpx")))
        self.assertIn("GPX written for GX010123", log)
        self.assertIn("no GPS track for GX010124", log)
        if HAS_FFMPEG:
            merged = list(self.lib.rglob("GX010123-merged.MP4"))
            self.assertEqual(len(merged), 1, log)
            self.assertEqual(merged[0].parent, gpx[0].parent)
            self.assertIn("merged GX010123", log)
            self.assertIn("joined 1 split recording", i.prog_lbl.get_text())
        self.assertIn("saved 1 GPS track", i.prog_lbl.get_text())
        self.assertEqual(sorted(p.name for p in d.iterdir()), before)
        # the automatic import takes the same options
        i.auto_sw.set_active(True)
        rule = automations.rule_for("card", automations.device_id("card", win.current()))
        self.assertEqual((rule["tasks"][0]["gpx"], rule["tasks"][0]["merge_chapters"]), (True, HAS_FFMPEG))
        self.assertTrue(chapters)

    def test_gopro_merge_option_greyed_without_ffmpeg(self):
        from gadgetry.library import chapters
        dp, win = self.dp, self.win
        self.gopro_card()
        win.cfg.update(merge_chapters=True, gopro_seen=True)
        with mock.patch.object(chapters, "find_ffmpeg", lambda *a, **k: (None, None)):
            spin(lambda: win.kind == "card" and win.inflight == 0)
            i = self.show(dp.ImportPage)
            spin(lambda: win.inflight == 0 and i.plan is not None)
            self.assertFalse(i.merge_sw.get_sensitive())
            self.assertFalse(i.merge_sw.get_active())
            self.assertIn("ffmpeg isn't installed", i.merge_row.sub_lbl.get_text())
            self.assertTrue(win.cfg["merge_chapters"])                 # the saved choice stays for when it's installed
            self.assertFalse(i.options()["merge_chapters"])
            self.assertTrue(i.gpx_sw.get_sensitive())                  # GPX needs no ffmpeg
            win.cfg["gopro_folder"] = str(self.card)
            i._gp_find()
            spin(lambda: win.inflight == 0 and i.gp_found.get_visible())
            self.assertFalse(i.gp_merge_btns["GX010123"].get_sensitive())
            self.assertIn("ffmpeg isn't installed", i.gp_found.desc_lbl.get_text())

    def test_gopro_folder_find_merge_and_gps(self):
        from test_chapters import chapter_files
        from test_gpmf import HAS_FFMPEG
        dp, win = self.dp, self.win
        lib = self.lib / "2024" / "2024-05-01"
        chapter_files(lib, n=2)
        chapter_files(lib, name="GX0{ch}0125.MP4", n=3)
        (lib / "GX010125.MP4").unlink()                                  # a gap: chapter 1 missing
        win.cfg.update(gopro_seen=True)
        spin(lambda: win.kind == "card" and win.inflight == 0)
        i = self.show(dp.ImportPage)
        self.assertTrue(i.gp_tools.get_visible())
        self.assertEqual(i.gp_folder_path(), str(self.lib))             # defaults to the library
        i._gp_find()
        spin(lambda: win.inflight == 0 and i.gp_found.get_visible())
        self.assertEqual(sorted(i.gp_merge_btns), ["GX010123", "GX010125"])
        self.assertFalse(i.gp_merge_btns["GX010125"].get_sensitive())   # the gap: refused
        self.assertIn("missing", i.gp_merge_btns["GX010125"].get_tooltip_text())
        rows = [r.title_lbl.get_text() for r in i.gp_found.list.get_children()]
        self.assertTrue(any("GX010123" in t and "2 chapters" in t for t in rows), rows)
        self.assertTrue(any("gap" in t for t in rows), rows)
        if HAS_FFMPEG:
            self.assertTrue(i.gp_merge_btns["GX010123"].get_sensitive())
            i.gp_merge_btns["GX010123"].clicked()                        # Preview: the command, no file
            sm, log = self.wait_job()
            self.assertIn("[dry-run] ", log)
            self.assertIn("GX010123-merged.MP4", log)
            self.assertFalse((lib / "GX010123-merged.MP4").exists())
            win.live_switch.set_active(True)
            i.gp_merge_btns["GX010123"].clicked()
            sm, log = self.wait_job()
            self.assertTrue((lib / "GX010123-merged.MP4").exists(), log)
            spin(lambda: win.inflight == 0 and not i.gp_merge_btns["GX010123"].get_sensitive())   # list refreshed
            win.live_switch.set_active(False)
        i._gp_gpx()                                                       # Preview: lists, writes nothing
        sm, log = self.wait_job()
        self.assertIn("would write", log)
        self.assertFalse(list(self.lib.rglob("*.gpx")))
        win.live_switch.set_active(True)
        i._gp_gpx()
        sm, log = self.wait_job()
        self.assertEqual(sorted(p.name for p in self.lib.rglob("*.gpx")), ["GX010123.gpx", "GX020125.gpx"], log)
        self.assertIn("Saved 2 GPS tracks", win.toast_lbl.get_text())

    # ---- the Automations page ----
    def automations_page(self, devices=None):
        from gadgetry.automation import autorun
        from gadgetry.ui import autopage
        devs = devices if devices is not None else [
            autorun.Device("card", "UUID-TEST", "Test card", ("mass-storage",), fake=True, path=str(self.card))]
        p = mock.patch.object(autorun, "scan_once", lambda *a, **k: list(devs))     # never the real devices
        p.start()
        self.addCleanup(p.stop)
        spin(lambda: self.win.kind == "card" and self.win.inflight == 0)
        return self.show(autopage.AutomationsPage)

    def test_automation_allow_delete_after_asks_first(self):
        win = self.win
        p = self.automations_page()
        ed = p.edit(None)
        spin(lambda: win.inflight == 0 and p.devices is not None)
        asked = []
        win.ask = lambda title, *a, **k: (asked.append(title), False)[1]   # "no": stays unticked, still gated
        ed.allow_cb.set_active(True)
        self.assertIn("delete from the device", asked[0])
        self.assertFalse(ed.allow_cb.get_active())
        self.assertFalse(ed.allow_note.get_visible())
        self.assertFalse(ed.widget("import", "delete_after").get_sensitive())
        win.ask = lambda title, *a, **k: (asked.append(title), True)[1]
        ed.allow_cb.set_active(True)
        self.assertTrue(ed.widget("import", "delete_after").get_sensitive())
        asked.clear()
        ed.open({**ed.current_rule(), "allow_delete_after": True})        # opening a saved rule doesn't ask
        self.assertTrue(ed.allow_cb.get_active())
        self.assertEqual(asked, [])

    def test_automations_rules_create_edit_reorder_delete(self):
        import json
        from gadgetry.automation import automations, autorun
        from gadgetry.ui import autopage
        win, dp = self.win, self.dp
        self.assertIn(autopage.AutomationsPage, self.win.nav_rows)      # in the sidebar whatever is on show
        p = self.automations_page()
        self.assertIn("No automations yet", texts(p.rules_g))
        ed = p.edit(None)
        spin(lambda: win.inflight == 0 and p.devices is not None)
        offered = lambda: [r[1] for r in ed.add_c.get_model()]           # noqa: E731
        self.assertEqual(offered(), ["import", "gpx", "merge_chapters", "eject"])
        self.assertFalse(set(offered()) & set(autorun.FORBIDDEN))
        ed.kind_c.set_active_id("phone")
        ed.conn_c.set_active_id("mtp")
        self.assertIn("import", offered())
        self.assertNotIn("backup", offered())                            # needs adb
        ed.conn_c.set_active_id("adb")
        self.assertIn("backup", offered())
        self.assertNotIn("import", offered())                            # needs MTP
        for kind in autorun.KINDS:
            for conn in autorun.CONNECTIONS[kind]:
                self.assertFalse(set(autopage.allowed_tasks(kind, conn)) & set(autorun.FORBIDDEN))
        # a rule for the connected (fake) card: import into the test library, then eject
        ed.kind_c.set_active_id("card")
        ed.dev_c.set_active_id("UUID-TEST")
        ed.name_e.set_text("Holiday card")
        ed.widget("import", "dest").set_text(str(self.lib))
        ed.add_c.set_active_id("eject")
        ed._add_task()
        self.assertEqual([t["do"] for t in ed.tasks], ["import", "eject"])
        self.assertEqual(ed.errors(), [])
        # delete-after: gated by "Allow deleting", and it needs verify
        self.assertFalse(ed.widget("import", "delete_after").get_sensitive())
        self.assertFalse(ed.allow_note.get_visible())
        ed.allow_cb.set_active(True)
        self.assertTrue(ed.allow_note.get_visible())
        self.assertIn("can't be undone", texts(ed.allow_note))
        ed.widget("import", "delete_after").set_active(True)
        self.assertEqual(ed.errors(), [])
        ed.widget("import", "verify").set_active(False)
        self.assertTrue(any("verify" in e for e in ed.errors()), ed.errors())
        self.assertFalse(ed.save_btn.get_sensitive())
        self.assertIn("verify", ed.problems.get_text())
        ed.widget("import", "verify").set_active(True)
        ed.allow_cb.set_active(False)                                    # unticking takes delete-after off again
        self.assertFalse(ed.tasks[0]["delete_after"])
        self.assertTrue(ed.save_btn.get_sensitive())
        # Test (Preview) on the fake card: lists what would be copied, copies nothing
        self.assertTrue(ed.test_btn.get_sensitive())
        ed.preview()
        spin(lambda: win.inflight == 0 and getattr(ed, "last_preview", None) is not None, 60)
        rec = ed.last_preview
        self.assertTrue(rec["dry_run"])
        self.assertEqual(rec["result"], "ok", rec)
        self.assertIn("would copy 4", rec["tasks"][0]["detail"])
        self.assertIn("Preview", ed.prev_lbl.get_text())
        self.assertFalse(self.lib.exists() and any(self.lib.rglob("*.JPG")))
        # Save: into automations.json, listed
        ed.save()
        data = json.loads(automations.path().read_text())
        r1 = data["rules"][0]
        self.assertEqual((r1["name"], r1["match"], [t["do"] for t in r1["tasks"]]),
                         ("Holiday card", {"kind": "card", "id": "UUID-TEST", "connection": "any"}, ["import", "eject"]))
        self.assertEqual(r1["tasks"][0]["dest"], str(self.lib))
        self.assertEqual(p.inner.get_visible_child_name(), "list")
        self.assertIn("Holiday card", texts(p.rules_g))
        # edit: rename
        ed = p.edit(r1["id"])
        self.assertEqual(ed.name_e.get_text(), "Holiday card")
        ed.name_e.set_text("Holiday SD card")
        ed.save()
        self.assertEqual(autorun.get_rule(r1["id"])["name"], "Holiday SD card")
        # a second rule (any card), then reorder: precedence is file order
        ed = p.edit(None)
        ed.name_e.set_text("Any card")
        ed.save()
        ids = [r["id"] for r in autorun.list_rules()]
        self.assertEqual(len(ids), 2)
        self.assertFalse(p.rule_rows[ids[0]]["up"].get_sensitive())
        p.rule_rows[ids[1]]["up"].clicked()
        self.assertEqual([r["id"] for r in autorun.list_rules()], [ids[1], ids[0]])
        # switch off: kept, disabled
        p.rule_rows[ids[0]]["switch"].set_active(False)
        spin(lambda: True, 0.2)
        self.assertFalse(autorun.get_rule(ids[0])["enabled"])
        # delete asks first
        win.ask = lambda *a, **k: False
        p.rule_rows[ids[1]]["delete"].clicked()
        self.assertEqual(len(autorun.list_rules()), 2)
        asked = []
        win.ask = lambda title, *a, **k: (asked.append(title), True)[1]
        p.rule_rows[ids[1]]["delete"].clicked()
        self.assertEqual([r["id"] for r in autorun.list_rules()], [ids[0]])
        self.assertIn("Any card", asked[0])
        # a rule made by a device's switch shows up here; extended, the device page says "Automation: 2 tasks"
        autorun.remove_rule(ids[0])
        card = win.current("card")
        dev = automations.device_id("card", card)
        automations.set_simple_import("card", dev, "EOS_DIGITAL", {"library": str(self.lib)}, True)
        p.refresh()
        self.assertIn("Import automatically", texts(p.rules_g))
        gid = autorun.list_rules()[0]["id"]
        ed = p.edit(gid)
        self.assertEqual(ed.dev_c.get_active_id(), dev)
        ed.add_c.set_active_id("eject")
        ed._add_task()
        ed.save()
        self.assertEqual(len(autorun.get_rule(gid)["tasks"]), 2)
        o = self.show(dp.CardOverviewPage)
        spin(lambda: win.inflight == 0)
        o.imp.sync()
        self.assertIn("Automation: 2 tasks", o.imp.auto_row.sub_lbl.get_text())
        self.assertFalse(o.imp.auto_sw.get_visible())

    def test_automations_status_pause_light_and_runs(self):
        import json
        from gadgetry.automation import automations, autorun, indicator
        from gadgetry.ui import autopage
        win = self.win
        p = self.automations_page()
        self.assertIn("not running", p.svc_row.title_lbl.get_text())
        self.assertTrue(p.start_btn.get_visible())
        # "Start background service": runs `gadgetry daemon` detached, only on the click
        started = []
        with mock.patch.object(autopage, "spawn_detached", lambda argv: started.append(argv)):
            p.start_btn.clicked()
        self.assertEqual(started[0][-1], "daemon")
        # the service's state file, while it runs: its state and one line per device
        indicator.state_file_default().parent.mkdir(parents=True, exist_ok=True)
        indicator.state_file_default().write_text(json.dumps(
            {"state": "working", "message": "Import photos and videos… (1 of 2)", "device": "Test card", "paused": False,
             "ts": "2026-12-05T10:00:00+00:00", "devices": [{"key": "card:UUID-TEST", "label": "Test card",
                                                            "state": "working", "message": "Import… (1 of 2)"}]}))
        with mock.patch.object(automations, "daemon_running", lambda: True):
            self.assertTrue(p.status_tick())
            self.assertIn("running", p.svc_row.title_lbl.get_text())
            self.assertEqual(p.svc_pill.get_text(), indicator.LABELS["working"])
            self.assertEqual([r.title_lbl.get_text() for r in p.dev_rows], ["Test card"])
            self.assertFalse(p.start_btn.get_visible())
        p.status_tick()
        self.assertEqual(p.dev_rows, [])
        # "Start automatically at login": install_autostart (faked here: it writes ~/.config/autostart)
        with mock.patch.object(autorun, "install_autostart", lambda: "will start at log-in (fake)"):
            p.autostart_btn.clicked()
            spin(lambda: win.inflight == 0)
        self.assertIn("will start at log-in", win.toast_lbl.get_text())
        # Pause: saved, and the app's own automatic imports honour it too
        card = win.current("card")
        automations.set_simple_import("card", automations.device_id("card", card), "EOS_DIGITAL",
                                      {"library": str(self.lib)}, True)
        p.pause_sw.set_active(True)
        self.assertTrue(autorun.is_paused())
        n = self.unplug_and_replug_card()
        spin(lambda: True, 0.5)
        self.assertEqual(len(win.jobs.jobs), n)                         # paused: nothing started
        p.pause_sw.set_active(False)
        self.assertFalse(autorun.is_paused())
        # status light: a state file, saved; Test light cycles every state and ends idle
        sf = self.tmp / "light" / "state.json"
        p.sf_e.set_text(str(sf))
        p._save_light()
        self.assertEqual(autorun.indicator_config()["state_file"], str(sf))
        p.light_step = 0
        p.test_light()
        spin(lambda: win.inflight == 0)
        self.assertEqual(json.loads(sf.read_text())["state"], "idle")
        self.assertIn("Light test done", win.toast_lbl.get_text())
        # recent runs
        autorun.RunLog().append({"id": "r1", "ts": "2026-12-05T09:00:00+00:00", "result": "error", "dry_run": False,
                                 "message": "Import photos and videos: 1 file(s) couldn't be imported",
                                 "device": {"key": "card:UUID-TEST", "label": "Test card"},
                                 "rule": {"id": "x", "name": "Holiday card"}, "files": 3, "bytes": 3000,
                                 "tasks": [{"do": "import", "ok": False, "status": "failed", "message": "1 failed"},
                                           {"do": "eject", "ok": True, "status": "ok", "message": "safe to unplug"}]})
        p.reload_runs()
        t = texts(p.runs_g)
        self.assertIn("Test card · Holiday card", t)
        self.assertIn("Failed", t)
        self.assertIn("Eject (safe to unplug): ok", t)

    def test_start_page_from_the_environment(self):
        from gadgetry.ui import autopage
        with mock.patch.dict(os.environ, {"GADGETRY_START_PAGE": "automations"}):
            w2 = gui.GadgetryWindow(None)
        try:
            spin(lambda: w2._adb_scanned and w2.inflight == 0)
            self.assertIsInstance(w2.stack.get_visible_child(), autopage.AutomationsPage)
            self.assertIs(w2.nav.get_selected_row().page_cls, autopage.AutomationsPage)
        finally:
            w2.jobs.stop_all()
            w2._keepalive(False)
            w2.destroy()
            spin(lambda: True, 0.5)
        self.assertIsNone(self.win.open_start_page("nonsense"))

    def test_camera_from_volume_monitor_overview_and_import(self):
        dp, win = self.dp, self.win
        cam_dir = photo_tree(self.tmp / "cam", {"DCIM/100CANON/IMG_0100.JPG": (os.urandom(4000), T0)})
        vol = FakeVolume("gphoto2://Canon_Inc._Canon_Digital_Camera/", "Canon EOS R6", unix_device="", mount=None,
                         mount_to=cam_dir.as_uri())
        mtp = FakeVolume("mtp://SAMSUNG_SAMSUNG_Android_R5CT00MTP/", "Galaxy S23", icon="phone",
                         mount_to=cam_dir.as_uri())
        win.vmon = FakeMonitor([vol, mtp])
        win.scan_cameras()
        self.assertEqual(sorted(c.kind for c in win.cameras), ["camera", "phone"])
        menu = texts(win.dev_menu)
        self.assertIn("Canon EOS R6", menu)
        # an Android phone in MTP mode without adb: listed with the phones, as importable media, with its help
        self.assertLess(menu.index("Galaxy S23"), menu.index("Cameras"))
        self.assertIn("Phone, files only (MTP)", menu)
        self.assertIn("USB debugging", menu)
        win.select("camera", win.cameras[0].id)
        self.assertEqual(self.nav_titles(), [dp.CameraOverviewPage, dp.ImportPage, dp.CameraSettingsPage,
                                             gui.UndoPage])
        o = self.show(dp.CameraOverviewPage)
        spin(lambda: o.info is not None)
        self.assertEqual(vol.mount_calls, 1)
        self.assertIn("free", texts(o))
        s = self.show(dp.CameraSettingsPage)
        with mock.patch.dict(os.environ, {"PATH": "/nonexistent"}):
            from gadgetry.devices import camera
            if not camera.gphoto2_bin():                                 # no gphoto2 here: greyed with the reason
                self.assertFalse(s.clock_btn.get_sensitive())
                self.assertIn("gphoto2", s.clock_btn.get_tooltip_text())
        i = self.show(dp.ImportPage)
        i.lib.set_text(str(self.lib))
        win.live_switch.set_active(True)
        i._import()
        sm, log = self.wait_job()
        self.assertEqual(sm["result"]["copied"], 1, log)
        self.assertEqual([p.name for p in self.lib.rglob("*.JPG")], ["IMG_0100.JPG"])
        self.assertTrue((cam_dir / "DCIM/100CANON/IMG_0100.JPG").exists())       # delete-after was off
        # unplugged: back to the phone pages (no phone either: the no-device page)
        win.vmon.volumes.clear()
        win.scan_cameras()
        spin(lambda: win.inflight == 0)
        self.assertEqual(win.kind, "card")                              # the card is still there

    def test_usb_debugging_wins_over_mtp_for_the_same_phone(self):
        """A phone with USB debugging on also shows up as an MTP device: once adb sees it, the files-only entry goes
        and the phone pages open by themselves (the user doesn't have to pick)."""
        win = self.win
        cam_dir = photo_tree(self.tmp / "mtp", {"DCIM/Camera/IMG_1.JPG": (os.urandom(100), T0)})
        mtp = FakeVolume("mtp://SAMSUNG_SAMSUNG_Android_R5CT00FAKE/", "Galaxy S23", icon="phone",
                         mount_to=cam_dir.as_uri())
        win.vmon = FakeMonitor([mtp])
        win.scan_cameras()
        self.assertEqual([c.kind for c in win.cameras], ["phone"])
        win.select("camera", win.cameras[0].id)                        # MTP appeared first and is on show
        self.assertEqual(win.kind, "camera")
        win._raw_cameras[0].serial = SER                                # same USB serial as the adb device
        win._devices_loaded((win.adbcaps, [{"serial": SER, "state": "device", "usable": True, "help": ""}],
                             win.host or {}))
        spin(lambda: win.kind == "phone" and win.serial == SER and win.inflight == 0)
        self.assertEqual((win.kind, win.serial, win.cameras), ("phone", SER, []))
        self.assertNotIn("files only (MTP)", texts(win.dev_menu))
        # same device found by USB port instead of serial (some phones report a different USB serial)
        win._raw_cameras[0].serial, win._raw_cameras[0].unix_device = "", "/dev/bus/usb/001/007"
        with mock.patch.object(gui, "usb_port_of", lambda p: "/dev/bus/usb/001/007" if p == "1-4" else ""):
            win._devices_loaded((win.adbcaps, [{"serial": SER, "state": "device", "usable": True, "help": "",
                                                "usb": "1-4"}], win.host or {}))
        self.assertEqual(win.cameras, [])
        # debugging not allowed yet (unauthorized): the files-only entry stays usable
        win._devices_loaded((win.adbcaps, [{"serial": SER, "state": "unauthorized", "usable": False,
                                            "help": "tap Allow"}], win.host or {}))
        self.assertEqual(len(win.cameras), 1)

    def test_cameras_on_command_backends(self):
        """gphoto2 (the macOS default) and wpd (Windows), picked with GADGETRY_CAMERA_BACKEND: listed in a worker
        thread without a GIO volume monitor, the MTP entry of a phone adb also sees goes even when the serial's case
        differs, Release is hidden, and camera settings work on gphoto2 but are greyed with the reason on wpd."""
        from test_camera_gphoto import FakeGP
        from gadgetry.devices import camera, camera_gphoto
        dp, win = self.dp, self.win

        class LowerSerial(FakeGP):                                     # WPD/gphoto2 may report another case
            def run(self, argv, **kw):
                rc, out, err = super().run(argv, **kw)
                return rc, out.replace("R5CT00FAKE", SER.lower()), err
        fake = LowerSerial()
        win.vmon = None                                                 # no GIO here: must not matter
        with mock.patch.dict(os.environ, {"GADGETRY_CAMERA_BACKEND": "gphoto2", "GADGETRY_GPHOTO2": "/fake/gphoto2"}), \
                mock.patch.object(camera_gphoto, "CmdRunner", lambda: fake):
            win.scan_cameras()
            spin(lambda: not win._cam_busy and win.inflight == 0)
            self.assertEqual(sorted(c.kind for c in win.cameras), ["camera", "gopro", "phone"])
            self.assertTrue(all(c.backend == "gphoto2" for c in win.cameras))
            self.assertIn(["--auto-detect"], fake.calls)
            win._devices_loaded((win.adbcaps, [{"serial": SER, "state": "device", "usable": True, "help": ""}],
                                 win.host or {}))
            spin(lambda: win.inflight == 0)
            self.assertEqual(sorted(c.kind for c in win.cameras), ["camera", "gopro"])   # r5ct00fake == R5CT00FAKE
            canon = next(c for c in win.cameras if c.kind == "camera")
            win.select("camera", canon.id)
            o = self.show(dp.CameraOverviewPage)
            spin(lambda: o.info is not None)
            self.assertFalse(o.release_btn.get_visible())
            self.assertIn("SD1", texts(o))
            s = self.show(dp.CameraSettingsPage)
            self.assertTrue(s.clock_btn.get_sensitive())
            self.assertEqual(s.unavailable(), "")
            # nothing connected: the empty Cameras group says how cameras are reached here, and to press Rescan
            with mock.patch.object(camera, "list_cameras", lambda *a, **k: []):
                win.scan_cameras()
                spin(lambda: not win._cam_busy and win.inflight == 0)
            self.assertEqual(win.cameras, [])
            menu = "\n".join(getattr(c, "placeholder_text", "") for c in win.dev_menu.get_children())
            self.assertIn("through gphoto2 (/fake/gphoto2)", menu)
            self.assertIn("Rescan", menu)
        # wpd: a monkeypatched list_cameras; the settings page is greyed with the reason
        wdev = camera.CameraDevice(uri="wpd:EOS", label="Canon EOS R6 (WPD)", kind="camera", protocol="ptp",
                                   backend="wpd", serial="WPD123")
        with mock.patch.dict(os.environ, {"GADGETRY_CAMERA_BACKEND": "wpd", "GADGETRY_POWERSHELL": "/fake/ps"}), \
                mock.patch.object(camera, "list_cameras", lambda monitor=None, **k: [wdev]), \
                mock.patch.object(camera, "camera_info", lambda dev, ctx=None, **k: {"storages": []}):
            win.scan_cameras()
            spin(lambda: not win._cam_busy and win.inflight == 0)
            self.assertEqual([c.label for c in win.cameras], ["Canon EOS R6 (WPD)"])
            win.select("camera", wdev.id)
            o = self.show(dp.CameraOverviewPage)
            spin(lambda: o.info is not None)
            self.assertFalse(o.release_btn.get_visible())
            s = self.show(dp.CameraSettingsPage)
            self.assertFalse(s.clock_btn.get_sensitive())
            self.assertIn("Windows Portable Devices", s.clock_btn.get_tooltip_text())
            self.assertIn("Windows Portable Devices", texts(s))
            # unsupported backend (no PowerShell): listing isn't tried, and the reason is in the Cameras group
            with mock.patch.dict(os.environ, {"GADGETRY_POWERSHELL": ""}), \
                    mock.patch.object(camera, "list_cameras", lambda *a, **k: self.fail("must not list")), \
                    mock.patch("gadgetry.devices.camera_win.powershell_exe", lambda: ""):
                win.scan_cameras()
                spin(lambda: win.inflight == 0)
                self.assertEqual(win.cameras, [])
                menu = "\n".join(getattr(c, "placeholder_text", "") for c in win.dev_menu.get_children())
                self.assertIn("only works on Windows", menu)

    # ---- GoPro ----
    def test_gopro_overview_presets_import_and_undo(self):
        from test_gopro import FakeGoPro
        from gadgetry.devices import gopro
        dp, win = self.dp, self.win
        with FakeGoPro() as fake, mock.patch.object(gopro, "interfaces", lambda *a, **k: []):
            win.cfg["gopro_addrs"] = [fake.addr]
            win.scan_gopros()
            spin(lambda: win.inflight == 0 and win.gopros)
            self.assertIn("GoPro HERO12 Black", texts(win.dev_menu))
            win.select("gopro", fake.addr)
            self.assertIsNotNone(win._ka_id)                            # keep-alive only while a GoPro is shown
            o = self.show(dp.GoProOverviewPage)
            spin(lambda: o.state is not None and win.keepalive_ok is not None)
            page = texts(o)
            for want in ("87%", "HERO12 Black", "H23.01.01.10.00", "Ready", "about 180 min", "Running"):
                self.assertIn(want, page)
            self.assertIn("/gopro/camera/keep_alive", fake.paths())
            # preset: diff, then apply in Preview (nothing sent but reads)
            p = self.show(dp.GoProSettingsPage)
            p.diff_for(("preset", "4k60-wide"), "4K 60")
            spin(lambda: win.inflight == 0 and p.diff_rows is not None)
            self.assertEqual([r["status"] for r in p.diff_rows], ["change", "change", "same"])
            p.apply_btn.clicked()
            sm, log = self.wait_job()
            self.assertEqual(sm["result"]["done"], [2, 3])
            self.assertTrue(all(x.split("?")[0].startswith(gopro.READ_ONLY) for x in fake.paths()), fake.paths())
            # Live: applied, then undone from History through gopro.undo
            win.live_switch.set_active(True)
            p.apply_btn.clicked()
            sm, _ = self.wait_job()
            self.assertEqual((fake.settings[2], fake.settings[3]), (1, 5))
            u = self.show(gui.UndoPage)
            spin(lambda: win.inflight == 0 and len(u.table) >= 2)
            ids = [k for k, d in u.devkey_of.items() if d.startswith("gopro-")]
            self.assertEqual(len(ids), 2)
            self.assertIn("Reversible", pills(u.table, ids[0]))
            u.table.set_checked(ids)
            u._undo_sel()
            sm, _ = self.wait_job()
            self.assertEqual(sm["result"], {"undone": 2, "failed": 0, "skipped": 0})
            self.assertEqual((fake.settings[2], fake.settings[3]), (100, 8))
            # import, with the low-res proxies switch shown for GoPros
            i = self.show(dp.ImportPage)
            self.assertTrue(i.proxies_row.get_visible())
            i.lib.set_text(str(self.lib))
            i.since.set_text("2023-10-07")
            i._import()
            sm, log = self.wait_job()
            self.assertEqual(sm["result"]["copied"], 1, log)
            self.assertEqual([x.name for x in self.lib.rglob("*.MP4")], ["GH010005.MP4"])
            win.select("card", win.cards[0]["drive"])
            self.assertIsNone(win._ka_id)
            win._keepalive(False)

    def gopro_page(self, fake):
        from gadgetry.devices import gopro
        win = self.win
        win.cfg["gopro_addrs"] = [fake.addr]
        with mock.patch.object(gopro, "interfaces", lambda *a, **k: []):
            win.scan_gopros()
            spin(lambda: win.inflight == 0 and win.gopros)
        win.select("gopro", fake.addr)
        p = self.show(self.dp.GoProSettingsPage)
        spin(lambda: win.inflight == 0 and p.manual is not None)
        return p

    @staticmethod
    def combo_options(p, sid):
        return [(int(r[1]), r[0]) for r in p.pickers[sid][1].get_model()]

    def test_gopro_manual_settings_stage_review_preview_live_undo(self):
        from test_gopro import FakeGoPro
        from gadgetry.devices import gopro
        from gadgetry.undo import UndoLog
        win = self.win
        asked = []
        win.ask = lambda *a, **k: asked.append((a, k)) or True
        with FakeGoPro() as fake:
            fake.settings.update({108: 1, 183: 0, 175: 1, 83: 1})
            fake.reject[(135, 1)] = 3                    # HyperSmooth Low: refused with the other settings
            fake.supported[135] = [0, 4]
            p = self.gopro_page(fake)
            # pickers show the camera's values, grouped, options limited to the HERO12's
            cur = {sid: c.get_active_text() for sid, (_r, c, _t) in p.pickers.items()}
            self.assertEqual(cur, {2: "5.3K", 3: "30", 121: "Wide", 108: "16:9", 135: "Auto Boost", 183: "8-bit",
                                   175: "Pro", 59: "5 min"})                       # no GPS picker: not on a HERO12
            page = texts(p)
            for want in ("Manual settings", "Video", "Camera", "Presets", "Snapshots", "camera checks each change"):
                self.assertIn(want, page)
            self.assertNotIn("doesn't say which model", page)
            res = dict(self.combo_options(p, 2))
            self.assertIn(107, res)                      # 5.3K 8:7 V2 (HERO12/13)
            self.assertNotIn(25, res)                    # 5K 4:3 (HERO10 only)
            self.assertEqual([o for o, _ in self.combo_options(p, 135)], [0, 1, 4])
            self.assertFalse(p.bar.get_visible())
            # staging: nothing is sent, the bar counts, Reset puts the pickers back
            n0 = len(fake.requests)
            p.pickers[121][1].set_active_id("4")
            p.pickers[2][1].set_active_id("1")
            self.assertTrue(p.bar.get_visible())
            self.assertIn("2 changes", p.bar.title.get_text())
            self.assertIn("Changed", texts(p.pickers[2][0]))
            self.assertIn("5.3K  →  4K", texts(p.pickers[2][0]))
            p._reset()
            self.assertEqual((p.staged, p.pickers[2][1].get_active_text(), p.bar.get_visible()), ({}, "5.3K", False))
            p.pickers[2][1].set_active_id("100")         # picking the current value again stages nothing
            self.assertEqual(p.staged, {})
            for sid, opt in ((135, "1"), (121, "4"), (3, "5"), (2, "1")):
                p.pickers[sid][1].set_active_id(opt)
            self.assertEqual(p.staged, {135: 1, 121: 4, 3: 5, 2: 1})
            self.assertEqual(len(fake.requests), n0)
            # review: the diff in the order it's sent; the dialog's exact commands come from a dry run
            self.assertEqual([(t, sub) for t, sub, _ in p.review_items()],
                             [("Video Resolution", "5.3K  →  4K"), ("Frames Per Second", "30  →  60"),
                              ("Video Lens", "Wide  →  Linear"), ("HyperSmooth", "Auto Boost  →  Low")])
            sets = [f"/gopro/camera/setting?setting={s}&option={o}" for s, o in ((2, 1), (3, 5), (121, 4), (135, 1))]
            self.assertTrue(win.dry)                     # Preview is the default
            fake.requests.clear()
            p._review()
            (title, *_), kw = asked[-1]
            self.assertEqual(title, "Change 4 settings on the camera?")
            sm, log = self.wait_job()
            self.assertTrue(sm["dry_run"])
            self.assertEqual([ln.split(fake.addr)[1] for ln in log.splitlines() if "[dry-run] GET" in ln and
                              "option=" in ln], sets)
            dlg = win.build_confirm(title, **kw)
            dlg.commands_expander.set_expanded(True)
            buf = dlg.commands_view.get_buffer()
            spin(lambda: "setting=135" in buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False))
            shown = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)
            self.assertEqual([ln.split(fake.addr)[1] for ln in shown.splitlines() if "option=" in ln], sets)
            dlg.destroy()
            spin(lambda: win.inflight == 0)
            self.assertTrue(all(x.startswith(gopro.READ_ONLY) for x in fake.paths()), fake.paths())
            self.assertEqual(p.staged, {135: 1, 121: 4, 3: 5, 2: 1})    # Preview keeps the picks
            self.assertEqual((fake.settings[2], fake.settings[135]), (100, 4))
            # Live: exactly these requests in this order, undo records, the refusal shown on its setting
            win.live_switch.set_active(True)
            fake.requests.clear()
            p._review()
            sm, log = self.wait_job()
            spin(lambda: win.inflight == 0 and not p.staged and p.manual is not None and p.pickers)
            self.assertEqual([x for x in fake.paths() if "option=" in x], sets)
            self.assertEqual((sm["result"]["done"], sm["result"]["failed"]), ([2, 3, 121], [135]))
            after = fake.paths()[fake.paths().index("/gopro/camera/control/set_ui_controller?p=0") + 1:]
            self.assertEqual([x for x in after if x != "/gopro/camera/keep_alive"], ["/gopro/camera/state"])
            cur = {sid: c.get_active_text() for sid, (_r, c, _t) in p.pickers.items()}
            self.assertEqual((cur[2], cur[3], cur[121], cur[135]), ("4K", "60", "Linear", "Auto Boost"))
            row135 = texts(p.pickers[135][0])
            self.assertIn("Refused", row135)
            self.assertIn("option not available with the current settings; it accepts now: Off, Auto Boost", row135)
            self.assertNotIn("Refused", texts(p.pickers[2][0]))
            self.assertFalse(p.bar.get_visible())
            key = win.gp.key()
            recs = [r for r in UndoLog(key).entries() if r["ok"]]
            self.assertEqual(sorted(r["target"] for r in recs), ["setting/121", "setting/2", "setting/3"])
            # undo from History, then the pickers re-read the camera when shown again
            u = self.show(gui.UndoPage)
            spin(lambda: win.inflight == 0 and len(u.table) >= 3)
            u.table.set_checked([r["id"] for r in recs])
            u._undo_sel()
            sm, _ = self.wait_job()
            self.assertEqual(sm["result"]["undone"], 3)
            self.assertEqual((fake.settings[2], fake.settings[3], fake.settings[121]), (100, 8, 0))
            self.assertTrue(p.stale)
            p = self.show(self.dp.GoProSettingsPage)
            spin(lambda: win.inflight == 0 and p.pickers and p.pickers[2][1].get_active_text() == "5.3K")
            self.assertEqual(p.pickers[121][1].get_active_text(), "Wide")
            win._keepalive(False)

    def test_gopro_manual_settings_follow_the_model(self):
        from test_gopro import FakeGoPro
        with FakeGoPro(model="HERO10 Black") as fake:
            fake.settings.update({175: 1, 83: 1})
            p = self.gopro_page(fake)
            self.assertEqual(sorted(p.pickers), [2, 3, 59, 83, 121, 135])    # no Easy/Pro controls before HERO11
            res = dict(self.combo_options(p, 2))
            self.assertIn(25, res)
            self.assertNotIn(107, res)
            self.assertEqual([lab for _, lab in self.combo_options(p, 135)], ["Off", "High", "Boost", "Standard",
                                                                               "Auto Boost"])  # + what it has now
            self.win._keepalive(False)

    def test_gopro_manual_settings_unknown_model(self):
        from test_gopro import FakeGoPro
        from gadgetry.devices import gopro
        with FakeGoPro(info=False) as fake:               # HERO11 and older: no model over HTTP
            p = self.gopro_page(fake)
            self.assertIn("doesn't say which model", texts(p))
            self.assertEqual([o for o, _ in self.combo_options(p, 2)], list(gopro.MODEL_OPTIONS[2]))
            self.win._keepalive(False)


@unittest.skipUnless(OK, "needs PyGObject GTK 3")
class DesktopEntryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pk-desk-", dir=SCRATCH if os.path.isdir(SCRATCH) else None))
        env = {"HOME": str(self.tmp / "home"), "XDG_DATA_HOME": str(self.tmp / "data")}
        self.patches = [mock.patch.dict(os.environ, env),
                        mock.patch.object(gui, "SYSTEM_DESKTOP", self.tmp / "usr" / "com.amolven.gadgetry.desktop"),
                        mock.patch.object(gui, "FLATPAK_INFO", self.tmp / "flatpak-info")]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_installs_for_this_user_only(self):
        data = self.tmp / "data"
        old = data / "applications" / "phonekit.desktop"
        stale = [data / "applications" / "dev.nilaya.gadgetry.desktop",
                 data / "icons/hicolor/scalable/apps/dev.nilaya.gadgetry.svg",
                 data / "icons/hicolor/symbolic/apps/dev.nilaya.gadgetry-symbolic.svg"]
        for f in [old] + stale:
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text("[Desktop Entry]\n")
        msg = gui.install_desktop_entry()
        f = data / "applications" / "com.amolven.gadgetry.desktop"
        self.assertIn(str(f), msg)
        text = f.read_text()
        self.assertIn(f"Exec={sys.executable} ", text)
        self.assertIn("gadgetry gui", text)
        self.assertIn("Icon=com.amolven.gadgetry", text)
        self.assertTrue((data / "icons/hicolor/scalable/apps/com.amolven.gadgetry.svg").is_file())
        self.assertTrue((data / "icons/hicolor/symbolic/apps/com.amolven.gadgetry-symbolic.svg").is_file())
        self.assertFalse(old.exists())
        for f in stale:
            self.assertFalse(f.exists(), f)

    def test_does_nothing_for_system_install_or_flatpak(self):
        for marker in (gui.SYSTEM_DESKTOP, gui.FLATPAK_INFO):
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text("")
            self.assertIn("Nothing to do", gui.install_desktop_entry())
            marker.unlink()
        with mock.patch.object(sys, "frozen", True, create=True):
            self.assertIn("Nothing to do", gui.install_desktop_entry())
        self.assertFalse((self.tmp / "data").exists())


@unittest.skipUnless(OK, "needs broadwayd and PyGObject GTK 3")
class PlatformGatingTest(unittest.TestCase):
    """Windows/macOS behaviour of the window, faked on this machine (test_platform.py has the non-GUI side): a
    storage / camera module that says it can't work here gives a plain reason instead of a crash or a blank list."""
    STORAGE_WHY = "SD cards on this computer need a storage backend; not available on Windows yet because test."
    CAMERA_WHY = "Cameras need WPD; not available on Windows yet because test."

    @staticmethod
    def fake(ok, why):
        import types
        m = types.ModuleType("fake")
        m.platform_support = lambda: (ok, why)
        m.list_removable = m.list_cameras = lambda *a: (_ for _ in ()).throw(AssertionError("must not be called"))
        m.watch = lambda *a, **k: None
        m.default_backend = lambda: "wpd"
        return m

    def mods(self):
        return mock.patch.dict(sys.modules, {"gadgetry.devices.storage": self.fake(False, self.STORAGE_WHY),
                                             "gadgetry.devices.camera": self.fake(False, self.CAMERA_WHY)})

    def test_support_and_desktop_entry(self):
        with self.mods(), mock.patch.object(sys, "platform", "win32"):
            self.assertEqual(gui.support("storage"), (False, self.STORAGE_WHY))
            self.assertIn("Start menu", gui.install_desktop_entry())
        with mock.patch.object(sys, "platform", "darwin"):
            self.assertIn("Applications", gui.install_desktop_entry())
        self.assertEqual(gui.CONFIG.name, "gui.json")
        self.assertIn(gui.app_icon_name(), (gui.APP_ID, "applications-utilities"))

    def test_card_hotplug_watch_and_restore_gating(self):
        from gadgetry.devices import storage
        from gadgetry.ui import devpages
        started, stopped = [], []

        def watch(cb, interval_s=3):
            started.append(interval_s)
            return lambda: stopped.append(1)
        fa = FakeAdb([[r"^devices -l$", {"out": "List of devices attached\n\n"}]]).__enter__()
        win = gui.GadgetryWindow(None)
        try:
            spin(lambda: win._adb_scanned and win.inflight == 0)
            win._card_watch_update()                                  # Linux: UDisks signals, no polling
            self.assertIsNone(win._card_stop)
            with mock.patch.object(gui.sys, "platform", "darwin"), mock.patch.object(storage, "watch", watch), \
                    mock.patch.object(gui, "feature_support", lambda k: (True, "")):
                win.kind = "card"
                win._card_watch_update()
                win._card_watch_update()                              # already running: not started twice
                self.assertEqual(started, [3])
                win.kind = "phone"
                win._card_watch_update()                              # cards hidden, list closed: stopped
                self.assertEqual(stopped, [1])
                self.assertIsNone(win._card_stop)
        finally:
            win.jobs.stop_all()
            win.destroy()
            spin(lambda: True, 1)
            fa.__exit__(None, None, None)
        self.assertEqual(devpages.restore_unsupported(), "")           # Linux / UDisks: restore works
        import types
        fake_impl = types.SimpleNamespace(RESTORE_UNSUPPORTED="restoring isn't supported on macOS: test")
        with mock.patch.object(storage, "BACKEND", "mac"), \
                mock.patch.object(storage, "_backend_module", lambda n: fake_impl):
            self.assertIn("macOS", devpages.restore_unsupported())
        with mock.patch.object(sys, "platform", "darwin"):
            self.assertIn("disk4", devpages.token_meaning())
        self.assertIn("serial", devpages.token_meaning())

    def test_window_shows_why_cards_and_cameras_are_missing(self):
        fa = FakeAdb([[r"^devices -l$", {"out": "List of devices attached\n\n"}]]).__enter__()
        win = None
        try:
            with self.mods(), mock.patch.object(gui.sys, "platform", "win32"):
                win = gui.GadgetryWindow(None)
                spin(lambda: win._adb_scanned and win.inflight == 0)
                win.scan_cards()
                spin(lambda: win.inflight == 0)
                self.assertEqual(win.cards_error, self.STORAGE_WHY)
                menu = "\n".join(getattr(c, "placeholder_text", "") for c in win.dev_menu.get_children())
                self.assertIn(self.STORAGE_WHY, menu)
                self.assertIn(self.CAMERA_WHY, menu)
                help_box = win.other_devices_help()
                for exp in help_box.get_children():
                    if isinstance(exp, Gtk.Expander):
                        exp.set_expanded(True)
                spin(lambda: True, 0.3)
                txt = texts(help_box)
                self.assertIn(self.CAMERA_WHY, txt)
                self.assertIn(self.STORAGE_WHY, txt)
        finally:
            if win is not None:
                win.jobs.stop_all()
                win.destroy()
                spin(lambda: True, 1)
            fa.__exit__(None, None, None)
        self.assertEqual(test_gopro.BLOCKED, [])


if __name__ == "__main__":
    unittest.main()
