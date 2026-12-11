"""SD cards / USB drives: UDisks2 parsing and the hard guard against a fake GetManagedObjects payload, format and
image command construction, the capacity test on a temp dir, camera-card detection. No real D-Bus calls."""
import copy
import gzip
import hashlib
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from harness import FIX, SCRATCH

from gadgetry.devices import storage
from gadgetry.common import BadInput, Ctx

D = "/org/freedesktop/UDisks2/drives/"
B = "/org/freedesktop/UDisks2/block_devices/"
SD = D + "Generic_STORAGE_DEVICE_000000001536_0_1"
CF = D + "Generic_STORAGE_DEVICE_000000001536_0_0"
STICK = D + "SanDisk_Ultra_4C530001230101119174"
NVME = D + "Example_NVMe_SSD_512GB_FAKE0SYS0001"
HOME_SSD = D + "Samsung_Portable_SSD_T7_S5SXNG0R000000X"
QUERIES = ("CanFormat", "CanCheck")


def tmpdir(prefix):
    Path(SCRATCH).mkdir(parents=True, exist_ok=True)
    return tempfile.TemporaryDirectory(prefix=prefix, dir=SCRATCH)


class FakeBus:
    """Stands in for storage.UDisksBus: answers from the fixture, records every call."""

    def __init__(self, objs=None, holders=None, can=None, device_file=None):
        self.objs = objs or json.loads((FIX / "udisks_objects.json").read_text())
        self.holders = holders or (set(), set())
        self.can = can or {}
        self.device_file = device_file
        self.calls = []

    def objects(self):
        return copy.deepcopy(self.objs)

    def system_holders(self):
        return self.holders

    on_call = None                                        # (method, fn(objs)): change the drives when it runs

    def call(self, path, iface, method, args, reply=None, timeout_s=120):
        self.calls.append((path, iface.rsplit(".", 1)[-1], method, [v for _, v in args]))
        if self.on_call and self.on_call[0] == method:
            self.on_call[1](self.objs)
        if method in QUERIES:
            return (self.can.get(args[0][1], (True, "")),)
        return {"Mount": ("/media/user/X",), "Check": (True,), "CreatePartitionAndFormat": (B + "sdb1",)}.get(method, ())

    def open_fd(self, path, method, options):
        self.calls.append((path, "Block", method, [options]))
        if method == "OpenForBackup":
            return os.open(self.device_file, os.O_RDONLY)
        return os.open(self.device_file, os.O_WRONLY)

    def mutating(self):
        return [c for c in self.calls if c[2] not in QUERIES]


def ctx(dry=False, lines=None, cancel=None):
    return Ctx(log=(lines.append if lines is not None else (lambda m: None)), dry_run=dry, cancel=cancel)


