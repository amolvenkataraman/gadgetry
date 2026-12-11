# Gadgetry packaging

The policy is free routes only. The project pays no platform for an account: no Apple Developer Program,
no code-signing certificates, no paid stores. Where a platform requires payment, gadgetry stays on GitHub
as source that people build themselves.

App ID everywhere: **`com.amolven.gadgetry`** (the same as `APP_ID` in `gadgetry/ui/app.py`).

| Route | Status | Command / file |
|---|---|---|
| Run from source (Linux) | works | `python3 -m gadgetry gui` at the repository root (or `make run`) |
| .deb (Debian, Ubuntu, Pop!_OS) | **builds and was inspected; not installed or tested on a clean system** | `make deb` or `packaging/build-deb.sh [OUT_DIR]` |
| Flatpak / Flathub | manifest written, **never built** | `packaging/flatpak/com.amolven.gadgetry.yml` |
| Windows | self-build instructions, **unsigned and untested** | `packaging/BUILDING.md`, `packaging/pyinstaller/gadgetry.spec`, `packaging/windows/gadgetry.iss` |
| macOS | self-build instructions, **unsigned, not notarised, untested** | `packaging/BUILDING.md`, `packaging/pyinstaller/gadgetry.spec`, `packaging/macos/make-dmg.sh` |
| CI (GitHub Actions) | workflow **written, never run** | `packaging/github-actions/build-windows-macos.yml` |
| AppImage, Snap | not planned | the .deb and Flatpak cover Linux |

## Files

```
packaging/
  com.amolven.gadgetry.desktop        desktop entry (Exec=gadgetry gui, Icon=com.amolven.gadgetry)
  com.amolven.gadgetry.metainfo.xml   AppStream metadata (description, URLs, screenshots, releases)
  icons/com.amolven.gadgetry.svg      app icon (original artwork, 128 px grid, scalable)
  icons/com.amolven.gadgetry-symbolic.svg   16 px symbolic variant (single colour, filled paths)
  icons/com.amolven.gadgetry.ico, -256.png  raster icons for Windows/macOS, made by icons/make-icons.py
  build-deb.sh                       arch-all .deb with plain dpkg-deb
  com.amolven.gadgetry.daemon.desktop   XDG autostart entry for the background service (gadgetry install-desktop
                                     --autostart copies it to ~/.config/autostart; never installed there by itself)
  systemd/gadgetry-daemon.service    systemd user unit for the headless background service (not enabled)
  icons/status/gadgetry-status-*.svg tray icons per state (idle, waiting, working, done, error, attention, paused)
  sbc/README.md, sbc/led-hook.example.sh   single-board computer setup and an example status-LED hook (untested)
  flatpak/com.amolven.gadgetry.yml    Flatpak manifest (GNOME 51 runtime, adb built from source)
  pyinstaller/gadgetry.spec          onedir build for Windows and macOS
  pyinstaller/gadgetry_launch.py     entry point for the frozen build
  windows/gadgetry.iss               optional Inno Setup installer
  macos/make-dmg.sh                  zip + dmg of dist/gadgetry.app with ditto/hdiutil (unsigned)
  github-actions/build-windows-macos.yml   optional CI build on free runners; inactive here, copy it to
                                     .github/workflows/ to turn it on (see BUILDING.md)
  BUILDING.md                        step-by-step Windows and macOS self-build
```

The repository root also has `pyproject.toml` (setuptools metadata; `pip install .` gives a `gadgetry` command,
with PyGObject/GTK 3 taken from the system) and the `Makefile` used below.

## Run from source

```sh
git clone <repository URL> gadgetry && cd gadgetry
python3 -m gadgetry gui           # desktop app (or: make run)
python3 -m gadgetry --help        # CLI
python3 gadgetry --help           # the same; running the package folder (python3 /path/to/checkout/gadgetry) works anywhere
```

This needs Python 3.10+ and PyGObject with GTK 3 (`python3-gi gir1.2-gtk-3.0`). Each kind of device needs its own
system service or tool: `adb` for phones, `gvfs-backends` for cameras (PTP/MTP), `udisks2` for SD cards and USB
drives; GoPros need nothing extra. Optional: `scrcpy` (mirroring), `gphoto2` (camera battery, settings, clock),
`exiftool` and `ffprobe` (capture dates for imports), `exfatprogs` (exFAT formatting and checks).

## .deb

```sh
make deb                                        # -> packaging/dist/gadgetry_<version>_all.deb
packaging/build-deb.sh /some/out/dir            # same, different output folder
dpkg-deb -I packaging/dist/gadgetry_*_all.deb   # inspect: control fields
dpkg-deb -c packaging/dist/gadgetry_*_all.deb   # inspect: file list
sudo apt install ./packaging/dist/gadgetry_*_all.deb   # install (pulls in python3-gi, gtk + the Recommends)
```

What the .deb contains:

