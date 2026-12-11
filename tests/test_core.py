"""Devices, dashboard, apps, undo, debloat, settings, tools: exact adb commands against the fake adb."""
import json
import unittest
from pathlib import Path

from harness import FakeAdb

from gadgetry.android import apps, debloat, info, maint, settingsprof
from gadgetry.android.adbx import Device, adb_caps, list_devices, wireless
from gadgetry.common import BadInput, Ctx
from gadgetry.undo import UndoLog, undo_records

SER = "R5CT00FAKE"


def dev(dry=False, lines=None):
    return Device(SER, Ctx(log=(lines.append if lines is not None else (lambda m: None)), dry_run=dry))


class DevicesTest(unittest.TestCase):
    def test_list_and_caps(self):
        with FakeAdb():
            ds = list_devices()
            self.assertEqual([d["serial"] for d in ds], [SER, "192.168.1.50:5555", "0123ABCDEF"])
            self.assertEqual(ds[0]["model"], "SM_S908U")
            self.assertFalse(ds[0]["wireless"])
            self.assertTrue(ds[1]["wireless"])
            self.assertEqual(ds[2]["state"], "unauthorized")
            caps = adb_caps()
            self.assertEqual(caps["version"], "28.0.2-debian")
            self.assertFalse(caps["pair"])              # old adb: pairing must be refused cleanly
            r = wireless(Ctx(log=lambda m: None), "pair", "192.168.1.50:37000", "123456")
            self.assertFalse(r.ok)
            self.assertIn("platform-tools 30", r.out)

    def test_wireless_connect_dry_run(self):
        with FakeAdb() as fa:
            r = wireless(Ctx(log=lambda m: None, dry_run=True), "connect", "192.168.1.50:5555")
            self.assertTrue(r.dry)
            self.assertFalse(any(c[0] == "connect" for c in fa.calls()))

    def test_dashboard(self):
        with FakeAdb() as fa:
            d = info.dashboard(dev())
            self.assertEqual(d["model"], "SM-S908U")
            self.assertEqual(d["android"], "14")
            self.assertEqual(d["battery"]["level"], 87)
            self.assertEqual(d["battery"]["temp_c"], 31.2)
            self.assertEqual(d["battery"]["health"], "good")
            self.assertEqual(d["battery"]["status"], "charging")
            self.assertEqual(d["battery"]["plugged"], "USB")
            self.assertEqual(d["storage"][0]["total"], 239362048 * 1024)
            self.assertEqual(d["uptime_s"], 93784)
            self.assertEqual(d["cpu_temp_c"], 38.5)
            self.assertEqual(d["wifi_ip"], "192.168.1.50")
            self.assertEqual(fa.mutating(), [])         # read-only

    def test_storage(self):
        with FakeAdb():
            s = info.storage_summary(dev())
            self.assertEqual(s["top_apps"][0]["package"], "com.whatsapp")
            self.assertEqual(s["categories"]["Photos"], 30000000000)


