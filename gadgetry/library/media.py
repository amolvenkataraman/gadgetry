"""Import engine: copy photos/videos from any sources.MediaSource into a dated library folder, verified and de-duplicated.

    plan = plan_import(source, "~/Pictures/Library")       # read-only: dates, targets, duplicates
    res = run_import(plan, ctx, delete_after=False)         # dry-run aware, cancellable, resumable

Library layout: <library>/<layout>/<original name>, layout tokens {year} {month} {day} {camera} {kind} {ext} {source}.
The library holds `.import-index.json` ("<sha256>:<size>" -> relative path, plus which device items were imported),
`.import-log.jsonl` (one line per file) and `.import-tmp/` (partial downloads; cleared at the start of each run).
A second copy of the log goes to <home>/imports/import-log.jsonl.

Dates: EXIF/QuickTime via `exiftool` when it's on PATH, else `ffprobe` for videos, else the device's timestamp
(item.extra["date"] or item.mtime). Camera clocks are often wrong, so a per-import clock offset is applied to all of
them. For sources without a local path (PTP/MTP cameras, GoPro) the plan uses the device timestamp and the run
re-reads the date from the downloaded copy, so such a file can land in a different day folder than the preview said.

Backends may offer an optional `local_path(item) -> Path | None` (StorageSource does): then duplicates are found at
plan time and verification re-reads the original. Otherwise the copy's size is checked against the device's and its
hash recorded; an item whose size the device doesn't report is downloaded twice and compared before a delete-after
may remove it. Verification hashes read the disk / card, not the page cache (Linux: posix_fadvise DONTNEED).
fetch()'s progress callback gets the cumulative bytes copied for that item.
"""
from __future__ import annotations

import datetime as dt
import errno
import hashlib
import json
import os
import re
import secrets
import shutil
import string
import subprocess
import sys
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable

from ..common import NO_WINDOW, BadInput, Ctx, home, is_windows, now_iso, read_json, win_name, write_json
from ..sources import MediaItem, MediaSource

try:
    import fcntl
except ImportError:                                   # Windows: msvcrt below
    fcntl = None
try:
    import msvcrt
except ImportError:
    msvcrt = None

INDEX = ".import-index.json"
LOG = ".import-log.jsonl"
TMP = ".import-tmp"
LOCK = ".import-index.lock"
DEFAULT_LAYOUT = "{year}/{year}-{month}-{day}"
LAYOUT_KEYS = ("year", "month", "day", "camera", "kind", "ext", "source")
CHUNK = 1 << 20

EXIFTOOL = shutil.which("exiftool")
FFPROBE = shutil.which("ffprobe")

KIND_EXT = {
    "photo": ("jpg", "jpeg", "heic", "heif", "png"),
    "raw": ("cr2", "cr3", "nef", "arw", "raf", "orf", "rw2", "dng", "pef", "srw"),
    "video": ("mp4", "mov", "mts", "m2ts", "avi", "insv", "360"),
    "audio": ("wav", "mp3", "m4a"),
    "sidecar": ("xmp", "thm", "lrv", "aae"),
}
_EXT_KIND = {e: k for k, exts in KIND_EXT.items() for e in exts}
MEDIA_KINDS = ("photo", "raw", "video", "audio")
_PRIMARY_ORDER = {"raw": 0, "video": 1, "photo": 2, "audio": 3, "other": 4, "sidecar": 5}


# ---- classification and grouping (shared by every backend) --------------------------------------------------
def kind_of(name: str) -> str:
    """photo / raw / video / audio / sidecar / other, from the extension."""
    return _EXT_KIND.get(name.rsplit(".", 1)[-1].lower() if "." in name else "", "other")


_GOPRO_CHAPTER = re.compile(r"^G[A-Z](\d\d)(\d{4})\.[A-Z0-9]+$")       # GX010042.MP4, GL010042.LRV, GP020042.MP4
_GOPRO_FIRST = re.compile(r"^GOPR(\d{4})\.[A-Z0-9]+$")                  # GOPR0042.MP4/.LRV/.THM (HERO5 and older)
_GOPRO_SEQ = re.compile(r"^G(\d{3})(\d{4})\.JPG$")                      # G0010001.JPG: burst / time-lapse frames
_INSTA = re.compile(r"^(?:PRO_)?(?:VID|LRV|IMG)_(\d{8}_\d{6})_\d\d_(\d{3})\.", re.I)   # Insta360 lens pairs + LRV


def _stem(name: str) -> str:
    """IMG_0001.CR3 -> img_0001; IMG_0001.CR3.xmp (Lightroom/darktable style sidecar) -> img_0001."""
    parts = name.lower().split(".")
    while len(parts) > 1 and parts[-1] in _EXT_KIND:
        parts.pop()
    return ".".join(parts)


def group_key(item: MediaItem) -> str:
    n = item.name.upper()
    if m := _GOPRO_CHAPTER.match(n):
        return f"gopro:{item.folder}:{m[2]}"
    if m := _GOPRO_FIRST.match(n):
        return f"gopro:{item.folder}:{m[1]}"
    if m := _GOPRO_SEQ.match(n):
        return f"gopro-seq:{item.folder}:{m[1]}"
    if m := _INSTA.match(item.name):
        return f"insta360:{item.folder}:{m[1]}_{m[2]}"
    return f"stem:{item.folder}:{_stem(item.name)}"


