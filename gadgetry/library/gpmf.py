"""GoPro telemetry (GPMF) from MP4 files, in pure Python (standard library only): GPS tracks to GPX/CSV, a summary,
and HiLight tags. Works on files; never talks to a camera.

Specs:
- GPMF: GoPro's gpmf-parser README, "GPMF Data Format" and "MP4 Implementation"
  (https://github.com/gopro/gpmf-parser). KLV = FourCC key, then type char, structure size (8 bits), repeat
  (16 bits), big-endian data padded to 32 bits. DEVC (device) holds STRM (streams); within a stream, sticky
  metadata (STNM name, UNIT/SIUN units, SCAL divisor, TYPE layout of '?' structures, TSMP, TIMO, EMPT) comes before
  the data KLV it describes. In the MP4, telemetry is a track whose hdlr is 'meta' ("GoPro MET") and whose sample
  description is 'gpmd'; each sample is one GPMF payload (normally one second), timed by stts, sized by stsz,
  placed by stco/co64 and stsc.
- GPS: GPS5 (HERO5-HERO10, still in HERO11 but deprecated) = lat, lon, alt, 2D speed, 3D speed, with GPSU (UTC,
  'U' or on HERO5 'c'), GPSF (fix: 0 none, 2 2D, 3 3D) and GPSP (DOP x100, "under 500 is good") once per payload.
  GPS9 (HERO11+) adds per-sample days since 2000, seconds since midnight (ms precision), DOP and fix; TYPE
  lllllllSS, SCAL 1e7 1e7 1000 1000 100 1 1000 100 1 (the layout ExifTool's GoPro.pm documents for HERO13).
  HERO12 has no GPS receiver (GPS5 and GPS9 removed); GPS9 "returns for HERO13"; MAX2 "supports all HERO13
  metadata". So a HERO13/MAX2 file has GPS9 and probably no GPS5: GPS9 is preferred whenever a file has it.
- HiLights: HERO4-7 store moov/udta/HMMT, a 32-bit count then that many 32-bit times in ms, at most 100 (VLC's
  MP4_ReadBox_HMMT, demux/mp4/libmp4.c). HERO8+ (and MAX) store a GPMF box in moov/udta holding DEVC DVID='HLMT'
  DVNM='Highlights' with a '?' HLMT KLV, TYPE LLLllfFff: time, in, out (ms), lat, lon (1e7), alt, kind
  ('MANL' = pressed on the camera), confidence, score (ExifTool GoPro.pm "DVID='HLMT',DVNM='Highlights'";
  layout as decoded by github.com/imaplt/gopro-highlights). HiLights added later in the Quik app aren't in the file.

Time of each GPS sample: video time = the payload's stts start + i/n of its duration (n samples in the payload).
UTC: GPS9 carries its own; GPS5 uses the payload's GPSU plus the same fraction (assumed to stamp the payload's
start, as common tools do; not verified on camera files, at most one payload (about 1 s) off).

Files are read with seeks: only the moov tables of the telemetry track and the telemetry samples themselves are
read, never the video data, so a 4 GB (or larger, 64-bit) chapter costs a few MB of reads.

API (also for the GUI):
    tel = read_telemetry(path)                  # Telemetry: points (unfiltered), highlights, gps kind, duration
    rec = read_recording([ch1, ch2, ...])       # chapters of one recording joined into one Telemetry
    pts = filter_points(rec.points, max_dop=5)  # drop no-fix and high-DOP points
    write_gpx(path, [(name, pts)], waypoints=hilight_waypoints(rec, pts)); csv_text(pts); summary(pts)
    export_gpx_for(paths, dest, ...)            # after an import: one GPX per recording (chapters joined)
"""
from __future__ import annotations

import datetime as dt
import math
import os
import re
import struct
from array import array
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Iterator, NamedTuple
from xml.sax.saxutils import escape, quoteattr

from ..common import BadInput, Ctx

UTC = dt.timezone.utc
EPOCH_2000 = dt.datetime(2000, 1, 1, tzinfo=UTC)
DEFAULT_MAX_DOP = 5.0
MAX_PAYLOAD = 16 << 20                          # a GPMF payload is a few KB; anything bigger is a broken table
MAX_SAMPLES = 1 << 22                           # ~48 days at one payload a second; a bigger stsz count is damage
VIDEO_EXTS = (".mp4", ".360", ".mov")
NO_GPS_HELP = ("no GPS in this file: HERO12 has no GPS receiver, GPS may have been off (Preferences > GPS), or the "
               "camera never got a fix")


class GPMFError(BadInput):
    pass


# ---- MP4 (ISO BMFF) boxes ------------------------------------------------------------------------------------
def iter_boxes(f, start: int, end: int) -> Iterator[tuple[bytes, int, int]]:
    """(type, payload start, box end) for the boxes in [start, end). 64-bit sizes (size 1 + largesize) and size 0
    ("to the end") are handled. A box running past `end` (a truncated file) is cut at end and ends the walk."""
    pos = start
    while pos + 8 <= end:
        f.seek(pos)
        h = f.read(8)
        if len(h) < 8:
            return
        size, typ = struct.unpack(">I4s", h)
        hdr = 8
        if size == 1:
            big = f.read(8)
            if len(big) < 8:
                return
            size, hdr = struct.unpack(">Q", big)[0], 16
        elif size == 0:
            size = end - pos
        if size < hdr:
            return
        if pos + size > end:
            yield typ, pos + hdr, end
            return
        yield typ, pos + hdr, pos + size
        pos += size


