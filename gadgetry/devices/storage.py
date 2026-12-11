"""SD cards and USB drives through UDisks2 (D-Bus, org.freedesktop.UDisks2), plus a MediaSource for a mounted card.

UDisks is spoken over plain D-Bus with Gio (there's no UDisks typelib). Everything goes through `UDisksBus`, a thin
class the tests replace with a fake fed from a hand-written GetManagedObjects payload.

Hard guard: only drives that are removable, have removable media or sit on a usb/sdio/mmc/ieee1394 bus are ever
listed, and never one that holds /, /boot, /home (and similar), swap, or LVM/RAID members, or that the running system
lives on (checked three ways: UDisks mount points, /proc/self/mounts + /proc/swaps, and st_dev of the system paths).
Every function that changes anything re-reads UDisks and re-checks the guard first.

Destructive operations (format, restore image) are dry run unless ctx says live, need the confirm token (the drive's
serial, or its device node when the reader reports none) and are written to the undo log as final.
"""
from __future__ import annotations

import datetime as dt
import errno
import gzip
import hashlib
import os
import random
import re
import secrets
import shutil
import sys
import time
from pathlib import Path
from typing import Callable

from ..library import media
from ..common import BadInput, Ctx, now_iso, read_json, safe_name, stamp, write_json
from ..sources import MediaItem

UD = "org.freedesktop.UDisks2"
UD_PATH = "/org/freedesktop/UDisks2"
I_DRIVE, I_BLOCK, I_FS, I_PART, I_PTABLE, I_SWAP, I_MANAGER = (
    UD + ".Drive", UD + ".Block", UD + ".Filesystem", UD + ".Partition", UD + ".PartitionTable", UD + ".Swapspace",
    UD + ".Manager")
REMOVABLE_BUSES = ("usb", "sdio", "mmc", "ieee1394")
SYSTEM_MOUNTS = ("/", "/boot", "/boot/efi", "/efi", "/home", "/usr", "/var", "/opt", "/srv", "/recovery")
SYSTEM_TYPES = ("swap", "LVM2_member", "linux_raid_member", "zfs_member")
SDHC_MAX = 32 * 1000 ** 3                          # SDHC is up to 32 GB; bigger cards are SDXC and come as exFAT
MIB = 1 << 20
NOAUTH = {"auth.no_user_interaction": False}       # let polkit ask when it has to


def _s(v) -> str:
    """D-Bus 'ay' (NUL-terminated bytes) or str -> str."""
    if isinstance(v, (bytes, bytearray)):
        return bytes(v).rstrip(b"\0").decode("utf-8", "replace")
    if isinstance(v, (list, tuple)):
        return bytes(int(x) & 0xFF for x in v).rstrip(b"\0").decode("utf-8", "replace")
    return str(v or "")


def _mounts(fs: dict | None) -> list[str]:
    return [_s(m) for m in (fs or {}).get("MountPoints", [])] if fs is not None else []


# ---- D-Bus layer ---------------------------------------------------------------------------------------------
class UDisksBus:
    """The few UDisks2 calls used here. `call(path, iface, method, args, reply)`: args is a list of (signature,
    value) pairs, a{sv} values given as plain dicts; returns the unpacked reply tuple."""

    def __init__(self):
        import gi
        gi.require_version("Gio", "2.0")
        from gi.repository import Gio, GLib
        self.Gio, self.GLib = Gio, GLib
        try:
            self.conn = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
        except GLib.Error as e:
            raise BadInput(f"can't reach the system bus (D-Bus): {e.message}")

    def _variant(self, args: list[tuple[str, object]]):
        V = self.GLib.Variant

        def conv(sig, v):
            if sig == "a{sv}":
                return {k: x if isinstance(x, V) else V("b" if isinstance(x, bool) else "s" if isinstance(x, str)
                                                        else "t", x) for k, x in v.items()}
            return v
        return V("(" + "".join(s for s, _ in args) + ")", tuple(conv(s, v) for s, v in args))

    def _err(self, e, what: str) -> BadInput:
        msg = getattr(e, "message", str(e))
        msg = re.sub(r"^\(null\)\s*", "", re.sub(r"^GDBus\.Error:[\w.]+:\s*", "", msg))
        if "NotAuthorized" in str(e) or "not authorized" in msg.lower():
            msg = "not allowed (the authorization prompt was refused or isn't available): " + msg
        return BadInput(f"{what} failed: {msg}")

    def objects(self) -> dict:
        try:
            r = self.conn.call_sync(UD, UD_PATH, "org.freedesktop.DBus.ObjectManager", "GetManagedObjects", None,
                                    self.GLib.VariantType("(a{oa{sa{sv}}})"), self.Gio.DBusCallFlags.NONE, 10000, None)
        except self.GLib.Error as e:
            raise BadInput("UDisks2 isn't available (is the udisks2 service running?): " + e.message)
        return r.unpack()[0]

    def call(self, path: str, iface: str, method: str, args: list, reply: str | None = None,
             timeout_s: int = 120) -> tuple:
        try:
            r = self.conn.call_sync(UD, path, iface, method, self._variant(args) if args else None,
                                    self.GLib.VariantType(reply) if reply else None,
                                    self.Gio.DBusCallFlags.ALLOW_INTERACTIVE_AUTHORIZATION, timeout_s * 1000, None)
        except self.GLib.Error as e:
            raise self._err(e, f"{iface.rsplit('.', 1)[-1]}.{method}")
        return r.unpack() if r is not None else ()

    def open_fd(self, path: str, method: str, options: dict) -> int:
        """Block.OpenForBackup / OpenForRestore -> a file descriptor the caller must close."""
        try:
            r, fds = self.conn.call_with_unix_fd_list_sync(
                UD, path, I_BLOCK, method, self._variant([("a{sv}", options)]), self.GLib.VariantType("(h)"),
                self.Gio.DBusCallFlags.ALLOW_INTERACTIVE_AUTHORIZATION, 120000, None, None)
        except self.GLib.Error as e:
            raise self._err(e, f"Block.{method}")
        return fds.get(r.unpack()[0])

    def system_holders(self) -> tuple[set[str], set[int]]:
        """What the running system lives on, independent of UDisks: device nodes from /proc/self/mounts (system
        mount points) and /proc/swaps, and st_dev of the system paths."""
        nodes, nums = set(), set()
        try:
            for line in Path("/proc/self/mounts").read_text().splitlines():
                f = line.split()
                if len(f) > 2 and f[1].replace("\\040", " ") in SYSTEM_MOUNTS and f[0].startswith("/dev/"):
                    nodes.add(os.path.realpath(f[0]))
            for line in Path("/proc/swaps").read_text().splitlines()[1:]:
                if line.startswith("/dev/"):
                    nodes.add(os.path.realpath(line.split()[0]))
                elif line.startswith("/"):                 # a swap file: the device that holds it
                    try:
                        nums.add(os.stat(line.split()[0].replace("\\040", " ")).st_dev)
                    except OSError:
                        pass
        except OSError:
            pass
        for p in SYSTEM_MOUNTS:
            try:
                nums.add(os.stat(p).st_dev)
            except OSError:
                pass
        for n in list(nodes):
            try:
                nums.add(os.stat(n).st_rdev)
            except OSError:
                pass
        return nodes, nums