def assign_groups(items: list[MediaItem]) -> list[MediaItem]:
    """Set item.group (where the backend left it empty) for RAW+JPG(+XMP) pairs, GoPro chapters with their
    .LRV/.THM, GoPro bursts and Insta360 lens pairs. Singletons keep group ""."""
    keys: dict[str, list[MediaItem]] = {}
    for it in items:
        if not it.group:
            keys.setdefault(group_key(it), []).append(it)
    for k, members in keys.items():
        if len(members) > 1:
            for it in members:
                it.group = k
    return items


# ---- dates --------------------------------------------------------------------------------------------------
_UTC_MAKERS = ("apple", "google", "samsung", "xiaomi", "oneplus", "huawei", "honor", "oppo", "vivo", "motorola")


def _parse_exif_date(v) -> dt.datetime | None:
    if not isinstance(v, str) or len(v) < 19 or v.startswith("0000"):
        return None
    try:
        return dt.datetime.strptime(v[:19].replace("-", ":").replace("T", " "), "%Y:%m:%d %H:%M:%S")
    except ValueError:
        return None


def _utc_to_local(d: dt.datetime) -> dt.datetime:
    return d.replace(tzinfo=dt.timezone.utc).astimezone().replace(tzinfo=None)


def date_from_exiftool(rec: dict) -> tuple[dt.datetime | None, str]:
    """(capture time as local wall-clock, camera) from one `exiftool -j -n -G` record. EXIF/XMP dates are local
    time. QuickTime dates are UTC by the spec, but most cameras (GoPro, Canon, Sony...) write local time there, so
    they're only converted when a phone maker wrote them."""
    g = {k.split(":", 1)[-1]: v for k, v in rec.items()}
    make = str(g.get("Make") or "").strip()
    model = str(g.get("Model") or "").strip()
    camera = model if (not make or model.lower().startswith(make.lower().split()[0])) else f"{make} {model}"
    for key in ("EXIF:DateTimeOriginal", "Composite:SubSecDateTimeOriginal", "XMP:DateTimeOriginal",
                "EXIF:CreateDate", "XMP:CreateDate", "MakerNotes:DateTimeOriginal"):
        if d := _parse_exif_date(rec.get(key)):
            return d, camera
    for key in ("QuickTime:CreateDate", "QuickTime:MediaCreateDate", "QuickTime:TrackCreateDate",
                "H264:DateTimeOriginal", "RIFF:DateTimeOriginal"):
        if d := _parse_exif_date(rec.get(key)):
            if key.startswith("QuickTime") and make.lower().startswith(_UTC_MAKERS):
                d = _utc_to_local(d)
            return d, camera
    return None, camera


def date_from_ffprobe(info: dict) -> dt.datetime | None:
    """From `ffprobe -print_format json -show_entries format_tags`. Phones (Android/Apple tags) write UTC; cameras
    write local time with a misleading 'Z', the same caveat as above."""
    tags = {k.lower(): v for k, v in ((info.get("format") or {}).get("tags") or {}).items()}
    d = _parse_exif_date(tags.get("creation_time"))
    if d and ("com.android.version" in tags or any(k.startswith("com.apple.quicktime") for k in tags)):
        d = _utc_to_local(d)
    return d


class ExifTool:
    """One `exiftool -stay_open` process for many files (perl starts once, not per photo)."""
    TAGS = ("-DateTimeOriginal", "-CreateDate", "-SubSecDateTimeOriginal", "-MediaCreateDate", "-TrackCreateDate",
            "-Make", "-Model")

    def __init__(self, exe: str):
        self.p = subprocess.Popen([exe, "-stay_open", "True", "-@", "-"], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
                                  errors="replace", **NO_WINDOW)

    def read(self, paths: list[Path]) -> dict[str, dict]:
        paths = [str(p) for p in paths if "\n" not in str(p)]
        if not paths:
            return {}
        args = ["-j", "-n", "-G", "-fast2", "-charset", "filename=utf8", *self.TAGS, *paths, "-execute"]
        self.p.stdin.write("\n".join(args) + "\n")
        self.p.stdin.flush()
        out = []
        for line in self.p.stdout:
            if line.strip() == "{ready}":
                break
            out.append(line)
        try:
            return {r.get("SourceFile", ""): r for r in json.loads("".join(out) or "[]")}
        except ValueError:
            return {}

    def close(self):
        try:
            self.p.stdin.write("-stay_open\nFalse\n")
            self.p.stdin.close()
            self.p.wait(timeout=10)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            self.p.kill()
        finally:
            for f in (self.p.stdout, self.p.stderr):
                if f:
                    f.close()


def _exiftool() -> ExifTool | None:
    try:
        return ExifTool(EXIFTOOL) if EXIFTOOL else None
    except OSError:
        return None


def _ffprobe(path: Path) -> dt.datetime | None:
    try:
        r = subprocess.run([FFPROBE, "-v", "quiet", "-print_format", "json", "-show_entries", "format_tags",
                            str(path)], capture_output=True, text=True, timeout=60, **NO_WINDOW)
        return date_from_ffprobe(json.loads(r.stdout or "{}"))
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def _from_epoch(t) -> dt.datetime | None:
    """Local wall-clock time of an epoch timestamp; None for one no calendar can hold (a device's garbage)."""
    try:
        return dt.datetime.fromtimestamp(t)
    except (OverflowError, OSError, ValueError):
        return None