class ListTest(unittest.TestCase):
    def test_lists_only_removable(self):
        ds = {d["drive"]: d for d in storage.list_removable(FakeBus())}
        self.assertEqual(set(ds), {SD, CF, STICK})                 # no NVMe system disk, no SSD holding /home
        sd = ds[SD]
        self.assertEqual((sd["bus"], sd["media"], sd["device"], sd["partition_table"]), ("usb", "flash_sd", "/dev/sdb", "dos"))
        self.assertEqual(sd["size"], 63864569856)
        self.assertEqual(sd["label"], "STORAGE DEVICE 64 GB SD card")
        self.assertEqual(sd["confirm_token"], "000000001536-0:1")
        (v,) = sd["volumes"]
        self.assertEqual((v["device"], v["fstype"], v["label"], v["uuid"], v["partition"]),
                         ("/dev/sdb1", "exfat", "EOS_DIGITAL", "1A2B-3C4D", 1))
        self.assertEqual(v["mounts"], ["/media/user/EOS_DIGITAL"])
        self.assertFalse(v["read_only"])
        self.assertFalse(ds[CF]["media_available"])
        self.assertEqual(ds[CF]["volumes"], [])
        self.assertEqual(ds[STICK]["label"], "SanDisk Ultra 15 GB USB stick")
        self.assertEqual(ds[STICK]["volumes"][0]["mounts"], [])

    def test_guard_via_proc_and_devnum(self):
        self.assertNotIn(STICK, [d["drive"] for d in storage.list_removable(FakeBus(holders=({"/dev/sdc1"}, set())))])
        self.assertNotIn(SD, [d["drive"] for d in storage.list_removable(FakeBus(holders=(set(), {2065})))])

    def test_swap_file_device_is_system(self):
        with tmpdir("pk-swap-") as td:
            sw = Path(td) / "swap file"
            sw.write_bytes(b"")
            text = {"/proc/self/mounts": "", "/proc/swaps": "Filename\tType\tSize\tUsed\tPriority\n"
                    + str(sw).replace(" ", "\\040") + "\tfile\t1024\t0\t-2\n"}
            with mock.patch.object(storage.Path, "read_text", lambda self, *a, **k: text[str(self)]), \
                    mock.patch.object(storage, "SYSTEM_MOUNTS", ()):           # only the swap file counts here
                nodes, nums = storage.UDisksBus.system_holders(None)
            self.assertIn(os.stat(sw).st_dev, nums)

    def test_emmc_system_disk_refused(self):
        objs = json.loads((FIX / "udisks_objects.json").read_text())
        for p, o in objs.items():                                   # the NVMe as if it were soldered eMMC on sdio
            if p == NVME:
                o["org.freedesktop.UDisks2.Drive"].update(ConnectionBus="sdio", Media="flash_mmc")
            for m in o.values():
                if isinstance(m, dict) and m.get("MountPoints") in (["/"], ["/boot/efi"]):
                    m["MountPoints"] = []                           # even without system mounts it stays refused
        objs[B + "dm_2d0"]["org.freedesktop.UDisks2.Block"]["IdType"] = ""
        del objs[B + "dm_2d0"]["org.freedesktop.UDisks2.Swapspace"]
        snap = storage.Snapshot(FakeBus(objs))
        self.assertIn("eMMC", snap.refusal(NVME))

    def test_every_mutating_call_refuses_system_disk(self):
        with tmpdir("pk-st-") as td:
            img = Path(td) / "x.img"
            img.write_bytes(b"\0" * 4096)
            for target in (NVME, B + "nvme0n1", "/dev/nvme0n1", B + "nvme0n1p2", "/dev/nvme0n1p1", "/dev/mapper/cryptswap",
                           HOME_SSD, "/dev/sdd1", "/dev/sdd"):
                for dry in (True, False):
                    fb = FakeBus()
                    c = ctx(dry)
                    for fn in (lambda: storage.mount(c, target, b=fb), lambda: storage.unmount(c, target, b=fb),
                               lambda: storage.eject(c, target, b=fb),
                               lambda: storage.check_filesystem(c, target, unmount_first=True, b=fb),
                               lambda: storage.format_card(c, target, confirm="FAKE0SYS0001", b=fb),
                               lambda: storage.format_card(c, target, partition_table=False, confirm="FAKE0SYS0001", b=fb),
                               lambda: storage.backup_image(c, target, Path(td) / "o.img", b=fb),
                               lambda: storage.restore_image(c, target, img, confirm="FAKE0SYS0001", b=fb)):
                        with self.assertRaises(BadInput, msg=target) as cm:
                            fn()
                        self.assertIn("refusing", str(cm.exception))
                    self.assertEqual(fb.calls, [], target)

    def test_unknown_target(self):
        with self.assertRaises(BadInput):
            storage.mount(ctx(), "/dev/sdz9", b=FakeBus())


class MountEjectTest(unittest.TestCase):
    def test_mount_unmount(self):
        fb = FakeBus()
        self.assertEqual(storage.mount(ctx(), "/dev/sdc1", b=fb), "/media/user/X")
        self.assertEqual(fb.calls[0][:3], (B + "sdc1", "Filesystem", "Mount"))
        self.assertEqual(storage.mount(ctx(), "/dev/sdb1", b=fb), "/media/user/EOS_DIGITAL")   # already mounted
        self.assertEqual(len(fb.calls), 1)
        self.assertEqual(storage.unmount(ctx(), SD, b=fb), 1)
        self.assertEqual(fb.calls[-1][:3], (B + "sdb1", "Filesystem", "Unmount"))
        fb2 = FakeBus()
        self.assertIsNone(storage.mount(ctx(True), STICK, b=fb2))
        self.assertEqual(storage.unmount(ctx(True), SD, b=fb2), 1)
        self.assertEqual(fb2.calls, [])

    def test_eject(self):
        fb = FakeBus()
        r = storage.eject(ctx(), SD, b=fb)                           # card: unmount + eject, reader stays powered
        self.assertEqual(r["steps"], ["Eject"])
        self.assertEqual([c[2] for c in fb.calls], ["Unmount", "Eject"])
        fb = FakeBus()
        self.assertEqual(storage.eject(ctx(), STICK, b=fb)["steps"], ["PowerOff"])
        self.assertEqual([c[2] for c in fb.calls], ["PowerOff"])
        fb = FakeBus()
        storage.eject(ctx(True), SD, power_off=True, b=fb)
        self.assertEqual(fb.calls, [])


