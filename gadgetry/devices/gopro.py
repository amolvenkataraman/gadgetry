"""GoPro cameras over the official Open GoPro HTTP API: discovery (USB and Wi-Fi), camera info and state, date/time,
settings presets (snapshot / diff / push with undo, like settingsprof.py) and a MediaSource for imports.

Spec (MIT, by GoPro): https://gopro.github.io/OpenGoPro/ , HTTP API 2.0, machine-readable at
https://gopro.github.io/OpenGoPro/http/openapi.json . Comments cite it as "spec: <operationId>" or "spec: Setting_N".
Open GoPro needs HERO9 Black v01.70.00+, or HERO10 Black / HERO11 Black (and Mini) / HERO12 Black / HERO13 Black /
MAX 2 / LIT HERO / MISSION 1 (Pro) v01.10.00+ (spec: docs "Compatibility"). Some endpoints are newer than others:
/gopro/camera/info is HERO12+, set/get date-time HERO11+, wired USB control HERO10+. Older models still answer
state, media list, download, delete, keep-alive and settings, which is all an import needs.

Connections (spec: info "Setup"):
- USB: the camera is a USB network device (NCM; LIT HERO uses RNDIS) when Preferences > Connections > USB Connection
  is "GoPro Connect" (not MTP). It runs a DHCP server: the computer gets an address on 172.2X.1YZ.0/24 and the camera
  is 172.2X.1YZ.51:8080, where XYZ are the last three digits of the serial number. No authentication.
- Wi-Fi: join the camera's access point, then 10.5.5.9:8080. Turning the AP on needs BLE on current models.
Only one HTTP request runs at a time per call; nothing here starts threads. The caller schedules keep_alive()
(every KEEPALIVE_S seconds while connected; spec: OGP_KEEP_ALIVE).

Future work, BLE (not implemented): enabling the Wi-Fi AP, waking a sleeping camera, and pairing need Bluetooth LE.
With no extra dependencies this is doable over BlueZ's D-Bus API through Gio (PyGObject): org.bluez.Adapter1
SetDiscoveryFilter({"UUIDs": ["0000fea6-0000-1000-8000-00805f9b34fb"]}) + StartDiscovery to find cameras in
pairing mode; org.bluez.Device1 Pair()/Connect() (the camera needs to be in pairing mode once, Connections > Connect
Device > Quick App); then org.bluez.GattCharacteristic1 on the GoPro characteristics b5f9XXXX-aa8d-11e3-9046-0002a5d5c51b:
StartNotify on GP-0073 (Command Response), WriteValue 03:17:01:01 ("AP Control: on") to GP-0072 (Command), wait for
02:17:00, read the SSID/password from GP-0002/GP-0003, poll status 69 (AP Mode) until 1, then join the AP through
NetworkManager's D-Bus API (org.freedesktop.NetworkManager AddAndActivateConnection). A keep-alive over BLE is
setting 0x5B = 0x42 on GP-0074. Pairing needs a BlueZ agent for the bonding prompt; that is the fiddly part.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import http.client
import ipaddress
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from .. import sources
from ..common import BadInput, Ctx, device_dir, home, now_iso, read_json, safe_name, stamp, write_json
from ..undo import UndoLog

PORT = 8080
WIFI_ADDR = "10.5.5.9"                         # spec: info "Socket Address" (WiFi)
KEEPALIVE_S = 3.0                              # spec: OGP_KEEP_ALIVE "every 3.0 seconds"
USB_DRIVERS = ("cdc_ncm", "rndis_host", "cdc_ether")
_HOST_RE = re.compile(r"^172\.2(\d)\.1(\d\d)\.(\d{1,3})$")
_PART_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.\-]*$")
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A 3xx is an error, never followed: requests only ever go to the camera address the user picked."""

    def redirect_request(self, *a, **k):
        return None


# never send camera traffic via a proxy, nor anywhere a redirect points
_NOPROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())

# Endpoints that change nothing on the camera (keep-alive only resets its sleep timer). Everything else goes through
# GoPro._change(), which honours dry run; the tests assert a dry run only ever hits these.
READ_ONLY = ("/gopro/camera/info", "/gopro/camera/state", "/gopro/media/list", "/gopro/media/info",
             "/gopro/camera/keep_alive", "/gopro/version", "/gopro/camera/get_date_time", "/videos/DCIM/")

TROUBLESHOOT = [
    "Turn the camera on and connect it with a USB-C data cable straight to the computer (some cables only charge; "
    "hubs can get in the way).",
    "On the camera: Preferences > Connections > USB Connection must be GoPro Connect, not MTP. In MTP mode it shows "
    "up as a camera/storage device instead (that works for importing too, just without camera control).",
    "Update the camera: HERO9 Black needs firmware v01.70 or newer, HERO10 and later v01.10 or newer.",
    "<address>",
    "A firewall here rarely matters (this computer opens the connection), but a VPN or a rule blocking "
    "172.16.0.0/12 can. Proxy settings are ignored for the camera.",
    "Wi-Fi instead of USB: newer cameras only switch their Wi-Fi access point on via Bluetooth (the GoPro Quik app). "
    "Join the camera's network (GP…; the password is on the camera under Connections > Camera Info), then use "
    "address 10.5.5.9.",
    "HERO11 after a firmware update: if wired control stops working, reset connections on the camera and pair "
    "again (known issue in the official FAQ).",
]

# How to check the camera's USB network, per system. Windows 11 binds its in-box NCM driver (UsbNcm.sys) by itself
# (Windows 10 1903+ has it too, with known quirks); macOS supports CDC-NCM devices natively (Apple DTS:
# https://developer.apple.com/forums/thread/824727 ). Not tried with a real GoPro on either.
ADDRESS_HELP = {
    "linux": "The computer must get an address from the camera: in network settings a new wired connection (often "
             "named enx… or usb0) should be Connected with an address like 172.2x.1yz.5x. If it keeps connecting, "
             "set its IPv4 method to Automatic (DHCP) in NetworkManager.",
    "windows": "The computer must get an address from the camera: Settings > Network & internet > Advanced network "
               "settings should list a new Ethernet adapter (Device Manager: \"UsbNcm Host Device\"; Windows 11 has "
               "the driver built in, Windows 10 from version 1903) with an IPv4 address like 172.2x.1yz.5x "
               "(`ipconfig` shows it). If it says \"Unidentified network\" with a 169.254 address, unplug and "
               "replug. If the camera shows up under Other devices without a driver, install GoPro's webcam/network "
               "driver from gopro.com, or use Wi-Fi or MTP mode instead.",
    "mac": "The computer must get an address from the camera: System Settings > Network should list a new wired "
           "service (named after the camera, or USB 10/100/1000 LAN) as Connected, with an IP address like "
           "172.2x.1yz.5x and Configure IPv4 set to Using DHCP. macOS needs no driver for it.",
}


def _plat_key(platform: str | None = None) -> str:
    p = platform or sys.platform
    return "windows" if p.startswith("win") else "mac" if p == "darwin" else "linux"


def troubleshoot(platform: str | None = None) -> list[str]:
    return [ADDRESS_HELP[_plat_key(platform)] if t == "<address>" else t for t in _TROUBLESHOOT]


_TROUBLESHOOT = TROUBLESHOOT
TROUBLESHOOT = troubleshoot()

# ---- settings tables (titles of every documented setting; option labels for the common ones) ------------------
# spec: components.schemas.Setting_N .title / .x-enumDescriptions
NAMES = {2: "Video Resolution", 3: "Frames Per Second", 5: "Video Timelapse Rate", 30: "Photo Timelapse Rate",
         32: "Nightlapse Rate", 43: "Webcam Digital Lenses", 59: "Auto Power Down", 83: "GPS", 88: "LCD Brightness",
         91: "LED", 108: "Video Aspect Ratio", 121: "Video Lens", 122: "Photo Lens", 123: "Time Lapse Digital Lenses",
         125: "Photo Output", 128: "Media Format", 134: "Anti-Flicker", 135: "Hypersmooth",
         150: "Video Horizon Leveling", 151: "Photo Horizon Leveling", 156: "Video Duration",
         157: "Multi Shot Duration", 162: "Max Lens", 167: "HindSight", 168: "Scheduled Capture",
         171: "Photo Single Interval", 172: "Photo Interval Duration", 173: "Video Performance Mode",
         175: "Control Mode", 176: "Easy Mode Speed", 177: "Enable Night Photo", 178: "Wireless Band",
         179: "Star Trails Length", 180: "System Video Mode", 182: "Video Bit Rate", 183: "Bit Depth", 184: "Profiles",
         186: "Video Easy Mode", 187: "Lapse Mode", 189: "Max Lens Mod", 190: "Max Lens Mod Enable",
         191: "Easy Night Photo", 192: "Multi Shot Aspect Ratio", 193: "Framing", 194: "Camera Mode",
         196: "360 Photo Files Extension", 216: "Beep Volume", 219: "Setup Screen Saver", 223: "Setup Language",
         227: "Photo Mode", 232: "Video Framing", 233: "Multi Shot Framing", 234: "Frame Rate",
         236: "Automatic Wi-Fi Access Point", 237: "Auto Power On USB", 239: "General Sub Mode", 256: "Image Tuning",
         257: "Subject Tracking", 273: "Output"}
