"""gadgetry command line: phones (adb), cameras (PTP/MTP), GoPros (Open GoPro) and SD cards / USB drives.
Same core as the desktop app. Every command that changes a device takes -n/--dry-run; -n, -y and --json work
before or after the command name.

  gadgetry gui                       (desktop app; `ui` works too)   gadgetry install-desktop  (add to app menu)
  gadgetry devices [--kind phone,camera,gopro,storage]               (everything connected)
  gadgetry undo list [FILTER] | undo ID... | undo --all-removed       (history of every device)

Phones (adb):
  gadgetry info | storage | caps                (`storage` with no subcommand: the phone's storage use)
  gadgetry apps [--filter user|system|disabled|removed|archived|all] [--user N] [--json]
  gadgetry app ACTION PKG... [--perm P] [--op OP --mode M] [--force] [--allow-gms] [--user N] [--yes]
  gadgetry debloat list | preview PROFILE | apply PROFILE [--caution] [--risky] [--only PKG,...]
  gadgetry debloat import FILE --id ID --name NAME [--action disable] | import-uad FILE|--url
  gadgetry apk scan DIR | compare DIR | install DIR [--only PKG,...] [--user N]
  gadgetry settings snapshot [--name N] | presets | diff FILE|--preset ID | apply FILE|--preset ID [--param k=v]
  gadgetry backup pull|push-dry-run [phone_backup flags]
  gadgetry screenshot | record SECONDS [--display N] [--size WxH] | mirror | logcat [--pkg P] [--prio W] [--grep X]
  gadgetry files ls|pull|push|rm PATH [...]
  gadgetry reboot [system|recovery|bootloader] | trim-caches | kill-all | batterystats-reset
  gadgetry listeners | wireless mdns | connect HOST:PORT | pair HOST:PORT CODE | disconnect HOST:PORT | tcpip [PORT]

SD cards and USB drives (UDisks2 on Linux, diskutil on macOS, PowerShell Storage on Windows; TARGET = the number from
`list`, a mount point, or: Linux /dev node or UDisks drive path; macOS diskN / diskNsM; Windows E: or PhysicalDriveN):
  gadgetry storage list | info TARGET | mount TARGET | unmount TARGET | eject TARGET
  gadgetry storage check TARGET [--unmount]       read-only filesystem check
  gadgetry storage captest PATH [--limit SIZE]    fake-capacity test (opt-in, writes only its own files)
  gadgetry storage format TARGET [--label L] [--fs vfat|exfat] [--no-partition-table] --confirm TOKEN
  gadgetry storage backup TARGET DEST.img [--gz] | restore TARGET IMAGE --confirm TOKEN   (restore: Linux only)
  gadgetry storage repair TARGET --confirm TOKEN  repair the filesystem (macOS, Windows; Linux: fsck yourself)

Cameras (PTP/MTP through gvfs; ID from `camera list`):
  gadgetry camera list | info ID [--gphoto2] | ls ID | set-clock ID | config ID list | get NAME | set NAME VALUE

GoPros (Open GoPro HTTP over USB or Wi-Fi; ADDR like 172.2X.1YZ.51 or 10.5.5.9):
  gadgetry gopro discover [--address ADDR] | state ADDR | ls ADDR [--proxies] | set-clock ADDR
  gadgetry gopro wired-control ADDR on|off | undo ADDR list | undo ADDR ID...
  gadgetry gopro settings ADDR snapshot [--name N] | presets | diff PRESET|FILE | apply PRESET|FILE [--only IDS]
GoPro video files (no camera needed; merge needs ffmpeg):
  gadgetry gopro gpx FILE_OR_FOLDER... [-o OUT.gpx|DIR] [--csv] [--max-dop 5] [--hilights]
  gadgetry gopro chapters FOLDER...  |  merge FOLDER_OR_FILES... [-o DIR] [-n]  |  hilights FILE... [--ffmetadata F]

Automations: a background service runs a task list when a device is plugged in (tray icon, or headless with an LED):
  gadgetry daemon [--headless] [--no-tray] [-n]      run the service (one at a time); -n: preview, change nothing
  gadgetry rules list | show ID | enable ID | disable ID | remove ID | test ID [--device KIND:ID[:CONN] [--path DIR]]
  gadgetry rules add --kind card|camera|gopro|phone --id ID|* [--connection any|adb|mtp|usb|wifi|mass-storage]
                     --task import:dest=~/Pictures/Imports --task eject [--name NAME] [--allow-delete-after]
  gadgetry runs [-n 20] | indicator test STATE [--message M]      (STATE: idle waiting working done error attention)

Import photos and videos into a dated library (verified, de-duplicated, resumable):
  gadgetry import SOURCE LIBRARY [--layout PATTERN] [--since YYYY-MM-DD] [--kinds photo,raw,video]
                  [--offset SECONDS|1h|-30m] [--proxies] [--whole] [--no-verify] [--delete-after [--yes-delete]]
  SOURCE: a mounted card or any folder, camera:ID, gopro:ADDR, or the number of a card from `storage list`
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from . import __version__
from .android import apklib, apps, backup, caps, debloat, info, maint, settingsprof
from .android.adbx import Device, adb_caps, list_devices, mdns_services, no_device_checklist, tcpip, wireless
from .common import BadInput, Ctx, desktop_entry_unsupported, feature_support, home, host_os, migrate_legacy_dirs
from .undo import UndoLog, undo_records

# Camera, GoPro, storage and import modules are imported inside their handlers, so `--help` and the phone commands
# don't pay for GIO / D-Bus / HTTP set-up.
DEVICE_KINDS = ("phone", "camera", "gopro", "storage")


def human(n) -> str:
    if n is None:
        return "?"
    for u in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or u == "TB":
            return f"{n:.0f} {u}" if u == "B" else f"{n:.1f} {u}"
        n /= 1024


def pick(serial: str | None, ctx: Ctx) -> Device:
    devs = [d for d in list_devices() if d["state"] == "device"]
    if serial:
        if not any(d["serial"] == serial for d in devs):
            raise SystemExit(f"device {serial} is not connected/authorised")
        return Device(serial, ctx)
    if not devs:
        bad = [d for d in list_devices() if d["state"] != "device"]
        raise SystemExit("no phone ready" + (f" ({bad[0]['serial']} is {bad[0]['state']}: {bad[0]['help']})" if bad
                                             else ". Check:\n  - " + "\n  - ".join(no_device_checklist())))
    if len(devs) > 1:
        # the same phone over USB and Wi-Fi shows up twice: that's one phone, prefer the USB link
        ids = {Device(d["serial"], ctx).key() for d in devs}
        if len(ids) == 1:
            devs.sort(key=lambda d: d["wireless"])
        else:
            raise SystemExit("several phones connected; pass -s SERIAL: " + ", ".join(d["serial"] for d in devs))
    return Device(devs[0]["serial"], ctx)


def out(obj, as_json: bool):
    if as_json:
        print(json.dumps(obj, indent=1, default=str))
        return True
    return False


def confirm(args, msg: str) -> None:
    if args.dry_run or args.yes:
        return
    if not sys.stdin.isatty():
        raise SystemExit(f"{msg}: refusing without --yes (or use --dry-run)")
    if input(f"{msg} [y/N] ").strip().lower() not in ("y", "yes"):
        raise SystemExit("aborted")


def hsize(n) -> str:
    """Decimal units, like the card labels ("64 GB") and the import engine."""
    if n is None or n < 0:
        return "?"
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1000 or u == "TB":
            return f"{n:.0f} {u}" if u == "B" else f"{n:.1f} {u}"
        n /= 1000


_SIZE_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([kmgt]?)(i?)b?\s*$", re.I)


def parse_size(s: str) -> int:
    """'500M', '2G', '1.5GB', '4GiB', '1048576' -> bytes (K/M/G/T are powers of 1000, KiB/MiB/GiB of 1024)."""
    m = _SIZE_RE.match(s or "")
    if not m:
        raise BadInput(f"invalid size {s!r}: use e.g. 500M, 2G or 4GiB")
    return int(float(m[1]) * (1024 if m[3] else 1000) ** "_kmgt".index(m[2].lower() or "_"))


def parse_offset(s: str) -> float:
    """Clock offset: seconds, or a number with s/m/h/d ('-30m', '+1h', '3600', '1.5h')."""
    m = re.match(r"^\s*([+-]?\d+(?:\.\d+)?)\s*([smhd]?)\s*$", s or "", re.I)
    if not m:
        raise BadInput(f"invalid clock offset {s!r}: use seconds or e.g. +1h, -30m, 2d")
    return float(m[1]) * {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[m[2].lower()]


def _tty_progress(label: str):
    """A throttled progress printer for long copies (one line every 3 s at most)."""
    t0 = time.monotonic()
    last = [t0]

    def cb(st: dict):
        now = time.monotonic()
        if now - last[0] < 3:
            return
        last[0] = now
        done, tot = st.get("bytes_done", 0), st.get("bytes_total", 0) or 0
        rate = done / max(1e-6, now - t0)
        eta = f", about {int((tot - done) / rate // 60)} min left" if rate > 0 and tot > done else ""
        print(f"  {label}: {100 * done // max(tot, 1)}% ({hsize(done)} of {hsize(tot)}, {hsize(rate)}/s{eta}), "
              f"file {st.get('files_done', 0) + 1}/{st.get('files_total', 0)}", flush=True)
    return cb


def print_host(h: dict) -> None:
    print(f"adb       {h['version'] or '?'} at {h['path']}  (pair: {'yes' if h['pair'] else 'no'}, "
          f"mdns: {'yes' if h['mdns'] else 'no'})")
    for k in ("problem", "note", "error"):
        if h.get(k):
            print(f"          {h[k]}")


def print_caps(cp) -> None:
    d = cp.to_dict()
    print(f"phone     {cp.manufacturer} {cp.model}, Android {cp.release} (SDK {cp.sdk}), "
          f"{cp.skin}{' ' + cp.skin_version if cp.skin_version else ''}, {cp.device_type}"
          f"{', low-RAM (Go)' if cp.low_ram else ''}")
    print(f"shell     cmd: {'yes' if cp.has_cmd else 'no'} ({len(cp.services)} services); tools: "
          f"{', '.join(cp.tools) or '-'}")
    print("users     " + "; ".join(f"{u['id']} {u['name']} ({u['kind']}{', locked' if u['locked'] else ''}"
                                   f"{', running' if u['running'] else ''})" for u in cp.users)
          + f"; current {cp.current_user}")
    print(f"policies  restore: {d['restore_cmd']}; system apps: {d['uninstall_mode']}; "
          f"low-target-SDK bypass: {'yes' if d['bypass_low_target'] else 'no'}; "
          f"per-app cache clear: {'yes' if d['cache_clear'] else 'no'}")
    for f, why in d["unavailable"].items():
        print(f"  not here: {f}: {why}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="gadgetry", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-s", "--serial", help="adb serial (when several phones are connected)")
    ap.add_argument("-n", "--dry-run", action="store_true", help="show the adb commands, change nothing")
    ap.add_argument("-y", "--yes", action="store_true", help="don't ask for confirmation")
    ap.add_argument("--json", action="store_true", help="JSON output where it makes sense")
    ap.add_argument("--version", action="version", version=f"gadgetry {__version__}")
    # The same three flags also work after the command name (`gadgetry storage format 1 -n`). SUPPRESS keeps a
    # subcommand from resetting a flag that was given before it.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("-n", "--dry-run", action="store_true", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    common.add_argument("-y", "--yes", action="store_true", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    sub = ap.add_subparsers(dest="cmd", required=True)
    _add = sub.add_parser
    sub.add_parser = lambda *a, **kw: _add(*a, parents=[common], **kw)

    g = sub.add_parser("gui", aliases=["ui"], help="open the desktop app (GTK 3)")
    g.add_argument("--page", help="open at this page (e.g. automations); passed to the app as $GADGETRY_START_PAGE")
    idp = sub.add_parser("install-desktop", help="add gadgetry to the desktop's app menu (Linux; on Windows and macOS "
                         "the installer or the .app does this)")
    idp.add_argument("--autostart", action="store_true", help="also start the background service (automations, "
                     "tray icon) at log-in")
    dv = sub.add_parser("devices", help="everything connected: phones, cameras, GoPros, cards and drives")
    dv.add_argument("--kind", default=",".join(DEVICE_KINDS),
                    help="comma list of " + ", ".join(DEVICE_KINDS) + " (default: all)")
    sub.add_parser("info")
    add_storage_parser(sub, common)
    add_camera_parser(sub, common)
    add_gopro_parser(sub, common)
    add_import_parser(sub)
    sub.add_parser("caps", help="what this phone and this laptop's adb can do")
    a = sub.add_parser("apps")
    a.add_argument("--filter", default="all",
                   choices=["all", "user", "system", "disabled", "removed", "archived", "enabled"])
    a.add_argument("--search", default="")
    a.add_argument("--user", type=int, default=0, help="Android user id (default 0)")
    x = sub.add_parser("app", help="act on packages: " + ", ".join(apps.ACTIONS))
    x.add_argument("action", choices=list(apps.ACTIONS))
    x.add_argument("packages", nargs="+")
    x.add_argument("--perm")
    x.add_argument("--op")
    x.add_argument("--mode", choices=["allow", "ignore", "deny", "default", "foreground"])
    x.add_argument("--force", action="store_true", help="allow protected packages (dangerous)")
    x.add_argument("--allow-gms", action="store_true")
    x.add_argument("--no-apk-backup", action="store_true", help="don't save user apps' APKs before uninstalling")
    x.add_argument("--dest", help="save-apk: folder")
    x.add_argument("--user", type=int, default=0, help="Android user id (default 0; see `gadgetry caps`)")
    d = sub.add_parser("debloat")
    d.add_argument("op", choices=["list", "preview", "apply", "import", "import-uad"])
    d.add_argument("profile", nargs="?")
    d.add_argument("--caution", action="store_true", help="apply: also the 'caution' rows")
    d.add_argument("--risky", action="store_true", help="include 'risky' rows")
    d.add_argument("--allow-gms", action="store_true")
    d.add_argument("--only", help="comma list of packages to apply")
    d.add_argument("--id")
    d.add_argument("--name")
    d.add_argument("--action", default="uninstall", choices=["uninstall", "disable"])
    d.add_argument("--url", nargs="?", const="default",
                   help="import-uad: download the UAD-ng list (GPL-3.0) instead of reading FILE")
    d.add_argument("--oem", help="import-uad: keep only this brand's OEM list (e.g. samsung, xiaomi)")
    d.add_argument("--installed-only", action="store_true", help="import-uad: keep only packages on the phone")
    k = sub.add_parser("apk")
    k.add_argument("op", choices=["scan", "compare", "install"])
    k.add_argument("folder")
    k.add_argument("--only", help="comma list of packages")
    k.add_argument("--user", type=int, default=0, help="Android user id (default 0)")
    st = sub.add_parser("settings")
    st.add_argument("op", choices=["snapshot", "presets", "diff", "apply"])
    st.add_argument("file", nargs="?")
    st.add_argument("--preset")
    st.add_argument("--param", action="append", default=[], help="k=v for presets")
    st.add_argument("--allow", action="append", default=[], help="allow a soft-denied key (ns/key or key)")
    st.add_argument("--name", default="")
    b = sub.add_parser("backup", help="back up the phone (android/phone_backup.py)")
    b.add_argument("mode", choices=["pull", "push-dry-run", "devices"])
    b.add_argument("--only")
    b.add_argument("--skip")
    b.add_argument("--dcim", action="store_true")
    b.add_argument("--no-whatsapp-trigger", action="store_true")
    b.add_argument("--no-lock", action="store_true")
    b.add_argument("--keep-versions", action="store_true")
    b.add_argument("--wa-key-file")
    b.add_argument("--dest")
    sub.add_parser("screenshot")
    r = sub.add_parser("record")
    r.add_argument("seconds", type=int, nargs="?", default=30, help="max 180 (Android 14+: 1800)")
    r.add_argument("--display", type=int, help="display id (foldables, external screens)")
    r.add_argument("--size", help="e.g. 1280x720 (default: native, retried at 1280x720 if the encoder fails)")
    sub.add_parser("mirror", help="launch scrcpy")
    lc = sub.add_parser("logcat")
    lc.add_argument("--pkg", default="")
    lc.add_argument("--prio", default="I", choices=list(maint.PRIORITIES))
    lc.add_argument("--grep", default="")
    f = sub.add_parser("files")
    f.add_argument("op", choices=["ls", "pull", "push", "rm"])
    f.add_argument("path", nargs="?", default="/sdcard")
    f.add_argument("dest", nargs="?")
    f.add_argument("--permanent", action="store_true", help="rm: don't keep a trash copy")
    rb = sub.add_parser("reboot")
    rb.add_argument("mode", nargs="?", default="system", choices=list(maint.REBOOT_MODES))
    for name in ("trim-caches", "kill-all", "batterystats-reset"):
        sub.add_parser(name)
    sub.add_parser("listeners")
    un = sub.add_parser("undo")
    un.add_argument("ids", nargs="*", help="'list [FILTER]' (every device's history; FILTER: phone, storage, "
                    "media, gopro or part of a device key), or phone record ids")
    un.add_argument("--all-removed", action="store_true", help="restore every package removed/disabled via gadgetry")
    un.add_argument("--batch")
    w = sub.add_parser("wireless")
    w.add_argument("op", choices=["mdns", "connect", "pair", "disconnect", "tcpip", "caps"])
    w.add_argument("target", nargs="?", default="")
    w.add_argument("code", nargs="?", default="")
    add_autorun_parsers(sub)
    args = ap.parse_args(argv)
    for m in migrate_legacy_dirs():
        print(f"moved old phonekit data: {m}", file=sys.stderr)
    # With --json, stdout carries only the JSON; progress and log lines go to stderr.
    ctx = Ctx(dry_run=args.dry_run, log=(lambda m: print(m, file=sys.stderr, flush=True)) if args.json else None)
    try:
        return run(args, ctx) or 0
    except BadInput as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130
    except (RuntimeError, OSError, subprocess.SubprocessError) as e:
        # a failed adb/tool step or a missing file: one plain line, not a traceback (GADGETRY_DEBUG=1 shows it)
        if os.environ.get("GADGETRY_DEBUG"):
            raise
        print(f"error: {e}", file=sys.stderr)
        return 1


def add_storage_parser(sub, common):
    st = sub.add_parser("storage", help="SD cards and USB drives (`storage` alone: the phone's storage use)")
    ops = st.add_subparsers(dest="op", metavar="OP")
    ops.required = False

    def op(name, help_, target=True):
        p = ops.add_parser(name, help=help_, parents=[common])
        if target:
            p.add_argument("target", help="the number from `storage list`, a mount point, or: Linux /dev node or "
                           "UDisks drive path; macOS diskN; Windows E: or PhysicalDriveN")
        return p
    op("list", "removable drives and their volumes (the system disk is never listed)", target=False)
    op("info", "details of one drive")
    op("mount", "mount a volume (where the desktop would)")
    op("unmount", "unmount a volume, or every volume of a drive")
    op("eject", "unmount everything, then eject / power off (safe to unplug)")
    c = op("check", "read-only filesystem check (needs the volume unmounted)")
    c.add_argument("--unmount", action="store_true", help="unmount it first")
    c = op("captest", "fake-capacity / bad-card test on a mounted card", target=False)
    c.add_argument("path", help="the card's mount point (or a TARGET with a mounted volume)")
    c.add_argument("--limit", help="test only this much, e.g. 2G (default: all free space)")
    c = op("format", "erase and format (FAT32 up to 32 GB, exFAT above, like the SD Association's tool)")
    c.add_argument("--label", default="", help="volume label (max 11 characters)")
    c.add_argument("--fs", choices=["vfat", "fat32", "exfat"], help="filesystem (default: by size)")
    c.add_argument("--no-partition-table", action="store_true", help="reformat the volume in place instead")
    c.add_argument("--confirm", metavar="TOKEN", help="the drive's confirm token from `storage list` (its serial; "
                   "the disk identifier such as disk4 on macOS)")
    c = op("repair", "repair the filesystem (macOS diskutil repairVolume, Windows Repair-Volume; may change files)")
    c.add_argument("--confirm", metavar="TOKEN", help="the drive's confirm token from `storage list`")
    c = op("backup", "save the whole card as an image (read-only for the card)")
    c.add_argument("dest", help="image file, e.g. card.img")
    c.add_argument("--gz", action="store_true", help="gzip-compress the image")
    c = op("restore", "write an image back onto a card (erases it; Linux only)")
    c.add_argument("image")
    c.add_argument("--confirm", metavar="TOKEN", help="the drive's confirm token from `storage list` (its serial)")
    c.add_argument("--no-verify", action="store_true", help="don't read the card back afterwards")


def add_camera_parser(sub, common):
    cm = sub.add_parser("camera", help="cameras over USB (PTP/MTP), including phones in file-transfer mode")
    ops = cm.add_subparsers(dest="op", metavar="OP", required=True)
    ops.add_parser("list", help="connected cameras", parents=[common])
    p = ops.add_parser("info", help="model, USB ids, storages", parents=[common])
    p.add_argument("id")
    p.add_argument("--gphoto2", action="store_true", help="also ask gphoto2 for battery and firmware (releases "
                   "the camera from the file manager first)")
    p = ops.add_parser("ls", help="list photos and videos", parents=[common])
    p.add_argument("id")
    p = ops.add_parser("set-clock", help="set the camera clock to this computer's time (needs gphoto2)",
                       parents=[common])
    p.add_argument("id")
    p = ops.add_parser("config", help="gphoto2 camera settings: list | get NAME | set NAME VALUE", parents=[common])
    p.add_argument("id")
    p.add_argument("action", choices=["list", "get", "set"])
    p.add_argument("name", nargs="?")
    p.add_argument("value", nargs="?")


def add_gopro_parser(sub, common):
    gp = sub.add_parser("gopro", help="GoPro cameras over Open GoPro (USB 'GoPro Connect' or Wi-Fi)")
    ops = gp.add_subparsers(dest="op", metavar="OP", required=True)
    p = ops.add_parser("discover", help="find GoPros on USB networks and the camera's Wi-Fi", parents=[common])
    p.add_argument("--address", action="append", default=[], help="also probe this address (repeatable)")
    for name, help_ in (("state", "battery, card, recording"), ("set-clock", "set the camera clock to now")):
        ops.add_parser(name, help=help_, parents=[common]).add_argument("addr")
    p = ops.add_parser("ls", help="list media on the camera", parents=[common])
    p.add_argument("addr")
    p.add_argument("--proxies", action="store_true", help="include the .LRV/.THM proxy files")
    p = ops.add_parser("wired-control", help="allow control over the USB cable (HERO10+)", parents=[common])
    p.add_argument("addr")
    p.add_argument("state", choices=["on", "off"])
    p = ops.add_parser("settings", help="snapshot | presets | diff X | apply X", parents=[common])
    p.add_argument("addr")
    p.add_argument("action", choices=["snapshot", "presets", "diff", "apply"])
    p.add_argument("target", nargs="?", help="a preset id (see `presets`) or a snapshot/profile JSON file")
    p.add_argument("--only", help="apply: comma list of setting ids")
    p.add_argument("--name", default="", help="snapshot: a name for the file")
    p = ops.add_parser("undo", help="'list', or undo GoPro history records by id", parents=[common])
    p.add_argument("addr")
    p.add_argument("ids", nargs="+")
    # files on this computer, no camera: GPS tracks, HiLights, chapters
    p = ops.add_parser("gpx", help="GPS track (GPX 1.1) from GoPro videos; chapters become one track",
                       parents=[common])
    p.add_argument("paths", nargs="+", metavar="FILE_OR_FOLDER")
    p.add_argument("-o", "--output", help="OUT.gpx (every recording in one file) or a folder (one GPX per "
                   "recording); default: next to each recording's first chapter")
    p.add_argument("--csv", action="store_true", help="also write a CSV with 2D/3D speed per point")
    p.add_argument("--max-dop", type=float, default=5.0, help="drop points with a higher DOP (default 5; 0: keep all)")
    p.add_argument("--hilights", action="store_true", help="add the HiLight tags as waypoints")
    p = ops.add_parser("chapters", help="list recordings and their chapter files", parents=[common])
    p.add_argument("paths", nargs="+", metavar="FOLDER")
    p = ops.add_parser("merge", help="join each recording's chapters into one file, losslessly (ffmpeg); the "
                       "originals are kept", parents=[common])
    p.add_argument("paths", nargs="+", metavar="FOLDER_OR_FILES")
    p.add_argument("-o", "--output", metavar="DIR", help="folder for the merged files (default: next to the chapters)")
    p = ops.add_parser("hilights", help="HiLight tags of a GoPro video (seconds from the start)", parents=[common])
    p.add_argument("files", nargs="+", metavar="FILE")
    p.add_argument("--ffmetadata", metavar="OUT", help="write them as an ffmpeg chapter list (FFMETADATA1)")


def add_import_parser(sub):
    p = sub.add_parser("import", help="copy photos/videos into a dated library (verified, de-duplicated)")
    p.add_argument("source", help="mount point or folder, camera:ID, gopro:ADDR, or a card number from `storage list`")
    p.add_argument("library", help="library folder, e.g. ~/Pictures/Library")
    p.add_argument("--layout", help="folder pattern inside the library (default {year}/{year}-{month}-{day}); "
                   "tokens {year} {month} {day} {camera} {kind} {ext} {source}")
    p.add_argument("--since", help="only items taken on or after this date (YYYY-MM-DD)")
    p.add_argument("--kinds", help="comma list of photo, raw, video, audio, sidecar, other (default: all)")
    p.add_argument("--offset", help="camera clock correction added to every date: seconds, or +1h, -30m, 2d")
    p.add_argument("--proxies", action="store_true", help="GoPro: also copy the .LRV/.THM proxies")
    p.add_argument("--whole", action="store_true", help="folder/card: every photo and video, not only DCIM etc.")
    p.add_argument("--no-verify", action="store_true", help="skip the checksum re-read (not with --delete-after)")
    p.add_argument("--delete-after", action="store_true", help="delete from the device once the copies are "
                   "verified (irreversible: needs --yes and typing DELETE, or --yes-delete)")
    p.add_argument("--yes-delete", action="store_true", help="scripts: confirm --delete-after without a prompt")




def run(args, ctx: Ctx) -> int:
    c = args.cmd
    if c in ("gui", "ui"):
        if getattr(args, "page", None):
            os.environ["GADGETRY_START_PAGE"] = args.page
        from .ui.app import main as gui_main
        return gui_main()
    if c == "install-desktop":
        if host_os() != "linux":                         # no freedesktop app menu: say what to do instead
            print(desktop_entry_unsupported(host_os()))
            return 0
        from .ui.app import install_desktop_entry
        print(install_desktop_entry())
        if args.autostart:
            from .automation.autorun import install_autostart
            print(install_autostart())
        return 0
    if c in ("daemon", "rules", "runs", "indicator"):
        return run_autorun(args, ctx)
    if c == "devices":
        return run_devices(args, ctx)
    if c == "storage" and args.op:
        return run_storage(args, ctx)
    if c == "camera":
        return run_camera(args, ctx)
    if c == "gopro":
        return run_gopro(args, ctx)
    if c == "import":
        return run_import(args, ctx)
    if c == "wireless":
        if args.op == "caps":
            print(json.dumps(adb_caps(), indent=1))
        elif args.op == "mdns":
            if not adb_caps()["mdns"]:
                print(f"adb {adb_caps()['version']} has no mdns support (needs platform-tools 30+; set GADGETRY_ADB)")
                return 1
            for s in mdns_services():
                print(f"{s['kind']:<8} {s['addr']:<22} {s['name']}")
        elif args.op == "tcpip":
            port = args.target or "5555"
            if not port.isdigit() or not 1024 <= int(port) <= 65535:
                raise BadInput(f"wireless tcpip [PORT]: {port!r} isn't a port number from 1024 to 65535")
            res = tcpip(pick(args.serial, ctx), int(port))
            print(res.out.strip())
            return 0 if res.ok else 1
        else:
            res = wireless(ctx, args.op, args.target, args.code)
            if not res.ok:
                print(res.out, file=sys.stderr)
            return 0 if res.ok else 1
        return 0
    if c == "debloat" and args.op == "import-uad":
        from .android import uadimport
        installed = apps.device_state(pick(args.serial, ctx))["installed"] if args.installed_only else None
        if args.url:
            url = uadimport.DEFAULT_URL if args.url == "default" else args.url
            if args.dry_run:
                print(f"dry run: would download {url} and convert it into debloat profiles")
                return 0
            confirm(args, f"download {url} (UAD-ng list, GPL-3.0)")
            res = uadimport.import_url(url, oem=args.oem, installed=installed)
        elif args.profile:
            res = uadimport.import_file(args.profile, oem=args.oem, installed=installed)
        else:
            raise BadInput("debloat import-uad FILE | --url [URL] [--oem BRAND] [--installed-only]")
        if not out(res, args.json):
            print(f"imported from {res['source']} ({res['licence']}):")
            for p in res["profiles"]:
                print(f"  {p['id']:<24} {p['rows']:>4} rows  ({p['excluded']} excluded)  {p['path']}")
        return 0
    if c == "debloat" and args.op in ("list", "import"):
        if args.op == "list":
            for p in debloat.load_profiles().values():
                print(f"{p['id']:<22} {len(p['packages']):>3} pkgs  {p['name']}{'' if p['builtin'] else '  (yours)'}")
        else:
            if not args.profile or not args.id:
                raise BadInput("debloat import FILE --id ID [--name NAME]")
            from pathlib import Path
            prof = debloat.profile_from_list(Path(args.profile).read_text(), pid=args.id, name=args.name or args.id,
                                             action=args.action)
            print(f"saved {len(prof['packages'])} packages -> {debloat.save_user_profile(prof)}")
        return 0
    if c == "apk" and args.op == "scan":
        lib = apklib.scan(args.folder)
        if not out(lib, args.json):
            for e in lib["entries"]:
                print(f"{e['package']:<45} {e['version_code']:>12} {e['version_name'] or '':<14} {e['kind']:<12}"
                      f"{len(e['splits'])} splits  {e['path']}")
            for e in lib["errors"]:
                print(f"unreadable: {e['path']}: {e['error']}")
        return 0
    if c == "settings" and args.op == "presets":
        for p in settingsprof.PRESETS:
            print(f"{p['id']:<18} {p['label']}" + (f"  params: {', '.join(x['name'] for x in p['params'])}"
                                                   if p.get("params") else ""))
        return 0
    if c == "backup":
        opts = {k: getattr(args, k) for k in ("only", "skip", "dcim", "no_whatsapp_trigger", "no_lock",
                                              "keep_versions", "wa_key_file", "dest")}
        backup.run(ctx, args.mode, args.serial, opts)
        return 0
    if c == "undo" and args.ids[:1] == ["list"]:
        return run_undo_list(args, ctx)
    if c == "undo" and args.ids and not (args.all_removed or args.batch):
        handled = undo_elsewhere(args.ids)
        if handled is not None:
            return handled

    if c == "caps":
        host = caps.host_info()
        try:
            dev = pick(args.serial, ctx)
        except SystemExit as e:
            if not out({"host": host, "phone": None, "error": str(e)}, args.json):
                print_host(host)
                print(e)
            return 1
        cp = caps.get(dev, refresh=True)
        if not out({"host": host, "phone": cp.to_dict()}, args.json):
            print_host(host)
            print_caps(cp)
        return 0

    dev = pick(args.serial, ctx)
    if c == "info":
        dd = info.dashboard(dev)
        if not out(dd, args.json):
            bt = dd["battery"]
            print(f"{dd['manufacturer']} {dd['model']} ({dd['device']}), Android {dd['android']} (SDK {dd['sdk']}), "
                  f"patch {dd['security_patch']}")
            print(f"battery {bt.get('level')}% {bt.get('status')} {bt.get('temp_c')}°C health {bt.get('health')}")
            for s in dd["storage"]:
                print(f"storage {human(s['used'])} used of {human(s['total'])} ({human(s['free'])} free)")
            print(f"uptime {(dd['uptime_s'] or 0) // 3600} h, CPU {dd['cpu_temp_c'] or '?'}°C, Wi-Fi IP {dd['wifi_ip'] or '-'}")
        return 0
    if c == "storage":
        s = info.storage_summary(dev)
        if not out(s, args.json):
            for k, v in s["categories"].items():
                print(f"{k:<16} {human(v)}")
            print("top apps (code + data):")
            for a in s["top_apps"]:
                print(f"  {human(a['total']):>10}  {a['package']}")
        return 0
    if c == "apps":
        rows = apps.list_apps(dev, user=args.user)
        f = args.filter
        rows = [r for r in rows if f == "all" or (f == "user" and not r["system"]) or (f == "system" and r["system"])
                or r["state"] == f]
        if args.search:
            rows = [r for r in rows if args.search.lower() in (r["package"] + r["label"]).lower()]
        if not out(rows, args.json):
            for r in rows:
                print(f"{r['package']:<50} {r['label'][:24]:<24} {r['state']:<9} {'sys' if r['system'] else 'user':<5}"
                      f"{r['version_code'] or '':>12}  {r['installer'] or ''}")
            print(f"{len(rows)} apps")
        return 0
    if c == "app":
        sure = args.yes
        if args.action in apps.NEEDS_GUARD:
            confirm(args, f"{args.action} {len(args.packages)} package(s)")
            sure = True                                   # --yes, or "y" typed at the prompt (clear-data needs it)
        params = {"permission": args.perm, "op": args.op, "mode": args.mode, "force": args.force,
                  "allow_gms": args.allow_gms, "backup_apk": not args.no_apk_backup,
                  "confirm_irreversible": sure, "dest": args.dest}
        res = apps.run_action(dev, ctx, args.action, args.packages, {k: v for k, v in params.items() if v is not None},
                              user=args.user)
        out(res, args.json)
        return 1 if res["failed"] else 0
    if c == "debloat":
        prof = debloat.get_profile(args.profile or "")
        if args.op == "preview":
            pv = debloat.preview(dev, prof, include_risky=args.risky, allow_gms=args.allow_gms)
            if not out(pv, args.json):
                for r in pv["rows"]:
                    mark = "[x]" if r["selected"] else "[ ]" if r["actionable"] else "   "
                    print(f"{mark} {r['risk']:<8} {r['package']:<48} {r['status']}")
                print(", ".join(f"{k}: {v}" for k, v in pv["counts"].items()))
            return 0
        pv = debloat.preview(dev, prof, include_risky=args.risky, allow_gms=args.allow_gms)
        if args.only:
            pk = [p.strip() for p in args.only.split(",") if p.strip()]
        else:
            pk = [r["package"] for r in pv["rows"] if r["actionable"] and
                  (r["selected"] or (args.caution and r["risk"] == "caution") or (args.risky and r["risk"] == "risky"))]
        confirm(args, f"apply profile {prof['id']} to {len(pk)} package(s)")
        res = debloat.apply(dev, ctx, prof, pk, include_risky=args.risky, allow_gms=args.allow_gms)
        out(res, args.json)
        return 1 if res["failed"] else 0
    if c == "apk":
        if args.op == "compare":
            rows = apklib.compare(dev, apklib.scan(args.folder), user=args.user)
            if not out(rows, args.json):
                for r in rows:
                    print(f"{r['status']:<16} {r['package']:<45} lib {r['version_code']:>12}  phone {r['device_version'] or '-'}")
            return 0
        only = [p.strip() for p in args.only.split(",") if p.strip()] if args.only else None
        confirm(args, "install/update APKs from the library")
        res = apklib.install_all(dev, ctx, args.folder, only, user=args.user)
        out(res, args.json)
        return 1 if any(not r["ok"] for r in res["results"]) else 0
    if c == "settings":
        if args.op == "snapshot":
            print(f"saved {settingsprof.save_snapshot(dev, args.name)}")
            return 0
        params = dict(p.split("=", 1) for p in args.param if "=" in p)
        target = settingsprof.preset_changes(args.preset, params) if args.preset else settingsprof.load_profile(args.file or "")
        if args.op == "diff":
            rows = settingsprof.diff(settingsprof.snapshot(dev), target, args.allow)
            if not out(rows, args.json):
                for r in rows:
                    if r["status"] != "same":
                        print(f"{r['status']:<13} {r['ns']}/{r['key']}: {r['current']!r} -> {r['value']!r}"
                              f"{'  (' + r['reason'] + ')' if r['reason'] else ''}")
            return 0
        confirm(args, "push these settings")
        res = settingsprof.apply(dev, ctx, target, allow=args.allow, label=args.preset or "profile")
        out(res, args.json)
        return 1 if res["failed"] else 0
    if c == "screenshot":
        print(maint.screenshot(dev))
        return 0
    if c == "record":
        maint.screenrecord(dev, ctx, args.seconds, display_id=args.display, size=args.size)
        return 0
    if c == "mirror":
        r = maint.scrcpy_start(dev.serial)
        print(f"scrcpy started (pid {r['pid']})")
        return 0
    if c == "logcat":
        try:
            maint.logcat(dev, ctx, args.pkg, args.prio, args.grep, max_lines=10 ** 9)
        except KeyboardInterrupt:
            pass
        return 0
    if c == "files":
        if args.op == "ls":
            for e in maint.ls(dev, args.path):
                print(f"{'d' if e['dir'] else '-'} {human(e['size']):>10}  {e['name']}")
        elif args.op == "pull":
            print(maint.pull(dev, ctx, args.path, args.dest))
        elif args.op == "push":
            if not args.dest:
                raise BadInput("files push LOCAL REMOTE_DIR")
            print(maint.push(dev, ctx, args.path, args.dest))
        else:
            confirm(args, f"delete {args.path} on the phone")
            print(maint.delete(dev, ctx, args.path, args.permanent))
        return 0
    if c == "reboot":
        confirm(args, f"reboot to {args.mode}")
        maint.reboot(dev, ctx, args.mode)
        return 0
    if c in ("trim-caches", "kill-all", "batterystats-reset"):
        maint.simple(dev, ctx, c)
        return 0
    if c == "listeners":
        print(json.dumps(maint.listeners(dev), indent=1))
        return 0
    if c == "undo":
        log = UndoLog(dev.key())
        if args.all_removed:
            ids = [r["id"] for r in log.pending_removals()]
        elif args.batch:
            ids = [r["id"] for r in log.entries() if r["batch"] == args.batch]
        else:
            ids = args.ids
        if not ids:
            print("nothing to undo")
            return 0
        confirm(args, f"undo {len(ids)} action(s)")
        res = undo_records(dev, log, ids, ctx)
        out(res, args.json) or print(res)
        return 1 if res["failed"] else 0
    raise BadInput(f"unknown command {c}")


# ---- every kind of device ---------------------------------------------------------------------------------------
def _volume_monitor():
    """GIO's volume monitor for camera.list_cameras, which must run on the main thread (the CLI's only thread).
    The default main context is iterated until idle (at most 1 s) so gvfs' remote monitors have delivered their
    volumes, as they would in the GUI's main loop. Tests replace this function with a fake monitor."""
    import gi
    gi.require_version("Gio", "2.0")
    from gi.repository import Gio, GLib
    mon = Gio.VolumeMonitor.get()
    mc, end = GLib.MainContext.default(), time.monotonic() + 1.0
    while mc.pending() and time.monotonic() < end:
        mc.iteration(False)
    return mon