class FormatTest(unittest.TestCase):
    def setUp(self):
        self.td = tmpdir("pk-st-home-")
        self.home = self.td.__enter__()
        self.env = mock.patch.dict(os.environ, {"GADGETRY_HOME": self.home})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.td.__exit__(None, None, None)

    def test_dry_run_sdxc_exfat(self):
        fb, lines = FakeBus(), []
        r = storage.format_card(ctx(True, lines), SD, label="Trip 2026", b=fb)
        self.assertEqual(fb.mutating(), [])
        self.assertEqual((r["fstype"], r["label"]), ("exfat", "Trip 2026"))
        self.assertEqual(r["steps"][0], f"Filesystem.Unmount {B}sdb1")
        self.assertIn("Block.Format('dos'", r["steps"][1])
        self.assertIn(f"CreatePartitionAndFormat({16 << 20}, {(63864569856 - (16 << 20)) >> 20 << 20}, '0x07', '', "
                      "{partition-type='primary'}, 'exfat', {label='Trip 2026'})", r["steps"][2])
        self.assertTrue(any("confirm token" in ln for ln in lines))

    def test_sdhc_fat32_and_in_place(self):
        fb = FakeBus()
        r = storage.format_card(ctx(True), STICK, label="photos", b=fb)
        self.assertEqual((r["fstype"], r["label"]), ("vfat", "PHOTOS"))
        self.assertIn(f"({4 << 20}, ", r["steps"][1])
        self.assertIn("'0x0c'", r["steps"][1])
        r = storage.format_card(ctx(True), "/dev/sdc1", partition_table=False, label="x", b=fb)
        self.assertEqual(r["steps"], [f"Block.Format('vfat', {{update-partition-type=True, label='X'}}) on {B}sdc1"])
        with self.assertRaises(BadInput):
            storage.format_card(ctx(True), STICK, label="TOO LONG LABEL", b=fb)
        with self.assertRaises(BadInput):
            storage.format_card(ctx(True), STICK, label="A:B", b=fb)
        with self.assertRaises(BadInput):
            storage.format_card(ctx(True), "/dev/sdc1", b=fb)           # new table needs the whole drive
        with self.assertRaises(BadInput):
            storage.format_card(ctx(True), CF, b=fb)                    # empty slot
        self.assertEqual(fb.mutating(), [])

    def test_live_needs_token_and_logs_final(self):
        fb = FakeBus()
        with self.assertRaises(BadInput):
            storage.format_card(ctx(), SD, label="CARD", confirm="wrong", b=fb)
        with self.assertRaises(BadInput):
            storage.format_card(ctx(), SD, label="CARD", b=fb)
        self.assertEqual(fb.mutating(), [])
        storage.format_card(ctx(), SD, label="CARD", confirm="000000001536-0:1", b=fb)
        self.assertEqual([c[2] for c in fb.mutating()], ["Unmount", "Format", "CreatePartitionAndFormat"])
        self.assertEqual(fb.mutating()[1][3][0], "dos")
        self.assertEqual(fb.mutating()[2][3][5:7], ["exfat", {"label": "CARD", "auth.no_user_interaction": False}])
        log = list(Path(self.home).glob("devices/*/undo.jsonl"))
        self.assertEqual(len(log), 1)
        rec = json.loads(log[0].read_text().splitlines()[0])
        self.assertEqual((rec["action"], rec["reversible"]), ("format", False))

    def test_card_swapped_during_unmount_is_not_formatted(self):
        def swap(objs):                                          # same reader, serial and /dev/sdb; another card
            objs[B + "sdb"]["org.freedesktop.UDisks2.Block"]["Size"] = 31914983424
        for change in (swap, lambda objs: objs[B + "sdb1"]["org.freedesktop.UDisks2.Block"].update(IdUUID="9999-0000")):
            fb = FakeBus()
            fb.on_call = ("Unmount", change)
            with self.assertRaises(BadInput) as cm:
                storage.format_card(ctx(), SD, label="CARD", confirm="000000001536-0:1", b=fb)
            self.assertIn("card in the reader changed", str(cm.exception))
            self.assertEqual([c[2] for c in fb.mutating()], ["Unmount"])     # nothing written
            self.assertEqual(list(Path(self.home).glob("devices/*/undo.jsonl")), [])

    def test_card_swapped_while_the_dialog_is_open_is_refused(self):
        tok = "000000001536-0:1"
        fb = FakeBus()
        pv = storage.format_card(ctx(True), SD, label="CARD", b=fb)         # what the confirm dialog showed
        self.assertEqual(pv["card_id"], storage.format_card(ctx(True), SD, label="CARD", b=fb)["card_id"])
        fb.objs[B + "sdb1"]["org.freedesktop.UDisks2.Block"]["IdUUID"] = "9999-0000"   # another card, same reader
        for fn in (lambda: storage.format_card(ctx(), SD, label="CARD", confirm=tok, expect=pv["card_id"], b=fb),
                   lambda: storage.restore_image(ctx(), SD, __file__, confirm=tok, expect=pv["card_id"], b=fb)):
            with self.assertRaises(BadInput) as cm:
                fn()
            self.assertIn("isn't the one you confirmed", str(cm.exception))
        self.assertEqual(fb.mutating(), [])
        storage.format_card(ctx(), SD, label="CARD", confirm=tok,                # the card it now shows: goes ahead
                            expect=storage.format_card(ctx(True), SD, b=fb)["card_id"], b=fb)
        self.assertIn("CreatePartitionAndFormat", [c[2] for c in fb.mutating()])

    def test_exfat_missing(self):
        fb = FakeBus(can={"exfat": (False, "mkfs.exfat")})
        r = storage.format_card(ctx(True), SD, b=fb)
        self.assertIn("mkfs.exfat", r["problems"][0])
        with self.assertRaises(BadInput) as cm:
            storage.format_card(ctx(), SD, confirm="000000001536-0:1", b=fb)
        self.assertIn("exfatprogs", str(cm.exception))
        self.assertEqual(fb.mutating(), [])


