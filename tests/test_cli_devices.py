"""The CLI for cameras, GoPros, SD cards and imports, run in-process against the existing fakes: the fake UDisks bus
(test_storage), the fake volume monitor + temp DCIM tree (test_camera) and the fake Open GoPro server (test_gopro).
No real D-Bus, gvfs, network or home folder."""
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from harness import SCRATCH, FakeAdb
from test_camera import FakeMonitor, FakeVolume, put
from test_gopro import SERIAL, FakeGoPro
from test_storage import NVME, SD, FakeBus

from gadgetry.devices import camera, gopro, storage
from gadgetry import cli
from gadgetry.library import media
from gadgetry.undo import UndoLog

T0 = 1714559400.0                                   # 2024-05-01 10:30 local-ish


class CliCase(unittest.TestCase):
    def setUp(self):
        Path(SCRATCH).mkdir(parents=True, exist_ok=True)
        self.dir = Path(tempfile.mkdtemp(prefix="pk-clidev-", dir=SCRATCH))
        self.bus = FakeBus()
        self.patches = [mock.patch.dict(os.environ, {"GADGETRY_HOME": str(self.dir / "home")}),
                        mock.patch.object(storage, "_BUS", self.bus),
                        mock.patch.object(media, "EXIFTOOL", None), mock.patch.object(media, "FFPROBE", None),
                        mock.patch.object(gopro, "interfaces", lambda *a, **k: []),
                        mock.patch.object(cli, "_volume_monitor", lambda: self.monitor)]
        self.monitor = FakeMonitor()
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        shutil.rmtree(self.dir, ignore_errors=True)

    def cli(self, *args, tty=False, answer=None):
        """(exit code, stdout + stderr). stdin is never a terminal unless tty=True; `answer` feeds input()."""
        buf, self.stdout = io.StringIO(), io.StringIO()
        stdin = mock.Mock(isatty=lambda: tty)
        tee = mock.Mock(write=lambda s: (buf.write(s), self.stdout.write(s))[0], flush=lambda: None)
        with contextlib.redirect_stdout(tee), contextlib.redirect_stderr(buf), \
                mock.patch.object(sys, "stdin", stdin), \
                mock.patch("builtins.input", side_effect=(lambda *_a: answer) if answer is not None else EOFError):
            try:
                rc = cli.main(list(args))
            except SystemExit as e:
                rc = e.code if isinstance(e.code, int) else 1
                if not isinstance(e.code, int) and e.code:
                    buf.write(str(e.code))
        return rc, buf.getvalue()


class StorageCliTest(CliCase):
    def test_list_never_shows_system_disk(self):
        rc, txt = self.cli("storage", "list")
        self.assertEqual(rc, 0, txt)
        self.assertIn("/dev/sdb", txt)
        self.assertIn("EOS_DIGITAL", txt)
        self.assertIn("confirm token: 000000001536-0:1", txt)
        self.assertNotIn("nvme", txt.lower())
        self.assertNotIn("FAKE0SYS0001", txt)
        rc, txt = self.cli("storage", "list", "--json")             # --json after the command works too
        drives = json.loads(self.stdout.getvalue())
        self.assertEqual(len(drives), 3)
        self.assertNotIn(NVME, [d["drive"] for d in drives])
        rc, txt = self.cli("storage", "info", "/media/user/EOS_DIGITAL")   # a mount point as TARGET
        self.assertEqual(rc, 0, txt)
        self.assertIn("000000001536-0:1", txt)
        self.assertEqual(self.bus.mutating(), [])

    def test_format_needs_token_and_dry_run_sends_nothing(self):
        n = [i for i, d in enumerate(storage.list_removable(self.bus), 1) if d["drive"] == SD][0]
        rc, txt = self.cli("-y", "storage", "format", str(n))                       # no token
        self.assertEqual(rc, 2, txt)
        self.assertIn("--confirm 000000001536-0:1", txt)
        rc, txt = self.cli("-y", "storage", "format", str(n), "--confirm", "WRONG")
        self.assertEqual(rc, 2, txt)
        rc, txt = self.cli("storage", "format", str(n), "--confirm", "000000001536-0:1")   # right token, no tty/--yes
        self.assertNotEqual(rc, 0, txt)
        self.assertEqual(self.bus.mutating(), [])
        rc, txt = self.cli("-n", "storage", "format", str(n), "--label", "cam")
        self.assertEqual(rc, 0, txt)
        self.assertIn("[dry-run] would format", txt)
        self.assertIn("CreatePartitionAndFormat", txt)
        self.assertEqual(self.bus.mutating(), [])                                     # only CanFormat queries
        rc, txt = self.cli("-y", "storage", "format", "/dev/nvme0n1", "--confirm", "FAKE0SYS0001")
        self.assertEqual(rc, 2)
        self.assertIn("refusing", txt)
        rc, txt = self.cli("-y", "storage", "format", "/dev/sdb", "--confirm", "000000001536-0:1")
        self.assertEqual(rc, 0, txt)
        self.assertIn("CreatePartitionAndFormat", [c[2] for c in self.bus.mutating()])
        rc, txt = self.cli("undo", "list", "storage")
        self.assertIn("format", txt)
        self.assertIn("final", txt)

    def test_captest_opt_in(self):
        card = self.dir / "card"
        card.mkdir()
        (card / "keep.jpg").write_bytes(b"photo")
        rc, txt = self.cli("storage", "captest", str(card), "--limit", "256K")
        self.assertNotEqual(rc, 0)
        self.assertIn(storage.CAPACITY_WARNING[:40], txt)
        self.assertIn("refusing without --yes", txt)
        rc, txt = self.cli("-y", "storage", "captest", str(card), "--limit", "256K")
        self.assertEqual(rc, 0, txt)
        self.assertIn("PASSED", txt)
        self.assertEqual(sorted(p.name for p in card.iterdir()), ["keep.jpg"])       # only its own files, removed
        self.assertEqual(cli.parse_size("2G"), 2 * 10 ** 9)
        self.assertEqual(cli.parse_size("4GiB"), 4 << 30)


