"""SD cards / USB drives on Windows (storage_win), against hand-written PowerShell ConvertTo-Json output modelled
on Get-Disk / Get-Partition / Get-Volume (Windows PowerShell 5.1 writes the CIM enums BusType, PartitionStyle,
DriveType as numbers, and a missing drive letter as "\\u0000"): an NVMe boot disk, an SD card in a USB reader, a
USB stick, a USB SSD holding a page file, an empty built-in SD slot and an internal SATA disk. Every command goes
to a fake runner; nothing runs PowerShell or opens a disk."""
import copy
import gzip
import hashlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from harness import SCRATCH

from gadgetry.devices import storage, storage_win
from gadgetry.common import BadInput, Ctx

PS = storage_win.POWERSHELL
NONE = "\u0000"


def _disk(n, name, maker, model, serial, size, bus, style, **kw):
    return {"Number": n, "FriendlyName": name, "Manufacturer": maker, "Model": model, "SerialNumber": serial,
            "Size": size, "BusType": bus, "IsBoot": False, "IsSystem": False, "IsOffline": False, "IsReadOnly": False,
            "PartitionStyle": style, "LogicalSectorSize": 512, "OperationalStatus": 53264, **kw}


def _part(disk, n, letter, off, size, guid, mbr=None, gpt=None, **kw):
    paths = ([f"{letter}:\\"] if letter != NONE else []) + [f"\\\\?\\Volume{{{guid}}}\\"]
    return {"DiskNumber": disk, "PartitionNumber": n, "DriveLetter": letter, "Offset": off, "Size": size,
            "Type": kw.pop("Type", "Basic"), "MbrType": mbr, "GptType": gpt, "IsBoot": False, "IsSystem": False,
            "IsActive": False, "AccessPaths": paths, **kw}


def _vol(letter, fs, label, size, drivetype, guid):
    return {"DriveLetter": letter, "FileSystem": fs, "FileSystemLabel": label, "Size": size, "SizeRemaining": size // 3,
            "DriveType": drivetype, "UniqueId": f"\\\\?\\Volume{{{guid}}}\\", "Path": f"\\\\?\\Volume{{{guid}}}\\"}


G = {k: f"{k}0000000-1111-2222-3333-444455556666" for k in "abcdefghij"}
FIXTURE = {
    "disks": [
        _disk(0, "Samsung SSD 980 PRO 1TB", "", "Samsung SSD 980 PRO 1TB", "0025_3851_0000_0001.", 1000204886016, 17, 2,
              IsBoot=True, IsSystem=True),
        _disk(1, "Generic STORAGE DEVICE", "Generic", "STORAGE DEVICE", "000000001536", 63864569856, 7, 1),
        _disk(2, "SanDisk Ultra", "SanDisk", "Ultra", "4C530001230101119174 ", 16008609792, 7, 1),
        _disk(3, "Samsung PSSD T7", "Samsung", "PSSD T7", "S5SXNG0R000000X", 1000204886016, 7, 2),
        _disk(4, "SD Card", "", "SD Card", "", 0, 12, 0, OperationalStatus=53266),
        _disk(5, "WDC WD20EZRZ-00Z5HB0", "", "WDC WD20EZRZ-00Z5HB0", "WD-WCC4M0000000", 2000398934016, 11, 2),
    ],
    "partitions": [
        _part(0, 1, NONE, 1048576, 104857600, G["a"], gpt="{c12a7328-f81f-11d2-ba4b-00a0c93ec93b}", Type="System",
              IsSystem=True),
        _part(0, 2, NONE, 105906176, 16777216, G["b"], gpt="{e3c9e316-0b5c-4db8-817d-f92df00215ae}", Type="Reserved"),
        _part(0, 3, "C", 122683392, 999360061440, G["c"], gpt="{ebd0a0a2-b9e5-4433-87c0-68b6b72699c7}", IsBoot=True),
        _part(0, 4, NONE, 999482744832, 721420288, G["d"], gpt="{de94bba4-06d1-4d40-a16a-bfd50179d6ac}",
              Type="Recovery"),
        _part(1, 1, "E", 16777216, 63847792640, G["e"], mbr=7),
        _part(2, 1, "F", 4194304, 16004415488, G["f"], mbr=12),
        _part(3, 1, "D", 1048576, 1000203837440, G["g"], gpt="{ebd0a0a2-b9e5-4433-87c0-68b6b72699c7}"),
        _part(5, 1, "G", 1048576, 2000397885440, G["h"], gpt="{ebd0a0a2-b9e5-4433-87c0-68b6b72699c7}"),
    ],
    "volumes": [
        _vol(NONE, "FAT32", "", 100663296, 3, G["a"]),
        _vol("C", "NTFS", "Windows", 999360061440, 3, G["c"]),
        _vol(NONE, "NTFS", "", 721416192, 3, G["d"]),
        _vol("E", "exFAT", "EOS_DIGITAL", 63847759872, 2, G["e"]),
        _vol("F", "FAT32", "PHOTOS", 16004399104, 2, G["f"]),
        _vol("D", "NTFS", "T7", 1000203833344, 3, G["g"]),
        _vol("G", "NTFS", "Data", 2000397881344, 3, G["h"]),
    ],
    "windir": "C:\\WINDOWS",
    "pagefiles": ["C:\\pagefile.sys", "D:\\pagefile.sys"],
}
SD, STICK = "PhysicalDrive1", "PhysicalDrive2"
SD_TOKEN, STICK_TOKEN = "000000001536", "4C530001230101119174"