class ImageTest(unittest.TestCase):
    def tiny(self, dev):
        objs = json.loads((FIX / "udisks_objects.json").read_text())
        objs[B + "sdb"]["org.freedesktop.UDisks2.Block"]["Size"] = 65536
        objs[SD]["org.freedesktop.UDisks2.Drive"]["Size"] = 65536
        return FakeBus(objs, device_file=str(dev))

    def test_backup_restore(self):
        with tmpdir("pk-img-") as td, mock.patch.dict(os.environ, {"GADGETRY_HOME": td}):
            dev = Path(td) / "card.bin"
            data = os.urandom(65536)
            dev.write_bytes(data)
            fb = self.tiny(dev)
            r = storage.backup_image(ctx(True), SD, Path(td) / "a.img", b=fb)
            self.assertEqual(fb.calls, [])
            self.assertFalse((Path(td) / "a.img").exists())
            self.assertIn("OpenForBackup", r["steps"][0])
            r = storage.backup_image(ctx(), SD, Path(td) / "a.img", compress=True, b=fb)
            self.assertEqual(r["sha256"], hashlib.sha256(data).hexdigest())
            img = Path(r["path"])
            self.assertEqual(img.name, "a.img.gz")
            self.assertEqual(gzip.decompress(img.read_bytes()), data)
            self.assertEqual(json.loads(img.with_name("a.img.gz.json").read_text())["size"], 65536)
            dev.write_bytes(b"\0" * 65536)                              # card wiped; put the image back
            fb.calls.clear()
            r = storage.restore_image(ctx(True), SD, img, confirm=None, b=fb)
            self.assertEqual(fb.calls, [])
            self.assertEqual(r["steps"][0], f"Filesystem.Unmount {B}sdb1")
            with self.assertRaises(BadInput):
                storage.restore_image(ctx(), SD, img, confirm="nope", b=fb)
            self.assertEqual(fb.calls, [])
            r = storage.restore_image(ctx(), SD, img, confirm="000000001536-0:1", b=fb)
            self.assertTrue(r["verified"])
            self.assertEqual(dev.read_bytes(), data)
            self.assertEqual([c[2] for c in fb.calls], ["Unmount", "OpenForRestore", "OpenForBackup"])
            big = Path(td) / "big.img"
            big.write_bytes(b"\0" * 70000)
            with self.assertRaises(BadInput):
                storage.restore_image(ctx(), SD, big, confirm="000000001536-0:1", b=fb)

    def test_restore_rechecks_card_and_logs_failure(self):
        with tmpdir("pk-img-") as td, mock.patch.dict(os.environ, {"GADGETRY_HOME": td}):
            dev = Path(td) / "card.bin"
            dev.write_bytes(b"\0" * 65536)
            img = Path(td) / "x.img"
            img.write_bytes(os.urandom(65536))
            fb = self.tiny(dev)
            fb.on_call = ("Unmount", lambda objs: objs[B + "sdb1"]["org.freedesktop.UDisks2.Block"].update(IdUUID="X"))
            with self.assertRaises(BadInput) as cm:
                storage.restore_image(ctx(), SD, img, confirm="000000001536-0:1", b=fb)
            self.assertIn("changed", str(cm.exception))
            self.assertNotIn("OpenForRestore", [c[2] for c in fb.calls])
            self.assertEqual(dev.read_bytes(), b"\0" * 65536)
            bad = Path(td) / "bad.img.gz"                            # a truncated gzip: fails after writing begins
            bad.write_bytes(gzip.compress(os.urandom(65536))[:-2000])
            Path(td, "bad.img.gz.json").write_text(json.dumps({"size": 65536}))
            with self.assertRaises(Exception):
                storage.restore_image(ctx(), SD, bad, confirm="000000001536-0:1", b=self.tiny(dev))
            (log,) = Path(td).glob("devices/*/undo.jsonl")
            rec = json.loads(log.read_text().splitlines()[-1])
            self.assertEqual((rec["action"], rec["reversible"]), ("restore-image", False))
            self.assertIn("failed after", rec["note"])
            empty = Path(td) / "empty.img"
            empty.write_bytes(b"")
            with self.assertRaises(BadInput):
                storage.restore_image(ctx(True), SD, empty, b=self.tiny(dev))
            fb = FakeBus()
            with self.assertRaises(BadInput) as cm:
                storage.restore_image(ctx(True), CF, img, b=fb)               # empty slot
            self.assertIn("no card", str(cm.exception))
            self.assertEqual(fb.mutating(), [])

    def test_backup_cancel(self):
        with tmpdir("pk-img-") as td:
            dev = Path(td) / "card.bin"
            dev.write_bytes(b"x" * 65536)
            ev = threading.Event()
            ev.set()
            r = storage.backup_image(ctx(cancel=ev), SD, Path(td) / "c.img", b=self.tiny(dev))
            self.assertTrue(r["cancelled"])
            self.assertEqual(sorted(p.name for p in Path(td).iterdir()), ["card.bin"])


