# -*- mode: python ; coding: utf-8 -*-
# PyInstaller spec for Gadgetry: "onedir" build for Windows (MSYS2 UCRT64) and macOS (Homebrew).
# UNSIGNED and UNTESTED on those systems; see packaging/BUILDING.md and the Platforms table in README.md.
# On Windows and macOS the phone (adb) and GoPro (HTTP) parts are written to work, and imports from folders /
# mounted cards. Cameras and SD-card management depend on the native backends (storage_win/storage_mac,
# camera_win/camera_gphoto); where one isn't available the app says so on a plain status page.
# adb is NOT bundled (Google's platform-tools are under the Android SDK licence): users install platform-tools.
#
#   cd <repository root>          (the folder with README.md and the gadgetry/ package)
#   pyinstaller --noconfirm --clean packaging/pyinstaller/gadgetry.spec
#   -> dist/gadgetry/ (Windows: gadgetry.exe + gadgetry-cli.exe), dist/gadgetry.app (macOS)
#
# Onedir (not onefile) on purpose: faster start, and GTK/GLib stay separate replaceable shared libraries,
# which is what the LGPL asks for. UPX is off (it breaks GTK DLLs and triggers antivirus false positives).
#
# GTK bits are collected by PyInstaller's own gi hooks: GI typelibs, gdk-pixbuf loaders (+ loaders.cache),
# compiled GSettings schemas, the Adwaita GTK theme and icon theme. `hooksconfig` below limits them, and
# _slim_adwaita() drops the large parts of the Adwaita icon theme that a GTK 3 app of this kind never uses.
import re
import sys
from pathlib import Path

SPEC_DIR = Path(SPECPATH).resolve()          # noqa: F821  (SPECPATH is defined by PyInstaller)
REPO = SPEC_DIR.parent.parent                 # repository root (README.md, LICENSE, packaging/)
SRC = REPO / "gadgetry"                       # the package
ICONS = SPEC_DIR.parent / "icons"
APP_ID = "com.amolven.gadgetry"
VERSION = re.search(r'__version__\s*=\s*["\']([^"\']+)', (SRC / "__init__.py").read_text()).group(1)
IS_MAC = sys.platform == "darwin"
IS_WIN = sys.platform == "win32"

# ---- data files -----------------------------------------------------------------------------------------------
# PKG_DIR in the frozen app is <bundle>/gadgetry (common.PKG_DIR), so data files mirror the source layout.
# tests/, docs/ and packaging/ sit next to the package, not in it, so they are never picked up.
SKIP_DIRS = {"__pycache__"}


def _package_files():
    """Every file of the package tree except caches, dotfiles and *.pyc."""
    for p in sorted(SRC.rglob("*")):
        rel = p.relative_to(SRC)
        if not p.is_file() or SKIP_DIRS & set(rel.parts[:-1]) or any(x.startswith(".") for x in rel.parts):
            continue
        if p.suffix == ".pyc":
            continue
        yield p, rel


# Non-Python files (profiles/*.json, ui/*.css, ...) as data at the same relative place;
# profiles/my-*.json are personal and are not shipped.
datas = [(str(p), str(Path("gadgetry", *rel.parts[:-1]))) for p, rel in _package_files()
         if p.suffix != ".py" and not (rel.parts[0] == "profiles" and p.name.startswith("my-"))]
# Every module of the package, so lazily imported ones (cli -> ui.app, device modules) are never missed.
# This includes the per-OS backends (gadgetry.devices.storage_win/_mac, camera_win, camera_gphoto) that
# common.py imports by name at runtime, and gadgetry.android.wa_decrypt, so `cryptography` is collected when it
# is installed in the build environment (WhatsApp decryption; optional).
package_modules = sorted({".".join(("gadgetry", *rel.with_suffix("").parts)).removesuffix(".__init__")
                          for p, rel in _package_files() if p.suffix == ".py"} - {"gadgetry.__main__"})
# android/backup.py runs <PKG_DIR>/android/phone_backup.py as a script (sys.executable -u <path> ...), and
# phone_backup imports wa_decrypt from its own folder, so both also exist as plain files at that path
# (gadgetry_launch.py recognises that call and runs the file in-process).
datas += [(str(SRC / "android" / "phone_backup.py"), "gadgetry/android"),
          (str(SRC / "android" / "wa_decrypt.py"), "gadgetry/android")]