class CameraCliTest(CliCase):
    def setUp(self):
        super().setUp()
        self.tree = self.dir / "cam"
        put(self.tree, "DCIM/100CANON/IMG_0001.JPG", b"J" * 100, T0)
        put(self.tree, "DCIM/100CANON/IMG_0001.CR3", b"R" * 300, T0)
        put(self.tree, "DCIM/100CANON/MVI_0002.MP4", b"V" * 50, T0)
        self.monitor = FakeMonitor([FakeVolume("gphoto2://Canon_Inc._Canon_EOS_R6/", "Canon EOS R6",
                                               mount_to=self.tree.as_uri() + "/")])

    def test_list_and_ls(self):
        rc, txt = self.cli("camera", "list")
        self.assertEqual(rc, 0, txt)
        self.assertIn("Canon_Inc._Canon_EOS_R6", txt)
        self.assertIn("camera", txt)
        rc, txt = self.cli("camera", "ls", "Canon_Inc._Canon_EOS_R6")
        self.assertEqual(rc, 0, txt)
        self.assertIn("DCIM/100CANON/IMG_0001.CR3", txt)
        self.assertIn("3 file(s)", txt)
        rc, txt = self.cli("camera", "ls", "nope")
        self.assertEqual(rc, 2)
        self.assertIn("USB mode", txt)

    def test_gphoto2_missing_is_explained(self):
        with mock.patch.object(camera, "gphoto2_bin", lambda: ""):
            rc, txt = self.cli("-y", "camera", "set-clock", "Canon_Inc._Canon_EOS_R6")
        self.assertEqual(rc, 2)
        self.assertIn("gphoto2 command isn't installed", txt)

    def test_import_from_camera(self):
        lib = self.dir / "lib"
        rc, txt = self.cli("import", "camera:Canon_Inc._Canon_EOS_R6", str(lib), "--kinds", "raw,photo")
        self.assertEqual(rc, 0, txt)
        self.assertIn("to copy: 2 file(s)", txt)
        self.assertEqual(sorted(p.name for p in lib.rglob("IMG_*")), ["IMG_0001.CR3", "IMG_0001.JPG"])