class CheckTest(unittest.TestCase):
    def test_check(self):
        fb = FakeBus()
        self.assertIn("unmount", storage.check_filesystem(ctx(), "/dev/sdb1", b=fb)["reason"])
        fb = FakeBus(can={"exfat": (False, "fsck.exfat")})
        self.assertIn("fsck.exfat", storage.check_filesystem(ctx(), "/dev/sdb1", b=fb)["reason"])
        fb = FakeBus()
        self.assertEqual(storage.check_filesystem(ctx(), "/dev/sdc1", b=fb), {"checked": True, "consistent": True})
        self.assertEqual(fb.mutating()[0][:3], (B + "sdc1", "Filesystem", "Check"))


class CapacityTest(unittest.TestCase):
    KW = dict(limit_bytes=256 * 1024, file_size=64 * 1024, block_size=16 * 1024)

    def run_test(self, td, **kw):
        return storage.capacity_test(kw.pop("c", None) or ctx(), td, **{**self.KW, **kw})

    def test_pass_and_cleanup(self):
        with tmpdir("pk-cap-") as td:
            (Path(td) / "keep.jpg").write_bytes(b"photo")
            r = self.run_test(td)
            self.assertTrue(r["passed"])
            self.assertEqual((r["written"], r["ok"], r["files"]), (256 * 1024, 256 * 1024, 4))
            self.assertEqual([p.name for p in Path(td).iterdir()], ["keep.jpg"])   # only our files, all gone
            self.assertEqual((Path(td) / "keep.jpg").read_bytes(), b"photo")

    def test_dry_run_writes_nothing(self):
        with tmpdir("pk-cap-") as td:
            r = self.run_test(td, c=ctx(True))
            self.assertIsNone(r["passed"])
            self.assertEqual(list(Path(td).iterdir()), [])

    def test_corrupting_card(self):
        real = storage._read_chunk

        def flip(f, n):
            data = bytearray(real(f, n))
            if f.name.endswith("0002.h2w") and data:
                data[100] ^= 0xFF
            return bytes(data)
        with tmpdir("pk-cap-") as td, mock.patch.object(storage, "_read_chunk", flip):
            r = self.run_test(td)
            self.assertFalse(r["passed"])
            self.assertEqual(r["corrupted"], 4096 * 4)               # one bad sector per 16 KiB block of file 2
            self.assertEqual(r["overwritten"], 0)
            self.assertEqual(r["first_bad"], 64 * 1024)
            self.assertEqual(list(Path(td).iterdir()), [])

    def test_fake_capacity_wraps_around(self):
        real = storage._read_chunk

        def wrap(f, n):                                              # files 3+ come back as file 1's data
            if f.name.endswith(("0003.h2w", "0004.h2w")):
                pos = f.tell()
                with open(Path(f.name).with_name("0001.h2w"), "rb") as g:
                    g.seek(pos)
                    data = g.read(n)
                f.seek(pos + n)
                return data
            return real(f, n)
        with tmpdir("pk-cap-") as td, mock.patch.object(storage, "_read_chunk", wrap):
            lines = []
            r = self.run_test(td, c=ctx(lines=lines))
            self.assertFalse(r["passed"])
            self.assertEqual(r["overwritten"], 128 * 1024)
            self.assertEqual(r["first_bad"], 128 * 1024)
            self.assertTrue(any("fake" in ln for ln in lines))

    def test_card_full_midway(self):
        real_open, total, cap = open, [0], 100 * 1024 + 300      # the "card" fills up partway through file 2

        class Full:
            def __init__(self, f):
                self.f = f

            def write(self, b):
                take = max(0, min(len(b), cap - total[0]))
                total[0] += take
                return self.f.write(b[:take])

            def __getattr__(self, k):
                return getattr(self.f, k)

            def __enter__(self):
                return self

            def __exit__(self, *a):
                self.f.close()

        def fake_open(path, mode="r", *a, **kw):
            f = real_open(path, mode, *a, **kw)
            return Full(f) if "w" in mode else f
        with tmpdir("pk-cap-") as td, mock.patch("builtins.open", fake_open):
            r = self.run_test(td)
        self.assertTrue(r["passed"])
        self.assertEqual(r["written"], 100 * 1024)                  # whole sectors only
        self.assertEqual(r["ok"], 100 * 1024)
        self.assertEqual(r["files"], 2)

    def test_cancel_cleans_up(self):
        ev = threading.Event()
        real, n = storage._pattern, [0]

        def pat(*a):
            n[0] += 1
            if n[0] == 3:
                ev.set()
            return real(*a)
        with tmpdir("pk-cap-") as td, mock.patch.object(storage, "_pattern", pat):
            r = self.run_test(td, c=ctx(cancel=ev))
            self.assertTrue(r["cancelled"])
            self.assertIsNone(r["passed"])
            self.assertEqual(list(Path(td).iterdir()), [])

    def test_io_error_cleans_up(self):
        real, n = storage._pattern, [0]

        def pat(*a):
            n[0] += 1
            if n[0] == 6:                                            # second file, second block: the card fails
                raise OSError(5, "Input/output error")
            return real(*a)
        with tmpdir("pk-cap-") as td, mock.patch.object(storage, "_pattern", pat):
            with self.assertRaises(OSError):
                self.run_test(td)
            self.assertEqual(list(Path(td).iterdir()), [])

    def test_full_run_refuses_system_disk(self):
        with tmpdir("pk-cap-") as td:
            if os.stat(td).st_dev in (os.stat("/").st_dev, os.stat(Path.home()).st_dev):
                with self.assertRaises(BadInput):
                    storage.capacity_test(ctx(), td)
                self.assertEqual(list(Path(td).iterdir()), [])


