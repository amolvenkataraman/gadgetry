"""SD cards and USB drives on macOS, through the built-in `diskutil` (its -plist output, parsed with plistlib).

storage.py binds these functions in place of the UDisks ones when it runs on macOS; the API, the dict shapes and
the safety model are the same. Every command goes through one runner, `DiskUtil.runner(argv, timeout)`, which
the tests replace with a fake fed from hand-written plists. Nothing here uses a shell, except the one admin
command of an image backup, built from validated disk ids and shell-quoted paths.

Hard guard (re-read before every action): a disk is only offered when `diskutil list -plist physical` lists it
AND `diskutil info -plist` says VirtualOrPhysical = Physical (disk images and APFS synthesized disks are
Virtual), Internal = false (the one exception: a removable card on the Secure Digital / USB bus, which is how a
card in the Mac's built-in SD slot is reported), it isn't a disk image or OS-internal media, it is removable /
external / on a USB, SD or FireWire bus, and it doesn't hold the running system: not the whole disk, APFS
container or physical store behind `/` (from `diskutil info -plist /`), no volume mounted at / or under
/System/Volumes, and (on a real Mac) no device number equal to that of /, /System/Volumes/Data or the home
folder. If `diskutil info /` fails, nothing is offered.

Commands (diskutil(8), https://keith.github.io/xcode-man-pages/diskutil.8.html): list, info, mount, unmount,
unmountDisk, eject, verifyVolume, repairVolume, eraseDisk FORMAT NAME MBR /dev/diskN, eraseVolume. These need
"ownership" of the disk, which the console user has for external disks, so no sudo. The image backup reads
/dev/rdiskN, which only root can, so it runs `dd` through `osascript -e 'do shell script ... with administrator
privileges'` (Apple TN2065, https://developer.apple.com/library/archive/technotes/tn2065/_index.html): macOS
shows its own password prompt. Restoring an image is refused on macOS (see RESTORE_UNSUPPORTED).
"""
from __future__ import annotations

import gzip
import hashlib
import os
import plistlib
import re
import shlex
import shutil
import subprocess
from pathlib import Path

from ..library import media
from . import storage
from ..common import BadInput, Ctx, safe_name, write_json

DISKUTIL = "/usr/sbin/diskutil"
OSASCRIPT = "/usr/bin/osascript"
IDENT = re.compile(r"^disk\d+(s\d+)*$")
FS_MAP = {"msdos": "vfat", "exfat": "exfat", "hfs": "hfs", "apfs": "apfs", "ntfs": "ntfs"}
FORMAT_NAMES = {"vfat": "FAT32", "exfat": "ExFAT"}             # diskutil eraseDisk personalities
BUS_MAP = {"USB": "usb", "Secure Digital": "sdio", "FireWire": "ieee1394", "Thunderbolt": "thunderbolt",
           "PCI-Express": "pci", "SATA": "sata", "Apple Fabric": "apple-fabric"}
REMOVABLE_BUSES = ("USB", "Secure Digital", "FireWire")
SYSTEM_MOUNT_PREFIXES = ("/System/Volumes/",)
CHECKABLE = ("vfat", "exfat", "hfs", "apfs")
RESTORE_UNSUPPORTED = (
    "restoring an image isn't supported on macOS: writing /dev/rdiskN needs root, and Gadgetry won't run a raw "
    "disk write as root behind a password prompt it can't watch, cancel or tie to this exact card (the disk "
    "number could change while the prompt is open). Restore it with Gadgetry on Linux, or with Disk Utility.")


def default_runner(argv: list[str], timeout: int = 120) -> tuple[int, bytes, bytes]:
    try:
        p = subprocess.run(argv, capture_output=True, timeout=timeout)
    except FileNotFoundError:
        raise BadInput(f"{argv[0]} not found (it is part of macOS)")
    except subprocess.TimeoutExpired:
        raise BadInput(f"{' '.join(argv[:2])} took longer than {timeout} s")
    return p.returncode, p.stdout, p.stderr


