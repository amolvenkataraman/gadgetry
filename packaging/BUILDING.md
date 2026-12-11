# Building Gadgetry for Windows and macOS yourself

> **These builds are unsigned and untested.** Nobody has run them on Windows or macOS yet. gadgetry is
> built and tested on Linux (Pop!_OS 22.04). The steps below follow how other GTK 3 + PyGObject apps are
> packaged on those systems (Gaphor, Quod Libet, Meld). Expect to fix small things the first time.
>
> **Free-only policy.** The project pays no platform for an account: no Apple Developer Program, no
> code-signing certificate, no paid store. So there is no notarised macOS app and no signed Windows
> installer. You build it on your own machine, and Windows SmartScreen and macOS Gatekeeper will warn the
> first time (how to get past that is below).
>
> **What works there.** Phones (adb), GoPros (Open GoPro over HTTP, USB or Wi-Fi) and imports from a folder or a
> card reader's drive letter / volume are written to work (see the Platforms table in `README.md`). SD cards use
> `storage_win` (PowerShell Storage module; format, check and image backup need **Run as administrator**) and
> `storage_mac` (`diskutil`); image restore is Linux-only. Cameras use `camera_win` (WPD) and `camera_gphoto`
> (gphoto2). Whenever a backend can't work on a computer, the app shows a plain status page saying why, and the
> CLI prints the same reason. exiftool and ffprobe are used for capture dates when they're on `PATH`.

Both builds use the same PyInstaller spec, `packaging/pyinstaller/gadgetry.spec`:

- **Onedir, not onefile.** A folder starts faster than a self-extracting exe, and it keeps GTK/GLib as
  separate, replaceable shared libraries, which is what the LGPL asks for.
- **What it collects.** PyInstaller's own `gi` hooks bring in the GI typelibs, the gdk-pixbuf loaders
  (including the SVG loader from librsvg), the compiled GSettings schemas, and the Adwaita GTK and icon
  themes. The spec trims Adwaita down to its symbolic, scalable and small icons, and GTK's translations to
  English.
- **Two executables.** `gadgetry` is the desktop app, with no console window on Windows.
  `gadgetry-cli` is the same program with a console, for `gadgetry-cli devices`, `--help` and so on.
- **Entry point.** `packaging/pyinstaller/gadgetry_launch.py` opens the desktop app when it gets no
  arguments. It also runs `phone_backup.py` in-process when the Backup page asks for it, and it adds the
  exe's folder (and Homebrew's `bin` on macOS) to `PATH` so `adb` and `scrcpy` are found.

Run every command below from the repository root (the folder with `README.md`, `pyproject.toml` and the
`gadgetry/` package). The spec finds everything from there, including `gadgetry/android/phone_backup.py`.

---

## Windows (MSYS2 UCRT64)

### 1. Install MSYS2 and the build packages

1. Install MSYS2 from https://www.msys2.org/ (free) and open the **MSYS2 UCRT64** shell. The other
   shells (MINGW64, CLANG64, MSYS) use different package prefixes.
2. Update it, then install the packages:

   ```sh
   pacman -Syu        # may close the shell; reopen "MSYS2 UCRT64" and run it again
   pacman -S --needed \
     mingw-w64-ucrt-x86_64-python \
     mingw-w64-ucrt-x86_64-python-gobject \
     mingw-w64-ucrt-x86_64-gtk3 \
     mingw-w64-ucrt-x86_64-librsvg \
     mingw-w64-ucrt-x86_64-adwaita-icon-theme \
     mingw-w64-ucrt-x86_64-pyinstaller \
     mingw-w64-ucrt-x86_64-python-pillow
   # optional, only for WhatsApp decryption in backups:
   pacman -S --needed mingw-w64-ucrt-x86_64-python-cryptography
   ```

   MSYS2 packages PyInstaller itself (`mingw-w64-ucrt-x86_64-pyinstaller`, 6.x). Use that rather than `pip`,
   so it matches MSYS2's Python and GTK. All of these packages exist on packages.msys2.org as of December 2026
   (Python 3.14, GTK 3.24.52, PyGObject 3.58).

3. Check that GTK loads (no window opens):

   ```sh
   python -c "import gi; gi.require_version('Gtk','3.0'); from gi.repository import Gtk; print(Gtk.get_major_version(), Gtk.get_minor_version())"
   ```

### 2. Run from source (optional, quickest test)

```sh
cd /c/path/to/checkout
python -m gadgetry gui
```

