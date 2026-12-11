# Gadgetry guide

The full reference: every page, command, safety rule and data location. For an overview, screenshots and
installation, see the [README](../README.md).

- [Platforms](#platforms)
- [Phones](#phones) · [Cameras](#cameras) · [GoPros](#gopros) · [SD cards and USB drives](#sd-cards-and-usb-drives)
- [Import](#import) · [Background service and automations](#background-service-and-automations)
- [History and undo](#history-and-undo) · [Safety](#safety) · [Data locations](#data-locations)
- [Code layout](#code-layout) · [Tests](#tests) · [Not verified on real hardware](#not-verified-on-real-hardware)

## Platforms

Gadgetry is built and used on Linux (developed on Pop!_OS 22.04, GNOME). The Windows and macOS code paths are written from the
platforms' documentation and checked by tests that fake the OS (`tests/test_platform.py`: captured `ipconfig` /
`ifconfig` output, Windows paths and file names). **Nobody has run Gadgetry on real Windows or macOS yet**, so
treat everything in those two columns as "should work, untested". Builds: `packaging/BUILDING.md` (unsigned).

| Feature | Linux | Windows 10/11 | macOS 11+ |
|---|---|---|---|
| Desktop app (GTK 3) and CLI | works (system GTK 3 + PyGObject) | untested: MSYS2 GTK 3 + PyGObject, or the PyInstaller build | untested: Homebrew `gtk+3` + `pygobject3`, or the .app |
| Phones over adb (apps, debloat, APKs, settings, files, screenshots, logcat) | works; needs `adb` and a udev rule (Debian's `adb` package brings it) | untested; needs Google's platform-tools (not bundled) and the phone's USB driver: Samsung Android USB Driver for Samsung, Google USB Driver for Pixel, the maker's for others | untested; needs platform-tools (`brew install --cask android-platform-tools`); no driver |
| Phone backup (`phone_backup.py`) | works | untested; file names Windows refuses (`: ? * …`) are stored with look-alike characters | untested; same layout as Linux |
| Mirroring | `scrcpy` on PATH | `scrcpy` on PATH or next to gadgetry.exe | `brew install scrcpy` |
| GoPros over USB (GoPro Connect) | works; NCM network via the kernel's `cdc_ncm` | untested; Windows 11 has the NCM driver built in (Microsoft also lists Windows 10 1903+); found through `ipconfig` | untested; NCM is built in; found through `ifconfig` |
| GoPros over Wi-Fi (10.5.5.9) | works once joined to the camera's network | untested, same | untested, same |
| Import from a folder or a card reader | works | untested; drive letters (`E:\`), names mapped as above, case-insensitive clashes handled, long paths get `\\?\` | untested; `/Volumes/…`, case-insensitive clashes handled |
| Cameras / phones in file mode (PTP/MTP) | works through gvfs | untested; native backend `camera_win` (WPD); when `camera.platform_support()` says no, a status page gives the reason | untested; backend `camera_gphoto` (gphoto2 from Homebrew); same status page when it can't work |
| SD cards and USB drives (list, mount, eject, check, format, image backup, capacity test) | works through UDisks2; also image restore | untested; PowerShell's Storage module (`storage_win`); format, check, drive letters and image backup need **Run as administrator**; Repair instead of fsck; no image restore; cards refresh every 3 s while the card pages or device list are open | untested; `diskutil` (`storage_mac`); image backup asks for an administrator password; Repair; no image restore; same 3 s refresh |
| App menu entry | `gadgetry install-desktop` | the Inno Setup installer adds a Start-menu entry | drag `gadgetry.app` to Applications |
| Single window | Gtk.Application (D-Bus) | lock file in `%APPDATA%\Gadgetry` | lock file in `~/Library/Application Support/Gadgetry` |
| Data / settings folder | `~/.local/share/gadgetry`, `~/.config/gadgetry` | `%LOCALAPPDATA%\Gadgetry`, `%APPDATA%\Gadgetry` | `~/Library/Application Support/Gadgetry` (both) |

What each OS can't do, and why:

- **Windows:** SmartScreen warns about the unsigned exe (More info > Run anyway). adb needs the phone maker's
  USB driver for most brands. Card formatting, checks and image backups need the app started as administrator;
  image restore is refused (raw disk writes).
- **macOS:** Gatekeeper blocks the unsigned, un-notarised app once (right-click > Open, or `xattr -dr
  com.apple.quarantine gadgetry.app`). A build runs only on the CPU type it was made on (arm64 or x86_64).
  Android File Transfer or OpenMTP can hold a phone's USB connection and keep adb from seeing it. Image restore
  onto a card is refused (it would need a root `dd` behind a password prompt).
- **Both:** `exiftool` and `ffprobe` are optional, as on Linux. Dark mode follows the system setting at start-up
  (GNOME on Linux also follows changes live).

## Phones

Gadgetry adapts to the phone: on connect it probes the Android version, skin (One UI, HyperOS/MIUI, ColorOS/OxygenOS, Funtouch/OriginOS, EMUI, stock), device type and users, then greys out what the phone can't do and explains OEM refusals in plain words.

| Page / command | What it does |
|---|---|
| **Overview** (`info`, `storage` with no subcommand, `devices`, `caps`, `wireless`) | Phone picker with each phone's state and how to fix it (unauthorized, no permissions/udev, offline, recovery…). Health check: security patch age, verified boot, removable preinstalled apps, outdated library APKs. Dashboard: model, Android version and patch, battery %/temperature/health/charging, `/data` usage, RAM, uptime, temperatures from `dumpsys thermalservice` (sysfs as a fallback), Wi-Fi IP. Also "what's using storage" (`dumpsys diskstats`: categories and biggest apps). Wireless ADB helper (see the limits below). |
| **Apps** (`apps`, `app ACTION PKG...`) | Every package, including ones removed for user 0, with label (best effort), versionCode, installer, system/user, enabled/disabled/removed and size. Search and filter, multi-select and bulk actions. Actions: uninstall for user 0, restore, disable, enable, force-stop, clear cache (Android 14+), clear data, grant/revoke runtime permission, app-ops, battery-optimisation whitelist, save APK, launch. A detail view lists permissions and app-ops. Other Android users (work profile, Dual Messenger) can be picked; a locked Secure Folder is refused with the reason. Mixed selections only act on the rows that make sense. |
| **Debloat** (`debloat list/preview/apply/import/import-uad`) | JSON profiles: package, action (`uninstall` / `disable`), risk (`safe` / `caution` / `risky`) and a note. The preview compares a profile with the phone and shows what would happen to each package. Safe rows are pre-ticked, caution rows are offered unticked, and risky rows need "include risky". The whole apply is one undo batch. On Android 17+ system apps are disabled instead of removed (Android 17 refuses removal over adb), and the preview says so. **Import community list (UAD-ng)…** converts the Universal Android Debloater list (GPL-3.0, from a file or a confirmed download; it is never bundled) into per-brand profiles, all rows unticked and protected packages dropped. |
| **APK library** (`apk scan/compare/install`) | Reads a folder of `.apk`, `.apks`, `.xapk`/`.apkm` and split-APK folders. Package and versionCode come from a pure-Python binary-XML parser (`axml.py`, no aapt). Each entry is marked missing, update, same, newer-on-phone or superseded. One click installs or updates everything missing or older. Splits go through `install-multiple`, choosing base + feature splits + best ABI + nearest density + all languages. XAPK OBBs are pushed. Signature mismatches, downgrades and the like are explained in plain words. |
| **Settings** (`settings snapshot/presets/diff/apply`) | Snapshots `settings list system/secure/global` to JSON. Pushes a snapshot, your own profile or a preset after a diff. Presets: animations 0.5x/off/1x, stay awake while charging, private DNS host/automatic, screen timeout, show touches, battery %, font size. |
| **Backup** (`backup pull/push-dry-run/devices`) | Runs `phone_backup.py` (`gadgetry/android/`) as a job with a live log and lists existing backups in `~/PhoneBackups`. With dry run on, `pull` only prints its command and runs phone_backup's own read-only `push --dry-run`. |
| **Tools** (`screenshot`, `record`, `mirror`, `logcat`, `files`, `reboot`, `trim-caches`, `kill-all`, `batterystats-reset`, `listeners`) | Screenshot (`exec-out screencap -p`). Screen record (time limit, pulled, then deleted from the phone). scrcpy mirroring (1280 px, 30 fps). Logcat by app process, priority and text, with a bounded buffer and a Stop button. Files under `/sdcard`: browse, pull, upload, and delete into a trash. Reboot to system/recovery/bootloader. Clear all caches, kill background apps, reset battery stats, wake/lock, media rescan. Type text and open a URL on the phone. Per-folder sizes. A review of apps with accessibility, notification-listener or device-admin access, where you can turn the first two off. |
| **Undo history** (`undo list`, `undo ID...`, `undo --all-removed`, `undo --batch B`) | Every real change, newest first (`undo list` shows every device's history). Undo one entry, a batch, or **"Restore everything I removed"**, which reverses all uninstalls and disables made with gadgetry. |

Bundled debloat profiles live in `gadgetry/profiles/`; your own go in `profiles/` in the data folder (`~/.local/share/gadgetry/profiles/` on Linux, see "Data locations"), where the same id overrides a bundled one. A profile with `"preselect": ["safe", "caution"]` pre-ticks its caution rows too, which suits a profile made from your own earlier choices (for example to re-apply after a factory reset or on a new phone).

| Profile | Rows | What's in it |
|---|---|---|
| `samsung` | 53 | Bixby, telemetry, game, AR and partner apps |
| `google` | 29 | preinstalled Google apps; never Play services, Play Store or WebView |
| `generic` | 27 | AOSP extras, carrier and partner installers |

### Phone compatibility

`gadgetry caps` (or the phone's overview in the app) shows what was detected. What it handles:

- **Device states:** `no permissions` (prints the udev rule to copy), `unauthorized`, `offline`, recovery/sideload/bootloader. Only ready phones can be acted on. A second adb fighting over the server ("server version doesn't match") is flagged with the fix.
- **OEM switches:** Xiaomi "USB debugging (Security settings)" / "Install via USB", Oppo/realme/OnePlus "Disable permission monitoring", Vivo equivalents. The first refusal is explained once and the rest of the batch is skipped instead of failing package by package.
- **Android versions:** 6 (no `cmd`: `pm install-existing`, no `pidof`/`logcat --pid`), 14+ (old-target-SDK installs retried with `--bypass-low-target-sdk-block`, longer screen recordings), 15+ (archived apps), 17+ (system apps disabled instead of removed; HyperOS refusing disable too is reported as not possible).
- **Users:** every `pm`/`cmd package`/`appops` call carries `--user`; undo records the user.
- **Other:** screen recording retries at 1280x720 when the encoder refuses native resolution; TV launches via LEANBACK; Wi-Fi IP doesn't assume `wlan0`; multi-line settings values are re-read one by one; unreadable `Android/data` folders are reported instead of silently backing up nothing.
- **Not supported:** HarmonyOS NEXT/5 (not Android; uses `hdc`). Samsung Auto Blocker can't be detected over adb; it's in the "No phone found?" checklist.

### Wireless ADB with an older adb

Debian's and Ubuntu's `adb` package (**28.0.2** on Debian 12 / Ubuntu 22.04) has **no `adb pair` and no `adb mdns`**. Android 11+ "Wireless debugging" pairing needs Google's platform-tools 30+. Gadgetry detects which adb it has; with an old one it offers the classic route instead:

1. Connect by USB and press **Enable TCP/IP**, or run `gadgetry wireless tcpip 5555`.
2. **Connect** to the phone's IP (the UI shows it), or run `gadgetry wireless connect IP:5555`.

The classic route is unencrypted on the LAN and lasts until the phone reboots. With platform-tools 30+ on PATH (or `GADGETRY_ADB=/path/to/adb`), the Pair button and mDNS discovery switch on automatically.

## Cameras

Cameras show up through gvfs as `gphoto2://` (PTP) or `mtp://` (MTP) devices; Gadgetry reads them through GIO, so nothing extra is needed. Phones with USB debugging off and GoPros in MTP mode appear here too, told apart by USB vendor id and name.

| Command | What it does |
|---|---|
| `camera list` | Connected cameras with a stable id (vendor:product:serial when the camera reports a serial), kind and protocol. With none, a checklist: USB mode (PTP/MTP/"PC connection", not tethering or charge-only), data cable, auto power-off, other photo apps holding the camera. |
| `camera info ID [--gphoto2]` | Model, USB ids, each card/storage with free space. `--gphoto2` adds battery level, firmware and serial. |
| `camera ls ID` | Photos and videos in DCIM, Sony `PRIVATE/M4ROOT`, AVCHD and the like, across both card slots; RAW+JPG(+XMP/WAV) pairs are grouped. |
| `camera set-clock ID` | Sets the camera clock to this computer's time (gphoto2: `datetime`, `datetimeutc` or the Canon/Nikon sync toggle). The one camera-changing action. |
| `camera config ID list` / `get NAME` / `set NAME VALUE` | Camera settings through gphoto2. |
| `import camera:ID LIBRARY` | Import (see below). |

gphoto2 can't reach a camera while gvfs holds it, so the commands that need it release the camera from the file manager first (that's the file manager's "eject"; nothing changes on the camera). Without gphoto2 they say so; listing and importing work without it. Errors such as "Could not claim the USB device" (-53), a sleeping camera or the wrong USB mode come with a plain-language fix.

### Cameras on Windows and macOS

The camera code picks a backend per system; `GADGETRY_CAMERA_BACKEND=gvfs|wpd|gphoto2` overrides it.

- **Windows: Windows Portable Devices, nothing to install.** Gadgetry drives the Windows shell (the same access Explorer has to a phone or camera under "This PC") through PowerShell: one call lists the devices, one lists every photo and video, and one helper process copies and deletes for the whole import. Phones carry their USB serial, so a phone that is also on adb shows up once. Listing goes at a few hundred files a second; copies at Explorer's MTP speed (typically 10-40 MB/s) plus a fraction of a second per file. Deleting after import is best effort: many cameras refuse, and Windows may ask you to confirm in its own dialog. The WPD COM API itself isn't scriptable (no IDispatch) and would need compiled interop code, so it isn't used.
- **macOS: gphoto2.** macOS has no built-in MTP, so cameras (PTP) and Android phones (MTP) go through `gphoto2` (`brew install gphoto2`; Gadgetry also looks in `/opt/homebrew/bin` and `/usr/local/bin`). macOS's `ptpcamerad` (Photos, Image Capture) grabs a device as soon as it's plugged in, and gphoto2 then reports "Could not claim the USB device". Quit Photos and Image Capture, set Image Capture to open no application for the device, and run `killall ptpcamerad` just before importing; Gadgetry explains this but never kills it itself. Google has discontinued Android File Transfer for the Mac; [OpenMTP](https://openmtp.ganeshrvel.com) is a free app for browsing a phone. gphoto2 opens the device again for every command (about a second each), and copies show no progress until each file is done.
- **gphoto2 elsewhere.** The gphoto2 backend also works on Linux (gvfs must release the device first) and on Windows with a gphoto2 build, but libgphoto2 on Windows needs the WinUSB driver (Zadig), which takes the device away from Explorer.

In the app, these two backends have no plug-in signal: cameras are listed (in the background, it takes a few seconds) at start, when the device list opens and on Rescan. There is no Release button, since nothing holds the device between commands. Camera settings and the clock work through gphoto2; for a Windows Portable Devices camera they are greyed out with the reason. The CLI's camera commands don't need PyGObject on these backends.

## GoPros

Open GoPro needs a HERO9 Black (firmware 01.70+) or a HERO10 Black or newer (01.10+). Over USB, set the camera's Preferences > Connections > USB Connection to **GoPro Connect**: it appears as a network device, and the camera answers at `172.2X.1YZ.51:8080` (XYZ = the last three digits of its serial). Over Wi-Fi, join the camera's access point and use `10.5.5.9`. Turning the access point on needs Bluetooth on current models, which Gadgetry doesn't do yet.

| Command | What it does |
|---|---|
| `gopro discover [--address ADDR]` | Probes only camera-shaped networks (a `172.2X.1YZ.*` USB network, the `10.5.5.0/24` access point) plus any address you give; with nothing found, explains what to check. |
| `gopro state ADDR` | Battery, SD card status and free space, remaining video/photos, recording, overheating, USB control. |
| `gopro ls ADDR [--proxies]` | Media, with video chapters grouped and bursts/time-lapses expanded into their files. |
| `gopro set-clock ADDR` | Date, time and time zone (HERO11+; HERO9/10 without zone). Logged as final. |
| `gopro wired-control ADDR on\|off` | Lets the camera be controlled over the cable (HERO10+). |
| `gopro settings ADDR snapshot` / `presets` / `diff X` / `apply X [--only IDS]` | Save the current settings, list presets (4K60 wide, 5.3K30, 1080p120, auto power-down) and saved snapshots, compare, push one by one. Settings the model doesn't have are skipped and reported. |
| `gopro undo ADDR list` / `gopro undo ADDR ID...` | Settings changes go back to their previous options. |
| `import gopro:ADDR LIBRARY [--proxies]` | Import; over Wi-Fi turbo transfer is switched on for the import and restored afterwards; dropped downloads resume. |

### GoPro video files: GPS tracks, HiLights, chapters

These work on files already on the computer (a card, a folder, a library); no camera is contacted.

| Command | What it does |
|---|---|
| `gopro gpx FILE_OR_FOLDER... [-o OUT.gpx\|DIR] [--csv] [--max-dop 5] [--hilights]` | GPX 1.1 track per recording; a recording's chapters become one continuous track. Points without a fix or with DOP above `--max-dop` (0 keeps all) are dropped. `--csv` adds 2D/3D speed per point, `--hilights` adds HiLights as waypoints. Prints points, distance, max speed, start and end. Existing files are only overwritten with `-y`. |
| `gopro hilights FILE... [--ffmetadata OUT]` | HiLight tags in seconds; optionally as an ffmpeg chapter list (`ffmpeg -i in.MP4 -i OUT -map 0 -map_chapters 1 -c copy out.MP4`). |
| `gopro chapters FOLDER...` | Recordings and their chapter files, with gaps (a missing chapter) named. |
| `gopro merge FOLDER_OR_FILES... [-o DIR] [-n]` | Joins each recording's chapters into `GX010123-merged.MP4` next to them (or in DIR), losslessly with ffmpeg. `-n` prints the exact ffmpeg command. |

- **Telemetry** is read by `gpmf.py` in pure Python, from GoPro's GPMF spec ([gpmf-parser](https://github.com/gopro/gpmf-parser)): GPS5 (HERO5–11) and GPS9 (HERO11 and HERO13, MAX2; preferred when present, since it carries per-point time, DOP and fix). HERO12 has no GPS receiver, so its files say "no GPS in this file". Only the telemetry tables and samples are read, never the video, so a 4 GB chapter costs a few KB of reading. GPS5 point times come from the second-by-second GPSU timestamp spread over the samples; they may be up to a second off.
- **HiLights:** `HMMT` in the file header (HERO4–7) and the `HLMT` entries of the header's GPMF box (HERO8+). HiLights added later in the Quik app aren't in the file.
- **Merge** needs `ffmpeg` and `ffprobe` (`sudo apt install ffmpeg`; on Windows `winget install Gyan.FFmpeg`; on macOS `brew install ffmpeg`). It keeps video, audio, the GPMF telemetry track (so a GPX still works from the merged file) and the creation time. It drops the timecode (`tmcd`) and `fdsc` tracks and the file header (camera settings and HiLights). MAX `.360` recordings are listed but not merged, because a merged `.360` without GoPro's header doesn't open as 360 video. A gap refuses the merge. Free space for the whole output is checked first. The result is written as a hidden `.partial` file, checked (duration, telemetry track intact) and only then renamed. On failure or cancel the partial file is deleted, and the chapters are never touched.
- **In the app.** On the Import page (cards, cameras, GoPros), once GoPro videos have been seen, "After import: GoPro videos" offers **Merge split recordings (chapters) into one file** and **Save GPS tracks (GPX)**. Both are off by default and remembered. They run as follow-up steps of the import job, on the newly imported videos only, and each recording gets a line in the job log: merged, or not merged and why (a missing chapter, a `.360` file, ffmpeg missing), GPX written, or no GPS. In Preview mode nothing is written: the log shows the exact ffmpeg command, as it will run on the copies in the library, and the GPX files that would be written. Stop cancels the running merge and deletes its partial file. Without ffmpeg/ffprobe the merge switch is greyed out and shows how to install it. The automatic import of that device takes the same two options. Below the plan, "GoPro videos already in your library" works on a folder (the library by default): **Find split recordings…** lists each recording with its chapters, size and any gap, with a Merge button each, and **Export GPS tracks…** writes a GPX next to every recording that has GPS. Both follow Preview/Live like every other job.
- **Not verified on camera files:** everything was tested on MP4s synthesized by the tests (`tests/test_gpmf.py`, `tests/test_chapters.py`), including real ffmpeg 4.4 merges. Still to check: GPSU timing against GPS9 on a HERO11, the HLMT layout on HERO8–13 and MAX2 (it follows ExifTool and community decoders), and merging real HEVC/AAC chapters with ffmpeg 5+.

## SD cards and USB drives

TARGET is the number from `storage list`, a mount point, or: on Linux a `/dev` node or a UDisks drive path; on macOS a disk identifier (`disk4`, `disk4s1`); on Windows a drive letter (`E:`) or `PhysicalDrive2`. The confirm token is the drive's serial, or on macOS the disk identifier (diskutil reports no serial). `storage repair TARGET --confirm TOKEN` (macOS `diskutil repairVolume`, Windows `Repair-Volume`) repairs a damaged filesystem; image restore is Linux-only.

| Command | What it does |
|---|---|
| `storage list` / `info TARGET` | Removable drives and their volumes, with the camera layout on a card (DCIM folders, a camera guess), free space and the drive's confirm token. |
| `storage mount` / `unmount` / `eject TARGET` | Mount where the desktop would; eject unmounts everything, then ejects the card (readers keep their other slots) or powers off a USB stick. |
| `storage check TARGET [--unmount]` | Read-only filesystem check (fsck without repairing). exFAT needs `exfatprogs` and a recent UDisks. |
| `storage captest PATH [--limit SIZE]` | Fake-capacity / bad-card test in the spirit of f3: fills free space with verifiable files, reads them back, deletes them. Tells corrupted data from data that comes back from the wrong place (a fake card). |
| `storage format TARGET [--label L] [--fs vfat\|exfat] [--no-partition-table] --confirm TOKEN` | Like the SD Association's formatter: FAT32 up to 32 GB, exFAT above, one MBR partition aligned to 4 MiB (SDHC) or 16 MiB (SDXC). |
| `storage backup TARGET DEST.img [--gz]` / `restore TARGET IMAGE --confirm TOKEN` | Whole-card image with a sha256 and a `.json` description; restore refuses an image bigger than the card and reads the card back to verify. |
| `import /media/$USER/CARD LIBRARY` | Import from a mounted card (or any folder). |

`gadgetry storage` with no subcommand still shows the phone's storage use.

### SD cards on macOS and Windows

Same commands, same confirm token and Preview, through built-in tools only (`storage_mac.py`, `storage_win.py`; tested against recorded command output, not yet on real Macs or PCs).

- **macOS** uses `diskutil` (TARGET: `disk4`, `/dev/disk4s1`, a `/Volumes/…` path or the list number). Only physical disks that aren't internal (a card in the built-in SD slot is the one exception), aren't disk images and don't hold the running system are listed. The confirm token is the disk identifier (diskutil shows no serial). Format runs `diskutil eraseDisk FAT32|ExFAT NAME MBR /dev/diskN`; diskutil picks the partition offset itself. Image backup asks for an administrator password (`dd` of `/dev/rdiskN`) and can't be cancelled midway. Image restore isn't supported.
- **Windows** uses PowerShell's Storage module (TARGET: `E:`, `PhysicalDrive2` or the list number). Boot/system disks, disks holding the Windows folder or a page file, and internal NVMe/SATA/RAID disks are never listed. Format, check, drive letters and image backup need Gadgetry started with **Run as administrator**. Windows can't format FAT32 above 32 GB, so cards that big get exFAT. Eject is Explorer's own Eject, which refuses while files are open. Unmount only removes the drive letter. FAT32/exFAT checks run `chkdsk X:` without `/f`. Image restore isn't supported.
- **Hotplug:** no signals there; `storage.watch(callback)` polls a cheap in-process fingerprint every few seconds while the GUI asks it to.

## Import

`gadgetry import SOURCE LIBRARY`, where SOURCE is a mounted card or any folder, `camera:ID`, `gopro:ADDR` or a card number from `storage list`. Phones import through `camera:ID` in file-transfer mode; importing over adb isn't built.

- **Layout.** `--layout` is a folder pattern inside the library, default `{year}/{year}-{month}-{day}`. Tokens: `{year}` `{month}` `{day}` `{camera}` `{kind}` `{ext}` `{source}`. Files without a date go to `undated/`. Names are kept; a different file with the same name gets `_1`, `_2`, and RAW+JPG+XMP groups stay together.
- **Dates.** EXIF/QuickTime via `exiftool`, else `ffprobe` for videos, else the device's timestamp. For cameras and GoPros the plan uses the device timestamp and re-reads the date from the downloaded copy.
- **Clock offset.** `--offset` (seconds, or `+1h`, `-30m`, `2d`) is added to every date, for a camera whose clock was wrong.
- **Filters.** `--since YYYY-MM-DD` and `--kinds photo,raw,video,...`; sidecars (XMP, LRV, THM) ride along with their file.
- **Dedupe.** The library keeps `.import-index.json` (sha256 and size of every file). Files already in the library are skipped, even from another device, and a re-run skips what was imported before. Files put there by other tools are found by name and size, then compared by hash.
- **Verify.** Each file is copied into `.import-tmp/`, synced, checked against the device's size (and, for cards, re-read and compared by sha256), then moved into place without ever overwriting. `--no-verify` skips the re-read.
- **Delete after import.** `--delete-after` removes a group from the device only once every file in it has a verified copy (copied now, or an earlier copy re-checked now). It can't be undone, so it needs `--yes` plus typing DELETE at the prompt, or `--yes-delete` in scripts, and never runs with `--no-verify` or in a dry run.
- **Dry run.** `-n` prints the plan and every file that would be copied and deleted.
- **Resumable.** Cancel or unplug at any point: the next run continues, and partial files never land in the library. Progress lines are printed every few seconds.

### In the app: new vs already imported, automatic import, slow transfers

- **New vs already there.** The Import page plans as soon as it opens (read-only, nothing copied) and says how many files are new and how many are already in the library (imported before, or identical to a file there). Card, camera and GoPro pages show "N new since the last import", counted from the library index without hashing (not for phones in file-transfer mode, whose listing is slow).
- **Import automatically when this is connected.** A switch on the Import page and on each card, camera and GoPro page, off by default and set per device: a card by its volume serial (a USB card reader reports one serial for every card), a camera by its USB serial, a GoPro by its serial. It's stored as an automation rule with one import task in `automations.json` in the settings folder (`automations.py`; the same file the background service reads). When such a device is plugged in (UDisks, the GIO volume monitor and the network monitor on Linux; the card watch and Rescan on Windows and macOS, where the card watch keeps running while a card has the switch on), a normal import job starts with the saved library, layout and kinds, always verified and **never deleting from the device**, with a "Stop" button in its notice. It runs once per connection: unmounting and remounting doesn't start it again, unplugging and plugging back in does. Turning the switch on while the device is connected counts from the next time. Reformatting a card gives it a new volume serial, so its switch has to be turned on again (the old rule stays in `automations.json`, matching nothing). Preview mode is respected: the job lists what would be copied and copies nothing. Files already in the library are skipped, so repeat connections are quick. While the background service runs (it holds `autorun.lock` in the data folder), it runs automations and the app doesn't; "Pause automations" (Automations page or tray) stops both. A device whose rule has more tasks shows "Automation: N tasks" instead of the switch.
- **Slow or failing MTP/PTP.** When a camera or phone import copies under about 3 MB/s for 30 s, or fails with the usual gvfs/libmtp errors ("Unable to open MTP device", `LIBMTP_ERROR…`, device busy, an empty read), an info bar explains the faster routes: a card reader for cameras; for phones, USB debugging and the phone's Files page (adb is usually much faster; importing over adb isn't built yet); and always unlocking the phone, choosing "File transfer", and closing other programs that hold the device (Shotwell, Rapid Photo Downloader, gvfs-gphoto2-volume-monitor).

## Background service and automations

Automations run a list of tasks by themselves when a device is plugged in: plug in a phone, a card or a GoPro, its
tasks run, the light turns green, unplug. On a desktop the service has a tray icon; on a headless single-board
computer it drives a status LED through a hook (`packaging/sbc/README.md`).

```sh
gadgetry rules add --kind card --id '*' --name "SD card" --task import:dest=~/Pictures/Imports --task eject
gadgetry rules add --kind phone --id R5CT00ABCDE --connection adb --name "Grandma's phone" \
  --task backup:only=messages,calls,contacts --task screenshot
gadgetry rules list | show ID | enable ID | disable ID | remove ID
gadgetry rules test ID                     # preview on the connected device (or --device KIND:ID[:CONN] --path DIR)
gadgetry daemon                            # the service, with a tray icon when there is a display
gadgetry daemon --headless [-n]            # no GTK at all; -n: preview, nothing is changed
gadgetry runs [-n 20]                      # what happened (last 200 runs are kept)
gadgetry indicator test done               # drive the LED hook / state file once
gadgetry install-desktop --autostart       # start the service with its tray icon at log-in (Linux, opt-in)
```

**Rules** live in `~/.config/gadgetry/automations.json`, shared with the app's per-device "Import automatically"
switch (`automations.py`; unknown keys are kept). A rule matches a device by kind (`card`, `camera`, `gopro`,
`phone`), stable id (adb serial, the card's volume UUID or drive serial, the camera id from `camera list`, the
GoPro serial) or `*` for any device of that kind, and connection: a phone over `adb` or `mtp`, a GoPro over `usb`,
`wifi` or `mtp`, a camera over `usb` (PTP) or `mtp`, a card as `mass-storage`, or `any`. The first enabled rule
for this very device wins, then the first wildcard rule. Rules are re-read at every connection.

**Tasks** run in order through the same code as the CLI, each with its own timeout:

| Task | For | What it does (options) |
|---|---|---|
| `import` | card, camera, GoPro, phone (MTP) | the import engine (`dest`, `layout`, `kinds`, `verify`, `delete_after`, `proxies`) |
| `backup` | phone (adb) | `phone_backup.py pull` (`only`, `skip`, `dest`) |
| `set_clock` | GoPro, camera | the camera clock to this computer's time |
| `gopro_preset` | GoPro | a preset or saved snapshot (`preset`); undoable like any settings change |
| `screenshot` | phone (adb) | into `captures/` |
| `apk_backup` | phone (adb) | every user app's APKs into the APK library, new versions only (`dest`) |
| `gpx` | GoPro, card, camera | GPS tracks of the videos just imported (`dest`, `csv`) via `gpmf.py` |
| `merge_chapters` | GoPro, card, camera | joins the chapters of the videos just imported via `chapters.py` (`dest`); chapters are kept |
| `eject` | all | unmount and eject/power off a card, release a camera; nothing for GoPros and phones |

**In the app: the Automations page** (in the sidebar whatever device is on show; `gadgetry gui --page automations`
opens it first, which is what the tray's "Edit automations…" does). It shows whether the service runs, its state
and one line per device it is handling (from its state file), with **Start background service** (runs `gadgetry
daemon` detached, only on that click), **Start automatically at login** (the same as `install-desktop
--autostart`) and **Pause automations** (the service and the app's own automatic imports both stop starting
anything). Below: the rules in precedence order with an on/off switch, the one-sentence summary, any refusal in red
and warnings in amber, arrows to reorder, edit and delete (asked first). The editor picks the device from what is
connected (read once when it opens, or **Look again**) or "any" of a kind, the connection, and an ordered list of
tasks offered only for that kind and connection, each with a form made from its option specs. Forbidden tasks
are never offered. Deleting after import needs **Allow deleting from the device after import** ticked (with a
warning) before the import's own option can be switched on, and verify must stay on. Problems are listed as you
type and Save stays greyed while there are any. **Test (Preview)** runs the rule once on a matching connected device
as a dry run and shows each task's result and the log. Rules made by a device's "Import automatically" switch are
listed as ordinary rules; once more tasks are added, that device's page shows "Automation: N tasks". Also: the last
20 runs with each task's result, and the status light's hook command and extra state file with **Test light**,
which cycles every state once and ends on idle. The app's "After import" GoPro options are stored on the switch's
import task as `"merge_chapters"` and `"gpx"`; the service runs the separate `merge_chapters` and `gpx` tasks
instead, so add those to the rule (the editor offers them) for the service to do the same.

**Safety for unattended use.**

- Allow-list only. A rule with `format`, `restore`, `debloat`, `uninstall`, settings pushes, `reboot`, `wipe` (or
  any unknown task) is refused when it is loaded, with the reason, and never runs.
- `delete_after` needs `"verify": true` on the import task and `"allow_delete_after": true` on the rule; the import
  engine then deletes only groups whose every file has a verified copy. Deletions go to the device history.
- One run per connection; unplugging and plugging in again runs again. Pausing (tray menu, or `"paused": true`)
  doesn't run what was connected meanwhile.
- A phone that is unauthorized, locked, or in the wrong USB mode for the tasks puts the light in **attention**
  with a plain message ("Unlock the phone and tap Allow…") and is waited for (`wait_minutes`, default 10).
- A failing or hanging task is reported and the next task still runs (`"stop_on_error": true` stops instead); the
  service itself never stops for it.

**Status.** Each device and the whole service are `idle`, `waiting`, `working`, `done` (green: safe to unplug),
`error` (red, with the reason) or `attention`. The overall state is the most urgent device's, so green means every
device is done. It goes to: the tray icon and its menu (devices, Pause automations, Open Gadgetry, Recent runs,
Edit automations…, Quit); `~/.local/share/gadgetry/autorun-state.json` (one line of JSON, written atomically); an
optional second state file and a hook command (`"indicator": {"command": ..., "state_file": ...}`), run with the
state as its argument and `GADGETRY_STATE`, `GADGETRY_DEVICE`, `GADGETRY_MESSAGE`, debounced, never waited for, the
previous run stopped first; the journal in headless mode; desktop notifications with the tray.

**Low resource use.** One service at a time (lock `~/.local/share/gadgetry/autorun.lock`; while it is held the app
leaves automations to the service). On Linux nothing polls: UDisks signals for cards, the GIO volume monitor for
cameras and MTP phones, the GIO network monitor for GoPros, and a streamed `adb track-devices` for phones
(restarted if adb dies). Windows and macOS: `storage.watch()` for cards and a camera listing every 30 s. Headless
mode imports no GTK.

**Running it.** Desktop: `gadgetry install-desktop --autostart`. Headless or single-board computer: the systemd user
unit `packaging/systemd/gadgetry-daemon.service` (the .deb installs it to `/usr/lib/systemd/user/`, not enabled),
and `packaging/sbc/README.md` for permissions, polkit, udev and the LED wiring (untested on real boards).

## History and undo

`gadgetry undo list [FILTER]` shows every device's history (FILTER: `phone`, `storage`, `media`, `gopro` or part of a device key). What can be undone:

| Kind | Reversible | Final |
|---|---|---|
| Phones | see the phone safety notes below (`undo ID`, `undo --all-removed`) | force-stop, clear data, trim caches, reboot, app updates |
| GoPros | settings changes (`gopro undo ADDR ID`) | clock changes, files deleted after import |
| Cameras | - (clock and settings changes through gphoto2 aren't logged) | files deleted after import |
| Cards and drives | mount/unmount/eject aren't logged (nothing to undo) | format, image restore |

## Safety

### Everywhere

- **Dry run** is on by default in the app (a banner shows the mode); in the CLI it's `-n/--dry-run`. Read-only queries still run, so previews are accurate. Risky CLI changes ask y/N on a terminal and refuse without `--yes` otherwise.
- **No network surface.** The app opens no ports. Outgoing traffic only goes to devices you connected (wireless adb, a GoPro; proxies are ignored for it) and to an explicit UAD-ng download.
- **Low resource use.** One process; pages are built when first opened; nothing polls while idle; job logs are bounded; device modules load only when used; phone_backup runs at `nice 5`.

### Phones

- **Dry run.** A dry run logs the exact `adb` command lines and issues none of them. Read-only queries still run, so the preview is accurate.
- **Reads and writes go through different adb calls.** Reads use `adb exec-out`. Changes go only through `Device.change()` (`adb shell`) or `Device.change_adb()` (install, install-multiple, push, reboot, tcpip). That's what lets the tests prove a dry run changes nothing.
- **Undo log per phone.** It's at `~/.local/share/gadgetry/devices/<ro.serialno>/undo.jsonl`: append-only JSONL. Each record has what ran, how to reverse it and its batch. Undoing appends a marker instead of rewriting. The key is `ro.serialno`, so the same phone over USB and over Wi-Fi shares one log.
- **What undo can and can't reverse:**
  - **Fully reversible:** uninstall ↔ `cmd package install-existing --user 0`, disable ↔ enable, grant ↔ revoke, app-ops (back to the previous mode), battery whitelist, settings (back to the old value, or deleted if the key didn't exist), listener changes, file deletes, uploads, and fresh installs from the library.
  - **Logged as final:** force-stop, clear data, trim caches, reboot, and app updates (a downgrade would lose data).
- **APK safety net for user apps.** Before a user (non-system) app is uninstalled, its APKs are pulled to `~/.local/share/gadgetry/apk-backups/`. If `install-existing` fails, undo reinstalls from that copy.
- **Protected packages** are refused unless you force them (UI: "include protected"; CLI: `--force`):
  - core packages: System UI, Phone, Telecom, Settings, Shell, package installer, permission controller, settings/telephony/contacts/media providers, Bluetooth, NFC, network stack, WebView, emergency alerts, Play Store and others;
  - Google Play services and the Google services framework, unless `allow_gms`;
  - what's in use right now: launcher, keyboard, SMS app and dialer.

  The curated profiles contain none of them, and a test checks that.
- **Irreversible actions need a second confirmation.** Clear data asks separately (API `confirm_irreversible`). Risky CLI changes ask y/N on a terminal and refuse without `--yes` otherwise.
- **Settings denylist.**
  - Never pushed: `android_id`, `bluetooth_address`, `adb_enabled`, `adb_wifi_enabled`, `development_settings_enabled`, `device_provisioned`, `user_setup_complete` and similar.
  - Skipped unless you allow them key by key: device and Bluetooth names, accessibility services, notification listeners, keyboards and default apps (the app may be missing), lock screen, SIM-specific keys, radio states, timestamps and counters, and system-managed keys.
- **File deletes** are limited to `/sdcard`, where `..` is refused and the storage root can't be deleted. Files are copied to a trash first (up to 2 GB) unless you choose permanent.
- **Inputs are validated** before they reach a phone shell: package, permission, app-op, setting key, component and path. Values are shell-quoted.

### Cameras, GoPros, cards and imports

- **The system disk is never offered.** Only removable drives (or drives on a USB/SD/MMC bus) are listed, and never one holding `/`, `/boot`, `/home` and similar, swap, LVM/RAID members, or anything the running system lives on (checked three ways: UDisks mount points, `/proc/self/mounts` and `/proc/swaps`, and the device numbers of the system paths). Every mutating call re-reads UDisks and re-checks.
- **Format and restore need the typed token**: the drive's serial (or its device node when the reader reports none), shown by `storage list`. Without it the CLI refuses before touching the bus; a dry run lists the exact UDisks calls instead. Both are logged as final.
- **The capacity test is opt-in.** It shows its warning (hours on a big card, some wear) and needs a confirmation. It writes only into a new `.captest-*` folder and deletes only its own files; without `--limit` it refuses to run on the system disk.
- **Delete-after only touches verified copies**, and only with the confirmation above. A group with any unverified file stays on the device.
- **Camera changes** are limited to the clock and settings through gphoto2; GoPro changes go through one dry-run-aware path, and the tests check a dry run only sends read-only requests.

## Data locations

`$GADGETRY_HOME` overrides the base directory, which defaults to `~/.local/share/gadgetry/` on Linux (old `~/.local/share/phonekit` and `~/.config/phonekit` are moved on first start), `%LOCALAPPDATA%\Gadgetry` on Windows and `~/Library/Application Support/Gadgetry` on macOS. The app's own settings (`gui.json`) live in `~/.config/gadgetry`, `%APPDATA%\Gadgetry` (roams with the Windows profile), or the same macOS folder (`~/Library/Preferences` is meant for plist files that macOS manages, so it isn't used).

| Path | Holds |
|---|---|
| `devices/<serial>/undo.jsonl` | a phone's undo log |
| `devices/<serial>/settings/*.json` | phone settings snapshots |
| `devices/gopro-<serial>/undo.jsonl`, `devices/gopro-<serial>/gopro-settings/*.json` | a GoPro's history and settings snapshots |
| `devices/storage-<serial>/undo.jsonl` | formats and image restores of a card or drive |
| `devices/media-<source id>/undo.jsonl` | files deleted from a device after a verified import |
| `imports/import-log.jsonl` | every imported file, from every library |
| `gopro-presets/*.json` | your GoPro presets (same format as a snapshot) |
| `settings-profiles/*.json` | your phone settings profiles (include only the keys you want) |
| `profiles/*.json` | your debloat profiles |
| `apks/` | default APK library folder (the app can point anywhere) |
| `apk-backups/`, `trash/`, `captures/`, `downloads/` | APK copies, deleted phone files, screenshots and recordings, pulled files |
| `autorun-runs.jsonl`, `autorun-state.json`, `autorun.lock` | automations: the last 200 runs, the service's current state, its lock (the rules themselves are `automations.json` in the settings folder) |

Each import library also holds `.import-index.json`, `.import-log.jsonl` and, during a run, `.import-tmp/`. `GADGETRY_ADB` sets the adb binary and `GADGETRY_GPHOTO2` the gphoto2 binary. Without `GADGETRY_ADB`, adb is taken from PATH; on Windows and macOS the usual platform-tools folders are tried next (`$ANDROID_HOME`, Android Studio's `%LOCALAPPDATA%\Android\Sdk` / `~/Library/Android/sdk`, Scoop and Chocolatey shims, Homebrew's `/opt/homebrew/bin` and `/usr/local/bin`).

## Code layout

```
gadgetry/                 the Python package (run it: python3 -m gadgetry, or python3 path/to/gadgetry)
  cli.py                  command line; the desktop app uses the same core
  common.py jobs.py undo.py sources.py   paths and per-OS folders, background jobs, history/undo, MediaSource
  profiles/*.json         bundled debloat profiles
  android/                adb: device access (adbx), apps, debloat, APK library (apklib, axml), settings
                          profiles, capability detection (caps), backup (runs phone_backup.py; wa_decrypt.py
                          decrypts WhatsApp backups)
  devices/                cameras (gvfs; camera_win for WPD, camera_gphoto), GoPro, SD cards and drives
                          (UDisks2; storage_win, storage_mac)
  library/                import engine (media), automatic import, GoPro GPMF telemetry and chapters
  automation/             background service (autorun), rules, tray icon and status-LED indicator
  ui/                     GTK 3 desktop app (app.py, pages and widgets, style.css / style-dark.css)
tests/                    unittest suite with fake adb, UDisks, gvfs, gphoto2 and GoPro
packaging/                .deb, Flatpak, PyInstaller (Windows/macOS), systemd unit, icons; see packaging/README.md
docs/                     this guide and the README screenshots
```

## Tests

None of the tests need a device or the network, and none touch the real home folder. Fakes stand in for everything:

- a fake `adb` (`tests/fake_adb.py`, first on PATH) answering from `tests/fixtures/` and the rules in `tests/harness.py`, logging every call;
- a fake UDisks bus fed from a hand-written `GetManagedObjects` payload (`tests/fixtures/udisks_objects.json`);
- a fake GIO volume monitor and a temp DCIM tree served as `file://`, plus a fake `gphoto2` script;
- a fake Open GoPro camera (`http.server` on 127.0.0.1, random port).

```sh
make test                      # at the repository root
# the same by hand, with scratch files somewhere of your choosing:
cd tests && GADGETRY_TEST_TMP=/tmp/somewhere nice -n 19 python3 -m unittest discover -p 'test_*.py'
# one module: cd tests && python3 -m unittest test_media
```

`test_platform` covers Windows and macOS on any machine by faking the OS: data and config folders per platform,
Windows file-name mapping and case-insensitive clashes in the import engine and `phone_backup.py`, GoPro
interface discovery from captured `ipconfig` (English and German), PowerShell and macOS `ifconfig` output, the adb
search paths, and the CLI and GUI status messages when the storage or camera module says it can't work here.

The tests check, among other things:

- the exact adb commands for each action, and that dry runs issue nothing that changes the phone; undo records, restore-everything and the fallback to the saved APK;
- the debloat diff and default selection, and that profiles contain no protected packages; the UAD-ng importer on a hand-written sample;
- the AXML parser and the APK library (splits, XAPK OBBs, signature mismatches, downgrades); the settings diff with its denylists;
- capability detection across SDK 23–37, skins, several users including a locked Secure Folder, device states and OEM error explanations;
- cards: the hard guard (the system disk refused by every mutating call, via UDisks, `/proc` and device numbers), format and image command construction, the capacity test on a temp folder;
- cameras: discovery and classification, listing, fetch with progress and cancel, delete refusals, gphoto2 parsing and error explanations;
- GoPros: info/state decoding, media list grouping, download resume, settings diff/push/undo, dry runs sending only reads, clock and turbo;
- the import engine: layout, dedupe, clashes, groups, verification, delete-after rules, cancel and resume;
- the CLI for every kind (dry runs, y/N refusal, format tokens, imports and delete-after confirmation), phone_backup.py against the fake adb, and the one-time phonekit folder move.

The desktop app's tests, `test_gui`, run headless on GTK's Broadway backend (no window opens) and are skipped when `broadwayd` or PyGObject is missing. They include GoPro imports from a fake card with synthesized MP4s: merge and GPX after a Live import, nothing written in Preview, and the merge switch greyed out without ffmpeg.

## Not verified on real hardware

Everything above was built against fakes. These need checking on real devices.

**Phones.** Command syntax and output formats follow AOSP and Samsung behaviour, but these need checking on a device:

- whether `pm uninstall -k --user 0` keeps a *user-installed* app restorable with `install-existing` (if not, undo uses the saved APK);
- `pm clear --cache-only` (Android 14+);
- `appops get` output on One UI;
- `cmd role get-role-holders` output;
- `dumpsys thermalservice` readability (some vendors restrict it);
- `dumpsys diskstats` freshness (Android caches it);
- installing with `--user 0` through adb 28's `install` / `install-multiple`;
- split selection for real bundletool `.apks`, including device-tier and texture splits;
- OBB push permissions on Android 11+;
- whether a disabled app that is then uninstalled comes back enabled after restore;
- scrcpy 1.21 against new Android versions (scrcpy 1.21 predates Android 14; it may need a newer scrcpy);
- the desktop app against a real phone (every page was exercised headlessly against the fake adb, and checked in light and dark screenshots);
- the compatibility work: skin property names, the exact Android 17 and HyperOS refusal wording, OEM switch names (Vivo especially), Secure Folder lock detection, `pm list packages --show-archived`, multi-APK `pm install --bypass-low-target-sdk-block`, screenrecord over 3 minutes on Android 14+, `Android/data` readability on 11–15, and the udev rule;
- labels, which are best effort: a built-in table, the profile labels, then a guess from the package name, shown in italics. Real app labels would need parsing each APK's `resources.arsc`, which isn't done.

**Cameras.**

- the gvfs URI layout per camera (`store_00010001/DCIM/...` on gphoto2, "Internal shared storage/..." on MTP) and the timestamps gvfs reports;
- classification by USB vendor id and name (Sony cameras vs Sony phones, GoPros in MTP mode, unknown MTP gadgets);
- whether cameras allow deleting over PTP/MTP (many don't; protected photos never), and the "no delete" detection;
- gphoto2: the clock entries (`datetime`, `datetimeutc`, `syncdatetime`), `--summary` parsing in the C locale, battery levels, and releasing the camera from gvfs first;
- the error-code explanations (-53 busy, -52/-7 asleep, -110 PTP busy) against real messages;
- import speed and resume after a camera falls asleep mid-import.

**GoPros.**

- the USB address rule (172.2X.1YZ.51 from the serial) and the USB network coming up (cdc_ncm, RNDIS on LIT HERO) under NetworkManager;
- which endpoints each model answers (camera info is HERO12+, date/time HERO11+, wired control HERO10+) and the time-zone fallback on HERO9/10/11;
- the state units (status 54 in KB, 35 in minutes; 117 is undocumented and shown raw);
- media-list expansion of bursts and time-lapses, the `.LRV`/`.THM` proxy names, synthesized `.GPR` companions;
- download resume with HTTP Range, turbo transfer on and restored, keep-alive during long imports;
- the settings presets' option ids per model, and the 403 error codes for unsupported settings;
- deleting single files (and burst members one by one) after import.

**SD cards and USB drives.**

- the hard guard against real UDisks data on several machines (NVMe, eMMC laptops, external SSDs, LUKS);
- card readers: confirm tokens (serials) per slot, eject vs power-off, other slots stopping when powered off;
- format: the partition alignment, labels, `CanFormat`/`CanCheck` answers and the polkit prompts;
- exFAT checks with exfatprogs and the UDisks version on Pop!_OS 22.04;
- image backup/restore speed and verification on large cards;
- the capacity test against a real fake card, including re-inserting the card between writing and reading.

**Import.** QuickTime dates written as UTC vs local time per maker, exiftool on CR3/HEIC/360 files, re-dating after download for cameras and GoPros, and libraries on exFAT drives (no hard links: the fallback move).