def _text(b) -> str:
    return (b or b"").decode("utf-8", "replace").strip() if isinstance(b, (bytes, bytearray)) else str(b or "")


def cmd_text(argv: list[str]) -> str:
    """How a command is shown in Preview and the log: exactly what runs, shell-quoted."""
    return shlex.join(argv)


class DiskUtil:
    """The runner plus the few facts about this Mac the guard needs. Tests pass runner=, admin=, devnums=."""

    def __init__(self, runner=None, *, admin: bool | None = None, devnums: dict | None = None):
        self.runner = runner or default_runner
        self._admin = admin
        self._devnums = devnums                       # tests: {"system": set(), "disk4s1": 123, ...}

    def run(self, argv: list[str], timeout: int = 120, check: bool = True) -> tuple[int, str]:
        rc, out, err = self.runner(list(argv), timeout)
        text = (_text(out) + ("\n" + _text(err) if _text(err) else "")).strip()
        if check and rc != 0:
            raise BadInput(f"{' '.join(Path(a).name if i == 0 else a for i, a in enumerate(argv[:2]))} failed: "
                           f"{text.splitlines()[-1] if text else f'exit status {rc}'}")
        return rc, text

    def plist(self, *args: str) -> dict:
        rc, out, err = self.runner([DISKUTIL, *args], 60)
        if rc != 0:
            raise BadInput(f"diskutil {' '.join(args)} failed: {_text(err) or _text(out) or rc}")
        try:
            return plistlib.loads(out)
        except Exception as e:                          # noqa: BLE001 (any parse failure: refuse, don't guess)
            raise BadInput(f"can't read diskutil {' '.join(args)} output: {e}")

    def is_admin(self) -> bool:
        return self._admin if self._admin is not None else (hasattr(os, "geteuid") and os.geteuid() == 0)

    def system_devnums(self) -> set[int]:
        if self._devnums is not None:
            return set(self._devnums.get("system", ()))
        out = set()
        for p in ("/", "/System/Volumes/Data", str(Path.home())):
            try:
                out.add(os.stat(p).st_dev)
            except OSError:
                pass
        return out

    def devnum(self, ident: str) -> int | None:
        if self._devnums is not None:
            return self._devnums.get(ident)
        try:
            return os.stat("/dev/" + ident).st_rdev
        except OSError:
            return None


_BUS: DiskUtil | None = None


def bus() -> DiskUtil:
    global _BUS
    if _BUS is None:
        _BUS = DiskUtil()
    return _BUS


def is_admin(b=None) -> bool:
    return (b or bus()).is_admin()


def _whole(ident: str | None) -> str:
    m = re.match(r"(disk\d+)", ident or "")
    return m.group(1) if m else ""


def _ident(target: str) -> str | None:
    """'disk4', '/dev/disk4', '/dev/rdisk4s1' -> 'disk4' / 'disk4s1'; anything else -> None."""
    t = (target or "").strip()
    t = t[5:] if t.startswith("/dev/") else t
    t = t[1:] if t.startswith("rdisk") else t
    return t if IDENT.match(t) else None


