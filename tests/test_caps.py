"""Device compatibility: adb device states, capability probe (SDK levels, skins, users), OEM refusals, Android 17
system-app refusal, Android 6 fallbacks, archived apps, TV, host adb mismatch, phone_backup fixes."""
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from harness import SCRATCH, FakeAdb, device_rules, fx

from gadgetry.android import adbx, apps, caps, debloat, info, maint, settingsprof
from gadgetry.android.adbx import Device, list_devices, state_help
from gadgetry.common import BadInput, Ctx
from gadgetry.undo import UndoLog, undo_records

SER = "R5CT00FAKE"
NOPERM = ("List of devices attached\n"
          "R5CT00FAKE             device usb:1-4 product:b0quew model:SM_S908U device:b0q transport_id:3\n"
          "0123ABCDEF             no permissions (user in plugdev group; are your udev rules wrong?); see "
          "[http://developer.android.com/tools/device.html] usb:1-1 transport_id:3\n"
          "0123AUTH               unauthorized usb:1-3 transport_id:5\n"
          "0123REC                recovery usb:1-5 product:x model:Y device:z transport_id:6\n"
          "192.168.1.9:5555       offline transport_id:7\n")
A17 = "Failure [DELETE_FAILED_INTERNAL_ERROR: only root can delete system app for a particular user]\n"
HYPER_DISABLE = "Exception occurred while executing 'disable-user':\njava.lang.SecurityException: Cannot disable system packages.\n"
GRANT_DENIED = ("Exception occurred while executing 'grant':\njava.lang.SecurityException: grantRuntimePermission: "
                "Neither user 2000 nor current process has android.permission.GRANT_RUNTIME_PERMISSIONS.\n")


def dev(dry=False, lines=None):
    return Device(SER, Ctx(log=(lines.append if lines is not None else (lambda m: None)), dry_run=dry))


def probes(fa):
    return [c for c in fa.calls() if c[2:3] == ["exec-out"] and "echo ==pk:props" in c[3]]


class DeviceStatesTest(unittest.TestCase):
    def test_states_parsed_and_explained(self):
        with FakeAdb(extra_rules=[[r"^devices -l$", {"out": NOPERM}]]):
            ds = {d["serial"]: d for d in list_devices()}
            self.assertEqual(ds["0123ABCDEF"]["state"], "no permissions")
            self.assertEqual(ds["0123ABCDEF"]["usb"], "1-1")
            self.assertEqual(ds["0123ABCDEF"]["transport_id"], "3")
            self.assertIn("udev rules wrong", ds["0123ABCDEF"]["state_detail"])
            self.assertEqual(ds["0123AUTH"]["state"], "unauthorized")
            self.assertEqual(ds["0123REC"]["state"], "recovery")
            self.assertEqual(ds["0123REC"]["model"], "Y")
            self.assertEqual(ds["192.168.1.9:5555"]["state"], "offline")
            self.assertTrue(ds["192.168.1.9:5555"]["wireless"])
            self.assertEqual([s for s, d in ds.items() if d["usable"]], [SER])
            self.assertEqual(ds[SER]["help"], "")
            self.assertIn('TAG+="uaccess"', ds["0123ABCDEF"]["help"])
            self.assertIn("udevadm", ds["0123ABCDEF"]["help"])
            self.assertIn("Allow", ds["0123AUTH"]["help"])
            self.assertIn("adb reconnect offline", ds["192.168.1.9:5555"]["help"])

    def test_state_help_table(self):
        for st in ("unauthorized", "offline", "no permissions", "recovery", "sideload", "rescue", "bootloader",
                   "authorizing", "connecting", "host"):
            self.assertTrue(state_help(st, "linux"), st)
        self.assertEqual(state_help("device"), "")
        self.assertIn("driver", state_help("no permissions", "win32"))
        self.assertIn("driver", state_help("unauthorized", "win32"))
        self.assertIn("plugdev", state_help("no permissions", "linux"))
        self.assertIn("'device' state", state_help("weird"))