_BUS: UDisksBus | None = None


def bus() -> UDisksBus:
    global _BUS
    if _BUS is None:
        _BUS = UDisksBus()
    return _BUS


# ---- model ---------------------------------------------------------------------------------------------------
class Snapshot:
    """One GetManagedObjects read, indexed: drives, blocks and which blocks belong to which drive (following
    LUKS/dm children back to their partition)."""

    def __init__(self, b):
        self.bus = b
        self.objs = b.objects()
        self.holders = b.system_holders()
        self.drives = {p: o[I_DRIVE] for p, o in self.objs.items() if I_DRIVE in o}
        self.blocks = {p: o for p, o in self.objs.items() if I_BLOCK in o}
        self.by_drive: dict[str, list[str]] = {}
        for p in self.blocks:
            d = self.drive_of(p)
            if d:
                self.by_drive.setdefault(d, []).append(p)

    def drive_of(self, block: str) -> str | None:
        seen = 0
        while block in self.blocks and seen < 8:
            b = self.blocks[block][I_BLOCK]
            if b.get("Drive", "/") not in ("/", ""):
                return b["Drive"]
            nxt = b.get("CryptoBackingDevice", "/")
            if nxt in ("/", ""):
                return None
            block, seen = nxt, seen + 1
        return None

    def whole(self, drive: str) -> str | None:
        """The drive's whole-disk block (the one that isn't a partition and has no crypto backing)."""
        for p in sorted(self.by_drive.get(drive, [])):
            o = self.blocks[p]
            if I_PART not in o and o[I_BLOCK].get("CryptoBackingDevice", "/") in ("/", "") \
                    and o[I_BLOCK].get("Drive") == drive:
                return p
        return None

    def refusal(self, drive: str) -> str | None:
        """Why this drive must never be touched (None = it's a removable drive we may act on)."""
        d = self.drives.get(drive)
        if d is None:
            return "not a drive"
        bus_ = d.get("ConnectionBus", "")
        if not (d.get("Removable") or d.get("MediaRemovable") or d.get("Ejectable") or bus_ in REMOVABLE_BUSES):
            return "internal (non-removable) drive"
        blocks = self.by_drive.get(drive, [])
        nodes, nums = self.holders
        for p in blocks:
            o = self.blocks[p]
            b = o[I_BLOCK]
            for m in _mounts(o.get(I_FS)):
                if m in SYSTEM_MOUNTS:
                    return f"holds the system ({m} is mounted from it)"
            if b.get("IdType") in SYSTEM_TYPES or I_SWAP in o:
                return f"holds {b.get('IdType') or 'swap'} (part of the running system)"
            devs = {_s(b.get("Device")), _s(b.get("PreferredDevice"))} | {_s(x) for x in b.get("Symlinks", [])}
            devs.discard("")
            if devs & nodes or {os.path.realpath(x) for x in devs} & nodes:
                return "the running system uses it (/proc/mounts or /proc/swaps)"
            if b.get("DeviceNumber") in nums:
                return "the running system lives on it"
        if blocks and all(self.blocks[p][I_BLOCK].get("HintSystem") for p in blocks) \
                and not (d.get("Removable") or d.get("MediaRemovable")):
            return "internal system drive (e.g. eMMC)"
        return None

    def token(self, drive: str) -> str:
        d = self.drives[drive]
        if d.get("Serial"):
            return d["Serial"]
        w = self.whole(drive)
        return _s(self.blocks[w][I_BLOCK].get("Device")) if w else drive.rsplit("/", 1)[-1]

    def volume(self, p: str) -> dict:
        o = self.blocks[p]
        b, fs, part = o[I_BLOCK], o.get(I_FS), o.get(I_PART)
        return {"block": p, "device": _s(b.get("PreferredDevice") or b.get("Device")), "fstype": b.get("IdType", ""),
                "version": b.get("IdVersion", ""), "label": b.get("IdLabel", ""), "uuid": b.get("IdUUID", ""),
                "size": int(b.get("Size", 0)), "usage": b.get("IdUsage", ""), "read_only": bool(b.get("ReadOnly")),
                "mounts": _mounts(fs), "mountable": fs is not None,
                "partition": int(part["Number"]) if part else None,
                "partition_type": part.get("Type", "") if part else "",
                "offset": int(part["Offset"]) if part else 0}

    def drive_info(self, drive: str) -> dict:
        d = self.drives[drive]
        w = self.whole(drive)
        wb = self.blocks[w] if w else {}
        vols = [self.volume(p) for p in sorted(self.by_drive.get(drive, []), key=_natural)
                if p != w or I_FS in self.blocks[p]]
        size = int(d.get("Size") or (wb.get(I_BLOCK, {}).get("Size", 0)))
        vendor, model = (d.get("Vendor") or "").strip(), (d.get("Model") or "").strip()
        media_ = d.get("Media", "")
        return {"drive": drive, "block": w, "device": _s(wb.get(I_BLOCK, {}).get("Device")) if w else "",
                "vendor": vendor, "model": model, "serial": d.get("Serial", ""), "size": size,
                "bus": d.get("ConnectionBus", ""), "media": media_, "media_compat": list(d.get("MediaCompatibility", [])),
                "media_available": bool(d.get("MediaAvailable", True)), "removable": bool(d.get("Removable")),
                "media_removable": bool(d.get("MediaRemovable")), "ejectable": bool(d.get("Ejectable")),
                "can_power_off": bool(d.get("CanPowerOff")), "sibling": d.get("SiblingId", ""),
                "partition_table": wb.get(I_PTABLE, {}).get("Type") if wb and I_PTABLE in wb else None,
                "read_only": bool(wb.get(I_BLOCK, {}).get("ReadOnly")) if w else False,
                "label": describe(vendor, model, size, media_), "confirm_token": self.token(drive), "volumes": vols}


def _natural(s: str):
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", s)]


MEDIA_NAMES = {"flash_sd": "SD card", "flash_sdhc": "SDHC card", "flash_sdxc": "SDXC card", "flash_cf": "CF card",
               "flash_ms": "Memory Stick", "flash_mmc": "MMC card", "flash_xd": "xD card", "flash_sm": "SmartMedia",
               "flash": "flash card", "thumb": "USB stick"}


def describe(vendor: str, model: str, size: int, media_: str) -> str:
    name = " ".join(x for x in (vendor, model) if x and x.lower() not in ("generic", "generic-")) or "Drive"
    gb = f"{size / 1e9:.0f} GB" if size >= 1e9 else (f"{size / 1e6:.0f} MB" if size else "")
    return " ".join(x for x in (name, gb, MEDIA_NAMES.get(media_, "")) if x)