def _camera_monitor():
    """What camera.list_cameras wants as `monitor`: GIO's volume monitor for the gvfs backend (Linux), None for wpd
    and gphoto2, which don't use GIO (so the CLI's camera commands work there without PyGObject)."""
    from .devices import camera
    return _volume_monitor() if camera.default_backend() == "gvfs" else None


def _camera_error(e: Exception) -> str:
    """Plain text for a failed camera listing: a missing PyGObject reads as the backend's own status text."""
    from .devices import camera
    if isinstance(e, BadInput):                       # BadInput is a ValueError: the backend's own message
        return str(e)
    return camera.platform_support()[1] if isinstance(e, (ImportError, ValueError)) else str(e)


def _csv(s: str | None, allowed, what: str) -> list[str]:
    ks = [k.strip().lower() for k in (s or "").split(",") if k.strip()]
    bad = [k for k in ks if k not in allowed]
    if bad:
        raise BadInput(f"unknown {what}: {', '.join(bad)} (use {', '.join(allowed)})")
    return ks


def print_cameras(cams: list[dict], help_if_none: bool) -> None:
    for d in cams:
        print(f"  {d['id']:<34} {d['kind']:<7} {d['protocol']:<4} {d['label']}{'  (mounted)' if d['mounted'] else ''}")
        if d.get("help"):
            print(f"      {d['help']}")
    if not cams:
        print("  none")
        if help_if_none:
            from .devices.camera import no_camera_help
            print("  Camera not showing up?\n    - " + "\n    - ".join(no_camera_help()))


