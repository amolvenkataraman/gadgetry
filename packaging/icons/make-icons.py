#!/usr/bin/env python3
"""Regenerate the raster icons from com.amolven.gadgetry.svg (headless; GdkPixbuf + librsvg, no window).

    python3 packaging/icons/make-icons.py

Writes next to this script:
  com.amolven.gadgetry-256.png   used by the PyInstaller spec (converted to .icns on macOS with Pillow)
  com.amolven.gadgetry.ico       Windows exe + Inno Setup icon (16-128 px BMP entries, 256 px PNG entry)
"""
import struct
import sys
from pathlib import Path

import gi

gi.require_version("GdkPixbuf", "2.0")
from gi.repository import GdkPixbuf  # noqa: E402

HERE = Path(__file__).resolve().parent
SVG = HERE / "com.amolven.gadgetry.svg"
ICO_SIZES = (16, 24, 32, 48, 64, 128, 256)


def png_bytes(size: int) -> bytes:
    pb = GdkPixbuf.Pixbuf.new_from_file_at_size(str(SVG), size, size)
    ok, data = pb.save_to_bufferv("png", [], [])
    if not ok:
        raise RuntimeError(f"could not render {size}px")
    return bytes(data)


def bmp_bytes(size: int) -> bytes:
    """Classic 32-bit BGRA DIB entry (height doubled, bottom-up, plus the 1-bit AND mask), for sizes < 256."""
    pb = GdkPixbuf.Pixbuf.new_from_file_at_size(str(SVG), size, size).add_alpha(False, 0, 0, 0)
    px, stride = pb.get_pixels(), pb.get_rowstride()
    rows = []
    for y in range(size - 1, -1, -1):
        row = bytearray()
        for x in range(size):
            r, g, b, a = px[y * stride + 4 * x: y * stride + 4 * x + 4]
            row += bytes((b, g, r, a))
        rows.append(bytes(row))
    mask_stride = ((size + 31) // 32) * 4
    header = struct.pack("<IiiHHIIiiII", 40, size, size * 2, 1, 32, 0, 0, 0, 0, 0, 0)
    return header + b"".join(rows) + b"\0" * (mask_stride * size)


def write_ico(path: Path, sizes=ICO_SIZES) -> None:
    """ICO: BMP entries up to 128 px (readable everywhere), a PNG entry for 256 px (Windows Vista+)."""
    blobs = [png_bytes(s) if s >= 256 else bmp_bytes(s) for s in sizes]
    header = struct.pack("<HHH", 0, 1, len(blobs))
    offset = 6 + 16 * len(blobs)
    entries = b""
    for s, b in zip(sizes, blobs):
        dim = 0 if s >= 256 else s                     # 0 means 256 in the ICO directory
        entries += struct.pack("<BBBBHHII", dim, dim, 0, 0, 1, 32, len(b), offset)
        offset += len(b)
    path.write_bytes(header + entries + b"".join(blobs))


def main() -> int:
    (HERE / "com.amolven.gadgetry-256.png").write_bytes(png_bytes(256))
    write_ico(HERE / "com.amolven.gadgetry.ico")
    print("wrote", HERE / "com.amolven.gadgetry-256.png", "and", HERE / "com.amolven.gadgetry.ico")
    return 0


if __name__ == "__main__":
    sys.exit(main())