def list_removable(b=None) -> list[dict]:
    """Removable drives (SD readers, USB sticks/disks) with their volumes. System and internal drives never appear.
    Each: drive, block, device, vendor, model, serial, size, bus, media, media_available, removable, ejectable,
    can_power_off, partition_table, read_only, label, confirm_token, volumes=[{block, device, fstype, version,
    label, uuid, size, mounts, read_only, mountable, partition, partition_type, offset}]."""
    snap = Snapshot(b or bus())
    return [snap.drive_info(d) for d in sorted(snap.drives, key=_natural) if snap.refusal(d) is None]


def _resolve(b, target: str) -> tuple[Snapshot, str, str | None]:
    """target: drive object path, block object path or /dev node. Returns (snapshot, drive, block-or-None) after
    the hard guard."""
    snap = Snapshot(b or bus())
    drive = block = None
    if target in snap.drives:
        drive = target
    elif target in snap.blocks:
        block, drive = target, snap.drive_of(target)
    else:
        real = os.path.realpath(target) if target.startswith("/dev/") else target
        for p, o in snap.blocks.items():
            bb = o[I_BLOCK]
            if target in (_s(bb.get("Device")), _s(bb.get("PreferredDevice"))) or real == _s(bb.get("Device")):
                block, drive = p, snap.drive_of(p)
                break
    if drive is None:
        raise BadInput(f"no such removable drive or volume: {target}")
    why = snap.refusal(drive)
    if why:
        raise BadInput(f"refusing to touch {target}: {why}")
    return snap, drive, block


def _need_volume(snap: Snapshot, drive: str, block: str | None, target: str) -> str:
    if block is None:
        vols = [p for p in snap.by_drive.get(drive, []) if I_FS in snap.blocks[p]]
        if len(vols) != 1:
            raise BadInput(f"{target} has {len(vols)} filesystems; pick one volume")
        block = vols[0]
    if I_FS not in snap.blocks[block]:
        raise BadInput(f"{target} has no mountable filesystem")
    return block


# ---- mount / unmount / eject ---------------------------------------------------------------------------------
def mount(ctx: Ctx, target: str, b=None) -> str | None:
    """Mount a volume where UDisks wants it (/media/$USER/LABEL). Returns the mount point (None in a dry run)."""
    b = b or bus()
    snap, drive, block = _resolve(b, target)
    block = _need_volume(snap, drive, block, target)
    have = _mounts(snap.blocks[block].get(I_FS))
    if have:
        ctx.log(f"already mounted at {have[0]}")
        return have[0]
    if ctx.dry_run:
        ctx.log(f"[dry-run] would mount {snap.volume(block)['device']}")
        return None
    (where,) = b.call(block, I_FS, "Mount", [("a{sv}", dict(NOAUTH))], "(s)")
    ctx.log(f"mounted {snap.volume(block)['device']} at {where}")
    return where


def unmount(ctx: Ctx, target: str, b=None) -> int:
    """Unmount one volume, or every mounted volume of a drive. Returns how many were (or would be) unmounted."""
    b = b or bus()
    snap, drive, block = _resolve(b, target)
    return _unmount_all(ctx, b, snap, [block] if block else snap.by_drive.get(drive, []))


def _unmount_all(ctx: Ctx, b, snap: Snapshot, blocks: list[str]) -> int:
    n = 0
    for p in blocks:
        if _mounts(snap.blocks[p].get(I_FS)):
            n += 1
            if ctx.dry_run:
                ctx.log(f"[dry-run] would unmount {snap.volume(p)['device']}")
                continue
            b.call(p, I_FS, "Unmount", [("a{sv}", dict(NOAUTH))])
            ctx.log(f"unmounted {snap.volume(p)['device']}")
    return n


def eject(ctx: Ctx, target: str, *, power_off: bool | None = None, b=None) -> dict:
    """Unmount everything on the drive, then eject the media and/or power the drive off ("safely remove").
    power_off=None: power off USB sticks/disks, but only eject cards so the reader's other slots keep working."""
    b = b or bus()
    snap, drive, _ = _resolve(b, target)
    info = snap.drives[drive]
    n = _unmount_all(ctx, b, snap, snap.by_drive.get(drive, []))
    if power_off is None:
        power_off = bool(info.get("CanPowerOff")) and not info.get("MediaRemovable")
    steps = []
    if info.get("Ejectable") or info.get("MediaRemovable"):
        steps.append("Eject")
    if power_off and info.get("CanPowerOff"):
        steps.append("PowerOff")
    if not steps:
        ctx.log("this drive can't be ejected or powered off from here; it's unmounted and safe to unplug")
    for m in steps:
        if ctx.dry_run:
            ctx.log(f"[dry-run] would {m} {snap.drive_info(drive)['label']}")
            continue
        try:
            b.call(drive, I_DRIVE, m, [("a{sv}", dict(NOAUTH))])
            ctx.log(f"{'ejected' if m == 'Eject' else 'powered off'} {snap.drive_info(drive)['label']}")
        except BadInput as e:
            if m == "Eject" and "PowerOff" in steps:          # many card readers refuse eject but power off fine
                ctx.log(f"  eject refused ({e}); powering off instead")
                continue
            raise
    if "PowerOff" in steps and info.get("SiblingId"):
        ctx.log("note: powering off also stops the other slots/drives of this device")
    return {"unmounted": n, "steps": steps, "dry_run": ctx.dry_run}


# ---- usage / camera cards ------------------------------------------------------------------------------------
def usage(mount_point) -> dict:
    st = os.statvfs(mount_point)
    total, free = st.f_blocks * st.f_frsize, st.f_bavail * st.f_frsize
    return {"total": total, "used": total - st.f_bfree * st.f_frsize, "free": free,
            "read_only": bool(st.f_flag & os.ST_RDONLY)}


DCF_DIR = re.compile(r"^[1-9]\d\d[0-9A-Z_]{5}$", re.I)            # DCF: 100CANON, 101MSDCF, 100GOPRO, 100_FUJI...
CAMERA_HINTS = (("GOPRO", "GoPro"), ("CANON", "Canon"), ("NIKON", "Nikon"), ("MSDCF", "Sony"), ("_FUJI", "Fujifilm"),
                ("OLYMP", "Olympus/OM System"), ("_PANA", "Panasonic"), ("MEDIA", "DJI or other"), ("RICOH", "Ricoh"),
                ("PENTX", "Pentax"), ("LEICA", "Leica"), ("APPLE", "iPhone"))
EXTRA_DIRS = ("PRIVATE/AVCHD/BDMV/STREAM", "PRIVATE/M4ROOT/CLIP", "PRIVATE/M4ROOT/SUB", "AVCHD/BDMV/STREAM",
              "MP_ROOT", "CLIP", "STREAM")


def _ci(root: Path, rel: str) -> Path | None:
    """Case-insensitive lookup of a relative path (cards are FAT/exFAT, but may be mounted case-sensitively)."""
    cur = root
    for seg in rel.split("/"):
        try:
            hit = next((c for c in cur.iterdir() if c.name.lower() == seg.lower()), None)
        except OSError:
            return None
        if hit is None:
            return None
        cur = hit
    return cur


