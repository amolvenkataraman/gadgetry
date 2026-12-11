"""SD cards and USB drives on Windows, through the built-in PowerShell Storage module (Get-Disk, Get-Partition,
Get-Volume, Format-Volume, ...) with ConvertTo-Json output.

storage.py binds these functions in place of the UDisks ones on Windows; the API, the dict shapes and the safety
model are the same. Every command goes through one runner, `PowerShell.runner(argv, timeout)` (by default
subprocess.run with common.NO_WINDOW, so no console window flashes), which the tests replace with a fake.

Hard guard (re-read before every action): a disk is refused when it IsBoot or IsSystem, holds a boot or system
partition, holds the Windows folder (%windir%) or a page file, is offline, sits on a RAID / Storage Spaces /
virtual (VHD) / SAN bus, or sits on any other non-removable bus (NVMe, SATA, ATA, SCSI, ...) unless every volume
on it is a Removable drive. USB, SD, MMC and 1394 disks pass this bus test. Destructive scripts start by
checking that disk N still has the serial and size the guard just approved and still isn't a boot/system disk.

Docs: MSFT_Disk (BusType, IsBoot, IsSystem, ...) https://learn.microsoft.com/windows-hardware/drivers/storage/msft-disk ;
Format-Volume https://learn.microsoft.com/powershell/module/storage/format-volume ; Repair-Volume
https://learn.microsoft.com/powershell/module/storage/repair-volume ; chkdsk (exit codes, /scan is NTFS only,
needs Administrators) https://learn.microsoft.com/windows-server/administration/windows-commands/chkdsk ;
FolderItem.InvokeVerb https://learn.microsoft.com/windows/win32/shell/folderitem-invokeverb ; raw-disk write
rules https://learn.microsoft.com/previous-versions/windows/hardware/design/dn653576(v=vs.85) .
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

from ..library import media
from . import storage
from ..common import NO_WINDOW, BadInput, Ctx, safe_name, write_json

SYSROOT = os.environ.get("SystemRoot") or r"C:\Windows"
POWERSHELL = os.path.join(SYSROOT, "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
CHKDSK = os.path.join(SYSROOT, "System32", "chkdsk.exe")
BUS_NAMES = {0: "Unknown", 1: "SCSI", 2: "ATAPI", 3: "ATA", 4: "1394", 5: "SSA", 6: "Fibre Channel", 7: "USB",
             8: "RAID", 9: "iSCSI", 10: "SAS", 11: "SATA", 12: "SD", 13: "MMC", 14: "Virtual",
             15: "File Backed Virtual", 16: "Storage Spaces", 17: "NVMe", 18: "SCM", 19: "UFS"}
REMOVABLE_BUSES = ("USB", "SD", "MMC", "1394")
NEVER_BUSES = ("RAID", "Storage Spaces", "Virtual", "File Backed Virtual", "iSCSI", "Fibre Channel", "SAS", "SCM")
DRIVE_TYPES = {0: "Unknown", 1: "Invalid", 2: "Removable", 3: "Fixed", 4: "Remote", 5: "CD-ROM", 6: "RAM"}
FS_MAP = {"FAT32": ("vfat", "FAT32"), "FAT": ("vfat", "FAT16"), "EXFAT": ("exfat", ""), "NTFS": ("ntfs", ""),
          "REFS": ("refs", "")}
FORMAT_NAMES = {"vfat": "FAT32", "exfat": "exFAT"}
CARD_HINT = re.compile(r"\b(SD|SDHC|SDXC|MMC|CF|card ?reader|STORAGE DEVICE)\b", re.I)   # multi-card readers
ADMIN_HINT = "start Gadgetry with Run as administrator"
RESTORE_UNSUPPORTED = (
    "restoring an image isn't supported on Windows yet: Windows only lets a program write a disk's sectors while "
    "every volume on it is locked and dismounted for the whole write (FSCTL_LOCK_VOLUME / FSCTL_DISMOUNT_VOLUME), "
    "and that path hasn't been tested on real hardware, so Gadgetry refuses rather than risk a half-written card. "
    "Restore it with Gadgetry on Linux.")
LIST_SCRIPT = "\n".join((
    "$ErrorActionPreference = 'Stop'",
    "[Console]::OutputEncoding = [Text.Encoding]::UTF8",
    "$disks = @(Get-Disk | Select-Object Number, FriendlyName, Manufacturer, Model, SerialNumber, Size, BusType, "
    "IsBoot, IsSystem, IsOffline, IsReadOnly, PartitionStyle, LogicalSectorSize, OperationalStatus)",
    "$parts = @(Get-Partition | Select-Object DiskNumber, PartitionNumber, DriveLetter, Offset, Size, Type, MbrType, "
    "GptType, IsBoot, IsSystem, IsActive, AccessPaths)",
    "$vols = @(Get-Volume | Select-Object DriveLetter, FileSystem, FileSystemLabel, Size, SizeRemaining, DriveType, "
    "UniqueId, Path)",
    "$pf = @(Get-CimInstance Win32_PageFileUsage -ErrorAction SilentlyContinue | ForEach-Object { $_.Name })",
    "[pscustomobject]@{ disks = $disks; partitions = $parts; volumes = $vols; windir = $env:windir; "
    "pagefiles = $pf } | ConvertTo-Json -Depth 4 -Compress"))


def ps_argv(script: str) -> list[str]:
    return [POWERSHELL, "-NoProfile", "-NonInteractive", "-Command", script]


def psq(s) -> str:
    """A PowerShell single-quoted string. PowerShell also treats the curly single quotes as quote characters, so
    those are doubled too."""
    return "'" + re.sub("(['\u2018\u2019\u201a\u201b])", r"\1\1", str(s)) + "'"


def default_runner(argv: list[str], timeout: int = 120) -> tuple[int, bytes, bytes]:
    try:
        p = subprocess.run(argv, capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL, **NO_WINDOW)
    except FileNotFoundError:
        raise BadInput(f"{argv[0]} not found (it is part of Windows)")
    except subprocess.TimeoutExpired:
        raise BadInput(f"{Path(argv[0]).name} took longer than {timeout} s")
    return p.returncode, p.stdout, p.stderr


def _text(b) -> str:
    if isinstance(b, (bytes, bytearray)):
        b = bytes(b)
        return (b.decode("utf-8-sig") if b.startswith(b"\xef\xbb\xbf") else b.decode("utf-8", "replace")).strip()
    return str(b or "").strip()


def _windows_admin() -> bool:
    try:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:                                   # noqa: BLE001 (not Windows, or no shell32: not admin)
        return False


class PowerShell:
    """The runner plus the few facts about this PC the guard needs. Tests pass runner=, admin=, open_raw=, env=."""

    def __init__(self, runner=None, *, admin: bool | None = None, open_raw=None, env: dict | None = None):
        self.runner = runner or default_runner
        self._admin = admin
        self._open_raw = open_raw
        self.env = os.environ if env is None else env

    def run(self, argv: list[str], timeout: int = 120, check: bool = True) -> tuple[int, str]:
        rc, out, err = self.runner(list(argv), timeout)
        text, etext = _text(out), _text(err)
        if check and rc != 0:
            msg = (etext or text).splitlines()
            raise BadInput(f"{Path(argv[0]).name} failed: {_ps_error(msg) if msg else f'exit status {rc}'}"
                           + (f" ({ADMIN_HINT})" if "Access" in etext and "denied" in etext else ""))
        return rc, (text + ("\n" + etext if etext else "")).strip()

    def ps(self, script: str, timeout: int = 120, check: bool = True) -> tuple[int, str]:
        return self.run(ps_argv(script), timeout, check)

    def json(self, script: str):
        rc, out, err = self.runner(ps_argv(script), 120)
        if rc != 0:
            raise BadInput("PowerShell's Storage module didn't answer: " + _ps_error((_text(err) or _text(out)
                                                                                     or str(rc)).splitlines()))
        try:
            return json.loads(_text(out) or "null")
        except ValueError as e:
            raise BadInput(f"can't read the disk list from PowerShell: {e}")

    def is_admin(self) -> bool:
        return self._admin if self._admin is not None else _windows_admin()

    def open_raw(self, path: str):
        """Raw read of \\\\.\\PhysicalDriveN (unbuffered: every read is a whole number of sectors)."""
        if self._open_raw:
            return self._open_raw(path)
        return open(path, "rb", buffering=0)

    def windir_letters(self) -> set[str]:
        return {_letter(str(self.env.get(k) or "")[:1]) for k in ("SystemDrive", "SystemRoot", "windir", "WINDIR")} - {""}


def _ps_error(lines: list[str]) -> str:
    """The useful line of a PowerShell error record (skip the 'At line:1 char:...' position noise)."""
    keep = [ln.strip() for ln in lines if ln.strip() and not re.match(r"^(At line|\+|CategoryInfo|FullyQualified)",
                                                                       ln.strip())]
    return (keep or [ln.strip() for ln in lines if ln.strip()] or ["unknown error"])[0]


_BUS: PowerShell | None = None


def bus() -> PowerShell:
    global _BUS
    if _BUS is None:
        _BUS = PowerShell()
    return _BUS


def is_admin(b=None) -> bool:
    return (b or bus()).is_admin()


def _as_list(v) -> list:
    """ConvertTo-Json turns a one-element array into a bare object in some places; accept both."""
    return [] if v is None else v if isinstance(v, list) else [v]


def _letter(v) -> str:
    """DriveLetter as JSON: "E", "\\u0000" (none) or a char code."""
    if isinstance(v, int):
        v = chr(v) if v else ""
    s = str(v or "").strip("\x00 \\:")
    return s.upper() if len(s) == 1 and s.isalpha() else ""


def _enum(v, names: dict) -> str:
    if isinstance(v, int):
        return names.get(v, str(v))
    s = str(v or "")
    return names.get(int(s), s) if s.isdigit() else s


def _bool(v) -> bool:
    return v is True or str(v).lower() == "true"


# ---- model ---------------------------------------------------------------------------------------------------
class Snapshot:
    """One read of Get-Disk, Get-Partition and Get-Volume (one PowerShell call), plus %windir% and the page files."""

    def __init__(self, b: PowerShell):
        self.bus = b
        data = b.json(LIST_SCRIPT) or {}
        self.disks = {f"PhysicalDrive{int(d['Number'])}": d for d in _as_list(data.get("disks"))}
        vols = {}
        for v in _as_list(data.get("volumes")):
            for key in (v.get("Path"), v.get("UniqueId")):
                if key:
                    vols[str(key).lower()] = v
        self.parts: dict[str, tuple[dict, dict | None]] = {}
        self.by_drive: dict[str, list[str]] = {k: [] for k in self.disks}
        for p in _as_list(data.get("partitions")):
            k = f"PhysicalDrive{int(p['DiskNumber'])}"
            if k not in self.disks:
                continue
            vid = f"{k}-Partition{int(p['PartitionNumber'])}"
            vol = next((vols[str(a).lower()] for a in _as_list(p.get("AccessPaths")) if str(a).lower() in vols), None)
            self.parts[vid] = (p, vol)
            self.by_drive[k].append(vid)
        for k in self.by_drive:
            self.by_drive[k].sort(key=storage._natural)
        self.windir = b.windir_letters() | ({_letter(str(data.get("windir") or "")[:1])} - {""})
        self.pagefile = {_letter(str(p)[:1]) for p in _as_list(data.get("pagefiles"))} - {""}

    def number(self, k: str) -> int:
        return int(self.disks[k]["Number"])

    def letters(self, k: str) -> set[str]:
        return {x for vid in self.by_drive.get(k, []) if (x := self.letter(vid))}

    def letter(self, vid: str) -> str:
        p, v = self.parts[vid]
        return _letter(p.get("DriveLetter")) or _letter((v or {}).get("DriveLetter"))

    def refusal(self, k: str) -> str | None:
        d = self.disks.get(k)
        if d is None:
            return "not a disk"
        if _bool(d.get("IsBoot")) or _bool(d.get("IsSystem")):
            return "the Windows boot/system disk"
        for vid in self.by_drive.get(k, []):
            p = self.parts[vid][0]
            if _bool(p.get("IsBoot")) or _bool(p.get("IsSystem")):
                return "holds a boot or system partition"
        letters = self.letters(k)
        if letters & self.windir:
            return f"holds the Windows folder ({sorted(letters & self.windir)[0]}:)"
        if letters & self.pagefile:
            return f"holds a page file ({sorted(letters & self.pagefile)[0]}:)"
        if _bool(d.get("IsOffline")):
            return "offline (Windows has switched it off; bring it online in Disk Management first)"
        bus_ = _enum(d.get("BusType"), BUS_NAMES)
        if bus_ in NEVER_BUSES:
            return f"a {bus_} disk"
        if bus_ not in REMOVABLE_BUSES:
            types = [_enum((v or {}).get("DriveType"), DRIVE_TYPES) for _, v in
                     (self.parts[vid] for vid in self.by_drive.get(k, []))]
            if not types or any(t != "Removable" for t in types):
                return f"internal (non-removable) {bus_} disk"
        return None

    def token(self, k: str) -> str:
        return str(self.disks[k].get("SerialNumber") or "").strip() or k

    def volume(self, vid: str) -> dict:
        p, v = self.parts[vid]
        v = v or {}
        k = vid.split("-")[0]
        fst, ver = FS_MAP.get(str(v.get("FileSystem") or "").upper(), (str(v.get("FileSystem") or "").lower(), ""))
        letter = self.letter(vid)
        mbr = p.get("MbrType")
        guid = re.search(r"\{([0-9a-fA-F-]+)\}", str(v.get("UniqueId") or v.get("Path") or ""))
        return {"block": vid, "device": f"{letter}:" if letter else str(v.get("Path") or vid), "fstype": fst,
                "version": ver, "label": v.get("FileSystemLabel") or "", "uuid": guid.group(1) if guid else "",
                "size": int(p.get("Size") or v.get("Size") or 0), "usage": "filesystem" if fst else "",
                "read_only": _bool(self.disks[k].get("IsReadOnly")), "mounts": [f"{letter}:\\"] if letter else [],
                "mountable": bool(fst), "partition": int(p["PartitionNumber"]),
                "partition_type": f"0x{int(mbr):02x}" if isinstance(mbr, int) and mbr else str(p.get("GptType")
                                                                                               or p.get("Type") or ""),
                "offset": int(p.get("Offset") or 0)}

    def drive_info(self, k: str) -> dict:
        d = self.disks[k]
        size = int(d.get("Size") or 0)
        bus_ = _enum(d.get("BusType"), BUS_NAMES)
        vendor = str(d.get("Manufacturer") or "").strip()
        model = str(d.get("Model") or d.get("FriendlyName") or "").strip()
        card = bus_ in ("SD", "MMC") or bool(CARD_HINT.search(f"{model} {d.get('FriendlyName') or ''}"))
        media_ = ("flash_sdxc" if size > storage.SDHC_MAX else "flash_sdhc" if size > 2 * 1000 ** 3 else "flash_sd") \
            if card else ("thumb" if bus_ == "USB" else "")
        vols = [self.volume(vid) for vid in self.by_drive.get(k, [])]
        removable_vol = any(_enum((v or {}).get("DriveType"), DRIVE_TYPES) == "Removable"
                            for _, v in (self.parts[vid] for vid in self.by_drive.get(k, [])))
        return {"drive": k, "block": k, "device": "\\\\.\\" + k, "vendor": vendor, "model": model,
                "serial": str(d.get("SerialNumber") or "").strip(), "size": size,
                "bus": {"USB": "usb", "SD": "sdio", "MMC": "mmc", "1394": "ieee1394"}.get(bus_, bus_.lower()),
                "media": media_, "media_compat": [], "media_available": size > 0,
                "removable": bus_ in REMOVABLE_BUSES or removable_vol, "media_removable": card,
                "ejectable": True, "can_power_off": False, "sibling": "",
                "partition_table": {"MBR": "dos", "GPT": "gpt"}.get(_enum(d.get("PartitionStyle"),
                                                                          {0: "RAW", 1: "MBR", 2: "GPT"})),
                "read_only": _bool(d.get("IsReadOnly")), "label": storage.describe(vendor, model, size, media_),
                "confirm_token": self.token(k), "volumes": vols, "disk_number": self.number(k),
                "sector_size": int(d.get("LogicalSectorSize") or 512)}


def list_removable(b=None) -> list[dict]:
    snap = Snapshot(b or bus())
    return [snap.drive_info(k) for k in sorted(snap.disks, key=storage._natural) if snap.refusal(k) is None]


def _resolve(b, target: str) -> tuple[Snapshot, str, str | None]:
    """target: PhysicalDriveN, \\\\.\\PhysicalDriveN, PhysicalDriveN-PartitionM, or a drive letter (E, E:, E:\\).
    (snapshot, disk, volume-or-None) after the hard guard."""
    snap = Snapshot(b or bus())
    t = (target or "").strip()
    k = vid = None
    m = re.match(r"^(?:\\\\[.?]\\)?(PhysicalDrive\d+)(?:-Partition(\d+))?$", t, re.I)
    if m:
        k = "PhysicalDrive" + re.sub(r"\D", "", m.group(1))
        vid = f"{k}-Partition{m.group(2)}" if m.group(2) else None
    elif re.match(r"^[A-Za-z](:\\?)?$", t):
        letter = t[0].upper()
        vid = next((x for x in snap.parts if snap.letter(x) == letter), None)
        k = vid.split("-")[0] if vid else None
    if k is None or k not in snap.disks:
        raise BadInput(f"no such removable drive or volume: {target}")
    why = snap.refusal(k)
    if why:
        raise BadInput(f"refusing to touch {target}: {why}")
    if vid is not None and vid not in snap.parts:
        raise BadInput(f"no such volume on {k}: {target}")
    return snap, k, vid


def _need_volume(snap: Snapshot, k: str, vid: str | None, target: str) -> str:
    if vid is None:
        vols = [x for x in snap.by_drive.get(k, []) if snap.volume(x)["mountable"]]
        if len(vols) != 1:
            raise BadInput(f"{target} has {len(vols)} filesystems; pick one volume")
        vid = vols[0]
    if not snap.volume(vid)["mountable"]:
        raise BadInput(f"{target} has no mountable filesystem")
    return vid


def _need_admin(ctx: Ctx, b: PowerShell, what: str, problems: list | None = None):
    if b.is_admin():
        return
    msg = f"{what} needs administrator rights: {ADMIN_HINT}"
    if ctx.dry_run:
        ctx.log("  note: " + msg)
        if problems is not None:
            problems.append(msg)
        return
    raise BadInput(msg)


def _run_script(ctx: Ctx, b: PowerShell, lines: list[str], timeout: int = 120) -> str:
    """Run (or in a dry run only show) one PowerShell script; it stops at the first error."""
    if ctx.dry_run:
        ctx.log("[dry-run] would run in PowerShell:")
        for ln in lines:
            ctx.log("  " + ln)
        return ""
    for ln in lines:
        ctx.log("  PS> " + ln)
    return b.ps("\n".join(["$ErrorActionPreference = 'Stop'", *lines]), timeout)[1]


# ---- mount / unmount / eject ---------------------------------------------------------------------------------
def mount(ctx: Ctx, target: str, b=None) -> str | None:
    """Windows mounts volumes by itself; a volume without a drive letter gets one (Add-PartitionAccessPath,
    administrator)."""
    b = b or bus()
    snap, k, vid = _resolve(b, target)
    vid = _need_volume(snap, k, vid, target)
    have = snap.volume(vid)["mounts"]
    if have:
        ctx.log(f"already mounted at {have[0]}")
        return have[0]
    _need_admin(ctx, b, "assigning a drive letter")
    p = snap.parts[vid][0]
    _run_script(ctx, b, [f"Add-PartitionAccessPath -DiskNumber {snap.number(k)} -PartitionNumber "
                         f"{int(p['PartitionNumber'])} -AssignDriveLetter"])
    if ctx.dry_run:
        return None
    snap2 = Snapshot(b)
    where = (snap2.volume(vid)["mounts"] or [None])[0] if vid in snap2.parts else None
    ctx.log(f"mounted at {where}")
    return where


def unmount(ctx: Ctx, target: str, b=None) -> int:
    """Windows has no plain unmount: this removes the drive letter (Remove-PartitionAccessPath, administrator),
    which Mount puts back. To take a card out, use eject."""
    b = b or bus()
    snap, k, vid = _resolve(b, target)
    mounted = [x for x in ([vid] if vid else snap.by_drive.get(k, [])) if snap.letter(x)]
    if not mounted:
        return 0
    _need_admin(ctx, b, "removing a drive letter")
    _run_script(ctx, b, [f"Remove-PartitionAccessPath -DiskNumber {snap.number(k)} -PartitionNumber "
                         f"{int(snap.parts[x][0]['PartitionNumber'])} -AccessPath {psq(snap.letter(x) + ':' + chr(92))}"
                         for x in mounted])
    return len(mounted)


def eject(ctx: Ctx, target: str, *, power_off: bool | None = None, b=None) -> dict:
    """Explorer's own Eject (Shell.Application, My Computer = namespace 17, FolderItem.InvokeVerb('Eject')) on
    each drive letter of the disk: it flushes, dismounts and ejects, and refuses while files are open. Chosen over
    `mountvol X: /p`, which needs administrator and "closes any open handles before dismounting" (data loss), and
    over a raw CM_Request_Device_Eject call. InvokeVerb reports nothing, so the disk list is read again after."""
    b = b or bus()
    snap, k, _ = _resolve(b, target)
    letters = sorted(snap.letters(k))
    name = snap.drive_info(k)["label"]
    res = {"unmounted": len(letters), "steps": ["Eject"] if letters else [], "dry_run": ctx.dry_run}
    if not letters:
        ctx.log("it has no drive letters, so nothing is in use; it's safe to unplug")
        return res
    lines = ["$shell = New-Object -ComObject Shell.Application",
             *[f"$item = $shell.Namespace(17).ParseName({psq(x + ':' + chr(92))}); if ($item) {{ $item.InvokeVerb('Eject') }}"
               for x in letters],
             "Start-Sleep -Seconds 2"]
    res["commands"] = lines
    _run_script(ctx, b, lines)
    if ctx.dry_run:
        return res
    left = Snapshot(b)
    still = sorted(left.letters(k)) if k in left.disks and left.token(k) == snap.token(k) else []
    res["ejected"] = not still
    ctx.log(f"ejected {name}" if not still else
            f"Windows didn't eject {', '.join(x + ':' for x in still)} (a file or window may still be open on it). "
            "Close it and try again, or use Safely Remove Hardware in the taskbar.")
    return res


# ---- health ----------------------------------------------------------------------------------------------------
def can(b, what: str, fstype: str) -> tuple[bool, str]:
    b = b or bus()
    if what == "CanCheck":
        if fstype not in ("vfat", "exfat", "ntfs", "refs"):
            return False, f"Windows can't check {fstype or 'this'}"
    elif what == "CanFormat":
        if fstype not in FORMAT_NAMES:
            return False, "format to vfat (FAT32) or exfat"
    else:
        return False, f"unknown query {what}"
    return (True, "") if b.is_admin() else (False, f"administrator rights ({ADMIN_HINT})")


def check_filesystem(ctx: Ctx, target: str, *, unmount_first: bool = False, b=None) -> dict:
    """Read-only check. FAT32/exFAT: `chkdsk X:` without /f (Repair-Volume -Scan is chkdsk /scan, NTFS only).
    NTFS/ReFS: `Repair-Volume -DriveLetter X -Scan`. Both need administrator. Windows checks the volume where it
    is (it has no unmount); close files on it first, or chkdsk may report errors that aren't there.
    unmount_first is accepted for API compatibility."""
    b = b or bus()
    snap, k, vid = _resolve(b, target)
    vid = _need_volume(snap, k, vid, target)
    v = snap.volume(vid)
    letter = snap.letter(vid)
    ok, why = can(b, "CanCheck", v["fstype"])
    if v["fstype"] not in ("vfat", "exfat", "ntfs", "refs"):
        return {"checked": False, "reason": why}
    if not letter:
        return {"checked": False, "reason": "it has no drive letter: mount it first"}
    fat = v["fstype"] in ("vfat", "exfat")
    if fat:
        argv, shown = [CHKDSK, f"{letter}:"], f"chkdsk {letter}:"
    else:
        script = f"[string](Repair-Volume -DriveLetter {letter} -Scan)"
        argv, shown = ps_argv(script), script
    if ctx.dry_run:
        ctx.log(f"[dry-run] would run: {shown}" + ("" if ok else f"  (note: {why})"))
        return {"checked": False, "dry_run": True, "commands": [shown]}
    if not ok:
        return {"checked": False, "reason": f"checking needs {why}"}
    ctx.log(f"checking {letter}: ({v['fstype']}), read-only: {shown}")
    rc, out = b.run(argv, timeout=3600, check=False)
    if fat:
        if rc in (0, 2):                                   # 0 no errors; 2 only cleanup that /f would do
            ctx.log("no errors found")
            return {"checked": True, "consistent": True}
        if rc == 3:
            ctx.log("chkdsk found errors (or couldn't check it): copy the files off, then repair or reformat it")
            return {"checked": True, "consistent": False, "output": out[-2000:]}
        raise BadInput(f"chkdsk failed (exit {rc}): {out.splitlines()[-1] if out else ''}")
    if rc != 0:
        raise BadInput(f"Repair-Volume failed: {_ps_error(out.splitlines())}")
    consistent = "NoErrorsFound" in out
    ctx.log("no errors found" if consistent else f"Repair-Volume says: {out.strip()}")
    return {"checked": True, "consistent": consistent, "output": out[-2000:]}


def repair_filesystem(ctx: Ctx, target: str, *, confirm: str | None = None, expect: str | None = None,
                      b=None) -> dict:
    """`Repair-Volume -OfflineScanAndFix` (chkdsk /f: takes the volume offline briefly and may change or drop
    damaged files). Needs administrator and the confirm token."""
    b = b or bus()
    snap, k, vid = _resolve(b, target)
    vid = _need_volume(snap, k, vid, target)
    letter = snap.letter(vid)
    if not letter:
        raise BadInput("it has no drive letter: mount it first")
    problems: list[str] = []
    _need_admin(ctx, b, "repairing", problems)
    cid = _check_token(ctx, snap, k, confirm, "repair", "repairing can change or drop damaged files",
                       expect=expect)
    n = snap.number(k)
    lines = [_same_disk_check(snap, k),                # and the letter must still be on that disk
             f"if ((Get-Partition -DriveLetter {letter}).DiskNumber -ne {n}) {{ throw 'drive {letter}: is no longer "
             f"on disk {n}; nothing was changed' }}",
             f"[string](Repair-Volume -DriveLetter {letter} -OfflineScanAndFix)"]
    res = {"steps": lines, "dry_run": ctx.dry_run, "problems": problems, "card_id": cid}
    out = _run_script(ctx, b, lines, timeout=3600)
    if not ctx.dry_run:
        res.update(repaired=True, output=out[-2000:])
        ctx.log(f"Repair-Volume says: {out.strip() or 'done'}")
    return res


# capacity_test and usage are storage.py's own, file-based on the drive letter; install() gives storage.py the
# os.statvfs they use (Windows has none).
capacity_test = storage.capacity_test
usage = storage.usage


def _volume_read_only(path) -> bool:
    if os.name != "nt":
        return not os.access(path, os.W_OK)
    try:
        import ctypes
        flags = ctypes.c_uint32()
        root = os.path.splitdrive(os.path.abspath(path))[0] + "\\"
        if ctypes.windll.kernel32.GetVolumeInformationW(root, None, 0, None, None, ctypes.byref(flags), None, 0):
            return bool(flags.value & 0x00080000)              # FILE_READ_ONLY_VOLUME
    except Exception:                                           # noqa: BLE001
        pass
    return not os.access(path, os.W_OK)


class PortableOs:
    """storage.py's `os`, plus statvfs and ST_RDONLY built from shutil.disk_usage and the volume's read-only flag.
    Every other attribute is the real os module's, so nothing else changes."""
    ST_RDONLY = 1

    def __getattr__(self, name):
        return getattr(os, name)

    @staticmethod
    def statvfs(path):
        u = shutil.disk_usage(path)
        return SimpleNamespace(f_frsize=1, f_bsize=1, f_blocks=u.total, f_bfree=u.free, f_bavail=u.free,
                               f_flag=PortableOs.ST_RDONLY if _volume_read_only(path) else 0)