def print_drives(drives: list[dict], full: bool = False) -> None:
    if not drives:
        print("  no SD card or USB drive found (internal and system disks are never listed)")
    for i, d in enumerate(drives, 1):
        print(f"  {i}  {d['device'] or '-':<12} {d['label']}"
              + ("" if d["media_available"] else "  (no card in the reader)") + ("  read-only" if d["read_only"] else ""))
        if full:
            print(f"       {d['bus'] or '?'} drive {d['drive']}")
            print(f"       confirm token: {d['confirm_token']}   partition table: {d['partition_table'] or '-'}")
        for v in d["volumes"]:
            print(f"       {v['device']:<14} {(v['fstype'] or '-'):<6} {(v['label'] or '-'):<12} {hsize(v['size']):>9}  "
                  + (f"mounted at {', '.join(v['mounts'])}" if v["mounts"] else "not mounted"))


def _support(kind: str) -> tuple[bool, str]:
    """storage / camera usable on this computer? (common.feature_support: the module's own platform_support()
    when it has one). On Linux, as before, the command itself reports a missing UDisks2 / gvfs."""
    if host_os() == "linux" and not (kind == "camera" and os.environ.get("GADGETRY_CAMERA_BACKEND")):
        return True, ""
    return feature_support(kind)


def _require(kind: str) -> None:
    ok, why = _support(kind)
    if not ok:
        raise BadInput(why)