class ProbeTest(unittest.TestCase):
    def test_default_phone_one_round_trip(self):
        with FakeAdb() as fa:
            d = dev()
            cp = caps.get(d)
            self.assertEqual(len(probes(fa)), 1)
            self.assertEqual(len(fa.calls()), 1)
            self.assertEqual((cp.sdk, cp.release, cp.manufacturer, cp.model), (34, "14", "samsung", "SM-S908U"))
            self.assertEqual((cp.skin, cp.family, cp.device_type), ("One UI", "samsung", "phone"))
            self.assertTrue(cp.has_cmd)
            self.assertIn("package", cp.services)
            self.assertTrue(cp.has_tool("pidof") and cp.has_tool("logcat --pid"))
            self.assertEqual(cp.users, [{"id": 0, "name": "Owner", "flags": 0xc13, "running": True, "kind": "owner",
                                         "locked": False}])
            self.assertEqual(cp.current_user, 0)
            self.assertEqual(cp.restore_cmd, "cmd package install-existing")
            self.assertEqual(cp.uninstall_mode, "uninstall")
            self.assertTrue(cp.bypass_low_target and cp.cache_clear)
            self.assertEqual(d.sdk(), 34)                   # props primed by the probe: no extra getprop
            self.assertEqual(len(fa.calls()), 1)
            caps.get(d)
            self.assertEqual(len(probes(fa)), 1)            # cached per serial
            caps.get(d, refresh=True)
            self.assertEqual(len(probes(fa)), 2)
            dd = cp.to_dict()
            json.dumps(dd)
            self.assertEqual(dd["restore_cmd"], "cmd package install-existing")
            self.assertIn("pair", dd["unavailable"])        # adb 28 on this laptop
            self.assertIsNone(cp.why_not("clear-cache"))
            self.assertEqual(fa.mutating(), [])

    def test_skins(self):
        want = {"samsung": ("One UI", "6.1", "samsung"), "hyperos": ("HyperOS", "2.0", "xiaomi"),
                "oneplus": ("OxygenOS", "15.0.0", "oplus"), "vivo": ("Funtouch OS", "14.0", "vivo"),
                "stock": ("stock", "", "other")}
        for skin, exp in want.items():
            with FakeAdb(extra_rules=device_rules(skin=skin)):
                cp = caps.get(dev())
                self.assertEqual((cp.skin, cp.skin_version, cp.family), exp, skin)
        with FakeAdb(extra_rules=device_rules(skin="tv", **{"ro.config.low_ram": "true"})):
            cp = caps.get(dev())
            self.assertEqual(cp.device_type, "tv")
            self.assertTrue(cp.low_ram)
            self.assertEqual(cp.why_not("phone-pages"), "not available on TV/watch/car devices")

    def test_sdk_levels(self):
        with FakeAdb(extra_rules=device_rules(sdk=23)):
            cp = caps.get(dev())
            self.assertFalse(cp.has_cmd)
            self.assertEqual(cp.services, [])
            self.assertEqual(cp.restore_cmd, "pm install-existing")
            self.assertFalse(cp.has_tool("logcat --pid") or cp.has_tool("pidof"))
            self.assertIn("Android 14", cp.why_not("clear-cache"))
            self.assertIn("Android 10", cp.why_not("display-id"))
        with FakeAdb(extra_rules=device_rules(sdk=30)):
            cp = caps.get(dev())
            self.assertFalse(cp.bypass_low_target)
            self.assertIsNotNone(cp.why_not("screenrecord-long"))
        with FakeAdb(extra_rules=device_rules(sdk=37)):
            cp = caps.get(dev())
            self.assertEqual(cp.uninstall_mode, "disable")
            self.assertIn("Android 17", cp.why_not("uninstall-system"))
            cp.note_guard("disable", "refused")
            self.assertEqual(cp.uninstall_mode, "none")

    def test_users_and_locked_secure_folder(self):
        with FakeAdb(extra_rules=device_rules(users=True)) as fa:
            d = dev()
            cp = caps.get(d)
            us = {u["id"]: u for u in cp.users}
            self.assertEqual(sorted(us), [0, 95, 150])
            self.assertEqual(us[150]["kind"], "Secure Folder")
            self.assertTrue(us[150]["locked"])
            self.assertEqual(us[95]["kind"], "Dual Messenger")
            self.assertFalse(us[95]["locked"])
            with self.assertRaises(caps.UserLocked) as cm:
                apps.run_action(d, d.ctx, "disable", ["com.whatsapp"], {}, user=150)
            self.assertIn("locked", str(cm.exception))
            self.assertIsInstance(cm.exception, BadInput)
            with self.assertRaises(caps.UserLocked):
                apps.list_apps(d, user=150)
            self.assertEqual(fa.mutating(), [])

    def test_failed_probe_not_cached_and_secure_folder_fallback(self):
        with FakeAdb(extra_rules=[[r"^sh echo ==pk:", {"out": "", "rc": 1}]]) as fa:
            fa.set_rules([[r"^sh getprop$", {"out": ""}]])          # phone not answering
            d = dev()
            self.assertEqual(caps.get(d).sdk, 0)
            fa.set_rules([])
            self.assertEqual(caps.get(d).sdk, 34)                   # re-probed, now cached
            self.assertEqual(len(probes(fa)), 2)
        us = caps.parse_users("Users:\n\tUserInfo{0:Owner:c13} running\n\tUserInfo{150:Secure Folder:10001030}\n")
        self.assertTrue(us[1]["locked"])                            # access probe missing: Secure Folder is locked
        us = caps.parse_users("\tUserInfo{10:Work:30} running\n", "10 package:com.x\n")
        self.assertEqual((us[0]["kind"], us[0]["locked"]), ("work profile", False))

    def test_host_adb_mismatch(self):
        rules = [[r"^devices -l$", {"out": "List of devices attached\n",
                                    "err": "adb server version (41) doesn't match this client (39); killing...\n"}]]
        with FakeAdb(extra_rules=rules):
            list_devices()
            h = caps.host_info()
            self.assertEqual(h["version"], "28.0.2-debian")
            self.assertEqual(h["major"], 28)
            self.assertFalse(h["pair"])
            self.assertIn("GADGETRY_ADB", h["problem"])
            self.assertIn("ADB", h["problem"])
        with FakeAdb():
            list_devices()
            h = caps.host_info()
            self.assertIsNone(h["problem"])
            self.assertIn("platform-tools 30", h["note"])