class AppsTest(unittest.TestCase):
    def test_list(self):
        with FakeAdb() as fa:
            rows = {r["package"]: r for r in apps.list_apps(dev())}
            self.assertEqual(rows["com.facebook.appmanager"]["state"], "removed")
            self.assertEqual(rows["com.samsung.android.app.spage"]["state"], "disabled")
            self.assertEqual(rows["com.whatsapp"]["state"], "enabled")
            self.assertFalse(rows["com.whatsapp"]["system"])
            self.assertTrue(rows["com.android.systemui"]["system"])
            self.assertEqual(rows["com.whatsapp"]["version_code"], 231234)
            self.assertEqual(rows["com.whatsapp"]["installer"], "com.android.vending")
            self.assertIsNone(rows["com.android.systemui"]["installer"])
            self.assertEqual(rows["com.whatsapp"]["size_data"], 4000000000)
            self.assertEqual(rows["com.whatsapp"]["label"], "WhatsApp")
            self.assertEqual(rows["com.sec.android.app.launcher"]["protected"], "launcher in use")
            self.assertEqual(rows["com.samsung.android.honeyboard"]["protected"], "keyboard in use")
            self.assertEqual(rows["com.google.android.apps.messaging"]["protected"], "default SMS app")
            self.assertIn("Play services", rows["com.google.android.gms"]["protected"])
            self.assertEqual(fa.mutating(), [])

    def test_detail(self):
        with FakeAdb():
            d = apps.app_detail(dev(), "com.whatsapp")
            self.assertEqual(d["versionName"], "2.24.21.8")
            self.assertFalse(d["permissions"]["android.permission.CAMERA"]["granted"])
            self.assertTrue(d["permissions"]["android.permission.CAMERA"]["runtime"])
            self.assertTrue(d["permissions"]["android.permission.READ_CONTACTS"]["granted"])
            self.assertEqual(d["appops"]["CAMERA"], "ignore")
            self.assertEqual(d["battery_whitelist"], "user")
            self.assertEqual(len(d["paths"]), 2)

    def test_uninstall_dry_run_issues_nothing(self):
        with FakeAdb() as fa:
            lines = []
            dd = dev(dry=True, lines=lines)
            r = apps.run_action(dd, dd.ctx, "uninstall",
                                ["com.samsung.android.bixby.agent", "com.whatsapp"], {})
            self.assertEqual(fa.mutating(), [])
            self.assertEqual(len(r["done"]), 2)
            self.assertTrue(all(x["dry"] for x in r["done"]))
            self.assertIn("  [dry-run] adb -s R5CT00FAKE shell pm uninstall -k --user 0 com.samsung.android.bixby.agent",
                          lines)
            self.assertFalse(any(c[0] == "pull" for c in fa.calls()))   # no APK backup in a dry run
            self.assertFalse((fa.home / "devices").exists())             # no undo record

    def test_uninstall_exact_commands_and_undo_record(self):
        with FakeAdb() as fa:
            d = dev()
            r = apps.run_action(d, d.ctx, "uninstall", ["com.samsung.android.bixby.agent"], {})
            self.assertEqual(fa.shell_cmds(), ["pm uninstall -k --user 0 com.samsung.android.bixby.agent"])
            self.assertEqual(len(r["done"]), 1)
            log = UndoLog(SER)
            self.assertEqual(log.path, fa.home / "devices" / SER / "undo.jsonl")
            [rec] = log.entries()
            self.assertEqual(rec["action"], "uninstall")
            self.assertEqual(rec["target"], "com.samsung.android.bixby.agent")
            self.assertEqual(rec["did"], [{"op": "shell", "cmd": "pm uninstall -k --user 0 com.samsung.android.bixby.agent"}])
            self.assertEqual(rec["undo"], [{"op": "shell",
                                            "cmd": "cmd package install-existing --user 0 com.samsung.android.bixby.agent"}])
            self.assertTrue(rec["reversible"])
            self.assertIsNone(rec["undone"])

    def test_protected_and_skips(self):
        with FakeAdb() as fa:
            d = dev()
            r = apps.run_action(d, d.ctx, "uninstall", ["com.android.systemui", "com.google.android.gms",
                                                        "com.sec.android.app.launcher", "com.facebook.appmanager",
                                                        "org.nothere.app"], {})
            self.assertEqual(fa.shell_cmds(), [])
            reasons = {s["package"]: s["reason"] for s in r["skipped"]}
            self.assertIn("protected", reasons["com.android.systemui"])
            self.assertIn("Play services", reasons["com.google.android.gms"])
            self.assertIn("launcher in use", reasons["com.sec.android.app.launcher"])
            self.assertEqual(reasons["com.facebook.appmanager"], "already removed for user 0")
            self.assertEqual(reasons["org.nothere.app"], "not on this phone")
            with self.assertRaises(BadInput):
                apps.run_action(d, d.ctx, "uninstall", ["com.x; reboot"], {})

    def test_disable_enable_permissions_appops_whitelist(self):
        with FakeAdb() as fa:
            d = dev()
            apps.run_action(d, d.ctx, "disable", ["com.samsung.android.game.gos", "com.samsung.android.app.spage"], {})
            apps.run_action(d, d.ctx, "enable", ["com.samsung.android.app.spage", "com.whatsapp"], {})
            apps.run_action(d, d.ctx, "grant", ["com.whatsapp"], {"permission": "android.permission.CAMERA"})
            apps.run_action(d, d.ctx, "grant", ["com.whatsapp"], {"permission": "android.permission.READ_CONTACTS"})
            apps.run_action(d, d.ctx, "appops", ["com.whatsapp"], {"op": "RUN_ANY_IN_BACKGROUND", "mode": "ignore"})
            apps.run_action(d, d.ctx, "battery-unrestrict", ["com.whatsapp", "org.example.notes"], {})
            apps.run_action(d, d.ctx, "force-stop", ["com.whatsapp"], {})
            self.assertEqual(fa.shell_cmds(), [
                "pm disable-user --user 0 com.samsung.android.game.gos",
                "pm enable --user 0 com.samsung.android.app.spage",
                "pm grant --user 0 com.whatsapp android.permission.CAMERA",
                "appops set --user 0 com.whatsapp RUN_ANY_IN_BACKGROUND ignore",
                "dumpsys deviceidle whitelist +org.example.notes",
                "am force-stop --user 0 com.whatsapp",
            ])
            undo = {(e["action"], e["target"]): e["undo"] for e in UndoLog(SER).entries()}
            self.assertEqual(undo[("appops", "com.whatsapp")][0]["cmd"],
                             "appops set --user 0 com.whatsapp RUN_ANY_IN_BACKGROUND allow")
            self.assertEqual(undo[("grant", "com.whatsapp")][0]["cmd"],
                             "pm revoke --user 0 com.whatsapp android.permission.CAMERA")
            self.assertEqual(undo[("enable", "com.samsung.android.app.spage")][0]["cmd"],
                             "pm disable-user --user 0 com.samsung.android.app.spage")
            self.assertIsNone(undo[("force-stop", "com.whatsapp")])

    def test_clear_data_needs_confirmation(self):
        with FakeAdb() as fa:
            d = dev()
            with self.assertRaises(BadInput):
                apps.run_action(d, d.ctx, "clear-data", ["com.whatsapp"], {})
            self.assertEqual(fa.mutating(), [])


