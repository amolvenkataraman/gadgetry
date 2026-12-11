#!/bin/sh
# Wrap the PyInstaller build (dist/gadgetry.app) in a zip and a .dmg with Apple's own free tools (ditto, hdiutil).
# UNSIGNED and NOT NOTARISED (the project pays for no Apple Developer account); UNTESTED on a real Mac.
#
#   cd <repository root>
#   pyinstaller --noconfirm --clean packaging/pyinstaller/gadgetry.spec      # -> dist/gadgetry.app
#   sh packaging/macos/make-dmg.sh                                          # -> dist/gadgetry-<ver>-macos-<arch>.{zip,dmg}
#
# People who download either file must get past Gatekeeper once: right-click gadgetry.app > Open (macOS 14 and
# earlier), System Settings > Privacy & Security > Open Anyway (macOS 15+), or
#   xattr -dr com.apple.quarantine /Applications/gadgetry.app
# See packaging/BUILDING.md. adb is not inside: users install Google's platform-tools themselves.
set -eu
cd "$(dirname "$0")/../.."                       # the repository root (PyInstaller's dist/ is made here)
APP=dist/gadgetry.app
[ -d "$APP" ] || { echo "no $APP: run pyinstaller with packaging/pyinstaller/gadgetry.spec first" >&2; exit 1; }
VER=$(sed -n 's/^__version__ *= *"\(.*\)".*/\1/p' gadgetry/__init__.py)
ARCH=$(uname -m)                                   # arm64 or x86_64: the build only runs on the CPU it was made on
BASE="dist/gadgetry-$VER-macos-$ARCH"

# zip: ditto keeps the bundle's symlinks and extended attributes (plain `zip -r` breaks the frameworks' symlinks)
rm -f "$BASE.zip"
ditto -c -k --sequesterRsrc --keepParent "$APP" "$BASE.zip"

# dmg: the app plus a link to /Applications, compressed (UDZO)
STAGE=$(mktemp -d "${TMPDIR:-/tmp}/gadgetry-dmg.XXXXXX")
trap 'rm -rf "$STAGE"' EXIT
ditto "$APP" "$STAGE/gadgetry.app"
ln -s /Applications "$STAGE/Applications"
rm -f "$BASE.dmg"
hdiutil create -volname "Gadgetry $VER" -srcfolder "$STAGE" -fs HFS+ -format UDZO -ov "$BASE.dmg"

echo "made $BASE.zip and $BASE.dmg (unsigned)"
