"""Auto-import on plug-in and the file-transfer help, without GTK: the per-device rules (automations.json), once per
connection, never delete-after, Preview copies nothing, the background-service lock, the MTP error patterns and the
slow-transfer check, and the cheap "new since the last import" count."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import SCRATCH  # noqa: E402,F401  (puts tools/ on sys.path)

from gadgetry.library import autoimport, media
from gadgetry.automation import automations  # noqa: E402
from gadgetry.common import Ctx  # noqa: E402
from gadgetry.ui import mtphelp  # noqa: E402

CARD = {"drive": "/org/freedesktop/UDisks2/drives/Reader_1", "serial": "READER-0001", "device": "/dev/sdb",
        "volumes": [{"uuid": "4A3F-1B2C", "mounts": ["/media/x/EOS"]}]}
CAM = SimpleNamespace(id="04a9:32b4:ABC123", serial="ABC123", kind="camera")
GOPRO = {"address": "172.25.190.51", "serial": "C3501324500001", "model": "HERO12 Black"}
SETTINGS = {"library": "/tmp/Library", "layout": "{year}/{month}", "kinds": ["photo", "video"], "proxies": False}


class Isolated(unittest.TestCase):
    def setUp(self):
        Path(SCRATCH).mkdir(parents=True, exist_ok=True)
        self.tmp = Path(tempfile.mkdtemp(prefix="pk-auto-", dir=SCRATCH))
        self.env = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.tmp / "cfg"),
                                                "GADGETRY_HOME": str(self.tmp / "home")})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)


class AutomationsFileTest(Isolated):
    def test_identity_per_device(self):
        self.assertEqual(automations.device_id("card", CARD), "4A3F-1B2C")         # the card, not the reader
        self.assertEqual(automations.device_id("card", {**CARD, "volumes": []}), "READER-0001")
        self.assertEqual(automations.device_id("camera", CAM), "04a9:32b4:ABC123")
        self.assertEqual(automations.device_id("gopro", GOPRO), "C3501324500001")
        self.assertEqual(autoimport.identity("card", CARD), "card:4A3F-1B2C")
        self.assertEqual(autoimport.identity("phone", "R5CT"), "")                 # phones: the service's business
        self.assertEqual(autoimport.identity("card", None), "")

    def test_switch_writes_one_import_rule_and_off_keeps_it(self):
        self.assertIsNone(automations.rule_for("card", "4A3F-1B2C"))
        self.assertEqual(automations.set_simple_import("card", "4A3F-1B2C", "EOS", SETTINGS, False), {})
        self.assertFalse(automations.path().exists())                              # off with no rule: nothing written
        r = automations.set_simple_import("card", "4A3F-1B2C", "EOS", {**SETTINGS, "delete_after": True}, True)
        data = json.loads(automations.path().read_text())
        self.assertEqual(data["version"], 1)
        self.assertEqual(data["rules"][0]["id"], r["id"])
        self.assertEqual(r["match"], {"kind": "card", "id": "4A3F-1B2C", "connection": "any"})
        self.assertEqual(r["created_by"], "gui")
        self.assertEqual(r["tasks"], [{"do": "import", "dest": "/tmp/Library", "layout": "{year}/{month}",
                                       "kinds": ["photo", "video"], "verify": True, "delete_after": False,
                                       "merge_chapters": False, "gpx": False}])          # GoPro extras: off
        automations.set_simple_import("card", "4A3F-1B2C", "EOS", None, False)
        rule = automations.rule_for("card", "4A3F-1B2C")
        self.assertFalse(rule["enabled"])                                           # off: kept, not deleted
        self.assertEqual(rule["tasks"][0]["dest"], "/tmp/Library")
        self.assertEqual(autoimport.simple_rules(automations.load()), {})

    def test_unknown_keys_and_other_rules_survive_and_bigger_rules_are_left_alone(self):
        other = {"id": "x", "name": "Phone", "enabled": True, "match": {"kind": "phone", "id": "R5CT", "connection": "adb"},
                 "tasks": [{"do": "backup"}], "created_by": "user", "colour": "red"}
        big = {"id": "y", "name": "GoPro", "enabled": True, "match": {"kind": "gopro", "id": GOPRO["serial"]},
               "tasks": [{"do": "import", "dest": "/a"}, {"do": "gpx"}]}
        automations.save({"version": 1, "rules": [other, big], "indicator": {"x": 1}, "future": [1, 2]})
        automations.set_simple_import("camera", CAM.id, "Canon", SETTINGS, True)
        r = automations.set_simple_import("gopro", GOPRO["serial"], "GoPro", SETTINGS, False)
        self.assertEqual(r, big)                                                    # more than one import: untouched
        data = automations.load()
        self.assertEqual((data["indicator"], data["future"]), ({"x": 1}, [1, 2]))
        self.assertEqual(data["rules"][0], other)
        self.assertEqual(data["rules"][1], big)
        self.assertEqual(set(autoimport.simple_rules(data)), {f"camera:{CAM.id}"})  # the GUI runs only simple rules
        self.assertEqual(list(self.tmp.joinpath("cfg", "gadgetry").glob("*.tmp")), [])   # atomic: no temp left

    def test_daemon_lock(self):
        self.assertFalse(automations.daemon_running())
        lock = automations.lock_path()
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.touch()
        self.assertFalse(automations.daemon_running())                              # file there, nobody holds it
        import fcntl
        with open(lock, "a+") as f:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)                           # what the service does
            self.assertTrue(automations.daemon_running())
        self.assertFalse(automations.daemon_running())


class RulesTest(unittest.TestCase):
    def test_opt_in_per_device_and_once_per_connection(self):
        t = autoimport.Tracker()
        on = {"card:A"}
        self.assertEqual(t.due({"card:A", "card:B"}, {"card:A", "card:B"}, on), ["card:A"])   # B didn't opt in
        self.assertEqual(t.due({"card:A", "card:B"}, {"card:A", "card:B"}, on), [])           # a rescan: no repeat
        self.assertEqual(t.due({"card:A"}, set(), on), [])                                     # unmounted, still in
        self.assertEqual(t.due({"card:A"}, {"card:A"}, on), [])                                # remounted: no repeat
        self.assertEqual(t.due(set(), set(), on), [])                                          # removed...
        self.assertEqual(t.due({"card:A"}, {"card:A"}, on), ["card:A"])                        # ...and back: again

    def test_waits_until_ready_and_switch_on_counts_for_next_time(self):
        t = autoimport.Tracker()
        self.assertEqual(t.due({"card:A"}, set(), {"card:A"}), [])            # not mounted yet
        self.assertEqual(t.due({"card:A"}, {"card:A"}, {"card:A"}), ["card:A"])
        t2 = autoimport.Tracker()
        t2.mark_done("camera:C")                                                 # switched on while connected
        self.assertEqual(t2.due({"camera:C"}, {"camera:C"}, {"camera:C"}), [])
        self.assertEqual(t2.due(set(), set(), {"camera:C"}), [])
        self.assertEqual(t2.due({"camera:C"}, {"camera:C"}, {"camera:C"}), ["camera:C"])

    def test_background_service_runs_it_instead(self):
        t = autoimport.Tracker()
        self.assertEqual(t.due({"gopro:G"}, {"gopro:G"}, {"gopro:G"}, daemon=True), [])
        self.assertEqual(t.due({"gopro:G"}, {"gopro:G"}, {"gopro:G"}), [])      # same connection: still handled
        self.assertFalse(autoimport.should_auto_import("gopro:G", {"gopro:G"}, set(), daemon=True))
        self.assertTrue(autoimport.should_auto_import("gopro:G", {"gopro:G"}, set()))
        self.assertFalse(autoimport.should_auto_import("gopro:G", set(), set()))
        self.assertFalse(autoimport.should_auto_import("card:A", {"card:A"}, set(), ready=False))

    def test_never_delete_after(self):
        task = {"do": "import", "dest": "/lib", "layout": "{year}", "kinds": ["photo"], "delete_after": True,
                "verify": False}
        o = autoimport.job_options(task, {"library": "/default", "layout": "x", "kinds": None, "delete_after": True})
        self.assertEqual((o["library"], o["layout"], o["kinds"]), ("/lib", "{year}", ["photo"]))
        self.assertEqual((o["delete_after"], o["verify"], o["since"], o["clock_offset"]), (False, True, None, 0))
        everything = autoimport.job_options({"do": "import", "kinds": automations.MEDIA_KINDS}, {"library": "/d"})
        self.assertEqual((everything["library"], everything["kinds"]), ("/d", None))

    def test_gopro_extras_carry_over(self):
        t = automations.import_task({**SETTINGS, "merge_chapters": True, "gpx": True})
        self.assertEqual((t["merge_chapters"], t["gpx"]), (True, True))
        o = autoimport.job_options(t, {"library": "/d"})
        self.assertEqual((o["merge_chapters"], o["gpx"], o["delete_after"]), (True, True, False))
        o = autoimport.job_options({"do": "import", "dest": "/x"}, {"merge_chapters": True})
        self.assertEqual((o["merge_chapters"], o["gpx"]), (False, False))      # a task without them: off

    def test_preview_copies_nothing(self):
        """An automatic import in Preview is the same import engine in a dry run: a list, no copies."""
        base = Path(tempfile.mkdtemp(prefix="pk-auto-dry-", dir=SCRATCH))
        try:
            card = base / "card" / "DCIM" / "100CANON"
            card.mkdir(parents=True)
            (card / "IMG_0001.JPG").write_bytes(os.urandom(500))
            from gadgetry.devices import storage
            src = storage.StorageSource(base / "card", id="4A3F-1B2C", label="EOS")
            o = autoimport.job_options({"do": "import", "dest": str(base / "lib")}, {"layout": media.DEFAULT_LAYOUT})
            plan = media.plan_import(src, o["library"], layout=o["layout"], kinds=o["kinds"])
            res = media.run_import(plan, Ctx(log=lambda m: None, dry_run=True), verify=o["verify"],
                                   delete_after=o["delete_after"])
            self.assertEqual((len(res["would_copy"]), res["would_delete"]), (1, []))
            self.assertFalse((base / "lib").exists())
            self.assertTrue((card / "IMG_0001.JPG").exists())
            # "new since the last import": 1 before, 0 after a real import, and nothing hashed or copied to count
            self.assertEqual(media.count_new(src.list_media(), src.id, base / "lib")["new"], 1)
            media.run_import(plan, Ctx(log=lambda m: None))
            c = media.count_new(src.list_media(), src.id, base / "lib")
            self.assertEqual((c["new"], c["imported"], c["new_bytes"]), (0, 1, 0))
        finally:
            import shutil
            shutil.rmtree(base, ignore_errors=True)


class MtpHelpTest(unittest.TestCase):
    def test_error_patterns(self):
        cases = {
            "Couldn't open Galaxy S23: Unable to open MTP device '[usb:001,007]'": "open",
            "libmtp error: LIBMTP_ERROR_CONNECTING": "open",
            "LIBMTP_ERROR_GENERAL": "open",
            "Error initializing camera: -53: Could not claim the USB device": "busy",
            "Device or resource busy": "busy",
            "g-io-error-quark: device busy (26)": "busy",
            "Couldn't copy IMG_1.JPG: got 0 of 2048 bytes (the camera stopped sending?)": "empty",
            "0-byte read from the device": "empty",
            "No space left on device": None,
            "Permission denied": None,
            "": None,
            None: None,
        }
        for text, want in cases.items():
            self.assertEqual(mtphelp.mtp_trouble(text), want, text)
        self.assertEqual(mtphelp.mtp_trouble(RuntimeError("unable to open mtp device")), "open")

    def test_slow_is_sustained_under_3_mb_per_s_for_30_s(self):
        w = mtphelp.SpeedWatch()
        for t in range(0, 29):
            w.add(float(t), t * 1_000_000)                    # 1 MB/s, but not 30 s yet
        self.assertFalse(w.slow())
        w.add(31.0, 31_000_000)
        self.assertTrue(w.slow())
        fast = mtphelp.SpeedWatch()
        for t in range(0, 40):
            fast.add(float(t), t * 20_000_000)                # 20 MB/s
        self.assertFalse(fast.slow())
        burst = mtphelp.SpeedWatch()                          # fast for a while, then stalled: the recent window counts
        for t in range(0, 20):
            burst.add(float(t), t * 20_000_000)
        for t in range(20, 60):
            burst.add(float(t), 380_000_000 + (t - 20) * 100_000)
        self.assertTrue(burst.slow())
        burst.add(61.0, 0)                                    # a new run starts over
        self.assertFalse(burst.slow())

    def test_wording(self):
        h, lines = mtphelp.help_lines("phone", "open", "Galaxy S23")
        text = " ".join(lines)
        self.assertIn("didn't open", h)
        self.assertIn("adb", text)
        self.assertIn("Galaxy S23", text)
        self.assertIn("Files page", text)
        self.assertIn("File transfer", text)
        self.assertIn("Shotwell", text)
        h, lines = mtphelp.help_lines("camera", "slow")
        text = " ".join(lines)
        self.assertIn("slowly", h)
        self.assertIn("card reader", text)
        self.assertNotIn("Unlock the phone", text)
        self.assertIn("gvfs-gphoto2-volume-monitor", text)
        self.assertIn("Turn on USB debugging", " ".join(mtphelp.help_lines("mtp", "busy")[1]))


if __name__ == "__main__":
    unittest.main()