class ExplainTest(unittest.TestCase):
    def cp(self, skin):
        fam = {"hyperos": "xiaomi", "oneplus": "oplus", "vivo": "vivo", "samsung": "samsung"}.get(skin, "other")
        return caps.Caps(sdk=34, skin={"hyperos": "HyperOS"}.get(skin, skin), family=fam)

    def test_messages(self):
        x = caps.explain_error(GRANT_DENIED, self.cp("hyperos"))
        self.assertIn('"USB debugging (Security settings)"', x)
        self.assertIn("Mi account", x)
        self.assertIn("Disable permission monitoring", caps.explain_error(
            "java.lang.SecurityException: Permission denial: writing to settings requires:"
            "android.permission.WRITE_SECURE_SETTINGS", self.cp("oneplus")))
        self.assertIn("unverified", caps.explain_error(
            "java.lang.SecurityException: Injecting to another application requires INJECT_EVENTS permission",
            self.cp("vivo")))
        inst = caps.explain_error("Failure [INSTALL_FAILED_USER_RESTRICTED: Install canceled by user]",
                                  self.cp("hyperos"))
        self.assertIn('"Install via USB"', inst)
        self.assertIn("HyperOS", caps.explain_error(HYPER_DISABLE, self.cp("hyperos")))
        self.assertIn("not possible over plain adb", caps.explain_error(HYPER_DISABLE, self.cp("hyperos")))
        self.assertIn("Android 17", caps.explain_error(A17, None))
        self.assertIn("bypass", caps.explain_error("Failure [INSTALL_FAILED_DEPRECATED_SDK_VERSION: App package "
                                                   "must target at least SDK version 23]", self.cp("stock")))
        self.assertIn("locked", caps.explain_error(
            "java.lang.SecurityException: Shell does not have permission to access user 150", None))
        self.assertIn("Auto Blocker", caps.explain_error("adb: no devices/emulators found", None))
        self.assertIsNone(caps.explain_error("Success", None))
        self.assertEqual(caps.classify(GRANT_DENIED, None)["feature"], "guard")