OPTIONS = {
    2: {1: "4K", 4: "2.7K", 6: "2.7K 4:3", 7: "1440", 9: "1080", 12: "720", 18: "4K 4:3", 21: "5.6K", 24: "5K",
        25: "5K 4:3", 26: "5.3K 8:7", 27: "5.3K 4:3", 28: "4K 8:7", 31: "8K", 35: "5.3K 21:9", 36: "4K 21:9",
        37: "4K 1:1", 38: "900", 39: "4K SPH", 40: "8K 4:3", 44: "1440 4:3", 100: "5.3K", 107: "5.3K 8:7 V2",
        108: "4K 8:7 V2", 109: "4K 9:16 V2", 110: "1080 9:16 V2", 111: "2.7K 4:3 V2", 112: "4K 4:3 V2",
        113: "5.3K 4:3 V2"},
    3: {0: "240", 1: "120", 2: "100", 3: "90", 5: "60", 6: "50", 8: "30", 9: "25", 10: "24", 13: "200", 15: "400",
        16: "360", 17: "300", 18: "480", 19: "960", 20: "800"},
    59: {0: "Never", 1: "1 min", 4: "5 min", 6: "15 min", 7: "30 min", 11: "8 s", 12: "30 s"},
    83: {0: "Off", 1: "On"},
    121: {0: "Wide", 2: "Narrow", 3: "SuperView", 4: "Linear", 7: "Max SuperView", 8: "Linear + Horizon Leveling",
          9: "HyperView", 10: "Linear + Horizon Lock", 11: "Max HyperView", 12: "Ultra SuperView", 13: "Ultra Wide",
          14: "Ultra Linear", 104: "Ultra HyperView"},
    135: {0: "Off", 1: "Low", 2: "High", 3: "Boost", 4: "Auto Boost", 100: "Standard"},
    91: {0: "Off", 2: "On", 3: "All on", 4: "All off", 5: "Front off only", 100: "Back only"},
    108: {0: "4:3", 1: "16:9", 3: "8:7", 4: "9:16", 5: "21:9", 6: "1:1"},
    122: {0: "Wide 12 MP", 10: "Linear 12 MP", 15: "Wide 9 MP", 19: "Narrow", 27: "Wide 23 MP", 28: "Linear 23 MP",
          31: "Wide 27 MP", 32: "Linear 27 MP", 37: "Linear 9 MP", 38: "Linear 13 MP", 39: "Wide 13 MP",
          40: "Ultra Wide 13 MP", 41: "Ultra Wide 12 MP", 44: "Ultra Linear 13 MP", 100: "Max SuperView", 101: "Wide",
          102: "Linear"},
    134: {0: "NTSC", 1: "PAL", 2: "60 Hz", 3: "50 Hz"},
    175: {0: "Easy", 1: "Pro"},
    178: {0: "2.4 GHz", 1: "5 GHz"},
    182: {0: "Standard", 1: "High", 2: "Max"},
    183: {0: "8-bit", 2: "10-bit"},
    216: {70: "Low", 85: "Medium", 100: "High"},
}
SET_ERRORS = {1: "not available right now (current mode or other settings)", 2: "not supported by this camera",  # 403Setting
              3: "option not available with the current settings", 4: "option not supported by this camera"}
UNSUPPORTED_ERRORS = (2, 4)

_H9_13 = ["HERO9 Black", "HERO10 Black", "HERO11 Black", "HERO11 Black Mini", "HERO12 Black", "HERO13 Black"]
# Each change lists only setting ids and options documented for every model in "models" (spec: Setting_N
# x-option-metadata). Order matters: resolution before frame rate, the camera checks combinations as it goes.
PRESETS = [
    {"id": "4k60-wide", "label": "4K 60 fps, Wide", "desc": "Everyday action video.",
     "models": _H9_13,                                         # Setting_2 opt 1, Setting_3 opt 5, Setting_121 opt 0
     "changes": [{"setting": 2, "option": 1}, {"setting": 3, "option": 5}, {"setting": 121, "option": 0}]},
    {"id": "5k3-30", "label": "5.3K 30 fps", "desc": "Highest-detail 16:9 video.",
     "models": _H9_13[1:],                                     # Setting_2 opt 100 (5.3K): HERO10+; Setting_3 opt 8
     "changes": [{"setting": 2, "option": 100}, {"setting": 3, "option": 8}]},
    {"id": "1080p120", "label": "1080p 120 fps (slow motion)", "desc": "4x slow motion at 30 fps playback.",
     "models": _H9_13,                                         # Setting_2 opt 9, Setting_3 opt 1
     "changes": [{"setting": 2, "option": 9}, {"setting": 3, "option": 1}]},
    {"id": "no-auto-off", "label": "Auto power-down: never", "desc": "For long sessions on external power.",
     "models": _H9_13 + ["MAX 2", "LIT HERO", "Mission 1", "Mission 1 Pro"],     # Setting_59 opt 0
     "changes": [{"setting": 59, "option": 0}]},
    {"id": "auto-off-5", "label": "Auto power-down: 5 min", "desc": "Back to a battery-saving timeout.",
     "models": _H9_13 + ["MAX 2", "LIT HERO", "Mission 1", "Mission 1 Pro"],     # Setting_59 opt 4
     "changes": [{"setting": 59, "option": 4}]},
]


# ---- manual settings: one picker per setting, listing only the options documented for the camera's model ----
# spec: components.schemas.Setting_N ."x-option-metadata" (option -> models), Open GoPro HTTP 2.0. Codes below:
_MODEL_CODES = {"9": "HERO9 Black", "10": "HERO10 Black", "11": "HERO11 Black", "11m": "HERO11 Black Mini",
                "12": "HERO12 Black", "13": "HERO13 Black", "max2": "MAX 2", "lit": "LIT HERO", "m1": "Mission 1",
                "m1p": "Mission 1 Pro"}