def tmpdir(prefix):
    Path(SCRATCH).mkdir(parents=True, exist_ok=True)
    return tempfile.TemporaryDirectory(prefix=prefix, dir=SCRATCH)


class FakePS:
    """The runner: answers the list script from the fixture (or from `lists`, one per call), records everything
    else and answers it from `on` (a function of the argv) or with success."""

    def __init__(self, fixture=None, lists=None, on=None):
        self.fixture = copy.deepcopy(fixture or FIXTURE)
        self.lists = list(lists or [])
        self.on = on
        self.calls = []

    def __call__(self, argv, timeout):
        self.calls.append(list(argv))
        if argv[0] == PS and argv[-1] == storage_win.LIST_SCRIPT:
            data = self.lists.pop(0) if self.lists else self.fixture
            return 0, ("\ufeff" + json.dumps(data, separators=(",", ":"))).encode("utf-8"), b""
        if self.on:
            return self.on(argv)
        return 0, b"", b""

    def mutating(self):
        return [c for c in self.calls if c[-1] != storage_win.LIST_SCRIPT]


def bk(fake=None, admin=True, open_raw=None, env=None):
    fake = fake or FakePS()
    return storage_win.PowerShell(runner=fake, admin=admin, open_raw=open_raw, env=env or {}), fake


def ctx(dry=False, lines=None, cancel=None):
    return Ctx(log=(lines.append if lines is not None else (lambda m: None)), dry_run=dry, cancel=cancel)