def _device_date(item: MediaItem) -> tuple[dt.datetime | None, str]:
    d = item.extra.get("date")
    if isinstance(d, (int, float)) and not isinstance(d, bool) and (p := _from_epoch(d)):
        return p, "device"
    if isinstance(d, str) and (p := _parse_exif_date(d)):
        return p, "device"
    if item.mtime and (p := _from_epoch(item.mtime)):
        return p, "mtime"
    return None, "unknown"


def read_dates(paths: dict[str, Path], kinds: dict[str, str]) -> dict[str, tuple[dt.datetime, str, str]]:
    """{key: path} of local files -> {key: (date, "exif"|"ffprobe", camera)} for the ones that have one."""
    out: dict[str, tuple] = {}
    et = _exiftool() if paths else None
    if et:
        try:
            keys = list(paths)
            for i in range(0, len(keys), 200):
                chunk = keys[i:i + 200]
                recs = et.read([paths[k] for k in chunk])
                for k in chunk:
                    rec = recs.get(str(paths[k]))
                    if rec:
                        d, cam = date_from_exiftool(rec)
                        if d:
                            out[k] = (d, "exif", cam)
        finally:
            et.close()
    if FFPROBE:
        for k, p in paths.items():
            if k not in out and kinds.get(k) == "video" and (d := _ffprobe(p)):
                out[k] = (d, "ffprobe", "")
    return out


# ---- the library index ---------------------------------------------------------------------------------------
def sha256_file(path: Path, cancel: Callable[[], bool] | None = None) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(CHUNK):
            h.update(chunk)
            if cancel and cancel():
                raise _Cancelled()
    return h.hexdigest()


class Index:
    """<library>/.import-index.json: {"version": 1, "files": {"sha:size": relpath}, "items": {"src\\titem\\tsize":
    "sha:size"}}. `files` finds duplicates; `items` lets a re-run skip what was already imported."""

    def __init__(self, library: Path):
        self.library = library
        self.path = library / INDEX
        d = read_json(self.path, {}) or {}
        self.files: dict[str, str] = dict(d.get("files") or {})
        self.items: dict[str, str] = dict(d.get("items") or {})
        self._by_size: dict[int, list[str]] = {}
        for k in self.files:
            self._by_size.setdefault(_key_size(k), []).append(k)
        self.dirty = 0

    @staticmethod
    def item_key(source_id: str, item: MediaItem) -> str:
        return f"{source_id}\t{item.id}\t{item.size}"

    def by_size(self, size: int) -> list[str]:
        return list(self._by_size.get(size, ()))

    def add(self, key: str, rel: str, source_id: str | None = None, item: MediaItem | None = None):
        if key not in self.files or not (self.library / self.files[key]).exists():
            self.files[key] = rel
            self._by_size.setdefault(_key_size(key), []).append(key)
        if item is not None and source_id is not None:
            self.items[self.item_key(source_id, item)] = key
        self.dirty += 1

    def forget(self, key: str):
        """The file the index names for key no longer has those bytes (edited or replaced since)."""
        if self.files.pop(key, None) is not None:
            lst = self._by_size.get(_key_size(key), [])
            while key in lst:
                lst.remove(key)
            self.dirty += 1

    def save(self):
        if self.dirty:
            write_json(self.path, {"version": 1, "files": self.files, "items": self.items})
            self.dirty = 0


def _key_size(key: str) -> int:
    try:
        return int(key.rsplit(":", 1)[1])
    except (IndexError, ValueError):
        return -1


def index_library(library, ctx: Ctx) -> dict:
    """Add files already in the library (e.g. from another tool) to the index, so imports skip them. Hashes every
    file not yet indexed; read-only apart from the index itself (which a dry run doesn't write)."""
    lib = Path(library).expanduser()
    idx = Index(lib)
    known = set(idx.files.values())
    added = 0
    for p in sorted(lib.rglob("*")):
        if ctx.cancelled():
            break
        rel = p.relative_to(lib).as_posix()
        if not p.is_file() or rel in known or any(s.startswith(".import") for s in p.relative_to(lib).parts):
            continue
        try:
            idx.add(f"{sha256_file(p)}:{p.stat().st_size}", rel)
            added += 1
        except _Cancelled:
            break
    if not ctx.dry_run:
        idx.save()
    ctx.log(f"{'[dry-run] would index' if ctx.dry_run else 'indexed'} {added} file(s) already in {lib}")
    return {"added": added, "total": len(idx.files)}


def count_new(items: Iterable[MediaItem], source_id: str, library, kinds=MEDIA_KINDS) -> dict:
    """Cheap "N new since the last import": items of these kinds that weren't imported from this device into the
    library before (index lookups only: no hashing, nothing copied). Sidecars aren't counted.
    -> {"new", "new_bytes", "imported", "library"}"""
    lib = Path(library).expanduser()
    done = Index(lib).items
    new = new_bytes = imported = 0
    for it in items:
        k = it.kind if it.kind != "other" else kind_of(it.name)
        if k not in kinds:
            continue
        if Index.item_key(source_id, it) in done:
            imported += 1
        else:
            new += 1
            new_bytes += max(it.size, 0)
    return {"new": new, "new_bytes": new_bytes, "imported": imported, "library": str(lib)}