class UndoTest(unittest.TestCase):
    def test_restore_everything_removed(self):
        with FakeAdb() as fa:
            d = dev()
            apps.run_action(d, d.ctx, "uninstall", ["com.samsung.android.bixby.agent"], {})
            apps.run_action(d, d.ctx, "disable", ["com.samsung.android.game.gos"], {})
            apps.run_action(d, d.ctx, "force-stop", ["com.whatsapp"], {})
            log = UndoLog(SER)
            pend = log.pending_removals()
            self.assertEqual([p["target"] for p in pend], ["com.samsung.android.game.gos", "com.samsung.android.bixby.agent"])
            fa.reset()
            res = undo_records(dev(dry=True), log, [p["id"] for p in pend], Ctx(dry_run=True, log=lambda m: None))
            self.assertEqual(fa.mutating(), [])                       # dry-run undo issues nothing
            self.assertEqual(len(log.pending_removals()), 2)
            res = undo_records(d, log, [p["id"] for p in pend], d.ctx)
            self.assertEqual(res, {"undone": 2, "failed": 0, "skipped": 0})
            self.assertEqual(fa.shell_cmds(), ["pm enable --user 0 com.samsung.android.game.gos",
                                               "cmd package install-existing --user 0 com.samsung.android.bixby.agent"])
            self.assertEqual(log.pending_removals(), [])
            raw = log.raw()
            self.assertEqual(sum(1 for r in raw if r.get("type") == "undone"), 2)

    def test_user_app_apk_backup_and_fallback(self):
        with FakeAdb() as fa:
            d = dev()
            apps.run_action(d, d.ctx, "uninstall", ["com.whatsapp"], {})
            pulls = [c[2:] for c in fa.calls() if c[2:3] == ["pull"]]
            self.assertEqual(len(pulls), 2)                            # base + split saved before uninstalling
            rec = UndoLog(SER).entries()[0]
            fb = rec["undo"][0]["fallback"]
            self.assertEqual(fb["op"], "install")
            self.assertTrue(all(Path(f).exists() for f in fb["files"]))
            fa.reset()
            res = undo_records(d, UndoLog(SER), [rec["id"]], d.ctx)
            self.assertEqual(res["undone"], 1)
            m = fa.mutating()
            self.assertEqual(m[0], ["shell", "cmd package install-existing --user 0 com.whatsapp"])
            self.assertEqual(m[1][:4], ["install-multiple", "-r", "--user", "0"])   # fallback from the saved APKs
            self.assertEqual([Path(x).name for x in m[1][4:]], ["base.apk", "split_config.arm64_v8a.apk"])


    def test_pending_removals_are_per_user(self):
        with FakeAdb():
            log = UndoLog(SER)
            undo = [{"op": "shell", "cmd": "cmd package install-existing --user 0 com.example.x"}]
            log.add("uninstall", "com.example.x", [], undo, user=0)
            log.add("uninstall", "com.example.x", [], [{"op": "shell", "cmd": "cmd package install-existing "
                                                        "--user 10 com.example.x"}], user=10)
            log.add("disable", "com.example.x", [], [{"op": "shell", "cmd": "pm enable --user 0 com.example.x"}],
                    user=0)                                             # newer removal for user 0 replaces the first
            pend = log.pending_removals()
            self.assertEqual(sorted((r["action"], r["user"]) for r in pend), [("disable", 0), ("uninstall", 10)])