# ---- model ---------------------------------------------------------------------------------------------------
class Snapshot:
    """One read of `diskutil list -plist physical` plus `diskutil info -plist` of every disk in it (and of the
    partitions of the disks that pass the disk-level guard), and of `/` (what the running system lives on).
    `physical`, not `external physical`: a card in the built-in SD slot is listed as internal."""

    def __init__(self, b: DiskUtil):
        self.bus = b
        root = b.plist("info", "-plist", "/")                       # fails -> BadInput -> nothing is offered
        self.boot = {_whole(root.get(k)) for k in ("DeviceIdentifier", "ParentWholeDisk", "APFSContainerReference")}
        self.boot |= {_whole(s.get("APFSPhysicalStore")) for s in root.get("APFSPhysicalStores") or []}
        self.boot.discard("")
        self.sysdev = b.system_devnums()
        lst = b.plist("list", "-plist", "physical")
        self.drives: dict[str, dict] = {}
        self.info: dict[str, dict] = {}
        self.content: dict[str, str] = {}
        self.by_drive: dict[str, list[str]] = {}
        self.list_mounts: dict[str, str] = {}
        self.listed: set[str] = set()                                # wholes the physical list showed
        for e in lst.get("AllDisksAndPartitions") or []:
            self._add(e)

    def _add(self, e: dict):
        w = e.get("DeviceIdentifier", "")
        if not IDENT.match(w) or w in self.drives:
            return
        self.drives[w] = self.bus.plist("info", "-plist", w)
        self.info[w] = self.drives[w]
        self.listed.add(w)
        self.by_drive[w] = []
        for p in e.get("Partitions") or []:                 # so a mount point names its disk even when refused
            if p.get("MountPoint") and IDENT.match(p.get("DeviceIdentifier", "")):
                self.list_mounts[p["MountPoint"]] = p["DeviceIdentifier"]
        if self._disk_refusal(w):                        # refused anyway: don't read its partitions
            return
        vols = []
        for p in (e.get("Partitions") or []) + (e.get("APFSVolumes") or []):
            pid = p.get("DeviceIdentifier", "")
            if IDENT.match(pid) and _whole(pid) == w:
                self.info[pid] = self.bus.plist("info", "-plist", pid)
                self.content[pid] = p.get("Content", "")
                vols.append(pid)
        if not vols and self.drives[w].get("FilesystemType"):         # no partition map: the disk is the volume
            vols = [w]
        self.by_drive[w] = vols

    def add_disk(self, w: str):
        """A disk the physical list didn't show (a disk image or APFS container named on purpose): read it so
        the guard can say why it is refused."""
        try:
            self.drives[w] = self.info[w] = self.bus.plist("info", "-plist", w)
        except BadInput:
            return
        self.by_drive[w] = []

    def _disk_refusal(self, w: str) -> str | None:
        d = self.drives.get(w)
        if d is None:
            return "not a disk"
        bus_ = d.get("BusProtocol") or ""
        # A card in a Mac's built-in SD slot is reported as Internal; it is the only internal disk allowed: the
        # media is removable and the bus is Secure Digital (or USB, the internal reader of older Macs).
        builtin_card = bool(d.get("RemovableMedia")) and bus_ in ("Secure Digital", "USB")
        if d.get("VirtualOrPhysical") != "Physical":
            return f"not a physical disk ({d.get('VirtualOrPhysical') or 'unknown'}: a disk image or APFS container)"
        if d.get("Internal", True) and not builtin_card:
            return "internal disk"
        if d.get("OSInternalMedia"):
            return "macOS system media"
        if bus_ == "Disk Image" or d.get("SystemImage"):
            return "a disk image"
        if not (d.get("RemovableMediaOrExternalDevice") or d.get("Removable") or d.get("RemovableMedia")
                or d.get("Ejectable") or bus_ in REMOVABLE_BUSES):
            return "fixed (non-removable) disk"
        if w in self.boot:
            return "the running macOS lives on it (boot volume, its APFS container or physical store)"
        return None

    def refusal(self, w: str) -> str | None:
        why = self._disk_refusal(w)
        if why:
            return why
        if w not in self.listed:
            return "not listed by diskutil as a physical disk"
        for p in [w] + self.by_drive[w]:
            i = self.info.get(p, {})
            mp = i.get("MountPoint") or ""
            if mp == "/" or mp.startswith(SYSTEM_MOUNT_PREFIXES):
                return f"holds the system ({mp} is mounted from it)"
            if i.get("SystemImage"):
                return "a disk image"
            if _whole(i.get("APFSContainerReference")) in self.boot:
                return "part of the running system's APFS container"
            n = self.bus.devnum(p)
            if n is not None and n in self.sysdev:
                return "the running system lives on it"
        return None

    def token(self, w: str) -> str:
        """diskutil reports no hardware serial, so the confirm token is the disk's identifier (like the Linux
        fallback, the device): the user types it after checking the label, size and identifier shown."""
        return w

    def size(self, w: str) -> int:
        d = self.drives[w]
        return int(d.get("TotalSize") or d.get("Size") or 0)

    def volume(self, p: str) -> dict:
        i = self.info.get(p, {})
        raw = i.get("FilesystemType") or ""
        fst = FS_MAP.get(raw, raw)
        m = re.search(r"FAT ?(12|16|32)", i.get("FilesystemName") or i.get("FilesystemUserVisibleName") or "")
        mp = i.get("MountPoint") or ""
        whole = self.drives.get(_whole(p), {})
        ro = bool(whole.get("ReadOnlyMedia")) or (bool(mp) and not i.get("WritableVolume", True))
        num = re.search(r"s(\d+)$", p)
        return {"block": p, "device": "/dev/" + p, "fstype": fst, "version": f"FAT{m.group(1)}" if m else "",
                "label": i.get("VolumeName") or "", "uuid": i.get("VolumeUUID") or "",
                "size": int(i.get("TotalSize") or i.get("Size") or 0), "usage": "filesystem" if fst else "",
                "read_only": ro, "mounts": [mp] if mp else [], "mountable": bool(fst),
                "partition": int(num.group(1)) if num else None, "partition_type": self.content.get(p, ""),
                "offset": int(i.get("PartitionMapPartitionOffset") or 0)}

    def drive_info(self, w: str) -> dict:
        d = self.drives[w]
        size = self.size(w)
        name = (d.get("MediaName") or d.get("IORegistryEntryName") or "").strip()
        bus_ = d.get("BusProtocol") or ""
        sd = bus_ == "Secure Digital" or bool(re.search(r"\bSD(HC|XC)?\b", f"{name} {d.get('IORegistryEntryName', '')}"))
        media_ = ("flash_sdxc" if size > storage.SDHC_MAX else "flash_sdhc" if size > 2 * 1000 ** 3 else "flash_sd") \
            if sd else ("thumb" if bus_ == "USB" else "")
        content = d.get("Content") or ""
        return {"drive": w, "block": w, "device": "/dev/" + w, "vendor": "", "model": name, "serial": "",
                "size": size, "bus": BUS_MAP.get(bus_, bus_.lower()), "media": media_, "media_compat": [],
                "media_available": size > 0, "removable": bool(d.get("Removable") or d.get("RemovableMedia")),
                "media_removable": sd and bool(d.get("RemovableMedia", True)),
                "ejectable": bool(d.get("Ejectable", True)), "can_power_off": False, "sibling": "",
                "partition_table": {"FDisk_partition_scheme": "dos", "GUID_partition_scheme": "gpt",
                                    "Apple_partition_scheme": "apm"}.get(content),
                "read_only": bool(d.get("ReadOnlyMedia")) or d.get("WritableMedia") is False,
                "label": storage.describe("", name, size, media_), "confirm_token": self.token(w),
                "volumes": [self.volume(p) for p in self.by_drive.get(w, [])]}