class AppsCompatTest(unittest.TestCase):
    def test_debloat_preview_explains_android17_and_hyperos(self):
        with FakeAdb(extra_rules=device_rules(sdk=37)) as fa:
            rows = {r["package"]: r for r in debloat.preview(dev(), debloat.get_profile("samsung"))["rows"]}
            bixby = rows["com.samsung.android.bixby.agent"]
            self.assertEqual(bixby["status"], "will disable instead")
            self.assertIn("Android 17", bixby["note"])
            self.assertTrue(bixby["actionable"])
            self.assertEqual(rows["com.samsung.android.app.spage"]["status"], "already disabled")
            self.assertEqual(fa.mutating(), [])
        with FakeAdb(extra_rules=device_rules(sdk=37, skin="hyperos")):
            caps.clear()
            d = dev()
            caps.get(d).guards["disable"] = "Cannot disable system packages"   # learned from a refused disable
            rows = {r["package"]: r for r in debloat.preview(d, debloat.get_profile("samsung"))["rows"]}
            r = rows["com.samsung.android.bixby.agent"]
            self.assertEqual(r["status"], "not possible over adb")
            self.assertFalse(r["actionable"])

    def test_android17_uninstall_becomes_disable_in_dry_run_and_real(self):
        with FakeAdb(extra_rules=device_rules(sdk=37)) as fa:
            lines = []
            dd = dev(dry=True, lines=lines)
            r = apps.run_action(dd, dd.ctx, "uninstall", ["com.samsung.android.bixby.agent", "org.example.notes"], {})
            self.assertEqual(fa.mutating(), [])
            self.assertIn("  com.samsung.android.bixby.agent: will be disabled instead: Android 17 doesn't allow "
                          "removing system apps over adb", lines)
            self.assertIn("  [dry-run] adb -s R5CT00FAKE shell pm disable-user --user 0 com.samsung.android.bixby.agent",
                          lines)
            self.assertIn("will be disabled instead", r["done"][0]["note"])
            self.assertEqual(r["done"][1]["cmd"], "pm uninstall -k --user 0 org.example.notes")   # user app: removed
            self.assertEqual(apps.uninstall_plan(caps.get(dd), True)[0], "disable")
            d = dev()
            apps.run_action(d, d.ctx, "uninstall", ["com.samsung.android.bixby.agent",
                                                    "com.samsung.android.app.spage"], {"backup_apk": False})
            self.assertEqual(fa.shell_cmds(), ["pm disable-user --user 0 com.samsung.android.bixby.agent"])
            [rec] = UndoLog(SER).entries()
            self.assertEqual(rec["action"], "disable")
            self.assertEqual(rec["undo"], [{"op": "shell", "cmd": "pm enable --user 0 com.samsung.android.bixby.agent"}])
            self.assertEqual(rec["user"], 0)

    def test_android17_refusal_at_run_time_switches_batch_to_disable(self):
        rules = [[r"^sh pm uninstall -k --user 0 com\.samsung\.android\.bixby\.agent$", {"out": A17, "rc": 1}]]
        with FakeAdb(extra_rules=rules) as fa:
            d = dev()
            r = apps.run_action(d, d.ctx, "uninstall", ["com.samsung.android.bixby.agent",
                                                        "com.samsung.android.game.gos"], {})
            self.assertEqual(fa.shell_cmds(), ["pm uninstall -k --user 0 com.samsung.android.bixby.agent",
                                               "pm disable-user --user 0 com.samsung.android.bixby.agent",
                                               "pm disable-user --user 0 com.samsung.android.game.gos"])
            self.assertEqual(len(r["done"]), 2)
            self.assertEqual(r["failed"], [])
            self.assertEqual(caps.get(d).uninstall_mode, "disable")

    def test_hyperos_refuses_disable_once_then_skips(self):
        rules = device_rules(sdk=37, skin="hyperos") + [[r"^sh pm disable-user ", {"out": HYPER_DISABLE, "rc": 255}]]
        with FakeAdb(extra_rules=rules) as fa:
            d = dev()
            r = apps.run_action(d, d.ctx, "uninstall", ["com.samsung.android.bixby.agent",
                                                        "com.samsung.android.game.gos"], {})
            self.assertEqual(fa.shell_cmds(), ["pm disable-user --user 0 com.samsung.android.bixby.agent"])
            self.assertIn("not possible over plain adb", r["failed"][0]["why"])
            self.assertEqual(r["skipped"][0]["package"], "com.samsung.android.game.gos")
            self.assertIn("not possible over plain adb", r["skipped"][0]["reason"])
            self.assertEqual(caps.get(d).uninstall_mode, "none")
            fa.reset()
            r = apps.run_action(d, d.ctx, "uninstall", ["com.samsung.android.game.gos"], {})
            self.assertEqual(fa.shell_cmds(), [])
            self.assertIn("not possible over plain adb", r["skipped"][0]["reason"])

    def test_oem_guard_stops_the_batch(self):
        rules = device_rules(skin="hyperos") + [[r"^sh pm grant ", {"out": GRANT_DENIED, "rc": 255}]]
        with FakeAdb(extra_rules=rules) as fa:
            d = dev()
            r = apps.run_action(d, d.ctx, "grant", ["com.whatsapp", "org.example.notes"],
                                {"permission": "android.permission.CAMERA"})
            self.assertEqual(fa.shell_cmds(), ["pm grant --user 0 com.whatsapp android.permission.CAMERA"])
            self.assertIn("USB debugging (Security settings)", r["failed"][0]["why"])
            self.assertEqual(r["skipped"], [{"package": "org.example.notes", "reason": r["failed"][0]["why"]}])
            self.assertIn("grant", r["blocked"])
            self.assertIn("Security settings", caps.get(d).why_not("grant"))

    def test_other_user_threaded_through_and_undone_to_same_user(self):
        u95 = [[r"^sh pm list packages -f -i -U -u --show-versioncode --user 95$",
                {"out": "package:/data/app/w/base.apk=com.whatsapp versionCode:231234 installer=com.android.vending uid:9510300\n"
                        "package:/system/app/G/G.apk=com.samsung.android.game.gos versionCode:1 installer=null uid:9510301\n"}],
               [r"^sh pm list packages --user 95$", {"out": "package:com.whatsapp\npackage:com.samsung.android.game.gos\n"}],
               [r"^sh pm list packages -d --user 95$", {"out": ""}],
               [r"^sh pm list packages -s -u --user 95$", {"out": "package:com.samsung.android.game.gos\n"}],
               [r"^sh pm (disable-user|enable) --user 95 ", {"out": "Package new state: x\n"}]]
        with FakeAdb(extra_rules=device_rules(users=True) + u95) as fa:
            d = dev()
            rows = {r["package"]: r for r in apps.list_apps(d, user=95)}
            self.assertEqual(set(rows), {"com.whatsapp", "com.samsung.android.game.gos"})
            self.assertEqual(rows["com.whatsapp"]["user"], 95)
            r = apps.run_action(d, d.ctx, "disable", ["com.samsung.android.game.gos"], {"user": 95})
            self.assertEqual(r["user"], 95)
            self.assertEqual(fa.shell_cmds(), ["pm disable-user --user 95 com.samsung.android.game.gos"])
            [rec] = UndoLog(SER).entries()
            self.assertEqual(rec["user"], 95)
            fa.reset()
            undo_records(d, UndoLog(SER), [rec["id"]], d.ctx)
            self.assertEqual(fa.shell_cmds(), ["pm enable --user 95 com.samsung.android.game.gos"])

    def test_old_undo_record_without_user_means_user_0(self):
        with FakeAdb() as fa, tempfile.TemporaryDirectory(dir=SCRATCH) as td:
            apk = Path(td) / "base.apk"
            apk.write_bytes(b"x")
            log = UndoLog(SER)
            log._append({"id": "old1", "ts": "2026-01-01T00:00:00", "batch": "b", "action": "uninstall",
                         "target": "org.example.notes", "detail": "", "did": [], "reversible": True, "ok": True,
                         "note": "", "undo": [{"op": "shell", "cmd": "cmd package install-existing --user 0 "
                                                                     "org.example.notes", "fallback":
                                               {"op": "install", "files": [str(apk)]}}]})
            rules = [[r"^sh cmd package install-existing --user 0 org\.example\.notes$", {"out": "Failure\n", "rc": 1}]]
            fa.set_rules(rules)
            d = dev()
            res = undo_records(d, log, ["old1"], d.ctx)
            self.assertEqual(res["undone"], 1)
            self.assertEqual(fa.mutating()[-1], ["install", "-r", "--user", "0", str(apk)])

    def test_launch_phone_tv_and_android6(self):
        res_rule = [[r"^sh cmd package resolve-activity --brief --user 0 -a android\.intent\.action\.MAIN -c "
                     r"android\.intent\.category\.LAUNCHER com\.whatsapp$",
                     {"out": "priority=0 preferredOrder=0\ncom.whatsapp/.Main\n"}],
                    [r"^sh cmd package resolve-activity --brief --user 0 -a android\.intent\.action\.MAIN -c "
                     r"android\.intent\.category\.LEANBACK_LAUNCHER com\.whatsapp$", {"out": "No activity found\n"}],
                    [r"^sh (am start|monkey) ", {"out": ""}]]
        with FakeAdb(extra_rules=res_rule) as fa:
            d = dev()
            apps.run_action(d, d.ctx, "launch", ["com.whatsapp"], {})
            self.assertEqual(fa.shell_cmds(), ["am start --user 0 -n com.whatsapp/.Main"])
        tv = [[r"^sh cmd package resolve-activity --brief --user 0 -a android\.intent\.action\.MAIN -c "
               r"android\.intent\.category\.LEANBACK_LAUNCHER com\.whatsapp$", {"out": "com.whatsapp/.TvMain\n"}]]
        with FakeAdb(extra_rules=device_rules(skin="tv") + tv + res_rule) as fa:
            d = dev()
            apps.run_action(d, d.ctx, "launch", ["com.whatsapp"], {})
            self.assertEqual(fa.shell_cmds(), ["am start --user 0 -n com.whatsapp/.TvMain"])
        a6 = [[r"^sh dumpsys activity activities$",
               {"out": "  Stack #0:\n    Run #0: ActivityRecord{1a2b u0 com.sec.android.app.launcher/.Launcher t1}\n"}]]
        with FakeAdb(extra_rules=device_rules(sdk=23) + a6 + res_rule) as fa:
            d = dev()
            apps.run_action(d, d.ctx, "launch", ["com.whatsapp"], {})
            self.assertEqual(fa.shell_cmds(), ["monkey -p com.whatsapp -c android.intent.category.LAUNCHER 1"])
            self.assertEqual(apps.dynamic_protected(d)["com.sec.android.app.launcher"], "launcher in use")

    def test_android6_restore_and_list_fallback(self):
        rules = device_rules(sdk=23) + [
            [r"^sh pm list packages -f -i -U -u (--show-versioncode )?--user 0$", {"out": "", "err": "Error: Unknown option: -U\n", "rc": 1}],
            [r"^sh pm list packages -f -i -u --user 0$", {"out": "package:/system/app/F/F.apk=com.facebook.appmanager installer=null\n"
                                                                 "package:/data/app/w/base.apk=com.whatsapp installer=com.android.vending\n"}],
            [r"^sh dumpsys activity activities$", {"out": ""}],
            [r"^sh pm install-existing --user 0 (\S+)$", {"out": "Package com.facebook.appmanager installed for user: 0\n"}]]
        with FakeAdb(extra_rules=rules) as fa:
            d = dev()
            st = apps.device_state(d)
            self.assertIn("com.facebook.appmanager", st["all"])
            apps.run_action(d, d.ctx, "restore", ["com.facebook.appmanager"], {})
            self.assertEqual(fa.shell_cmds(), ["pm install-existing --user 0 com.facebook.appmanager"])
            fa.reset()
            undo_records(d, UndoLog(SER), [UndoLog(SER).entries()[0]["id"]], d.ctx)
            self.assertEqual(fa.shell_cmds(), ["pm uninstall -k --user 0 com.facebook.appmanager"])
            # an old record made with `cmd package` is replayed with pm on a phone without cmd
            fa.reset()
            UndoLog(SER).add("uninstall", "com.facebook.appmanager", [], [{"op": "shell", "cmd":
                             "cmd package install-existing --user 0 com.facebook.appmanager"}], user=0)
            undo_records(d, UndoLog(SER), [UndoLog(SER).entries()[0]["id"]], d.ctx)
            self.assertEqual(fa.shell_cmds(), ["pm install-existing --user 0 com.facebook.appmanager"])

    def test_archived_apps_android15(self):
        rules = device_rules(sdk=35) + [[r"^sh pm list packages --show-archived --user 0$",
                                         {"out": fx("pm_list_installed.txt") + "package:com.facebook.appmanager\n"}]]
        with FakeAdb(extra_rules=rules) as fa:
            d = dev()
            rows = {r["package"]: r for r in apps.list_apps(d)}
            self.assertEqual(rows["com.facebook.appmanager"]["state"], "archived")
            self.assertNotIn("com.facebook.appmanager", apps.removed_on_device(d))
            r = apps.run_action(d, d.ctx, "restore", ["com.facebook.appmanager"], {})
            self.assertIn("archived", r["skipped"][0]["reason"])
            self.assertEqual(fa.mutating(), [])