- **Package details.** `Architecture: all`, version taken from `gadgetry/__init__.py`. Depends (kept minimal: what the
  app needs to start): `python3 (>= 3.10), python3-gi, gir1.2-gtk-3.0`. Recommends (apt installs them by
  default; each enables one kind of device or feature): `adb` (phones), `gvfs-backends` (cameras),
  `udisks2` (cards and drives), `libimage-exiftool-perl` and `ffmpeg` (capture dates via exiftool/ffprobe),
  `gphoto2` (camera battery, settings, clock), `scrcpy` (mirroring), `exfatprogs` (exFAT format/check).
  Suggests: `python3-cryptography` (WhatsApp decryption in backups).
- **The program.** The `gadgetry/` package goes into `/usr/lib/gadgetry/gadgetry/`, complete: every module,
  `profiles/*.json`, `ui/*.css`, and `android/phone_backup.py` + `android/wa_decrypt.py` (the Backup page runs
  `phone_backup.py` as a script). Keep that path: `common.is_system_install()` is true exactly when the package's
  parent folder is `/usr/lib/gadgetry`.
- **Launcher.** `/usr/bin/gadgetry`.
- **Desktop integration.** The desktop file, the metainfo, and the icons (scalable, symbolic and 48–256 px
  PNGs).
- **Debian docs.** `/usr/share/doc/gadgetry/{copyright,changelog.gz,README.md}`.
- **Background service, shipped but off.** `/usr/lib/systemd/user/gadgetry-daemon.service` (enable it per user
  with `systemctl --user enable --now gadgetry-daemon`), the autostart template
  `/usr/share/gadgetry/com.amolven.gadgetry.daemon.desktop` (used by `gadgetry install-desktop --autostart`; nothing
  goes into `/etc/xdg/autostart`), the tray's status icons in `/usr/share/gadgetry/icons/status/`, and
  `/usr/share/doc/gadgetry/sbc/` (single-board computer setup, LED hook example). The package enables and starts
  nothing.

What it leaves out:

- Everything outside the `gadgetry/` package (`tests/`, `docs/`, `packaging/` itself), `__pycache__/`, and any
  `profiles/my-*.json` left in the package (personal; set `INCLUDE_PERSONAL_PROFILES=1` to keep them).

Install and remove scripts:

- `postinst` byte-compiles `/usr/lib/gadgetry`, and `prerm` removes the caches.
- Debian's `adb` package brings the udev rules, so USB works without extra steps.

`GADGETRY_MAINTAINER="Name <mail>"` overrides the Maintainer field, for example in a fork. The
`copyright` file (written by `build-deb.sh`) already states GPL-3.0-or-later.

## Flatpak / Flathub

```sh
cd packaging/flatpak
flatpak install flathub org.gnome.Sdk//51 org.gnome.Platform//51
flatpak-builder --user --install --force-clean build-dir com.amolven.gadgetry.yml
flatpak run com.amolven.gadgetry
```

**Runtime.** `org.gnome.Platform//51` (GNOME 51, released September 2026) provides Python, PyGObject and
GTK 3.

**adb.** It's built from source with the CMake port of AOSP android-tools (`nmeum/android-tools` 37.0.0p1,
building only the `adb` target). That makes it Apache-2.0. OpenAndroidInstaller's Flathub manifest
downloads Google's prebuilt platform-tools instead, which falls under the SDK licence. The build also needs
protobuf and abseil modules (plus build-only googletest). brotli, lz4, zstd and pcre2 come from the SDK;
fmt and libusb come bundled in the tarball.

**Permissions** (`finish-args`): `--device=all --share=network --share=ipc --socket=fallback-x11
--socket=wayland --persist=.android`, plus for the new device kinds:

- `--system-talk-name=org.freedesktop.UDisks2` for SD cards and USB drives. Mount, format and image calls are
  still authorised by the host's polkit, so the sandbox gets no more than the user already has.
- `--talk-name=org.gtk.vfs.*` for cameras through the host's gvfs. The runtime's GIO must speak the same gvfs
  D-Bus protocol as the host, and files are read through `gphoto2://`/`mtp://` URIs (no FUSE paths).
- `--filesystem=xdg-pictures` and `--filesystem=xdg-videos` for the default import libraries. Importing from a
  card by its mount point would also need read access to `/run/media` or `/media` (undecided; the file chooser
  portal works without it).

**TODO before Flathub:**

- the sha256 values marked TODO (the android-tools one is taken from Termux and still needs checking);
- a `git` source instead of the local `dir` source;
- the developer name, project URLs and screenshots in the metainfo (the licence is already set);
- deciding on `--filesystem=~/PhoneBackups:create` and read access to `/run/media`;
- justifying the UDisks2 and gvfs bus names to the reviewers.

**udev / "no permissions".** Flatpak can't install udev rules. With `--device=all`, the host still decides
whether the user may open the phone's USB device. Without a host rule, `adb devices` prints
`<serial>  no permissions (missing udev rules? user is in the plugdev group); see [...]`.

- gadgetry must detect that state (match `no permissions` in the device list) and explain it instead of
  showing an empty or broken device.
- The message should give the one-line host fix: Debian/Ubuntu
  `sudo apt install android-sdk-platform-tools-common`, Fedora `sudo dnf install android-tools`, Arch
  `sudo pacman -S android-udev`. Then unplug and replug the phone.