def detect_dcim(mount_point) -> dict:
    """Camera layout on a card: DCIM with DCF folders (NNNXXXXX), MISC (DPOF print orders), PRIVATE/AVCHD,
    PRIVATE/M4ROOT (Sony XAVC), GoPro (DCIM/100GOPRO), plus a camera guess from the folder names."""
    root = Path(mount_point)
    dcim = _ci(root, "DCIM")
    folders = sorted(c.name for c in dcim.iterdir() if c.is_dir() and DCF_DIR.match(c.name)) if dcim else []
    hints = sorted({name for f in folders for key, name in CAMERA_HINTS if f.upper()[3:].startswith(key)
                    or key in f.upper()})
    out = {"dcim": dcim is not None, "dcf_folders": folders, "misc": _ci(root, "MISC") is not None,
           "avchd": bool(_ci(root, "PRIVATE/AVCHD") or _ci(root, "AVCHD")),
           "xavc": _ci(root, "PRIVATE/M4ROOT") is not None,
           "gopro": any(f.upper().endswith("GOPRO") for f in folders), "camera_hint": ", ".join(hints)}
    out["camera_card"] = bool(folders or out["avchd"] or out["xavc"])
    return out


def card_summary(mount_point, items: list[MediaItem] | None = None) -> dict:
    """Counts and bytes by kind, and the date range (device timestamps), for a camera card."""
    items = items if items is not None else list(StorageSource(mount_point).list_media())
    counts: dict[str, int] = {}
    sizes: dict[str, int] = {}
    times = [it.mtime for it in items if it.mtime]
    for it in items:
        counts[it.kind] = counts.get(it.kind, 0) + 1
        sizes[it.kind] = sizes.get(it.kind, 0) + max(it.size, 0)
    fmt = (lambda t: dt.datetime.fromtimestamp(t).isoformat(timespec="seconds"))
    return {"files": len(items), "bytes": sum(sizes.values()), "counts": counts, "sizes": sizes,
            "first": fmt(min(times)) if times else None, "last": fmt(max(times)) if times else None,
            "groups": len({it.group for it in items if it.group}), **detect_dcim(mount_point)}


class StorageSource:
    """A mounted card or USB drive as a sources.MediaSource. Lists DCIM and the other camera folders (or the whole
    card with whole_card=True). Item ids are card-relative POSIX paths."""
    kind = "storage"

    def __init__(self, root, *, id: str | None = None, label: str | None = None, whole_card: bool = False):
        self.root = Path(root).resolve()
        if not self.root.is_dir():
            raise BadInput(f"not a mounted folder: {root}")
        self.id = id or safe_name(str(self.root))
        self.label = label or self.root.name
        self.whole_card = whole_card

    @classmethod
    def from_volume(cls, vol: dict, drive: dict | None = None, **kw) -> "StorageSource":
        if not vol.get("mounts"):
            raise BadInput("mount the card first")
        label = vol.get("label") or (drive or {}).get("label") or Path(vol["mounts"][0]).name
        return cls(vol["mounts"][0], id=vol.get("uuid") or None, label=label, **kw)

    def _dirs(self) -> list[Path]:
        if self.whole_card:
            return [self.root]
        hits = [p for rel in ("DCIM", *EXTRA_DIRS) if (p := _ci(self.root, rel)) and p.is_dir()]
        return [p for p in hits if not any(p != q and q in p.parents for q in hits)]

    def list_media(self) -> list[MediaItem]:
        out, seen = [], set()
        for top in self._dirs():
            for dirpath, dirnames, files in os.walk(top):
                dirnames[:] = sorted(d for d in dirnames if not d.startswith((".", "$")) and
                                     d.upper() not in ("SYSTEM VOLUME INFORMATION", ".TRASHES", "LOST.DIR"))
                for fn in sorted(files):
                    if fn.startswith("._") or fn.startswith(".captest"):
                        continue
                    p = Path(dirpath) / fn
                    rel = p.relative_to(self.root).as_posix()
                    if rel in seen:
                        continue
                    seen.add(rel)
                    try:
                        st = p.stat()
                    except OSError:
                        continue
                    kind = media.kind_of(fn)
                    if self.whole_card and kind == "other":
                        continue
                    out.append(MediaItem(id=rel, name=fn, size=st.st_size, mtime=st.st_mtime, kind=kind,
                                         folder=p.parent.relative_to(self.root).as_posix()))
        return media.assign_groups(out)

    def local_path(self, item: MediaItem) -> Path:
        p = (self.root / item.id).resolve()
        if self.root not in p.parents:
            raise BadInput(f"path escapes the card: {item.id}")
        return p

    def fetch(self, item: MediaItem, dest: Path, progress: Callable[[int], None] | None = None) -> None:
        n = 0
        with open(self.local_path(item), "rb") as fi, open(dest, "wb") as fo:
            while chunk := fi.read(media.CHUNK):
                fo.write(chunk)
                n += len(chunk)
                if progress:
                    progress(n)
            fo.flush()
            os.fsync(fo.fileno())

    def can_delete(self) -> bool:
        try:
            return os.access(self.root, os.W_OK) and not usage(self.root)["read_only"]
        except OSError:
            return False

    def delete(self, item: MediaItem) -> None:
        os.remove(self.local_path(item))


# ---- health: filesystem check --------------------------------------------------------------------------------
def can(b, what: str, fstype: str) -> tuple[bool, str]:
    """Manager.CanFormat / CanCheck: (available, missing utility). Unsupported types count as unavailable."""
    try:
        ((ok, util),) = b.call(UD_PATH + "/Manager", I_MANAGER, what, [("s", fstype)], "((bs))")
        return bool(ok), util
    except BadInput as e:
        return False, str(e)


def check_filesystem(ctx: Ctx, target: str, *, unmount_first: bool = False, b=None) -> dict:
    """Read-only consistency check (UDisks Filesystem.Check: fsck without repairing). The filesystem must be
    unmounted, because a mounted one is changing under the checker and shows false errors."""
    b = b or bus()
    snap, drive, block = _resolve(b, target)
    block = _need_volume(snap, drive, block, target)
    vol = snap.volume(block)
    ok, util = can(b, "CanCheck", vol["fstype"])
    if not ok:
        hint = f" (needs {util})" if util and " " not in util else ""
        return {"checked": False, "reason": f"checking {vol['fstype'] or 'this'} filesystems isn't available{hint}. "
                "On Linux exFAT checks need exfatprogs' fsck.exfat and a newer UDisks."}
    if vol["mounts"]:
        if not unmount_first:
            return {"checked": False, "reason": "unmount it first: a mounted filesystem can't be checked reliably"}
        _unmount_all(ctx, b, snap, [block])
    if ctx.dry_run and vol["mounts"]:
        ctx.log(f"[dry-run] would check {vol['device']} ({vol['fstype']}) after unmounting")
        return {"checked": False, "dry_run": True}
    ctx.log(f"checking {vol['device']} ({vol['fstype']}), read-only...")
    (consistent,) = b.call(block, I_FS, "Check", [("a{sv}", dict(NOAUTH))], "(b)", timeout_s=3600)
    ctx.log("no errors found" if consistent else "the filesystem has errors: back up the files, then reformat it")
    return {"checked": True, "consistent": bool(consistent)}


