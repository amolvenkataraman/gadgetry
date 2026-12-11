#!/bin/sh
# Build an architecture-independent Gadgetry .deb with plain dpkg-deb (no debhelper, no downloads).
#
#   packaging/build-deb.sh [OUT_DIR]          default OUT_DIR: packaging/dist
#
# Layout inside the package:
#   /usr/lib/gadgetry/gadgetry/        the Python package (every module, profiles/*.json, ui/*.css; android/ holds
#                                      phone_backup.py and wa_decrypt.py, which the Backup page runs as a script).
#                                      common.is_system_install() is true exactly when the package's parent is
#                                      /usr/lib/gadgetry, so keep this path.
#   /usr/bin/gadgetry                  launcher
#   /usr/share/applications/com.amolven.gadgetry.desktop
#   /usr/share/metainfo/com.amolven.gadgetry.metainfo.xml
#   /usr/share/icons/hicolor/{scalable,symbolic,NxN}/apps/com.amolven.gadgetry*.{svg,png}
#   /usr/share/doc/gadgetry/{copyright,changelog.gz,README.md}
#   Background service (automations), shipped but never enabled:
#   /usr/lib/systemd/user/gadgetry-daemon.service           systemctl --user enable --now gadgetry-daemon
#   /usr/share/gadgetry/com.amolven.gadgetry.daemon.desktop  template for `gadgetry install-desktop --autostart`
#   /usr/share/gadgetry/icons/status/gadgetry-status-*.svg   tray icons per state
#   /usr/share/doc/gadgetry/sbc/{README.md,led-hook.example.sh}   single-board computer + LED setup
#
# Environment:
#   GADGETRY_MAINTAINER        Maintainer field (default: the project's maintainer)
#   INCLUDE_PERSONAL_PROFILES  set to 1 to also ship profiles/my-*.json (left out by default: personal)
#   SOURCE_DATE_EPOCH          honoured for file mtimes (reproducible builds)
#
# Verify without installing:  dpkg-deb -I OUT/gadgetry_*.deb ; dpkg-deb -c OUT/gadgetry_*.deb
set -eu
umask 022

HERE=$(cd "$(dirname "$0")" && pwd)          # <repo>/packaging
REPO=$(dirname "$HERE")                       # <repo>             (README.md, LICENSE)
SRC="$REPO/gadgetry"                          # <repo>/gadgetry    (the Python package)
APP_ID=com.amolven.gadgetry
OUT=${1:-"$HERE/dist"}
MAINTAINER=${GADGETRY_MAINTAINER:-"Amol Venkataraman <amolven16@gmail.com>"}

