"""Test harness: puts a fake `adb` first on PATH, answering from fixtures and logging every call.

Design invariant checked by the tests: gadgetry reads with `adb exec-out` and changes the phone only with
`adb shell` (via Device.change) or install / install-multiple / push / reboot / tcpip (via Device.change_adb).
So "did a dry run mutate anything?" is simply "did any such call happen?".
"""
from __future__ import annotations

import base64
import json
import os
import re
import shutil
import struct
import sys
import tempfile
import zlib
from pathlib import Path

HERE = Path(__file__).resolve().parent
FIX = HERE / "fixtures"
ROOT = HERE.parent                                        # the repository
PKG = ROOT / "gadgetry"                                   # the package
sys.path.insert(0, str(ROOT))                             # -> `import gadgetry`

MUTATING = ("shell", "install", "install-multiple", "push", "reboot", "tcpip", "uninstall", "root", "remount")
SCRATCH = os.environ.get("GADGETRY_TEST_TMP") or tempfile.gettempdir()


def tiny_png() -> bytes:
    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    raw = b"\x00\xff\x00\x00"                             # one red pixel
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def fx(name: str) -> str:
    return (FIX / name).read_text()


def default_rules() -> list:
    """[regex on key, response]; first match wins, so specific rules come first."""
    return [
        [r"^devices -l$", {"out": fx("devices.txt")}],
        [r"^get-state$", {"out": "device\n"}],
        [r"^version$", {"out": "Android Debug Bridge version 1.0.41\nVersion 28.0.2-debian\n"}],
        [r"^help$", {"err": " connect HOST[:PORT]\n disconnect [HOST[:PORT]]\n tcpip PORT\n"}],
        [r"^sh getprop$", {"out": fx("getprop.txt")}],
        # capability probe sections (caps.py); "props" comes from the getprop rule above
        [r"^caps:cmd$", {"out": "Currently running services:\n  activity\n  package\n  role\n  settings\n"}],
        [r"^caps:users$", {"out": "Users:\n\tUserInfo{0:Owner:c13} running\n"}],
        [r"^caps:current$", {"out": "0\n"}],
        [r"^caps:tools$", {"out": "pidof\nstat\nxargs\ndu\nfind\ntimeout\nsed\n"}],
        [r"^sh pm list packages -f -i -U -u --show-versioncode --user 0$", {"out": fx("pm_list_full.txt")}],
        [r"^sh pm list packages --user 0$", {"out": fx("pm_list_installed.txt")}],
        [r"^sh pm list packages -d --user 0$", {"out": fx("pm_list_disabled.txt")}],
        [r"^sh pm list packages -s -u --user 0$", {"out": fx("pm_list_system.txt")}],
        [r"^sh pm list packages -f --show-versioncode (--user 0 )?com\.whatsapp$",
         {"out": "package:/data/app/~~ab==/com.whatsapp-cd==/base.apk=com.whatsapp versionCode:231234\n"}],
        [r"^sh pm path (--user 0 )?com\.whatsapp$",
         {"out": "package:/data/app/~~ab==/com.whatsapp-cd==/base.apk\n"
                 "package:/data/app/~~ab==/com.whatsapp-cd==/split_config.arm64_v8a.apk\n"}],
        [r"^sh dumpsys battery$", {"out": fx("dumpsys_battery.txt")}],
        [r"^sh dumpsys diskstats$", {"out": fx("diskstats.txt")}],
        [r"^sh dumpsys thermalservice$", {"out": fx("thermal.txt")}],
        [r"^sh dumpsys package com\.whatsapp$", {"out": fx("dumpsys_package_whatsapp.txt")}],
        [r"^sh dumpsys deviceidle whitelist$", {"out": "system-excidle,com.android.phone,1001\n"
                                                       "user,com.whatsapp,10300\n"}],
        [r"^sh df -k /data$", {"out": fx("df.txt")}],
        [r"^sh cat /proc/uptime$", {"out": "93784.12 300000.00\n"}],
        [r"^sh cat /proc/meminfo$", {"out": "MemTotal:       11500000 kB\nMemAvailable:    4000000 kB\n"}],
        [r"^sh ip -f inet addr show wlan0$", {"out": "    inet 192.168.1.50/24 brd 192.168.1.255 scope global wlan0\n"}],
        [r"^sh wm size$", {"out": "Physical size: 1440x3088\n"}],
        [r"^sh wm density$", {"out": "Physical density: 480\n"}],
        [r"^sh settings list global$", {"out": fx("settings_global.txt")}],
        [r"^sh settings list system$", {"out": fx("settings_system.txt")}],
        [r"^sh settings list secure$", {"out": fx("settings_secure.txt")}],
        [r"^sh settings get secure default_input_method$",
         {"out": "com.samsung.android.honeyboard/.service.HoneyBoardService\n"}],
        [r"^sh settings get secure enabled_accessibility_services$", {"out": "com.example.a11y/.Svc\n"}],
        [r"^sh settings get secure enabled_notification_listeners$",
         {"out": "com.google.android.apps.messaging/.Listener:com.example.spy/.Spy\n"}],
        [r"^sh dumpsys device_policy$", {"out": "  Admin: ComponentInfo{com.example.mdm/.Admin}\n"
                                                "    admin=ComponentInfo{com.example.mdm/.Admin}\n"}],
        [r"^sh cmd package resolve-activity --brief (--user 0 )?-a android\.intent\.action\.MAIN -c android\.intent\.category\.HOME$",
         {"out": "priority=0 preferredOrder=0 match=0x108000 specificIndex=-1 isDefault=true\n"
                 "com.sec.android.app.launcher/com.android.launcher3.uioverrides.QuickstepLauncher\n"}],
        [r"^sh cmd role get-role-holders android\.app\.role\.SMS$", {"out": "com.google.android.apps.messaging\n"}],
        [r"^sh cmd role get-role-holders android\.app\.role\.DIALER$", {"out": "com.samsung.android.dialer\n"}],
        [r"^sh appops get --user 0 com\.whatsapp RUN_ANY_IN_BACKGROUND$", {"out": "RUN_ANY_IN_BACKGROUND: allow\n"}],
        [r"^sh appops get --user 0 com\.whatsapp$", {"out": "CAMERA: ignore; rejectTime=+1d\nRUN_ANY_IN_BACKGROUND: allow\n"}],
        [r"^exec-out screencap -p$|^sh screencap -p$", {"out_b64": base64.b64encode(tiny_png()).decode()}],
        [r"^sh pidof com\.whatsapp$", {"out": "2000\n"}],
        [r"^logcat ", {"out": fx("logcat.txt")}],
        [r"^sh find '?/sdcard/'? -mindepth 1", {"out": "directory|4096|1733300000|/sdcard/DCIM\n"
                                                     "regular file|1234|1733300001|/sdcard/notes.txt\n"}],
        [r"^sh du -sk /sdcard/notes\.txt", {"out": "4\t/sdcard/notes.txt\n"}],
        [r"^sh \[ -e ", {"out": ""}],
        # ---- mutations ----
        [r"^sh pm uninstall -k --user 0 (\S+)$", {"out": "Success\n"}],
        [r"^sh cmd package install-existing --user 0 com\.whatsapp$",
         {"out": "android.content.pm.PackageManager$NameNotFoundException: Package com.whatsapp doesn't exist\n",
          "rc": 255}],
        [r"^sh cmd package install-existing --user 0 (\S+)$", {"out": "Package installed for user: 0\n"}],
        [r"^sh pm disable-user --user 0 (\S+)$", {"out": "Package new state: disabled-user\n"}],
        [r"^sh pm enable --user 0 (\S+)$", {"out": "Package new state: enabled\n"}],
        [r"^sh pm (grant|revoke) --user 0 ", {"out": ""}],
        [r"^sh appops set ", {"out": ""}],
        [r"^sh dumpsys deviceidle whitelist [+-]", {"out": "Added: x\n"}],
        [r"^sh settings (put|delete) ", {"out": ""}],
        [r"^sh rm -rf ", {"out": ""}],
        [r"^sh pm trim-caches ", {"out": ""}],
        [r"^sh am (force-stop|kill-all)", {"out": ""}],
        [r"^install(-multiple)? -r --user 0 .*sig", {"out": "Performing Streamed Install\nadb: failed to install "
                                                            "sig.apk: Failure [INSTALL_FAILED_UPDATE_INCOMPATIBLE: "
                                                            "Package org.example.sig signatures do not match]\n",
                                                     "rc": 1}],
        [r"^install(-multiple)? -r --user 0 ", {"out": "Performing Streamed Install\nSuccess\n"}],
        [r"^push ", {"out": "1 file pushed.\n"}],
        [r"^reboot", {"out": ""}],
    ]