def list_removable(b=None) -> list[dict]:
    """Removable drives with their volumes, same shape as storage.list_removable on Linux."""
    snap = Snapshot(b or bus())
    return [snap.drive_info(w) for w in sorted(snap.drives, key=storage._natural) if snap.refusal(w) is None]


def _resolve(b, target: str) -> tuple[Snapshot, str, str | None]:
    """target: diskN, diskNsM, /dev/(r)diskN[sM] or a mount point. (snapshot, whole disk, volume-or-None) after
    the hard guard."""
    snap = Snapshot(b or bus())
    t = (target or "").strip()
    ident = _ident(t)
    if ident is None and t.startswith("/"):
        real = os.path.realpath(t)
        mounts = {**snap.list_mounts, **{i["MountPoint"]: p for p, i in snap.info.items() if i.get("MountPoint")}}
        ident = next((p for mp, p in mounts.items() if mp == t or os.path.realpath(mp) == real), None)
    if ident is None:
        raise BadInput(f"no such removable drive or volume: {target}")
    w = _whole(ident)
    if w not in snap.drives:
        snap.add_disk(w)
        if w not in snap.drives:
            raise BadInput(f"no such removable drive or volume: {target}")
    why = snap.refusal(w)
    if why:
        raise BadInput(f"refusing to touch {target}: {why}")
    vol = None if ident == w else ident                  # the whole disk: callers pick its volume if they need one
    if vol is not None and vol not in snap.by_drive[w]:
        raise BadInput(f"no such volume on {w}: {target}")
    return snap, w, vol


