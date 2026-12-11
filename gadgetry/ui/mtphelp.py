"""When a camera or a phone in file-transfer mode (MTP/PTP over USB) is slow or fails: what to say. Pure functions
(no GTK), so they can be tested on their own; the Import and camera pages show the result in an info bar.
"""
from __future__ import annotations

import re

SLOW_BYTES_PER_S = 3_000_000           # below this, sustained...
SLOW_WINDOW_S = 30.0                   # ...over this long, the import counts as slow

# The usual gvfs / libmtp / libgphoto2 failures, as they show up in GIO errors and our own messages.
_PATTERNS = (
    ("busy", r"device (?:or resource )?busy|resource busy|could not claim|claim the usb|\(-53\)|-53: |"
             r"could not lock the device|ptp device busy|libusb_error_busy"),
    ("open", r"unable to open mtp device|libmtp_error|libmtp error|no mtp device|mtp device.*not found|"
             r"error initializing camera|could not open (?:the )?(?:mtp )?device|"
             r"error (?:creating|getting) (?:the )?mtp|device is locked|storage.*not available"),
    ("empty", r"\b0[- ]byte read|read 0 bytes|got 0 of \d+ bytes|0 bytes read|zero[- ]length read|"
              r"short read.*\b0\b|empty (?:read|file) from (?:the )?device"),
)


def mtp_trouble(text) -> str | None:
    """'busy' (another program holds the device), 'open' (the device didn't open: locked, wrong USB mode, libmtp
    errors) or 'empty' (a read returned nothing) for a typical gvfs/MTP error message; None otherwise."""
    low = str(text or "").lower()
    if not low:
        return None
    for key, rx in _PATTERNS:
        if re.search(rx, low):
            return key
    return None


class SpeedWatch:
    """Feed it (seconds, cumulative bytes) during a copy; slow() says whether the last SLOW_WINDOW_S seconds or more
    averaged under SLOW_BYTES_PER_S. Nothing is said before a full window has passed."""

    def __init__(self, limit: float = SLOW_BYTES_PER_S, window: float = SLOW_WINDOW_S):
        self.limit, self.window = limit, window
        self.samples: list[tuple[float, int]] = []

    def add(self, t: float, total_bytes: int):
        if self.samples and total_bytes < self.samples[-1][1]:     # a new run (resume): start over
            self.samples = []
        self.samples.append((t, total_bytes))
        while len(self.samples) > 2 and self.samples[-1][0] - self.samples[1][0] >= self.window:
            self.samples.pop(0)                                     # keep just over one window

    def rate(self) -> float | None:
        if len(self.samples) < 2:
            return None
        (t0, b0), (t1, b1) = self.samples[0], self.samples[-1]
        return (b1 - b0) / (t1 - t0) if t1 > t0 else None

    def slow(self) -> bool:
        if len(self.samples) < 2 or self.samples[-1][0] - self.samples[0][0] < self.window:
            return False
        r = self.rate()
        return r is not None and r < self.limit


def help_lines(device_kind: str, reason: str, adb_phone: str = "") -> tuple[str, list[str]]:
    """(heading, plain-language lines) for the info bar. device_kind: camera | phone | gopro | mtp; reason: 'slow'
    or an mtp_trouble() key; adb_phone: name of a phone that adb can reach right now ('' if none)."""
    heading = {"slow": "This is copying slowly",
               "busy": "Another program is using the device",
               "open": "The device didn't open for file transfer",
               "empty": "The device sent an empty file"}.get(reason, "File transfer isn't working well")
    phone_like = device_kind in ("phone", "mtp")
    lines = []
    if phone_like:
        lines.append("Faster: with USB debugging on, Gadgetry reaches the phone over adb, which is usually much "
                     "faster than file-transfer mode. "
                     + (f"{adb_phone} is connected that way: use its Files page to pull the DCIM folder."
                        if adb_phone else "Turn on USB debugging (Developer options), then use the phone's Files "
                        "page to pull the DCIM folder."))
    else:
        lines.append("Faster: take the memory card out and put it in a card reader. Copying from the card is "
                     "usually several times faster than through the "
                     + ("GoPro" if device_kind == "gopro" else "camera") + ".")
    if phone_like:
        lines.append("Unlock the phone and choose “File transfer” in its USB notification (not “Charging only”). "
                     "Many phones ask again after every reconnect.")
    lines.append("Close other apps that use the device: Shotwell, Rapid Photo Downloader, digiKam, or the file "
                 "manager's own connection (gvfs-gphoto2-volume-monitor holding a camera). Then unplug it, plug it "
                 "back in and try again.")
    return heading, lines