class ToolsCompatTest(unittest.TestCase):
    def test_screenrecord_retry_size_display_and_long(self):
        rules = [[r"^sh screenrecord --time-limit 5 --bit-rate 6000000 /sdcard/",
                  {"out": "ERROR: unable to configure video/avc codec (err=-38)\n", "rc": 1}],
                 [r"^sh screenrecord ", {"out": ""}], [r"^sh rm -f ", {"out": ""}]]
        with FakeAdb(extra_rules=rules) as fa:
            d = dev()
            f = maint.screenrecord(d, d.ctx, 5)
            self.assertTrue(f.exists())
            cmds = fa.shell_cmds()
            self.assertTrue(cmds[0].startswith("screenrecord --time-limit 5 --bit-rate 6000000 /sdcard/"))
            self.assertTrue(cmds[1].startswith("screenrecord --time-limit 5 --bit-rate 6000000 --size 1280x720 /sdcard/"))
            self.assertTrue(cmds[2].startswith("rm -f /sdcard/gadgetry-rec-"))
            lines = []
            maint.screenrecord(dev(dry=True, lines=lines), Ctx(dry_run=True, log=lines.append), 600, display_id=2)
            self.assertTrue(any("screenrecord --time-limit 600 --bit-rate 6000000 --display-id 2 " in ln for ln in lines))
        with FakeAdb(extra_rules=device_rules(sdk=28)):
            lines = []
            maint.screenrecord(dev(dry=True), Ctx(dry_run=True, log=lines.append), 600, display_id=2)
            self.assertTrue(any("--time-limit 180 --bit-rate 6000000 /sdcard" in ln for ln in lines), lines)
            self.assertTrue(any("needs Android 10" in ln for ln in lines))

    def test_screenrecord_kept_on_the_phone_when_the_pull_fails(self):
        with FakeAdb(extra_rules=[[r"^sh screenrecord ", {"out": ""}], [r"^sh rm -f ", {"out": ""}]]) as fa:
            d = dev()
            cap = maint.captures_dir(d)
            cap.chmod(0o500)                                   # the fake adb's pull can't write: the pull fails
            try:
                with self.assertRaises(RuntimeError) as cm:
                    maint.screenrecord(d, d.ctx, 5)
            finally:
                cap.chmod(0o700)
            self.assertIn("still on the phone", str(cm.exception))
            self.assertFalse(any(c.startswith("rm ") for c in fa.shell_cmds()))   # the only copy isn't deleted

    def test_logcat_without_pid_support(self):
        rules = device_rules(sdk=23) + [[r"^sh ps$", {"out": "USER PID PPID VSIZE RSS WCHAN PC NAME\n"
                                                              "u0_a12 2000 1 100 10 0 0 S com.whatsapp\n"}]]
        with FakeAdb(extra_rules=rules) as fa:
            lines = []
            d = dev(lines=lines)
            r = maint.logcat(d, d.ctx, package="com.whatsapp", priority="I")
            self.assertEqual(r["lines"], 2)                     # pid 1000's line filtered out here, not by logcat
            lc = [c for c in fa.calls() if "logcat" in c][0]
            self.assertEqual(lc[2:], ["logcat", "-v", "threadtime", "-T", "300", "*:I"])

    def test_input_refused_explained(self):
        rules = device_rules(skin="oneplus") + [[r"^sh input ", {"out": "java.lang.SecurityException: Injecting to "
                                                                       "another application requires INJECT_EVENTS "
                                                                       "permission\n", "rc": 255}]]
        with FakeAdb(extra_rules=rules):
            d = dev()
            r = maint.send_text(d, d.ctx, "hello")
            self.assertFalse(r["ok"])
            self.assertIn("Disable permission monitoring", r["why"])
            self.assertIn("Disable permission monitoring", maint.simple(d, d.ctx, "wake")["why"])

    def test_tv_wifi_ip_not_wlan0(self):
        rules = device_rules(skin="tv") + [
            [r"^sh ip -f inet addr show wlan0$", {"out": "", "err": "Device \"wlan0\" does not exist.\n", "rc": 1}],
            [r"^sh ip -f inet addr show$", {"out": "1: lo: <LOOPBACK>\n    inet 127.0.0.1/8 scope host lo\n"
                                                   "5: rmnet0: <UP>\n    inet 10.1.2.3/30 scope global rmnet0\n"
                                                   "7: eth0: <UP>\n    inet 192.168.1.77/24 brd 192.168.1.255 scope global eth0\n"}]]
        with FakeAdb(extra_rules=rules):
            self.assertEqual(adbx.wifi_ip(dev()), "192.168.1.77")
            d = info.dashboard(dev())
            self.assertEqual((d["device_type"], d["wifi_ip"]), ("tv", "192.168.1.77"))


