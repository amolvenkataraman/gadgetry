#!/usr/bin/env python3
"""A fake `gphoto2` command for test_camera. Never touches USB.

Each call is appended to $FAKE_GP_LOG as a JSON argv list. $FAKE_GP_MODE picks the camera:
  ""/canon  EOS-like: datetime entry, battery 75%      utc      only datetimeutc (newer Canon)
  noclock   no clock entries                           busy     every call fails with -53 (gvfs holds the camera)
Output mimics gphoto2 2.5 in the C locale.
"""
import json
import os
import sys

CONFIG = ["/main/actions/syncdatetime", "/main/settings/datetime", "/main/settings/capturetarget",
          "/main/status/serialnumber", "/main/status/batterylevel", "/main/imgsettings/iso"]
SUMMARY = """Camera summary:
Manufacturer: Canon Inc.
Model: Canon EOS R6
  Version: 3-1.8.2
  Serial Number: 0123456789ab
Vendor Extension ID: 0xb (1.0)

Device Property Summary:
Battery Level(0x5001):(read only) (type=0x2) Enumeration [1,25,50,75,100] value: 75% (75)
"""


def main():
    argv = sys.argv[1:]
    with open(os.environ["FAKE_GP_LOG"], "a") as f:
        f.write(json.dumps(argv) + "\n")
    mode = os.environ.get("FAKE_GP_MODE", "")
    args = argv[2:] if argv[:1] == ["--port"] else argv
    if mode == "busy":
        sys.stderr.write("\n*** Error ***              \nAn error occurred in the io-library ('Could not claim the "
                         "USB device'): Could not claim interface 0 (Device or resource busy). Make sure no other "
                         "program (gvfs-gphoto2-volume-monitor) or kernel module (such as sdc2xx, stv680, spca50x) "
                         "is using the device and you have read/write access to the device.\n"
                         "*** Error (-53: 'Could not claim the USB device') ***\n")
        return 1
    config = {"noclock": [c for c in CONFIG if "datetime" not in c],
              "utc": [c.replace("/datetime", "/datetimeutc") for c in CONFIG if "syncdatetime" not in c]
              }.get(mode, CONFIG)
    a = args[0] if args else ""
    if a == "--auto-detect":
        print("Model                          Port                                            \n"
              "----------------------------------------------------------\n"
              "Canon EOS R6                   usb:001,005     ")
    elif a == "--summary":
        print(SUMMARY, end="")
    elif a == "--list-config":
        print("\n".join(config))
    elif a == "--get-config" and args[1].endswith("batterylevel"):
        print("Label: Battery Level\nReadonly: 0\nType: TEXT\nCurrent: 75%\nEND")
    elif a == "--get-config" and args[1].endswith("iso"):
        print("Label: ISO Speed\nReadonly: 0\nType: RADIO\nCurrent: Auto\nChoice: 0 Auto\nChoice: 1 100\n"
              "Choice: 2 200\nEND")
    elif a == "--set-config" and "=" in args[1] and any(c.endswith("/" + args[1].split("=")[0]) for c in config):
        pass
    else:
        sys.stderr.write(f"*** Error ***\n{args[1] if len(args) > 1 else a} not found in configuration tree.\n"
                         "*** Error (-1: 'Unspecified error') ***\n")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