# App icon where GTK finds it: the gi runtime hook puts <bundle>/share on XDG_DATA_DIRS.
datas += [(str(ICONS / f"{APP_ID}.svg"), "share/icons/hicolor/scalable/apps"),
          (str(ICONS / f"{APP_ID}-symbolic.svg"), "share/icons/hicolor/symbolic/apps"),
          (str(ICONS / f"{APP_ID}.svg"), "share/icons")]  # also as an "unthemed" icon, in case hicolor has no index
# Raster fallback (ui/app.py app_icon_name() also searches <bundle>/share/icons), in case librsvg's SVG loader is missing.
# Icons are looked up by exact name, so the 256 px PNG is copied to <id>.png in PyInstaller's work folder first.
_png = ICONS / f"{APP_ID}-256.png"
if _png.exists():
    import shutil
    _work = Path(workpath)                    # noqa: F821  (defined by PyInstaller)
    _work.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(_png, _work / f"{APP_ID}.png")
    datas += [(str(_work / f"{APP_ID}.png"), "share/icons/hicolor/256x256/apps"),
              (str(_work / f"{APP_ID}.png"), "share/icons")]
# Licence texts shipped with the bundle (fill packaging/licenses/ before a release; see packaging/README.md).
LIC = SPEC_DIR.parent / "licenses"
if LIC.is_dir():
    datas += [(str(p), "licenses") for p in sorted(LIC.iterdir()) if p.is_file()]

hiddenimports = package_modules + [
    "gi.repository.Gtk", "gi.repository.Gdk", "gi.repository.GdkPixbuf", "gi.repository.Pango",
    "gi.repository.Gio", "gi.repository.GLib",
]

a = Analysis(                                  # noqa: F821
    [str(SPEC_DIR / "gadgetry_launch.py")],
    pathex=[str(REPO)],                        # makes `import gadgetry` resolvable
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={
        "gi": {
            "icons": ["Adwaita", "hicolor"],
            "themes": ["Adwaita"],
            "languages": ["en_US", "en_GB"],   # GTK's own translations; gadgetry itself is English-only
            "module-versions": {"Gtk": "3.0", "Gdk": "3.0"},
        },
    },
    runtime_hooks=[],
    excludes=["tkinter", "test", "unittest", "pydoc_data"],   # adb is never bundled
    noarchive=False,
)


def _slim_adwaita(toc):
    """Keep the Adwaita icon theme's index, symbolic and scalable icons and the small fixed sizes;
    drop cursors and the big bitmap sizes (often >50 MB that this app never shows)."""
    drop = re.compile(r"share[/\\]icons[/\\]Adwaita[/\\]("
                      r"cursors|"
                      r"(64x64|96x96|256x256|512x512)[/\\]|"
                      r"[0-9]+x[0-9]+[/\\](legacy|emblems|emotes|apps)[/\\]"
                      r")", re.I)
    return [entry for entry in toc if not drop.search(entry[0])]


a.datas = _slim_adwaita(a.datas)

pyz = PYZ(a.pure)                              # noqa: F821

icon = None
if IS_WIN and (ICONS / f"{APP_ID}.ico").exists():
    icon = str(ICONS / f"{APP_ID}.ico")
elif IS_MAC and (ICONS / f"{APP_ID}-256.png").exists():
    icon = str(ICONS / f"{APP_ID}-256.png")   # PyInstaller converts PNG -> .icns when Pillow is installed

common = dict(exclude_binaries=True, debug=False, bootloader_ignore_signals=False, strip=False, upx=False,
              icon=icon, codesign_identity=None, entitlements_file=None)   # no signing: unsigned by design

# Desktop app: no console window on Windows.
exe_gui = EXE(pyz, a.scripts, [], name="gadgetry", console=False, **common)      # noqa: F821
# Command-line twin with a console, so `gadgetry-cli devices`, `--help` etc. print to the terminal.
exe_cli = EXE(pyz, a.scripts, [], name="gadgetry-cli", console=True, **common)   # noqa: F821

coll = COLLECT(exe_gui, exe_cli, a.binaries, a.datas, strip=False, upx=False, name="gadgetry")  # noqa: F821

if IS_MAC:
    app = BUNDLE(                              # noqa: F821
        coll,
        name="gadgetry.app",
        icon=icon,
        bundle_identifier=APP_ID,
        version=VERSION,
        info_plist={
            "CFBundleName": "Gadgetry",
            "CFBundleDisplayName": "Gadgetry",
            "CFBundleShortVersionString": VERSION,
            "CFBundleVersion": VERSION,
            "NSHighResolutionCapable": True,
            "LSMinimumSystemVersion": "11.0",
            "NSHumanReadableCopyright": "Copyright 2026 amolven. GPL-3.0-or-later.",
        },
    )