def _read(f, start: int, end: int, limit: int = 64 << 20) -> bytes:
    if end - start > limit:
        raise GPMFError(f"an MP4 table is implausibly large ({end - start} bytes): damaged file?")
    f.seek(start)
    return f.read(end - start)


def _children(f, start: int, end: int) -> dict[bytes, tuple[int, int]]:
    out: dict[bytes, tuple[int, int]] = {}
    for typ, s, e in iter_boxes(f, start, end):
        out.setdefault(typ, (s, e))
    return out


@dataclass
class Track:
    track_id: int = 0
    handler: str = ""                    # hdlr handler_type: 'vide', 'soun', 'meta', 'tmcd'...
    name: str = ""                       # hdlr name, e.g. "\tGoPro MET"
    entry: str = ""                      # first sample description's format: 'gpmd', 'avc1', 'tmcd'...
    timescale: int = 0
    duration: int = 0                    # in timescale units (mdhd)
    sample_size: int = 0                 # stsz: non-zero = every sample has this size
    sizes: array = field(default_factory=lambda: array("I"))
    count: int = 0
    chunks: array = field(default_factory=lambda: array("Q"))      # stco / co64 offsets
    stsc: list = field(default_factory=list)                       # (first_chunk, samples_per_chunk, desc index)
    stts: list = field(default_factory=list)                       # (count, delta)

    @property
    def seconds(self) -> float:
        return self.duration / self.timescale if self.timescale else 0.0

    def samples(self) -> Iterator[tuple[int, int, float, float]]:
        """(file offset, size, start s, duration s) for every sample, in order. stsc runs map chunks to sample
        counts, samples sit back to back inside a chunk, stts gives the durations."""
        ts = self.timescale or 1
        deltas = ((c, d) for c, d in self.stts)
        left, delta = 0, 0
        t = 0
        idx = 0
        count = min(self.count, MAX_SAMPLES)
        nchunks = len(self.chunks)
        runs = list(self.stsc) or [(1, 1, 1)]
        nxt = 1                                   # chunks are numbered from 1; a damaged stsc that goes backwards
        for ri, (first, per, _desc) in enumerate(runs):         # or repeats isn't walked again (no quadratic work)
            last = runs[ri + 1][0] - 1 if ri + 1 < len(runs) else nchunks
            for chunk in range(max(first, nxt), min(last, nchunks) + 1):
                nxt = chunk + 1
                off = self.chunks[chunk - 1]
                for _ in range(per):
                    if idx >= count:
                        return
                    size = self.sample_size or self.sizes[idx]
                    while left == 0:
                        try:
                            left, delta = next(deltas)
                        except StopIteration:
                            left, delta = 1 << 62, delta      # no more stts: repeat the last duration
                    left -= 1
                    yield off, size, t / ts, delta / ts
                    t += delta
                    off += size
                    idx += 1


@dataclass
class Movie:
    path: str
    size: int
    duration: float                      # seconds (mvhd)
    creation: dt.datetime | None         # mvhd creation time (camera clock, usually local time)
    tracks: list[Track]
    udta: dict[str, tuple[int, int]]     # moov/udta children: name -> (payload start, end)

    def telemetry_track(self) -> Track | None:
        for t in self.tracks:
            if t.entry == "gpmd":
                return t
        return None