class DebloatTest(unittest.TestCase):
    def test_profiles_load(self):
        with FakeAdb() as fa:                                          # a personal profile lives in <home>/profiles
            (fa.home / "profiles").mkdir(parents=True)
            (fa.home / "profiles" / "my-samsung.json").write_text(json.dumps({
                "id": "my-samsung", "name": "My Samsung", "preselect": ["safe", "caution"],
                "packages": [{"package": "com.samsung.android.bixby.agent", "action": "uninstall-user", "risk": "safe"},
                             {"package": "io.vikunja.app", "action": "disable-user", "risk": "caution"},
                             {"package": "com.samsung.android.messaging", "risk": "risky"},
                             {"package": "bad;name"}, "com.example.plain"]}))
            profs = debloat.load_profiles()
        for pid in ("samsung", "google", "generic", "my-samsung"):
            self.assertIn(pid, profs)
        self.assertTrue(profs["samsung"]["builtin"])
        self.assertFalse(profs["my-samsung"]["builtin"])
        mine = {r["package"]: r for r in profs["my-samsung"]["packages"]}
        self.assertEqual(mine["com.samsung.android.bixby.agent"]["action"], "uninstall")
        self.assertEqual(mine["io.vikunja.app"]["action"], "disable")
        self.assertEqual(mine["com.samsung.android.messaging"]["risk"], "risky")
        self.assertEqual(mine["com.example.plain"]["risk"], "caution")   # bare names: caution, uninstall
        self.assertNotIn("bad;name", mine)                                 # never reaches a shell command
        never = set(apps.PROTECTED) | set(apps.GMS)
        for p in profs.values():                                       # curated lists never include core packages
            self.assertFalse({r["package"] for r in p["packages"]} & never, p["id"])

    def test_preview_diff(self):
        with FakeAdb() as fa:
            pv = debloat.preview(dev(), debloat.get_profile("samsung"))
            rows = {r["package"]: r for r in pv["rows"]}
            self.assertEqual(rows["com.samsung.android.bixby.agent"]["status"], "will uninstall")
            self.assertTrue(rows["com.samsung.android.bixby.agent"]["selected"])
            self.assertEqual(rows["com.samsung.android.app.spage"]["status"], "will uninstall (currently disabled)")
            self.assertEqual(rows["com.facebook.appmanager"]["status"], "already removed")
            self.assertEqual(rows["com.samsung.android.game.gos"]["status"], "will uninstall")
            self.assertFalse(rows["com.samsung.android.game.gos"]["selected"])          # caution: unticked
            self.assertTrue(rows["com.samsung.android.messaging"]["status"].startswith("risky"))
            self.assertFalse(rows["com.samsung.android.messaging"]["actionable"])
            self.assertEqual(rows["com.samsung.android.voc"]["status"], "not installed")
            pv2 = debloat.preview(dev(), debloat.get_profile("samsung"), include_risky=True)
            self.assertTrue({r["package"]: r for r in pv2["rows"]}["com.samsung.android.messaging"]["actionable"])
            self.assertEqual(fa.mutating(), [])

    def test_apply_default_selection(self):
        with FakeAdb() as fa:
            d = dev()
            prof = debloat.get_profile("samsung")
            dlines = []
            debloat.apply(dev(dry=True, lines=dlines), Ctx(dry_run=True, log=lambda m: None), prof)
            self.assertEqual(fa.mutating(), [])
            res = debloat.apply(d, d.ctx, prof, None)
            self.assertEqual(fa.shell_cmds(), ["pm uninstall -k --user 0 com.samsung.android.bixby.agent",
                                               "pm uninstall -k --user 0 com.samsung.android.app.spage"])
            self.assertTrue(res["batch"].startswith("debloat-samsung-"))
            self.assertEqual({e["batch"] for e in UndoLog(SER).entries()}, {res["batch"]})
            fa.reset()
            # explicit choice: a risky row is refused unless include_risky, caution is fine
            debloat.apply(d, d.ctx, prof, ["com.samsung.android.messaging", "com.samsung.android.game.gos"])
            self.assertEqual(fa.shell_cmds(), ["pm uninstall -k --user 0 com.samsung.android.game.gos"])

    def test_profile_from_list(self):
        p = debloat.profile_from_list("package:com.a.b\n# x\ncom.c.d   Success\n", pid="t", name="T")
        self.assertEqual([r["package"] for r in p["packages"]], ["com.a.b", "com.c.d"])


