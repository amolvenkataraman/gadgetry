"""Common shape for anything that holds photos/videos: SD cards and USB drives, PTP/MTP cameras, GoPros, phones.

Device backends (storage.py, camera.py, gopro.py) implement MediaSource; the import engine (media.py) only talks to
this interface, so importing, de-duplicating and verifying work the same for every kind of device.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Protocol, runtime_checkable

KINDS = ("photo", "raw", "video", "audio", "sidecar", "other")


@dataclass
class MediaItem:
    id: str                       # backend-specific stable id (path on the card, gphoto2:// URI, GoPro "100GOPRO/GX010001.MP4")
    name: str                     # file name as on the device
    size: int                     # bytes (-1 if unknown)
    mtime: float | None = None    # device timestamp, epoch seconds (camera clocks are often wrong; see media.py)
    kind: str = "other"           # one of KINDS
    folder: str = ""              # device folder, e.g. "DCIM/100CANON"
    group: str = ""               # items that belong together share a group (RAW+JPG, GoPro chapters, .LRV/.THM)
    extra: dict = field(default_factory=dict)


@runtime_checkable
class MediaSource(Protocol):
    """A connected device's media. All methods may raise common.BadInput with a plain-language message."""
    id: str                       # stable per device (card UUID / camera serial / GoPro serial)
    label: str                    # human name, e.g. "SanDisk 64 GB SD card", "Canon EOS R6", "GoPro HERO12"
    kind: str                     # "storage" | "camera" | "gopro" | "phone"

    def list_media(self) -> Iterable[MediaItem]: ...

    def fetch(self, item: MediaItem, dest: Path, progress: Callable[[int], None] | None = None) -> None:
        """Copy one item to dest (a full file path; parent exists). Must write to dest only, atomically if possible.
        progress(n) gets the CUMULATIVE bytes copied so far for this item (not deltas)."""

    def can_delete(self) -> bool: ...

    def delete(self, item: MediaItem) -> None:
        """Remove from the device. Only ever called by media.py after the copy was verified, and never in dry run."""

    # Optional extras media.py uses when present:
    #   local_path(item) -> Path | None   the file is directly readable (SD card): plan-time dedupe + hash re-read
    #   session() -> context manager       wraps a live import (GoPro: turbo transfer on, restored afterwards)
    #   item.extra["date"]                 capture date (ISO string or epoch) when the backend knows it better