class ListGuardTest(unittest.TestCase):
    def test_lists_only_removable(self):
        b, fake = bk()
        ds = {d["drive"]: d for d in storage_win.list_removable(b)}
        self.assertEqual(set(ds), {SD, STICK, "PhysicalDrive4"})       # empty SD slot listed, card absent
        self.assertEqual(fake.calls[0][:4], [PS, "-NoProfile", "-NonInteractive", "-Command"])
        sd = ds[SD]
        self.assertEqual((sd["device"], sd["bus"], sd["media"], sd["partition_table"], sd["confirm_token"]),
                         ("\\\\.\\PhysicalDrive1", "usb", "flash_sdxc", "dos", SD_TOKEN))
        self.assertEqual(sd["label"], "STORAGE DEVICE 64 GB SDXC card")
        (v,) = sd["volumes"]
        self.assertEqual((v["block"], v["device"], v["fstype"], v["label"], v["partition"], v["partition_type"],
                          v["offset"], v["uuid"]),
                         (f"{SD}-Partition1", "E:", "exfat", "EOS_DIGITAL", 1, "0x07", 16777216, G["e"]))
        self.assertEqual(v["mounts"], ["E:\\"])
        st = ds[STICK]
        self.assertEqual((st["media"], st["confirm_token"], st["label"]), ("thumb", STICK_TOKEN, "SanDisk Ultra 16 GB USB stick"))
        self.assertEqual((st["volumes"][0]["fstype"], st["volumes"][0]["version"]), ("vfat", "FAT32"))
        self.assertFalse(ds["PhysicalDrive4"]["media_available"])
        self.assertEqual(ds["PhysicalDrive4"]["bus"], "sdio")

    def test_reasons(self):
        snap = storage_win.Snapshot(bk()[0])
        self.assertEqual(snap.refusal("PhysicalDrive0"), "the Windows boot/system disk")
        self.assertEqual(snap.refusal("PhysicalDrive3"), "holds a page file (D:)")
        self.assertEqual(snap.refusal("PhysicalDrive5"), "internal (non-removable) SATA disk")

    def test_guard_without_the_boot_flags(self):
        fx = copy.deepcopy(FIXTURE)                 # even if Windows forgot IsBoot/IsSystem on every object...
        for d in fx["disks"]:
            d.update(IsBoot=False, IsSystem=False)
        for p in fx["partitions"]:
            p.update(IsBoot=False, IsSystem=False)
        snap = storage_win.Snapshot(bk(FakePS(fx))[0])
        self.assertIn("Windows folder (C:)", snap.refusal("PhysicalDrive0"))      # ...C: holds %windir%
        fx["windir"], fx["pagefiles"] = "", []
        snap = storage_win.Snapshot(bk(FakePS(fx), env={"SystemRoot": "C:\\Windows"})[0])
        self.assertIn("Windows folder", snap.refusal("PhysicalDrive0"))           # ...and from our own env
        fx2 = copy.deepcopy(fx)
        snap = storage_win.Snapshot(bk(FakePS(fx2))[0])
        self.assertIn("NVMe", snap.refusal("PhysicalDrive0"))                     # ...and NVMe isn't removable

    def test_removable_volumes_on_other_bus(self):
        fx = copy.deepcopy(FIXTURE)
        fx["disks"][2]["BusType"] = 1                  # a reader behind a SCSI-ish bridge: its volume is Removable
        self.assertIn(STICK, [d["drive"] for d in storage_win.list_removable(bk(FakePS(fx))[0])])
        fx["volumes"][4]["DriveType"] = 3              # Fixed: refused
        self.assertNotIn(STICK, [d["drive"] for d in storage_win.list_removable(bk(FakePS(fx))[0])])
        for never in (8, 15, 16):                      # RAID, VHD, Storage Spaces: never, even if "Removable"
            fx = copy.deepcopy(FIXTURE)
            fx["disks"][2]["BusType"] = never
            self.assertNotIn(STICK, [d["drive"] for d in storage_win.list_removable(bk(FakePS(fx))[0])])
        fx = copy.deepcopy(FIXTURE)
        fx["disks"][2]["IsOffline"] = True
        self.assertNotIn(STICK, [d["drive"] for d in storage_win.list_removable(bk(FakePS(fx))[0])])

    def test_enums_as_strings(self):
        fx = copy.deepcopy(FIXTURE)                    # PowerShell 7 -EnumsAsStrings, or a [string] cast
        names = {17: "NVMe", 7: "USB", 12: "SD", 11: "SATA"}
        for d in fx["disks"]:
            d["BusType"] = names[d["BusType"]]
            d["PartitionStyle"] = {0: "RAW", 1: "MBR", 2: "GPT"}[d["PartitionStyle"]]
        for v in fx["volumes"]:
            v["DriveType"] = {2: "Removable", 3: "Fixed"}[v["DriveType"]]
        fx["partitions"][4]["AccessPaths"] = fx["partitions"][4]["AccessPaths"][1]      # one-element array quirk
        ds = {d["drive"]: d for d in storage_win.list_removable(bk(FakePS(fx))[0])}
        self.assertEqual(set(ds), {SD, STICK, "PhysicalDrive4"})
        self.assertEqual((ds[SD]["partition_table"], ds[SD]["volumes"][0]["fstype"]), ("dos", "exfat"))

    def test_every_action_refuses_system_disks(self):
        with tmpdir("gw-st-") as td:
            img = Path(td) / "x.img"
            img.write_bytes(b"\0" * 4096)
            for target in ("PhysicalDrive0", "\\\\.\\PhysicalDrive0", "C:", "C:\\", "c", "PhysicalDrive0-Partition3",
                           "PhysicalDrive0-Partition1", "PhysicalDrive3", "D:", "PhysicalDrive5", "G:\\"):
                for dry in (True, False):
                    b, fake = bk()
                    c = ctx(dry)
                    for fn in (lambda: storage_win.mount(c, target, b=b), lambda: storage_win.unmount(c, target, b=b),
                               lambda: storage_win.eject(c, target, b=b),
                               lambda: storage_win.check_filesystem(c, target, unmount_first=True, b=b),
                               lambda: storage_win.repair_filesystem(c, target, confirm="x", b=b),
                               lambda: storage_win.format_card(c, target, confirm="0025_3851_0000_0001.", b=b),
                               lambda: storage_win.format_card(c, target, partition_table=False, confirm="x", b=b),
                               lambda: storage_win.backup_image(c, target, Path(td) / "o.img", b=b),
                               lambda: storage_win.restore_image(c, target, img, confirm="x", b=b)):
                        with self.assertRaises(BadInput, msg=target) as cm:
                            fn()
                        self.assertIn("refusing", str(cm.exception), target)
                    self.assertEqual(fake.mutating(), [], target)

    def test_unknown_target(self):
        for t in ("Z:", "PhysicalDrive9", "E:\\DCIM", "PhysicalDrive1; Format-Volume C"):
            with self.assertRaises(BadInput):
                storage_win.mount(ctx(), t, b=bk()[0])