- Inside Flatpak, `/.flatpak-info` exists, so the message can say "this is a Flatpak; the rule must be
  installed on the host".

**Not available in the Flatpak (yet):**

- **Mirroring:** scrcpy isn't bundled.
- **WhatsApp decryption:** the runtime has no `cryptography` module.
- **Adopting the host's adb key:** the Flatpak keeps its own `~/.android`, so the phone asks to authorise
  it again.
- **gphoto2, exiftool, ffprobe:** not in the runtime. Camera battery/settings/clock are unavailable, and imports
  date files by the device's timestamps (the clock offset still works).

## Windows and macOS

See [BUILDING.md](BUILDING.md):

- **Windows:** MSYS2 UCRT64 (`python`, `python-gobject`, `gtk3`, `pyinstaller`), then the PyInstaller spec,
  with Inno Setup as an option.
- **macOS:** Homebrew (`pygobject3`, `gtk+3`) plus PyInstaller, which produces `gadgetry.app`.

Phones (adb), GoPros (HTTP, USB or Wi-Fi) and imports from folders or a card reader's drive are written to work
there (README.md, "Platforms"). Cameras and card management depend on the native backends (`camera_win`,
`camera_gphoto`, `storage_win`, `storage_mac`, listed in the spec's `hiddenimports`); until one exists, the app
shows a plain status page with the reason. Both builds are unsigned. BUILDING.md explains SmartScreen's **More info > Run anyway**, and on macOS
right-click > Open (macOS 14 and earlier), **Privacy & Security > Open Anyway** (15+) or
`xattr -dr com.apple.quarantine`. Neither build bundles adb. Users install Google's platform-tools on their
own machine.

## Licences

| Component | Licence | How it's handled |
|---|---|---|
| GTK 3, GLib, Pango, gdk-pixbuf, PyGObject | LGPL-2.1-or-later | **.deb / Flatpak:** they come from the system or runtime and nothing is bundled. **Windows/macOS:** bundled as separate shared libraries (onedir, dynamic linking, so users can swap them). Ship their licence texts (put them in `packaging/licenses/` and the spec bundles them) and point to the MSYS2/Homebrew sources. |
| adb | Apache-2.0 when built from source | The Flatpak builds it from source and ships the AOSP NOTICE. Google's prebuilt platform-tools zip is under the Android SDK licence (no redistribution), so it's never bundled. The .deb depends on Debian's `adb` (built from source). Windows/macOS users download platform-tools themselves. |
| UAD-ng debloat lists | GPL-3.0 | Never bundled. `uadimport.py` imports a file or URL the user picks, at runtime. |
| scrcpy | Apache-2.0 | Not bundled; a recommended/optional external program. |
| Icon artwork | same as gadgetry | Original, made for this project. |
| exiftool, ffmpeg, gphoto2, exfatprogs | various (Perl/Artistic, LGPL/GPL, GPL) | Never bundled; optional external programs found on PATH. |
| **Gadgetry itself** | **GPL-3.0-or-later** | `LICENSE` at the top of the source tree; metainfo `<project_license>`, the .deb `copyright` file and the Inno `LicenseFile` all point to it. GPL-compatible components (the UAD lists, GPL tools) can be bundled if ever needed. |

## Code changes the packaging asked for

Done in the code: `--version` (keep the metainfo `<release version>` in sync; `make check` compares them), data
files found next to the code under `/usr/lib/gadgetry`, `os.nice` only on POSIX in `android/backup.py`, `NO_WINDOW`
(no console flashes on Windows) for every subprocess including `phone_backup.py`'s, and the `no permissions` adb
state explained with the udev fix (Linux) or the USB driver (Windows).

Portability (2026-12): per-OS data/config folders (`common.home()`, `common.config_dir()`), Windows-safe file
names in imports, file pulls and backups (Linux layout unchanged), GoPro discovery through `ipconfig` /
PowerShell / `ifconfig`, adb looked for in the usual platform-tools folders, `os.startfile` / `open` for "Open",
a lock-file single instance off Linux, `install-desktop` explained instead of run off Linux, the window icon found
in `<bundle>/share/icons`, monospace fonts named per OS, dark mode read from Windows/macOS at start-up, and the
AppUserModelID on Windows.

For `ui/app.py` (done: see `app_icon_name()` and `install_desktop_entry()`): the window icon should be the app ID
`com.amolven.gadgetry` (Adwaita has no `phone` icon on Windows/macOS); `install-desktop` should write
`~/.local/share/applications/com.amolven.gadgetry.desktop` from `packaging/com.amolven.gadgetry.desktop` (with
`Exec=<sys.executable> <PKG_DIR> gui`, from `common.self_command()`), copy the icons from `packaging/icons/`, remove an old
`gadgetry.desktop`, and do nothing when installed system-wide, in Flatpak (`/.flatpak-info`) or frozen
(`sys.frozen`). The desktop file name must equal the app ID so GNOME matches the window (Wayland app_id) to its
launcher; `StartupWMClass=gadgetry` matches `GLib.set_prgname("gadgetry")` on X11 (change both together).