### 3. Build the folder

```sh
cd /c/path/to/checkout
pyinstaller --noconfirm --clean packaging/pyinstaller/gadgetry.spec
```

Result: `dist/gadgetry/` with `gadgetry.exe`, `gadgetry-cli.exe` and an `_internal/` folder. Zip the whole
`dist/gadgetry/` folder to share it. Both exes need everything next to them.

Quick checks (no device needed):

```sh
./dist/gadgetry/gadgetry-cli.exe --version
./dist/gadgetry/gadgetry-cli.exe devices          # phones need adb (below); cards/cameras say what's missing
cd tests && python -m unittest test_platform       # the faked-OS tests also run on Windows
```

### 4. adb on Windows

gadgetry doesn't include adb:

- **Google's platform-tools zip** is under the Android SDK licence, which doesn't allow redistribution.
  gadgetry therefore doesn't ship it, and neither should your zip or installer.
- **Each user downloads it** from https://developer.android.com/tools/releases/platform-tools (free, no
  account). Then any one of these works:
  - unzip it so `adb.exe` is at `%USERPROFILE%\platform-tools\adb.exe` or `C:\platform-tools\adb.exe`;
  - copy `adb.exe`, `AdbWinApi.dll` and `AdbWinUsbApi.dll` into the gadgetry folder next to `gadgetry.exe`,
    or into a `platform-tools\` subfolder there (the launcher adds both to `PATH`);
  - `scoop install adb` or `choco install adb` (their shims in `%USERPROFILE%\scoop\shims` and
    `C:\ProgramData\chocolatey\bin` are searched);
  - Android Studio's SDK (`%LOCALAPPDATA%\Android\Sdk\platform-tools`, or `%ANDROID_HOME%`) is searched too;
  - or put platform-tools on `PATH`, or set `GADGETRY_ADB=C:\path\to\adb.exe`.
- **Mirroring** needs scrcpy (Apache-2.0), from https://github.com/Genymobile/scrcpy/releases. Put it on
  `PATH` or next to `gadgetry.exe` in the same way. scrcpy's Windows zip also contains an adb.exe.

### 5. USB drivers on Windows

- **Many recent phones** expose the Microsoft OS descriptors adb needs. Windows binds the generic WinUSB
  driver to them by itself.
- **Samsung:** install Samsung's **Android USB Driver for Windows** (https://developer.samsung.com/android-usb-driver).
- **Pixel and Nexus phones:** if `adb devices` shows nothing while USB debugging is on, install the
  **Google USB Driver** (https://developer.android.com/studio/run/win-usb).
- **Xiaomi and other brands:** install the maker's OEM driver. Android's "OEM USB drivers" page
  (https://developer.android.com/studio/run/oem-usb) lists them. All of them are free.
- In Device Manager a working phone shows as **Android Composite ADB Interface**. Gadgetry's "Connect your
  phone" page shows these driver hints on Windows (and the udev rule only on Linux).
- **Check the phone itself.** USB debugging must be on, the USB mode is often best set to "File transfer",
  and the phone must accept the "Allow USB debugging?" prompt.

### 5b. GoPro over USB on Windows

Set the camera's Preferences > Connections > USB Connection to **GoPro Connect**. Windows 11 has the USB NCM
driver built in (`UsbNcm.sys`; Device Manager shows **UsbNcm Host Device** under Network adapters), and
Microsoft's Factory OS documentation says Windows 10 from version 1903 has it as well
(https://learn.microsoft.com/windows-hardware/manufacture/desktop/factoryos/connect-using-usb-ncm). Gadgetry
finds the camera's `172.2X.1YZ.5x` address with `ipconfig /all` (or PowerShell `Get-NetIPAddress` as a fallback);
nothing needs to be installed. If the camera appears under "Other devices" without a driver, use Wi-Fi or MTP
mode instead. Not yet tried with a real camera.

### 6. Optional: an installer with Inno Setup (free)

1. Install Inno Setup 6 from https://jrsoftware.org/isinfo.php.
2. Build the folder (step 3), then, from the repository root in a normal Windows terminal:

   ```bat
   "C:\Program Files (x86)\Inno Setup 6\ISCC.exe" /DAppVersion=0.1.0 packaging\windows\gadgetry.iss
   ```

3. The output is `packaging\windows\Output\gadgetry-0.1.0-setup.exe`.

The installer installs per user by default, so there's no admin prompt. It adds a Start-menu entry, with a
desktop icon as an option. It does not include adb.

### 7. "Windows protected your PC"

The exe and the installer are unsigned, so SmartScreen may block the first start. Click **More info**, then
**Run anyway**. Signing would cost money every year, which this project doesn't pay.

### Windows: what the code already handles

- **Backup page.** The backup runs at below-normal priority with `BELOW_NORMAL_PRIORITY_CLASS` (no `os.nice`).
- **No console flashes.** Every host command (adb, ipconfig, PowerShell, scrcpy, exiftool, ffprobe, and
  `phone_backup.py`'s own adb calls) passes `CREATE_NO_WINDOW`.
- **File names.** Phone and camera names Windows refuses (`< > : " \ | ? *`, trailing dots/spaces, `CON`,
  `AUX`, `COM1`…) are written with look-alike full-width characters (`:` becomes `：`), the same way every time,
  so re-runs and the import index agree. Paths near 260 characters get the `\\?\` prefix.
- **Single window.** A second start shows "Gadgetry is already open" (a lock file in `%APPDATA%\Gadgetry`).
- **Taskbar.** The process uses the AppUserModelID `com.amolven.gadgetry`, the same as the installer's
  shortcut, so the taskbar shows the right icon.

---

## macOS (Homebrew)

### 1. Install the build packages

1. Install Homebrew from https://brew.sh (free) and the Xcode command-line tools (`xcode-select --install`,
   free, no developer account).
2. Install the packages:

   ```sh
   brew install python@3.14 pygobject3 gtk+3 librsvg adwaita-icon-theme
   "$(brew --prefix python@3.14)/bin/python3.14" -m venv --system-site-packages ~/.venvs/gadgetry-build
   ~/.venvs/gadgetry-build/bin/pip install pyinstaller pillow
   ```

   `--system-site-packages` lets the venv see Homebrew's PyGObject (`gi`). Homebrew builds `pygobject3` for
   its current Pythons (3.14 and 3.15 in December 2026; `brew info pygobject3` shows them), so use one of those.
   Pillow lets PyInstaller turn the PNG icon into an `.icns`. pip only installs into that venv; nothing is
   installed system-wide.

3. Check that GTK loads (no window opens):

   ```sh
   ~/.venvs/gadgetry-build/bin/python -c "import gi; gi.require_version('Gtk','3.0'); from gi.repository import Gtk; print('ok')"
   ```

### 2. adb and scrcpy

```sh
brew install --cask android-platform-tools   # Google's adb, installed on your own machine
brew install scrcpy                          # optional, for mirroring
```

macOS needs no USB driver for adb.

The `.app` doesn't include adb, for the same licence reason as on Windows. Apps started from Finder don't
see your shell's `PATH`, so gadgetry also looks in `/opt/homebrew/bin`, `/usr/local/bin`, Android Studio's
`~/Library/Android/sdk/platform-tools`, `$ANDROID_HOME/platform-tools` and `~/platform-tools` (Google's zip
unpacked in your home folder). You can also point gadgetry at another adb with `GADGETRY_ADB`. If adb sees no
phone, quit Android File Transfer, OpenMTP or Smart Switch: they can hold the phone's USB connection.

GoPros over USB need no driver either (macOS supports USB NCM devices natively); gadgetry reads the camera
network's address from `ifconfig`.

### 3. Run from source (optional)

```sh
cd /path/to/checkout
~/.venvs/gadgetry-build/bin/python -m gadgetry gui
```

### 4. Build the .app

```sh
cd /path/to/checkout
~/.venvs/gadgetry-build/bin/pyinstaller --noconfirm --clean packaging/pyinstaller/gadgetry.spec
```

Result: `dist/gadgetry.app`. The CLI twin is at `dist/gadgetry.app/Contents/MacOS/gadgetry-cli`. To share
the app, zip it with `ditto -c -k --keepParent dist/gadgetry.app gadgetry-macos.zip`, which keeps the
symlinks.

### 4b. A zip and a .dmg (free tools only)

```sh
sh packaging/macos/make-dmg.sh      # -> dist/gadgetry-<version>-macos-<arm64|x86_64>.zip and .dmg
```

The script uses only Apple's own `ditto` (zip that keeps the bundle's symlinks) and `hdiutil` (compressed dmg
with an Applications link). Both files are unsigned; see the next section for what people who download them see.

On Apple Silicon, PyInstaller **ad-hoc** signs the binaries automatically (`codesign -s -`). That is free
and needs no account, and arm64 macOS refuses to run completely unsigned code. It is **not** a Developer ID
signature and **not** notarisation. The build only runs on the CPU type it was built on (arm64 or x86_64).

### 5. Opening an unsigned, un-notarised app

- **Your own build** on the Mac where you built it carries no quarantine flag, so it simply opens.
- **A zip someone downloaded** is quarantined, and Gatekeeper says it "can't be opened" or "cannot verify
  the developer". Either:
  - **macOS 14 and earlier:** right-click (Control-click) `gadgetry.app`, choose **Open**, then **Open**
    again. This is needed once.
  - **macOS 15 and later:** try to open it once, then go to **System Settings > Privacy & Security**,
    scroll to the message about gadgetry and click **Open Anyway**.
  - **Terminal (any version):** remove the quarantine flag yourself:

    ```sh
    xattr -dr com.apple.quarantine /Applications/gadgetry.app
    ```

Only do this for a build you trust, ideally one you built yourself.

---

## The background service (automations) on Windows and macOS

`gadgetry daemon` (use `gadgetry-cli daemon` from the PyInstaller build, so it has a console for its log) runs the
same automations as on Linux; see "Background service and automations" in `README.md`. Untested on both systems.

- **Tray icon.** AppIndicator doesn't exist there, so the service falls back to `Gtk.StatusIcon`, which GTK 3
  still supports on Windows (notification area) and, partly, on macOS (the menu bar). If neither works, it runs
  without an icon; `--no-tray` turns it off.
- **Device events.** There are no UDisks signals: cards are noticed by `storage.watch()` (a cheap in-process
  fingerprint every 5 s), cameras by listing them every 30 s, GoPros when the network changes, phones through
  `adb track-devices` as on Linux.
- **Start at log-in.** There is no systemd or XDG autostart. Windows: Task Scheduler, "At log on", program
  `gadgetry-cli.exe`, arguments `daemon`. macOS: a LaunchAgent plist in `~/Library/LaunchAgents/` with
  `ProgramArguments` `/Applications/gadgetry.app/Contents/MacOS/gadgetry-cli` and `daemon`, `RunAtLoad` true.
- **The lock** that keeps a second service from starting, and tells the app the service owns automations, is
  `autorun.lock` in the data folder (`msvcrt` byte lock on Windows, `flock` on macOS).
- **LED hook.** `indicator.command` works the same (a program with the state as its last argument); the GPIO
  example is Linux-only.

## Licence checklist for anything you hand to other people

| Component | Licence | What to do |
|---|---|---|
| GTK 3, GLib, Pango, gdk-pixbuf, librsvg, PyGObject and similar | LGPL-2.1+ | Fine to ship as separate shared libraries (onedir). Include their licence texts and say where the source is (MSYS2 and Homebrew publish theirs). MSYS2 puts the texts in `/ucrt64/share/licenses/<package>/`; with Homebrew they're in `$(brew --prefix)/opt/<formula>/`. Copy them into `packaging/licenses/` before building, and the spec adds them to the bundle. |
| Python | PSF licence | PyInstaller bundles it; include its licence text. |
| Adwaita icon theme | CC-BY-SA-3.0 / LGPL-3.0 | Include its licence text. |
| adb | Apache-2.0 when built from source; Google's prebuilt zip is under the Android SDK licence | Don't bundle Google's zip. Users install it themselves, as above. |
| UAD-ng debloat lists | GPL-3.0 | Never bundled. gadgetry only imports a file or URL the user picks, at runtime. |
| gadgetry itself | GPL-3.0-or-later | `LICENSE` ships with the source; the Inno installer shows it. |

---

## Building on GitHub's free runners (optional)

`packaging/github-actions/build-windows-macos.yml` is a GitHub Actions workflow that runs the steps above on
`windows-2025` (MSYS2 via `msys2/setup-msys2@v2`), `macos-15` (arm64) and `macos-15-intel` (x86_64), runs
`test_platform`, smoke-tests `gadgetry-cli --version`, and uploads the zip, the Inno installer and the dmg as
artefacts. It has **never been run**, and it stays inactive in `packaging/` (GitHub only runs workflows from
`.github/workflows/`). To turn it on:

```sh
mkdir -p .github/workflows
cp packaging/github-actions/build-windows-macos.yml .github/workflows/
git add .github/workflows/build-windows-macos.yml && git commit -m "CI: Windows and macOS builds" && git push
```

then start it from the Actions tab (or push a `v*` tag). Every step runs from the repository root. Public
repositories get these runners free.
