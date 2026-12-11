"""SD cards / USB drives on macOS (storage_mac), against hand-written `diskutil -plist` output modelled on real
captures: an internal APFS SSD (disk0, with its synthesized container disk3 holding /), an SD card in the built-in
slot (disk4, reported as internal), a USB stick (disk6), an external USB SSD (disk7) and a disk image (disk9).
Every command goes to a fake runner; nothing runs diskutil, osascript or dd. Also: the storage.py dispatcher."""
import copy
import gzip
import hashlib
import inspect
import os
import plistlib
import re
import shlex
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from harness import SCRATCH

from gadgetry.devices import storage, storage_mac, storage_win
from gadgetry.common import BadInput, Ctx

DU = storage_mac.DISKUTIL

LIST_XML = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
	<key>AllDisks</key>
	<array>
		<string>disk0</string><string>disk0s1</string><string>disk0s2</string><string>disk0s3</string>
		<string>disk4</string><string>disk4s1</string>
		<string>disk6</string><string>disk6s1</string>
		<string>disk7</string><string>disk7s1</string><string>disk7s2</string>
		<string>disk9</string><string>disk9s1</string>
	</array>
	<key>AllDisksAndPartitions</key>
	<array>
		<dict>
			<key>Content</key><string>GUID_partition_scheme</string>
			<key>DeviceIdentifier</key><string>disk0</string>
			<key>OSInternal</key><false/>
			<key>Partitions</key>
			<array>
				<dict>
					<key>Content</key><string>Apple_APFS_ISC</string>
					<key>DeviceIdentifier</key><string>disk0s1</string>
					<key>DiskUUID</key><string>7C2B1A10-0000-4000-8000-000000000001</string>
					<key>Size</key><integer>524288000</integer>
				</dict>
				<dict>
					<key>Content</key><string>Apple_APFS</string>
					<key>DeviceIdentifier</key><string>disk0s2</string>
					<key>DiskUUID</key><string>7C2B1A10-0000-4000-8000-000000000002</string>
					<key>Size</key><integer>494384795648</integer>
				</dict>
				<dict>
					<key>Content</key><string>Apple_APFS_Recovery</string>
					<key>DeviceIdentifier</key><string>disk0s3</string>
					<key>DiskUUID</key><string>7C2B1A10-0000-4000-8000-000000000003</string>
					<key>Size</key><integer>5368664064</integer>
				</dict>
			</array>
			<key>Size</key><integer>500277790720</integer>
		</dict>
		<dict>
			<key>Content</key><string>FDisk_partition_scheme</string>
			<key>DeviceIdentifier</key><string>disk4</string>
			<key>OSInternal</key><false/>
			<key>Partitions</key>
			<array>
				<dict>
					<key>Content</key><string>Windows_NTFS</string>
					<key>DeviceIdentifier</key><string>disk4s1</string>
					<key>MountPoint</key><string>/Volumes/EOS_DIGITAL</string>
					<key>Size</key><integer>63847792640</integer>
					<key>VolumeName</key><string>EOS_DIGITAL</string>
					<key>VolumeUUID</key><string>1A2B3C4D-0000-3000-8000-00000000AAAA</string>
				</dict>
			</array>
			<key>Size</key><integer>63864569856</integer>
		</dict>
		<dict>
			<key>Content</key><string>FDisk_partition_scheme</string>
			<key>DeviceIdentifier</key><string>disk6</string>
			<key>OSInternal</key><false/>
			<key>Partitions</key>
			<array>
				<dict>
					<key>Content</key><string>DOS_FAT_32</string>
					<key>DeviceIdentifier</key><string>disk6s1</string>
					<key>Size</key><integer>16004415488</integer>
					<key>VolumeName</key><string>PHOTOS</string>
					<key>VolumeUUID</key><string>5E6F7081-0000-3000-8000-00000000BBBB</string>
				</dict>
			</array>
			<key>Size</key><integer>16008609792</integer>
		</dict>
		<dict>
			<key>Content</key><string>GUID_partition_scheme</string>
			<key>DeviceIdentifier</key><string>disk7</string>
			<key>OSInternal</key><false/>
			<key>Partitions</key>
			<array>
				<dict>
					<key>Content</key><string>EFI</string>
					<key>DeviceIdentifier</key><string>disk7s1</string>
					<key>Size</key><integer>209715200</integer>
					<key>VolumeName</key><string>EFI</string>
				</dict>
				<dict>
					<key>Content</key><string>Apple_APFS</string>
					<key>DeviceIdentifier</key><string>disk7s2</string>
					<key>Size</key><integer>999995129856</integer>
				</dict>
			</array>
			<key>Size</key><integer>1000204886016</integer>
		</dict>
		<dict>
			<key>Content</key><string>FDisk_partition_scheme</string>
			<key>DeviceIdentifier</key><string>disk9</string>
			<key>OSInternal</key><false/>
			<key>Partitions</key>
			<array>
				<dict>
					<key>Content</key><string>DOS_FAT_32</string>
					<key>DeviceIdentifier</key><string>disk9s1</string>
					<key>MountPoint</key><string>/Volumes/INSTALLER</string>
					<key>Size</key><integer>104857600</integer>
					<key>VolumeName</key><string>INSTALLER</string>
				</dict>
			</array>
			<key>Size</key><integer>104889856</integer>
		</dict>
	</array>
	<key>VolumesFromDisks</key>
	<array><string>EOS_DIGITAL</string><string>INSTALLER</string></array>
	<key>WholeDisks</key>
	<array><string>disk0</string><string>disk4</string><string>disk6</string><string>disk7</string><string>disk9</string></array>