def install():
    """Called by storage.py when this backend is picked: storage.capacity_test / usage then work unchanged."""
    if not hasattr(os, "statvfs"):
        storage.os = PortableOs()


# ---- destructive -----------------------------------------------------------------------------------------------
def _check_token(ctx: Ctx, snap: Snapshot, k: str, confirm: str | None, what: str, harm: str = "",
                 expect: str | None = None) -> str:
    return storage.check_card(ctx, snap.drive_info(k), confirm, expect, what, "the drive's serial or disk name", harm)


def _same_disk_check(snap: Snapshot, k: str) -> str:
    """First line of every destructive script: disk N must still be the disk the guard approved."""
    n, d = snap.number(k), snap.disks[k]
    serial = str(d.get("SerialNumber") or "").strip()
    return (f"$d = Get-Disk -Number {n}; if ($d.IsBoot -or $d.IsSystem -or $d.Size -ne {int(d.get('Size') or 0)} "
            f"-or \"$($d.SerialNumber)\".Trim() -ne {psq(serial)}) {{ throw 'disk {n} is not the drive that was "
            "checked; nothing was changed' }")


def _undo(info: dict, action: str, steps: list[str], note: str):
    from ..undo import UndoLog
    UndoLog("storage-" + safe_name(info["serial"] or info["device"])).add(
        action, info["label"], [{"op": "powershell", "step": s} for s in steps], None, detail=info["device"], note=note)