def run_devices(args, ctx: Ctx) -> int:
    kinds = _csv(args.kind, DEVICE_KINDS, "device kind")
    res: dict = {}
    if "phone" in kinds:
        try:
            res["phones"] = list_devices()
        except (OSError, subprocess.SubprocessError) as e:
            res["phones"], res["phones_error"] = [], f"adb isn't usable ({e}); install adb or set GADGETRY_ADB"
    if "camera" in kinds:
        ok, why = _support("camera")
        if not ok:
            res["cameras"], res["cameras_error"] = [], why
        else:
            try:
                from .devices import camera
                res["cameras"] = [d.as_dict() for d in camera.list_cameras(_camera_monitor())]
            except (ImportError, ValueError, BadInput) as e:
                res["cameras"], res["cameras_error"] = [], _camera_error(e)
    if "gopro" in kinds:
        from .devices import gopro
        # Cheap: only addresses on camera-shaped networks are probed (a 172.2X.1YZ.* USB network, the 10.5.5.0/24
        # Wi-Fi AP), each with a short timeout. Nothing is probed on an ordinary network.
        try:
            res["gopros"] = [c for c in gopro.discover(timeout=0.8)["cameras"] if c.get("ok")]
        except BadInput as e:
            res["gopros"], res["gopros_error"] = [], str(e)
    if "storage" in kinds:
        ok, why = _support("storage")
        if not ok:
            res["storage"], res["storage_error"] = [], why
        else:
            try:
                from .devices import storage
                res["storage"] = storage.list_removable()
            except BadInput as e:
                res["storage"], res["storage_error"] = [], str(e)
    if out(res, args.json):
        return 0
    only = len(kinds) == 1
    if "phones" in res:
        print("Phones (adb):")
        for dv in res["phones"]:
            print(f"  {dv['serial']:<24} {dv['state']:<14} {dv.get('model', '')}{'  (wireless)' if dv['wireless'] else ''}")
            if dv["help"]:
                print("      " + dv["help"].replace("\n", "\n      "))
        if res.get("phones_error"):
            print("  " + res["phones_error"])
        elif not res["phones"]:
            print("  none. Check:\n    - " + "\n    - ".join(no_device_checklist()) if only else
                  "  none (USB debugging off? `gadgetry devices --kind phone` shows the checklist)")
        if not res.get("phones_error"):
            host = caps.host_info()
            if host["problem"]:
                print("  adb: " + host["problem"])
    if "cameras" in res:
        print("Cameras (USB, PTP/MTP):")
        if res.get("cameras_error"):
            print("  " + res["cameras_error"])
        else:
            print_cameras(res["cameras"], help_if_none=only)
    if "gopros" in res:
        print("GoPros (Open GoPro over USB or Wi-Fi):")
        for g in res["gopros"]:
            print(f"  {g['address']:<22} {g['model'] or 'GoPro'}  serial {g['serial'] or '?'}  via {g['via']}")
        if res.get("gopros_error"):
            print("  " + res["gopros_error"])
        elif not res["gopros"]:
            print("  none answered on a USB or Wi-Fi camera network (`gadgetry gopro discover` explains what to check)")
    if "storage" in res:
        print("SD cards and USB drives:")
        if res.get("storage_error"):
            print("  " + res["storage_error"])
        else:
            print_drives(res["storage"])
    return 0