# ---- health: fake capacity / bad card test (in the spirit of f3) ---------------------------------------------
CAP_MAGIC = b"CAPTEST1"
CAP_SECTOR = 4096


def _pattern(seed: int, offset: int, n: int) -> bytes:
    """Verifiable data for bytes [offset, offset+n) of the test: pseudo-random from (seed, offset), and every 4 KiB
    sector starts with a magic and its own offset, so data that comes back from a different place (a fake card
    wrapping around) is told apart from plain corruption."""
    buf = bytearray(random.Random(seed * 1_000_003 + offset).randbytes(n))
    for o in range(0, n, CAP_SECTOR):
        hdr = CAP_MAGIC + (offset + o).to_bytes(8, "little")
        buf[o:o + 16] = hdr[:max(0, min(16, n - o))]
    return bytes(buf)


def _read_chunk(f, n: int) -> bytes:
    return f.read(n)                                   # tests patch this to simulate a corrupting card


def _drop_cache(f):
    try:
        os.posix_fadvise(f.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)   # read back from the card, not from RAM
    except (AttributeError, OSError):
        pass


CAPACITY_WARNING = ("This fills the card's free space with test files, reads them back and deletes them. It can take "
                    "hours on a big or slow card and wears the card a little. Existing files aren't touched. For the "
                    "most reliable result, unplug and re-insert the card between writing and reading (fake cards "
                    "sometimes only fail after that).")


def capacity_test(ctx: Ctx, path, *, limit_bytes: int | None = None, file_size: int = 1 << 30,
                  block_size: int = 1 << 20, between: Callable[[], None] | None = None) -> dict:
    """Write files of a verifiable pattern into a new folder on the mounted card (filling the free space, or up to
    limit_bytes), read them back, compare, delete them. Reports ok / corrupted / overwritten bytes; overwritten
    (data that came back from somewhere else) is the signature of a fake-capacity card. Cancellable between blocks;
    `between` runs between the phases (e.g. to remount). Opt-in: callers must show CAPACITY_WARNING first."""
    root = Path(path)
    if not root.is_dir():
        raise BadInput(f"not a folder: {path}")
    st = os.statvfs(root)
    if st.f_flag & os.ST_RDONLY:
        raise BadInput("the card is mounted read-only (is the lock switch on?)")
    free = st.f_bavail * st.f_frsize
    if limit_bytes is None:
        dev = root.stat().st_dev
        for sysp in ("/", str(Path.home())):
            if os.stat(sysp).st_dev == dev:
                raise BadInput(f"{root} is on the system disk; the full test only runs on a card or USB drive")
    want = min(free, limit_bytes) if limit_bytes is not None else free
    block_size = max(CAP_SECTOR, block_size - block_size % CAP_SECTOR)
    file_size = max(block_size, file_size - file_size % block_size)
    want -= want % CAP_SECTOR
    res = {"dry_run": ctx.dry_run, "free": free, "planned": want, "written": 0, "ok": 0, "corrupted": 0,
           "overwritten": 0, "lost": 0, "files": 0, "cancelled": False, "passed": None, "first_bad": None,
           "write_speed": None, "read_speed": None}
    if ctx.dry_run:
        ctx.log(f"[dry-run] would write {media._h(want)} of test files to {root}, read them back and delete them")
        ctx.log(CAPACITY_WARNING)
        return res
    if want <= 0:
        raise BadInput("no free space to test")
    seed = secrets.randbits(32)
    tdir = root / f".captest-{stamp()}-{secrets.token_hex(2)}"
    tdir.mkdir()                                       # new, empty: only our own files are ever written or deleted
    files: list[tuple[Path, int, int]] = []           # (path, global offset, bytes written)
    last = [time.monotonic()]

    def tick(phase, done, total, t0):
        if time.monotonic() - last[0] > 3:
            last[0] = time.monotonic()
            rate = done / max(1e-6, time.monotonic() - t0)
            ctx.log(f"  {phase}: {media._h(done)} of {media._h(total)} ({media._h(rate)}/s)")

    try:
        ctx.log(f"writing {media._h(want)} of test data to {tdir}")
        t0, off = time.monotonic(), 0
        while off < want and not ctx.cancelled():
            p = tdir / f"{len(files) + 1:04d}.h2w"
            start, n = off, 0
            with open(p, "wb", buffering=0) as f:      # unbuffered: "card full" shows up at the write that hit it
                try:
                    while n < file_size and off < want and not ctx.cancelled():
                        k = min(block_size, file_size - n, want - off)
                        w = f.write(_pattern(seed, off, k)) or 0
                        n, off = n + w, off + w
                        if w < k:
                            raise OSError(errno.ENOSPC, "short write")
                        tick("writing", off, want, t0)
                    os.fsync(f.fileno())
                except OSError as e:
                    if e.errno != errno.ENOSPC:
                        raise
                    n -= n % CAP_SECTOR                 # card full: keep whole sectors the card accepted
                    f.truncate(n)
                    off = want = start + n
                    os.fsync(f.fileno())
                _drop_cache(f)
            files.append((p, start, n))
        res["written"] = off
        res["files"] = len(files)
        res["write_speed"] = off / max(1e-6, time.monotonic() - t0)
        if ctx.cancelled():
            res["cancelled"] = True
            return res
        if between:
            between()
        ctx.log("reading back and comparing")
        t0, done = time.monotonic(), 0
        for p, start, n in files:
            if ctx.cancelled():
                break
            pos = 0
            try:
                f = open(p, "rb")
            except OSError:
                res["lost"] += n
                continue
            with f:
                _drop_cache(f)
                while pos < n and not ctx.cancelled():
                    k = min(block_size, n - pos)
                    data = _read_chunk(f, k)
                    if len(data) < k:
                        res["lost"] += k - len(data)
                    _compare(seed, start + pos, data, res)
                    pos += k
                    done += k
                    tick("reading", done, res["written"], t0)
        res["read_speed"] = done / max(1e-6, time.monotonic() - t0)
        res["cancelled"] = ctx.cancelled()
        if not res["cancelled"]:
            bad = res["corrupted"] + res["overwritten"] + res["lost"]
            res["passed"] = bad == 0
            if res["passed"]:
                ctx.log(f"PASSED: all {media._h(res['written'])} read back intact")
            else:
                ctx.log(f"FAILED: {media._h(res['ok'])} ok, {media._h(res['corrupted'])} corrupted, "
                        f"{media._h(res['overwritten'])} overwritten, {media._h(res['lost'])} missing")
                if res["overwritten"]:
                    ctx.log("Data came back from the wrong place: the card is probably fake (smaller than it claims). "
                            f"Only about {media._h(res['first_bad'] or 0)} can be trusted.")
                else:
                    ctx.log("The card returns damaged data: don't trust it with photos.")
        return res
    finally:
        # also the file being written when an error (EIO, a failing fsync) broke off the loop: it isn't in `files`
        for p in {p for p, _, _ in files} | set(tdir.glob("*.h2w")):
            try:
                p.unlink()
            except OSError:
                pass
        try:
            tdir.rmdir()
        except OSError as e:
            ctx.log(f"(could not remove {tdir}: {e})")
        if res["cancelled"]:
            ctx.log("cancelled; test files removed")


