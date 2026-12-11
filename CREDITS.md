# Credits and sources

Gadgetry relies on other people's specifications, reverse-engineering, documentation and free software. This is
the list of what it uses and where to find it. Gadgetry doesn't bundle any of the third-party programs or data
below. They're installed separately, or only downloaded when you ask for them.

## Inspiration

- **[Gadgetbridge](https://gadgetbridge.org/)** ([source](https://codeberg.org/Freeyourgadget/Gadgetbridge),
  AGPL-3.0) is the inspiration for Gadgetry's approach: control your own devices with free software, with no
  vendor cloud or vendor app. Gadgetry's phone backup also triggers and copies Gadgetbridge's own database export.

## Phones (Android)

- **Android Debug Bridge**: [adb documentation](https://developer.android.com/tools/adb) and
  [SDK Platform-Tools](https://developer.android.com/tools/releases/platform-tools). Most phone commands follow
  the `pm`, `cmd package`, `appops`, `settings`, `dumpsys` and `screenrecord` sources in the
  [Android Open Source Project](https://cs.android.com/).
- **USB drivers** (Windows): Google's [OEM USB drivers](https://developer.android.com/studio/run/oem-usb) and
  [Google USB Driver](https://developer.android.com/studio/run/win-usb) pages, and the
  [Samsung Android USB Driver](https://developer.samsung.com/android-usb-driver).
- **Android binary XML** (`axml.py`, used to read APK manifests without `aapt`): the resource format from AOSP's
  `ResourceTypes.h`.
- **[Universal Android Debloater Next Generation](https://github.com/Universal-Debloater-Alliance/universal-android-debloater-next-generation)**
  (GPL-3.0): its community list (`uad_lists.json`) can be downloaded and converted into debloat profiles. It's
  never bundled. Gadgetry's own profiles are written separately.
- **[SMS Import / Export](https://github.com/tmo1/sms-ie)** (GPL-3.0): phone backups write messages and calls in
  its export format, so its Import can restore them.
- **[wa-crypt-tools](https://github.com/ElDavoo/wa-crypt-tools)**: the community's documentation of WhatsApp's
  `.crypt15` backup format, which `wa_decrypt.py` follows.
- **[scrcpy](https://github.com/Genymobile/scrcpy)** (Apache-2.0): screen mirroring, run as a separate program.

## GoPros

- **[Open GoPro](https://gopro.github.io/OpenGoPro/)**: GoPro's official HTTP API
  ([OpenAPI spec](https://gopro.github.io/OpenGoPro/http/openapi.json)), used for status, media, settings and
  downloads.
- **[GPMF parser](https://github.com/gopro/gpmf-parser)** (Apache-2.0): the telemetry format that
  `gpmf.py` reads in pure Python for GPS tracks.
- **[ExifTool's GoPro tags](https://exiftool.org/TagNames/GoPro.html)**: the HiLight (`HLMT`) and GPS9 layouts.
- GoPro's [file naming convention](https://community.gopro.com/s/article/GoPro-Camera-File-Naming-Convention) and
  [GoPro Labs chapters](https://gopro.github.io/labs/control/chapters) pages explain how chaptered recordings
  are grouped.
- **[GPX 1.1](https://www.topografix.com/GPX/1/1/)** (TopoGrafix): the format of the exported tracks.

## Cameras, cards and imports

- **[UDisks2](https://storaged.org/doc/udisks2-api/latest/)** handles cards and drives on Linux, and
  **[GIO / gvfs](https://docs.gtk.org/gio/)** handles cameras and MTP devices.
- **[gphoto2 / libgphoto2](http://www.gphoto.org/)** ([CLI reference](http://www.gphoto.org/doc/manual/ref-gphoto2-cli.html),
  LGPL/GPL) provides camera settings, the clock, and the macOS camera backend.
- **SD Association**: card formatting follows the partition layout of the
  [SD Memory Card Formatter](https://www.sdcard.org/downloads/formatter/) (FAT32 up to 32 GB, exFAT above,
  aligned to the card's erase blocks).
- **[f3](https://github.com/AltraMayor/f3)** (GPL-3.0): the fake-capacity test follows the same idea.
- **[ExifTool](https://exiftool.org/)** and **[FFmpeg](https://ffmpeg.org/)**
  ([metadata format](https://ffmpeg.org/ffmpeg-formats.html#Metadata-1)) provide capture dates, chapter merging
  and HiLight chapter lists. Both are run as separate programs.
- **[exfatprogs](https://github.com/exfatprogs/exfatprogs)**: exFAT formatting and checks through UDisks.

## Windows and macOS

- **Windows:**
  - Shell and Windows Portable Devices: [Folder.CopyHere](https://learn.microsoft.com/windows/win32/shell/folder-copyhere),
    [FolderItem.InvokeVerb](https://learn.microsoft.com/windows/win32/shell/folderitem-invokeverb),
    [ShellFolderItem.ExtendedProperty](https://learn.microsoft.com/windows/win32/shell/shellfolderitem-extendedproperty),
    [ShellSpecialFolderConstants](https://learn.microsoft.com/windows/win32/api/shldisp/ne-shldisp-shellspecialfolderconstants)
    and [C# and the WPD API](https://learn.microsoft.com/archive/blogs/dimeby8/c-and-the-wpd-api).
  - PowerShell's Storage module: [Format-Volume](https://learn.microsoft.com/powershell/module/storage/format-volume),
    [Repair-Volume](https://learn.microsoft.com/powershell/module/storage/repair-volume),
    [MSFT_Disk](https://learn.microsoft.com/windows-hardware/drivers/storage/msft-disk) and
    [chkdsk](https://learn.microsoft.com/windows-server/administration/windows-commands/chkdsk).
  - [Naming files](https://learn.microsoft.com/windows/win32/fileio/naming-a-file).
  - USB NCM for GoPros: [supported USB classes](https://learn.microsoft.com/windows-hardware/drivers/usbcon/supported-usb-classes)
    and [connecting with USB NCM](https://learn.microsoft.com/windows-hardware/manufacture/desktop/factoryos/connect-using-usb-ncm).
- **macOS:** the [diskutil manual](https://keith.github.io/xcode-man-pages/diskutil.8.html) and Apple's
  [TN2065](https://developer.apple.com/library/archive/technotes/tn2065/_index.html).
  [OpenMTP](https://openmtp.ganeshrvel.com) is suggested for browsing phones.

## Libraries and packaging

- **[GTK 3](https://www.gtk.org/)** and **[PyGObject](https://pygobject.gnome.org/)** (LGPL-2.1+) for the desktop
  app. Its icons come by name from the system's [Adwaita icon theme](https://gitlab.gnome.org/GNOME/adwaita-icon-theme).
- **[libayatana-appindicator](https://github.com/AyatanaIndicators/libayatana-appindicator)** for the tray icon.
- **[cryptography](https://cryptography.io/)** (Apache-2.0 / BSD), optional, for WhatsApp backup decryption.
- Packaging uses [PyInstaller](https://pyinstaller.org/), [Inno Setup](https://jrsoftware.org/isinfo.php),
  [Flatpak](https://flatpak.org/) (with [android-tools](https://github.com/nmeum/android-tools) built in the
  manifest), [MSYS2](https://www.msys2.org/), [Homebrew](https://brew.sh/), the
  [AppStream](https://www.freedesktop.org/software/appstream/docs/) metadata spec and Debian's
  [copyright format](https://www.debian.org/doc/packaging-manuals/copyright-format/1.0/).

## README

- The banner and disclosure are made with the author's
  [README generator](https://github.com/amolvenkataraman/amolvenkataraman/tree/main/tools). They use
  [Source Serif 4](https://github.com/adobe-fonts/source-serif) and
  [Instrument Sans](https://github.com/Instrument/instrument-sans) (both SIL Open Font License), converted to
  outlines.
- The AI disclosure uses the [HAI Scale](https://haiscale.amolven.com/), and the badges come from
  [Shields.io](https://shields.io/).

If something here is missing or wrongly credited, please open an issue.
