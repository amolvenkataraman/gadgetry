"""GPMF telemetry (gpmf.py) on MP4 files synthesized byte by byte here: no camera files, no downloads.

The builder below writes just enough ISO BMFF (ISO/IEC 14496-12) for gpmf.py, ffprobe and ffmpeg: ftyp, mdat, and a
moov with a 'meta' track whose sample entry is 'gpmd' (GoPro's layout, gpmf-parser README "MP4 Implementation"),
optionally a tiny PNG video track (so ffmpeg can concatenate it) and a 'tmcd' timecode track, 64-bit box sizes and
co64. GPMF payloads are KLV per the gpmf-parser README "GPMF Data Format". test_chapters imports the builder.
"""
from __future__ import annotations

import datetime as dt
import io
import math
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from harness import PKG, SCRATCH, tiny_png

import test_gopro  # noqa: F401  (installs the guard: camera requests may only go to 127.0.0.1)

from gadgetry.library import gpmf

# ---- GPMF KLV --------------------------------------------------------------------------------------------------
_FMT = {"q": "i", "b": "b", "B": "B", "c": "c", "d": "d", "f": "f", "F": "4s", "j": "q", "J": "Q", "l": "i", "L": "I",
        "s": "h", "S": "H", "U": "16s"}


def klv(key: str, typ: str, size: int, repeat: int, payload: bytes) -> bytes:
    """One KLV: FourCC, type char, structure size, repeat, then the payload padded to 32 bits."""
    assert len(payload) == size * repeat, (key, len(payload), size, repeat)
    head = key.encode() + (typ.encode() if typ else b"\0") + struct.pack(">BH", size, repeat)
    return head + payload + b"\0" * (-len(payload) % 4)