def _parse_stbl(f, t: Track, s: int, e: int) -> None:
    kids = _children(f, s, e)
    if b"stsd" in kids:
        d = _read(f, *kids[b"stsd"])
        if len(d) >= 16:
            t.entry = d[12:16].decode("latin-1")
    if t.entry != "gpmd":                # only the telemetry track's tables are read (a video's are large)
        return
    if b"stts" in kids:
        d = _read(f, *kids[b"stts"])
        n = struct.unpack_from(">I", d, 4)[0]
        t.stts = [struct.unpack_from(">II", d, 8 + 8 * i) for i in range(min(n, (len(d) - 8) // 8))]
    if b"stsc" in kids:
        d = _read(f, *kids[b"stsc"])
        n = struct.unpack_from(">I", d, 4)[0]
        t.stsc = [struct.unpack_from(">III", d, 8 + 12 * i) for i in range(min(n, (len(d) - 8) // 12))]
    if b"stsz" in kids:
        d = _read(f, *kids[b"stsz"])
        t.sample_size, t.count = struct.unpack_from(">II", d, 4)
        if not t.sample_size:
            a = array("I")
            a.frombytes(d[12:12 + 4 * t.count])
            if struct.pack("=I", 1) != struct.pack(">I", 1):
                a.byteswap()
            t.sizes = a
            t.count = len(a)
    for key, fmt, width in ((b"co64", "Q", 8), (b"stco", "I", 4)):
        if key in kids:
            d = _read(f, *kids[key])
            n = struct.unpack_from(">I", d, 4)[0]
            a = array(fmt)
            a.frombytes(d[8:8 + width * n])
            if struct.pack("=I", 1) != struct.pack(">I", 1):
                a.byteswap()
            t.chunks = array("Q", a)
            break


def _parse_trak(f, s: int, e: int) -> Track:
    t = Track()
    kids = _children(f, s, e)
    if b"tkhd" in kids:
        d = _read(f, *kids[b"tkhd"])
        t.track_id = struct.unpack_from(">I", d, 20 if d[0] == 1 else 12)[0]
    if b"mdia" not in kids:
        return t
    mdia = _children(f, *kids[b"mdia"])
    if b"mdhd" in mdia:
        d = _read(f, *mdia[b"mdhd"])
        if d[0] == 1:
            t.timescale, t.duration = struct.unpack_from(">IQ", d, 20)
        else:
            t.timescale, t.duration = struct.unpack_from(">II", d, 12)
    if b"hdlr" in mdia:
        d = _read(f, *mdia[b"hdlr"])
        t.handler = d[8:12].decode("latin-1")
        t.name = d[24:].split(b"\0", 1)[0].decode("utf-8", "replace")
    if b"minf" in mdia:
        minf = _children(f, *mdia[b"minf"])
        if b"stbl" in minf:
            _parse_stbl(f, t, *minf[b"stbl"])
    return t


def _mac_time(secs: int) -> dt.datetime | None:
    if not secs:
        return None
    try:
        return dt.datetime(1904, 1, 1) + dt.timedelta(seconds=secs)
    except OverflowError:
        return None


def read_movie(f, path: str = "") -> Movie:
    """Parse the box tree of an open binary file (seeks only; the media data is never read)."""
    try:
        return _read_movie(f, path)
    except (struct.error, IndexError, OverflowError) as e:
        raise GPMFError(f"{path or 'file'}: damaged MP4 header ({e})")


def _read_movie(f, path: str) -> Movie:
    f.seek(0, os.SEEK_END)
    size = f.tell()
    moov = None
    for typ, s, e in iter_boxes(f, 0, size):
        if typ == b"moov":
            moov = (s, e)
            break
    if moov is None:
        raise GPMFError(f"{path or 'file'}: not an MP4, or the recording was cut off (no moov box)")
    duration, creation, tracks, udta = 0.0, None, [], {}
    for typ, s, e in iter_boxes(f, *moov):
        if typ == b"mvhd":
            d = _read(f, s, e)
            if d[0] == 1:
                c, _m, ts, du = struct.unpack_from(">QQIQ", d, 4)
            else:
                c, _m, ts, du = struct.unpack_from(">IIII", d, 4)
            duration, creation = (du / ts if ts else 0.0), _mac_time(c)
        elif typ == b"trak":
            tracks.append(_parse_trak(f, s, e))
        elif typ == b"udta":
            for ut, us, ue in iter_boxes(f, s, e):
                udta.setdefault(ut.decode("latin-1"), (us, ue))
    return Movie(path, size, duration, creation, tracks, udta)


def probe(path) -> Movie:
    with open(path, "rb") as f:
        return read_movie(f, str(path))


# ---- GPMF KLV --------------------------------------------------------------------------------------------------
class KLV(NamedTuple):
    key: str
    type: str                            # '' for nested
    size: int                            # structure size
    repeat: int
    data: bytes
    children: list | None


_KEY_RE = re.compile(rb"^[A-Za-z0-9 _]{4}$")


def parse_klv(buf: bytes, start: int = 0, end: int | None = None, depth: int = 0) -> list[KLV]:
    """KLV list of a GPMF buffer. Nested KLVs (type 0) get their children parsed. Stops quietly at garbage or a
    truncated item (a payload cut off at the end of a recording)."""
    end = len(buf) if end is None else end
    out: list[KLV] = []
    pos = start
    while pos + 8 <= end:
        key = buf[pos:pos + 4]
        if key == b"\0\0\0\0":                      # padding
            pos += 4
            continue
        if not _KEY_RE.match(key):
            break
        typ, size, repeat = buf[pos + 4], buf[pos + 5], struct.unpack_from(">H", buf, pos + 6)[0]
        n = size * repeat
        if pos + 8 + n > end:
            break
        data = bytes(buf[pos + 8:pos + 8 + n])
        children = parse_klv(data, 0, n, depth + 1) if typ == 0 and depth < 8 else None
        out.append(KLV(key.decode("latin-1"), chr(typ) if typ else "", size, repeat, data, children))
        pos += 8 + ((n + 3) & ~3)
    return out


_STRUCT = {"b": "b", "B": "B", "d": "d", "f": "f", "j": "q", "J": "Q", "l": "i", "L": "I", "q": "i", "Q": "q",
           "s": "h", "S": "H"}
_SIZES = {"b": 1, "B": 1, "c": 1, "d": 8, "f": 4, "F": 4, "G": 16, "j": 8, "J": 8, "l": 4, "L": 4, "q": 4, "Q": 8,
          "s": 2, "S": 2, "U": 16}


def type_layout(typedef: str) -> list[str]:
    """TYPE string -> one type char per element; 'f[3]L' -> ['f', 'f', 'f', 'L']. A structure is at most 255 bytes
    (8-bit size), so a longer layout can't be right: it is cut off there (a damaged 'f[2000000000]' costs nothing)."""
    out: list[str] = []
    for m in re.finditer(r"([A-Za-z?])(?:\[(\d+)\])?", typedef or ""):
        out += [m[1]] * min(int(m[2] or 1), 256 - len(out))
        if len(out) >= 256:
            break
    return out


def _utc(s: bytes) -> dt.datetime | None:
    """GPSU 'yymmddhhmmss.sss' -> aware UTC datetime."""
    try:
        txt = s.split(b"\0", 1)[0].decode("ascii").strip()
        base = dt.datetime.strptime(txt[:12], "%y%m%d%H%M%S").replace(tzinfo=UTC)
        frac = float("0" + txt[12:]) if len(txt) > 12 else 0.0
        return base + dt.timedelta(seconds=frac)
    except (ValueError, UnicodeDecodeError):
        return None


def _element(ch: str, b: bytes, off: int):
    if ch in _STRUCT:
        v = struct.unpack_from(">" + _STRUCT[ch], b, off)[0]
        return v / 65536.0 if ch == "q" else v / 4294967296.0 if ch == "Q" else v
    raw = b[off:off + _SIZES[ch]]
    if ch == "F":
        return raw.decode("latin-1")
    if ch == "c":
        return raw.decode("latin-1")
    if ch == "U":
        return _utc(raw)
    return raw                                    # G (GUID)


def decode(k: KLV, typedef: str | None = None) -> list:
    """Samples of a KLV. Strings ('c') -> one str per sample; 'U' -> datetimes; numbers -> one tuple per sample
    (size / element size values each); '?' uses typedef (from the stream's TYPE)."""
    if k.children is not None or not k.repeat:
        return []
    if k.type == "c":
        return [k.data[i * k.size:(i + 1) * k.size].split(b"\0", 1)[0].decode("latin-1") for i in range(k.repeat)]
    if k.type == "U":
        return [_utc(k.data[i * k.size:(i + 1) * k.size]) for i in range(k.repeat)]
    layout = type_layout(typedef) if k.type == "?" else None
    if layout:
        width = sum(_SIZES.get(c, 0) for c in layout)
        if not width or width > k.size or any(c not in _SIZES for c in layout):
            return []
    elif k.type in _SIZES:
        layout = [k.type] * max(1, k.size // _SIZES[k.type])
        width = _SIZES[k.type] * len(layout)
    else:
        return []
    rows = []
    for i in range(k.repeat):
        base, off, row = i * k.size, 0, []
        for c in layout:
            row.append(_element(c, k.data, base + off))
            off += _SIZES[c]
        rows.append(tuple(row))
    return rows


def apply_scal(rows: list, scal: list | None) -> list:
    """SCAL is a divisor: one value for every element, or one per element."""
    if not scal or not rows:
        return rows
    divs = [s[0] if isinstance(s, tuple) else s for s in scal]
    if not all(isinstance(d, (int, float)) for d in divs):
        return rows
    out = []
    for r in rows:
        if len(divs) == 1:
            d = divs[0] or 1
            out.append(tuple(v / d if isinstance(v, (int, float)) else v for v in r))
        else:
            out.append(tuple(v / (divs[i] or 1) if i < len(divs) and isinstance(v, (int, float)) else v
                             for i, v in enumerate(r)))
    return out


DEFAULT_TYPES = {"HLMT": "LLLllfFff", "GPS9": "lllllllSS"}     # for a '?' stream without a TYPE
_STICKY = {"STNM", "UNIT", "SIUN", "SCAL", "TYPE", "TSMP", "TIMO", "EMPT", "GPSU", "GPSF", "GPSP", "GPSA", "ORIN",
           "ORIO", "MTRX", "TMPC", "STMP", "RMRK", "DVID", "DVNM"}


@dataclass
class Stream:
    device: str
    key: str                              # the data FourCC: GPS5, GPS9, ACCL, HLMT ...
    name: str                             # STNM
    rows: list                            # scaled samples
    meta: dict                            # sticky values: GPSU, GPSF, GPSP, UNIT, TIMO ...


def streams(buf: bytes) -> list[Stream]:
    """The data streams of one GPMF payload (or of the udta GPMF box). Sticky metadata in a STRM (or loose in a
    DEVC, as the udta box has it) applies to the data KLVs after it."""
    out: list[Stream] = []

    def walk(items: list[KLV], device: str, inherited: dict):
        meta = dict(inherited)
        for k in items:
            if k.children is not None:
                if k.key == "DEVC":
                    walk(k.children, device, {})
                else:                                   # STRM (or any nested container)
                    walk(k.children, meta.get("DVNM", device), meta)
                continue
            if k.key in _STICKY:
                if k.key in ("STNM", "DVNM", "TYPE", "UNIT", "SIUN"):
                    v = decode(k)
                    meta[k.key] = (v[0] if k.key in ("STNM", "DVNM", "TYPE") else v) if v else ""
                    if k.key == "TYPE" and v:
                        meta["TYPE"] = "".join(v) if k.repeat > 1 else v[0]
                elif k.key == "DVID":
                    v = decode(k)
                    meta["DVID"] = (v[0][0] if isinstance(v[0], tuple) else v[0]) if v else None
                elif k.key == "GPSU":
                    v = decode(k) if k.type in ("U", "c") else []
                    meta["GPSU"] = _utc(v[0].encode("latin-1")) if v and isinstance(v[0], str) else (v[0] if v else None)
                elif k.key == "SCAL":
                    meta["SCAL"] = [x for r in decode(k) for x in r]      # 5 samples of 1, or 1 sample of 5
                else:
                    v = decode(k)
                    meta[k.key] = [r[0] if len(r) == 1 else r for r in v] if v else []
                continue
            rows = decode(k, meta.get("TYPE") or DEFAULT_TYPES.get(k.key))
            scal = meta.get("SCAL")
            out.append(Stream(meta.get("DVNM", device), k.key, meta.get("STNM", ""), apply_scal(rows, scal),
                              {kk: vv for kk, vv in meta.items() if kk not in ("SCAL",)}))

    walk(parse_klv(buf), "", {})
    return out


# ---- telemetry -------------------------------------------------------------------------------------------------
class Point(NamedTuple):
    t: float                              # seconds from the start of the recording (video time)
    utc: dt.datetime | None
    lat: float
    lon: float
    ele: float
    speed2d: float                        # m/s
    speed3d: float                        # m/s
    fix: int                              # 0 none, 2 2D, 3 3D (-1 unknown)
    dop: float | None


class Highlight(NamedTuple):
    t: float                              # seconds from the start of the recording
    source: str                           # 'HMMT' (udta, HERO4-7) or 'HLMT' (GPMF, HERO8+)
    kind: str = ""                        # 'MANL' for one pressed on the camera, when the file says so


@dataclass
class Telemetry:
    paths: list[str]
    duration: float                       # seconds (sum over chapters)
    gps: str | None                       # 'GPS9', 'GPS5' or None
    points: list[Point]                   # every GPS sample, unfiltered
    highlights: list[Highlight]
    device: str = ""
    payloads: int = 0
    has_track: bool = True                # the file has a gpmd track at all
    creation: dt.datetime | None = None
    chapter_starts: list[float] = field(default_factory=list)

    @property
    def message(self) -> str:
        if not self.has_track:
            return "no GoPro telemetry track (gpmd) in this file: not a GoPro video, or a model before the HERO5"
        if not self.gps:
            return NO_GPS_HELP
        return ""


def _real(v) -> float | None:
    """A finite number from a decoded value, else None (a damaged TYPE can give text, bytes or NaN)."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    v = float(v)
    return v if math.isfinite(v) else None


def _first(v):
    """The first value of a sticky list ([3] or [(3, ...)]), else None."""
    if not isinstance(v, list) or not v:
        return None
    return v[0][0] if isinstance(v[0], tuple) and v[0] else v[0]


def _gps_points(st: Stream, start: float, dur: float) -> list[Point]:
    rows = st.rows
    n = len(rows)
    if not n:
        return []
    shift = _real(_first(st.meta.get("TIMO"))) or 0.0
    out = []
    if st.key == "GPS9":
        for i, r in enumerate(rows):
            if len(r) < 9:
                continue
            vals = [_real(x) for x in r[:9]]
            if any(x is None for x in vals[:5]):
                continue
            lat, lon, alt, s2, s3, days, secs, dop, fix = vals
            try:
                utc = EPOCH_2000 + dt.timedelta(days=days, seconds=secs)
            except (OverflowError, ValueError, TypeError):
                utc = None
            out.append(Point(start + dur * i / n - shift, utc, lat, lon, alt, s2, s3,
                             int(fix) if fix is not None else -1, dop))
        return out
    gpsu = st.meta.get("GPSU")
    fix = _real(_first(st.meta.get("GPSF")))
    fix = int(fix) if fix is not None else -1
    dop = _real(_first(st.meta.get("GPSP")))
    dop = dop / 100.0 if dop is not None else None
    for i, r in enumerate(rows):
        if len(r) < 5:
            continue
        vals = [_real(x) for x in r[:5]]
        if any(x is None for x in vals):
            continue
        utc = gpsu + dt.timedelta(seconds=dur * i / n) if isinstance(gpsu, dt.datetime) else None
        out.append(Point(start + dur * i / n - shift, utc, *vals, fix, dop))
    return out


def _hlmt(st: Stream, offset: float) -> list[Highlight]:
    out = []
    for r in st.rows:
        if not r:
            continue
        ms = _real(r[0]) or (_real(r[2]) if len(r) > 2 else None)
        if ms is None or ms <= 0:
            continue
        kind = next((v for v in r if isinstance(v, str)), "")
        out.append(Highlight(offset + ms / 1000.0, "HLMT", kind.strip("\0 ")))
    return out


def _udta_highlights(f, movie: Movie) -> list[Highlight]:
    out: list[Highlight] = []
    if "HMMT" in movie.udta:
        d = _read(f, *movie.udta["HMMT"], limit=1 << 16)
        if len(d) >= 4:
            n = min(struct.unpack_from(">I", d, 0)[0], 100, (len(d) - 4) // 4)
            for i in range(n):
                ms = struct.unpack_from(">I", d, 4 + 4 * i)[0]
                if ms:
                    out.append(Highlight(ms / 1000.0, "HMMT"))
    if "GPMF" in movie.udta:
        d = _read(f, *movie.udta["GPMF"], limit=4 << 20)
        for st in streams(d):
            if st.key == "HLMT":
                out += _hlmt(st, 0.0)
    return out


def _dedupe(hs: Iterable[Highlight]) -> list[Highlight]:
    seen, out = set(), []
    for h in sorted(hs, key=lambda h: (h.t, h.source)):
        k = round(h.t, 2)
        if k not in seen:
            seen.add(k)
            out.append(h)
    return out


def read_telemetry(path, *, cancel: Callable[[], bool] | None = None) -> Telemetry:
    """GPS points (unfiltered) and HiLights of one file. Raises GPMFError for a file that isn't an MP4."""
    path = str(path)
    with open(path, "rb") as f:
        movie = read_movie(f, path)
        tr = movie.telemetry_track()
        highlights = _udta_highlights(f, movie)
        tel = Telemetry([path], movie.duration or (tr.seconds if tr else 0.0), None, [], [], has_track=tr is not None,
                        creation=movie.creation, chapter_starts=[0.0])
        if tr is None:
            tel.highlights = _dedupe(highlights)
            return tel
        by_kind: dict[str, list[Point]] = {"GPS9": [], "GPS5": []}
        for off, size, start, dur in tr.samples():
            if cancel and cancel():
                raise GPMFError("cancelled")
            if size <= 0 or size > MAX_PAYLOAD or off + size > movie.size:
                continue
            f.seek(off)
            buf = f.read(size)
            tel.payloads += 1
            try:
                for st in streams(buf):
                    if st.key in by_kind:
                        by_kind[st.key] += _gps_points(st, start, dur)
                        tel.device = tel.device or st.device
                    elif st.key == "HLMT":
                        highlights += _hlmt(st, 0.0)
            except (struct.error, ValueError, TypeError, IndexError, OverflowError):
                continue                          # one damaged payload: skip it, keep the rest of the track
        for kind in ("GPS9", "GPS5"):
            if by_kind[kind]:
                tel.gps, tel.points = kind, by_kind[kind]
                break
        tel.highlights = _dedupe(highlights)
        if not tel.duration:
            tel.duration = tr.seconds
    return tel


def read_recording(paths: list, *, cancel: Callable[[], bool] | None = None) -> Telemetry:
    """Chapters of one recording, in order, as one Telemetry: video times and HiLights continue from chapter to
    chapter (each offset by the durations before it), so the GPX is one continuous track."""
    paths = [str(p) for p in paths]
    if not paths:
        raise GPMFError("no files given")
    total = None
    for p in paths:
        tel = read_telemetry(p, cancel=cancel)
        if total is None:
            total = tel
            continue
        off = total.duration
        total.paths.append(p)
        total.chapter_starts.append(off)
        total.points += [pt._replace(t=pt.t + off) for pt in tel.points]
        total.highlights = _dedupe(total.highlights + [h._replace(t=h.t + off) for h in tel.highlights])
        total.duration += tel.duration
        total.payloads += tel.payloads
        total.has_track = total.has_track or tel.has_track
        total.gps = total.gps or tel.gps
        total.device = total.device or tel.device
    return total


# ---- filters, summary ------------------------------------------------------------------------------------------
def filter_points(points: Iterable[Point], max_dop: float | None = DEFAULT_MAX_DOP) -> list[Point]:
    """Drop points without a fix (GPSF / GPS9 fix 0 or 1), with DOP above max_dop (None: no DOP limit), and the
    0,0 positions a receiver reports before its first fix. Unknown fix (-1) or DOP (None) is kept."""
    out = []
    for p in points:
        if 0 <= p.fix < 2:
            continue
        if max_dop is not None and p.dop is not None and p.dop > max_dop:
            continue
        if abs(p.lat) < 1e-9 and abs(p.lon) < 1e-9:
            continue
        if not (-90 <= p.lat <= 90 and -180 <= p.lon <= 180):
            continue
        out.append(p)
    return out


def haversine(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in metres (mean Earth radius 6371008.8 m)."""
    r = 6371008.8
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))


def summary(points: list[Point]) -> dict:
    """Start/end (UTC), number of points, distance (haversine, m), max 2D/3D speed (m/s, as the GPS reports it)."""
    if not points:
        return {"points": 0, "start": None, "end": None, "duration_s": 0.0, "distance_m": 0.0,
                "max_speed_mps": 0.0, "max_speed3d_mps": 0.0}
    dist = sum(haversine(a.lat, a.lon, b.lat, b.lon) for a, b in zip(points, points[1:]))
    times = [p.utc for p in points if p.utc]
    start, end = (min(times), max(times)) if times else (None, None)
    return {"points": len(points), "start": _iso(start) if start else None, "end": _iso(end) if end else None,
            "duration_s": round((end - start).total_seconds() if times else points[-1].t - points[0].t, 3),
            "distance_m": round(dist, 1), "max_speed_mps": round(max(p.speed2d for p in points), 3),
            "max_speed3d_mps": round(max(p.speed3d for p in points), 3)}


# ---- output ----------------------------------------------------------------------------------------------------
def _iso(t: dt.datetime) -> str:
    t = t.astimezone(UTC) if t.tzinfo else t
    return t.strftime("%Y-%m-%dT%H:%M:%S") + f".{t.microsecond // 1000:03d}Z"


def _num(v: float, digits: int) -> str:
    s = f"{v:.{digits}f}"
    return s.rstrip("0").rstrip(".") if "." in s else s


def hilight_waypoints(tel: Telemetry, points: list[Point]) -> list[tuple[str, Point]]:
    """A waypoint per HiLight at the nearest GPS point in video time (a GPX waypoint needs a position, so
    HiLights in a file without GPS give none)."""
    if not points:
        return []
    out, j = [], 0
    for n, h in enumerate(sorted(tel.highlights), 1):
        while j + 1 < len(points) and abs(points[j + 1].t - h.t) <= abs(points[j].t - h.t):
            j += 1
        out.append((f"HiLight {n} ({fmt_time(h.t)})", points[j]))
    return out


def gpx(tracks: list[tuple[str, list[Point]]], waypoints: list[tuple[str, Point]] = (), *, gap_s: float = 60.0) -> str:
    """GPX 1.1 (https://www.topografix.com/GPX/1/1/): one <trk> per (name, points); a new <trkseg> after a gap of
    more than gap_s seconds without a usable point (lost fix)."""
    lines = ['<?xml version="1.0" encoding="UTF-8"?>',
             '<gpx version="1.1" creator="Gadgetry" xmlns="http://www.topografix.com/GPX/1/1" '
             'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
             'xsi:schemaLocation="http://www.topografix.com/GPX/1/1 http://www.topografix.com/GPX/1/1/gpx.xsd">']
    times = [p.utc for _n, pts in tracks for p in pts if p.utc]
    if times:
        lines.append(f"  <metadata><time>{_iso(min(times))}</time></metadata>")

    def pt(tag: str, p: Point, indent: str, name: str = "") -> str:
        inner = f"<ele>{_num(p.ele, 3)}</ele>" + (f"<time>{_iso(p.utc)}</time>" if p.utc else "")
        inner += f"<name>{escape(name)}</name>" if name else ""
        if p.fix in (2, 3):
            inner += f"<fix>{p.fix}d</fix>"
        if p.dop is not None:
            inner += f"<pdop>{_num(p.dop, 2)}</pdop>"
        return f'{indent}<{tag} lat="{p.lat:.7f}" lon="{p.lon:.7f}">{inner}</{tag}>'

    for name, p in waypoints:
        lines.append(pt("wpt", p, "  ", name))
    for name, pts in tracks:
        lines.append(f"  <trk><name>{escape(name)}</name>")
        lines.append("    <trkseg>")
        prev = None
        for p in pts:
            if prev is not None and p.t - prev.t > gap_s:
                lines.append("    </trkseg>")
                lines.append("    <trkseg>")
            lines.append(pt("trkpt", p, "      "))
            prev = p
        lines.append("    </trkseg>")
        lines.append("  </trk>")
    lines.append("</gpx>")
    return "\n".join(lines) + "\n"


def write_gpx(path, tracks: list[tuple[str, list[Point]]], waypoints: list[tuple[str, Point]] = ()) -> Path:
    return write_text(Path(path), gpx(tracks, waypoints))


CSV_HEADER = ("time_utc", "video_s", "lat", "lon", "ele_m", "speed2d_mps", "speed3d_mps", "speed2d_kmh", "fix", "dop")


def csv_text(points: list[Point]) -> str:
    rows = [",".join(CSV_HEADER)]
    for p in points:
        rows.append(",".join([_iso(p.utc) if p.utc else "", f"{p.t:.3f}", f"{p.lat:.7f}", f"{p.lon:.7f}",
                              f"{p.ele:.3f}", f"{p.speed2d:.3f}", f"{p.speed3d:.3f}", f"{p.speed2d * 3.6:.2f}",
                              str(p.fix), "" if p.dop is None else f"{p.dop:.2f}"]))
    return "\n".join(rows) + "\n"


def fmt_time(s: float) -> str:
    ms = int(round(s * 1000))
    h, rem = divmod(ms, 3600000)
    m, rem = divmod(rem, 60000)
    return f"{h}:{m:02d}:{rem // 1000:02d}.{rem % 1000:03d}"


def ffmetadata(highlights: list[Highlight], duration: float) -> str:
    """An FFMETADATA1 chapter list (https://ffmpeg.org/ffmpeg-formats.html#Metadata-1): one chapter from each
    HiLight to the next (the first from 0 when the first HiLight isn't at the start). Use it with
    `ffmpeg -i video.MP4 -i chapters.txt -map 0 -map_chapters 1 -c copy out.MP4`."""
    marks = sorted({max(0, int(round(h.t * 1000))) for h in highlights})
    end_ms = max(int(round(duration * 1000)), (marks[-1] + 1) if marks else 0)
    starts = ([0] if marks and marks[0] > 0 else []) + marks
    lines = [";FFMETADATA1"]
    for i, s in enumerate(starts):
        e = starts[i + 1] if i + 1 < len(starts) else end_ms
        if e <= s:
            continue
        title = "Start" if (i == 0 and s == 0 and s not in marks) else f"HiLight {marks.index(s) + 1}"
        lines += ["[CHAPTER]", "TIMEBASE=1/1000", f"START={s}", f"END={e}", f"title={title}"]
    return "\n".join(lines) + "\n"


def write_text(path: Path, s: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name("." + path.name + ".tmp")
    tmp.write_text(s, encoding="utf-8", newline="\n")
    tmp.replace(path)
    return path


# ---- one call for the CLI and the GUI --------------------------------------------------------------------------
def export_recording(paths: list, out_gpx, *, max_dop: float | None = DEFAULT_MAX_DOP, csv: bool = False,
                     hilights: bool = False, name: str = "", ctx: Ctx | None = None, overwrite: bool = False) -> dict:
    """Chapters of one recording -> one GPX (+ CSV next to it). Result dict: status 'written' | 'no-gps' |
    'no-telemetry' | 'no-fix' | 'exists' | 'dry-run', gpx/csv paths, summary, highlights (s), message."""
    ctx = ctx or Ctx(log=lambda m: None)
    out_gpx = Path(out_gpx)
    out_csv = out_gpx.with_suffix(".csv")
    name = name or Path(str(paths[0])).stem
    res = {"recording": name, "chapters": [str(p) for p in paths], "gpx": str(out_gpx),
           "csv": str(out_csv) if csv else None, "status": "", "summary": None, "highlights": [], "message": ""}
    tel = read_recording(paths, cancel=ctx.cancelled)
    res["highlights"] = [round(h.t, 3) for h in tel.highlights]
    res["gps"] = tel.gps
    if not tel.has_track or not tel.gps:
        res["status"], res["message"] = ("no-telemetry" if not tel.has_track else "no-gps"), tel.message
        return res
    pts = filter_points(tel.points, max_dop)
    res["summary"] = summary(pts)
    res["dropped"] = len(tel.points) - len(pts)
    if not pts:
        res["status"] = "no-fix"
        res["message"] = (f"{len(tel.points)} GPS samples, but none with a fix"
                          + (f" and DOP <= {max_dop}" if max_dop is not None else "") + ": nothing to write")
        return res
    targets = [out_gpx] + ([out_csv] if csv else [])
    if not overwrite and any(t.exists() for t in targets):
        res["status"] = "exists"
        res["message"] = f"{next(t for t in targets if t.exists())} already exists (not overwritten)"
        return res
    if ctx.dry_run:
        res["status"] = "dry-run"
        ctx.log(f"[dry-run] would write {out_gpx}" + (f" and {out_csv}" if csv else ""))
        return res
    wpts = hilight_waypoints(tel, pts) if hilights else []
    write_gpx(out_gpx, [(name, pts)], wpts)
    if csv:
        write_text(out_csv, csv_text(pts))
    res["status"] = "written"
    ctx.log(f"wrote {out_gpx} ({len(pts)} points)" + (f" and {out_csv}" if csv else ""))
    return res


def export_gpx_for(paths: Iterable, dest=None, *, max_dop: float | None = DEFAULT_MAX_DOP, csv: bool = False,
                   hilights: bool = True, ctx: Ctx | None = None, overwrite: bool = False) -> list[dict]:
    """After an import: the GoPro videos among `paths` (any files; others are ignored) are grouped into
    recordings (chapters.group) and each gets `<first chapter stem>.gpx` in `dest` (default: next to its first
    chapter). Recordings with a missing chapter are still exported (what's there, in order). Never raises for one
    bad file: its result has status 'error' and the reason. See export_recording for the result dicts."""
    from . import chapters
    ctx = ctx or Ctx(log=lambda m: None)
    results = []
    recs = chapters.group(paths)
    for rec in recs:
        if ctx.cancelled():
            break
        files = [c.path for c in rec.chapters]
        out = Path(dest) if dest else files[0].parent
        try:
            r = export_recording(files, out / (files[0].stem + ".gpx"), max_dop=max_dop, csv=csv, hilights=hilights,
                                 name=rec.name, ctx=ctx, overwrite=overwrite)
        except (OSError, GPMFError) as e:
            r = {"recording": rec.name, "chapters": [str(p) for p in files], "status": "error", "message": str(e)}
        if rec.missing:
            r["message"] = (r.get("message") or "") + (" " if r.get("message") else "") + rec.gap_message()
        results.append(r)
    return results