# ---- history of every device -----------------------------------------------------------------------------------
UNDO_KINDS = {"phone": "phone: `gadgetry undo ID` reverses what can be reversed",
              "gopro": "GoPro: settings undo with `gadgetry gopro undo ADDR ID`; clock and deletions are final",
              "storage": "card/drive: formats and image restores are final",
              "media": "imports: files deleted from the device after a verified copy are final"}


def _undo_logs(filt: str = "") -> list[tuple[str, str, UndoLog]]:
    """(device key, kind, log) for every history under <home>/devices: phones (by ro.serialno), storage-*,
    media-* (imports that deleted from a device) and gopro-*."""
    found = []
    for f in sorted((home() / "devices").glob("*/undo.jsonl")):
        key = f.parent.name
        kind = next((k for k in ("storage", "media", "gopro") if key.startswith(k + "-")), "phone")
        if filt and filt != kind and filt not in key:
            continue
        found.append((key, kind, UndoLog(key)))
    return found


def run_undo_list(args, ctx: Ctx) -> int:
    from .common import safe_name
    filt = args.ids[1] if len(args.ids) > 1 else ""
    if args.serial and not filt:
        filt = safe_name(pick(args.serial, ctx).key())
    logs = _undo_logs(filt)
    rows = [dict(e, device=key, kind=kind) for key, kind, log in logs for e in log.entries()]
    if out(rows, args.json):
        return 0
    if not logs:
        print("no history yet" + (f" matching {filt!r}" if filt else ""))
    for key, kind, log in logs:
        print(f"{key}  ({UNDO_KINDS[kind]})")
        for e in log.entries():
            state = "undone" if e["undone"] else ("reversible" if e["reversible"] else "final")
            print(f"  {e['id']}  {e['ts']}  {e['action']:<18} {str(e['target'])[:45]:<45} {state:<10} {e['batch']}")
    return 0


def undo_elsewhere(ids: list[str]) -> int | None:
    """`undo ID...` is for phones; ids from a GoPro, card or import history get an explanation instead. Returns None
    when some ids may still be phone records (the caller carries on with the phone)."""
    found = {}
    for key, kind, log in _undo_logs():
        if kind != "phone":
            for e in log.entries():
                if e["id"] in ids:
                    found[e["id"]] = (key, kind, e)
    for rid, (key, kind, e) in found.items():
        if kind == "gopro" and e["reversible"] and not e["undone"]:
            print(f"{rid} is a GoPro record ({e['action']} {e['target']}): with the camera connected, run "
                  f"`gadgetry gopro undo ADDR {rid}`")
        else:
            print(f"{rid} ({key}: {e['action']} {e['target']}) can't be undone: "
                  f"{e.get('note') or ('already undone' if e['undone'] else 'it is final')}")
    if not found:
        return None
    return None if any(i not in found for i in ids) else 1


# ---- SD cards and USB drives -----------------------------------------------------------------------------------
def _storage_target(t: str) -> str:
    """The number from `storage list` or a mount point -> a UDisks path; /dev nodes and UDisks paths pass through.
    storage.py re-reads UDisks and applies its hard guard (never the system disk) on every call anyway."""
    from .devices import storage
    t = (t or "").strip()
    if t.isdigit():
        drives = storage.list_removable()
        if not 1 <= int(t) <= len(drives):
            raise BadInput(f"no drive number {t}: `gadgetry storage list` shows {len(drives)} removable drive(s)")
        return drives[int(t) - 1]["drive"]
    if _is_mount_path(t):
        real = os.path.realpath(t)
        for d in storage.list_removable():
            for v in d["volumes"]:
                if any(os.path.normcase(os.path.realpath(m)) == os.path.normcase(real) for m in v["mounts"]):
                    return v["block"]
        raise BadInput(f"{t} isn't where a removable drive is mounted (see `gadgetry storage list`)")
    return t


def _is_mount_path(t: str, platform: str | None = None) -> bool:
    """A mount point the user typed rather than a drive number, /dev node or UDisks path: an absolute POSIX path
    (/media/…, /run/media/…, macOS /Volumes/…), or on Windows a drive letter (E:, E:\\) or a path on one."""
    if host_os(platform) == "windows" and re.match(r"^[A-Za-z]:([\\/]|$)", t or ""):
        return True
    return (t or "").startswith("/") and not t.startswith(("/dev/", "/org/freedesktop/"))


# Where removable media get mounted, per system: Linux udisks/fstab, macOS /Volumes. On Windows every drive letter
# except the system drive may be a card reader.
REMOVABLE_ROOTS = {"linux": ("/media/", "/run/media/", "/mnt/"), "mac": ("/Volumes/",)}


def _on_removable_root(real: str, platform: str | None = None, env: dict | None = None) -> bool:
    plat = host_os(platform)
    if plat == "windows":
        env = os.environ if env is None else env
        sysdrive = (env.get("SystemDrive") or "C:").rstrip("\\/").upper()
        m = re.match(r"^([A-Za-z]:)", real)
        return bool(m) and m[1].upper() != sysdrive
    return real.startswith(REMOVABLE_ROOTS[plat])


def _mounted_volume(spec: str):
    """(volume dict, drive dict) of the one mounted filesystem behind a storage TARGET."""
    from .devices import storage
    snap, drive, block = storage._resolve(None, _storage_target(spec))
    vols = [snap.volume(p) for p in ([block] if block else sorted(snap.by_drive.get(drive, [])))]
    vols = [v for v in vols if v["mounts"]]
    if not vols:
        raise BadInput(f"nothing on {spec} is mounted: run `gadgetry storage mount {spec}` first")
    if len(vols) > 1:
        raise BadInput(f"{spec} has {len(vols)} mounted volumes: give the mount point instead")
    return vols[0], snap.drive_info(drive)


def run_storage(args, ctx: Ctx) -> int:
    if args.op != "captest":                              # the capacity test only needs a mounted folder
        _require("storage")
    from .devices import storage
    op = args.op
    if op == "list":
        drives = storage.list_removable()
        if not out(drives, args.json):
            print_drives(drives, full=True)
        return 0
    if op == "captest":
        path = args.path
        if not Path(path).is_dir():
            path = _mounted_volume(path)[0]["mounts"][0]
        limit = parse_size(args.limit) if args.limit else None
        if not args.dry_run:
            print(storage.CAPACITY_WARNING, file=sys.stderr if args.json else sys.stdout)
            confirm(args, f"run the capacity test on {path}")
        res = storage.capacity_test(ctx, path, limit_bytes=limit)
        out(res, args.json)
        return 0 if args.dry_run or res["passed"] else 1
    target = _storage_target(args.target)
    if op == "info":
        snap, drive, _ = storage._resolve(None, target)
        d = snap.drive_info(drive)
        for v in d["volumes"]:
            if v["mounts"]:
                try:
                    v["space"] = storage.usage(v["mounts"][0])
                    v["camera_card"] = storage.detect_dcim(v["mounts"][0])
                except OSError as e:
                    v["space_error"] = str(e)
        if not out(d, args.json):
            print(f"{d['label']}  ({d['device'] or 'no device'}, {d['bus'] or '?'} bus)")
            for k in ("vendor", "model", "serial", "media", "partition_table", "confirm_token", "drive"):
                print(f"  {k.replace('_', ' '):<16} {d[k] or '-'}")
            print(f"  {'size':<16} {hsize(d['size'])}" + ("" if d["media_available"] else " (no card in the reader)"))
            print(f"  {'can':<16} " + ", ".join(k for k in ("ejectable", "can_power_off") if d[k]).replace("_", " ")
                  + ("  read-only" if d["read_only"] else ""))
            for v in d["volumes"]:
                print(f"  volume {v['device']}: {v['fstype'] or 'no filesystem'} {v['version']} label {v['label'] or '-'}"
                      f" uuid {v['uuid'] or '-'}, {hsize(v['size'])}")
                if v.get("space"):
                    u = v["space"]
                    print(f"    mounted at {v['mounts'][0]}: {hsize(u['used'])} used, {hsize(u['free'])} free"
                          + (" (read-only)" if u["read_only"] else ""))
                    cc = v["camera_card"]
                    if cc["camera_card"]:
                        print(f"    camera card: {', '.join(cc['dcf_folders']) or 'video folders'}"
                              + (f" ({cc['camera_hint']})" if cc["camera_hint"] else ""))
        return 0
    if op == "mount":
        where = storage.mount(ctx, target)
        out({"mount_point": where, "dry_run": ctx.dry_run}, args.json)
        return 0
    if op == "unmount":
        n = storage.unmount(ctx, target)
        if not out({"unmounted": n, "dry_run": ctx.dry_run}, args.json) and n == 0:
            print("nothing was mounted")
        return 0
    if op == "eject":
        out(storage.eject(ctx, target), args.json)
        return 0
    if op == "check":
        r = storage.check_filesystem(ctx, target, unmount_first=args.unmount)
        if not out(r, args.json) and r.get("reason"):
            print(r["reason"])
        if r.get("dry_run"):
            return 0
        return 0 if r["checked"] and r.get("consistent") else 1
    if op == "repair":
        fn = getattr(storage, "repair_filesystem", None)
        if fn is None:
            raise BadInput("repair is for macOS and Windows; on Linux unmount the card and run fsck.vfat -a / "
                           "fsck.exfat yourself (`storage check` shows whether it's needed)")
        snap, drive, _ = storage._resolve(None, target)
        d, tok = snap.drive_info(drive), snap.token(drive)
        if not args.dry_run and (args.confirm or "").strip() != tok:
            raise BadInput(f"repair can change or drop damaged files on {d['label']} ({d['device']}). Preview with -n, "
                           f"then add --confirm {tok}")
        confirm(args, f"repair the filesystem on {d['label']} ({d['device']})")
        res = fn(ctx, target, confirm=args.confirm)
        out(res, args.json)
        return 0 if res.get("dry_run") or res.get("repaired") else 1
    if op == "backup":
        res = storage.backup_image(ctx, target, args.dest, compress=args.gz)
        out(res, args.json)
        return 1 if res.get("cancelled") else 0
    if op in ("format", "restore"):
        snap, drive, _ = storage._resolve(None, target)
        d, tok = snap.drive_info(drive), snap.token(drive)
        if not args.dry_run and (args.confirm or "").strip() != tok:
            raise BadInput(f"{op} erases everything on {d['label']} ({d['device']}). Check it's the right card "
                           f"(`gadgetry storage list`), preview with -n, then add --confirm {tok}")
        confirm(args, f"ERASE everything on {d['label']} ({d['device']}) and {op} it")
        if op == "format":
            res = storage.format_card(ctx, target, label=args.label, fstype={"fat32": "vfat"}.get(args.fs, args.fs),
                                      partition_table=not args.no_partition_table, confirm=args.confirm)
            out(res, args.json)
            return 0
        res = storage.restore_image(ctx, target, args.image, confirm=args.confirm, verify=not args.no_verify)
        out(res, args.json)
        return 1 if res.get("cancelled") or res.get("verified") is False else 0
    raise BadInput(f"unknown storage command {op}")