class MountEjectTest(unittest.TestCase):
    def test_mount_and_unmount(self):
        b, fake = bk()
        self.assertEqual(storage_win.mount(ctx(), "E:", b=b), "E:\\")              # Windows mounted it already
        self.assertEqual(storage_win.unmount(ctx(), "e:\\", b=b), 1)
        (call,) = fake.mutating()
        self.assertEqual(call[:4], [PS, "-NoProfile", "-NonInteractive", "-Command"])
        self.assertEqual(call[4], "$ErrorActionPreference = 'Stop'\n"
                                  "Remove-PartitionAccessPath -DiskNumber 1 -PartitionNumber 1 -AccessPath 'E:\\'")
        with self.assertRaises(BadInput) as cm:
            storage_win.unmount(ctx(), SD, b=bk(admin=False)[0])
        self.assertIn("administrator", str(cm.exception))

    def test_mount_assigns_a_letter(self):
        fx = copy.deepcopy(FIXTURE)
        fx["partitions"][5]["DriveLetter"] = NONE
        fx["partitions"][5]["AccessPaths"] = fx["partitions"][5]["AccessPaths"][1:]
        fx["volumes"][4]["DriveLetter"] = NONE
        fake = FakePS(fx, lists=[fx, FIXTURE])
        b, _ = bk(fake)
        self.assertIsNone(storage_win.mount(ctx(True), STICK, b=b))
        self.assertEqual(fake.mutating(), [])
        fake.lists = [fx, FIXTURE]
        self.assertEqual(storage_win.mount(ctx(), STICK, b=b), "F:\\")
        self.assertIn("Add-PartitionAccessPath -DiskNumber 2 -PartitionNumber 1 -AssignDriveLetter",
                      fake.mutating()[0][-1])

    def test_eject(self):
        gone = copy.deepcopy(FIXTURE)
        gone["partitions"] = [p for p in gone["partitions"] if p["DiskNumber"] != 1]
        fake = FakePS(lists=[FIXTURE, gone])
        b, _ = bk(fake, admin=False)                                               # eject needs no admin
        lines = []
        r = storage_win.eject(ctx(True, lines), "E:", b=b)
        self.assertEqual(fake.mutating(), [])
        self.assertIn("$item = $shell.Namespace(17).ParseName('E:\\'); if ($item) { $item.InvokeVerb('Eject') }",
                      r["commands"])
        fake.lists = [FIXTURE, gone]
        r = storage_win.eject(ctx(), SD, b=b)
        self.assertTrue(r["ejected"])
        self.assertIn("New-Object -ComObject Shell.Application", fake.mutating()[0][-1])
        fake.lists = [FIXTURE, FIXTURE]                                          # still there: say so
        lines = []
        r = storage_win.eject(ctx(lines=lines), SD, b=b)
        self.assertFalse(r["ejected"])
        self.assertTrue(any("Safely Remove Hardware" in ln for ln in lines))