def _need_volume(snap: Snapshot, w: str, vol: str | None, target: str) -> str:
    if vol is None:
        vols = [p for p in snap.by_drive.get(w, []) if snap.volume(p)["mountable"]]
        if len(vols) != 1:
            raise BadInput(f"{target} has {len(vols)} filesystems; pick one volume")
        vol = vols[0]
    if not snap.volume(vol)["mountable"]:
        raise BadInput(f"{target} has no mountable filesystem")
    return vol


def _do(ctx: Ctx, b: DiskUtil, argv: list[str], timeout: int = 120) -> str:
    """Run (or, in a dry run, only show) one changing command."""
    if ctx.dry_run:
        ctx.log("[dry-run] would run: " + cmd_text(argv))
        return ""
    ctx.log("running: " + cmd_text(argv))
    return b.run(argv, timeout)[1]


# ---- mount / unmount / eject ---------------------------------------------------------------------------------
def mount(ctx: Ctx, target: str, b=None) -> str | None:
    b = b or bus()
    snap, w, vol = _resolve(b, target)
    vol = _need_volume(snap, w, vol, target)
    have = snap.volume(vol)["mounts"]
    if have:
        ctx.log(f"already mounted at {have[0]}")
        return have[0]
    _do(ctx, b, [DISKUTIL, "mount", vol])
    if ctx.dry_run:
        return None
    where = b.plist("info", "-plist", vol).get("MountPoint") or None
    ctx.log(f"mounted /dev/{vol} at {where}")
    return where


def unmount(ctx: Ctx, target: str, b=None) -> int:
    b = b or bus()
    snap, w, vol = _resolve(b, target)
    mounted = [p for p in ([vol] if vol else snap.by_drive.get(w, [])) if snap.volume(p)["mounts"]]
    if mounted:
        _do(ctx, b, [DISKUTIL, "unmount", vol] if vol else [DISKUTIL, "unmountDisk", "/dev/" + w])
    return len(mounted)


def eject(ctx: Ctx, target: str, *, power_off: bool | None = None, b=None) -> dict:
    """`diskutil eject` unmounts every volume, then ejects: a card leaves the reader, a USB stick goes away
    (macOS has no separate power-off; power_off is accepted for API compatibility)."""
    b = b or bus()
    snap, w, _ = _resolve(b, target)
    n = sum(1 for p in snap.by_drive.get(w, []) if snap.volume(p)["mounts"])
    argv = [DISKUTIL, "eject", "/dev/" + w]
    _do(ctx, b, argv)
    if not ctx.dry_run:
        ctx.log(f"ejected {snap.drive_info(w)['label']}")
    return {"unmounted": n, "steps": ["Eject"], "commands": [cmd_text(argv)], "dry_run": ctx.dry_run}


# ---- health ----------------------------------------------------------------------------------------------------
def can(b, what: str, fstype: str) -> tuple[bool, str]:
    if what == "CanCheck":
        return (fstype in CHECKABLE, "" if fstype in CHECKABLE else f"diskutil can't check {fstype or 'this'}")
    if what == "CanFormat":
        return (fstype in FORMAT_NAMES, "" if fstype in FORMAT_NAMES else "format to vfat (FAT32) or exfat")
    return False, f"unknown query {what}"