# ---- cameras (PTP/MTP through gvfs) ---------------------------------------------------------------------------
def _find_camera(dev_id: str):
    from .devices import camera
    try:
        return camera.find_camera(dev_id, _camera_monitor())
    except ImportError as e:
        raise BadInput(_camera_error(e))


def _gphoto2(dev, ctx: Ctx):
    """A GPhoto2 for this camera; raises a plain BadInput when the gphoto2 command is missing."""
    from .devices import camera
    if dev.backend == "wpd":
        raise BadInput("the camera clock, battery and settings go through gphoto2, and this camera is reached through "
                       "Windows Portable Devices, which doesn't offer them (importing works)")
    g = camera.GPhoto2(dev.usb_port, ctx)
    if not dev.usb_port:
        ctx.log("(the camera's USB port is unknown: gphoto2 uses the first camera it finds)")
    return g


def _release(dev, ctx: Ctx) -> None:
    """gvfs keeps the camera's USB interface claimed while it is mounted, so gphoto2 can't reach it. Releasing it
    changes nothing on the camera (it's the file manager's 'eject'), so it also happens in a dry run."""
    from .devices import camera
    if dev.backend == "gvfs" and dev.mounted:
        ctx.log(f"releasing {dev.label} from the file manager (gvfs) so gphoto2 can reach it")
        camera.unmount(dev, ctx)


def run_camera(args, ctx: Ctx) -> int:
    _require("camera")
    from .devices import camera
    if args.op == "list":
        try:
            cams = [d.as_dict() for d in camera.list_cameras(_camera_monitor())]
        except ImportError as e:
            raise BadInput(_camera_error(e))
        if not out(cams, args.json):
            print_cameras(cams, help_if_none=True)
        return 0
    dev = _find_camera(args.id)
    if args.op == "info":
        inf = camera.camera_info(dev, ctx)
        if args.gphoto2:
            g = _gphoto2(dev, ctx)
            _release(dev, ctx)
            try:
                inf.update({k: v for k, v in g.summary().items() if v and k != "text"})
            except BadInput as e:
                inf["gphoto2_error"] = str(e)
        if not out(inf, args.json):
            print(f"{inf['label']}  ({inf['kind']}, {inf['protocol']}{', mounted' if inf['mounted'] else ''})")
            for k in ("id", "manufacturer", "model", "serial", "firmware", "battery", "usb_port", "uri"):
                if inf.get(k):
                    print(f"  {k.replace('_', ' '):<12} {inf[k]}")
            for s in inf["storages"]:
                print(f"  storage {s['name'] or '(root)'}: " + (s["error"] if s.get("error") else
                      f"{hsize(s.get('free'))} free of {hsize(s.get('size'))}" + (" (read-only)" if s.get("readonly") else "")))
            if inf.get("gphoto2_error"):
                print("  gphoto2: " + inf["gphoto2_error"])
            elif not inf["gphoto2"]:
                print("  (install gphoto2 for battery level, settings and setting the clock)")
        return 0
    if args.op == "ls":
        items = list(camera.CameraSource.from_device(dev, ctx).list_media())
        rows = [{"id": it.id, "name": it.name, "folder": it.folder, "size": it.size, "kind": it.kind,
                 "mtime": it.mtime, "storage": it.extra.get("storage", ""), "group": it.group} for it in items]
        if not out(rows, args.json):
            for it in items:
                when = time.strftime("%Y-%m-%d %H:%M", time.localtime(it.mtime)) if it.mtime else "?"
                print(f"{it.kind:<8} {hsize(it.size):>10}  {when}  "
                      f"{(it.extra.get('storage') + '/') if it.extra.get('storage') else ''}{it.folder}/{it.name}")
            print(f"{len(items)} file(s), {hsize(sum(max(i.size, 0) for i in items))}")
        return 0
    if args.op == "set-clock":
        g = _gphoto2(dev, ctx)
        confirm(args, f"set the clock of {dev.label} to this computer's time")
        _release(dev, ctx)
        g.set_clock()
        return 0
    if args.op == "config":
        g = _gphoto2(dev, ctx)
        if args.action != "list" and not args.name:
            raise BadInput("camera config ID get NAME | set NAME VALUE (names from `camera config ID list`)")
        if args.action == "set":
            if args.value is None:
                raise BadInput("camera config ID set NAME VALUE")
            confirm(args, f"set {args.name} = {args.value} on {dev.label}")
        _release(dev, ctx)
        if args.action == "list":
            entries = g.list_config()
            if not out(entries, args.json):
                print("\n".join(entries))
        elif args.action == "get":
            cfg = g.get_config(args.name)
            if not out(cfg, args.json):
                print(f"{cfg.get('label', args.name)}: {cfg.get('current', '?')}"
                      + (" (read-only)" if cfg.get("readonly") else ""))
                if cfg["choices"]:
                    print("  choices: " + ", ".join(cfg["choices"]))
        else:
            g.set_config(args.name, args.value)
        return 0
    raise BadInput(f"unknown camera command {args.op}")


# ---- GoPro (Open GoPro HTTP) -----------------------------------------------------------------------------------
def _gopro_target(t: str | None):
    """A preset id -> its change rows; anything else is read as a snapshot/profile JSON file."""
    from .devices import gopro
    if not t:
        raise BadInput("give a preset id (`gopro settings ADDR presets`) or a snapshot/profile JSON file")
    if t in {p["id"] for p in gopro.PRESETS}:
        return gopro.preset_changes(t)
    return gopro.load_profile(t)


GOPRO_FILE_OPS = ("gpx", "chapters", "merge", "hilights")


def _gopro_gpx(args, ctx: Ctx) -> int:
    from .library import chapters, gpmf
    explicit = [Path(p) for p in args.paths if Path(p).is_file()]
    found = [f for f in chapters.scan([p for p in args.paths if not Path(p).is_file()]) if chapters.parse_name(f.name)]
    recs = chapters.group(explicit + found, loose=True)
    if not recs:
        raise BadInput("no GoPro videos found (names like GX010123.MP4, GOPR0123.MP4, GS010123.360)")
    max_dop = args.max_dop if args.max_dop and args.max_dop > 0 else None
    out = Path(args.output) if args.output else None
    combined = out is not None and out.suffix.lower() == ".gpx" and not out.is_dir()
    results, tracks, wpts = [], [], []
    for rec in recs:
        files = [c.path for c in rec.chapters]
        if combined:
            r = {"recording": rec.name, "chapters": [str(f) for f in files], "gpx": str(out)}
            try:
                tel = gpmf.read_recording(files, cancel=ctx.cancelled)
            except (OSError, gpmf.GPMFError) as e:
                results.append({**r, "status": "error", "message": str(e)})
                continue
            pts = gpmf.filter_points(tel.points, max_dop)
            r.update(gps=tel.gps, highlights=[round(h.t, 3) for h in tel.highlights], summary=gpmf.summary(pts),
                     status="no-telemetry" if not tel.has_track else "no-gps" if not tel.gps else
                     "no-fix" if not pts else "ok", message=tel.message)
            if pts:
                tracks.append((rec.name, pts))
                wpts += [(f"{rec.name} {n}", p) for n, p in gpmf.hilight_waypoints(tel, pts)] if args.hilights else []
            csv_path = out.with_name(f"{out.stem}-{rec.name}.csv")
            if args.csv and pts and csv_path.exists() and not args.yes:
                r["message"] = f"{csv_path} already exists (add --yes to overwrite)"
            elif args.csv and pts and not ctx.dry_run:
                gpmf.write_text(csv_path, gpmf.csv_text(pts))
                r["csv"] = str(csv_path)
            results.append(r)
            continue
        dest = out or files[0].parent
        if out and not ctx.dry_run:
            out.mkdir(parents=True, exist_ok=True)
        try:
            results.append(gpmf.export_recording(files, dest / f"{files[0].stem}.gpx", max_dop=max_dop, csv=args.csv,
                                                 hilights=args.hilights, name=rec.name, ctx=ctx, overwrite=args.yes))
        except (OSError, gpmf.GPMFError) as e:
            results.append({"recording": rec.name, "chapters": [str(f) for f in files], "status": "error",
                            "message": str(e)})
        if rec.missing:
            results[-1]["message"] = (results[-1].get("message") or "") + " " + rec.gap_message()
    if combined and tracks:
        if out.exists() and not args.yes:
            raise BadInput(f"{out} already exists (add --yes to overwrite)")
        elif ctx.dry_run:
            ctx.log(f"[dry-run] would write {out} ({len(tracks)} track(s))")
        else:
            gpmf.write_gpx(out, tracks, wpts)
    if (rc := out_ok(results, args.json)) is not None:
        return rc
    for r in results:
        sm = r.get("summary") or {}
        line = f"{r['recording']:<12} {r['status']:<12}"
        if sm.get("points"):
            line += (f" {sm['points']} points, {sm['distance_m'] / 1000:.2f} km, max {sm['max_speed_mps'] * 3.6:.1f} "
                     f"km/h, {sm['start']} to {sm['end']}")
        if r.get("dropped"):
            line += f" ({r['dropped']} dropped: no fix or DOP > {max_dop})"
        if r.get("highlights") and args.hilights:
            line += f", {len(r['highlights'])} HiLight(s)"
        print(line)
        if r["status"] in ("written", "ok", "dry-run") and not combined:
            print(f"             -> {r['gpx']}" + (f" + {r['csv']}" if r.get("csv") else ""))
        if r.get("message", "").strip():
            print("             " + r["message"].strip())
    if combined and tracks and not ctx.dry_run:
        print(f"wrote {out} ({len(tracks)} track(s))")
    good = any(r["status"] in ("written", "ok", "dry-run") for r in results)
    return 0 if good else 1


def out_ok(rows, as_json: bool) -> int | None:
    """--json: print and return the exit code (0 if anything was written), else None."""
    if not as_json:
        return None
    print(json.dumps(rows, indent=1, default=str))
    return 0 if any(r.get("status") in ("written", "ok", "dry-run") for r in rows) else 1


def _merge_progress():
    last = {}

    def cb(plan, st: dict):
        now = time.monotonic()
        if now - last.get(plan.recording.name, 0) < 3 and not st.get("done"):
            return
        last[plan.recording.name] = now
        print(f"  {plan.recording.name}: {100 * st['fraction']:.0f}% ({hsize(st['bytes'])} of about "
              f"{hsize(st['bytes_total'])})", flush=True)
    return cb