class SettingsTest(unittest.TestCase):
    def test_diff_denylist(self):
        with FakeAdb():
            cur = settingsprof.snapshot(dev())
            self.assertEqual(cur["global"]["android_id"], "deadbeefcafe0001")
            target = {"global": {"android_id": "1111", "adb_enabled": "0", "device_name": "Other",
                                 "window_animation_scale": "0.5", "new_key_x": "1", "stay_on_while_plugged_in": "0"},
                      "secure": {"enabled_accessibility_services": "evil/.Svc"}, "system": {}}
            rows = {f"{r['ns']}/{r['key']}": r for r in settingsprof.diff(cur, target)}
            self.assertEqual(rows["global/android_id"]["status"], "blocked-hard")
            self.assertEqual(rows["global/adb_enabled"]["status"], "blocked-hard")
            self.assertEqual(rows["global/device_name"]["status"], "blocked-soft")
            self.assertEqual(rows["secure/enabled_accessibility_services"]["status"], "blocked-soft")
            self.assertEqual(rows["global/window_animation_scale"]["status"], "change")
            self.assertEqual(rows["global/new_key_x"]["status"], "add")
            self.assertEqual(rows["global/stay_on_while_plugged_in"]["status"], "same")
            rows2 = {f"{r['ns']}/{r['key']}": r for r in
                     settingsprof.diff(cur, target, allow=["global/device_name", "android_id"])}
            self.assertEqual(rows2["global/device_name"]["status"], "change")
            self.assertEqual(rows2["global/android_id"]["status"], "blocked-hard")    # hard stays blocked

    def test_profile_numbers_and_booleans_become_strings(self):
        cur = {"system": {"font_scale": "1.15", "show_touches": "0"}, "global": {}, "secure": {}}
        rows = {r["key"]: r for r in settingsprof.diff(cur, {"system": {"font_scale": 1.15, "show_touches": True},
                                                             "global": {"window_animation_scale": 0.5}})}
        self.assertEqual(rows["font_scale"]["status"], "same")
        self.assertEqual((rows["show_touches"]["status"], rows["show_touches"]["value"]), ("change", "1"))
        self.assertEqual(rows["window_animation_scale"]["value"], "0.5")
        with FakeAdb() as fa:                                          # pushing them used to raise TypeError in q()
            d = dev()
            settingsprof.apply(d, d.ctx, {"system": {"show_touches": True}, "global": {}, "secure": {}})
            self.assertEqual(fa.shell_cmds(), ["settings put system show_touches 1"])

    def test_apply_preset_and_undo(self):
        with FakeAdb() as fa:
            d = dev()
            ch = settingsprof.preset_changes("anim-half")
            settingsprof.apply(dev(dry=True), Ctx(dry_run=True, log=lambda m: None), ch)
            self.assertEqual(fa.mutating(), [])
            settingsprof.apply(d, d.ctx, ch, label="anim-half")
            self.assertEqual(fa.shell_cmds(), ["settings put global animator_duration_scale 0.5",
                                               "settings put global transition_animation_scale 0.5",
                                               "settings put global window_animation_scale 0.5"])
            recs = UndoLog(SER).entries()
            self.assertEqual({r["undo"][0]["cmd"] for r in recs},
                             {f"settings put global {k} 1.0" for k in
                              ("animator_duration_scale", "transition_animation_scale", "window_animation_scale")})
            fa.reset()
            settingsprof.apply(d, d.ctx, settingsprof.preset_changes("private-dns", {"host": "dns.quad9.net"}))
            self.assertEqual(fa.shell_cmds(), ["settings put global private_dns_mode hostname",
                                               "settings put global private_dns_specifier dns.quad9.net"])
            undo = {r["target"]: r["undo"][0]["cmd"] for r in UndoLog(SER).entries()}
            self.assertEqual(undo["global/private_dns_specifier"], "settings delete global private_dns_specifier")
            with self.assertRaises(BadInput):
                settingsprof.preset_changes("private-dns", {"host": "x; reboot"})

    def test_profile_push_blocks_unsafe(self):
        with FakeAdb() as fa:
            d = dev()
            prof = {"global": {"android_id": "1", "device_name": "X", "window_animation_scale": "0.5"},
                    "secure": {}, "system": {"show_touches": "1"}}
            settingsprof.apply(d, d.ctx, prof)
            self.assertEqual(fa.shell_cmds(), ["settings put global window_animation_scale 0.5",
                                               "settings put system show_touches 1"])