def format_card(ctx: Ctx, target: str, *, label: str = "", fstype: str | None = None,
                partition_table: bool = True, confirm: str | None = None, expect: str | None = None,
                b=None) -> dict:
    """partition_table=True: Clear-Disk, Initialize-Disk -PartitionStyle MBR, New-Partition aligned as in
    storage.sd_layout (type FAT32 0x0C or IFS 0x07), Format-Volume. False: Format-Volume on the one partition.
    FAT32 above 32 GB is refused: Windows' own formatter won't do it, and exFAT is what cameras expect there.
    Needs administrator."""
    b = b or bus()
    snap, k, vid = _resolve(b, target)
    info = snap.drive_info(k)
    if info["read_only"]:
        raise BadInput("the card is read-only (is the lock switch on?)")
    if not info["media_available"]:
        raise BadInput("no card in the reader")
    n = snap.number(k)
    if partition_table:
        if vid is not None:
            raise BadInput("to create a new partition table pick the whole drive, not a volume")
        size = info["size"]
    else:
        vid = _need_volume(snap, k, vid, target)
        size = snap.volume(vid)["size"]
    fstype = fstype or storage.choose_fstype(size)
    if fstype not in FORMAT_NAMES:
        raise BadInput("format to vfat (FAT32) or exfat")
    if fstype == "vfat" and size > storage.SDHC_MAX:
        raise BadInput("Windows won't format FAT32 above 32 GB (Format-Volume refuses); choose exFAT, which is what "
                       "cameras expect on cards over 32 GB")
    lab = storage._label(label, fstype)
    labarg = f" -NewFileSystemLabel {psq(lab)}" if lab else ""
    fmt = f"-FileSystem {FORMAT_NAMES[fstype]}{labarg} -Force -Confirm:$false"
    problems: list[str] = []
    lines = [_same_disk_check(snap, k)]
    if partition_table:
        off, psize = storage.sd_layout(size)
        if info["partition_table"]:
            lines.append(f"Clear-Disk -Number {n} -RemoveData -RemoveOEM -Confirm:$false")
        lines += [f"if ((Get-Disk -Number {n}).PartitionStyle -eq 'RAW') {{ Initialize-Disk -Number {n} "
                  "-PartitionStyle MBR }",
                  f"$p = New-Partition -DiskNumber {n} -Offset {off} -Size {psize} -MbrType "
                  f"{'FAT32' if fstype == 'vfat' else 'IFS'} -AssignDriveLetter",
                  f"Format-Volume -Partition $p {fmt}"]
    else:
        pn = int(snap.parts[vid][0]["PartitionNumber"])
        lines.append(f"Get-Partition -DiskNumber {n} -PartitionNumber {pn} | Format-Volume {fmt}")
    desc = (f"format {info['label']} (disk {n}) as {'FAT32' if fstype == 'vfat' else 'exFAT'}"
            f"{' labelled ' + lab if lab else ''}{', new MBR partition table' if partition_table else ''}")
    cid = _check_token(ctx, snap, k, confirm, "format", expect=expect)
    res = {"steps": lines, "dry_run": ctx.dry_run, "problems": problems, "fstype": fstype, "label": lab,
           "card_id": cid}
    if ctx.dry_run:
        ctx.log("[dry-run] would " + desc)
    _need_admin(ctx, b, "formatting", problems)
    if not ctx.dry_run:
        ctx.log(desc + " - erasing everything on it")
    _run_script(ctx, b, lines, timeout=3600)
    if not ctx.dry_run:
        _undo(info, "format", lines, "irreversible: everything that was on the card is gone")
    return res