def _compare(seed: int, offset: int, data: bytes, res: dict):
    exp = _pattern(seed, offset, len(data))
    if data == exp:
        res["ok"] += len(data)
        return
    for o in range(0, len(data), CAP_SECTOR):
        got, want = data[o:o + CAP_SECTOR], exp[o:o + CAP_SECTOR]
        if got == want:
            res["ok"] += len(got)
            continue
        if got[:8] == CAP_MAGIC and got[8:16] != want[8:16]:
            res["overwritten"] += len(got)
        else:
            res["corrupted"] += len(got)
        if res["first_bad"] is None or offset + o < res["first_bad"]:
            res["first_bad"] = offset + o


# ---- destructive: format, image backup/restore ---------------------------------------------------------------
FAT_BAD = set('"*/:<>?\\|+,.;=[]')


def choose_fstype(size: int) -> str:
    """SD Association convention: FAT32 up to 32 GB (SDHC), exFAT above (SDXC)."""
    return "vfat" if size <= SDHC_MAX else "exfat"


def sd_layout(size: int) -> tuple[int, int]:
    """(offset, size) of the single partition, aligned like the SD Association's formatter does: the first
    partition starts on an erase-block boundary, 4 MiB for SDHC and 16 MiB for SDXC."""
    off = 4 * MIB if size <= SDHC_MAX else 16 * MIB
    return off, (size - off) // MIB * MIB


def _label(label: str, fstype: str) -> str:
    label = (label or "").strip()
    if len(label) > 11:
        raise BadInput("the volume label can be at most 11 characters")
    if any(ord(c) < 32 for c in label) or (fstype == "vfat" and (FAT_BAD & set(label) or not label.isascii())):
        raise BadInput(f"the label {label!r} has characters FAT32 doesn't allow")
    return label.upper() if fstype == "vfat" else label


def card_id(info: dict) -> str:
    """Fingerprint of the card a drive_info() describes: confirm token, size, partition table and each volume's
    filesystem, UUID, size and partition (not mounts or labels). Every destructive dry run returns it as card_id;
    passing it back as expect= makes the real run refuse a different card. A card reader keeps its serial (the
    token on Linux and Windows) when the card is swapped, and macOS reuses disk numbers, so the token alone can't
    tell two cards apart. Shared by the macOS and Windows backends."""
    vols = sorted((str(v.get("fstype") or ""), str(v.get("uuid") or ""), int(v.get("size") or 0),
                   int(v.get("partition") or 0)) for v in info.get("volumes") or [])
    raw = repr((str(info.get("confirm_token") or ""), int(info.get("size") or 0), info.get("partition_table"), vols))
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def check_card(ctx: Ctx, info: dict, confirm: str | None, expect: str | None, what: str, hint: str,
               harm: str = "") -> str:
    """The confirm-token check every destructive operation starts with (all backends). Returns the card's card_id.
    A real run refuses without the token, and with expect= also refuses unless the card is still the one the dry
    run (and the confirm dialog) described."""
    tok, cid = info["confirm_token"], card_id(info)
    if ctx.dry_run:
        if (confirm or "").strip() != tok:
            ctx.log(f"(a real {what} will need the confirm token {tok!r}, {hint})")
        return cid
    if (confirm or "").strip() != tok:
        raise BadInput(f"{what} {harm or 'erases everything on the card'}: type its confirm token ({tok}) to go ahead")
    if expect and expect != cid:
        raise BadInput(f"{what} stopped before changing anything: the card in the reader isn't the one you "
                       "confirmed (was it swapped?). Check which card is in, then try again.")
    return cid


def _check_token(ctx: Ctx, snap: Snapshot, drive: str, confirm: str | None, what: str,
                 expect: str | None = None) -> str:
    return check_card(ctx, snap.drive_info(drive), confirm, expect, what, "the drive's serial or device")


def _media_id(snap: Snapshot, drive: str) -> tuple:
    w = snap.whole(drive)
    return (snap.token(drive), w, int(snap.blocks[w][I_BLOCK].get("Size", 0)) if w else 0,
            sorted(str(snap.blocks[p][I_BLOCK].get("IdUUID", "")) for p in snap.by_drive.get(drive, [])))


def _same_card(b, snap: Snapshot, drive: str, what: str):
    """Right before the first write (after the unmounts, which can wait on an authorization prompt): read UDisks
    again and make sure the guard still passes and it is the same card (token, whole-disk block, size, volume
    UUIDs). A card reader keeps its serial and block device when the card in it is swapped."""
    now = Snapshot(b)
    why = now.refusal(drive) if drive in now.drives else "it is no longer connected"
    if not why and _media_id(now, drive) != _media_id(snap, drive):
        why = "the card in the reader changed"
    if why:
        raise BadInput(f"{what} stopped before writing anything: {why}")


def _undo(snap: Snapshot, drive: str, action: str, did: list, note: str):
    from ..undo import UndoLog
    info = snap.drive_info(drive)
    UndoLog("storage-" + safe_name(info["serial"] or info["device"] or drive)).add(
        action, info["label"], did, None, detail=info["device"], note=note)