class ToolsTest(unittest.TestCase):
    def test_screenshot(self):
        with FakeAdb() as fa:
            f = maint.screenshot(dev())
            self.assertTrue(f.read_bytes().startswith(b"\x89PNG"))
            self.assertIn(["-s", SER, "exec-out", "screencap -p"], fa.calls())
            self.assertEqual(fa.mutating(), [])

    def test_files_and_soft_delete(self):
        with FakeAdb() as fa:
            d = dev()
            ents = maint.ls(d, "/sdcard")
            self.assertEqual([(e["name"], e["dir"]) for e in ents], [("DCIM", True), ("notes.txt", False)])
            with self.assertRaises(BadInput):
                maint.ls(d, "/data/data")
            with self.assertRaises(BadInput):
                maint.ls(d, "/sdcard/../data")
            with self.assertRaises(BadInput):
                maint.delete(d, d.ctx, "/sdcard")
            maint.delete(dev(dry=True), Ctx(dry_run=True, log=lambda m: None), "/sdcard/notes.txt")
            self.assertEqual(fa.mutating(), [])
            maint.delete(d, d.ctx, "/sdcard/notes.txt")
            self.assertEqual(fa.shell_cmds(), ["rm -rf /sdcard/notes.txt"])
            rec = UndoLog(SER).entries()[0]
            self.assertEqual(rec["undo"][0]["op"], "push")
            self.assertTrue(Path(rec["undo"][0]["local"]).exists())   # trash copy taken first
            fa.reset()
            undo_records(d, UndoLog(SER), [rec["id"]], d.ctx)
            self.assertEqual(fa.mutating(), [["push", rec["undo"][0]["local"], "/sdcard/"]])

    def test_soft_deletes_never_share_a_trash_copy(self):
        with FakeAdb([[r"^sh du -sk ", {"out": "4\tx\n"}]]) as fa:
            d = dev()
            maint.delete(d, d.ctx, "/sdcard/A/notes.txt")
            maint.delete(d, d.ctx, "/sdcard/B/notes.txt")             # same name, same second
            locs = [r["undo"][0]["local"] for r in UndoLog(SER).entries()]
            self.assertEqual(len(set(locs)), 2)
            self.assertEqual(sorted(Path(x).read_bytes() for x in locs),
                             [b"fake:/sdcard/A/notes.txt", b"fake:/sdcard/B/notes.txt"])
            got = maint.pull(d, d.ctx, "/sdcard/Download/error.log", str(fa.dir / "dl"))   # "error" in the name
            self.assertTrue(got.exists())

    def test_simple_reboot_listeners(self):
        with FakeAdb() as fa:
            d = dev()
            maint.simple(d, d.ctx, "trim-caches")
            maint.reboot(dev(dry=True), Ctx(dry_run=True, log=lambda m: None), "recovery")
            self.assertEqual(fa.mutating(), [["shell", "pm trim-caches 999999999999"]])
            maint.reboot(d, d.ctx, "recovery")
            self.assertEqual(fa.mutating()[-1], ["reboot", "recovery"])
            ls = maint.listeners(d)
            self.assertEqual(ls["notification"], ["com.google.android.apps.messaging/.Listener", "com.example.spy/.Spy"])
            self.assertEqual(ls["device_admin"], ["com.example.mdm/.Admin"])
            fa.reset()
            maint.set_listener(d, d.ctx, "notification", "com.example.spy/.Spy", False)
            self.assertEqual(fa.shell_cmds(), ["settings put secure enabled_notification_listeners "
                                               "com.google.android.apps.messaging/.Listener"])
            rec = UndoLog(SER).entries()[0]
            self.assertEqual(rec["undo"][0]["cmd"], "settings put secure enabled_notification_listeners "
                                                    "com.google.android.apps.messaging/.Listener:com.example.spy/.Spy")

    def test_logcat_filter(self):
        with FakeAdb() as fa:
            lines = []
            d = dev(lines=lines)
            r = maint.logcat(d, d.ctx, package="com.whatsapp", priority="W", grep="crash")
            self.assertEqual(r["lines"], 1)
            self.assertIn("crash in foo", lines[-1])
            lc = [c for c in fa.calls() if "logcat" in c][0]
            self.assertEqual(lc[2:], ["logcat", "-v", "threadtime", "-T", "300", "--pid=2000", "*:W"])