</dict>
</plist>
"""

ROOT = {"DeviceIdentifier": "disk3s1s1", "DeviceNode": "/dev/disk3s1s1", "WholeDisk": False,
        "ParentWholeDisk": "disk3", "APFSContainerReference": "disk3",
        "APFSPhysicalStores": [{"APFSPhysicalStore": "disk0s2"}], "APFSSnapshot": True, "MountPoint": "/",
        "FilesystemType": "apfs", "FilesystemName": "APFS", "VolumeName": "Macintosh HD", "Internal": True,
        "VirtualOrPhysical": "Virtual", "BusProtocol": "Apple Fabric", "WritableVolume": False}


def _disk(ident, **kw):
    return {"DeviceIdentifier": ident, "DeviceNode": "/dev/" + ident, "WholeDisk": True, "ParentWholeDisk": ident,
            "MountPoint": "", "DeviceBlockSize": 512, "WritableMedia": True, "ReadOnlyMedia": False,
            "OSInternalMedia": False, "SystemImage": False, **kw}


def _part(ident, **kw):
    return {"DeviceIdentifier": ident, "DeviceNode": "/dev/" + ident, "WholeDisk": False,
            "ParentWholeDisk": re.match(r"disk\d+", ident).group(0), **kw}


INFO = {
    "disk0": _disk("disk0", Internal=True, BusProtocol="Apple Fabric", VirtualOrPhysical="Physical",
                   MediaName="APPLE SSD AP0512Z", Size=500277790720, TotalSize=500277790720,
                   Content="GUID_partition_scheme", Removable=False, RemovableMedia=False, Ejectable=False,
                   RemovableMediaOrExternalDevice=False, SolidState=True),
    "disk3": _disk("disk3", Internal=True, BusProtocol="Apple Fabric", VirtualOrPhysical="Virtual",
                   MediaName="AppleAPFSMedia", Size=494384795648, Content="EF57347C-0000-11AA-AA11-00306543ECAC"),
    "disk3s1s1": dict(ROOT),
    "disk4": _disk("disk4", Internal=True, BusProtocol="Secure Digital", VirtualOrPhysical="Physical",
                   MediaName="SDXC Card", IORegistryEntryName="SDXC Card", Size=63864569856,
                   TotalSize=63864569856, Content="FDisk_partition_scheme", Removable=True, RemovableMedia=True,
                   Ejectable=True, EjectableMedia=True, RemovableMediaOrExternalDevice=True, SolidState=True),
    "disk4s1": _part("disk4s1", FilesystemType="exfat", FilesystemName="ExFAT", FilesystemUserVisibleName="ExFAT",
                     VolumeName="EOS_DIGITAL", VolumeUUID="1A2B3C4D-0000-3000-8000-00000000AAAA",
                     MountPoint="/Volumes/EOS_DIGITAL", Size=63847792640, TotalSize=63847792640,
                     WritableVolume=True, Internal=True, BusProtocol="Secure Digital",
                     VirtualOrPhysical="Physical", PartitionMapPartitionOffset=16777216),
    "disk6": _disk("disk6", Internal=False, BusProtocol="USB", VirtualOrPhysical="Physical",
                   MediaName="Ultra USB 3.0", IORegistryEntryName="SanDisk Ultra USB 3.0 Media", Size=16008609792,
                   TotalSize=16008609792, Content="FDisk_partition_scheme", Removable=True, RemovableMedia=True,
                   Ejectable=True, RemovableMediaOrExternalDevice=True, SolidState=False),
    "disk6s1": _part("disk6s1", FilesystemType="msdos", FilesystemName="MS-DOS FAT32",
                     FilesystemUserVisibleName="MS-DOS (FAT32)", VolumeName="PHOTOS",
                     VolumeUUID="5E6F7081-0000-3000-8000-00000000BBBB", MountPoint="", Size=16004415488,
                     TotalSize=16004415488, WritableVolume=False, Internal=False, BusProtocol="USB",
                     VirtualOrPhysical="Physical", PartitionMapPartitionOffset=4194304),
    "disk7": _disk("disk7", Internal=False, BusProtocol="USB", VirtualOrPhysical="Physical",
                   MediaName="Portable SSD T7", Size=1000204886016, TotalSize=1000204886016,
                   Content="GUID_partition_scheme", Removable=False, RemovableMedia=False, Ejectable=True,
                   RemovableMediaOrExternalDevice=True, SolidState=True),
    "disk7s1": _part("disk7s1", FilesystemType="msdos", FilesystemName="MS-DOS FAT32", VolumeName="EFI",
                     MountPoint="", Size=209715200, Internal=False, VirtualOrPhysical="Physical"),
    "disk7s2": _part("disk7s2", Content="Apple_APFS", APFSContainerReference="disk8", Size=999995129856,
                     Internal=False, VirtualOrPhysical="Physical"),
    "disk9": _disk("disk9", Internal=False, BusProtocol="Disk Image", VirtualOrPhysical="Virtual",
                   MediaName="Disk Image", Size=104889856, Content="FDisk_partition_scheme", Removable=True,
                   RemovableMedia=True, Ejectable=True, RemovableMediaOrExternalDevice=True, SystemImage=False),
    "disk9s1": _part("disk9s1", FilesystemType="msdos", VolumeName="INSTALLER", MountPoint="/Volumes/INSTALLER",
                     Size=104857600),
}
SD_TOKEN = "disk4"


def tmpdir(prefix):
    Path(SCRATCH).mkdir(parents=True, exist_ok=True)
    return tempfile.TemporaryDirectory(prefix=prefix, dir=SCRATCH)


class FakeMac:
    """The runner: answers list/info from the fixtures, records every command, and lets a test react to a
    changing one (verb -> function(argv) returning (rc, out, err))."""

    def __init__(self, info=None, root=None, on=None):
        self.info = copy.deepcopy(info or INFO)
        self.root = copy.deepcopy(root or ROOT)
        self.on = on or {}
        self.calls = []

    def __call__(self, argv, timeout):
        self.calls.append(list(argv))
        if argv[:3] == [DU, "list", "-plist"]:
            return 0, LIST_XML.encode(), b""
        if argv[:3] == [DU, "info", "-plist"]:
            d = self.root if argv[3] == "/" else self.info.get(argv[3])
            if d is None:
                return 1, b"", f"Could not find disk: {argv[3]}".encode()
            return 0, plistlib.dumps(d), b""
        verb = argv[1] if argv[0] == DU else argv[0]
        if verb in self.on:
            return self.on[verb](argv)
        return 0, b"done", b""

    def mutating(self):
        return [c for c in self.calls if not (c[0] == DU and c[1] in ("list", "info"))]


def bk(fake=None, admin=False, devnums=None):
    fake = fake or FakeMac()
    return storage_mac.DiskUtil(runner=fake, admin=admin, devnums=devnums or {}), fake


def ctx(dry=False, lines=None):
    return Ctx(log=(lines.append if lines is not None else (lambda m: None)), dry_run=dry)


class ListGuardTest(unittest.TestCase):
    def test_lists_only_removable(self):
        b, fake = bk()
        ds = {d["drive"]: d for d in storage_mac.list_removable(b)}
        self.assertEqual(set(ds), {"disk4", "disk6", "disk7"})      # not the internal SSD, not the disk image
        self.assertFalse(any(c[-1] in ("disk0s1", "disk0s2", "disk0s3", "disk9s1") for c in fake.calls),
                         "partitions of refused disks aren't even read")
        self.assertIn([DU, "list", "-plist", "physical"], fake.calls)
        sd = ds["disk4"]
        self.assertEqual((sd["device"], sd["bus"], sd["media"], sd["partition_table"], sd["confirm_token"]),
                         ("/dev/disk4", "sdio", "flash_sdxc", "dos", SD_TOKEN))
        self.assertEqual(sd["label"], "SDXC Card 64 GB SDXC card")
        self.assertTrue(sd["media_removable"])                        # a card: the GUI's card_kind says "card"
        (v,) = sd["volumes"]
        self.assertEqual((v["block"], v["device"], v["fstype"], v["label"], v["partition"], v["offset"]),
                         ("disk4s1", "/dev/disk4s1", "exfat", "EOS_DIGITAL", 1, 16777216))
        self.assertEqual(v["mounts"], ["/Volumes/EOS_DIGITAL"])
        st = ds["disk6"]
        self.assertEqual((st["media"], st["media_removable"], st["label"]), ("thumb", False, "Ultra USB 3.0 16 GB USB stick"))
        self.assertEqual((st["volumes"][0]["fstype"], st["volumes"][0]["version"], st["volumes"][0]["mounts"],
                          st["volumes"][0]["read_only"]), ("vfat", "FAT32", [], False))

    def test_every_action_refuses_system_disks(self):
        with tmpdir("gm-st-") as td:
            img = Path(td) / "x.img"
            img.write_bytes(b"\0" * 4096)
            for target in ("disk0", "/dev/disk0", "/dev/rdisk0", "disk0s2", "disk3", "disk3s1s1", "disk9", "disk9s1",
                           "/Volumes/INSTALLER"):
                for dry in (True, False):
                    b, fake = bk()
                    c = ctx(dry)
                    for fn in (lambda: storage_mac.mount(c, target, b=b), lambda: storage_mac.unmount(c, target, b=b),
                               lambda: storage_mac.eject(c, target, b=b),
                               lambda: storage_mac.check_filesystem(c, target, unmount_first=True, b=b),
                               lambda: storage_mac.repair_filesystem(c, target, confirm=target, b=b),
                               lambda: storage_mac.format_card(c, target, confirm=target, b=b),
                               lambda: storage_mac.format_card(c, target, partition_table=False, confirm=target, b=b),
                               lambda: storage_mac.backup_image(c, target, Path(td) / "o.img", b=b),
                               lambda: storage_mac.restore_image(c, target, img, confirm=target, b=b)):
                        with self.assertRaises(BadInput, msg=target) as cm:
                            fn()
                        self.assertIn("refusing", str(cm.exception), target)
                    self.assertEqual(fake.mutating(), [], target)

    def test_reasons(self):
        snap = storage_mac.Snapshot(bk()[0])
        self.assertEqual(snap.refusal("disk0"), "internal disk")
        self.assertIn("disk image", snap.refusal("disk9"))
        snap.add_disk("disk3")
        self.assertIn("not a physical disk", snap.refusal("disk3"))

    def test_booted_from_the_external_ssd(self):
        root = dict(ROOT, APFSPhysicalStores=[{"APFSPhysicalStore": "disk7s2"}], ParentWholeDisk="disk8",
                    APFSContainerReference="disk8", DeviceIdentifier="disk8s1s1")
        b, _ = bk(FakeMac(root=root))
        self.assertNotIn("disk7", [d["drive"] for d in storage_mac.list_removable(b)])
        self.assertIn("running macOS", storage_mac.Snapshot(b).refusal("disk7"))

    def test_system_mount_and_devnum(self):
        info = copy.deepcopy(INFO)
        info["disk6s1"]["MountPoint"] = "/System/Volumes/Data"
        self.assertNotIn("disk6", [d["drive"] for d in storage_mac.list_removable(bk(FakeMac(info))[0])])
        b, _ = bk(devnums={"system": {0x1000004}, "disk4s1": 0x1000004})
        self.assertNotIn("disk4", [d["drive"] for d in storage_mac.list_removable(b)])

    def test_internal_without_removable_media_refused(self):
        info = copy.deepcopy(INFO)
        info["disk4"]["RemovableMedia"] = False                      # internal + SD bus but not removable media
        self.assertNotIn("disk4", [d["drive"] for d in storage_mac.list_removable(bk(FakeMac(info))[0])])
        info = copy.deepcopy(INFO)
        del info["disk6"]["VirtualOrPhysical"]                       # unknown: refused (fail closed)
        self.assertNotIn("disk6", [d["drive"] for d in storage_mac.list_removable(bk(FakeMac(info))[0])])

    def test_no_root_info_means_nothing(self):
        fake = FakeMac()
        fake.root = None
        fake.info.pop("/", None)
        b = storage_mac.DiskUtil(runner=lambda a, t: (1, b"", b"boom") if a[-1] == "/" else fake(a, t), devnums={})
        with self.assertRaises(BadInput):
            storage_mac.list_removable(b)

    def test_unknown_target(self):
        with self.assertRaises(BadInput):
            storage_mac.mount(ctx(), "disk42", b=bk()[0])
        with self.assertRaises(BadInput):
            storage_mac.mount(ctx(), "disk4; rm -rf /", b=bk()[0])


class MountEjectTest(unittest.TestCase):
    def test_mount_unmount_eject(self):
        fake = FakeMac()

        def mounted(argv):
            fake.info["disk6s1"]["MountPoint"] = "/Volumes/PHOTOS"
            return 0, b"Volume PHOTOS on disk6s1 mounted", b""
        fake.on["mount"] = mounted
        b, _ = bk(fake)
        self.assertEqual(storage_mac.mount(ctx(), "/dev/disk6s1", b=b), "/Volumes/PHOTOS")
        self.assertEqual(fake.mutating(), [[DU, "mount", "disk6s1"]])
        self.assertEqual(storage_mac.mount(ctx(), "disk4", b=b), "/Volumes/EOS_DIGITAL")     # already mounted
        self.assertEqual(storage_mac.unmount(ctx(), "disk4", b=b), 1)
        self.assertEqual(storage_mac.unmount(ctx(), "/Volumes/EOS_DIGITAL", b=b), 1)
        r = storage_mac.eject(ctx(), "disk4", b=b)
        self.assertEqual(fake.mutating()[1:], [[DU, "unmountDisk", "/dev/disk4"], [DU, "unmount", "disk4s1"],
                                               [DU, "eject", "/dev/disk4"]])
        self.assertEqual((r["steps"], r["commands"]), (["Eject"], ["/usr/sbin/diskutil eject /dev/disk4"]))

    def test_dry_run_runs_nothing(self):
        b, fake = bk()
        lines = []
        self.assertIsNone(storage_mac.mount(ctx(True, lines), "disk6s1", b=b))
        storage_mac.unmount(ctx(True, lines), "disk4", b=b)
        storage_mac.eject(ctx(True, lines), "disk4", b=b)
        self.assertEqual(fake.mutating(), [])
        self.assertIn("[dry-run] would run: /usr/sbin/diskutil eject /dev/disk4", lines)


class FormatTest(unittest.TestCase):
    def setUp(self):
        self.td = tmpdir("gm-st-home-")
        self.home = self.td.__enter__()
        self.env = mock.patch.dict(os.environ, {"GADGETRY_HOME": self.home})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.td.__exit__(None, None, None)

    def test_preview_exfat_and_fat32_by_size(self):
        b, fake = bk()
        lines = []
        r = storage_mac.format_card(ctx(True, lines), "disk4", label="Trip 2026", b=b)
        self.assertEqual((r["fstype"], r["label"]), ("exfat", "Trip 2026"))
        self.assertEqual(r["steps"], ["/usr/sbin/diskutil eraseDisk ExFAT 'Trip 2026' MBR /dev/disk4"])
        self.assertTrue(any("confirm token 'disk4'" in ln for ln in lines))
        r = storage_mac.format_card(ctx(True), "/dev/disk6", label="photos", b=b)
        self.assertEqual((r["fstype"], r["label"]), ("vfat", "PHOTOS"))
        self.assertEqual(r["steps"], ["/usr/sbin/diskutil eraseDisk FAT32 PHOTOS MBR /dev/disk6"])
        r = storage_mac.format_card(ctx(True), "disk6s1", partition_table=False, b=b)
        self.assertEqual(r["steps"], ["/usr/sbin/diskutil eraseVolume FAT32 UNTITLED disk6s1"])
        r = storage_mac.format_card(ctx(True), "disk4", fstype="vfat", b=b)
        self.assertTrue(any("4 GB" in p for p in r["problems"]))
        for bad in (dict(label="TOO LONG LABEL"), dict(label="A:B"), dict(fstype="ntfs")):
            with self.assertRaises(BadInput):
                storage_mac.format_card(ctx(True), "disk6", b=b, **bad)
        with self.assertRaises(BadInput):
            storage_mac.format_card(ctx(True), "disk6s1", b=b)               # new table needs the whole disk
        self.assertEqual(fake.mutating(), [])

    def test_quoting(self):
        b, fake = bk()
        r = storage_mac.format_card(ctx(True), "disk4", label="a'b $x;", b=b)
        self.assertEqual(shlex.split(r["steps"][0]), [DU, "eraseDisk", "ExFAT", "a'b $x;", "MBR", "/dev/disk4"])
        storage_mac.format_card(ctx(), "disk4", label="a'b $x;", confirm=SD_TOKEN, b=b)
        self.assertEqual(fake.mutating(), [[DU, "eraseDisk", "ExFAT", "a'b $x;", "MBR", "/dev/disk4"]])

    def test_live_needs_token_and_logs_final(self):
        b, fake = bk()
        for tok in (None, "wrong", "disk6"):
            with self.assertRaises(BadInput):
                storage_mac.format_card(ctx(), "disk4", label="CARD", confirm=tok, b=b)
        self.assertEqual(fake.mutating(), [])
        storage_mac.format_card(ctx(), "disk4", label="CARD", confirm=SD_TOKEN, b=b)
        self.assertEqual(fake.mutating(), [[DU, "eraseDisk", "ExFAT", "CARD", "MBR", "/dev/disk4"]])
        log = list(Path(self.home).glob("devices/*/undo.jsonl"))
        self.assertEqual(len(log), 1)
        self.assertIn('"reversible": false', log[0].read_text())

    def test_another_card_under_the_same_disk_number_is_refused(self):
        b, fake = bk()                                   # macOS reuses disk numbers, so the token "disk4" can't tell
        pv = storage_mac.format_card(ctx(True), "disk4", label="CARD", b=b)
        fake.info["disk4s1"]["VolumeUUID"] = "00000000-0000-3000-8000-00000000CCCC"
        with self.assertRaises(BadInput) as cm:
            storage_mac.format_card(ctx(), "disk4", label="CARD", confirm=SD_TOKEN, expect=pv["card_id"], b=b)
        self.assertIn("isn't the one you confirmed", str(cm.exception))
        pv = storage_mac.repair_filesystem(ctx(True), "disk4s1", b=b)
        fake.info["disk4s1"]["VolumeUUID"] = "00000000-0000-3000-8000-00000000DDDD"
        with self.assertRaises(BadInput):
            storage_mac.repair_filesystem(ctx(), "disk4s1", confirm=SD_TOKEN, expect=pv["card_id"], b=b)
        self.assertEqual(fake.mutating(), [])

    def test_read_only_card(self):
        info = copy.deepcopy(INFO)
        info["disk4"].update(WritableMedia=False, ReadOnlyMedia=True)
        with self.assertRaises(BadInput):
            storage_mac.format_card(ctx(), "disk4", confirm=SD_TOKEN, b=bk(FakeMac(info))[0])


class CheckTest(unittest.TestCase):
    def test_check_and_repair(self):
        b, fake = bk()
        self.assertIn("unmount", storage_mac.check_filesystem(ctx(), "disk4s1", b=b)["reason"])
        self.assertEqual(storage_mac.check_filesystem(ctx(), "disk4s1", unmount_first=True, b=b),
                         {"checked": True, "consistent": True})
        self.assertEqual(fake.mutating(), [[DU, "unmount", "disk4s1"], [DU, "verifyVolume", "disk4s1"]])
        fake.on["verifyVolume"] = lambda a: (1, b"File system check exit code is 8.\n",
                                             b"Error: -69845: File system verify or repair failed.")
        self.assertFalse(storage_mac.check_filesystem(ctx(), "disk6s1", b=b)["consistent"])
        fake.on["verifyVolume"] = lambda a: (1, b"", b"Error: -69877: Couldn't open device")
        with self.assertRaises(BadInput):
            storage_mac.check_filesystem(ctx(), "disk6s1", b=b)
        n = len(fake.mutating())
        r = storage_mac.repair_filesystem(ctx(True), "disk4s1", b=b)
        self.assertEqual(r["steps"], ["/usr/sbin/diskutil unmount disk4s1", "/usr/sbin/diskutil repairVolume disk4s1"])
        with self.assertRaises(BadInput):
            storage_mac.repair_filesystem(ctx(), "disk4s1", b=b)
        self.assertEqual(len(fake.mutating()), n)
        self.assertTrue(storage_mac.repair_filesystem(ctx(), "disk6s1", confirm="disk6", b=b)["repaired"])
        self.assertEqual(fake.mutating()[-1], [DU, "repairVolume", "disk6s1"])


def _unapplescript(argv):
    """Undo the AppleScript literal of an osascript argv -> the /bin/sh script inside."""
    m = re.fullmatch(r'do shell script "((?:[^"\\]|\\.)*)" with administrator privileges', argv[2])
    return re.sub(r"\\(.)", r"\1", m.group(1))


class ImageTest(unittest.TestCase):
    def tiny(self, data):
        info = copy.deepcopy(INFO)
        info["disk4"].update(Size=len(data), TotalSize=len(data))
        fake = FakeMac(info)

        def dd(argv):
            script = argv[2] if argv[0] == "/bin/sh" else _unapplescript(argv)
            words = shlex.split(script)
            self.assertEqual(words[:2], ["/bin/dd", "if=/dev/rdisk4"])
            if ">" in words:
                Path(words[words.index(">") + 1]).write_bytes(gzip.compress(data))
            else:
                Path(next(w[3:] for w in words if w.startswith("of="))).write_bytes(data)
            return 0, b"", b"1+0 records in"
        fake.on[storage_mac.OSASCRIPT] = dd
        fake.on["/bin/sh"] = dd
        return fake

    def test_backup_quoting_and_hash(self):
        data = os.urandom(65536)
        with tmpdir("gm-img-") as td:
            odd = Path(td) / 'My "cards" $HOME \\ it\'s'
            fake = self.tiny(data)
            b, _ = bk(fake)
            r = storage_mac.backup_image(ctx(True), "disk4", odd / "a.img", b=b)
            self.assertEqual(fake.mutating(), [])
            self.assertFalse(odd.exists())
            argv = shlex.split(r["steps"][0])
            self.assertEqual(argv[:2], [storage_mac.OSASCRIPT, "-e"])
            script = _unapplescript(argv)
            self.assertEqual(shlex.split(script), ["/bin/dd", "if=/dev/rdisk4", f"of={odd}/a.img.part", "bs=4m",
                                                   "conv=notrunc"])
            r = storage_mac.backup_image(ctx(), "disk4", odd / "a.img", b=b)
            self.assertEqual(r["sha256"], hashlib.sha256(data).hexdigest())
            self.assertEqual((odd / "a.img").read_bytes(), data)
            self.assertEqual(sorted(p.name for p in odd.iterdir()), ["a.img", "a.img.json", "a.img.sha256"])
            b2, _ = bk(fake, admin=True)                                # already root: no password prompt
            r = storage_mac.backup_image(ctx(), "disk4", odd / "b.img", compress=True, b=b2)
            self.assertEqual(fake.mutating()[-1][:2], ["/bin/sh", "-c"])
            self.assertEqual(Path(r["path"]).name, "b.img.gz")
            self.assertEqual(r["sha256"], hashlib.sha256(data).hexdigest())

    def test_backup_failures_leave_nothing(self):
        data = os.urandom(8192)
        with tmpdir("gm-img-") as td:
            fake = self.tiny(data)
            fake.on[storage_mac.OSASCRIPT] = lambda a: (1, b"", b"execution error: User canceled. (-128)")
            with self.assertRaises(BadInput) as cm:
                storage_mac.backup_image(ctx(), "disk4", Path(td) / "c.img", b=bk(fake)[0])
            self.assertIn("password prompt", str(cm.exception))
            fake.on[storage_mac.OSASCRIPT] = lambda a: (Path(shlex.split(_unapplescript(a))[2][3:]).write_bytes(b"x" * 10),
                                                        (0, b"", b""))[1]
            with self.assertRaises(BadInput):
                storage_mac.backup_image(ctx(), "disk4", Path(td) / "c.img", b=bk(fake)[0])
            self.assertEqual(list(Path(td).iterdir()), [])

    def test_restore_refused(self):
        with tmpdir("gm-img-") as td:
            img = Path(td) / "x.img"
            img.write_bytes(b"\0" * 512)
            b, fake = bk()
            for dry in (True, False):
                with self.assertRaises(BadInput) as cm:
                    storage_mac.restore_image(ctx(dry), "disk4", img, confirm=SD_TOKEN, b=b)
                self.assertIn("isn't supported on macOS", str(cm.exception))
            self.assertEqual(fake.mutating(), [])


class DispatchTest(unittest.TestCase):
    """storage.py picks the backend; Linux keeps UDisks. The backends keep the Linux call signatures."""

    def test_backend_choice_and_support(self):
        self.assertEqual(storage._backend_name("linux"), "udisks")
        self.assertEqual(storage._backend_name("darwin"), "mac")
        self.assertEqual(storage._backend_name("win32"), "win")
        if os.sys.platform.startswith("linux"):
            self.assertEqual(storage.BACKEND, "udisks")
            self.assertEqual(storage.mount.__module__, "gadgetry.devices.storage")
        self.assertTrue(storage.platform_support("linux")[0])
        self.assertTrue(storage.platform_support("darwin")[0])
        ok, msg = storage.platform_support("win32")
        self.assertTrue(ok)
        self.assertIn("administrator", msg)
        ok, msg = storage.platform_support("freebsd14")
        self.assertFalse(ok)
        self.assertIn("freebsd14", msg)

    def test_same_api(self):
        for mod in (storage_mac, storage_win):
            for name in mod.EXPORTS:
                self.assertTrue(callable(getattr(mod, name)), (mod.__name__, name))
                linux = getattr(storage, name, None)
                if linux is None or not inspect.isfunction(linux):
                    continue
                want = list(inspect.signature(linux).parameters)
                have = list(inspect.signature(getattr(mod, name)).parameters)
                self.assertEqual(have[:len(want)], want, (mod.__name__, name))
            snap_api = {"volume", "drive_info", "token", "refusal", "by_drive"}
            self.assertTrue(snap_api <= set(dir(mod.Snapshot)) | {"by_drive"}, mod.__name__)

    def test_watch_polls_and_stops(self):
        state, calls, timers = ["a"], [], {}
        stop = storage.watch(lambda: calls.append(1), 5, fingerprint=lambda: state[0],
                             timeout_add=lambda s, fn: timers.setdefault(7, (s, fn)) and 7,
                             source_remove=lambda sid: timers.pop(sid))
        secs, tick = timers[7]
        self.assertEqual(secs, 5)
        self.assertTrue(tick())
        self.assertEqual(calls, [])
        state[0] = "b"
        self.assertTrue(tick())
        self.assertTrue(tick())
        self.assertEqual(calls, [1])
        stop()
        self.assertEqual(timers, {})
        if os.sys.platform.startswith("linux"):
            self.assertIsNone(storage.watch(lambda: None))           # Linux: UDisks signals do this
        self.assertIsInstance(storage_mac.fingerprint(), tuple)

    def test_applescript_literal(self):
        self.assertEqual(storage_mac._as_string('a"b\\c'), '"a\\"b\\\\c"')


if __name__ == "__main__":
    unittest.main()