# ---- planning ------------------------------------------------------------------------------------------------
@dataclass
class PlanEntry:
    item: MediaItem
    action: str                   # "copy" | "duplicate" (same bytes already in the library) | "imported" (earlier run)
    target: str = ""              # library-relative path ("copy"); for duplicate/imported: the existing copy
    date: dt.datetime | None = None
    date_source: str = "unknown"  # exif | ffprobe | device | mtime | unknown
    camera: str = ""
    group: str = ""               # = item.group or item.id
    sha256: str = ""              # known at plan time only for local sources
    note: str = ""

    def row(self) -> dict:
        return {"id": self.item.id, "name": self.item.name, "size": self.item.size, "kind": self.item.kind,
                "action": self.action, "target": self.target, "group": self.group, "camera": self.camera,
                "date": self.date.isoformat(timespec="seconds") if self.date else None,
                "date_source": self.date_source, "note": self.note}


@dataclass
class Plan:
    source: MediaSource
    library: Path
    layout: str
    clock_offset: float
    entries: list[PlanEntry] = field(default_factory=list)
    filtered: int = 0             # items left out by only/since/kinds

    def summary(self) -> dict:
        c = [e for e in self.entries if e.action == "copy"]
        return {"source": self.source.label, "library": str(self.library), "copy": len(c),
                "copy_bytes": sum(max(e.item.size, 0) for e in c),
                "duplicate": sum(e.action == "duplicate" for e in self.entries),
                "imported": sum(e.action == "imported" for e in self.entries), "filtered": self.filtered}

    def rows(self) -> list[dict]:
        return [e.row() for e in self.entries]

    def groups(self) -> list[list[PlanEntry]]:
        out: dict[str, list[PlanEntry]] = {}
        for e in self.entries:
            out.setdefault(e.group, []).append(e)
        return list(out.values())


def _safe_seg(s: str) -> str:
    s = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", str(s)).strip(" .")
    if WINDOWS_NAMES and s:
        s = win_name(s)                               # only reserved names (AUX, COM1...) are left to map here
    return s or "_"


# Names written into the library. Windows can't store some characters that phones and cameras use in names, so
# there they go through common.win_name (deterministic, readable). Linux and macOS keep the device's name as is.
WINDOWS_NAMES = is_windows()
# NTFS and APFS (and exFAT everywhere) ignore case, and macOS also ignores Unicode normalisation: two names that
# differ only that way are the same file. _taken() compares names folded the same way.
_FOLD_NFC = WINDOWS_NAMES or sys.platform == "darwin"


def fs_name(name: str) -> str:
    """A device file name -> the name it gets in the library (unchanged except on Windows)."""
    return win_name(name) if WINDOWS_NAMES else name


def _fold(rel: str) -> str:
    return unicodedata.normalize("NFC", rel).lower() if _FOLD_NFC else rel.lower()


def _exists(d: Path, name: str) -> bool:
    """Is there already a file called `name` in d, as Windows / macOS see it (ignoring case and Unicode
    normalisation, even when the folder happens to be on a case-sensitive volume)? Plain exists() elsewhere."""
    p = _long(d / name)
    if p.exists() or not _FOLD_NFC:
        return p.exists()
    try:
        return _fold(name) in {_fold(n) for n in os.listdir(_long(d))}
    except OSError:
        return False


def _long(p: Path) -> Path:
    """Windows: an absolute path near MAX_PATH (260) gets the \\\\?\\ prefix, which lifts the limit for the file
    APIs Python uses. Elsewhere (and for short paths) unchanged."""
    if not WINDOWS_NAMES:
        return p
    s = str(p)
    if len(s) < 240 or s.startswith("\\\\?\\"):
        return p
    s = os.path.abspath(s)
    return Path("\\\\?\\UNC\\" + s[2:] if s.startswith("\\\\") else "\\\\?\\" + s)


def _check_layout(layout: str) -> None:
    try:
        fields = {f for _, f, _, _ in string.Formatter().parse(layout) if f is not None}
    except ValueError as e:
        raise BadInput(f"invalid folder layout {layout!r}: {e}")
    bad = sorted(f for f in fields if f not in LAYOUT_KEYS)
    if bad:
        raise BadInput(f"unknown layout field(s) {', '.join(bad)}; use " + ", ".join("{%s}" % k for k in LAYOUT_KEYS))
    if layout.startswith(("/", "\\")) or ".." in layout.replace("\\", "/").split("/"):
        raise BadInput("the folder layout must stay inside the library")


def target_dir(layout: str, d: dt.datetime | None, camera: str, kind: str, ext: str, source_label: str) -> str:
    vals = {"camera": camera or source_label or "camera", "kind": kind, "ext": ext.lower() or "none",
            "source": source_label or "device"}
    if d is None:
        if any(k in layout for k in ("{year", "{month", "{day")):
            return "undated"
    else:
        vals.update(year=f"{d:%Y}", month=f"{d:%m}", day=f"{d:%d}")
    segs = [_safe_seg(s) for s in layout.format(**vals).replace("\\", "/").split("/") if s.strip()]
    return "/".join(segs)


def suffixed(name: str, n: int) -> str:
    """IMG_1.JPG -> IMG_1_2.JPG; IMG_1.CR3.xmp -> IMG_1_2.CR3.xmp (so the sidecar still matches its RAW)."""
    if n <= 0:
        return name
    parts = name.split(".")
    i = len(parts) - 1
    while i > 1 and parts[i - 1].lower() in _EXT_KIND and parts[i].lower() in KIND_EXT["sidecar"]:
        i -= 1
    if i <= 0:
        return f"{name}_{n}"
    return ".".join(parts[:i]) + f"_{n}." + ".".join(parts[i:])


