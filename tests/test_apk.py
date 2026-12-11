"""AXML parser on synthetic manifests; APK library scan / compare / install with exact adb commands."""
import tempfile
import unittest
from pathlib import Path

from axml_build import build_manifest, write_apk, write_apks
from harness import SCRATCH, FakeAdb, device_rules

from gadgetry.android import apklib, apps, axml
from gadgetry.android.adbx import Device
from gadgetry.common import Ctx
from gadgetry.undo import UndoLog, undo_records


class AxmlTest(unittest.TestCase):
    def test_utf16(self):
        i = axml.manifest_info(build_manifest("org.example.app", 1234, "1.2.3", label="Example"))
        self.assertEqual(i["package"], "org.example.app")
        self.assertEqual(i["version_code"], 1234)
        self.assertEqual(i["version_name"], "1.2.3")
        self.assertEqual(i["min_sdk"], 21)
        self.assertEqual(i["target_sdk"], 34)
        self.assertEqual(i["label"], "Example")
        self.assertIsNone(i["split"])

    def test_utf8_split_major_and_obfuscated(self):
        i = axml.manifest_info(build_manifest("org.example.app", 7, "x", split="config.arm64_v8a", utf8=True))
        self.assertEqual(i["split"], "config.arm64_v8a")
        i = axml.manifest_info(build_manifest("org.example.big", 5, major=2))
        self.assertEqual(i["version_code"], (2 << 32) | 5)
        i = axml.manifest_info(build_manifest("org.example.obf", 99, "9.9", obfuscate=True))
        self.assertEqual((i["package"], i["version_code"], i["version_name"]), ("org.example.obf", 99, "9.9"))

    def test_package_name_that_could_reach_a_shell_is_refused(self):
        for bad in ("org.example;reboot", "org.example app", "$(id)", "-x"):
            with self.assertRaises(axml.AxmlError):
                axml.manifest_info(build_manifest(bad, 1))

    def test_garbage(self):
        for junk in (b"", b"PK\x03\x04", b"\x03\x00\x08\x00\xff\xff\xff\x7f" + b"\x00" * 30):
            with self.assertRaises(axml.AxmlError):
                axml.manifest_info(junk)