RELEASES = {23: "6.0", 28: "9", 30: "11", 33: "13", 34: "14", 35: "15", 36: "16", 37: "17"}
SKINS = {
    "samsung": {"ro.build.version.oneui": "60100"},
    "hyperos": {"ro.product.manufacturer": "Xiaomi", "ro.product.brand": "Redmi", "ro.product.model": "23090RA98G",
                "ro.product.marketname": "Redmi Note 13 Pro", "ro.miui.ui.version.name": "V816",
                "ro.mi.os.version.name": "OS2.0"},
    "oneplus": {"ro.product.manufacturer": "OnePlus", "ro.product.brand": "OnePlus", "ro.product.model": "CPH2581",
                "ro.build.version.oplusrom": "V15.0.0"},
    "vivo": {"ro.product.manufacturer": "vivo", "ro.product.brand": "vivo", "ro.vivo.os.version": "14.0",
             "ro.vivo.os.name": "Funtouch"},
    "stock": {"ro.product.manufacturer": "Google", "ro.product.brand": "google", "ro.product.model": "Pixel 8"},
    "tv": {"ro.product.manufacturer": "Google", "ro.product.brand": "google", "ro.product.model": "Chromecast",
           "ro.build.characteristics": "tv"},
}
MULTI_USERS = ("Users:\n\tUserInfo{0:Owner:c13} running\n\tUserInfo{95:DUAL_APP:20001010} running\n"
               "\tUserInfo{150:Secure Folder:10001030} running\n")