class SettingsCompatTest(unittest.TestCase):
    def test_multiline_values_reread(self):
        rules = [[r"^sh settings list secure$", {"out": "a_key=1\nmulti_key=line1\nline2 has = sign\nb_key=2\n"}],
                 [r"^sh settings get secure multi_key$", {"out": "line1\nline2 has = sign\n"}]]
        with FakeAdb(extra_rules=rules) as fa:
            snap = settingsprof.snapshot(dev())
            self.assertEqual(snap["secure"], {"a_key": "1", "multi_key": "line1\nline2 has = sign", "b_key": "2"})
            self.assertIn(["-s", SER, "exec-out", "settings get secure multi_key"], fa.calls())

    def test_push_failure_per_key_and_guard(self):
        denied = ("java.lang.SecurityException: Permission denial: writing to settings requires:"
                  "android.permission.WRITE_SECURE_SETTINGS\n")
        rules = device_rules(skin="hyperos") + [[r"^sh settings put global ", {"out": denied, "rc": 255}]]
        with FakeAdb(extra_rules=rules) as fa:
            d = dev()
            res = settingsprof.apply(d, d.ctx, settingsprof.preset_changes("anim-half"))
            self.assertEqual(fa.shell_cmds(), ["settings put global animator_duration_scale 0.5"])
            self.assertEqual(res["failed"], ["global/animator_duration_scale"])
            self.assertIn("USB debugging (Security settings)", res["errors"]["global/animator_duration_scale"])
            self.assertEqual([s["key"] for s in res["skipped"]], ["global/transition_animation_scale",
                                                                   "global/window_animation_scale"])


