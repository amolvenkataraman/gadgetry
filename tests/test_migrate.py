"""The one-time move of the old phonekit folders, done on start-up only, never touching the real home in tests."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import harness  # noqa: F401  (puts the package on sys.path)

from gadgetry.common import home, migrate_legacy_dirs


class MigrateTest(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory(dir=harness.SCRATCH)
        self.root = Path(self.td.name)
        self.env = {"XDG_DATA_HOME": str(self.root / "data"), "XDG_CONFIG_HOME": str(self.root / "cfg"),
                    "HOME": str(self.root)}

    def tearDown(self):
        self.td.cleanup()

    def _old(self):
        (self.root / "data/phonekit/devices/X").mkdir(parents=True)
        (self.root / "data/phonekit/devices/X/undo.jsonl").write_text("{}\n")
        (self.root / "cfg/phonekit").mkdir(parents=True)
        (self.root / "cfg/phonekit/gui.json").write_text("{}")

    def test_moves_both_once(self):
        self._old()
        with mock.patch.dict(os.environ, self.env, clear=False):
            os.environ.pop("GADGETRY_HOME", None)
            self.assertEqual(home(), self.root / "data/gadgetry")       # looking up the folder has no side effect
            self.assertTrue((self.root / "data/phonekit").exists())
            self.assertEqual(len(migrate_legacy_dirs()), 2)
            self.assertEqual(migrate_legacy_dirs(), [])
        self.assertEqual((self.root / "data/gadgetry/devices/X/undo.jsonl").read_text(), "{}\n")
        self.assertTrue((self.root / "cfg/gadgetry/gui.json").exists())
        self.assertFalse((self.root / "data/phonekit").exists())

    def test_never_overwrites_and_skipped_in_tests(self):
        self._old()
        (self.root / "data/gadgetry").mkdir(parents=True)
        with mock.patch.dict(os.environ, self.env, clear=False):
            os.environ.pop("GADGETRY_HOME", None)
            self.assertEqual(migrate_legacy_dirs(), [f"{self.root}/cfg/phonekit -> {self.root}/cfg/gadgetry"])
        self.assertTrue((self.root / "data/phonekit/devices/X/undo.jsonl").exists())   # new data dir existed: kept
        with mock.patch.dict(os.environ, {**self.env, "GADGETRY_HOME": str(self.root / "h")}):
            self.assertEqual(migrate_legacy_dirs(), [])


if __name__ == "__main__":
    unittest.main()