def backup_image(ctx: Ctx, target: str, dest, *, compress: bool = False, b=None) -> dict:
    """Read \\\\.\\PhysicalDriveN (administrator) into dest (.img or .img.gz) in whole sectors, with a sha256
    and a .json next to it. Read-only for the card; cancellable (the partial image is removed)."""
    import gzip
    b = b or bus()
    snap, k, _ = _resolve(b, target)
    info = snap.drive_info(k)
    if not info["media_available"]:
        raise BadInput("no card in the reader")
    size, sector = info["size"], max(512, info["sector_size"])
    if size % sector:
        raise BadInput(f"the disk size ({size}) isn't a whole number of {sector}-byte sectors; not imaging it")
    chunk = 4 * storage.MIB - (4 * storage.MIB) % sector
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
    problems: list[str] = []
    res = {"path": str(dest), "size": size, "compressed": compress, "dry_run": ctx.dry_run, "cancelled": False,
           "steps": [f"read {info['device']} ({media._h(size)}, {sector}-byte sectors) into {dest}"],
           "problems": problems}
    if ctx.dry_run:
        ctx.log(f"[dry-run] would read {info['label']} ({media._h(size)}) into {dest}")
    _need_admin(ctx, b, "reading the whole card", problems)
    if ctx.dry_run:
        return res
    part = dest.with_name(dest.name + ".part")
    h, done, t0, last = hashlib.sha256(), 0, time.monotonic(), time.monotonic()
    try:
        with b.open_raw(info["device"]) as src, \
                (gzip.open(part, "wb", compresslevel=3) if compress else open(part, "wb")) as out:
            while done < size and not ctx.cancelled():
                data = src.read(min(chunk, size - done))
                if not data:
                    break
                h.update(data)
                out.write(data)
                done += len(data)
                if time.monotonic() - last > 3:
                    last = time.monotonic()
                    ctx.log(f"  {media._h(done)} of {media._h(size)} ({100 * done // max(size, 1)}%, "
                            f"{media._h(done / max(1e-6, last - t0))}/s)")
            if not ctx.cancelled():
                out.flush()
                if not compress:
                    os.fsync(out.fileno())
        if ctx.cancelled():
            part.unlink(missing_ok=True)
            res["cancelled"] = True
            ctx.log("cancelled; partial image removed")
            return res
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
    """Refused on Windows (RESTORE_UNSUPPORTED). The guard still runs first, so a system disk is reported as such."""
    _resolve(b or bus(), target)
    raise BadInput(RESTORE_UNSUPPORTED)