class PermissionsPerUserTest(unittest.TestCase):
    TXT = ("Packages:\n  Package [com.example.x] (abc):\n    install permissions:\n"
           "      android.permission.INTERNET: granted=true\n"
           "    User 0: ceDataInode=1 installed=true\n      runtime permissions:\n"
           "        android.permission.CAMERA: granted=true, flags=[ USER_SET ]\n"
           "    User 10: ceDataInode=2 installed=true\n      runtime permissions:\n"
           "        android.permission.CAMERA: granted=false, flags=[ USER_SET ]\n")

    def test_runtime_grants_come_from_that_users_block(self):
        p0 = apps.parse_dumpsys_package(self.TXT, "com.example.x", user=0)["permissions"]
        p10 = apps.parse_dumpsys_package(self.TXT, "com.example.x", user=10)["permissions"]
        self.assertTrue(p0["android.permission.CAMERA"]["granted"])
        self.assertFalse(p10["android.permission.CAMERA"]["granted"])    # "already granted" was user 0's state
        self.assertTrue(p10["android.permission.INTERNET"]["granted"])   # install permissions are per package


class JobsTest(unittest.TestCase):
    def test_job_stopped_while_queued_never_runs(self):
        import threading
        from gadgetry.jobs import JobManager
        jm, gate, ran = JobManager(), threading.Event(), []
        a = jm.start("first", lambda ctx: gate.wait(10), serial=SER)
        a.wait_lines(0, timeout=5)                                     # a holds the phone's lock
        b = jm.start("reboot", lambda ctx: ran.append(1), serial=SER)
        b.wait_lines(0, timeout=5)                                     # b is waiting for a's phone lock
        b.stop()
        gate.set()
        for j in (a, b):
            for _ in range(100):
                if j.done:
                    break
                j.wait_lines(j.seq, timeout=0.1)
        self.assertEqual((a.state, b.state, ran), ("done", "cancelled", []))

    def test_old_finished_jobs_are_trimmed_past_a_running_one(self):
        import threading
        from gadgetry import jobs
        jm, gate = jobs.JobManager(), threading.Event()
        old_max, jobs.MAX_JOBS = jobs.MAX_JOBS, 3
        try:
            jm.start("logcat", lambda ctx: gate.wait(10))               # oldest, still running
            for i in range(6):
                j = jm.start(f"quick {i}", lambda ctx: None)
                for _ in range(100):
                    if j.done:
                        break
                    j.wait_lines(j.seq, timeout=0.1)
            self.assertLessEqual(len(jm.list()), 4)
            self.assertEqual(jm.list()[-1]["title"], "logcat")
        finally:
            jobs.MAX_JOBS = old_max
            gate.set()


class TildeTest(unittest.TestCase):
    def test_paths_under_home_are_shown_with_a_tilde(self):
        import tempfile
        from unittest import mock
        from gadgetry.common import tilde
        base = Path(tempfile.gettempdir())
        with mock.patch.object(Path, "home", lambda: base / "someone"):
            self.assertEqual(tilde(base / "someone" / "Pictures" / "2026"), str(Path("~/Pictures/2026")))
            self.assertEqual(tilde(base / "someone"), "~")
            self.assertEqual(tilde(base / "someoneelse" / "x"), str(base / "someoneelse" / "x"))   # not a prefix
            self.assertEqual(tilde(base / "card"), str(base / "card"))


if __name__ == "__main__":
    unittest.main()