_CODE_OF = {re.sub(r"[^A-Z0-9]", "", v.upper()): k for k, v in _MODEL_CODES.items()}
MODEL_OPTIONS = {
    2: {1: "lit m1 m1p max2 13 12 11m 11 10 9", 4: "13 12 11m 11 10 9", 6: "11m 11 10 9", 7: "lit 9",
        9: "lit m1 m1p max2 13 12 11m 11 10 9", 12: "13", 18: "12 11m 11 10 9", 21: "max2", 24: "9", 25: "10",
        26: "11m 11", 27: "11m 11", 28: "11m 11", 31: "m1 m1p max2", 35: "13", 36: "13", 37: "13", 38: "13",
        39: "max2", 40: "m1p", 44: "m1 m1p", 100: "13 12 11m 11 10", 107: "13 12", 108: "13 12",
        109: "m1 m1p max2 13 12", 110: "m1 m1p max2 13 12", 111: "13 12", 112: "lit m1 m1p max2 13", 113: "13"},
    3: {0: "m1 m1p 13 12 11m 11 10 9", 1: "lit m1 m1p 13 12 11m 11 10 9", 2: "lit m1 m1p max2 13 12 11m 11 10 9",
        3: "max2", 5: "lit m1 m1p max2 13 12 11m 11 10 9", 6: "lit m1 m1p max2 13 12 11m 11 10 9",
        8: "lit m1 m1p max2 13 12 11m 11 10 9", 9: "lit m1 m1p max2 13 12 11m 11 10 9",
        10: "m1 m1p max2 13 12 11m 11 10 9", 13: "m1 m1p 13 12 11m 11 10 9", 15: "m1p 13", 16: "13", 17: "13",
        18: "m1p", 19: "m1p", 20: "m1p"},
    121: {0: "lit m1 m1p max2 13 12 11m 11 10 9", 2: "13 10 9", 3: "lit m1 m1p 13 12 11m 11 10 9",
          4: "m1 m1p max2 13 12 11m 11 10 9", 7: "max2 12 11m 11 10 9", 8: "13 12 11m 11 10 9", 9: "13 12 11m 11",
          10: "m1 m1p 13 12 11m 11", 11: "max2 12", 12: "13", 13: "max2 13", 14: "13", 104: "13"},
    108: {0: "lit m1 m1p max2 13 12", 1: "lit m1 m1p max2 13 12", 3: "13 12", 4: "m1 m1p max2 13 12", 5: "13", 6: "13"},
    135: {0: "m1 m1p max2 13 12 11m 11 10 9", 1: "m1 m1p max2 13 12 11m 11 9", 2: "10 9", 3: "11m 11 10 9",
          4: "m1 m1p max2 13 12 11m 11", 100: "10"},
    182: {0: "m1 m1p max2 13 12", 1: "m1 m1p max2 13 12", 2: "m1 m1p max2"},
    183: {0: "m1 m1p max2 13 12", 2: "m1 m1p max2 13 12"},
    122: {0: "13", 10: "13", 15: "max2", 19: "10 9", 27: "13", 28: "13", 31: "13", 32: "13", 37: "max2", 38: "13",
          39: "13", 40: "13", 41: "max2 13", 44: "13", 100: "12 11 10 9", 101: "m1 m1p 12 11 10 9",
          102: "m1 m1p 12 11 10 9"},
    175: {0: "13 12 11", 1: "13 12 11"},
    134: {0: "m1 m1p max2 13", 1: "m1 m1p max2 13", 2: "lit 12 11m 11 10 9", 3: "lit 12 11m 11 10 9"},
    59: {0: "lit m1 m1p max2 13 12 11m 11 10 9", 1: "lit m1 m1p max2 13 12 11m 11", 4: "lit m1 m1p max2 13 12 11m 11 10 9",
         6: "lit m1 m1p max2 13 12 11 10 9", 7: "lit m1 m1p max2 13 12 11 10 9", 11: "11m", 12: "11m"},
    83: {0: "m1 m1p max2 13 11 10 9", 1: "m1 m1p max2 13 11 10 9"},
    91: {0: "lit 11m", 2: "lit 11m", 3: "m1 m1p max2 13 12 11 10 9", 4: "max2 12 11 10 9", 5: "max2 12 11 10 9",
         100: "m1 m1p 13"},
    178: {0: "lit m1 m1p max2 13 12 11m 11", 1: "lit m1 m1p max2 13 12 11m 11"},
    216: {70: "m1 m1p max2 13", 85: "m1 m1p max2 13", 100: "m1 m1p max2 13"},
}
# The pickers, grouped as on the Settings page. Order within a group is the order shown.
MANUAL = [("Video", [2, 3, 121, 108, 135, 182, 183]), ("Photo", [122]), ("Camera", [175, 134, 59, 83, 91, 178, 216])]
# The order changes are sent in: the camera checks each one against what is already set, so resolution goes before
# frame rate, and both before the lens and stabilisation that depend on them.
APPLY_ORDER = [2, 3, 121, 108, 135, 182, 183, 122, 134, 59, 83, 91, 178, 216]
MANUAL_NAMES = {108: "Aspect Ratio", 135: "HyperSmooth", 183: "Bit Depth", 175: "Controls", 178: "Wi-Fi Band"}


class GoProError(BadInput):
    def __init__(self, msg: str, status: int = 0, body: dict | None = None):
        super().__init__(msg)
        self.status, self.body = status, body or {}