VERSION=$(sed -n 's/^__version__ *= *["'\'']\([^"'\'']*\)["'\''].*/\1/p' "$SRC/__init__.py")
[ -n "$VERSION" ] || { echo "could not read __version__ from $SRC/__init__.py" >&2; exit 1; }
[ -f "$SRC/android/phone_backup.py" ] || { echo "missing $SRC/android/phone_backup.py (adbx.py imports it)" >&2; exit 1; }
command -v dpkg-deb >/dev/null || { echo "dpkg-deb not found" >&2; exit 1; }

STAGE=$(mktemp -d "${TMPDIR:-/tmp}/gadgetry-deb.XXXXXX")
trap 'rm -rf "$STAGE"' EXIT INT TERM
ROOT="$STAGE/root"
LIB="$ROOT/usr/lib/gadgetry"
mkdir -p "$LIB/gadgetry/profiles" "$ROOT/usr/bin" "$ROOT/usr/share/applications" "$ROOT/usr/share/metainfo" \
         "$ROOT/usr/share/icons/hicolor/scalable/apps" "$ROOT/usr/share/icons/hicolor/symbolic/apps" \
         "$ROOT/usr/share/doc/gadgetry" "$ROOT/DEBIAN" "$ROOT/usr/lib/systemd/user" \
         "$ROOT/usr/share/gadgetry/icons/status" "$ROOT/usr/share/doc/gadgetry/sbc"

# --- program files: the whole package tree (*.py, profiles/*.json, ui/*.css, any future subpackage) except
#     caches and editor junk. tests/, docs/ and packaging/ sit next to the package, not in it, so they never get in.
(cd "$SRC" && find . \( -name __pycache__ -o -name '.?*' \) -prune -o -type f \
                   ! -name '*.pyc' ! -name '*~' ! -name '*.swp' ! -name '*.orig' ! -name '*.rej' -print) | LC_ALL=C sort |
while IFS= read -r f; do
    f=${f#./}
    case "$f" in
        profiles/my-*)
            if [ "${INCLUDE_PERSONAL_PROFILES:-0}" != 1 ]; then echo "skipping personal profile $f"; continue; fi ;;
    esac
    install -D -m 644 "$SRC/$f" "$LIB/gadgetry/$f"
done

# --- launcher. Running the package folder uses __main__.py, which puts /usr/lib/gadgetry on sys.path.
cat > "$ROOT/usr/bin/gadgetry" <<'EOF'
#!/bin/sh
exec /usr/bin/python3 /usr/lib/gadgetry/gadgetry "$@"
EOF
chmod 755 "$ROOT/usr/bin/gadgetry"

# --- desktop integration
install -m 644 "$HERE/$APP_ID.desktop" "$ROOT/usr/share/applications/$APP_ID.desktop"
install -m 644 "$HERE/$APP_ID.metainfo.xml" "$ROOT/usr/share/metainfo/$APP_ID.metainfo.xml"
install -m 644 "$HERE/icons/$APP_ID.svg" "$ROOT/usr/share/icons/hicolor/scalable/apps/$APP_ID.svg"
install -m 644 "$HERE/icons/$APP_ID-symbolic.svg" "$ROOT/usr/share/icons/hicolor/symbolic/apps/$APP_ID-symbolic.svg"
# PNG fallbacks for desktops without SVG icon support: rendered with GdkPixbuf/librsvg if available, else skipped.
for size in 48 64 128 256; do
    d="$ROOT/usr/share/icons/hicolor/${size}x${size}/apps"
    mkdir -p "$d"
    if ! python3 - "$HERE/icons/$APP_ID.svg" "$d/$APP_ID.png" "$size" 2>/dev/null <<'EOF'
import sys, gi
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import GdkPixbuf
GdkPixbuf.Pixbuf.new_from_file_at_size(sys.argv[1], int(sys.argv[3]), int(sys.argv[3])).savev(sys.argv[2], "png", [], [])
EOF
    then rmdir "$d" 2>/dev/null || true; echo "note: could not render ${size}px PNG icon (SVG still installed)"; break
    fi
    chmod 644 "$d/$APP_ID.png"
done

# --- background service: files only; nothing is enabled or started (no autostart entry in /etc/xdg/autostart)
install -m 644 "$HERE/systemd/gadgetry-daemon.service" "$ROOT/usr/lib/systemd/user/gadgetry-daemon.service"
install -m 644 "$HERE/$APP_ID.daemon.desktop" "$ROOT/usr/share/gadgetry/$APP_ID.daemon.desktop"
for f in "$HERE"/icons/status/gadgetry-status-*.svg; do
    install -m 644 "$f" "$ROOT/usr/share/gadgetry/icons/status/"
done

# --- docs required by Debian policy
cat > "$ROOT/usr/share/doc/gadgetry/copyright" <<'EOF'
Format: https://www.debian.org/doc/packaging-manuals/copyright-format/1.0/
Upstream-Name: gadgetry
Source: https://amolven.com

Files: *
Copyright: 2026 amolven
License: GPL-3.0+

Files: usr/share/icons/*
Copyright: 2026 amolven (original artwork made for Gadgetry)
License: GPL-3.0+

License: GPL-3.0+
 This program is free software: you can redistribute it and/or modify it under the terms of the GNU General
 Public License as published by the Free Software Foundation, either version 3 of the License, or (at your
 option) any later version.
 .
 This program is distributed in the hope that it will be useful, but WITHOUT ANY WARRANTY; without even the
 implied warranty of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the GNU General Public License
 for more details.
 .
 On Debian systems, the complete text of the GNU General Public License version 3 can be found in
 "/usr/share/common-licenses/GPL-3".
EOF
printf 'gadgetry (%s) unstable; urgency=low\n\n  * Package built with packaging/build-deb.sh.\n\n -- %s  %s\n' \
    "$VERSION" "$MAINTAINER" "$(LC_ALL=C date -R ${SOURCE_DATE_EPOCH:+-d @$SOURCE_DATE_EPOCH})" \
    | gzip -9n > "$ROOT/usr/share/doc/gadgetry/changelog.gz"
install -m 644 "$REPO/README.md" "$ROOT/usr/share/doc/gadgetry/README.md"
install -m 644 "$HERE/sbc/README.md" "$ROOT/usr/share/doc/gadgetry/sbc/README.md"
install -m 644 "$HERE/sbc/led-hook.example.sh" "$ROOT/usr/share/doc/gadgetry/sbc/led-hook.example.sh"
find "$ROOT/usr/share/doc/gadgetry" -type f -exec chmod 644 {} +

# --- maintainer scripts: byte-compile on install (dir is root-owned, so users can't write __pycache__),
#     remove the caches on removal. Desktop/icon caches are refreshed by dpkg triggers automatically.
cat > "$ROOT/DEBIAN/postinst" <<'EOF'
#!/bin/sh
set -e
if [ "$1" = configure ] && command -v python3 >/dev/null 2>&1; then
    python3 -m compileall -q /usr/lib/gadgetry >/dev/null 2>&1 || true
fi
exit 0
EOF
cat > "$ROOT/DEBIAN/prerm" <<'EOF'
#!/bin/sh
set -e
find /usr/lib/gadgetry -type d -name __pycache__ -prune -exec rm -rf {} + 2>/dev/null || true
exit 0
EOF
chmod 755 "$ROOT/DEBIAN/postinst" "$ROOT/DEBIAN/prerm"

# --- control
SIZE_KB=$(du -sk --exclude=DEBIAN "$ROOT" | cut -f1)
cat > "$ROOT/DEBIAN/control" <<EOF
Package: gadgetry
Version: $VERSION
Architecture: all
Maintainer: $MAINTAINER
Installed-Size: $SIZE_KB
Depends: python3 (>= 3.10), python3-gi, gir1.2-gtk-3.0
Recommends: adb, gvfs-backends, udisks2, libimage-exiftool-perl, ffmpeg, gphoto2, scrcpy, exfatprogs
Suggests: python3-cryptography
Section: utils
Priority: optional
Description: manage Android phones, cameras, GoPros and SD cards (GTK 3 app and CLI)
 Gadgetry handles apps, debloating, an APK library, settings profiles,
 backups, screenshots, screen recording, mirroring (scrcpy), logcat, files
 and reboot for an Android phone with USB debugging enabled (adb).
 .
 It also imports photos and videos from cameras (PTP/MTP through gvfs),
 GoPros (Open GoPro over USB or Wi-Fi) and SD cards into a dated library,
 verified and de-duplicated, sets camera clocks, manages GoPro settings, and
 mounts, checks, formats and images SD cards and USB drives (UDisks2).
 .
 An optional background service (gadgetry daemon, not enabled by default)
 runs per-device automations such as import, backup and eject when a device
 is plugged in, with a tray icon, or headless with a hook for a status LED.
 .
 Every change supports a dry run and is recorded in a per-device history.
 The system disk is never offered for formatting. The desktop app opens no
 network ports.
EOF

(cd "$ROOT" && find . -path ./DEBIAN -prune -o -type f -print | sed 's|^\./||' | LC_ALL=C sort | xargs md5sum) \
    > "$ROOT/DEBIAN/md5sums"
chmod 644 "$ROOT/DEBIAN/control" "$ROOT/DEBIAN/md5sums"
find "$ROOT" -type d -exec chmod 755 {} +
if [ -n "${SOURCE_DATE_EPOCH:-}" ]; then find "$ROOT" -exec touch -h -d "@$SOURCE_DATE_EPOCH" {} +; fi

mkdir -p "$OUT"
DEB="$OUT/gadgetry_${VERSION}_all.deb"
nice -n 10 dpkg-deb --root-owner-group -Zxz --build "$ROOT" "$DEB"
echo "built $DEB"