class ApkLibTest(unittest.TestCase):
    def make_lib(self, root: Path):
        lib = root / "apks"
        lib.mkdir()
        write_apk(lib / "notes-7.apk", "org.example.notes", 7, version_name="0.7")          # update (phone has 5)
        write_apk(lib / "notes-6.apk", "org.example.notes", 6)                              # superseded
        write_apk(lib / "whatsapp-old.apk", "com.whatsapp", 1)                              # phone is newer
        write_apk(lib / "sig.apk", "org.example.sig", 2)                                    # signature mismatch
        write_apks(lib / "newapp.apks", "org.example.new", 3,
                   ["config.arm64_v8a", "config.x86_64", "config.xxhdpi", "config.mdpi", "config.en", "config.de"])
        write_apks(lib / "game.xapk", "org.example.game", 10, ["config.arm64_v8a"], xapk=True, obb=True)
        sp = lib / "splitapp"
        sp.mkdir()
        write_apk(sp / "base.apk", "org.example.split", 4)
        write_apk(sp / "split_config.arm64_v8a.apk", "org.example.split", 4, split="config.arm64_v8a")
        write_apk(sp / "split_config.armeabi_v7a.apk", "org.example.split", 4, split="config.armeabi_v7a")
        (lib / "broken.apk").write_bytes(b"not a zip")
        return lib

    def test_scan_compare_install(self):
        with FakeAdb() as fa, tempfile.TemporaryDirectory(dir=SCRATCH) as td:
            lib = self.make_lib(Path(td))
            sc = apklib.scan(lib)
            kinds = {e["package"]: e["kind"] for e in sc["entries"]}
            self.assertEqual(kinds["org.example.new"], "apks")
            self.assertEqual(kinds["org.example.game"], "xapk")
            self.assertEqual(kinds["org.example.split"], "split-folder")
            self.assertEqual([Path(e["path"]).name for e in sc["errors"]], ["broken.apk"])

            d = Device("R5CT00FAKE", Ctx(log=lambda m: None))
            st = {(r["package"], r["version_code"]): r["status"] for r in apklib.compare(d, sc)}
            self.assertEqual(st[("org.example.notes", 7)], "update")
            self.assertEqual(st[("org.example.notes", 6)], "superseded")
            self.assertEqual(st[("com.whatsapp", 1)], "newer-on-phone")
            self.assertEqual(st[("org.example.new", 3)], "missing")
            self.assertEqual(st[("org.example.sig", 2)], "update")

            dry = Device("R5CT00FAKE", Ctx(log=lambda m: None, dry_run=True))
            apklib.install_all(dry, dry.ctx, str(lib))
            self.assertEqual(fa.mutating(), [])

            res = apklib.install_all(d, d.ctx, str(lib))
            m = fa.mutating()
            by_pkg = {}
            for c in m:
                if c[0] in ("install", "install-multiple"):
                    self.assertEqual(c[1:4], ["-r", "--user", "0"])          # never -d (no downgrades)
                    names = [Path(x).name for x in c[4:]]
                    by_pkg[next(p for p in ("notes", "sig", "new", "game", "split") if any(p in n for n in names))] = (c[0], names)
            self.assertEqual(by_pkg["notes"], ("install", ["notes-7.apk"]))
            self.assertEqual(by_pkg["split"][0], "install-multiple")
            self.assertEqual(by_pkg["split"][1], ["base.apk", "split_config.arm64_v8a.apk"])   # best ABI only
            kind, names = by_pkg["new"]
            self.assertEqual(kind, "install-multiple")
            self.assertEqual(len(names), 5)                                  # base, arm64, xxhdpi, en, de
            self.assertTrue(any("arm64" in n for n in names) and any("xxhdpi" in n for n in names))
            self.assertFalse(any("x86" in n or n.endswith("-base-mdpi.apk") for n in names))
            self.assertFalse(any(c[0].startswith("install") and any("whatsapp" in x for x in c) for c in m))
            # xapk OBB pushed after a successful install
            self.assertIn(["shell", "mkdir -p /sdcard/Android/obb/org.example.game"], m)
            self.assertTrue(any(c[0] == "push" and c[2].endswith("/main.10.org.example.game.obb") for c in m))
            # signature mismatch reported cleanly
            sig = next(r for r in res["results"] if r["package"] == "org.example.sig")
            self.assertFalse(sig["ok"])
            self.assertIn("INSTALL_FAILED_UPDATE_INCOMPATIBLE: signature mismatch", sig["error"])
            self.assertIn({"package": "com.whatsapp", "reason": "downgrade"}, res["skipped"])
            # undo: fresh installs are reversible (uninstall), updates are not
            recs = {r["target"]: r for r in UndoLog("R5CT00FAKE").entries()}
            self.assertEqual(recs["org.example.new"]["undo"], [{"op": "shell", "cmd": "pm uninstall --user 0 org.example.new"}])
            self.assertFalse(recs["org.example.notes"]["reversible"])
            # extracted split files are cleaned up
            self.assertEqual(list((fa.home / "tmp").glob("gadgetry-apk-*")), [])

    DEPRECATED = ("Performing Streamed Install\nadb: failed to install old.apk: Failure "
                  "[INSTALL_FAILED_DEPRECATED_SDK_VERSION: App package must target at least SDK version 23, but "
                  "found 22]\n")

    def test_low_target_sdk_retry_via_pm(self):
        rules = [[r"^install -r --user 0 .*old", {"out": self.DEPRECATED, "rc": 1}],
                 [r"^sh pm install -r --bypass-low-target-sdk-block --user 0 /data/local/tmp/gadgetry-\S+-0\.apk$",
                  {"out": "Success\n"}],
                 [r"^sh rm -f /data/local/tmp/gadgetry-", {"out": ""}]]
        with FakeAdb(extra_rules=rules) as fa, tempfile.TemporaryDirectory(dir=SCRATCH) as td:
            lib = Path(td) / "lib"
            lib.mkdir()
            write_apk(lib / "old.apk", "org.example.old", 3)
            d = Device("R5CT00FAKE", Ctx(log=lambda m: None))
            res = apklib.install_all(d, d.ctx, str(lib))
            [r] = res["results"]
            self.assertTrue(r["ok"], r)
            self.assertIn("bypass-low-target-sdk-block", r["note"])
            m = fa.mutating()
            self.assertEqual(m[0][:4], ["install", "-r", "--user", "0"])
            self.assertEqual(m[1][0], "push")
            remote = m[1][2]
            self.assertTrue(remote.startswith("/data/local/tmp/gadgetry-") and remote.endswith("-0.apk"))
            self.assertEqual(m[2], ["shell", f"pm install -r --bypass-low-target-sdk-block --user 0 {remote}"])
            self.assertEqual(m[3], ["shell", f"rm -f {remote}"])
            self.assertEqual(UndoLog("R5CT00FAKE").entries()[0]["undo"],
                             [{"op": "shell", "cmd": "pm uninstall --user 0 org.example.old"}])
        with FakeAdb(extra_rules=device_rules(sdk=33) + rules) as fa, tempfile.TemporaryDirectory(dir=SCRATCH) as td:
            lib = Path(td) / "lib"
            lib.mkdir()
            write_apk(lib / "old.apk", "org.example.old", 3)
            d = Device("R5CT00FAKE", Ctx(log=lambda m: None))
            [r] = apklib.install_all(d, d.ctx, str(lib))["results"]
            self.assertFalse(r["ok"])
            self.assertIn("INSTALL_FAILED_DEPRECATED_SDK_VERSION: the app targets a very old Android", r["error"])
            self.assertEqual(len(fa.mutating()), 1)                  # no retry below Android 14

    def test_undo_reinstall_uses_the_same_low_target_path(self):
        rules = [[r"^sh cmd package install-existing --user 0 com\.whatsapp$", {"out": "Failure\n", "rc": 1}],
                 [r"^install-multiple -r --user 0 ", {"out": self.DEPRECATED, "rc": 1}],
                 [r"^sh pm install -r --bypass-low-target-sdk-block --user 0 /data/local/tmp/\S+-0\.apk "
                  r"/data/local/tmp/\S+-1\.apk$", {"out": "Success\n"}],
                 [r"^sh rm -f /data/local/tmp/gadgetry-", {"out": ""}]]
        with FakeAdb(extra_rules=rules) as fa:
            d = Device("R5CT00FAKE", Ctx(log=lambda m: None))
            apps.run_action(d, d.ctx, "uninstall", ["com.whatsapp"], {})
            rec = UndoLog("R5CT00FAKE").entries()[0]
            fa.reset()
            self.assertEqual(undo_records(d, UndoLog("R5CT00FAKE"), [rec["id"]], d.ctx)["undone"], 1)
            m = fa.mutating()
            self.assertEqual([c[0] for c in m], ["shell", "install-multiple", "push", "push", "shell", "shell"])
            self.assertTrue(m[4][1].startswith("pm install -r --bypass-low-target-sdk-block --user 0 "))

    def test_install_via_usb_blocked_once_then_skipped(self):
        restricted = "Performing Streamed Install\nadb: failed to install: Failure [INSTALL_FAILED_USER_RESTRICTED: Install canceled by user]\n"
        rules = device_rules(skin="hyperos") + [[r"^install(-multiple)? -r --user 0 ", {"out": restricted, "rc": 1}]]
        with FakeAdb(extra_rules=rules) as fa, tempfile.TemporaryDirectory(dir=SCRATCH) as td:
            lib = Path(td) / "lib"
            lib.mkdir()
            write_apk(lib / "a.apk", "org.example.aaa", 1)
            write_apk(lib / "b.apk", "org.example.bbb", 1)
            d = Device("R5CT00FAKE", Ctx(log=lambda m: None))
            res = apklib.install_all(d, d.ctx, str(lib))
            self.assertEqual(len(fa.mutating()), 1)
            [r] = res["results"]
            self.assertIn('"Install via USB"', r["error"])
            self.assertIn("Mi account", r["why"])
            self.assertEqual(res["skipped"], [{"package": "org.example.bbb", "reason": r["why"]}])

    def test_installed_app_with_unknown_version_is_not_undone_by_uninstalling(self):
        # pm on Android 8 and older prints no versionCode: device_version is None for an installed app, and an
        # "undo = uninstall" record would delete the user's app and data
        with FakeAdb(), tempfile.TemporaryDirectory(dir=SCRATCH) as td:
            write_apk(Path(td) / "wa.apk", "com.whatsapp", 999999)
            e = apklib.scan(td)["entries"][0]
            d = Device("R5CT00FAKE", Ctx(log=lambda m: None))
            log = UndoLog("R5CT00FAKE")
            apklib.install_entry(d, d.ctx, {**e, "status": "unknown"}, device_version=None, batch="b", log=log)
            apklib.install_entry(d, d.ctx, {**e, "status": "missing"}, device_version=None, batch="b", log=log)
            recs = log.entries()
            self.assertTrue(recs[0]["reversible"])                       # really new: uninstall undoes it
            self.assertFalse(recs[1]["reversible"])
            self.assertIsNone(recs[1]["undo"])

    def test_choose_splits(self):
        apks = [{"split": None, "n": "base"}, {"split": "config.armeabi_v7a"}, {"split": "config.arm64_v8a"},
                {"split": "config.hdpi"}, {"split": "config.xxxhdpi"}, {"split": "config.fr"}, {"split": "feature1"}]
        got = [a["split"] for a in apklib.choose_splits(apks, ["arm64-v8a", "armeabi-v7a"], 560)]
        self.assertEqual(got, [None, "feature1", "config.arm64_v8a", "config.xxxhdpi", "config.fr"])


if __name__ == "__main__":
    unittest.main()