_ERRORS_FOUND = re.compile(r"(?i)corrupt|needs? (to be )?repair|invalid|errors? (was |were )?found|-69845")


def check_filesystem(ctx: Ctx, target: str, *, unmount_first: bool = False, b=None) -> dict:
    """Read-only `diskutil verifyVolume`. Like on Linux, a mounted volume is unmounted first (only when asked)."""
    b = b or bus()
    snap, w, vol = _resolve(b, target)
    vol = _need_volume(snap, w, vol, target)
    v = snap.volume(vol)
    ok, why = can(b, "CanCheck", v["fstype"])
    if not ok:
        return {"checked": False, "reason": why}
    if v["mounts"]:
        if not unmount_first:
            return {"checked": False, "reason": "unmount it first: a mounted filesystem can't be checked reliably"}
        _do(ctx, b, [DISKUTIL, "unmount", vol])
    argv = [DISKUTIL, "verifyVolume", vol]
    if ctx.dry_run:
        ctx.log("[dry-run] would run: " + cmd_text(argv))
        return {"checked": False, "dry_run": True, "commands": [cmd_text(argv)]}
    ctx.log(f"checking /dev/{vol} ({v['fstype']}), read-only: {cmd_text(argv)}")
    rc, out = b.run(argv, timeout=3600, check=False)
    if rc == 0:
        ctx.log("no errors found")
        return {"checked": True, "consistent": True}
    if _ERRORS_FOUND.search(out):
        ctx.log("the filesystem has errors: back up the files, then repair or reformat it")
        return {"checked": True, "consistent": False, "output": out[-2000:]}
    raise BadInput(f"diskutil verifyVolume failed: {out.splitlines()[-1] if out else rc}")


def repair_filesystem(ctx: Ctx, target: str, *, confirm: str | None = None, expect: str | None = None,
                      b=None) -> dict:
    """`diskutil repairVolume` (may change the filesystem: needs the confirm token; unmounted first)."""
    b = b or bus()
    snap, w, vol = _resolve(b, target)
    vol = _need_volume(snap, w, vol, target)
    v = snap.volume(vol)
    if v["fstype"] not in CHECKABLE:
        raise BadInput(f"diskutil can't repair {v['fstype'] or 'this'} filesystems")
    cid = _check_token(ctx, snap, w, confirm, "repair", "repairing can change or drop damaged files",
                       expect=expect)
    steps = ([[DISKUTIL, "unmount", vol]] if v["mounts"] else []) + [[DISKUTIL, "repairVolume", vol]]
    res = {"steps": [cmd_text(s) for s in steps], "dry_run": ctx.dry_run, "card_id": cid}
    if ctx.dry_run:
        for s in steps:
            ctx.log("[dry-run] would run: " + cmd_text(s))
        return res
    for s in steps[:-1]:
        _do(ctx, b, s)
    ctx.log("running: " + cmd_text(steps[-1]))
    rc, out = b.run(steps[-1], timeout=3600, check=False)
    res.update(repaired=rc == 0, output=out[-2000:])
    ctx.log("repaired" if rc == 0 else f"repair failed: {out.splitlines()[-1] if out else rc}")
    return res


capacity_test = storage.capacity_test                 # file-based on the mount point: works on macOS as is
usage = storage.usage


# ---- destructive -----------------------------------------------------------------------------------------------
def _check_token(ctx: Ctx, snap: Snapshot, w: str, confirm: str | None, what: str, harm: str = "",
                 expect: str | None = None) -> str:
    return storage.check_card(ctx, snap.drive_info(w), confirm, expect, what, "the disk's identifier", harm)


def _undo(info: dict, action: str, steps: list[str], note: str):
    from ..undo import UndoLog
    UndoLog("storage-" + safe_name(info["serial"] or info["device"])).add(
        action, info["label"], [{"op": "diskutil", "step": s} for s in steps], None, detail=info["device"], note=note)


