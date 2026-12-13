<!-- header:start -->
<div align="center">

<img alt="Gadgetry: Manage, back up and import from your phones, GoPros, cameras and SD cards, on your own computer." src="https://raw.githubusercontent.com/amolvenkataraman/gadgetry/main/.github/assets/banner.svg" width="100%">

![python: 3.10+](https://img.shields.io/badge/python-3.10%2B-0f6f68?labelColor=15181c&color=0f6f68)
![platform: Linux](https://img.shields.io/badge/platform-Linux-0f6f68?labelColor=15181c&color=0f6f68)
[![licence: GPL-3.0-or-later](https://img.shields.io/badge/licence-GPL--3.0--or--later-0f6f68?labelColor=15181c&color=0f6f68)](https://github.com/amolvenkataraman/gadgetry/blob/main/LICENSE)

[What it does](#what-it-does) · [Screenshots](#screenshots) · [Install](#install) · [Safety](#safe-by-default) · [Gadgetbridge](#gadgetbridge) · [Help test](#help-test-it) · [Intended use](#intended-use)

</div>

<a href="https://haiscale.amolven.com/A1/"><img alt="HAI Scale A1, Mostly automated. Most of the code was written by AI coding agents. I directed the design, reviewed the changes and tested it on my own phones, GoPro and SD cards. Unofficial and not affiliated with Google, Samsung or GoPro. Use it only on devices you own. Provided as is, with no warranty." src="https://raw.githubusercontent.com/amolvenkataraman/gadgetry/main/.github/assets/hai.svg" width="100%"></a>

<sub>Full terms: [DISCLAIMER.md](https://github.com/amolvenkataraman/gadgetry/blob/main/DISCLAIMER.md)</sub>
<!-- header:end -->

<img src="packaging/icons/com.amolven.gadgetry.svg" alt="" width="72" align="right">

Gadgetry is one place to access, control and back up the gadgets you plug into your computer: Android phones,
GoPros, cameras, SD cards and USB drives. It talks to them directly, over USB or your local network, with free
software. Your data never goes through a vendor's cloud, and you don't need the maker's companion app or a
sketchy "phone manager" tool.

It's a GTK 3 desktop app and a scriptable CLI that share one core. Every change can be previewed first, and most
can be undone.

## What it does

| Device | How Gadgetry reaches it | What you can do |
|---|---|---|
| **Android phones** | ADB over USB or Wi-Fi | Incremental backups (messages, calls, contacts, shared folders, WhatsApp, Gadgetbridge), app management, debloating with undo, an APK library, settings profiles, files, screenshots, screen recording, mirroring, logcat |
| **GoPros** (HERO9 and newer) | The official Open GoPro HTTP API, over the USB cable or the camera's Wi-Fi | Status, media import, clock, settings presets and snapshots with undo, GPS tracks (GPX), HiLights, merging chaptered recordings |
| **Cameras and phones in file mode** | PTP/MTP through gvfs | Browse, import, set the clock, camera settings through gphoto2 |
| **SD cards and USB drives** | UDisks2 | Mount, eject, filesystem check, format the way cameras expect, whole-card image backup and restore, fake-capacity test |

Some things work across all of them:

- **One import engine** for every source. It sorts into a dated library, verifies each copy, never imports the same file twice, and resumes after an interruption.
- **Automations.** Plug in a device and its tasks run on their own, for example "import this card, then eject it" or "back up Grandma's phone". There's a tray icon, or a status LED on a single-board computer.
- **History and undo** for each device.

## Screenshots

| | |
|---|---|
| <picture><source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/phone-overview-dark.png"><img src="docs/screenshots/phone-overview-light.png" alt="Phone overview: battery, storage, memory and a health check"></picture><br><sub>**Phone overview** with a health check</sub> | <picture><source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/phone-debloat-dark.png"><img src="docs/screenshots/phone-debloat-light.png" alt="Debloat: a profile compared with the phone, safe rows pre-ticked"></picture><br><sub>**Debloat** from a curated profile, as one undoable batch</sub> |
| <picture><source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/phone-apps-dark.png"><img src="docs/screenshots/phone-apps-light.png" alt="Apps: every package with its state and filters"></picture><br><sub>**Apps**, including removed and disabled ones</sub> | <picture><source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/phone-backup-dark.png"><img src="docs/screenshots/phone-backup-light.png" alt="Backup: parts to include and the backup folder"></picture><br><sub>**Backup**: incremental, over USB, no app on the phone</sub> |
| <picture><source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/card-import-dark.png"><img src="docs/screenshots/card-import-light.png" alt="Import from an SD card into a dated library"></picture><br><sub>**Import** from a card, camera or GoPro</sub> | <picture><source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/card-format-dark.png"><img src="docs/screenshots/card-format-light.png" alt="Format and image an SD card"></picture><br><sub>**Format & image** an SD card, behind a typed confirm token</sub> |
| <picture><source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/gopro-overview-dark.png"><img src="docs/screenshots/gopro-overview-light.png" alt="GoPro overview: battery, SD card, model and firmware"></picture><br><sub>**GoPro** over the official Open GoPro API</sub> | <picture><source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/automations-dark.png"><img src="docs/screenshots/automations-light.png" alt="Automations: rules that run when a device is plugged in"></picture><br><sub>**Automations** that run when a device is plugged in</sub> |

The screenshots use fake devices from the test suite, so the phone, card and camera shown aren't real.

## Install

**Debian, Ubuntu, Linux Mint, Pop!_OS and other Debian-based distributions:** download the `.deb` from the
[latest release](https://github.com/amolvenkataraman/gadgetry/releases/latest) and install it with apt. Apt
installs the tools each device needs (adb, gvfs, UDisks2, ExifTool, FFmpeg and so on) along with it.

```sh
sudo apt install ./gadgetry_0.1.0_all.deb
gadgetry gui            # or open Gadgetry from your app menu
gadgetry --help         # the command line
```

To uninstall it, run `sudo apt remove gadgetry`. Your data in `~/.local/share/gadgetry` stays.

**Any other Linux distribution, from source:** Gadgetry needs no build step. You need Python 3.10+, GTK 3 and
PyGObject, plus `adb`, `gvfs`, `udisks2` and, optionally, `scrcpy`, `gphoto2`, `exiftool`, `ffmpeg` and
`exfatprogs` from your distribution.

```sh
git clone https://github.com/amolvenkataraman/gadgetry && cd gadgetry
python3 -m gadgetry gui                # the desktop app
python3 -m gadgetry install-desktop    # optional: add it to your app menu
```

Flatpak, Windows and macOS builds aren't published yet. [`packaging/`](packaging/README.md) explains how to
build them yourself; they're untested.

**Phones** need USB debugging turned on, with the "Allow USB debugging" prompt accepted once. **GoPros** need
*Preferences > Connections > USB Connection* set to **GoPro Connect**, or you can join the camera's Wi-Fi.

## Command line

Everything the app does is also a command. `-n` previews any command and `--json` gives machine-readable output.

```sh
gadgetry devices                                   # everything connected, of every kind
gadgetry backup pull --only messages,calls         # back up parts of the connected phone
gadgetry debloat preview samsung                   # what a profile would change on this phone
gadgetry import /media/$USER/EOS_DIGITAL ~/Pictures -n   # plan an import from a card
gadgetry gopro gpx /path/to/GX010123.MP4           # GPS track from a GoPro video
gadgetry storage format 2 --fs exfat --confirm TOKEN
gadgetry undo list                                 # every device's history
gadgetry rules add --kind card --id '*' --task import:dest=~/Pictures --task eject
gadgetry daemon                                    # run automations, with a tray icon
```

Without the `.deb`, use `python3 -m gadgetry` from the checkout. See [`docs/GUIDE.md`](docs/GUIDE.md) for every
command and option.

## Safe by default

- **Preview first.** The app starts in Preview mode: every action shows the exact commands it would run, and none
  of them run. In the CLI, `-n` does the same.
- **Undo.** Each device keeps a history. App removals, disables, permissions, settings and GoPro settings can all be
  reversed, including a single "restore everything I removed". Anything that can't be reversed is labelled as
  final before you confirm it.
- **Protected packages.** Core Android packages, Play services and whatever you're currently using (launcher,
  keyboard, SMS app, dialer) are refused unless you explicitly force them.
- **Cards.** The system disk is never offered. Formatting and restoring need the card's confirm token typed in,
  and they stop if the card in the reader has changed since you confirmed.
- **Imports** delete from a device only after the copy has been verified, and only when you ask a second time.
  Automations never format, debloat or reboot anything.
- **Local only.** The app opens no ports. It only connects to devices you've plugged in, plus a download of the
  community debloat list if you explicitly ask for it.

## Gadgetbridge

Gadgetry was inspired by [Gadgetbridge](https://gadgetbridge.org/) and shares its philosophy: **access, control
and back up your devices with free and open-source software, without your data going to a third-party cloud and
without sketchy manufacturer or third-party tools.** Gadgetbridge does this for watches, bands and earbuds from
your phone. Gadgetry does it from your computer, for the phones, cameras and cards you plug into it.

I use and recommend Gadgetbridge. Gadgetry also backs up its data: when Gadgetbridge is installed on the phone,
each backup asks it for a fresh database export and then copies the whole `Gadgetbridge` folder, including the
database, FIT and GPX files. To allow the export trigger, open Gadgetbridge and go to *Settings > Intent API >
Allow database export*. Without that setting, Gadgetry copies Gadgetbridge's last automatic export.

## WhatsApp

WhatsApp has no way to export your whole account, and its backups only go to Google Drive, where nothing else can
read them. But before uploading a backup, WhatsApp writes it to the phone's own storage, encrypted
(`msgstore.db.crypt15`). Gadgetry uses that local copy:

1. **Set up a 64-digit backup key, once.** In WhatsApp's end-to-end encrypted backup settings, choose a 64-digit
   encryption key instead of a password, and save the key in a file on your computer (Gadgetry's phone page has a
   "WhatsApp key file" setting). With a password, the password only unlocks the real key, which stays on WhatsApp's
   servers. The 64-digit key decrypts the backup file directly.
2. **During each backup**, Gadgetry opens WhatsApp on the phone and taps through *Settings > Chats > Chat backup >
   Back up*, then waits until WhatsApp has written a fresh local backup (it checks the file every few seconds).
3. **It copies the backup** to your computer with the rest of the phone's files, including WhatsApp's media folder,
   then cancels the Google Drive upload (force-stopping and reopening WhatsApp if it won't cancel) and closes the
   app.
4. **It decrypts the backup** with your key into a plain `msgstore.db` (every chat and message, with the paths of
   their media) and `wa.db` (contacts), under `exports/whatsapp/`. No root is needed.

If the phone is locked, Gadgetry can't tap through WhatsApp, so it copies the most recent automatic backup instead.

**A step-by-step guide to setting up the 64-digit key is coming soon.**

## Platforms

Gadgetry is developed and used on Linux (Pop!_OS 22.04, GNOME). The Windows and macOS code paths follow each
platform's documentation and are covered by tests that fake the OS, but **no one has run them on a real Windows
PC or Mac yet**. Treat them as untested. The [guide](docs/GUIDE.md#platforms) has a feature-by-feature table.

Only device families tested on real hardware are supported. iPhones, smartwatches and VR headsets are
deliberately out of scope.

## Help test it

Gadgetry has only been tested on the devices I own, so reports from other hardware are the most useful thing you
can send. I recommend trying it in **Preview mode** first, where nothing on the device changes. Then
[open an issue](https://github.com/amolvenkataraman/gadgetry/issues/new/choose) with what you found:

- **A test report:** your device and OS, what worked and what didn't. "It worked on a Pixel 8 with Android 16" is
  useful too.
- **A bug:** what you did, what you expected, what happened, and the job log. Copy it from the log panel, or
  re-run the command with `-n` in the CLI.

The checklist in [Not verified on real hardware](docs/GUIDE.md#not-verified-on-real-hardware) lists what most
needs checking: Windows and macOS, other phone brands, GoPro models and card readers. Please remove anything
personal from logs before posting, such as serial numbers, phone numbers or file names.

## More

- [`docs/GUIDE.md`](docs/GUIDE.md): every page and command, the safety rules, where data is kept, and what
  still needs checking on real hardware.
- [`packaging/README.md`](packaging/README.md): building the .deb, the Flatpak, and the Windows and macOS builds.
- [`CREDITS.md`](CREDITS.md): specifications, projects and documentation Gadgetry builds on.
- [`DISCLAIMER.md`](DISCLAIMER.md): no warranty, your responsibilities, and trademarks.
- **Tests:** run `make test`. About 450 tests use a fake adb, UDisks, gvfs, gphoto2 and GoPro, so no device or
  network is needed.

## Intended use

Gadgetry is meant for people managing **their own devices**, or a device whose owner has given informed consent,
like helping a family member with their phone.

**I ask that Gadgetry not be used by or for law enforcement, mass surveillance, government agencies, or border
security and screening organisations in any country.** This especially includes searching or extracting data
from other people's phones, cameras or cards at borders, checkpoints or in custody. I won't provide support or
accept contributions for those uses. [`INTENDED_USE.md`](INTENDED_USE.md) has the full statement.

This is a request, not a licence condition. The GPL forbids adding restrictions, so the request doesn't change
what the licence allows.

## Licence

Gadgetry is free software under the [GNU General Public License v3.0 or later](LICENSE). You can use, study,
change and share it. If you distribute copies or modified versions, they must stay under the same licence and
include their source.