def run_gopro_files(args, ctx: Ctx) -> int:
    """gpx / chapters / merge / hilights: GoPro video files on this computer. No camera is contacted."""
    from .library import chapters, gpmf
    op = args.op
    if args.json:                                     # keep stdout pure JSON
        ctx = Ctx(log=lambda m: None, dry_run=ctx.dry_run, cancel=ctx.cancel_event)
    if op == "gpx":
        return _gopro_gpx(args, ctx)
    if op == "chapters":
        recs = chapters.group(chapters.scan(args.paths))
        rows = []
        for r in recs:
            ok, why = r.mergeable()
            rows.append({"recording": r.name, "folder": str(r.folder), "kind": r.kind, "size": r.size,
                         "chapters": [{"chapter": c.chapter, "file": c.path.name, "size": c.size} for c in r.chapters],
                         "missing": [r.chapter_file(n) for n in r.missing], "mergeable": ok, "why": why})
        if not out(rows, args.json):
            for r, row in zip(recs, rows):
                n = len(r.chapters)
                state = ("can merge" if row["mergeable"] else "GAP" if r.missing else "360: not merged"
                         if r.kind == "360" else "single file")
                print(f"{r.name:<12} {n} chapter{'s' if n != 1 else ' '} {hsize(r.size):>10}  {state:<16} {r.folder}")
                for c in r.chapters:
                    print(f"    {c.chapter:>2}  {c.path.name:<16} {hsize(c.size):>10}")
                if r.missing:
                    print("    " + r.gap_message())
            if not recs:
                print("no GoPro videos found (names like GX010123.MP4, GOPR0123.MP4, GS010123.360)")
        return 0
    if op == "merge":
        plans = chapters.plan_merges(args.paths, args.output)
        if not plans:
            print("nothing to merge: no recording with more than one chapter")
            return 0
        hint = chapters.install_hint()
        if all(hint in p.problems for p in plans):
            raise BadInput(hint)
        res = chapters.merge_all(plans, ctx, None if args.json else _merge_progress())
        if not out(res, args.json):
            for r in res:
                if r["status"] == "skipped":
                    print(f"skipped {r['recording']}: {r['error']}")
                elif r["status"] == "failed":
                    print(f"FAILED  {r['recording']}: {r['error']}")
        return 0 if res and all(r["status"] in ("merged", "dry-run") for r in res) else 1
    if op == "hilights":
        rows = []
        for f in args.files:
            tel = gpmf.read_telemetry(f, cancel=ctx.cancelled)
            rows.append({"file": f, "duration_s": round(tel.duration, 3),
                         "hilights": [{"t": round(h.t, 3), "source": h.source, "kind": h.kind} for h in tel.highlights]})
            if args.ffmetadata:
                dest = Path(args.ffmetadata) if len(args.files) == 1 else \
                    Path(args.ffmetadata).with_name(f"{Path(f).stem}-{Path(args.ffmetadata).name}")
                if dest.exists() and not args.yes:
                    raise BadInput(f"{dest} already exists (add --yes to overwrite)")
                if ctx.dry_run:
                    print(f"[dry-run] would write {dest}")
                else:
                    gpmf.write_text(dest, gpmf.ffmetadata(tel.highlights, tel.duration))
                rows[-1]["ffmetadata"] = str(dest)
        if not out(rows, args.json):
            for r in rows:
                print(f"{r['file']}: {len(r['hilights'])} HiLight(s)")
                for n, h in enumerate(r["hilights"], 1):
                    print(f"  {n:>3}  {gpmf.fmt_time(h['t'])}  ({h['t']:.3f} s, {h['source']}"
                          + (f" {h['kind']}" if h["kind"] else "") + ")")
                if r.get("ffmetadata") and not ctx.dry_run:
                    print(f"  wrote {r['ffmetadata']}")
        return 0
    raise BadInput(f"unknown gopro command {op}")


def run_gopro(args, ctx: Ctx) -> int:
    op = args.op
    if op in GOPRO_FILE_OPS:
        return run_gopro_files(args, ctx)
    from .devices import gopro
    if op == "discover":
        res = gopro.discover(manual=args.address)
        ok = [c for c in res["cameras"] if c.get("ok")]
        if not out(res, args.json):
            for c in ok:
                print(f"{c['address']:<22} {c['model'] or 'GoPro'}  serial {c['serial'] or '?'}  firmware "
                      f"{c['firmware'] or '?'}  via {c['via']}{' (' + c['ifname'] + ')' if c.get('ifname') else ''}")
            if not ok:
                print("no GoPro answered. Check:\n  - " + "\n  - ".join(res["hints"]))
        return 0 if ok else 1
    if op == "settings" and args.action == "presets":
        rows = [{**p, "kind": "preset"} for p in gopro.PRESETS] + [{**p, "kind": "saved"} for p in gopro.list_profiles()]
        if not out(rows, args.json):
            for p in gopro.PRESETS:
                print(f"{p['id']:<14} {p['label']}  ({', '.join(p['models'])})")
            for p in gopro.list_profiles():
                print(f"saved          {p['path']}  ({p['keys']} settings{', ' + p['model'] if p['model'] else ''})")
        return 0
    cam = gopro.GoPro(args.addr, ctx)
    if op == "state":
        st = cam.state()
        if not out(st, args.json):
            print(f"{cam.label()} at {cam.host} ({cam.via})  serial {st.get('serial') or '?'}  "
                  f"firmware {st.get('firmware') or '?'}")
            print(f"  battery   {st['battery_pct'] if st['battery_pct'] is not None else '?'}%"
                  + ("  charging" if st["charging"] else ""))
            print(f"  SD card   {st['sd_status']}, {hsize(st['sd_free_bytes'])} free, about "
                  f"{st['video_remaining_min'] if st['video_remaining_min'] is not None else '?'} min of video / "
                  f"{st['photos_remaining'] if st['photos_remaining'] is not None else '?'} photos left")
            print(f"  on card   {st['videos'] if st['videos'] is not None else '?'} videos, "
                  f"{st['photos'] if st['photos'] is not None else '?'} photos")
            flags = [k for k in ("recording", "busy", "overheating", "cold", "turbo", "usb_connected",
                                 "usb_controlled", "ap_on") if st.get(k)]
            print("  status    " + (", ".join(f.replace("_", " ") for f in flags) or "idle"))
        return 0
    if op == "ls":
        items = gopro.GoProSource(cam, include_proxies=args.proxies).list_media()
        rows = [{"id": it.id, "name": it.name, "size": it.size, "kind": it.kind, "group": it.group,
                 "mtime": it.mtime} for it in items]
        if not out(rows, args.json):
            for it in items:
                when = time.strftime("%Y-%m-%d %H:%M", time.localtime(it.mtime)) if it.mtime else "?"
                print(f"{it.kind:<8} {hsize(it.size):>10}  {when}  {it.id}")
            print(f"{len(items)} file(s), {hsize(sum(max(i.size, 0) for i in items))} (bursts' sizes are unknown)")
        return 0
    if op == "set-clock":
        confirm(args, f"set the clock of {cam.label()} at {cam.host} to this computer's time")
        out(cam.set_datetime(), args.json)
        return 0
    if op == "wired-control":
        cam.enable_wired_control(args.state == "on")
        if not ctx.dry_run:
            print(f"wired USB control {args.state}")
        return 0
    if op == "settings":
        if args.action == "snapshot":
            print(f"saved {gopro.save_snapshot(cam, args.name)}")
            return 0
        target = _gopro_target(args.target)
        if args.action == "diff":
            rows = gopro.diff(cam.settings(), target, cam.info()["model"])
            if not out(rows, args.json):
                for r in rows:
                    if r["status"] != "same":
                        print(f"{r['status']:<12} {r['setting']:>4} {r['name']}: {r['current_label']} -> "
                              f"{r['value_label']}{'  (' + r['reason'] + ')' if r['reason'] else ''}")
                if all(r["status"] == "same" for r in rows):
                    print("the camera already matches")
            return 0
        try:
            only = [int(x) for x in re.split(r"[,\s]+", args.only.strip()) if x] if args.only else None
        except ValueError:
            raise BadInput(f"--only {args.only!r}: setting ids are numbers, e.g. --only 2,3,121")
        confirm(args, f"push settings from {args.target} to {cam.label()}")
        res = gopro.apply(cam, ctx, target, only=only, label=Path(args.target).stem)
        out(res, args.json)
        return 1 if res["failed"] else 0
    if op == "undo":
        if args.ids == ["list"]:
            ents = UndoLog(cam.key()).entries()
            if not out(ents, args.json):
                for e in ents:
                    state = "undone" if e["undone"] else ("reversible" if e["reversible"] else "final")
                    print(f"{e['id']}  {e['ts']}  {e['action']:<15} {e['detail'] or e['target']:<40} {state}")
            return 0
        confirm(args, f"undo {len(args.ids)} GoPro change(s)")
        res = gopro.undo(cam, ctx, args.ids)
        out(res, args.json) or print(res)
        return 1 if res["failed"] else 0
    raise BadInput(f"unknown gopro command {op}")


# ---- import ------------------------------------------------------------------------------------------------------
def _folder_source(p: Path, args, ctx: Ctx):
    from .devices import storage
    src = None
    real = str(p.resolve())
    if _on_removable_root(real) and _support("storage")[0]:
        # A mounted card: use its filesystem UUID as the source id, so a re-run still recognises what was imported
        # if the card comes back under another mount point. Without UDisks it works the same by path.
        try:
            for d in storage.list_removable():
                for v in d["volumes"]:
                    if v["mounts"] and os.path.normcase(os.path.realpath(v["mounts"][0])) == os.path.normcase(real):
                        src = storage.StorageSource.from_volume(v, d, whole_card=args.whole)
        except (BadInput, OSError):
            pass
    src = src or storage.StorageSource(p, whole_card=args.whole)
    if not src.whole_card and not src._dirs():
        ctx.log(f"{p} has no DCIM or other camera folder: importing every photo and video under it")
        src.whole_card = True
    return src


def _import_source(spec: str, args, ctx: Ctx):
    p = Path(spec).expanduser()
    if p.is_dir():
        return _folder_source(p, args, ctx)
    kind, _, rest = spec.partition(":")
    if kind == "camera" and rest:
        from .devices import camera
        return camera.CameraSource.from_device(_find_camera(rest), ctx)
    if kind == "gopro" and rest:
        from .devices import gopro
        return gopro.GoProSource(gopro.GoPro(rest, ctx), include_proxies=args.proxies, ctx=ctx)
    if kind == "phone":
        raise BadInput("importing from a phone over adb isn't supported yet. Set the phone's USB mode to File transfer "
                       "and import it as a camera: `gadgetry camera list`, then `gadgetry import camera:ID LIBRARY`.")
    if spec.isdigit() or spec.startswith(("/dev/", "/org/freedesktop/UDisks2/")):
        from .devices import storage
        vol, drive = _mounted_volume(spec)
        src = storage.StorageSource.from_volume(vol, drive, whole_card=args.whole)
        if not src.whole_card and not src._dirs():
            src.whole_card = True
        return src
    raise BadInput(f"{spec}: no such folder, and not camera:ID, gopro:ADDR or a card number from `storage list`")