def _primary(members: list[MediaItem]) -> MediaItem:
    return min(members, key=lambda it: (_PRIMARY_ORDER.get(it.kind, 9), it.name))


def _local(source) -> Callable[[MediaItem], Path | None] | None:
    fn = getattr(source, "local_path", None)
    return fn if callable(fn) else None


def _as_datetime(since) -> dt.datetime | None:
    """-> naive local wall-clock time, like the capture dates it is compared with."""
    if since is None:
        return None
    if isinstance(since, dt.datetime):
        d = since
    elif isinstance(since, dt.date):
        return dt.datetime.combine(since, dt.time())
    else:
        try:
            d = dt.datetime.fromisoformat(str(since))
        except ValueError:
            raise BadInput(f"invalid date for 'since': {since!r} (use YYYY-MM-DD)")
    return d.astimezone().replace(tzinfo=None) if d.tzinfo else d


def plan_import(source: MediaSource, library_dir, *, layout: str = DEFAULT_LAYOUT, only: Iterable[str] | None = None,
                since=None, kinds: Iterable[str] | None = None, clock_offset: float | dt.timedelta = 0,
                hash_local: bool = True) -> Plan:
    """Read-only. `only`: item ids (their whole groups come along); `since`: date/datetime/"YYYY-MM-DD" (capture
    date, after the offset); `kinds`: subset of sources.KINDS (sidecars ride along with an included member unless
    kinds is given without "sidecar"); `clock_offset`: seconds (or timedelta) added to every date, for a camera
    whose clock was off."""
    _check_layout(layout)
    lib = Path(library_dir).expanduser()
    if lib.exists() and not lib.is_dir():
        raise BadInput(f"library folder is a file: {lib}")
    off = clock_offset.total_seconds() if isinstance(clock_offset, dt.timedelta) else float(clock_offset or 0)
    since_dt = _as_datetime(since)
    kinds = set(kinds) if kinds else None
    items = assign_groups(list(source.list_media()))
    for it in items:
        if it.kind == "other" and kind_of(it.name) != "other":
            it.kind = kind_of(it.name)
    groups: dict[str, list[MediaItem]] = {}
    for it in items:
        groups.setdefault(it.group or it.id, []).append(it)
    if only is not None:
        only = set(only)
        groups = {g: m for g, m in groups.items() if any(it.id in only for it in m)}

    local = _local(source)
    prims = [_primary(m) for m in groups.values()]
    lpaths = {it.id: p for it in prims if local and (p := local(it)) is not None}
    found = read_dates(lpaths, {it.id: it.kind for it in prims})

    plan = Plan(source, lib, layout, off)
    idx = Index(lib)
    reserved: set[str] = set()
    for gid, members in groups.items():
        prim = _primary(members)
        if prim.id in found:
            d, dsrc, cam = found[prim.id]
        else:
            (d, dsrc), cam = _device_date(prim), ""
        if d is not None and off:
            d += dt.timedelta(seconds=off)
        if since_dt and (d is None or d < since_dt):
            plan.filtered += len(members)
            continue
        chosen = members
        if kinds is not None:
            main = [it for it in members if it.kind != "sidecar" and it.kind in kinds]
            side = [it for it in members if it.kind == "sidecar" and "sidecar" in kinds and
                    (main or all(x.kind == "sidecar" for x in members))]
            chosen = main + side
            plan.filtered += len(members) - len(chosen)
            if not chosen:
                continue
        chosen = sorted(chosen, key=lambda it: (it is not prim, _PRIMARY_ORDER.get(it.kind, 9), it.name))
        gdir = target_dir(layout, d, cam, prim.kind, prim.name.rsplit(".", 1)[-1] if "." in prim.name else "",
                          source.label)
        entries = []
        for it in chosen:
            e = PlanEntry(it, "copy", date=d, date_source=dsrc, camera=cam, group=gid)
            done = idx.items.get(Index.item_key(source.id, it))
            if done:
                e.action, e.target = "imported", idx.files.get(done, "")
                if not e.target or not (lib / e.target).exists():
                    e.note = "imported earlier; the library copy is missing"
            else:
                _dedupe(e, idx, lib, gdir, local, hash_local)
            entries.append(e)
        copies = [e for e in entries if e.action == "copy"]
        n = 0
        while any(_taken(lib, f"{gdir}/{suffixed(fs_name(e.item.name), n)}", reserved) for e in copies):
            n += 1
        for e in copies:
            e.target = f"{gdir}/{suffixed(fs_name(e.item.name), n)}"
            reserved.add(_fold(e.target))
            if n:
                e.note = (e.note + "; " if e.note else "") + "renamed: a different file has that name"
            if not local:
                e.note = (e.note + "; " if e.note else "") + "date from device; checked again after download"
        plan.entries += entries
    return plan


def _taken(lib: Path, rel: str, reserved: set[str]) -> bool:
    d, _, name = rel.rpartition("/")                            # case-insensitive: libraries may live on exFAT
    return _fold(rel) in reserved or _exists(lib / d if d else lib, name)