class FormatTest(unittest.TestCase):
    def setUp(self):
        self.td = tmpdir("gw-st-home-")
        self.home = self.td.__enter__()
        self.env = mock.patch.dict(os.environ, {"GADGETRY_HOME": self.home})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.td.__exit__(None, None, None)

    def guard(self, n, size, serial):
        return (f"$d = Get-Disk -Number {n}; if ($d.IsBoot -or $d.IsSystem -or $d.Size -ne {size} -or "
                f"\"$($d.SerialNumber)\".Trim() -ne '{serial}') {{ throw 'disk {n} is not the drive that was checked; "
                "nothing was changed' }")

    def test_preview_exfat_and_fat32_by_size(self):
        b, fake = bk()
        lines = []
        r = storage_win.format_card(ctx(True, lines), SD, label="Trip 2026", b=b)
        size = 63864569856
        self.assertEqual((r["fstype"], r["label"]), ("exfat", "Trip 2026"))
        self.assertEqual(r["steps"], [
            self.guard(1, size, SD_TOKEN),
            "Clear-Disk -Number 1 -RemoveData -RemoveOEM -Confirm:$false",
            "if ((Get-Disk -Number 1).PartitionStyle -eq 'RAW') { Initialize-Disk -Number 1 -PartitionStyle MBR }",
            f"$p = New-Partition -DiskNumber 1 -Offset {16 << 20} -Size {(size - (16 << 20)) >> 20 << 20} -MbrType IFS "
            "-AssignDriveLetter",
            "Format-Volume -Partition $p -FileSystem exFAT -NewFileSystemLabel 'Trip 2026' -Force -Confirm:$false"])
        self.assertTrue(any("confirm token '000000001536'" in ln for ln in lines))
        r = storage_win.format_card(ctx(True), STICK, label="photos", b=b)
        self.assertEqual((r["fstype"], r["label"]), ("vfat", "PHOTOS"))
        self.assertIn(f"-Offset {4 << 20} ", r["steps"][3])
        self.assertIn("-MbrType FAT32 ", r["steps"][3])
        self.assertEqual(r["steps"][4], "Format-Volume -Partition $p -FileSystem FAT32 -NewFileSystemLabel 'PHOTOS' "
                                        "-Force -Confirm:$false")
        r = storage_win.format_card(ctx(True), "F:", partition_table=False, b=b)
        self.assertEqual(r["steps"][1:], ["Get-Partition -DiskNumber 2 -PartitionNumber 1 | Format-Volume "
                                          "-FileSystem FAT32 -Force -Confirm:$false"])
        self.assertEqual(r["steps"][0], self.guard(2, 16008609792, STICK_TOKEN))
        with self.assertRaises(BadInput) as cm:
            storage_win.format_card(ctx(True), SD, fstype="vfat", b=b)              # FAT32 over 32 GB
        self.assertIn("exFAT", str(cm.exception))
        for bad in (dict(label="TOO LONG LABEL"), dict(label="A:B", fstype="vfat"), dict(fstype="ntfs")):
            with self.assertRaises(BadInput):
                storage_win.format_card(ctx(True), STICK, b=b, **bad)
        with self.assertRaises(BadInput):
            storage_win.format_card(ctx(True), "F:", b=b)                           # new table needs the whole disk
        with self.assertRaises(BadInput):
            storage_win.format_card(ctx(True), "PhysicalDrive4", b=b)               # empty slot
        self.assertEqual(fake.mutating(), [])

    def test_quoting(self):
        b, _ = bk()
        r = storage_win.format_card(ctx(True), SD, label="Bob's \u2019$x", b=b)
        self.assertTrue(r["steps"][-1].endswith("-NewFileSystemLabel 'Bob''s \u2019\u2019$x' -Force -Confirm:$false"))
        self.assertEqual(storage_win.psq("it's"), "'it''s'")
        self.assertEqual(storage_win.psq("$(Remove-Item C:\\)"), "'$(Remove-Item C:\\)'")

    def test_live_needs_admin_and_token(self):
        b, fake = bk(admin=False)
        with self.assertRaises(BadInput) as cm:
            storage_win.format_card(ctx(), SD, confirm=SD_TOKEN, b=b)
        self.assertIn("Run as administrator", str(cm.exception))
        r = storage_win.format_card(ctx(True), SD, b=b)                           # preview says so too
        self.assertTrue(any("administrator" in p for p in r["problems"]))
        b, fake = bk()
        for tok in (None, "wrong", STICK_TOKEN):
            with self.assertRaises(BadInput):
                storage_win.format_card(ctx(), SD, label="CARD", confirm=tok, b=b)
        self.assertEqual(fake.mutating(), [])
        r = storage_win.format_card(ctx(), SD, label="CARD", confirm=SD_TOKEN, b=b)
        (call,) = fake.mutating()
        self.assertEqual(call[:4], [PS, "-NoProfile", "-NonInteractive", "-Command"])
        self.assertEqual(call[4], "\n".join(["$ErrorActionPreference = 'Stop'", *r["steps"]]))
        log = list(Path(self.home).glob("devices/*/undo.jsonl"))
        self.assertEqual(len(log), 1)
        self.assertIn('"reversible": false', log[0].read_text())

    def test_powershell_error_is_reported(self):
        fake = FakePS(on=lambda a: (1, b"", b"Clear-Disk : Access to a CIM resource was not available\r\nAt line:2 "
                                            b"char:1\r\n+ Clear-Disk -Number 1\r\n"))
        with self.assertRaises(BadInput) as cm:
            storage_win.format_card(ctx(), SD, confirm=SD_TOKEN, b=bk(fake)[0])
        self.assertIn("Access to a CIM resource", str(cm.exception))
        self.assertNotIn("At line", str(cm.exception))