def run_import(args, ctx: Ctx) -> int:
    from .library import media
    from . import sources
    kinds = _csv(args.kinds, sources.KINDS, "kind") if args.kinds else None
    offset = parse_offset(args.offset) if args.offset else 0
    delete = args.delete_after
    if delete and args.no_verify:
        raise BadInput("--delete-after only ever deletes verified copies: drop --no-verify")
    if delete and not args.dry_run and not args.yes_delete:
        if not args.yes:
            raise BadInput("--delete-after deletes the originals from the device and can't be undone. Preview with "
                           "-n, then add --yes and type DELETE when asked (scripts: --yes-delete)")
        if not sys.stdin.isatty():
            raise BadInput("--delete-after needs DELETE typed on a terminal; in scripts use --yes-delete")
    src = _import_source(args.source, args, ctx)
    if delete and not src.can_delete():
        raise BadInput(f"{src.label} doesn't allow deleting files (read-only, locked, or not supported)")
    if args.proxies and src.kind != "gopro":
        ctx.log("(--proxies only applies to GoPro imports)")
    plan = media.plan_import(src, args.library, layout=args.layout or media.DEFAULT_LAYOUT, since=args.since,
                             kinds=kinds, clock_offset=offset)
    sm = plan.summary()
    if not args.json:
        print(f"{sm['source']} ({src.kind}) -> {sm['library']}")
        print(f"  to copy: {sm['copy']} file(s), {hsize(sm['copy_bytes'])}; already in the library: {sm['duplicate']}; "
              f"imported earlier: {sm['imported']}" + (f"; left out by --since/--kinds: {sm['filtered']}"
                                                       if sm["filtered"] else ""))
        if offset:
            print(f"  clock offset: {offset:+.0f} s added to every date")
    if delete and not args.dry_run and not args.yes_delete:
        ans = input(f"After each verified copy, DELETE the originals from {src.label}. This can't be undone.\n"
                    "Type DELETE to go ahead: ")
        if ans.strip() != "DELETE":
            raise SystemExit("aborted: nothing was copied or deleted")
    res = media.run_import(plan, ctx, verify=not args.no_verify, delete_after=delete,
                           confirm_delete=delete and not ctx.dry_run,
                           progress=None if (args.json or ctx.dry_run) else _tty_progress("import"))
    out({"plan": sm, "rows": plan.rows(), "result": res}, args.json)
    return 1 if res["failed"] else 0


# ---- automations: the background service, its rules and run log (autorun.py) -----------------------------------
def add_autorun_parsers(sub):
    d = sub.add_parser("daemon", help="background service: run each device's automations when it's plugged in")
    d.add_argument("--headless", action="store_true", help="no GTK at all (single-board computers, servers); "
                   "status goes to the log, the state file and the indicator hook")
    d.add_argument("--no-tray", action="store_true", help="no tray icon even when there is a display")
    r = sub.add_parser("rules", help="automations: list | show | add | enable | disable | remove | test")
    r.add_argument("op", choices=["list", "show", "add", "enable", "disable", "remove", "test"])
    r.add_argument("rule", nargs="?", help="rule id (or the start of one)")
    r.add_argument("--kind", choices=["card", "camera", "gopro", "phone"])
    r.add_argument("--id", dest="dev_id", help="device id (adb serial, card serial/UUID, camera id, GoPro serial) "
                   "or * for any device of that kind")
    r.add_argument("--connection", default="any", help="any (default), adb, mtp, usb, wifi, mass-storage")
    r.add_argument("--task", action="append", default=[], help="do[:key=value,...] or JSON, in order; tasks: import, "
                   "backup, set_clock, gopro_preset, screenshot, apk_backup, gpx, merge_chapters, eject")
    r.add_argument("--name", default="")
    r.add_argument("--disabled", action="store_true", help="add it switched off")
    r.add_argument("--allow-delete-after", action="store_true", help="let an import task with delete_after=true and "
                   "verify=true delete verified originals from the device")
    r.add_argument("--wait-minutes", type=float, help="how long to wait for a locked or unauthorized phone "
                   "(default 10)")
    r.add_argument("--stop-on-error", action="store_true", help="skip the remaining tasks after one fails")
    r.add_argument("--device", help="test: a made-up device KIND:ID[:CONNECTION] instead of a connected one")
    r.add_argument("--path", help="test with --device: the folder that stands for the device's card (import preview)")
    rn = sub.add_parser("runs", help="recent automation runs", conflict_handler="resolve")
    rn.add_argument("-n", "--count", type=int, default=20, help="how many (default 20)")
    i = sub.add_parser("indicator", help="status outputs of the service: `indicator test STATE` drives them once")
    i.add_argument("op", choices=["test", "show"])
    i.add_argument("state", nargs="?", help="idle, waiting, working, done, error or attention")
    i.add_argument("--message", default="")
    i.add_argument("--device-label", default="Test device")


def _print_rule(r: dict, full: bool = False) -> None:
    flag = "refused" if r["errors"] else "on" if r.get("enabled", True) else "off"
    print(f"{str(r.get('id', ''))[:8]}  {flag:<7} {r.get('name') or '-'}")
    print(f"          {r['summary']}")
    for e in r["errors"]:
        print(f"          refused: {e}")
    for w in r["warnings"]:
        print(f"          note: {w}")
    if full:
        print(json.dumps({k: v for k, v in r.items() if k not in ("errors", "warnings", "summary")}, indent=1,
                         ensure_ascii=False))


def _print_run(rec: dict) -> None:
    mark = {"ok": "ok   ", "error": "ERROR"}.get(rec.get("result"), str(rec.get("result")))
    who = (rec.get("rule") or {}).get("name") or (rec.get("device") or {}).get("label")
    print(f"{rec.get('ts', '')[:19]}  {mark} {who}  ({(rec.get('device') or {}).get('connection', '')}, "
          f"{rec.get('duration_s', 0):.0f} s, {hsize(rec.get('bytes') or 0)}){'  preview' if rec.get('dry_run') else ''}")
    print(f"      {rec.get('message', '')}")
    for t in rec.get("tasks", []):
        print(f"      {'✔' if t.get('ok') else '✖'} {t.get('do'):<15} {t.get('duration_s', 0):>6.1f} s  {t.get('message', '')}")


def run_autorun(args, ctx: Ctx) -> int:
    from .automation import autorun, automations, indicator
    c = args.cmd
    if c == "daemon":
        tray = not (args.headless or args.no_tray)
        return autorun.Daemon(headless=args.headless, tray=tray, dry_run=args.dry_run).run()
    if c == "runs":
        recs = autorun.recent_runs(max(1, args.count))
        if not out(recs, args.json):
            for rec in recs:
                _print_run(rec)
            if not recs:
                print(f"no automation runs yet ({autorun.runs_path()})")
        return 0
    if c == "indicator":
        cfg = autorun.indicator_config()
        if args.op == "show":
            res = {"config": cfg, "file": str(automations.path()), "state_file": str(indicator.state_file_default()),
                   "state": indicator.read_state_file(), "daemon_running": automations.daemon_running()}
            if not out(res, args.json):
                print(f"settings in {res['file']} (\"indicator\"): command={cfg.get('command')!r} "
                      f"state_file={cfg.get('state_file')!r}")
                print(f"service running: {'yes' if res['daemon_running'] else 'no'}; last state: "
                      + (json.dumps(res["state"], ensure_ascii=False) if res["state"] else "none"))
            return 0
        state = indicator.check_state(args.state or "")
        sinks = indicator.sinks_from_config(cfg, log=True, write_default=False)
        if not any(not isinstance(s, indicator.LogSink) for s in sinks):
            print(f"(no indicator command or state file set in {automations.path()}: only printing)")
        st = indicator.Status(sinks)
        if state != "idle":
            st.set("test", state, args.message or indicator.LABELS[state], args.device_label)
        snap = st.snapshot()
        for s in sinks:
            if isinstance(s, indicator.CommandSink):
                s.close(snap, wait=2.0)
                for argv, env in s.calls:
                    print("ran: " + " ".join(argv) + "  " + " ".join(f"{k}={v!r}" for k, v in env.items()))
        return 0
    # rules
    op = args.op
    if op == "list":
        rules = autorun.list_rules()
        if not out(rules, args.json):
            for r in rules:
                _print_rule(r)
            if not rules:
                print(f"no automations yet ({automations.path()}). Add one with `gadgetry rules add`, or switch on "
                      "\"Import automatically\" for a device in the app.")
            print(f"service: {'running' if automations.daemon_running() else 'not running'}"
                  + ("; paused" if autorun.is_paused() else ""))
        return 0
    if op == "add":
        if not args.kind or not args.dev_id or not args.task:
            raise BadInput("rules add --kind KIND --id ID|* --task do[:k=v,...] [--task ...] [--name NAME]")
        tasks = [autorun.parse_task(t) for t in args.task]
        rule = autorun.new_rule(args.kind, args.dev_id, tasks, name=args.name, connection=args.connection,
                                enabled=not args.disabled, created_by="cli",
                                allow_delete_after=True if args.allow_delete_after else None,
                                wait_minutes=args.wait_minutes, stop_on_error=True if args.stop_on_error else None)
        autorun.add_rule(rule)
        if not out(rule, args.json):
            print(f"added rule {rule['id']}")
            _print_rule(autorun.list_rules({"rules": [rule]})[0])
        return 0
    if not args.rule:
        raise BadInput(f"rules {op} ID (ids from `gadgetry rules list`)")
    if op == "show":
        data = automations.load()
        r = autorun.find_rule(args.rule, data)
        rr = autorun.list_rules({"rules": [r]})[0]
        if not out(rr, args.json):
            _print_rule(rr, full=True)
        return 0
    if op in ("enable", "disable"):
        r = autorun.set_enabled(args.rule, op == "enable")
        print(f"rule {r['id'][:8]} ({r.get('name')}) {'on' if r['enabled'] else 'off'}")
        return 0
    if op == "remove":
        r = autorun.remove_rule(args.rule)
        print(f"removed rule {r['id'][:8]} ({r.get('name')})")
        return 0
    if op == "test":
        rule = autorun.get_rule(args.rule)
        errs = autorun.validate_rule(rule)
        if errs:
            raise BadInput("this rule is refused:\n  - " + "\n  - ".join(errs))
        if args.device:
            dev = autorun.parse_device(args.device)
            if args.path:
                dev.path = str(Path(args.path).expanduser())
        else:
            m = rule["match"]
            devs = [d for d in autorun.scan_once(log=ctx.log) if autorun.rule_matches(rule, d)]
            if not devs:
                raise BadInput(f"no connected device matches this rule ({m['kind']} {m['id']}, {m.get('connection')}); "
                               "plug it in, or test with --device KIND:ID[:CONNECTION] [--path DIR]")
            dev = devs[0]
        print(f"preview of rule {rule['id'][:8]} ({rule.get('name')}) on {dev.label} ({dev.kind} {dev.id}, "
              f"{dev.connection}); nothing is changed")
        rec = autorun.preview(rule, dev, log=print)
        if not out(rec, args.json):
            _print_run(rec)
        return 0 if rec.get("result") == "ok" else 1
    raise BadInput(f"unknown rules command {op}")