def format_card(ctx: Ctx, target: str, *, label: str = "", fstype: str | None = None,
                partition_table: bool = True, confirm: str | None = None, expect: str | None = None,
                b=None) -> dict:
    """Erase and format. partition_table=True (whole drive): new MBR with one partition aligned as in sd_layout,
    type 0x0C (FAT32 LBA) or 0x07 (exFAT), then the filesystem. False: reformat just the given volume in place.
    fstype: "vfat"/"exfat"/None (by size, SD convention). expect: the dry run's card_id (see check_card).
    Returns {"steps": [...], "dry_run", "problems": [...], "card_id"}."""
    b = b or bus()
    snap, drive, block = _resolve(b, target)
    info = snap.drive_info(drive)
    if info["read_only"]:
        raise BadInput("the card is read-only (is the lock switch on?)")
    if not info["media_available"] or not info["block"]:
        raise BadInput("no card in the reader")
    whole = info["block"]
    if partition_table:
        if block not in (None, whole):
            raise BadInput("to create a new partition table pick the whole drive, not a volume")
        size = int(snap.blocks[whole][I_BLOCK].get("Size") or info["size"])
    else:
        if block in (None, whole) and I_FS not in snap.blocks.get(whole, {}):
            block = None                                # the drive was given: use its only filesystem
        block = _need_volume(snap, drive, block, target)
        size = int(snap.blocks[block][I_BLOCK].get("Size", 0))
    fstype = fstype or choose_fstype(size)
    if fstype not in ("vfat", "exfat"):
        raise BadInput("format to vfat (FAT32) or exfat")
    lab = _label(label, fstype)
    problems = []
    ok, util = can(b, "CanFormat", fstype)
    if not ok:
        problems.append(f"formatting as {fstype} needs {util or 'a missing tool'}"
                        + (" (package exfatprogs). Install it, or choose FAT32 (no files over 4 GB)."
                           if fstype == "exfat" else "."))
    if fstype == "vfat" and size > SDHC_MAX:
        problems.append("note: FAT32 on a card over 32 GB works but can't hold files over 4 GB; cameras expect exFAT")
    fopts = {"label": lab, **NOAUTH} if lab else dict(NOAUTH)
    steps = [{"op": "unmount", "block": p} for p in snap.by_drive.get(drive, [])
             if _mounts(snap.blocks[p].get(I_FS))]
    if partition_table:
        off, psize = sd_layout(size)
        steps += [{"op": "call", "path": whole, "iface": I_BLOCK, "method": "Format",
                   "args": [("s", "dos"), ("a{sv}", dict(NOAUTH))]},
                  {"op": "call", "path": whole, "iface": I_PTABLE, "method": "CreatePartitionAndFormat",
                   "args": [("t", off), ("t", psize), ("s", "0x0c" if fstype == "vfat" else "0x07"), ("s", ""),
                            ("a{sv}", {"partition-type": "primary", **NOAUTH}), ("s", fstype), ("a{sv}", fopts)],
                   "reply": "(o)"}]
    else:
        steps.append({"op": "call", "path": block, "iface": I_BLOCK, "method": "Format",
                      "args": [("s", fstype), ("a{sv}", {"update-partition-type": True, **fopts})]})
    desc = (f"format {info['label']} ({info['device']}) as {'FAT32' if fstype == 'vfat' else 'exFAT'}"
            f"{' labelled ' + lab if lab else ''}{', new MBR partition table' if partition_table else ''}")
    cid = _check_token(ctx, snap, drive, confirm, "format", expect)
    res = {"steps": [_step_text(s) for s in steps], "dry_run": ctx.dry_run, "problems": problems,
           "fstype": fstype, "label": lab, "card_id": cid}
    if ctx.dry_run:
        ctx.log("[dry-run] would " + desc)
        for s in res["steps"]:
            ctx.log("  " + s)
        for p in problems:
            ctx.log("  " + p)
        return res
    if not ok:
        raise BadInput(problems[0])
    ctx.log(desc + " - erasing everything on it")
    checked = False
    for s in steps:
        if s["op"] == "unmount":
            b.call(s["block"], I_FS, "Unmount", [("a{sv}", dict(NOAUTH))])
        else:
            if not checked:
                _same_card(b, snap, drive, "format")
                checked = True
            b.call(s["path"], s["iface"], s["method"], s["args"], s.get("reply"), timeout_s=3600)
        ctx.log("  done: " + _step_text(s))
    _undo(snap, drive, "format", [{"op": "udisks", "step": t} for t in res["steps"]],
          "irreversible: everything that was on the card is gone")
    return res


def _step_text(s: dict) -> str:
    if s["op"] == "unmount":
        return f"Filesystem.Unmount {s['block']}"
    args = ", ".join(repr(v) if sig != "a{sv}" else
                     "{" + ", ".join(f"{k}={x!r}" for k, x in v.items() if not k.startswith("auth.")) + "}"
                     for sig, v in s["args"])
    return f"{s['iface'].rsplit('.', 1)[-1]}.{s['method']}({args}) on {s['path']}"


def _image_meta(info: dict, size: int, sha: str, compressed: bool) -> dict:
    return {"created": now_iso(), "vendor": info["vendor"], "model": info["model"], "serial": info["serial"],
            "device": info["device"], "size": size, "sha256": sha, "compressed": compressed,
            "partition_table": info["partition_table"],
            "volumes": [{k: v.get(k) for k in ("fstype", "label", "uuid", "size", "partition")} for v in info["volumes"]]}


def backup_image(ctx: Ctx, target: str, dest, *, compress: bool = False, b=None) -> dict:
    """Read the whole card (Block.OpenForBackup) into dest (.img, or .img.gz with compress=True), with a sha256 of
    the raw data and a .json next to it. Read-only for the card; cancellable (the partial image is removed)."""
    b = b or bus()
    snap, drive, _ = _resolve(b, target)
    info = snap.drive_info(drive)
    if not info["media_available"] or not info["block"]:
        raise BadInput("no card in the reader")
    size = int(snap.blocks[info["block"]][I_BLOCK].get("Size") or info["size"])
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
    res = {"path": str(dest), "size": size, "compressed": compress, "dry_run": ctx.dry_run, "cancelled": False,
           "steps": [f"Block.OpenForBackup on {info['block']}", f"copy {media._h(size)} to {dest}"]}
    if ctx.dry_run:
        ctx.log(f"[dry-run] would read {info['label']} ({media._h(size)}) into {dest}")
        return res
    part = dest.with_name(dest.name + ".part")
    fd = b.open_fd(info["block"], "OpenForBackup", dict(NOAUTH))
    h, done, t0, last = hashlib.sha256(), 0, time.monotonic(), time.monotonic()
    try:
        with os.fdopen(fd, "rb", buffering=0) as src, \
                (gzip.open(part, "wb", compresslevel=3) if compress else open(part, "wb")) as out:
            while not ctx.cancelled():
                chunk = src.read(4 * MIB)
                if not chunk:
                    break
                h.update(chunk)
                out.write(chunk)
                done += len(chunk)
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
            part.unlink(missing_ok=True)
            raise BadInput(f"read {done} of {size} bytes: the card or reader stopped early")
        os.replace(part, dest)
    except BaseException:
        part.unlink(missing_ok=True)
        raise
    res["sha256"] = h.hexdigest()
    write_json(dest.with_name(dest.name + ".json"), _image_meta(info, size, res["sha256"], compress))
    dest.with_name(dest.name + ".sha256").write_text(f"{res['sha256']}  (raw image data) {dest.name}\n")
    ctx.log(f"image saved: {dest} (sha256 of the card data {res['sha256'][:16]}...)")
    return res


def _image_size(img: Path) -> int:
    meta = read_json(img.with_name(img.name + ".json"), {}) or {}
    if meta.get("size"):
        return int(meta["size"])
    if not img.name.endswith(".gz"):
        return img.stat().st_size
    n = 0
    with gzip.open(img, "rb") as f:                    # no metadata: count once (gzip's own size field wraps at 4 GB)
        while chunk := f.read(4 * MIB):
            n += len(chunk)
    return n


