"""The CLI and the phone_backup.py wrapper."""
import json
import os
import subprocess
import sys
import unittest

from harness import PKG, FakeAdb

from gadgetry.android import backup
from gadgetry.common import BadInput, Ctx


class CliTest(unittest.TestCase):
    def run_cli(self, *args):
        env = dict(os.environ)
        p = subprocess.run([sys.executable, str(PKG), *args], capture_output=True, text=True,
                           env=env, timeout=120)
        return p.returncode, p.stdout + p.stderr

    def test_cli_dry_run_and_real(self):
        with FakeAdb() as fa:
            rc, out = self.run_cli("-n", "app", "disable", "com.samsung.android.game.gos")
            self.assertEqual(rc, 0, out)
            self.assertIn("[dry-run] adb -s R5CT00FAKE shell pm disable-user --user 0 com.samsung.android.game.gos", out)
            self.assertEqual(fa.mutating(), [])
            rc, out = self.run_cli("app", "disable", "com.samsung.android.game.gos")      # no tty, no --yes
            self.assertNotEqual(rc, 0)
            self.assertEqual(fa.mutating(), [])
            rc, out = self.run_cli("-y", "app", "disable", "com.samsung.android.game.gos")
            self.assertEqual(rc, 0, out)
            self.assertEqual(fa.shell_cmds(), ["pm disable-user --user 0 com.samsung.android.game.gos"])
            rc, out = self.run_cli("undo", "list")
            self.assertIn("disable", out)
            rc, out = self.run_cli("-y", "undo", "--all-removed")
            self.assertEqual(fa.shell_cmds()[-1], "pm enable --user 0 com.samsung.android.game.gos")
            rc, out = self.run_cli("-n", "debloat", "preview", "samsung")
            self.assertIn("[x] safe     com.samsung.android.bixby.agent", out)
            rc, out = self.run_cli("--json", "info")
            self.assertEqual(json.loads(out)["battery"]["level"], 87)

    def test_cli_caps_and_device_states(self):
        noperm = ("List of devices attached\nR5CT00FAKE device usb:1-4 model:SM_S908U transport_id:3\n"
                  "0123ABCDEF no permissions (user in plugdev group; are your udev rules wrong?); see "
                  "[http://developer.android.com/tools/device.html] usb:1-1 transport_id:4\n")
        with FakeAdb(extra_rules=[[r"^devices -l$", {"out": noperm}]]) as fa:
            rc, out = self.run_cli("devices", "--kind", "phone")
            self.assertEqual(rc, 0, out)
            self.assertIn("0123ABCDEF               no permissions", out)
            self.assertIn('TAG+="uaccess"', out)
            rc, out = self.run_cli("--json", "caps")
            self.assertEqual(rc, 0, out)
            d = json.loads(out)
            self.assertEqual(d["phone"]["sdk"], 34)
            self.assertEqual(d["phone"]["restore_cmd"], "cmd package install-existing")
            self.assertEqual(d["host"]["version"], "28.0.2-debian")
            rc, out = self.run_cli("caps")
            self.assertIn("One UI", out)
            self.assertIn("not here: pair", out)
            self.assertEqual(fa.mutating(), [])

    def test_cli_many_devices_needs_serial(self):
        with FakeAdb(extra_rules=[[r"^devices -l$", {"out": "List of devices attached\nA1 device model:X\nB2 device model:Y\n"}]]):
            rc, out = self.run_cli("info")
            self.assertNotEqual(rc, 0)
            self.assertIn("pass -s SERIAL", out)


class BackupTest(unittest.TestCase):
    def test_build_args(self):
        a = backup.build_args("pull", "R5CT00FAKE", {"only": "messages, calls", "dcim": True, "no_lock": True})
        self.assertEqual(a[2:], [str(backup.SCRIPT), "--serial", "R5CT00FAKE", "pull", "--only", "messages,calls",
                                 "--with", "dcim", "--no-lock"])
        with self.assertRaises(BadInput):
            backup.build_args("pull", None, {"skip": "everything;rm"})

    def test_runs_phone_backup_against_fake_adb(self):
        with FakeAdb() as fa:
            lines = []
            res = backup.run(Ctx(log=lines.append), "devices", None, {})
            self.assertEqual(res["rc"], 0)
            self.assertTrue(any("R5CT00FAKE" in ln and "user=(new)" in ln for ln in lines), lines)
            lines.clear()
            # dry-run pull: phone_backup's own read-only `push --dry-run`, never a pull
            try:
                backup.run(Ctx(log=lines.append, dry_run=True), "pull", "R5CT00FAKE", {})
            except RuntimeError:
                pass                                          # "no backup for this phone" exits 1: fine here
            self.assertTrue(any("[dry-run] would run:" in ln and " pull" in ln for ln in lines))
            self.assertEqual(fa.mutating(), [])


if __name__ == "__main__":
    unittest.main()