class GoProCliTest(CliCase):
    def test_state_ls_and_settings(self):
        with FakeGoPro() as f:
            rc, txt = self.cli("gopro", "state", f.addr)
            self.assertEqual(rc, 0, txt)
            self.assertIn("GoPro HERO12 Black", txt)
            self.assertIn("battery   87%", txt)
            self.assertIn(SERIAL, txt)
            rc, txt = self.cli("gopro", "ls", f.addr)
            self.assertEqual(rc, 0, txt)
            self.assertIn("100GOPRO/GX010001.MP4", txt)
            self.assertNotIn("evil", txt)
            rc, txt = self.cli("gopro", "settings", f.addr, "diff", "4k60-wide")
            self.assertEqual(rc, 0, txt)
            self.assertIn("change", txt)
            self.assertIn("Video Resolution: 5.3K -> 4K", txt)
            rc, txt = self.cli("-n", "gopro", "settings", f.addr, "apply", "4k60-wide")
            self.assertEqual(rc, 0, txt)
            self.assertIn("[dry-run] GET", txt)
            for p in f.paths():                                   # diff and dry run: only reads went out
                self.assertTrue(p.startswith(gopro.READ_ONLY) or "option=" not in p, p)
            self.assertNotIn("/gopro/camera/setting?setting=2&option=1", f.paths())
            rc, txt = self.cli("-y", "gopro", "settings", f.addr, "apply", "4k60-wide", "--only", "2")
            self.assertEqual(rc, 0, txt)
            self.assertEqual(f.settings[2], 1)
            self.assertEqual(f.settings[3], 8)                    # --only kept frame rate as it was
            rc, txt = self.cli("--json", "gopro", "undo", f.addr, "list")
            rid = json.loads(self.stdout.getvalue())[0]["id"]
            rc, txt = self.cli("undo", "list")                    # the general history shows the GoPro's key
            self.assertIn("gopro-" + SERIAL, txt)
            rc, txt = self.cli("undo", rid)                       # phone undo explains, needs no phone
            self.assertEqual(rc, 1)
            self.assertIn("gopro undo ADDR", txt)
            rc, txt = self.cli("-y", "gopro", "undo", f.addr, rid)
            self.assertEqual(rc, 0, txt)
            self.assertEqual(f.settings[2], 100)


class ImportCliTest(CliCase):
    def setUp(self):
        super().setUp()
        self.src = self.dir / "card"
        put(self.src, "DCIM/100CANON/IMG_0001.JPG", b"J" * 1000, T0)
        put(self.src, "DCIM/100CANON/IMG_0001.CR3", b"R" * 3000, T0)
        put(self.src, "DCIM/100CANON/MVI_0002.MP4", b"V" * 500, T0)
        self.lib = self.dir / "lib"

    def files(self):
        return sorted(p.name for p in self.lib.rglob("*") if p.is_file() and not p.name.startswith(".import"))

    def test_dry_run_then_real_then_rerun(self):
        rc, txt = self.cli("-n", "import", str(self.src), str(self.lib))
        self.assertEqual(rc, 0, txt)
        self.assertIn("to copy: 3 file(s)", txt)
        self.assertIn("[dry-run] would copy 3 file(s)", txt)
        self.assertFalse(self.lib.exists())
        rc, txt = self.cli("import", str(self.src), str(self.lib), "--layout", "{year}/{kind}")
        self.assertEqual(rc, 0, txt)
        self.assertEqual(self.files(), ["IMG_0001.CR3", "IMG_0001.JPG", "MVI_0002.MP4"])
        self.assertTrue((self.lib / "2024").is_dir())
        rc, txt = self.cli("import", str(self.src), str(self.lib))
        self.assertEqual(rc, 0, txt)
        self.assertIn("to copy: 0 file(s)", txt)
        self.assertIn("imported earlier: 3", txt)
        self.assertEqual(len(self.files()), 3)
        rc, txt = self.cli("--json", "import", str(self.src), str(self.lib))
        self.assertEqual(json.loads(self.stdout.getvalue())["result"]["skipped"], 3)

    def test_plain_folder_and_filters(self):
        folder = self.dir / "loose"
        put(folder, "trip/a.jpg", b"a" * 10, T0)
        put(folder, "trip/b.mov", b"b" * 20, T0)
        put(folder, "notes.txt", b"n", T0)
        rc, txt = self.cli("import", str(folder), str(self.lib), "--kinds", "video", "--offset", "+1h")
        self.assertEqual(rc, 0, txt)
        self.assertIn("no DCIM", txt)
        self.assertEqual(self.files(), ["b.mov"])
        rc, txt = self.cli("import", str(folder), str(self.lib), "--kinds", "pictures")
        self.assertEqual(rc, 2)
        self.assertIn("unknown kind", txt)
        rc, txt = self.cli("import", "phone:R5CT00FAKE", str(self.lib))
        self.assertEqual(rc, 2)
        self.assertIn("File transfer", txt)

    def test_delete_after_needs_confirmation(self):
        rc, txt = self.cli("import", str(self.src), str(self.lib), "--delete-after")          # no --yes
        self.assertEqual(rc, 2, txt)
        self.assertIn("can't be undone", txt)
        rc, txt = self.cli("-y", "import", str(self.src), str(self.lib), "--delete-after")    # --yes, no terminal
        self.assertEqual(rc, 2, txt)
        self.assertIn("--yes-delete", txt)
        rc, txt = self.cli("-y", "import", str(self.src), str(self.lib), "--delete-after", tty=True, answer="delete")
        self.assertNotEqual(rc, 0, txt)
        self.assertIn("aborted", txt)
        rc, txt = self.cli("import", str(self.src), str(self.lib), "--delete-after", "--yes-delete", "--no-verify")
        self.assertEqual(rc, 2)
        self.assertFalse(self.lib.exists())                                                  # nothing copied yet
        self.assertEqual(len(list(self.src.rglob("*.*"))), 3)                                # nothing deleted
        rc, txt = self.cli("-n", "import", str(self.src), str(self.lib), "--delete-after")
        self.assertEqual(rc, 0, txt)
        self.assertIn("would delete 3 from the device", txt)
        self.assertEqual(len(list(self.src.rglob("*.*"))), 3)
        rc, txt = self.cli("-y", "import", str(self.src), str(self.lib), "--delete-after", tty=True, answer="DELETE")
        self.assertEqual(rc, 0, txt)
        self.assertEqual(len(self.files()), 3)
        self.assertEqual(list(self.src.rglob("*.*")), [])                                    # verified, then deleted
        rc, txt = self.cli("undo", "list", "media")
        self.assertIn("delete-from-device", txt)