def restore_image(ctx: Ctx, target: str, image, *, confirm: str | None = None, expect: str | None = None,
                  verify: bool = True, b=None) -> dict:
    """Write an image (.img or .img.gz) back onto a card (Block.OpenForRestore). Erases the card: needs the confirm
    token (and with expect=, the dry run's card_id); refuses an image bigger than the card. verify=True reads the
    card back and compares sha256."""
    b = b or bus()
    snap, drive, _ = _resolve(b, target)
    info = snap.drive_info(drive)
    img = Path(image).expanduser()
    if not img.is_file():
        raise BadInput(f"image not found: {img}")
    if info["read_only"]:
        raise BadInput("the card is read-only (is the lock switch on?)")
    if not info["media_available"] or not info["block"]:
        raise BadInput("no card in the reader")
    dev_size = int(snap.blocks[info["block"]][I_BLOCK].get("Size") or info["size"])
    size = _image_size(img)
    if size <= 0:
        raise BadInput(f"the image is empty: {img}")
    if size > dev_size:
        raise BadInput(f"the image ({media._h(size)}) is bigger than the card ({media._h(dev_size)})")
    cid = _check_token(ctx, snap, drive, confirm, "restore", expect)
    steps = [f"Filesystem.Unmount {p}" for p in snap.by_drive.get(drive, []) if _mounts(snap.blocks[p].get(I_FS))]
    steps += [f"Block.OpenForRestore on {info['block']}", f"write {media._h(size)} from {img}"]
    res = {"steps": steps, "size": size, "dry_run": ctx.dry_run, "cancelled": False, "card_id": cid}
    if ctx.dry_run:
        ctx.log(f"[dry-run] would erase {info['label']} and write {img.name} ({media._h(size)}) onto it")
        for s in steps:
            ctx.log("  " + s)
        return res
    _unmount_all(ctx, b, snap, snap.by_drive.get(drive, []))
    _same_card(b, snap, drive, "restore")
    fd = b.open_fd(info["block"], "OpenForRestore", dict(NOAUTH))
    h, done, last = hashlib.sha256(), 0, time.monotonic()
    try:
        with os.fdopen(fd, "wb", buffering=0) as out, (gzip.open(img, "rb") if img.name.endswith(".gz")
                                                         else open(img, "rb")) as src:
            while not ctx.cancelled():
                chunk = src.read(4 * MIB)
                if not chunk:
                    break
                if done + len(chunk) > dev_size:
                    raise BadInput("the image is bigger than the card; stopped (the card is now incomplete)")
                out.write(chunk)
                h.update(chunk)
                done += len(chunk)
                if time.monotonic() - last > 3:
                    last = time.monotonic()
                    ctx.log(f"  {media._h(done)} of {media._h(size)} ({100 * done // max(size, 1)}%)")
            os.fsync(out.fileno())
    except BaseException as e:                         # the card is already (partly) overwritten: log it as final
        _undo(snap, drive, "restore-image", [{"op": "udisks", "step": s} for s in steps],
              f"irreversible: the card's previous contents were overwritten (failed after {done} bytes: {e})")
        raise
    res.update(written=done, sha256=h.hexdigest(), cancelled=ctx.cancelled())
    _undo(snap, drive, "restore-image", [{"op": "udisks", "step": s} for s in steps],
          "irreversible: the card's previous contents were overwritten" + (" (cancelled midway)" if
                                                                            ctx.cancelled() else ""))
    if ctx.cancelled():
        ctx.log("cancelled: the card now holds a partial image; format or restore it again")
        return res
    if verify:
        fd = b.open_fd(info["block"], "OpenForBackup", dict(NOAUTH))
        h2, left = hashlib.sha256(), done
        with os.fdopen(fd, "rb", buffering=0) as src:
            while left > 0 and not ctx.cancelled():
                chunk = src.read(min(4 * MIB, left))
                if not chunk:
                    break
                h2.update(chunk)
                left -= len(chunk)
        res["verified"] = left == 0 and h2.hexdigest() == res["sha256"]
        ctx.log("verified: the card matches the image" if res["verified"] else "VERIFY FAILED: the card reads back "
                "differently from the image (bad or fake card?)")
    ctx.log(f"restored {img.name} onto {info['label']}")
    return res


# ---- backends: the UDisks2 code above is Linux's; macOS and Windows get their own ------------------------------
# On macOS (storage_mac: diskutil) and Windows (storage_win: PowerShell's Storage module) the names in the
# backend's EXPORTS replace the UDisks functions of the same name above, so callers keep using storage.mount,
# storage.format_card, storage._resolve ... unchanged. Card contents (StorageSource, card_summary, detect_dcim),
# the capacity test and the format rules (choose_fstype, sd_layout, _label) are shared.
def _backend_name(platform: str | None = None) -> str:
    p = platform or sys.platform
    return "mac" if p == "darwin" else "win" if p == "win32" else "udisks"


def _backend_module(name: str):
    if name == "mac":
        from . import storage_mac
        return storage_mac
    if name == "win":
        from . import storage_win
        return storage_win
    return None


def platform_support(platform: str | None = None) -> tuple[bool, str]:
    """(supported, what to tell the user) for SD cards and USB drives on this OS."""
    p = platform or sys.platform
    name = _backend_name(p)
    if name != "udisks":
        return _backend_module(name).support()
    if p.startswith("linux"):
        return True, "Linux: cards and USB drives through UDisks2 (the udisks2 service)."
    return False, f"SD cards and USB drives are supported on Linux, macOS and Windows, not on {p}."


def watch(callback: Callable[[], None], interval_s: int = 3, *, fingerprint: Callable[[], object] | None = None,
          timeout_add=None, source_remove=None) -> Callable[[], None] | None:
    """Hotplug for macOS and Windows, where there is no UDisks signal: every interval_s seconds compare the
    backend's cheap in-process fingerprint (disk nodes and /Volumes on macOS, drive letters on Windows; no
    command is run) and call callback() on the GLib main loop when it changes. Returns stop(). Start it only
    while the cards page or the device list is visible, and call stop() when it is hidden.
    On Linux it returns None: the GUI already listens to UDisks signals (unless a fingerprint is given)."""
    if fingerprint is None:
        mod = _backend_module(BACKEND)
        if mod is None:
            return None
        fingerprint = mod.fingerprint
    if timeout_add is None or source_remove is None:
        from gi.repository import GLib
        timeout_add, source_remove = GLib.timeout_add_seconds, GLib.source_remove
    last = [fingerprint()]

    def tick():
        try:
            now = fingerprint()
        except Exception:                               # noqa: BLE001 (a failed poll must not stop the timer)
            return True
        if now != last[0]:
            last[0] = now
            callback()
        return True
    sid = timeout_add(interval_s, tick)
    return lambda: source_remove(sid)


BACKEND = _backend_name()
if BACKEND != "udisks":
    _impl = _backend_module(BACKEND)
    for _name in _impl.EXPORTS:
        globals()[_name] = getattr(_impl, _name)
    if hasattr(_impl, "install"):
        _impl.install()