MULTI_ACCESS = ("95 package:com.whatsapp\n"
                "150 java.lang.SecurityException: Shell does not have permission to access user 150\n")


def props(**over) -> str:
    """The getprop fixture with keys replaced or added (None removes a key)."""
    txt = fx("getprop.txt")
    for k, v in over.items():
        line = f"[{k}]: [{v}]"
        rx = re.compile(rf"(?m)^\[{re.escape(k)}\]: \[.*\]$\n?")
        if rx.search(txt):
            txt = rx.sub("" if v is None else line + "\n", txt)
        elif v is not None:
            txt += line + "\n"
    return txt


def device_rules(sdk: int = 34, skin: str = "samsung", users: bool = False, cmd: bool | None = None,
                 tools: str | None = None, **prop) -> list:
    """Extra rules emulating another phone: SDK level, skin (getprop), several users incl. a locked Secure
    Folder (150), Android 6 (no `cmd`, no pidof)."""
    over = {"ro.build.version.sdk": str(sdk), "ro.build.version.release": RELEASES.get(sdk, str(sdk))}
    over.update({k: v for k, v in SKINS[skin].items() if v is not None})
    over.update(prop)
    rules = [[r"^sh getprop$", {"out": props(**over)}]]
    if cmd is None:
        cmd = sdk >= 24
    if not cmd:
        rules.append([r"^caps:cmd$", {"out": "/system/bin/sh: cmd: not found\n"}])
    if tools is not None or sdk < 24:
        rules.append([r"^caps:tools$", {"out": tools if tools is not None else "stat\nxargs\ndu\nfind\n"}])
    if users:
        rules += [[r"^caps:users$", {"out": MULTI_USERS}], [r"^caps:access$", {"out": MULTI_ACCESS}]]
    return rules


class FakeAdb:
    """with FakeAdb() as fa: ... ; fa.calls(), fa.mutating(), fa.shell_cmds()"""

    def __init__(self, extra_rules: list | None = None):
        self.extra = extra_rules or []

    def __enter__(self):
        Path(SCRATCH).mkdir(parents=True, exist_ok=True)
        self.dir = Path(tempfile.mkdtemp(prefix="pk-test-", dir=SCRATCH))
        bindir = self.dir / "bin"
        bindir.mkdir()
        adb = bindir / "adb"
        adb.write_text(f"#!/bin/sh\nexec {sys.executable} {HERE / 'fake_adb.py'} \"$@\"\n")
        adb.chmod(0o755)
        self.log = self.dir / "adb.log"
        self.log.touch()
        self.rules = self.dir / "rules.json"
        self.set_rules(self.extra)
        self.old_env = {k: os.environ.get(k) for k in ("PATH", "FAKE_ADB_LOG", "FAKE_ADB_RULES", "GADGETRY_HOME",
                                                       "GADGETRY_ADB", "PHONE_BACKUP_DEST")}
        os.environ["PATH"] = f"{bindir}{os.pathsep}{os.environ['PATH']}"
        os.environ["FAKE_ADB_LOG"] = str(self.log)
        os.environ["FAKE_ADB_RULES"] = str(self.rules)
        os.environ["GADGETRY_HOME"] = str(self.dir / "home")
        os.environ["PHONE_BACKUP_DEST"] = str(self.dir / "PhoneBackups")
        os.environ.pop("GADGETRY_ADB", None)
        from gadgetry.android import adbx, caps
        adbx.adb_caps.cache_clear()
        adbx._SERIALNO.clear()
        caps.clear()
        return self

    def set_rules(self, extra: list):
        self.rules.write_text(json.dumps(list(extra) + default_rules()))

    def __exit__(self, *exc):
        for k, v in self.old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.dir, ignore_errors=True)

    @property
    def home(self) -> Path:
        return self.dir / "home"

    def calls(self) -> list[list[str]]:
        return [json.loads(l) for l in self.log.read_text().splitlines() if l.strip()]

    def reset(self):
        self.log.write_text("")

    @staticmethod
    def _strip(c):
        return c[2:] if c[:1] == ["-s"] else c

    def mutating(self) -> list[list[str]]:
        return [self._strip(c) for c in self.calls() if self._strip(c)[:1] and self._strip(c)[0] in MUTATING]

    def shell_cmds(self) -> list[str]:
        """Mutating shell command strings, in order."""
        return [" ".join(c[1:]) for c in self.mutating() if c[0] == "shell"]