def format_card(ctx: Ctx, target: str, *, label: str = "", fstype: str | None = None,
                partition_table: bool = True, confirm: str | None = None, expect: str | None = None,
                b=None) -> dict:
    """partition_table=True: `diskutil eraseDisk FAT32|ExFAT NAME MBR /dev/diskN` (one MBR partition, the
    whole card). False: `diskutil eraseVolume FAT32|ExFAT NAME diskNsM`. fstype by size like on Linux."""
    b = b or bus()
    snap, w, vol = _resolve(b, target)
    info = snap.drive_info(w)
    if info["read_only"]:
        raise BadInput("the card is read-only (is the lock switch on?)")
    if not info["media_available"]:
        raise BadInput("no card in the reader")
    if partition_table:
        if vol is not None:
            raise BadInput("to create a new partition table pick the whole drive, not a volume")
        size = snap.size(w)
    else:
        vol = _need_volume(snap, w, vol, target)
        size = snap.volume(vol)["size"]
    fstype = fstype or storage.choose_fstype(size)
    if fstype not in FORMAT_NAMES:
        raise BadInput("format to vfat (FAT32) or exfat")
    lab = storage._label(label, fstype)
    name = lab or ("UNTITLED" if fstype == "vfat" else "Untitled")    # diskutil needs a name
    problems = []
    if fstype == "vfat" and size > storage.SDHC_MAX:
        problems.append("note: FAT32 on a card over 32 GB works but can't hold files over 4 GB; cameras expect exFAT")
    if partition_table:
        problems.append("note: diskutil places the partition itself; it isn't aligned to the card's erase block "
                        "the way the SD Association's formatter (and Gadgetry on Linux) does it")
        argv = [DISKUTIL, "eraseDisk", FORMAT_NAMES[fstype], name, "MBR", "/dev/" + w]
    else:
        argv = [DISKUTIL, "eraseVolume", FORMAT_NAMES[fstype], name, vol]
    desc = (f"format {info['label']} ({info['device']}) as {'FAT32' if fstype == 'vfat' else 'exFAT'} labelled "
            f"{name}{', new MBR partition table' if partition_table else ''}")
    cid = _check_token(ctx, snap, w, confirm, "format", expect=expect)
    res = {"steps": [cmd_text(argv)], "dry_run": ctx.dry_run, "problems": problems, "fstype": fstype, "label": lab,
           "card_id": cid}
    if ctx.dry_run:
        ctx.log("[dry-run] would " + desc)
        for s in res["steps"] + problems:
            ctx.log("  " + s)
        return res
    ctx.log(desc + " - erasing everything on it")
    _do(ctx, b, argv, timeout=3600)
    _undo(info, "format", res["steps"], "irreversible: everything that was on the card is gone")
    return res


def _as_string(s: str) -> str:
    """An AppleScript string literal."""
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def admin_argv(b: DiskUtil, script: str) -> list[str]:
    """Run a /bin/sh script as root: directly when already root, else through macOS's own password prompt."""
    if b.is_admin():
        return ["/bin/sh", "-c", script]
    return [OSASCRIPT, "-e", f"do shell script {_as_string(script)} with administrator privileges"]