def nest(key: str, *children: bytes) -> bytes:
    body = b"".join(children)
    return klv(key, "", 4, len(body) // 4, body) if len(body) >= 65536 else klv(key, "", 1, len(body), body)


def values(key: str, typ: str, rows) -> bytes:
    """rows: a list of samples, each a tuple of numbers of type typ (one type char for every element)."""
    rows = [r if isinstance(r, (tuple, list)) else (r,) for r in rows]
    n = len(rows[0])
    data = b"".join(struct.pack(">" + _FMT[typ] * n, *r) for r in rows)
    return klv(key, typ, struct.calcsize(">" + _FMT[typ] * n), len(rows), data)


def text(key: str, s: str | bytes) -> bytes:
    b = s.encode() if isinstance(s, str) else s
    return klv(key, "c", len(b), 1, b) if b else klv(key, "c", 0, 0, b"")


def complex_(key: str, typedef: str, rows) -> bytes:
    """A '?' KLV whose layout comes from a preceding TYPE (typedef: one char per element, no brackets)."""
    fmt = ">" + "".join(_FMT[c] for c in typedef)
    data = b"".join(struct.pack(fmt, *r) for r in rows)
    return klv(key, "?", struct.calcsize(fmt), len(rows), data)


def gpsu(when: dt.datetime) -> bytes:
    return klv("GPSU", "U", 16, 1, when.strftime("%y%m%d%H%M%S.").encode() + f"{when.microsecond // 1000:03d}".encode())


def gps5_payload(points, when: dt.datetime | None, fix=3, dop=1.5, tsmp=0, typ_u=True) -> bytes:
    """One second of HERO5-10 GPS: points = [(lat, lon, alt, speed2d, speed3d), ...] in degrees, m, m/s."""
    scal = (10000000, 10000000, 1000, 1000, 100)
    rows = [tuple(round(v * s) for v, s in zip(p, scal)) for p in points]
    strm = [values("TSMP", "L", [tsmp + len(points)]), text("STNM", "GPS (Lat., Long., Alt., 2D speed, 3D speed)"),
            klv("UNIT", "c", 3, 5, b"degdegm\0\0m/sm/s"), values("GPSF", "L", [fix])]
    if when is not None:
        strm.append(gpsu(when) if typ_u else klv("GPSU", "c", 16, 1, when.strftime("%y%m%d%H%M%S.000").encode()))
    strm += [values("GPSP", "S", [round(dop * 100)]), values("SCAL", "l", [(s,) for s in scal]),
             values("GPS5", "l", rows) if rows else klv("GPS5", "l", 20, 0, b"")]
    return nest("DEVC", values("DVID", "L", [1]), text("DVNM", "Camera"), nest("STRM", *strm))


GPS9_SCAL = (10000000, 10000000, 1000, 1000, 100, 1, 1000, 100, 1)


def gps9_payload(points) -> bytes:
    """HERO11+/HERO13 GPS9 rows: (lat, lon, alt, s2d, s3d, when: datetime, dop, fix)."""
    rows = []
    epoch = dt.datetime(2000, 1, 1, tzinfo=dt.timezone.utc)
    for lat, lon, alt, s2, s3, when, dop, fix in points:
        delta = when - epoch
        secs = delta.seconds + delta.microseconds / 1e6
        rows.append((round(lat * 1e7), round(lon * 1e7), round(alt * 1000), round(s2 * 1000), round(s3 * 100),
                     delta.days, round(secs * 1000), round(dop * 100), fix))
    strm = [values("TSMP", "L", [len(points)]), text("STNM", "GPS (Lat., Long., Alt., 2D, 3D, days, secs, DOP, fix)"),
            text("TYPE", "lllllllSS"), values("SCAL", "l", [(s,) for s in GPS9_SCAL]),
            complex_("GPS9", "lllllllSS", rows) if rows else klv("GPS9", "?", 32, 0, b"")]
    return nest("DEVC", values("DVID", "L", [1]), text("DVNM", "HERO13 Black"), nest("STRM", *strm))


def accl_payload(n=200) -> bytes:
    """A non-GPS stream (what a HERO12 has instead of GPS)."""
    return nest("DEVC", values("DVID", "L", [1]), text("DVNM", "HERO12 Black"),
                nest("STRM", values("TSMP", "L", [n]), text("STNM", "Accelerometer"), values("SCAL", "s", [418]),
                     values("ACCL", "s", [(1, 2, 3)] * n)))


def hlmt_gpmf(times_ms) -> bytes:
    """moov/udta/GPMF as HERO8+ write it: global settings, then DEVC DVID=HLMT 'Highlights' with complex HLMT rows
    (time, in, out, lat, lon, alt, type, confidence, score) typed LLLllfFff."""
    rows = [(t, t, t, 0, 0, 0.0, b"MANL", 100.0, 100.0) for t in times_ms]
    settings = nest("DEVC", values("DVID", "L", [1]), text("DVNM", "Video Global Settings"), text("FMWR", "H22.01.02.32.00"))
    return box("GPMF", settings
            + nest("DEVC", klv("DVID", "F", 4, 1, b"HLMT"), text("DVNM", "Highlights"),
                   text("TYPE", "LLLllfFff"), values("SCAL", "l", [(1,), (1,), (1,), (1,), (1,), (1,), (1,), (1,), (1,)]),
                   complex_("HLMT", "LLLllfFff", rows)))


# ---- MP4 boxes ---------------------------------------------------------------------------------------------------
def box(typ: str, *payload: bytes, large: bool = False) -> bytes:
    body = b"".join(payload)
    if large:
        return struct.pack(">I4sQ", 1, typ.encode(), len(body) + 16) + body
    return struct.pack(">I4s", len(body) + 8, typ.encode()) + body


def fbox(typ: str, version: int, flags: int, *payload: bytes) -> bytes:
    return box(typ, struct.pack(">I", (version << 24) | flags), *payload)


MATRIX = struct.pack(">9I", 0x10000, 0, 0, 0, 0x10000, 0, 0, 0, 0x40000000)
MAC_EPOCH = 2082844800                                       # seconds from 1904-01-01 to 1970-01-01


def _stbl(entry: bytes, durations: list[int], sizes: list[int], offsets: list[int], co64: bool,
          per_chunk: int = 1) -> bytes:
    stts, run = [], None
    for d in durations:
        if run and run[1] == d:
            run[0] += 1
        else:
            run = [1, d]
            stts.append(run)
    chunks = [offsets[i] for i in range(0, len(offsets), per_chunk)]
    stsc = [(1, per_chunk, 1)]
    if len(offsets) % per_chunk:
        stsc.append((len(chunks), len(offsets) % per_chunk, 1))
    return box("stbl",
               fbox("stsd", 0, 0, struct.pack(">I", 1), entry),
               fbox("stts", 0, 0, struct.pack(">I", len(stts)), *(struct.pack(">II", *r) for r in stts)),
               fbox("stsc", 0, 0, struct.pack(">I", len(stsc)), *(struct.pack(">III", *r) for r in stsc)),
               fbox("stsz", 0, 0, struct.pack(">II", 0, len(sizes)), *(struct.pack(">I", s) for s in sizes)),
               fbox("co64" if co64 else "stco", 0, 0, struct.pack(">I", len(chunks)),
                    *(struct.pack(">Q" if co64 else ">I", o) for o in chunks)))


def _trak(track_id: int, handler: str, name: str, entry: bytes, timescale: int, durations, sizes, offsets,
          co64=False, wh=(0, 0), per_chunk=1, created=0) -> bytes:
    dur = sum(durations)
    mhd = (fbox("vmhd", 0, 1, b"\0" * 8) if handler == "vide"
           else box("gmhd", fbox("gmin", 0, 0, struct.pack(">H6sH", 0x40, b"\x80\0\x80\0\x80\0", 0), b"\0\0")))
    return box("trak",
               fbox("tkhd", 0, 3, struct.pack(">IIIII8sHHHH", created, created, track_id, 0, dur * 1000 // timescale,
                                              b"\0" * 8, 0, 0, 0, 0), MATRIX, struct.pack(">II", wh[0] << 16, wh[1] << 16)),
               box("mdia",
                   fbox("mdhd", 0, 0, struct.pack(">IIIIHH", created, created, timescale, dur, 0x55C4, 0)),
                   fbox("hdlr", 0, 0, struct.pack(">I4s12s", 0, handler.encode(), b""), name.encode() + b"\0"),
                   box("minf", mhd,
                       box("dinf", fbox("dref", 0, 0, struct.pack(">I", 1), fbox("url ", 0, 1))),
                       _stbl(entry, durations, sizes, offsets, co64, per_chunk))))


def gpmd_entry() -> bytes:
    return box("gpmd", b"\0" * 6 + struct.pack(">H", 1) + b"\0" * 4)


def png_entry(w=1, h=1) -> bytes:
    return box("png ", b"\0" * 6 + struct.pack(">H", 1) + b"\0" * 16 + struct.pack(">HHIII", w, h, 0x480000, 0x480000, 0)
               + struct.pack(">H", 1) + b"\0" * 32 + struct.pack(">Hh", 24, -1))


def tmcd_entry(fps=30) -> bytes:
    return box("tmcd", b"\0" * 6 + struct.pack(">H", 1) + struct.pack(">IIIIBB", 0, 0, fps * 100, 100, fps, 0))


def build_mp4(path, payloads: list[bytes], *, sample_ms: int = 1000, timescale: int = 1000, large: bool = False,
              sparse_gap: int = 0, udta: bytes = b"", video: bool = False, tmcd: bool = False, created: dt.datetime | None
              = None, durations: list[int] | None = None, per_chunk: int = 1, gpmd: bool = True) -> Path:
    """Write an MP4 whose 'meta'/'gpmd' track holds `payloads` (one GPMF payload per sample, sample_ms each).
    large: 64-bit mdat size and co64 chunk offsets; sparse_gap: that many bytes of hole before the samples (a
    multi-GB mdat that costs no disk space). video: a 30 fps PNG track as long as the telemetry; tmcd: a timecode
    track (GoPro files have one). Returns the path."""
    path = Path(path)
    created_s = int((created or dt.datetime(2024, 5, 1, 10, 0)).timestamp()) + MAC_EPOCH
    ftyp = box("ftyp", b"mp41", struct.pack(">I", 0), b"mp41isom")
    durations = durations or [sample_ms * timescale // 1000] * len(payloads)
    png = tiny_png()
    frames = (sum(durations) * 30 // timescale) if video else 0
    hdr = 16 if large else 8
    pos = len(ftyp) + hdr + sparse_gap
    gpmd_off, chunks = [], []
    for p in payloads:
        gpmd_off.append(pos)
        chunks.append(p)
        pos += len(p)
    vid_off = []
    for _ in range(frames):
        vid_off.append(pos)
        chunks.append(png)
        pos += len(png)
    tm_off = None
    if tmcd:
        tm_off = pos
        chunks.append(struct.pack(">I", 0))
        pos += 4
    mdat_len = pos - len(ftyp)
    traks, tid = [], 1
    if video:
        traks.append(_trak(tid, "vide", "\tGoPro AVC  ", png_entry(), 30, [1] * frames, [len(png)] * frames, vid_off,
                           co64=large, wh=(1, 1), created=created_s))
        tid += 1
    if tmcd:
        traks.append(_trak(tid, "tmcd", "\tGoPro TCD  ", tmcd_entry(), 30, [frames or 30], [4], [tm_off], co64=large,
                           created=created_s))
        tid += 1
    if gpmd:
        traks.append(_trak(tid, "meta", "\tGoPro MET  ", gpmd_entry(), timescale, durations,
                           [len(p) for p in payloads], gpmd_off, co64=large, per_chunk=per_chunk, created=created_s))
    mvhd = fbox("mvhd", 0, 0, struct.pack(">IIIII", created_s, created_s, 1000, sum(durations) * 1000 // timescale,
                                          0x10000), struct.pack(">H10s", 0x100, b""), MATRIX, b"\0" * 24,
                struct.pack(">I", tid + 1))
    moov = box("moov", mvhd, *traks, box("udta", udta) if udta else b"")
    with open(path, "wb") as f:
        f.write(ftyp)
        f.write(struct.pack(">I4sQ", 1, b"mdat", mdat_len) if large else struct.pack(">I4s", mdat_len, b"mdat"))
        if sparse_gap:
            f.seek(sparse_gap, 1)
        for c in chunks:
            f.write(c)
        f.write(moov)
    return path


def hmmt_box(times_ms) -> bytes:
    """moov/udta/HMMT (HERO4-7): a 32-bit count, then that many 32-bit times in ms (VLC's MP4_ReadBox_HMMT)."""
    return box("HMMT", struct.pack(">I", len(times_ms)), *(struct.pack(">I", t) for t in times_ms))


def track(n_seconds: int, start: dt.datetime, lat0=46.0, lon0=7.0, hz=10, step_m=2.0):
    """A straight walk north: hz points a second, step_m metres apart. -> [[(lat, lon, alt, s2d, s3d), ...] per s]."""
    out = []
    for s in range(n_seconds):
        sec = []
        for i in range(hz):
            k = s * hz + i
            sec.append((lat0 + k * step_m / 111195.0, lon0, 500.0 + k * 0.1, step_m * hz, step_m * hz))
        out.append(sec)
    return out


T0 = dt.datetime(2024, 5, 1, 10, 0, tzinfo=dt.timezone.utc)
HAS_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def gps5_file(path, seconds=3, start=T0, lat0=46.0, **kw) -> Path:
    tr = track(seconds, start, lat0=lat0)
    return build_mp4(path, [gps5_payload(tr[i], start + dt.timedelta(seconds=i)) for i in range(seconds)], **kw)


class Scratch(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="gpmf-", dir=SCRATCH))

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)


class KlvTest(unittest.TestCase):
    def test_alignment_nesting_and_types(self):
        buf = nest("DEVC", text("DVNM", "Cam"), nest("STRM", klv("UNIT", "c", 3, 1, b"m/s"), values("TMPC", "f", [21.5]),
                                                 values("QQQQ", "q", [0x18000]), gpsu(T0)))
        items = gpmf.parse_klv(buf)
        self.assertEqual([k.key for k in items], ["DEVC"])
        dvnm, strm = items[0].children
        self.assertEqual(gpmf.decode(dvnm), ["Cam"])
        self.assertEqual([k.key for k in strm.children], ["UNIT", "TMPC", "QQQQ", "GPSU"])  # 3-byte UNIT padded to 4
        self.assertEqual(gpmf.decode(strm.children[1]), [(21.5,)])
        self.assertEqual(gpmf.decode(strm.children[2]), [(1.5,)])                              # Q15.16
        self.assertEqual(gpmf.decode(strm.children[3]), [T0])
        self.assertEqual(gpmf.type_layout("f[3]Ls"), ["f", "f", "f", "L", "s"])

    def test_truncated_and_garbage_stop_quietly(self):
        buf = nest("DEVC", values("TSMP", "L", [5]))
        self.assertEqual(gpmf.parse_klv(buf[:-2]), [])
        self.assertEqual(len(gpmf.parse_klv(buf + b"\xff\xfe junk")), 1)

    def test_scal_one_value_or_one_per_element(self):
        self.assertEqual(gpmf.apply_scal([(10, 20)], [10]), [(1.0, 2.0)])
        self.assertEqual(gpmf.apply_scal([(10, 20)], [10, 4]), [(1.0, 5.0)])
        st = gpmf.streams(nest("DEVC", nest("STRM", values("SCAL", "l", [(100, 10)]), values("XYZW", "l", [(500, 30)]))))
        self.assertEqual(st[0].rows, [(5.0, 3.0)])                         # SCAL packed as one 2-value sample


class Gps5Test(Scratch):
    def test_scal_values_and_time_interpolation(self):
        f = gps5_file(self.dir / "GX010001.MP4", seconds=3)
        tel = gpmf.read_telemetry(f)
        self.assertEqual(tel.gps, "GPS5")
        self.assertEqual(tel.device, "Camera")
        self.assertEqual(len(tel.points), 30)
        self.assertAlmostEqual(tel.duration, 3.0)
        p = tel.points[13]                                              # payload 1, sample 3 of 10
        exp = track(3, T0)[1][3]
        self.assertAlmostEqual(p.lat, exp[0], places=7)
        self.assertAlmostEqual(p.lon, 7.0, places=7)
        self.assertAlmostEqual(p.ele, exp[2], places=3)
        self.assertAlmostEqual(p.speed2d, 20.0)
        self.assertAlmostEqual(p.t, 1.3, places=6)
        self.assertEqual(p.utc, T0 + dt.timedelta(seconds=1.3))
        self.assertEqual((p.fix, p.dop), (3, 1.5))
        self.assertEqual([round(q.t, 3) for q in tel.points[:3]], [0.0, 0.1, 0.2])

    def test_payload_durations_from_stts_not_assumed(self):
        """Uneven payloads (1001 ms and 999 ms): sample times follow stts."""
        tr = track(2, T0)
        f = build_mp4(self.dir / "a.MP4", [gps5_payload(tr[0], T0), gps5_payload(tr[1], T0 + dt.timedelta(seconds=1.001))],
                      timescale=1000, durations=[1001, 999])
        tel = gpmf.read_telemetry(f)
        self.assertAlmostEqual(tel.points[10].t, 1.001, places=6)
        self.assertAlmostEqual(tel.points[15].t, 1.001 + 0.4995, places=6)

    def test_hero5_gpsu_as_c_and_multi_sample_chunks(self):
        tr = track(5, T0)
        f = build_mp4(self.dir / "b.MP4", [gps5_payload(tr[i], T0 + dt.timedelta(seconds=i), typ_u=False) for i in range(5)],
                      per_chunk=2)
        tel = gpmf.read_telemetry(f)
        self.assertEqual(len(tel.points), 50)
        self.assertEqual(tel.points[40].utc, T0 + dt.timedelta(seconds=4))
        self.assertAlmostEqual(tel.points[49].lat, tr[4][9][0], places=7)

    def test_fix_and_dop_filter(self):
        tr = track(4, T0)
        pl = [gps5_payload(tr[0], T0, fix=3, dop=1.2), gps5_payload(tr[1], T0 + dt.timedelta(seconds=1), fix=0),
              gps5_payload(tr[2], T0 + dt.timedelta(seconds=2), fix=2, dop=7.5),
              gps5_payload(tr[3], T0 + dt.timedelta(seconds=3), fix=3, dop=4.99)]
        tel = gpmf.read_telemetry(build_mp4(self.dir / "c.MP4", pl))
        self.assertEqual(len(tel.points), 40)
        kept = gpmf.filter_points(tel.points)                               # default max DOP 5.0
        self.assertEqual([round(p.t) for p in kept[::10]], [0, 3])
        self.assertEqual(len(gpmf.filter_points(tel.points, max_dop=10)), 30)  # the 2D fix at DOP 7.5 now passes
        self.assertEqual(len(gpmf.filter_points(tel.points, max_dop=None)), 30)  # fix 0 never passes

    def test_summary_distance_and_speed(self):
        tel = gpmf.read_telemetry(gps5_file(self.dir / "d.MP4", seconds=5))
        s = gpmf.summary(gpmf.filter_points(tel.points))
        self.assertEqual(s["points"], 50)
        self.assertAlmostEqual(s["distance_m"], 49 * 2.0, delta=0.5)       # 2 m steps along a meridian
        self.assertEqual(s["max_speed_mps"], 20.0)
        self.assertEqual(s["start"], "2024-05-01T10:00:00.000Z")
        self.assertEqual(s["end"], "2024-05-01T10:00:04.900Z")
        self.assertAlmostEqual(gpmf.haversine(0, 0, 0, 1), 111195.08, delta=1)


class Gps9Test(Scratch):
    def rows(self, start, n=10, dop=0.9, fix=3, lat=47.0):
        return [(lat + i * 1e-5, 8.5, 400.0 + i, 3.0, 3.1, start + dt.timedelta(milliseconds=100 * i), dop, fix)
                for i in range(n)]

    def test_gps9_own_timestamps_dop_and_fix_per_sample(self):
        # GPS clock 50 ms after the video's sample time: UTC comes from GPS9 itself, video time from stts
        r0 = self.rows(T0 + dt.timedelta(milliseconds=50))
        r1 = self.rows(T0 + dt.timedelta(milliseconds=1050), lat=47.0001)
        r1[4] = r1[4][:6] + (9.0, 3)                                       # one high-DOP sample
        r1[5] = r1[5][:6] + (1.0, 0)                                       # one sample without fix
        tel = gpmf.read_telemetry(build_mp4(self.dir / "GX010002.MP4", [gps9_payload(r0), gps9_payload(r1)]))
        self.assertEqual(tel.gps, "GPS9")
        self.assertEqual(len(tel.points), 20)
        p = tel.points[3]
        self.assertEqual(p.utc, T0 + dt.timedelta(milliseconds=350))
        self.assertAlmostEqual(p.t, 0.3, places=6)
        self.assertAlmostEqual(p.lat, 47.00003, places=7)
        self.assertAlmostEqual(p.ele, 403.0)
        self.assertAlmostEqual(p.speed2d, 3.0)
        self.assertAlmostEqual(p.speed3d, 3.1)
        self.assertEqual((p.fix, p.dop), (3, 0.9))
        kept = gpmf.filter_points(tel.points)
        self.assertEqual(len(kept), 18)
        self.assertNotIn(T0 + dt.timedelta(milliseconds=1450), [q.utc for q in kept])

    def test_gps9_preferred_over_gps5_hero11(self):
        rows = self.rows(T0)
        both = gps5_payload(track(1, T0)[0], T0) + gps9_payload(rows)        # HERO11 writes both
        tel = gpmf.read_telemetry(build_mp4(self.dir / "h11.MP4", [both]))
        self.assertEqual(tel.gps, "GPS9")
        self.assertAlmostEqual(tel.points[0].lat, 47.0)

    def test_hero13_gps9_without_type_uses_documented_layout(self):
        """A GPS9 stream with no TYPE KLV falls back to lllllllSS (HERO13 layout per ExifTool)."""
        rows = self.rows(T0, n=2)
        epoch = dt.datetime(2000, 1, 1, tzinfo=dt.timezone.utc)
        raw = []
        for lat, lon, alt, s2, s3, when, dop, fix in rows:
            d = when - epoch
            raw.append((round(lat * 1e7), round(lon * 1e7), round(alt * 1000), round(s2 * 1000), round(s3 * 100),
                        d.days, d.seconds * 1000 + d.microseconds // 1000, round(dop * 100), fix))
        pl = nest("DEVC", nest("STRM", values("SCAL", "l", [(s,) for s in GPS9_SCAL]), complex_("GPS9", "lllllllSS", raw)))
        tel = gpmf.read_telemetry(build_mp4(self.dir / "h13.MP4", [pl]))
        self.assertEqual(tel.points[1].utc, T0 + dt.timedelta(milliseconds=100))


class ContainerTest(Scratch):
    def test_64bit_mdat_and_co64(self):
        f = gps5_file(self.dir / "big.MP4", seconds=2, large=True)
        data = f.read_bytes()
        self.assertEqual(data[28:32], b"mdat")
        self.assertEqual(struct.unpack(">I", data[24:28])[0], 1)              # size 1: a 64-bit largesize follows
        self.assertIn(b"co64", data)
        mv = gpmf.probe(f)
        self.assertEqual(mv.telemetry_track().handler, "meta")
        self.assertEqual(len(gpmf.read_telemetry(f).points), 20)

    def test_streaming_over_4gb_reads_only_tables_and_samples(self):
        """5 GB sparse file: the samples sit past 4 GiB (co64 needed); only a few KB may be read."""
        f = gps5_file(self.dir / "huge.MP4", seconds=3, large=True, sparse_gap=5 << 30)
        self.assertGreater(f.stat().st_size, 5 << 30)
        self.assertLess(f.stat().st_blocks * 512, 10 << 20)                 # really sparse: no disk space used
        read = [0]
        real_open = open

        class Counting(io.FileIO):
            def read(self, n=-1):
                b = super().read(n)
                read[0] += len(b)
                return b

        def counting_open(path, mode="r", *a, **k):
            return Counting(path, "r") if mode == "rb" else real_open(path, mode, *a, **k)

        gpmf.open = counting_open
        try:
            tel = gpmf.read_telemetry(f)
        finally:
            del gpmf.open
        self.assertEqual(len(tel.points), 30)
        self.assertGreater(min(gpmf.probe(f).telemetry_track().chunks), 1 << 32)
        self.assertLess(read[0], 64 * 1024, "the mdat must be skipped, not read")

    def test_not_mp4_and_truncated(self):
        bad = self.dir / "x.MP4"
        bad.write_bytes(b"not a video at all, sorry" * 10)
        with self.assertRaises(gpmf.GPMFError):
            gpmf.read_telemetry(bad)
        f = gps5_file(self.dir / "t.MP4")
        cut = self.dir / "cut.MP4"
        cut.write_bytes(f.read_bytes()[:200])                              # recording cut off: no moov
        with self.assertRaisesRegex(gpmf.GPMFError, "no moov"):
            gpmf.read_telemetry(cut)
        data = bytearray(f.read_bytes())
        i = data.index(b"stsz")
        data[i - 4:i] = struct.pack(">I", 12)                               # a table cut short
        damaged = self.dir / "damaged.MP4"
        damaged.write_bytes(bytes(data))
        with self.assertRaises(gpmf.GPMFError):
            gpmf.read_telemetry(damaged)

    def test_damaged_payloads_and_tables_neither_crash_nor_hang(self):
        # wrong types where numbers belong: GPSF with two values, GPS5 as text, GPS9 'F' elements, a NaN HiLight
        odd = [nest("DEVC", nest("STRM", values("GPSF", "L", [(3, 3)]), values("GPSP", "S", [150]),
                                 values("GPS5", "l", [(460000000, 70000000, 1000, 1, 1)]))),
               nest("DEVC", nest("STRM", klv("GPS5", "c", 8, 1, b"abcdefgh"))),
               nest("DEVC", nest("STRM", values("HLMT", "f", [float("nan")]))),
               nest("DEVC", nest("STRM", text("TYPE", "f[2000000000]"), klv("GPS9", "?", 4, 1, b"\0" * 4)))]
        f = build_mp4(self.dir / "odd.MP4", odd)
        tel = gpmf.read_telemetry(f)
        self.assertEqual([(p.lat, p.fix) for p in tel.points], [(460000000.0, 3)])     # no SCAL: raw units
        self.assertEqual(tel.highlights, [])
        gpmf.export_recording([f], self.dir / "odd.gpx")
        g9 = build_mp4(self.dir / "odd9.MP4", [nest("DEVC", nest("STRM", text("TYPE", "lllllllFF"),
                                                                   klv("GPS9", "?", 36, 1, b"\1" * 28 + b"abcdefgh")))])
        self.assertEqual([(p.fix, p.dop) for p in gpmf.read_telemetry(g9).points], [(-1, None)])
        self.assertEqual(len(gpmf.type_layout("f[2000000000]L")), 256)
        # an stsc whose runs go back to chunk 1 again and again, a sample count of 4 billion, no chunk table
        tr = gpmf.Track(timescale=1, sample_size=4, count=1, chunks=gpmf.array("Q", [0] * 20000),
                        stsc=[(1, 0, 1), (20001, 0, 1)] * 2000)
        self.assertEqual(list(tr.samples()), [])
        tr = gpmf.Track(timescale=1, sample_size=1, count=0xFFFFFFFF, chunks=gpmf.array("Q", [0]),
                        stsc=[(1, 0xFFFFFFFF, 1)])
        self.assertEqual(sum(1 for _ in tr.samples()), gpmf.MAX_SAMPLES)
        tr = gpmf.Track(timescale=1, sample_size=4, count=3, chunks=gpmf.array("Q"), stsc=[(0, 3, 1)])
        self.assertEqual(list(tr.samples()), [])


class NoGpsTest(Scratch):
    def test_hero12_no_gps_stream(self):
        f = build_mp4(self.dir / "GX010003.MP4", [accl_payload(), accl_payload()])
        tel = gpmf.read_telemetry(f)
        self.assertIsNone(tel.gps)
        self.assertEqual(tel.points, [])
        self.assertIn("HERO12", tel.message)
        r = gpmf.export_recording([f], self.dir / "out.gpx")
        self.assertEqual(r["status"], "no-gps")
        self.assertFalse((self.dir / "out.gpx").exists())

    def test_no_telemetry_track_and_never_a_fix(self):
        f = build_mp4(self.dir / "phone.MP4", [], gpmd=False, video=True, durations=[1000])
        tel = gpmf.read_telemetry(f)
        self.assertFalse(tel.has_track)
        self.assertIn("no GoPro telemetry", tel.message)
        tr = track(2, T0)
        g = build_mp4(self.dir / "nofix.MP4", [gps5_payload(tr[0], None, fix=0), gps5_payload(tr[1], None, fix=0)])
        r = gpmf.export_recording([g], self.dir / "nofix.gpx")
        self.assertEqual(r["status"], "no-fix")
        self.assertFalse((self.dir / "nofix.gpx").exists())

    def test_empty_gps_payloads(self):
        f = build_mp4(self.dir / "e.MP4", [gps5_payload([], None, fix=0)])
        self.assertEqual(gpmf.read_telemetry(f).points, [])


class HilightTest(Scratch):
    def test_hmmt_udta_hero4_7(self):
        f = gps5_file(self.dir / "GOPR0001.MP4", seconds=3, udta=hmmt_box([1500, 0, 2750]))
        hs = gpmf.read_telemetry(f).highlights
        self.assertEqual([(h.t, h.source) for h in hs], [(1.5, "HMMT"), (2.75, "HMMT")])

    def test_hmmt_count_clamped(self):
        hmmt = box("HMMT", struct.pack(">I", 5000), struct.pack(">I", 1000))     # count says 5000, one time present
        f = build_mp4(self.dir / "h.MP4", [accl_payload(10)], udta=hmmt)
        self.assertEqual([h.t for h in gpmf.read_telemetry(f).highlights], [1.0])

    def test_hlmt_gpmf_box_hero8(self):
        f = gps5_file(self.dir / "GX010004.MP4", seconds=3, udta=hlmt_gpmf([2100, 400]))
        hs = gpmf.read_telemetry(f).highlights
        self.assertEqual([(h.t, h.source, h.kind) for h in hs], [(0.4, "HLMT", "MANL"), (2.1, "HLMT", "MANL")])

    def test_ffmetadata_and_waypoints(self):
        f = gps5_file(self.dir / "GX010005.MP4", seconds=3, udta=hlmt_gpmf([1000, 2500]))
        tel = gpmf.read_telemetry(f)
        meta = gpmf.ffmetadata(tel.highlights, tel.duration)
        self.assertEqual(meta, ";FFMETADATA1\n[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=1000\ntitle=Start\n"
                               "[CHAPTER]\nTIMEBASE=1/1000\nSTART=1000\nEND=2500\ntitle=HiLight 1\n"
                               "[CHAPTER]\nTIMEBASE=1/1000\nSTART=2500\nEND=3000\ntitle=HiLight 2\n")
        pts = gpmf.filter_points(tel.points)
        wp = gpmf.hilight_waypoints(tel, pts)
        self.assertEqual([round(p.t, 1) for _n, p in wp], [1.0, 2.5])
        self.assertEqual(wp[0][0], "HiLight 1 (0:00:01.000)")
        r = gpmf.export_recording([f], self.dir / "w.gpx", hilights=True)
        self.assertEqual(r["status"], "written")
        self.assertEqual((self.dir / "w.gpx").read_text().count("<wpt "), 2)
        if HAS_FFMPEG:                                                       # ffmpeg accepts the chapter list
            meta_f = self.dir / "chapters.txt"
            meta_f.write_text(meta)
            p = subprocess.run(["ffmpeg", "-v", "error", "-i", str(meta_f), "-f", "ffmetadata", "-"],
                               capture_output=True, text=True, timeout=60)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertIn("title=HiLight 2", p.stdout)


class OutputTest(Scratch):
    def test_gpx_is_valid_gpx11(self):
        import xml.etree.ElementTree as ET
        f = gps5_file(self.dir / "GX010006.MP4", seconds=2)
        r = gpmf.export_recording([f], self.dir / "o.gpx", csv=True)
        self.assertEqual(r["status"], "written")
        ns = {"g": "http://www.topografix.com/GPX/1/1"}
        root = ET.parse(self.dir / "o.gpx").getroot()
        self.assertEqual(root.tag, "{http://www.topografix.com/GPX/1/1}gpx")
        self.assertEqual(root.get("version"), "1.1")
        pts = root.findall("g:trk/g:trkseg/g:trkpt", ns)
        self.assertEqual(len(pts), 20)
        self.assertEqual(pts[1].get("lat"), f"{track(2, T0)[0][1][0]:.7f}")
        self.assertEqual(pts[1].find("g:time", ns).text, "2024-05-01T10:00:00.100Z")
        self.assertEqual(pts[1].find("g:ele", ns).text, "500.1")
        self.assertEqual(root.find("g:trk/g:name", ns).text, "GX010006")
        lines = (self.dir / "o.csv").read_text().splitlines()
        self.assertEqual(lines[0], ",".join(gpmf.CSV_HEADER))
        self.assertEqual(len(lines), 21)
        self.assertIn(",20.000,20.000,72.00,3,1.50", lines[1])
        again = gpmf.export_recording([f], self.dir / "o.gpx")
        self.assertEqual(again["status"], "exists")                         # never overwritten by default
        dry = gpmf.export_recording([f], self.dir / "n.gpx", ctx=gpmf.Ctx(log=lambda m: None, dry_run=True))
        self.assertEqual(dry["status"], "dry-run")
        self.assertFalse((self.dir / "n.gpx").exists())

    def test_gap_starts_new_segment(self):
        tr = track(3, T0)
        pl = [gps5_payload(tr[0], T0), gps5_payload(tr[1], T0, fix=0), gps5_payload(tr[2], T0 + dt.timedelta(seconds=2))]
        tel = gpmf.read_telemetry(build_mp4(self.dir / "g.MP4", pl, sample_ms=70000))
        text_ = gpmf.gpx([("x", gpmf.filter_points(tel.points))])
        self.assertEqual(text_.count("<trkseg>"), 2)


class ChapteredTest(Scratch):
    def test_chapters_make_one_continuous_track(self):
        tr = track(6, T0)
        for ch in (1, 2, 3):
            pl = [gps5_payload(tr[(ch - 1) * 2 + i], T0 + dt.timedelta(seconds=(ch - 1) * 2 + i)) for i in range(2)]
            build_mp4(self.dir / f"GX0{ch}0042.MP4", pl, udta=hlmt_gpmf([500]) if ch == 2 else b"")
        res = gpmf.export_gpx_for(sorted(self.dir.iterdir(), reverse=True) + [self.dir / "notes.txt"], self.dir / "out")
        self.assertEqual(len(res), 1)
        r = res[0]
        self.assertEqual((r["recording"], r["status"]), ("GX010042", "written"))
        self.assertEqual([Path(c).name for c in r["chapters"]], ["GX010042.MP4", "GX020042.MP4", "GX030042.MP4"])
        self.assertEqual(r["highlights"], [2.5])                            # chapter 2's 0.5 s + chapter 1's 2 s
        tel = gpmf.read_recording(r["chapters"])
        self.assertEqual(len(tel.points), 60)
        self.assertEqual(tel.chapter_starts, [0.0, 2.0, 4.0])
        ts = [p.t for p in tel.points]
        self.assertEqual(ts, sorted(ts))
        self.assertAlmostEqual(ts[25], 2.5)
        self.assertEqual(r["summary"]["points"], 60)
        self.assertAlmostEqual(r["summary"]["distance_m"], 59 * 2.0, delta=0.5)
        gpx_text = (self.dir / "out" / "GX010042.gpx").read_text()
        self.assertEqual(gpx_text.count("<trk>"), 1)
        self.assertEqual(gpx_text.count("<trkseg>"), 1)

    def test_import_api_mixed_files(self):
        gps5_file(self.dir / "GX010007.MP4", seconds=1)
        build_mp4(self.dir / "GX010008.MP4", [accl_payload()])
        (self.dir / "GOPR0009.JPG").write_bytes(b"jpeg")
        (self.dir / "GX020010.MP4").write_bytes(b"broken")
        res = {r["recording"]: r for r in gpmf.export_gpx_for(self.dir.iterdir())}
        self.assertEqual(res["GX010007"]["status"], "written")
        self.assertTrue((self.dir / "GX010007.gpx").exists())
        self.assertEqual(res["GX010008"]["status"], "no-gps")
        self.assertEqual(res["GX010010"]["status"], "error")
        self.assertIn("chapter 1 (GX010010.MP4) missing", res["GX010010"]["message"])
        self.assertNotIn("GOPR0009", res)


class CliTest(Scratch):
    def run_cli(self, *args):
        env = dict(os.environ, GADGETRY_HOME=str(self.dir / "home"))
        p = subprocess.run([sys.executable, str(PKG), *map(str, args)], capture_output=True, text=True,
                           env=env, timeout=120)
        return p.returncode, p.stdout + p.stderr

    def test_gpx_command(self):
        src = self.dir / "card"
        src.mkdir()
        for ch in (1, 2):
            gps5_file(src / f"GX0{ch}0011.MP4", seconds=2, start=T0 + dt.timedelta(seconds=2 * (ch - 1)),
                      lat0=46.0 + (ch - 1) * 20 * 2.0 / 111195.0,
                      udta=hlmt_gpmf([1000]) if ch == 1 else b"")
        build_mp4(src / "GX010012.MP4", [accl_payload()])
        rc, out = self.run_cli("gopro", "gpx", src, "--csv", "--hilights")
        self.assertEqual(rc, 0, out)
        self.assertIn("GX010011     written      40 points, 0.08 km, max 72.0 km/h", out)
        self.assertIn("GX010012     no-gps", out)
        self.assertTrue((src / "GX010011.gpx").exists() and (src / "GX010011.csv").exists())
        self.assertIn("<wpt ", (src / "GX010011.gpx").read_text())
        rc, out = self.run_cli("gopro", "gpx", src)                         # exists: not overwritten without -y
        self.assertIn("already exists", out)
        rc, out = self.run_cli("gopro", "gpx", src / "GX010011.MP4", src / "GX020011.MP4", "-o", self.dir / "all.gpx",
                               "--max-dop", "0", "--json")
        self.assertEqual(rc, 0, out)
        rows = json.loads(out)
        self.assertEqual(rows[0]["summary"]["points"], 40)
        self.assertTrue((self.dir / "all.gpx").exists())
        rc, out = self.run_cli("-n", "gopro", "gpx", src, "-o", self.dir / "dir")
        self.assertEqual(rc, 0, out)
        self.assertIn("[dry-run] would write", out)
        self.assertFalse((self.dir / "dir").exists())
        rc, out = self.run_cli("gopro", "gpx", self.dir / "nothing-here")
        self.assertNotEqual(rc, 0)

    def test_hilights_command(self):
        f = gps5_file(self.dir / "GX010013.MP4", seconds=3, udta=hlmt_gpmf([1250, 2000]))
        rc, out = self.run_cli("gopro", "hilights", f, "--ffmetadata", self.dir / "ch.txt")
        self.assertEqual(rc, 0, out)
        self.assertIn("2 HiLight(s)", out)
        self.assertIn("1  0:00:01.250  (1.250 s, HLMT MANL)", out)
        self.assertTrue((self.dir / "ch.txt").read_text().startswith(";FFMETADATA1"))
        rc, out = self.run_cli("--json", "gopro", "hilights", f)
        self.assertEqual([h["t"] for h in json.loads(out)[0]["hilights"]], [1.25, 2.0])


import json  # noqa: E402  (used by the CLI tests above)

if __name__ == "__main__":
    unittest.main()