def _dedupe(e: PlanEntry, idx: Index, lib: Path, gdir: str, local, hash_local: bool) -> None:
    """Same size as something in the library? For local sources compare hashes now; otherwise after download."""
    it = e.item
    cands = {k: idx.files[k] for k in idx.by_size(it.size) if _size_is(lib / idx.files[k], it.size)}
    name = fs_name(it.name)
    same_name = lib / gdir / name
    if it.size >= 0 and same_name.is_file() and same_name.stat().st_size == it.size \
            and f"{gdir}/{name}" not in cands.values():
        cands[""] = f"{gdir}/{name}"                          # e.g. copied before a crash, not yet indexed
    if not cands:
        return
    p = local(it) if local else None
    if p is None or not hash_local:
        e.note = "same size as a file in the library; compared after download"
        return
    e.sha256 = sha256_file(p)
    for k, rel in cands.items():
        if (k and k.split(":")[0] == e.sha256) or (not k and sha256_file(lib / rel) == e.sha256):
            e.action, e.target = "duplicate", rel
            return


def _size_is(p: Path, size: int) -> bool:
    try:
        return p.is_file() and p.stat().st_size == size
    except OSError:
        return False


# ---- running -------------------------------------------------------------------------------------------------
class _Cancelled(Exception):
    pass


def _uncache(p: Path) -> None:
    """Drop p's cached pages (Linux), so the hash that verifies a copy reads the disk / card, not the bytes still in
    memory from writing or reading them a moment ago. No-op where unsupported."""
    adv = getattr(os, "posix_fadvise", None)
    if adv is None:
        return
    try:
        fd = os.open(p, os.O_RDONLY)
    except OSError:
        return
    try:
        adv(fd, 0, 0, os.POSIX_FADV_DONTNEED)
    except OSError:
        pass
    finally:
        os.close(fd)


