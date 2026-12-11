"""Entry point for the PyInstaller (Windows/macOS) build. Not used by the .deb or Flatpak.

* No arguments (double-click, Start menu, Finder) opens the desktop app.
* gadgetry's Backup page (gadgetry/android/backup.py) runs `sys.executable -u <PKG_DIR>/android/phone_backup.py
  ARGS`. In a frozen build sys.executable is this program, not python, so that call is recognised here and
  phone_backup.py (shipped as a data file at gadgetry/android/ in the bundle, next to wa_decrypt.py) is run
  in-process with the same arguments, the way `python -u phone_backup.py ARGS` would run it.
"""
import os
import runpy
import sys


def _run_phone_backup_if_requested() -> bool:
    a = sys.argv
    if len(a) >= 3 and a[1] == "-u" and a[2].replace("\\", "/").endswith("/phone_backup.py"):
        for stream in (sys.stdout, sys.stderr):
            if stream is not None:
                stream.reconfigure(line_buffering=True)     # what `python -u` would give
        script = os.path.abspath(a[2])
        sys.argv = [script, *a[3:]]
        sys.path.insert(0, os.path.dirname(script))         # like `python script.py`: `import wa_decrypt` works
        runpy.run_path(script, run_name="__main__")
        return True
    return False


def _extend_path() -> None:
    """Let `adb` / `scrcpy` be found where people actually put them for a frozen build:
    * next to gadgetry.exe (Windows: drop platform-tools' adb.exe + AdbWin*.dll into the install folder),
    * Homebrew on macOS: apps started from Finder get PATH=/usr/bin:/bin:/usr/sbin:/sbin only."""
    exe_dir = os.path.dirname(os.path.abspath(sys.executable))
    extra = [exe_dir, os.path.join(exe_dir, "platform-tools")]
    if sys.platform == "darwin":
        extra += ["/opt/homebrew/bin", "/usr/local/bin"]
    current = os.environ.get("PATH", "").split(os.pathsep)
    os.environ["PATH"] = os.pathsep.join([p for p in extra if os.path.isdir(p) and p not in current] + current)


def main() -> int:
    if getattr(sys, "frozen", False):
        if _run_phone_backup_if_requested():
            return 0
        _extend_path()
    if len(sys.argv) == 1:
        sys.argv.append("gui")
    from gadgetry.cli import main as cli_main
    return cli_main()


if __name__ == "__main__":
    sys.exit(main())