def make_card(root: Path):
    files = {
        "DCIM/100CANON/IMG_0001.CR3": b"raw1" * 10, "DCIM/100CANON/IMG_0001.JPG": b"jpg1" * 5,
        "DCIM/100CANON/IMG_0001.CR3.xmp": b"<x/>", "DCIM/100CANON/IMG_0002.JPG": b"jpg2",
        "DCIM/100GOPRO/GX010042.MP4": b"ch1" * 9, "DCIM/100GOPRO/GX020042.MP4": b"ch2" * 9,
        "DCIM/100GOPRO/GL010042.LRV": b"lrv", "DCIM/100GOPRO/GX010042.THM": b"thm",
        "DCIM/100GOPRO/GOPR0043.JPG": b"gp", "DCIM/100GOPRO/G0010044.JPG": b"b1", "DCIM/100GOPRO/G0010045.JPG": b"b2",
        "PRIVATE/AVCHD/BDMV/STREAM/00000.MTS": b"mts", "MISC/AUTPRINT.MRK": b"", "notes/todo.txt": b"x",
        "notes/song.mp3": b"mp3",
    }
    for rel, data in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        os.utime(p, (1714560000, 1714560000))                     # 2024-05-01
    return files


class CardTest(unittest.TestCase):
    def test_source_and_summary(self):
        with tmpdir("pk-card-") as td:
            root = Path(td)
            make_card(root)
            src = storage.StorageSource(root, id="1A2B-3C4D", label="EOS_DIGITAL")
            items = {it.id: it for it in src.list_media()}
            self.assertNotIn("notes/todo.txt", items)
            self.assertNotIn("notes/song.mp3", items)                # whole_card is off
            self.assertIn("PRIVATE/AVCHD/BDMV/STREAM/00000.MTS", items)
            k = {i: it.kind for i, it in items.items()}
            self.assertEqual((k["DCIM/100CANON/IMG_0001.CR3"], k["DCIM/100CANON/IMG_0001.JPG"],
                              k["DCIM/100CANON/IMG_0001.CR3.xmp"], k["DCIM/100GOPRO/GL010042.LRV"],
                              k["PRIVATE/AVCHD/BDMV/STREAM/00000.MTS"]), ("raw", "photo", "sidecar", "sidecar", "video"))
            g = {i: it.group for i, it in items.items()}
            self.assertEqual(len({g["DCIM/100CANON/IMG_0001.CR3"], g["DCIM/100CANON/IMG_0001.JPG"],
                                  g["DCIM/100CANON/IMG_0001.CR3.xmp"]}), 1)
            self.assertEqual(g["DCIM/100CANON/IMG_0002.JPG"], "")
            gopro = {g[f"DCIM/100GOPRO/{n}"] for n in ("GX010042.MP4", "GX020042.MP4", "GL010042.LRV", "GX010042.THM")}
            self.assertEqual(len(gopro), 1)
            self.assertNotIn(g["DCIM/100GOPRO/GOPR0043.JPG"], gopro)
            self.assertEqual(g["DCIM/100GOPRO/G0010044.JPG"], g["DCIM/100GOPRO/G0010045.JPG"])
            self.assertTrue(g["DCIM/100GOPRO/G0010044.JPG"])
            whole = {it.id for it in storage.StorageSource(root, whole_card=True).list_media()}
            self.assertIn("notes/song.mp3", whole)
            self.assertNotIn("notes/todo.txt", whole)
            d = storage.detect_dcim(root)
            self.assertEqual(d["dcf_folders"], ["100CANON", "100GOPRO"])
            self.assertTrue(d["dcim"] and d["misc"] and d["avchd"] and d["gopro"] and d["camera_card"])
            self.assertEqual(d["camera_hint"], "Canon, GoPro")
            s = storage.card_summary(root)
            self.assertEqual(s["files"], 12)
            self.assertEqual(s["counts"]["raw"], 1)
            self.assertEqual(s["first"][:10], s["last"][:10])
            self.assertTrue(src.can_delete())
            with self.assertRaises(BadInput):
                src.local_path(storage.MediaItem(id="../x", name="x", size=1))
            u = storage.usage(root)
            self.assertGreater(u["total"], 0)


if __name__ == "__main__":
    unittest.main()