class CheckTest(unittest.TestCase):
    def test_check(self):
        out = {"rc": 0}
        fake = FakePS(on=lambda a: (out["rc"], b"Windows has scanned the file system...", b""))
        b, _ = bk(fake)
        self.assertEqual(storage_win.check_filesystem(ctx(), "E:", b=b), {"checked": True, "consistent": True})
        self.assertEqual(fake.mutating(), [[storage_win.CHKDSK, "E:"]])            # read-only: no /f
        out["rc"] = 3
        self.assertFalse(storage_win.check_filesystem(ctx(), "E:", b=b)["consistent"])
        r = storage_win.check_filesystem(ctx(), "E:", b=bk(admin=False)[0])
        self.assertFalse(r["checked"])
        self.assertIn("administrator", r["reason"])
        b2, fake2 = bk()
        r = storage_win.check_filesystem(ctx(True), STICK, b=b2)
        self.assertEqual((r["commands"], fake2.mutating()), (["chkdsk F:"], []))
        self.assertEqual(storage_win.can(b2, "CanCheck", "exfat"),
                         (True, ""))
        self.assertFalse(storage_win.can(bk(admin=False)[0], "CanFormat", "vfat")[0])

    def test_ntfs_scan_and_repair(self):
        fx = copy.deepcopy(FIXTURE)
        fx["volumes"][3]["FileSystem"] = "NTFS"
        fake = FakePS(fx, on=lambda a: (0, b"NoErrorsFound", b""))
        b, _ = bk(fake)
        self.assertTrue(storage_win.check_filesystem(ctx(), "E:", b=b)["consistent"])
        self.assertEqual(fake.mutating()[0][-1], "[string](Repair-Volume -DriveLetter E -Scan)")
        r = storage_win.repair_filesystem(ctx(True), "E:", b=b)
        self.assertEqual(r["steps"][-1], "[string](Repair-Volume -DriveLetter E -OfflineScanAndFix)")
        # like format: disk 1 must still be the approved card, and E: still on it, before anything is changed
        self.assertTrue(r["steps"][0].startswith("$d = Get-Disk -Number 1;"))
        self.assertIn(f"-ne '{SD_TOKEN}'", r["steps"][0])
        self.assertIn("(Get-Partition -DriveLetter E).DiskNumber -ne 1", r["steps"][1])
        with self.assertRaises(BadInput):
            storage_win.repair_filesystem(ctx(), "E:", confirm="nope", b=b)
        self.assertEqual(len(fake.mutating()), 1)
        storage_win.repair_filesystem(ctx(), "E:", confirm=SD_TOKEN, b=b)
        self.assertIn("-OfflineScanAndFix", fake.mutating()[-1][-1])


class RawFile(io.FileIO):
    """A stand-in for \\\\.\\PhysicalDriveN that insists on whole 512-byte sectors, like Windows does."""
    sizes: list = []

    def read(self, n=-1):
        assert n > 0 and n % 512 == 0, n
        RawFile.sizes.append(n)
        return super().read(n)