def _norm_model(m: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", (m or "").upper()).removeprefix("GOPRO")


def model_in(model: str, models: list[str] | None) -> bool | None:
    """True/False if `model` is (not) in the list; None if the camera's model is unknown (HERO11 and older don't
    report it over HTTP)."""
    if not models or not model:
        return None
    return _norm_model(model) in {_norm_model(m) for m in models}


def option_label(sid: int, opt) -> str:
    if opt is None:
        return "-"
    return OPTIONS.get(int(sid), {}).get(_int(opt), str(opt))


def model_known(model: str) -> bool:
    """True if the per-model option table covers this model (HERO11 and older don't report it over HTTP)."""
    return _norm_model(model) in _CODE_OF


def options_for(sid: int, model: str = "") -> list[int]:
    """Options of setting `sid` that the spec documents for `model`, in the spec's order. Unknown model: every
    documented option (the camera refuses the ones it lacks). [] if the setting isn't documented for the model."""
    table = MODEL_OPTIONS.get(_int(sid), {})
    if not model_known(model):
        return list(table)
    code = _CODE_OF[_norm_model(model)]
    return [o for o, ms in table.items() if code in ms.split()]


def models_for(sid: int, opt: int) -> list[str]:
    """Model names the spec documents option `opt` of setting `sid` for ([] if not in the table)."""
    return [_MODEL_CODES[c] for c in MODEL_OPTIONS.get(_int(sid), {}).get(_int(opt), "").split()]


def manual_settings(current: dict, model: str = "") -> list[dict]:
    """The pickers for a camera: [{group, setting, name, current, current_label, options: [(opt, label)]}] for every
    MANUAL setting that the camera has (it is in its state) and its model documents. The current option is always
    listed, even if the table doesn't know it, so the picker shows what the camera really has."""
    cur = {int(k): _int(v) for k, v in current.items() if _int(k) is not None}
    out = []
    for group, sids in MANUAL:
        for sid in sids:
            opts = options_for(sid, model)
            if sid not in cur or not opts:
                continue
            have = cur[sid]
            if have is not None and have not in opts:
                opts = opts + [have]
            if sid == 3:                                            # frame rates: fastest first, not by option id
                opts = sorted(opts, key=lambda o: -(_float(OPTIONS[3].get(o)) or 0))
            out.append({"group": group, "setting": sid, "name": MANUAL_NAMES.get(sid, NAMES.get(sid, f"Setting {sid}")),
                        "current": have, "current_label": option_label(sid, have),
                        "options": [(o, option_label(sid, o)) for o in opts]})
    return out


def manual_changes(staged: dict) -> list[dict]:
    """{setting: option} picked by hand -> [{setting, option, models}] in the order the camera should get them
    (APPLY_ORDER). Controls (175) goes first when switching to Pro, since Pro unlocks the other settings, and last
    when switching to Easy."""
    pend = {int(k): int(v) for k, v in staged.items()}
    rank = {sid: i for i, sid in enumerate(APPLY_ORDER)}
    order = sorted((k for k in pend if k != 175), key=lambda k: (rank.get(k, len(rank)), k))
    if 175 in pend:
        order = [175] + order if pend[175] == 1 else order + [175]
    return [{"setting": k, "option": pend[k], "models": models_for(k, pend[k]) or None} for k in order]


def _float(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _int(v, default=None):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


# ---- discovery ---------------------------------------------------------------------------------------------
def ip_from_serial(serial: str) -> str:
    """spec: info "Socket Address" (USB): C0000123456789 -> 172.27.189.51."""
    d = re.sub(r"\D", "", serial or "")[-3:]
    if len(d) != 3:
        raise BadInput(f"need a serial number ending in three digits, got {serial!r}")
    return f"172.2{d[0]}.1{d[1:]}.51"


def camera_ip_for_host(addr: str) -> str | None:
    """The computer's address on a camera's USB network (172.2X.1YZ.N) -> the camera's (172.2X.1YZ.51)."""
    m = _HOST_RE.match(addr or "")
    return f"172.2{m[1]}.1{m[2]}.51" if m else None


def parse_ip_json(text: str) -> list[dict]:
    """`ip -j addr` output -> [{ifname, state, addrs: [(ip, prefix)], driver}]."""
    try:
        data = json.loads(text or "[]")
    except ValueError:
        return []
    out = []
    for it in data if isinstance(data, list) else []:
        addrs = [(a.get("local", ""), int(a.get("prefixlen", 0))) for a in it.get("addr_info", [])
                 if a.get("family") == "inet" and a.get("local")]
        out.append({"ifname": it.get("ifname", ""), "state": it.get("operstate", ""), "addrs": addrs,
                    "driver": it.get("driver", "")})
    return out


def _driver(ifname: str, sysfs: str = "/sys/class/net") -> str:
    try:
        return os.path.basename(os.readlink(os.path.join(sysfs, ifname, "device", "driver")))
    except OSError:
        return ""


def _ioctl_addr(ifname: str) -> str:
    import fcntl
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            raw = fcntl.ioctl(s.fileno(), 0x8915, struct.pack("256s", ifname[:15].encode()))   # SIOCGIFADDR
        except OSError:
            return ""
    return socket.inet_ntoa(raw[20:24])


def _mask_prefix(mask: str) -> int:
    """'255.255.255.0' or '0xffffff00' -> 24 (24 if it can't be read)."""
    try:
        n = int(mask, 16) if mask.lower().startswith("0x") else int(ipaddress.IPv4Address(mask))
    except ValueError:
        return 24
    return bin(n & 0xFFFFFFFF).count("1")


# A USB network adapter as Windows names it -> the Linux driver name the rest of this module uses. Windows 11 ships
# the UsbNcm.sys class driver ("UsbNcm Host Device" under Network adapters; Microsoft's Factory OS docs say Windows
# 10 1903+ has it too: https://learn.microsoft.com/windows-hardware/manufacture/desktop/factoryos/connect-using-usb-ncm
# and https://learn.microsoft.com/windows-hardware/drivers/usbcon/supported-usb-classes ). An in-box RNDIS driver
# ("Remote NDIS Compatible Device") covers the LIT HERO.
_WIN_DRIVERS = ((re.compile(r"usb\s*ncm|\bncm\b", re.I), "cdc_ncm"),
                (re.compile(r"remote ndis|\brndis\b", re.I), "rndis_host"),
                (re.compile(r"cdc ?ecm|usb ethernet/rndis gadget", re.I), "cdc_ether"))


def _win_driver(desc: str) -> str:
    return next((drv for rx, drv in _WIN_DRIVERS if rx.search(desc or "")), "")


_IPV4 = r"(\d{1,3}(?:\.\d{1,3}){3})"


def parse_ipconfig(text: str) -> list[dict]:
    """`ipconfig /all` (Windows) -> [{ifname, state, addrs, driver}]. ipconfig is translated, so only what every
    language keeps is relied on: a block starts with an unindented line ending in ':' ("Ethernet adapter Ethernet 3:",
    "Ethernet-Adapter Ethernet 3:"), the address line contains "IPv4", the mask is the next dotted quad starting with
    255, and the adapter description names the driver (UsbNcm, Remote NDIS)."""
    out, cur = [], None
    for raw in (text or "").splitlines():
        line = raw.rstrip()
        if not line.strip():
            continue
        if not raw[:1].isspace() and line.endswith(":"):
            head = line[:-1].strip()
            m = re.match(r"^.*?(?:adapter|Adapter|-Adapter)\s+(.+)$", head)
            cur = {"ifname": m[1] if m else head, "state": "up", "addrs": [], "driver": "", "_mask": False}
            out.append(cur)
            continue
        if cur is None:
            continue
        key, _, val = line.strip().partition(":")
        key, val = key.strip(" ."), val.strip()
        if "IPv4" in key:
            m = re.search(_IPV4, val)
            if m and not m[1].startswith("169.254."):          # self-assigned: the camera's DHCP didn't answer
                cur["addrs"].append((m[1], 24))
                cur["_mask"] = True
        elif cur["_mask"] and re.fullmatch(r"255\.\d{1,3}\.\d{1,3}\.\d{1,3}", val):
            cur["addrs"][-1] = (cur["addrs"][-1][0], _mask_prefix(val))
            cur["_mask"] = False
        elif not cur["driver"] and _win_driver(val):
            cur["driver"] = _win_driver(val)
        if re.search(r"disconnected|getrennt|déconnecté|desconectado|scollegato|切断", val, re.I) and not cur["addrs"]:
            cur["state"] = "down"
    for it in out:
        it.pop("_mask", None)
    return [it for it in out if it["addrs"] or it["driver"]]


def parse_netip_json(addrs_json: str, adapters_json: str = "") -> list[dict]:
    """PowerShell `Get-NetIPAddress -AddressFamily IPv4 | ConvertTo-Json` (+ `Get-NetAdapter | ConvertTo-Json` for
    the descriptions) -> [{ifname, state, addrs, driver}]. Language-independent; used when ipconfig gave nothing."""
    def load(t):
        try:
            d = json.loads(t or "[]")
        except ValueError:
            return []
        return d if isinstance(d, list) else [d] if isinstance(d, dict) else []
    desc = {a.get("Name") or a.get("InterfaceAlias", ""): a for a in load(adapters_json)}
    by: dict[str, dict] = {}
    for a in load(addrs_json):
        name = a.get("InterfaceAlias") or ""
        ip = a.get("IPAddress") or ""
        if not name or not re.fullmatch(_IPV4, ip) or ip.startswith(("127.", "169.254.")):
            continue
        ad = desc.get(name, {})
        status = str(ad.get("Status", "Up"))
        it = by.setdefault(name, {"ifname": name, "state": "up" if status in ("Up", "1") else status.lower(),
                                  "addrs": [], "driver": _win_driver(ad.get("InterfaceDescription", ""))})
        it["addrs"].append((ip, _int(a.get("PrefixLength"), 24)))
    return list(by.values())


def parse_ifconfig(text: str) -> list[dict]:
    """`ifconfig` (macOS, BSD) -> [{ifname, state, addrs, driver}]. macOS has its own NCM driver and names the
    camera's network enN like any other wired port, so the driver can't be told; detection goes by address."""
    out, cur = [], None
    for line in (text or "").splitlines():
        m = re.match(r"^([A-Za-z][\w.\-]*\d*):\s+flags=\w+<([^>]*)>", line)
        if m:
            flags = m[2].split(",")
            cur = {"ifname": m[1], "state": "up" if "UP" in flags and "RUNNING" in flags else "down", "addrs": [],
                   "driver": ""}
            out.append(cur)
            continue
        if cur is None:
            continue
        m = re.match(r"^\s+inet " + _IPV4 + r"(?:\s+-->\s+\S+)?\s+netmask\s+(\S+)", line)
        if m and not m[1].startswith("169.254."):
            cur["addrs"].append((m[1], _mask_prefix(m[2])))
        elif re.match(r"^\s+status:\s+inactive", line):
            cur["state"] = "down"
    return [it for it in out if not it["ifname"].startswith("lo")]


def _run_text(args: list[str], timeout: float = 8) -> str:
    """A host command's stdout as text ('' on any failure). Windows tools print in the console's OEM code page."""
    from ..common import NO_WINDOW
    try:
        p = subprocess.run(args, capture_output=True, timeout=timeout, **NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return ""
    for enc in (("oem", "utf-8") if os.name == "nt" else ("utf-8",)):
        try:
            return p.stdout.decode(enc, errors="replace")
        except LookupError:
            continue
    return p.stdout.decode("latin-1")


_PS_ADDRS = ("Get-NetIPAddress -AddressFamily IPv4 | Select-Object InterfaceAlias,IPAddress,PrefixLength | "
             "ConvertTo-Json -Compress")
_PS_ADAPTERS = "Get-NetAdapter | Select-Object Name,InterfaceDescription,Status | ConvertTo-Json -Compress"


def interfaces(sysfs: str = "/sys/class/net") -> list[dict]:
    """This computer's network interfaces (list_interfaces; tests replace this function, never that one)."""
    return list_interfaces(sysfs)


def list_interfaces(sysfs: str = "/sys/class/net", platform: str | None = None, run=None) -> list[dict]:
    """Local network interfaces with IPv4 addresses and (where it can be told) the driver.
    Linux: `ip -j addr` when available, else sysfs + SIOCGIFADDR (first address only, prefix assumed /24).
    Windows: `ipconfig /all`, else PowerShell Get-NetIPAddress. macOS: `ifconfig`. `run` (args -> text) is for
    tests."""
    plat = platform or sys.platform
    if plat.startswith("win"):
        run = run or _run_text
        out = parse_ipconfig(run(["ipconfig", "/all"]))
        if not out:
            ps = ["powershell", "-NoProfile", "-NonInteractive", "-Command"]
            out = parse_netip_json(run(ps + [_PS_ADDRS]), run(ps + [_PS_ADAPTERS]))
        return out
    if plat == "darwin" or "bsd" in plat:
        run = run or _run_text
        return parse_ifconfig(run(["/sbin/ifconfig" if os.path.exists("/sbin/ifconfig") else "ifconfig"]))
    out: list[dict] = []
    if shutil.which("ip"):
        try:
            out = parse_ip_json(subprocess.run(["ip", "-j", "addr"], capture_output=True, text=True,
                                               timeout=5).stdout)
        except (OSError, subprocess.SubprocessError):
            out = []
    if not out and os.path.isdir(sysfs):
        for name in sorted(os.listdir(sysfs)):
            a = _ioctl_addr(name)
            state = (Path(sysfs, name, "operstate").read_text().strip() if Path(sysfs, name, "operstate").exists()
                     else "")
            out.append({"ifname": name, "state": state, "addrs": [(a, 24)] if a else [], "driver": ""})
    for it in out:
        it["driver"] = it.get("driver") or _driver(it["ifname"], sysfs)
    return out


def possible(ifaces: list[dict]) -> bool:
    """Could a GoPro be on one of these interfaces? (a USB network adapter of the camera's kind, or an address on
    a camera network). Cheap, no network traffic."""
    return any(i.get("driver") in USB_DRIVERS for i in ifaces) or bool(candidates(ifaces))


def candidates(ifaces: list[dict]) -> list[dict]:
    """Addresses worth probing: a camera per 172.2X.1YZ.* host address (USB), 10.5.5.9 if we're on a camera's AP."""
    out, seen = [], set()
    for it in ifaces:
        for ip, prefix in it["addrs"]:
            cam = camera_ip_for_host(ip)
            via = "usb"
            if not cam:
                try:
                    on_ap = ipaddress.ip_address(ip) in ipaddress.ip_network(f"{WIFI_ADDR}/24", strict=False)
                except ValueError:
                    on_ap = False
                cam, via = (WIFI_ADDR, "wifi") if on_ap else (None, "")
            if cam and cam not in seen and cam != ip:
                seen.add(cam)
                out.append({"address": cam, "via": via, "ifname": it["ifname"], "host": ip})
    return out


def probe(address: str, timeout: float = 1.5) -> dict:
    """One quick look at an address: {address, ok, model, serial, firmware, error}."""
    cam = GoPro(address, timeout=timeout, retries=0)
    try:
        inf = cam.info()
        return {"address": address, "ok": True, **{k: inf[k] for k in ("model", "serial", "firmware", "ap_ssid")}}
    except GoProError as e:
        return {"address": address, "ok": False, "model": "", "serial": "", "firmware": "", "ap_ssid": "",
                "error": str(e)}


def discover(manual: list[str] | tuple = (), ifaces: list[dict] | None = None, timeout: float = 1.5,
             probe_fn=probe) -> dict:
    """Find GoPros: USB networks and the Wi-Fi AP from local interfaces, plus any manual addresses.
    -> {"cameras": [probe dict + via/ifname], "hints": [plain-language next steps when nothing answered]}"""
    ifaces = interfaces() if ifaces is None else ifaces
    cands = candidates(ifaces) + [{"address": a.strip(), "via": "manual", "ifname": "", "host": ""}
                                  for a in manual if a and a.strip()]
    found = [{**c, **probe_fn(c["address"], timeout)} for c in cands]
    return {"cameras": found, "hints": hints(ifaces, found)}


def hints(ifaces: list[dict], found: list[dict]) -> list[str]:
    if any(f.get("ok") for f in found):
        return []
    out = []
    usb = [i for i in ifaces if i.get("driver") in USB_DRIVERS]
    for i in usb:
        if not i["addrs"]:
            out.append(f"A USB network device ({i['ifname']}, {i['driver']}) is present but has no address: the "
                       "camera's DHCP hasn't answered yet" + (", or NetworkManager isn't managing it. Wait a few "
                       "seconds, or set that wired connection's IPv4 method to Automatic (DHCP)."
                       if _plat_key() == "linux" else ". Wait a few seconds, or unplug and replug the camera; its "
                       "IPv4 setting must be automatic (DHCP)."))
    for f in found:
        if f.get("error"):
            out.append(f"{f['address']} ({f.get('via')}): {f['error']}")
    if not usb and not found:
        out.append("No camera network found. A GoPro in GoPro Connect mode appears as a new wired network device.")
    return out + TROUBLESHOOT


def base_url(address: str) -> str:
    a = (address or "").strip().rstrip("/")
    if not a:
        raise BadInput("no camera address")
    if "://" not in a:
        a = "http://" + a
    try:
        u = urllib.parse.urlsplit(a)
        port = u.port                                   # ValueError for "host:abc" or a port over 65535
    except ValueError:
        raise BadInput(f"invalid camera address: {address!r}") from None
    if u.scheme not in ("http", "https") or not u.hostname or u.path not in ("", "/"):
        raise BadInput(f"invalid camera address: {address!r}")
    return f"{u.scheme}://{u.hostname}:{port or PORT}"


# ---- the client --------------------------------------------------------------------------------------------
class GoPro:
    """One camera. Reads run immediately (with retries); changes go through _change(), which honours ctx.dry_run."""

    def __init__(self, address: str = WIFI_ADDR, ctx: Ctx | None = None, timeout: float = 5.0, retries: int = 2):
        self.base = base_url(address)
        self.host = urllib.parse.urlsplit(self.base).hostname
        self.via = "wifi" if self.host == WIFI_ADDR else "usb" if _HOST_RE.match(self.host) else "other"
        self.ctx = ctx or Ctx(log=lambda m: None)
        self.timeout, self.retries = timeout, retries
        self._last = 0.0
        self._info: dict | None = None

    # -- transport
    def _open(self, path: str, headers: dict | None = None, timeout: float | None = None, retries: int | None = None):
        url = self.base + path
        tries = (self.retries if retries is None else retries) + 1
        err = None
        for n in range(tries):
            try:
                r = _NOPROXY.open(urllib.request.Request(url, headers=headers or {}), timeout=timeout or self.timeout)
                self._last = time.monotonic()
                return r
            except urllib.error.HTTPError as e:
                self._last = time.monotonic()
                try:
                    body = json.loads(e.read() or b"{}")
                except ValueError:
                    body = {}
                raise GoProError(f"camera refused {path.split('?')[0]} (HTTP {e.code})", e.code,
                                 body if isinstance(body, dict) else {}) from None
            except (urllib.error.URLError, OSError, http.client.HTTPException) as e:
                err = getattr(e, "reason", e)
                if n + 1 < tries:
                    time.sleep(0.3 * (n + 1))
        raise GoProError(f"no answer from the camera at {self.host} ({err}). Is it on, and connected?")

    def get_json(self, path: str, **kw) -> dict:
        with self._open(path, **kw) as r:
            raw = r.read()
        try:
            v = json.loads(raw or b"{}")
        except ValueError:
            raise GoProError(f"unexpected answer from {path.split('?')[0]}: {raw[:80]!r}")
        return v if isinstance(v, dict) else {"value": v}

    def _change(self, path: str, retries: int = 0) -> dict | None:
        """The only way this module changes the camera. Dry run: log the request, send nothing, return None."""
        if self.ctx.dry_run:
            self.ctx.log(f"  [dry-run] GET {self.base}{path}")
            return None
        return self.get_json(path, retries=retries)

    # -- queries
    def info(self, refresh: bool = False) -> dict:
        """{model, model_number, firmware, serial, ap_ssid, ap_mac}. spec: OGP_CAMERA_INFO (HERO12+). Older cameras:
        model/serial stay empty and the AP SSID comes from status 30 (spec: State.status.30)."""
        if self._info and not refresh:
            return self._info
        try:
            j = self.get_json("/gopro/camera/info")
            inf = {"model": j.get("model_name", ""), "model_number": str(j.get("model_number", "")),
                   "firmware": j.get("firmware_version", ""), "serial": j.get("serial_number", ""),
                   "ap_ssid": j.get("ap_ssid", ""), "ap_mac": j.get("ap_mac_addr", "")}
        except GoProError as e:
            if e.status not in (404, 501):
                raise
            st = self.raw_state().get("status", {})
            inf = {"model": "", "model_number": "", "firmware": "", "serial": "",
                   "ap_ssid": str(st.get("30", "") or ""), "ap_mac": ""}
        self._info = inf
        return inf

    def version(self) -> str:
        """Open GoPro API version, e.g. "2.0" (spec: GPCAMERA_OPENGOPRO_VERSION)."""
        try:
            return str(self.get_json("/gopro/version").get("version", ""))
        except GoProError:
            return ""

    def raw_state(self) -> dict:
        return self.get_json("/gopro/camera/state")                  # spec: OGP_GET_STATE

    def state(self) -> dict:
        return {**decode_state(self.raw_state()), **{k: v for k, v in self.info().items() if k != "ap_mac"}}

    def settings(self) -> dict[int, int]:
        return {int(k): v for k, v in self.raw_state().get("settings", {}).items() if _int(k) is not None}

    def setting(self, sid: int) -> int | None:
        """Current option of one setting (spec: GPCAMERA_CHANGE_SETTING without "option" queries it)."""
        return _int(self.get_json(f"/gopro/camera/setting?setting={int(sid)}").get("option"))

    def media_list(self) -> dict:
        return self.get_json("/gopro/media/list", timeout=max(self.timeout, 30))   # spec: OGP_MEDIA_LIST

    def media_info(self, path: str) -> dict:
        return self.get_json("/gopro/media/info?path=" + _qpath(path))             # spec: OGP_MEDIA_INFO

    def get_datetime(self) -> dt.datetime | None:
        """spec: OGP_GET_DATE_AND_TIME_DST (HERO11+); None when the model doesn't have it."""
        try:
            j = self.get_json("/gopro/camera/get_date_time")
            t = dt.datetime.strptime(f"{j['date']} {j['time']}", "%Y_%m_%d %H_%M_%S")
        except (GoProError, KeyError, ValueError):
            return None
        tz = _int(j.get("tzone"))
        return t.replace(tzinfo=dt.timezone(dt.timedelta(minutes=tz))) if tz is not None else t

    def key(self) -> str:
        """Undo-log / snapshot key: serial, else the AP SSID, else the address."""
        inf = self.info()
        return "gopro-" + safe_name(inf["serial"] or inf["ap_ssid"] or self.host)

    def label(self) -> str:
        m = self.info()["model"]
        if not m:
            return "GoPro"
        return m if m.upper().startswith("GOPRO") else "GoPro " + m

    # -- keep-alive: the caller schedules it (e.g. a GLib timeout every KEEPALIVE_S); no threads here
    def keep_alive(self) -> bool:
        try:
            self.get_json("/gopro/camera/keep_alive", retries=0, timeout=min(self.timeout, 3))   # spec: OGP_KEEP_ALIVE
            return True
        except GoProError:
            return False

    def keep_alive_due(self) -> bool:
        return time.monotonic() - self._last >= KEEPALIVE_S

    def maybe_keep_alive(self) -> None:
        if self.keep_alive_due():
            self.keep_alive()

    def wait_ready(self, timeout: float = 8.0, poll: float = 0.25) -> bool:
        """Wait until Busy (status 8) and Encoding (status 10) are clear (spec: info "General Usage")."""
        end = time.monotonic() + timeout
        while True:
            st = self.raw_state().get("status", {})
            if not _int(st.get("8")) and not _int(st.get("10")):
                return True
            if time.monotonic() >= end or self.ctx.cancelled():
                return False
            time.sleep(poll)

    # -- changes (all dry-run aware)
    def enable_wired_control(self, on: bool = True) -> dict | None:
        """spec: OGP_SET_WIRED_USB_CONTROL (HERO10+); lets the camera be controlled over the USB cable."""
        return self._change(f"/gopro/camera/control/wired_usb?p={int(bool(on))}")

    def claim_control(self, on: bool = True) -> bool:
        """spec: OGP_SET_CAMERA_CONTROL_STATUS (HERO10+): 2 = external control, 0 = idle. Best effort."""
        try:
            self._change(f"/gopro/camera/control/set_ui_controller?p={2 if on else 0}")
            return True
        except GoProError:
            return False

    def set_turbo(self, on: bool) -> dict | None:
        return self._change(f"/gopro/media/turbo_transfer?p={int(bool(on))}")      # spec: OGP_TURBO_MODE_ENABLE

    @contextlib.contextmanager
    def turbo(self, force: bool = False):
        """Turbo transfer on for an import, then back to how it was (status 113). The spec describes it as a Wi-Fi
        speed-up that also shows "Transferring media" on the camera, so by default only over Wi-Fi."""
        if not (force or self.via == "wifi"):
            yield False
            return
        try:
            was = bool(_int(self.raw_state().get("status", {}).get("113")))
        except GoProError:
            was = True                                     # unknown: leave it alone
        if was:
            yield True
            return
        try:
            self.set_turbo(True)
        except GoProError as e:
            self.ctx.log(f"turbo transfer not available: {e}")
            yield False
            return
        try:
            yield True
        finally:
            with contextlib.suppress(GoProError):
                self.set_turbo(False)

    def set_setting(self, sid: int, option: int) -> dict | None:
        return self._change(_set_path(sid, option))                                 # spec: GPCAMERA_CHANGE_SETTING

    def set_datetime(self, now: dt.datetime | None = None, tz: dt.tzinfo | None = None) -> dict:
        """Set the camera clock to `now` (default: this computer's time) in `tz` (default: local zone).
        spec: OGP_SET_DATE_AND_TIME_DST: date YYYY_MM_DD, time HH_MM_SS (local), tzone minutes, dst 0/1; HERO9/10 take
        no tzone/dst. Logged in the undo log as final (the old time isn't worth restoring). -> {sent, path}"""
        now = now or dt.datetime.now().astimezone()
        if tz is not None:
            now = now.astimezone(tz) if now.tzinfo else now.replace(tzinfo=tz)
        elif now.tzinfo is None:
            now = now.astimezone()
        off = now.utcoffset() or dt.timedelta(0)
        dst = now.dst()
        dst = int(bool(dst)) if dst is not None else (time.localtime().tm_isdst > 0 if tz is None else 0)
        base = f"/gopro/camera/set_date_time?date={now:%Y_%m_%d}&time={now:%H_%M_%S}"
        full = base + f"&tzone={int(off.total_seconds() // 60)}&dst={int(dst)}"
        old = re.search(r"HERO(9|10)\b", self.info()["model"].upper())
        path = base if old else full
        if self.ctx.dry_run:
            self._change(path)
            return {"sent": False, "path": path}
        try:
            self._change(path)
        except GoProError as e:
            if path != full or e.status not in (400, 403):
                raise
            path = base                                      # model unknown (HERO11 and older): retry without tz
            self._change(path)
        UndoLog(self.key()).add("gopro-datetime", "clock", [{"op": "http", "path": path}], None,
                                batch=f"gopro-datetime-{stamp()}", detail=f"{now:%Y-%m-%d %H:%M:%S %z}")
        self.ctx.log(f"camera clock set to {now:%Y-%m-%d %H:%M:%S %z}")
        return {"sent": True, "path": path}

    def delete_file(self, path: str) -> dict | None:
        return self._change("/gopro/media/delete/file?path=" + _qpath(path))       # spec: OGP_DELETE_SINGLE_FILE

    def delete_group(self, first: str) -> dict | None:
        # spec: GPCAMERA_DELETE_FILE_GROUP: a whole burst / lapse / chaptered video, given its first file
        return self._change("/gp/gpControl/command/storage/delete/group?p=" + _qpath(first))

    def shutter(self, on: bool) -> dict | None:
        return self._change(f"/gopro/camera/shutter/{'start' if on else 'stop'}")  # spec: OGP_SHUTTER (HERO10+)

    def hilight(self, path: str, ms: int | None = None) -> dict | None:
        q = "/gopro/media/hilight/file?path=" + _qpath(path) + (f"&ms={int(ms)}" if ms is not None else "")
        return self._change(q)                                                      # spec: OGP_ADD_HILIGHT

    # -- download with progress and resume
    def download(self, folder: str, name: str, dest: Path, progress=None, size: int = -1, attempts: int = 5,
                 chunk: int = 1 << 20) -> int:
        """GET /videos/DCIM/<folder>/<name> into dest via dest.part, resuming with HTTP Range after a dropped
        connection (falls back to a fresh start if the camera ignores Range). progress(bytes_so_far). Cancel via
        ctx (the .part is kept for the next try). Returns the byte count. spec: OGP_DOWNLOAD_MEDIA."""
        path = f"/videos/DCIM/{_qpart(folder)}/{_qpart(name)}"
        dest = Path(dest)
        part = dest.with_name(dest.name + ".part")
        total = size if size and size > 0 else None
        have, done, err = 0, False, None
        for _ in range(attempts):
            have = part.stat().st_size if part.exists() else 0
            if total is not None and have >= total:
                if have == total:
                    done = True
                    break
                part.unlink()
                have = 0
            try:
                r = self._open(path, headers={"Range": f"bytes={have}-"} if have else None, retries=0,
                               timeout=max(self.timeout, 30))
            except GoProError as e:
                if e.status == 416 and have:                  # our .part is stale: start over
                    part.unlink()
                    continue
                if e.status:
                    raise GoProError(f"{folder}/{name}: the camera refused the download (HTTP {e.status})",
                                     e.status) from None
                err = e
                continue
            with r:
                if have and r.status != 206:
                    have = 0                                   # no Range support: the body is the whole file
                m = re.match(r"bytes \d+-\d+/(\d+)", r.headers.get("Content-Range", ""))
                if m:
                    total = int(m[1])
                elif r.headers.get("Content-Length") and r.status == 200:
                    total = int(r.headers["Content-Length"])
                with open(part, "ab" if have else "wb") as f:
                    while True:
                        if self.ctx.cancelled():
                            raise GoProError(f"{folder}/{name}: cancelled")
                        try:
                            buf = r.read(chunk)
                        except http.client.IncompleteRead as e:
                            f.write(e.partial)
                            have += len(e.partial)
                            err = GoProError("connection dropped")
                            break
                        except (OSError, http.client.HTTPException) as e:
                            err = e
                            break
                        if not buf:
                            break
                        f.write(buf)
                        have += len(buf)
                        if progress:
                            progress(have)
                        self.maybe_keep_alive()
            if total is None and err is None or total is not None and have >= total:
                done = True
                break
            self.ctx.log(f"  {name}: connection dropped at {have} bytes; resuming")
            err = None
        if not done:
            raise GoProError(f"{folder}/{name}: download incomplete after {attempts} attempts ({err or 'short read'})")
        if total is not None and part.stat().st_size != total:
            raise GoProError(f"{folder}/{name}: got {part.stat().st_size} bytes, expected {total}")
        os.replace(part, dest)
        return total if total is not None else have


def _set_path(sid, option) -> str:
    sid, option = _int(sid), _int(option)
    if sid is None or option is None or not (0 <= sid < 100000 and -1 <= option < 100000):
        raise BadInput(f"invalid setting/option: {sid!r}/{option!r}")
    return f"/gopro/camera/setting?setting={sid}&option={option}"


def _qpart(s: str) -> str:
    if not isinstance(s, str) or not _PART_RE.match(s) or ".." in s:
        raise BadInput(f"invalid camera path part: {s!r}")
    return urllib.parse.quote(s)


def _qpath(path: str) -> str:
    """'100GOPRO/GX010001.MP4' -> validated and quoted (the slash kept: the spec marks these allowReserved)."""
    parts = (path or "").split("/")
    if len(parts) != 2:
        raise BadInput(f"invalid camera media path: {path!r}")
    return "/".join(_qpart(p) for p in parts)


# ---- state decoding (spec: components.schemas.State.status) -------------------------------------------------
SD_STATUS = {-1: "unknown", 0: "OK", 1: "SD card full", 2: "no SD card", 3: "SD card format error",
             4: "SD card busy", 8: "SD card swapped"}                               # status 33


def decode_state(raw: dict) -> dict:
    """Plain values from /gopro/camera/state. Units per the spec (status 54 is KB and 35 minutes per the BLE 2.0
    status table; 117 is undocumented, given raw)."""
    st = raw.get("status", {}) if isinstance(raw, dict) else {}
    g = lambda k: _int(st.get(str(k)))                     # noqa: E731
    bars, sd = g(2), g(33)
    free_kb = g(54)
    return {
        "battery_pct": g(70), "battery_bars": bars if bars is not None and bars < 4 else None,
        "charging": bars == 4, "battery_present": g(1) != 0 if g(1) is not None else None,
        "sd_status": SD_STATUS.get(sd, "unknown") if sd is not None else "unknown", "sd_ok": sd == 0,
        "sd_free_bytes": free_kb * 1024 if free_kb is not None else None, "sd_capacity_raw": g(117),
        "video_remaining_min": g(35), "photos_remaining": g(34), "videos": g(39), "photos": g(38),
        "recording": bool(g(10)), "busy": bool(g(8)), "ready": bool(g(82)) if g(82) is not None else None,
        "recording_s": g(13) or 0, "overheating": bool(g(6)), "cold": bool(g(85)),
        "turbo": bool(g(113)), "usb_connected": bool(g(115)), "usb_controlled": bool(g(116)),
        "ap_on": bool(g(69)), "ap_ssid_status": str(st.get("30", "") or ""),
    }


# ---- media list -> MediaItems ------------------------------------------------------------------------------
_CHAPTER_RE = re.compile(r"^G([A-Z])(\d\d)(\d{4})\.([A-Za-z0-9]+)$")    # GX010001.MP4: codec X, chapter 01, file 0001
_KINDS = {"MP4": "video", "MOV": "video", "360": "video", "JPG": "photo", "JPEG": "photo", "GPR": "raw",
          "WAV": "audio", "LRV": "sidecar", "THM": "sidecar"}


def _kind(name: str) -> str:
    return _KINDS.get(name.rsplit(".", 1)[-1].upper(), "other")


def _group_of(folder: str, name: str) -> tuple[str, int]:
    """GoPro chapters share codec letter + file number: GX010042/GX020042 -> ('100GOPRO/GX0042', chapter)."""
    m = _CHAPTER_RE.match(name)
    if m and m[1] != "L":
        return f"{folder}/G{m[1]}{m[3]}", int(m[2])
    if m:                                                   # GL..: an LRV, belongs to the GX/GH of the same number
        return "", int(m[2])
    return f"{folder}/{name.rsplit('.', 1)[0]}", 0


def _proxy_names(name: str) -> tuple[str, str]:
    """Low-res proxy and thumbnail names for a video: GX010001.MP4 -> (GL010001.LRV, GX010001.THM);
    GOPR0001.MP4 -> (GOPR0001.LRV, GOPR0001.THM). Names follow GoPro's file naming; verify on a real card."""
    stem = name.rsplit(".", 1)[0]
    m = _CHAPTER_RE.match(name)
    return (f"GL{m[2]}{m[3]}.LRV" if m else stem + ".LRV"), stem + ".THM"


def parse_media_list(j: dict, include_proxies: bool = False) -> list[sources.MediaItem]:
    """spec: OGP_MEDIA_LIST. Single items carry n/s/cre/mod (+ ls = LRV size, raw = has a .GPR). Grouped photo items
    (bursts/lapses: g, b, l, m, t) are expanded into their member files GXXXYYYY (sizes unknown: -1). Chapters of
    one video share a group; with include_proxies, the .LRV (size from ls) and .THM ride along in the same group."""
    out: list[sources.MediaItem] = []
    for fsys in (j or {}).get("media", []):
        d = str(fsys.get("d", ""))
        if not _PART_RE.match(d):
            continue
        names = {str(f.get("n", "")) for f in fsys.get("fs", [])}
        for f in fsys.get("fs", []):
            n = str(f.get("n", ""))
            if not _PART_RE.match(n) or ".." in n:
                continue
            cre = _int(f.get("cre"))
            base = dict(folder=f"DCIM/{d}", mtime=float(cre) if cre is not None else None)
            if "g" in f:                                        # grouped photos
                first, last = _int(f.get("b"), 0), _int(f.get("l"), -1)
                missing = {_int(x) for x in f.get("m") or []}
                stem, ext = n[:4], n.rsplit(".", 1)[-1]
                grp = f"{d}/{n}"
                for i in range(first, last + 1):
                    if i in missing:
                        continue
                    mn = f"{stem}{i:04d}.{ext}"
                    out.append(sources.MediaItem(id=f"{d}/{mn}", name=mn, size=-1, kind=_kind(mn), group=grp,
                                                 extra={"dir": d, "group_type": f.get("t", ""), "group_first": n},
                                                 **base))
                continue
            grp, chapter = _group_of(d, n)
            item = sources.MediaItem(id=f"{d}/{n}", name=n, size=_int(f.get("s"), -1), kind=_kind(n),
                                     group=grp, extra={"dir": d, "chapter": chapter} if chapter else {"dir": d}, **base)
            out.append(item)
            stem = n.rsplit(".", 1)[0]
            if _int(f.get("raw")) == 1 and n.upper().endswith(".JPG") and not ({stem + ".GPR", stem + ".gpr"} & names):
                out.append(sources.MediaItem(id=f"{d}/{stem}.GPR", name=stem + ".GPR", size=-1, kind="raw",
                                             group=grp, extra={"dir": d, "synthesized": True}, **base))
            if include_proxies and item.kind == "video":
                lrv, thm = _proxy_names(n)
                ls = _int(f.get("ls"), -1)
                ls = ls if ls and ls > 0 else _int(f.get("glrv"), -1)
                if ls and ls > 0 and lrv not in names:
                    out.append(sources.MediaItem(id=f"{d}/{lrv}", name=lrv, size=ls, kind="sidecar", group=grp,
                                                 extra={"dir": d, "proxy": "lrv", "of": n}, **base))
                if thm not in names:
                    out.append(sources.MediaItem(id=f"{d}/{thm}", name=thm, size=-1, kind="sidecar", group=grp,
                                                 extra={"dir": d, "proxy": "thm", "of": n}, **base))
    return out


class GoProSource:
    """sources.MediaSource for one camera. ctx (dry run, cancel, log) is shared with the GoPro client."""
    kind = "gopro"

    def __init__(self, cam: GoPro, include_proxies: bool = False, ctx: Ctx | None = None):
        self.cam = cam
        if ctx is not None:
            cam.ctx = ctx
        self.include_proxies = include_proxies
        self.id = cam.key()
        self.label = cam.label()

    @property
    def ctx(self) -> Ctx:
        return self.cam.ctx

    @ctx.setter
    def ctx(self, c: Ctx):
        self.cam.ctx = c

    def list_media(self) -> list[sources.MediaItem]:
        return parse_media_list(self.cam.media_list(), self.include_proxies)

    def fetch(self, item: sources.MediaItem, dest: Path, progress=None) -> None:
        """Download with progress(cumulative bytes) and in-call resume after dropped connections. On failure or
        cancel (ctx, or an exception from progress) the partial file is removed: only dest is ever left behind."""
        d = item.extra.get("dir") or item.folder.rsplit("/", 1)[-1]
        dest = Path(dest)
        try:
            self.cam.download(d, item.name, dest, progress, item.size)
        except GoProError as e:
            if e.status == 404 and (item.extra.get("synthesized") or item.extra.get("proxy")):
                raise GoProError(f"{item.name} isn't on the camera (it has no such companion file)", 404) from None
            raise
        finally:
            dest.with_name(dest.name + ".part").unlink(missing_ok=True)

    def can_delete(self) -> bool:
        return True

    def delete(self, item: sources.MediaItem) -> None:
        """One file via OGP_DELETE_SINGLE_FILE (members of a burst are deleted one by one, as the spec allows).
        Proxies (.LRV/.THM) aren't in the media list, so no request is sent for them: the camera manages them with
        their video. Never sends anything in dry run. Logged (as final) in the undo log."""
        d = item.extra.get("dir") or item.folder.rsplit("/", 1)[-1]
        path = f"{d}/{item.name}"
        if item.extra.get("proxy"):
            self.ctx.log(f"  {path}: proxy file, left to the camera")
            return
        if self.ctx.dry_run:
            self.cam.delete_file(path)
            return
        try:
            self.cam.delete_file(path)
        except GoProError as e:
            if e.status == 400:
                raise GoProError(f"{path} is no longer in the camera's media list", 400) from None
            raise
        UndoLog(self.id).add("gopro-delete", path, [{"op": "http", "path": "/gopro/media/delete/file?path=" + path}],
                             None, batch=f"gopro-delete-{time.strftime('%Y%m%d')}", note="deleted after a verified copy")

    @contextlib.contextmanager
    def session(self, turbo: bool | None = None):
        """Wrap an import: turbo transfer on (Wi-Fi by default, or `turbo=True` to force) and restored afterwards."""
        if turbo is False:
            yield
            return
        with self.cam.turbo(force=bool(turbo)):
            yield


# ---- settings presets: snapshot / diff / apply / undo (mirrors settingsprof.py) ---------------------------------
def snapshot(cam: GoPro) -> dict:
    """{"meta": {...}, "settings": {"2": 1, ...}} from one state read."""
    inf = cam.info()
    return {"meta": {"serial": inf["serial"], "key": cam.key(), "model": inf["model"], "firmware": inf["firmware"],
                     "taken": now_iso(), "kind": "gopro-snapshot"},
            "settings": {str(k): v for k, v in sorted(cam.settings().items())}}


def save_snapshot(cam: GoPro, name: str = "") -> Path:
    f = device_dir(cam.key()) / "gopro-settings" / f"{stamp()}{('-' + safe_name(name)) if name else ''}.json"
    write_json(f, snapshot(cam))
    return f


def list_profiles() -> list[dict]:
    """Saved GoPro snapshots (all cameras) and user presets in <home>/gopro-presets/."""
    out = []
    for f in sorted(home().glob("devices/*/gopro-settings/*.json"), reverse=True) + \
            sorted((home() / "gopro-presets").glob("*.json")):
        d = read_json(f, {})
        meta = d.get("meta", {}) if isinstance(d, dict) else {}
        out.append({"path": str(f), "name": f.stem, "device": meta.get("key", ""), "model": meta.get("model", ""),
                    "taken": meta.get("taken", ""), "keys": len(d.get("settings", {})) if isinstance(d, dict) else 0,
                    "models": meta.get("models", [])})
    return out


def load_profile(path: str) -> dict:
    p = Path(path).expanduser().resolve()
    if not p.is_file():
        raise BadInput(f"no such profile file: {path}")
    d = read_json(p)
    if not isinstance(d, dict) or not isinstance(d.get("settings"), dict):
        raise BadInput("not a GoPro settings profile (needs a settings object)")
    return d


def preset_changes(pid: str) -> list[dict]:
    pr = next((p for p in PRESETS if p["id"] == pid), None)
    if not pr:
        raise BadInput(f"no such GoPro preset: {pid}")
    return [{**c, "models": pr["models"]} for c in pr["changes"]]


def diff(current: dict, target, model: str = "") -> list[dict]:
    """current: {setting_id: option} from the camera. target: a profile dict or [{setting, option, models?}].
    Rows {setting, name, value, value_label, current, current_label, status: change|same|unsupported, reason},
    changes first, in the target's order (resolution before frame rate matters)."""
    cur = {int(k): v for k, v in current.items() if _int(k) is not None}
    if isinstance(target, dict):
        models = (target.get("meta") or {}).get("models")
        changes = [{"setting": k, "option": v, "models": models} for k, v in target.get("settings", {}).items()]
    else:
        changes = target
    rows = []
    for c in changes:
        sid, opt = _int(c.get("setting")), _int(c.get("option"))
        if sid is None or opt is None:
            continue
        have = _int(cur.get(sid))
        row = {"setting": sid, "name": NAMES.get(sid, f"Setting {sid}"), "value": opt,
               "value_label": option_label(sid, opt), "current": have, "current_label": option_label(sid, have),
               "status": "same" if have == opt else "change", "reason": ""}
        if row["status"] == "change":
            if model_in(model, c.get("models")) is False:
                row["status"], row["reason"] = "unsupported", f"not for {model}"
            elif sid not in cur:
                row["status"], row["reason"] = "unsupported", "this camera doesn't have this setting"
        rows.append(row)
    order = {"change": 0, "unsupported": 1, "same": 2}
    return sorted(rows, key=lambda r: order[r["status"]])


def apply(cam: GoPro, ctx: Ctx, target, *, only: list[int] | None = None, label: str = "settings") -> dict:
    """Push the change rows one by one (optionally only setting ids in `only`), waiting for the camera to be ready
    between writes. -> {batch, done: [id], failed: [id], errors: {id: why}, skipped: [{setting, name, reason}]}.
    Settings the camera reports as unsupported are skipped and reported; undo restores the previous options."""
    cam.ctx = ctx
    st = cam.raw_state()
    if not ctx.dry_run and _int(st.get("status", {}).get("10")):
        raise BadInput("The camera is recording. Stop recording before changing settings.")
    model = cam.info()["model"]
    cur = {int(k): v for k, v in st.get("settings", {}).items() if _int(k) is not None}
    rows = diff(cur, target, model)
    res = {"batch": f"gopro-settings-{safe_name(label)}-{stamp()}", "done": [], "failed": [], "errors": {},
           "skipped": [{"setting": r["setting"], "name": r["name"], "reason": r["reason"]}
                       for r in rows if r["status"] == "unsupported"]}
    rows = [r for r in rows if r["status"] == "change" and (only is None or r["setting"] in set(map(int, only)))]
    log = UndoLog(cam.key())
    claimed = bool(rows) and not ctx.dry_run and cam.claim_control(True)
    try:
        for r in rows:
            if ctx.cancelled():
                break
            sid, opt, old = r["setting"], r["value"], r["current"]
            did = [{"op": "http", "path": _set_path(sid, opt)}]
            try:
                out = cam.set_setting(sid, opt)
            except GoProError as e:
                code = _int(e.body.get("error"))
                why = SET_ERRORS.get(code, str(e))
                now = [str(o.get("display_name") or option_label(sid, o.get("id")))       # 403Setting supported_options
                       for o in e.body.get("supported_options") or [] if isinstance(o, dict)]
                if now:
                    why += f"; it accepts now: {', '.join(now)}"
                if code in UNSUPPORTED_ERRORS:
                    res["skipped"].append({"setting": sid, "name": r["name"], "reason": why})
                else:
                    res["failed"].append(sid)
                    res["errors"][sid] = why
                    log.add("gopro-setting", f"setting/{sid}", did, None, batch=res["batch"], ok=False,
                            detail=f"{r['name']}: {r['current_label']} -> {r['value_label']}", note=why)
                ctx.log(f"  {r['name']}: {why}")
                continue
            res["done"].append(sid)
            if out is None:                                 # dry run
                continue
            log.add("gopro-setting", f"setting/{sid}", did,
                    [{"op": "http", "path": _set_path(sid, old)}] if old is not None else None, batch=res["batch"],
                    detail=f"{r['name']}: {r['current_label']} -> {r['value_label']}")
            cam.wait_ready()
    finally:
        if claimed:
            cam.claim_control(False)
    ctx.log(f"camera settings: {len(res['done'])} {'would be ' if ctx.dry_run else ''}pushed, "
            f"{len(res['failed'])} failed, {len(res['skipped'])} skipped")
    return res


_UNDO_RE = re.compile(r"^/gopro/camera/setting\?setting=\d+&option=-?\d+$")      # the only undo step we write


def undo(cam: GoPro, ctx: Ctx, ids: list[str]) -> dict:
    """Undo GoPro undo-log records (their steps are {"op": "http", "path"}). Same contract as undo.undo_records."""
    cam.ctx = ctx
    log = UndoLog(cam.key())
    by_id = {r["id"]: r for r in log.entries()}
    done = failed = skipped = 0
    for rid in ids:
        if ctx.cancelled():
            break
        r = by_id.get(rid)
        if not r or not r["reversible"] or r["undone"] or \
                not all(s.get("op") == "http" and _UNDO_RE.match(s.get("path", "")) for s in r["undo"]):
            skipped += 1
            ctx.log(f"skip {rid}: {'not found' if not r else 'already undone' if r['undone'] else 'not reversible'}")
            continue
        ctx.log(f"undo {r['action']} {r['target']}")
        ok, out = True, ""
        for s in r["undo"]:
            try:
                cam._change(s["path"])
            except GoProError as e:
                ok, out = False, str(e)
        if ctx.dry_run:
            continue
        log.mark_undone(rid, ok, out)
        done, failed = done + ok, failed + (not ok)
        if not ok:
            ctx.log(f"  could not undo {r['target']}: {out}")
    return {"undone": done, "failed": failed, "skipped": skipped}