# ---- hotplug and support ---------------------------------------------------------------------------------------
def fingerprint() -> tuple:
    """Cheap, in-process (no PowerShell): the drive letters in use with their type, and the volume serial of the
    removable ones (changes when a card goes in or out of a reader whose letter stays). storage.watch polls this."""
    if os.name != "nt":
        return ()
    try:
        import ctypes
        k32 = ctypes.windll.kernel32
        mask, out = k32.GetLogicalDrives(), []
        for i in range(26):
            if mask & (1 << i):
                root = f"{chr(65 + i)}:\\"
                kind = k32.GetDriveTypeW(root)
                serial = ctypes.c_uint32()
                if kind == 2:                                   # DRIVE_REMOVABLE
                    old = k32.SetErrorMode(1)                   # SEM_FAILCRITICALERRORS: no "insert a disk" box
                    try:
                        k32.GetVolumeInformationW(root, None, 0, ctypes.byref(serial), None, None, None, 0)
                    finally:
                        k32.SetErrorMode(old)
                out.append((root, kind, serial.value))
        return tuple(out)
    except Exception:                                           # noqa: BLE001
        return ()


def support() -> tuple[bool, str]:
    admin = is_admin()
    return True, ("Windows: cards and USB drives through PowerShell's Storage module (built in). "
                  + ("Running as administrator." if admin else
                     "Format, check, drive letters and image backup need Gadgetry started with Run as administrator.")
                  + " Restoring images isn't supported on Windows.")


EXPORTS = ("bus", "can", "Snapshot", "list_removable", "_resolve", "mount", "unmount", "eject", "check_filesystem",
           "repair_filesystem", "format_card", "backup_image", "restore_image", "usage", "capacity_test",
           "fingerprint", "is_admin")