class ImageTest(unittest.TestCase):
    def tiny(self, n):
        fx = copy.deepcopy(FIXTURE)
        fx["disks"][1]["Size"] = n
        return FakePS(fx)

    def test_backup_restore(self):
        data = os.urandom(512 * 300)
        with tmpdir("gw-img-") as td, mock.patch.dict(os.environ, {"GADGETRY_HOME": td}):
            dev = Path(td) / "card.bin"
            dev.write_bytes(data)
            opened = []
            b, fake = bk(self.tiny(len(data)), open_raw=lambda p: (opened.append(p), RawFile(dev, "rb"))[1])
            r = storage_win.backup_image(ctx(True), "E:", Path(td) / "a.img", b=b)
            self.assertEqual((opened, fake.mutating()), ([], []))
            self.assertFalse((Path(td) / "a.img").exists())
            RawFile.sizes = []
            r = storage_win.backup_image(ctx(), "E:", Path(td) / "a.img", compress=True, b=b)
            self.assertEqual(opened, ["\\\\.\\PhysicalDrive1"])
            self.assertEqual(r["sha256"], hashlib.sha256(data).hexdigest())
            self.assertEqual(gzip.decompress(Path(r["path"]).read_bytes()), data)
            self.assertTrue(all(s % 512 == 0 for s in RawFile.sizes))
            self.assertEqual(json.loads(Path(r["path"] + ".json").read_text())["size"], len(data))
            with self.assertRaises(BadInput) as cm:
                storage_win.backup_image(ctx(), "E:", Path(td) / "b.img", b=bk(self.tiny(len(data)), admin=False)[0])
            self.assertIn("administrator", str(cm.exception))
            for dry in (True, False):
                with self.assertRaises(BadInput) as cm:
                    storage_win.restore_image(ctx(dry), "E:", r["path"], confirm=SD_TOKEN, b=b)
                self.assertIn("isn't supported on Windows", str(cm.exception))
            self.assertEqual(fake.mutating(), [])
            self.assertEqual(dev.read_bytes(), data)

    def test_short_read_leaves_nothing(self):
        with tmpdir("gw-img-") as td:
            dev = Path(td) / "card.bin"
            dev.write_bytes(b"x" * 1024)
            b, _ = bk(self.tiny(4096), open_raw=lambda p: RawFile(dev, "rb"))
            with self.assertRaises(BadInput):
                storage_win.backup_image(ctx(), SD, Path(td) / "c.img", b=b)
            self.assertEqual(sorted(p.name for p in Path(td).iterdir()), ["card.bin"])


class PortableTest(unittest.TestCase):
    def test_runner_hides_the_console_window(self):
        with mock.patch.object(storage_win, "NO_WINDOW", {"creationflags": 0x08000000}), \
                mock.patch.object(storage_win.subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stdout=b"{}", stderr=b"")
            storage_win.default_runner(storage_win.ps_argv("Get-Disk"), 5)
        self.assertEqual(run.call_args.kwargs["creationflags"], 0x08000000)
        self.assertEqual(run.call_args.args[0], [PS, "-NoProfile", "-NonInteractive", "-Command", "Get-Disk"])

    def test_capacity_test_without_statvfs(self):
        """storage.capacity_test and usage, run with the os that install() gives storage.py on Windows."""
        class NoStatvfs(storage_win.PortableOs):
            def __getattr__(self, name):
                if name in ("statvfs", "posix_fadvise"):
                    raise AttributeError(name)
                return getattr(os, name)
        with tmpdir("gw-cap-") as td, mock.patch.object(storage, "os", NoStatvfs()):
            (Path(td) / "keep.jpg").write_bytes(b"photo")
            r = storage.capacity_test(ctx(), td, limit_bytes=128 * 1024, file_size=64 * 1024, block_size=16 * 1024)
            self.assertTrue(r["passed"])
            self.assertEqual([p.name for p in Path(td).iterdir()], ["keep.jpg"])
            u = storage.usage(td)
            self.assertGreater(u["total"], 0)
            self.assertFalse(u["read_only"])

    def test_install_only_without_statvfs(self):
        real = storage.os
        try:
            storage_win.install()
            self.assertIs(storage.os, real if hasattr(os, "statvfs") else storage.os)
            with mock.patch.object(storage_win, "os", mock.Mock(spec=[])):
                storage_win.install()
                self.assertIsInstance(storage.os, storage_win.PortableOs)
        finally:
            storage.os = real

    def test_fingerprint_off_windows(self):
        if os.name != "nt":
            self.assertEqual(storage_win.fingerprint(), ())


if __name__ == "__main__":
    unittest.main()