def backup_image(ctx: Ctx, target: str, dest, *, compress: bool = False, b=None) -> dict:
    """Read the whole card into dest (.img, or .img.gz) with `dd if=/dev/rdiskN` run as root (macOS asks for an
    administrator password), then hash the image and check its size. Read-only for the card. The copy can't be
    cancelled midway (the root dd isn't ours to stop); the partial file is removed on any failure."""
    b = b or bus()
    snap, w, _ = _resolve(b, target)
    info = snap.drive_info(w)
    if not info["media_available"]:
        raise BadInput("no card in the reader")
    size = snap.size(w)
    dest = Path(dest).expanduser()
    if compress and not dest.name.endswith(".gz"):
        dest = dest.with_name(dest.name + ".gz")
    if dest.exists():
        raise BadInput(f"{dest} already exists")
    if not ctx.dry_run:
        dest.parent.mkdir(parents=True, exist_ok=True)
    free = shutil.disk_usage(dest.parent if dest.parent.exists() else Path.home()).free
    if not compress and size > free:
        raise BadInput(f"not enough space for the image: needs {media._h(size)}, {media._h(free)} free")
    part = dest.with_name(dest.name + ".part")
    raw = "/dev/r" + w                                 # w matched IDENT: safe in a shell command
    script = (f"/bin/dd if={raw} bs=4m | /usr/bin/gzip -3 > {shlex.quote(str(part))}" if compress else
              f"/bin/dd if={raw} of={shlex.quote(str(part))} bs=4m conv=notrunc")
    argv = admin_argv(b, script)
    res = {"path": str(dest), "size": size, "compressed": compress, "dry_run": ctx.dry_run, "cancelled": False,
           "steps": [cmd_text(argv), f"sha256 of the {media._h(size)} read back from {dest.name}"]}
    if ctx.dry_run:
        ctx.log(f"[dry-run] would read {info['label']} ({media._h(size)}) into {dest} as root:")
        ctx.log("  " + res["steps"][0])
        return res
    try:
        part.touch(exist_ok=False)                     # ours: root writes into it, so it stays the user's file
        ctx.log(f"reading {info['label']} ({media._h(size)}); macOS asks for an administrator password. "
                "This can't be cancelled midway.")
        rc, out = b.run(argv, timeout=24 * 3600, check=False)
        if rc != 0:
            if "-128" in out:
                raise BadInput("cancelled at the password prompt; nothing was read")
            raise BadInput(f"reading the card failed: {out.splitlines()[-1] if out else rc}"
                           + (" (allow Full Disk Access, or save the image outside a protected folder)"
                              if "not permitted" in out else ""))
        h, done = hashlib.sha256(), 0
        with (gzip.open(part, "rb") if compress else open(part, "rb")) as f:
            while chunk := f.read(4 * storage.MIB):
                h.update(chunk)
                done += len(chunk)
        if done != size:
            raise BadInput(f"read {done} of {size} bytes: the card or reader stopped early")
        os.replace(part, dest)
    except BaseException:
        part.unlink(missing_ok=True)
        raise
    res["sha256"] = h.hexdigest()
    write_json(dest.with_name(dest.name + ".json"), storage._image_meta(info, size, res["sha256"], compress))
    dest.with_name(dest.name + ".sha256").write_text(f"{res['sha256']}  (raw image data) {dest.name}\n")
    ctx.log(f"image saved: {dest} (sha256 of the card data {res['sha256'][:16]}...)")
    return res


def restore_image(ctx: Ctx, target: str, image, *, confirm: str | None = None, expect: str | None = None,
                  verify: bool = True, b=None) -> dict:
    """Refused on macOS (RESTORE_UNSUPPORTED). The guard still runs first, so a system disk is reported as such."""
    _resolve(b or bus(), target)
    raise BadInput(RESTORE_UNSUPPORTED)


# ---- hotplug and support ---------------------------------------------------------------------------------------
def fingerprint() -> tuple:
    """Cheap, in-process: the disk nodes in /dev and the folders in /Volumes. Changes when a card or stick is
    attached, removed, mounted or unmounted. No diskutil call (storage.watch polls this every few seconds)."""
    try:
        devs = tuple(sorted(n for n in os.listdir("/dev") if IDENT.match(n)))
    except OSError:
        devs = ()
    try:
        vols = tuple(sorted(os.listdir("/Volumes")))
    except OSError:
        vols = ()
    return devs, vols


def support() -> tuple[bool, str]:
    return True, ("macOS: cards and USB drives through diskutil (built in). Image backups ask for an administrator "
                  "password; restoring images isn't supported on macOS.")


EXPORTS = ("bus", "can", "Snapshot", "list_removable", "_resolve", "mount", "unmount", "eject", "check_filesystem",
           "repair_filesystem", "format_card", "backup_image", "restore_image", "usage", "capacity_test",
           "fingerprint", "is_admin")