def _fsync_dir(d: Path):
    if os.name == "nt":
        return
    try:
        fd = os.open(d, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def _append_jsonl(path: Path, rec: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def _group_suffix(lib: Path, gdir: str, names: list[str]) -> int:
    n = 0
    while any(_exists(lib / gdir, suffixed(fs_name(nm), n)) for nm in names):
        n += 1
    return n


def _place(tmp: Path, lib: Path, gdir: str, name: str) -> str:
    """Atomically move tmp into gdir under `name`, never over an existing file (bumps the suffix if one appeared
    since planning). Returns the library-relative path."""
    _long(lib / gdir).mkdir(parents=True, exist_ok=True)
    n = 0
    while True:
        rel = f"{gdir}/{suffixed(name, n)}" if gdir else suffixed(name, n)
        dest = _long(lib / rel)
        if _FOLD_NFC and _exists(lib / gdir if gdir else lib, suffixed(name, n)):
            n += 1                                      # IMG_1.JPG is there: img_1.jpg would be the same file
            continue
        try:
            os.link(tmp, dest)                          # fails if dest exists: no clobbering, even in a race
            os.unlink(tmp)
            break
        except FileExistsError:
            n += 1
        except OSError:                                 # filesystem without hard links (exFAT/FAT library)
            if dest.exists() or _exists(lib / gdir if gdir else lib, suffixed(name, n)):
                n += 1
                continue
            os.replace(tmp, dest)
            break
    _fsync_dir(lib / gdir)
    return rel


def _lock(f) -> bool:
    """Exclusive, non-blocking lock on the open library lock file: flock on Linux/macOS, msvcrt.locking (byte 0)
    on Windows. False if another import holds it. Released when the file is closed (or the process dies)."""
    try:
        if fcntl:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        elif msvcrt:
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        return False
    return True


def run_import(plan: Plan, ctx: Ctx, **kw) -> dict:
    """See _run_import. A live import runs inside the source's optional session() context (a GoPro turns turbo
    transfer on and restores it afterwards)."""
    sess = getattr(plan.source, "session", None)
    if ctx.dry_run or not callable(sess):
        return _run_import(plan, ctx, **kw)
    with sess():
        return _run_import(plan, ctx, **kw)


def _run_import(plan: Plan, ctx: Ctx, *, verify: bool = True, delete_after: bool = False,
                confirm_delete: bool = False, progress: Callable[[dict], None] | None = None) -> dict:
    """Copy what the plan says. Each file: fetch to <library>/.import-tmp, fsync, check size (and, where the source
    has a local path, the hash against a second read of the original), atomic rename, index + logs.
    delete_after: remove a group from the device once every member has a verified copy (copied now, or a
    duplicate/earlier import re-checked now). Irreversible: needs confirm_delete=True, verify=True and
    source.can_delete(); never in a dry run. Returns counts plus would_copy/would_delete lists (dry run)."""
    src, lib = plan.source, plan.library
    if delete_after:
        if not src.can_delete():
            raise BadInput(f"{src.label} doesn't allow deleting files (read-only or not supported)")
        if not verify:
            raise BadInput("deleting from the device needs verify=True: only verified copies may be deleted")
        if not ctx.dry_run and not confirm_delete:
            raise BadInput("deleting from the device can't be undone: confirm it first (confirm_delete=True)")
    res = {"dry_run": ctx.dry_run, "copied": 0, "bytes": 0, "duplicates": 0, "skipped": 0, "failed": [],
           "deleted": 0, "cancelled": False, "would_copy": [], "would_delete": [], "log": str(lib / LOG),
           "copied_paths": []}
    todo = [e for e in plan.entries if e.action == "copy"]
    tot_files, tot_bytes = len(todo), sum(max(e.item.size, 0) for e in todo)
    if ctx.dry_run:
        for g in plan.groups():
            for e in g:
                if e.action == "copy":
                    ctx.log(f"[dry-run] copy {e.item.id} -> {lib / e.target} ({_h(e.item.size)})")
                    res["would_copy"].append({"id": e.item.id, "target": e.target, "size": e.item.size})
                else:
                    ctx.log(f"skip {e.item.id}: {'already in the library' if e.action == 'duplicate' else 'imported earlier'}"
                            f" ({e.target})")
                    res["duplicates" if e.action == "duplicate" else "skipped"] += 1
            if delete_after and not any(e.action == "imported" and "missing" in e.note for e in g):
                for e in g:
                    ctx.log(f"[dry-run] then delete from {src.label}: {e.item.id}")
                    res["would_delete"].append(e.item.id)
        ctx.log(f"[dry-run] would copy {tot_files} file(s), {_h(tot_bytes)}"
                + (f"; would delete {len(res['would_delete'])} from the device" if delete_after else ""))
        return res

    lib.mkdir(parents=True, exist_ok=True)
    lockf = open(lib / LOCK, "a+")
    if not _lock(lockf):
        lockf.close()
        raise BadInput(f"another import into {lib} is running")
    tmpdir = lib / TMP
    shutil.rmtree(tmpdir, ignore_errors=True)                # partial downloads from an interrupted run
    tmpdir.mkdir(parents=True, exist_ok=True)
    idx = Index(lib)
    local = _local(src)
    run_id = secrets.token_hex(4)
    app_log = home() / "imports" / "import-log.jsonl"
    state = {"files_done": 0, "files_total": tot_files, "bytes_done": 0, "bytes_total": tot_bytes, "current": ""}
    last = [0.0]
    et = _exiftool() if not local else None

    def report(force=False):
        if progress:
            progress(dict(state))
        if force or time.monotonic() - last[0] > 5:
            last[0] = time.monotonic()
            ctx.log(f"  [{state['files_done']}/{tot_files}] {_h(state['bytes_done'])} of {_h(tot_bytes)}")

    def log_rec(e: PlanEntry, status: str, **kw):
        rec = {"ts": now_iso(), "run": run_id, "source": src.id, "source_label": src.label, "item": e.item.id,
               "name": e.item.name, "size": e.item.size, "status": status, "target": e.target,
               "date": e.date.isoformat(timespec="seconds") if e.date else None, "date_source": e.date_source, **kw}
        for p in (lib / LOG, app_log):
            try:
                _append_jsonl(p, rec)
            except OSError as ex:
                ctx.log(f"  (could not write log {p}: {ex})")

    def fetch(e: PlanEntry, twice: bool = False) -> tuple[Path, str]:
        """Download + verify. Returns (temp path, "sha:size"); raises ValueError on a verification failure.
        twice: no local path to re-read, so download a second time and compare (for a delete-after of an item whose
        size the device doesn't say, which the size check can't cover)."""
        it = e.item
        tmp = tmpdir / f"{secrets.token_hex(6)}.part"
        base = state["bytes_done"]

        def prog(n: int):
            if ctx.cancelled():
                raise _Cancelled()
            state["bytes_done"] = base + max(0, int(n))
            report()
        try:
            src.fetch(it, tmp, prog)
            with open(tmp, "rb+") as f:
                os.fsync(f.fileno())
            size = tmp.stat().st_size
            if it.size >= 0 and size != it.size:
                raise ValueError(f"size mismatch: device says {it.size} bytes, copy has {size}")
            _uncache(tmp)
            sha = sha256_file(tmp, ctx.cancelled)
            lp = local(it) if local else None
            if verify and lp is not None:
                _uncache(lp)
                again = sha256_file(lp, ctx.cancelled)
                if again != sha:
                    raise ValueError("the copy differs from the original (checksum mismatch)")
            elif verify and twice:
                tmp2 = tmpdir / f"{secrets.token_hex(6)}.part"
                try:
                    src.fetch(it, tmp2, prog)
                    again = sha256_file(tmp2, ctx.cancelled)
                finally:
                    tmp2.unlink(missing_ok=True)
                if again != sha:
                    raise ValueError("two downloads of it differ (checksum mismatch)")
            return tmp, f"{sha}:{size}"
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        finally:
            state["bytes_done"] = base

    try:
        for group in plan.groups():
            if ctx.cancelled():
                break
            verified: list[PlanEntry] = []
            gdir, gsuf = None, 0
            for e in group:
                if ctx.cancelled():
                    break
                it = e.item
                state["current"] = it.id
                try:
                    if e.action in ("duplicate", "imported"):
                        res["duplicates" if e.action == "duplicate" else "skipped"] += 1
                        if not delete_after:
                            continue
                        lib_copy = lib / e.target if e.target else None
                        if not lib_copy or not lib_copy.is_file() or (it.size >= 0 and lib_copy.stat().st_size != it.size):
                            ctx.log(f"  keep {it.id} on the device: its library copy is missing")
                            continue
                        lp = local(it) if local else None          # re-check before deleting anything
                        if lp is not None:
                            key = f"{sha256_file(lp, ctx.cancelled)}:{lp.stat().st_size}"
                        else:
                            tmp, key = fetch(e)
                            tmp.unlink(missing_ok=True)
                        if key.split(":")[0] != sha256_file(lib_copy):
                            ctx.log(f"  keep {it.id} on the device: it differs from {e.target}")
                            continue
                        idx.add(key, e.target, src.id, it)
                        verified.append(e)
                        continue
                    twice = delete_after and it.size < 0 and not (local and local(it))
                    tmp, key = fetch(e, twice)
                    sha = key.split(":")[0]
                    same = idx.files.get(key)                       # the index may be stale (file replaced/edited)
                    if same is not None and not (_size_is(lib / same, _key_size(key))
                                                 and sha256_file(lib / same, ctx.cancelled) == sha):
                        idx.forget(key)
                        same = None
                    plain = f"{e.target.rsplit('/', 1)[0]}/{fs_name(it.name)}" if "/" in e.target else fs_name(it.name)
                    pp = lib / plain
                    if same is None and _size_is(pp, _key_size(key)) and sha256_file(pp) == sha:
                        same = plain                                # copied before a crash, index not saved
                    if same is not None:
                        e.action, e.target = "duplicate", same
                        tmp.unlink(missing_ok=True)
                        idx.add(key, e.target, src.id, it)
                        res["duplicates"] += 1
                        ctx.log(f"  {it.id}: already in the library as {e.target}")
                        log_rec(e, "duplicate", sha256=key.split(":")[0])
                        verified.append(e)
                        state["files_done"] += 1
                        continue
                    if gdir is None:
                        gdir = e.target.rsplit("/", 1)[0] if "/" in e.target else ""
                        if et and e.date_source in ("device", "mtime", "unknown"):
                            d, cam = date_from_exiftool(next(iter(et.read([tmp]).values()), {}))
                            if d:
                                d += dt.timedelta(seconds=plan.clock_offset)
                                ndir = target_dir(plan.layout, d, cam or e.camera, it.kind, it.name.rsplit(".", 1)[-1],
                                                  src.label)
                                if ndir != gdir:
                                    ctx.log(f"  date from the file ({d:%Y-%m-%d %H:%M}): {gdir} -> {ndir}")
                                gdir = ndir
                                for x in group:
                                    x.date, x.date_source, x.camera = d, "exif", cam or x.camera
                        gsuf = _group_suffix(lib, gdir, [x.item.name for x in group if x.action == "copy"])
                    e.target = _place(tmp, lib, gdir, suffixed(fs_name(it.name), gsuf))
                    idx.add(key, e.target, src.id, it)
                    res["copied"] += 1
                    res["copied_paths"].append(str(lib / e.target))
                    res["bytes"] += max(it.size, 0)
                    state["files_done"] += 1
                    state["bytes_done"] += max(it.size, 0)
                    ctx.log(f"  {it.id} -> {e.target}")
                    log_rec(e, "copied", sha256=key.split(":")[0],
                            verified="sha256 re-read" if (verify and local and local(it))
                            else "sha256 of two downloads" if (verify and twice) else "size")
                    verified.append(e)
                    if idx.dirty >= 25:
                        idx.save()
                    report()
                except _Cancelled:
                    ctx.log(f"  cancelled during {it.id}")
                    break
                except (OSError, ValueError, BadInput) as ex:
                    res["failed"].append({"id": it.id, "error": str(ex)})
                    ctx.log(f"  FAILED {it.id}: {ex}")
                    log_rec(e, "failed", error=str(ex))
                    if isinstance(ex, OSError) and ex.errno in (errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)):
                        res["disk_full"] = True                    # every further copy would fail the same way
                        ctx.log(f"  stopping: {lib} is full")
                        break
            idx.save()
            if delete_after and not ctx.cancelled() and group and len(verified) == len(group):
                _delete_group(src, group, ctx, res, log_rec, run_id)
            elif delete_after and group and not ctx.cancelled():
                ctx.log(f"  keeping {group[0].group} on the device: not every file in it was verified")
            if res.get("disk_full"):
                break
    finally:
        idx.save()
        if et:
            et.close()
        shutil.rmtree(tmpdir, ignore_errors=True)
        lockf.close()
    res["cancelled"] = ctx.cancelled()
    report(force=True)
    ctx.log(f"imported {res['copied']} file(s) ({_h(res['bytes'])}), {res['duplicates']} already in the library, "
            f"{res['skipped']} imported earlier, {len(res['failed'])} failed"
            + (f", {res['deleted']} deleted from the device" if delete_after else "")
            + (" — stopped: the library's disk is full" if res.get("disk_full") else "")
            + (" — cancelled; run again to resume" if res["cancelled"] else ""))
    return res


def _delete_group(src: MediaSource, group: list[PlanEntry], ctx: Ctx, res: dict, log_rec, run_id: str):
    from ..undo import UndoLog
    did = []
    for e in group:
        try:
            src.delete(e.item)
            res["deleted"] += 1
            did.append({"op": "delete-from-device", "item": e.item.id, "copy": e.target})
            ctx.log(f"  deleted {e.item.id} from {src.label} (copy: {e.target})")
            log_rec(e, "deleted")
        except (OSError, BadInput) as ex:
            res["failed"].append({"id": e.item.id, "error": f"delete: {ex}"})
            ctx.log(f"  could not delete {e.item.id}: {ex}")
    if did:
        UndoLog(f"media-{src.id}").add("delete-from-device", src.label, did, None, batch=run_id,
                                       detail=f"{len(did)} file(s)",
                                       note="irreversible: deleted from the device after the copy was verified")


def _h(n: int) -> str:
    n = float(max(n, 0))
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1000 or u == "TB":
            return f"{n:.0f} {u}" if u == "B" else f"{n:.1f} {u}"
        n /= 1000
    return ""