class PhoneBackupCompatTest(unittest.TestCase):
    def test_devices_user_and_android_data(self):
        from gadgetry.android import phone_backup as pb
        rules = [[r"^devices -l$", {"out": NOPERM}],
                 [r"^sh pm list packages -f -U -i --show-versioncode --user 0$",
                  {"out": "package:/data/app/w/base.apk=com.whatsapp versionCode:1 installer=x uid:10300\n"}],
                 [r"^sh pm list packages -3 --user 0$", {"out": "package:com.whatsapp\n"}],
                 [r"^sh if \[ -d .*/Android/data/app\.organicmaps/files", {"out": "no\n"}],
                 [r"^sh if \[ -d .*/Android/data/com\.dimowner", {"out": "ok\n"}],
                 [r"^sh \[ -d '?/sdcard/Android/data/com\.dimowner", {"out": ""}]]
        with FakeAdb(extra_rules=rules) as fa, tempfile.TemporaryDirectory(dir=SCRATCH) as td:
            states = {d["serial"]: d["state"] for d in pb.connected_devices()}
            self.assertEqual(states["0123ABCDEF"], "no permissions")
            store = pb.Store(Path(td) / "b")
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                prov = pb.ProviderBackup(pb.Adb(SER), store, "r1", "2026-12-05")
                prov.device()
                fb = pb.FileBackup(pb.Adb(SER), store, "r1")
                res = fb.run("organicmaps", "/sdcard/Android/data/app.organicmaps/files", None, [])
                ok = fb.run("voicerecorder", "/sdcard/Android/data/com.dimowner.audiorecorder/files", None, [])
            self.assertTrue(res["unreadable"])
            self.assertIn("not readable on this phone", buf.getvalue())
            self.assertNotIn("unreadable", ok)
            sh = [" ".join(c[3:]) for c in fa.calls() if c[2:3] == ["exec-out"]]
            self.assertIn("pm list packages -f -U -i --show-versioncode --user 0", sh)
            self.assertIn("pm list packages -3 --user 0", sh)
            dj = json.loads(next((Path(td) / "b" / "exports").glob("device-*.json")).read_text())
            self.assertEqual(dj["apps"][0]["package"], "com.whatsapp")


if __name__ == "__main__":
    unittest.main()