class DevicesCliTest(CliCase):
    def test_every_kind(self):
        tree = self.dir / "cam"
        put(tree, "DCIM/100CANON/IMG_0001.JPG")
        self.monitor = FakeMonitor([FakeVolume("gphoto2://Canon_Inc._Canon_EOS_R6/", "Canon EOS R6",
                                               mount_to=tree.as_uri() + "/")])
        with FakeAdb() as fa:
            rc, txt = self.cli("devices")
            self.assertEqual(rc, 0, txt)
            for s in ("Phones (adb):", "R5CT00FAKE", "Cameras", "Canon EOS R6", "GoPros", "gopro discover",
                      "SD cards and USB drives:", "/dev/sdb", "EOS_DIGITAL"):
                self.assertIn(s, txt)
            self.assertNotIn("nvme", txt.lower())
            rc, txt = self.cli("--json", "devices", "--kind", "storage,camera")
            d = json.loads(self.stdout.getvalue())
            self.assertEqual(set(d), {"cameras", "storage"})
            self.assertEqual(fa.mutating(), [])
        self.assertEqual(self.bus.mutating(), [])
        rc, txt = self.cli("devices", "--kind", "printer")
        self.assertEqual(rc, 2)


class PhoneCliErrorsTest(CliCase):
    """Phone commands: what a "y" at the prompt allows, --json results, plain errors instead of tracebacks."""

    def test_clear_data_confirmed_at_the_prompt_runs(self):
        with FakeAdb(extra_rules=[[r"^sh pm clear ", {"out": "Success\n"}]]) as fa:
            rc, txt = self.cli("app", "clear-data", "com.whatsapp", tty=True, answer="n")
            self.assertNotEqual(rc, 0)
            self.assertEqual(fa.mutating(), [])
            rc, txt = self.cli("app", "clear-data", "com.whatsapp", tty=True, answer="y")   # no --yes: typed "y"
            self.assertEqual(rc, 0, txt)
            self.assertIn("pm clear --user 0 com.whatsapp", fa.shell_cmds())

    def test_json_result_and_plain_errors(self):
        with FakeAdb(extra_rules=[[r"^sh screencap -p$", {"out": "not a png"}]]) as fa:
            rc, txt = self.cli("--json", "-n", "app", "disable", "com.samsung.android.game.gos")
            self.assertEqual(rc, 0, txt)
            self.assertIn("failed", json.loads(self.stdout.getvalue()))          # stdout is only the JSON
            rc, txt = self.cli("screenshot")                                    # RuntimeError from maint
            self.assertEqual(rc, 1, txt)
            self.assertIn("error: screencap did not return a PNG", txt)
            self.assertNotIn("Traceback", txt)
            rc, txt = self.cli("wireless", "tcpip", "abc")
            self.assertEqual(rc, 2, txt)
            self.assertIn("isn't a port number", txt)
            self.assertEqual(fa.mutating(), [])
        rc, txt = self.cli("gopro", "settings", "10.5.5.9", "apply", gopro.PRESETS[0]["id"], "--only", "2,fps")
        self.assertEqual(rc, 2, txt)
        self.assertIn("setting ids are numbers", txt)


if __name__ == "__main__":
    unittest.main()
