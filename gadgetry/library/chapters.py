"""GoPro chapters: group the files of a split recording, and join them into one file losslessly with ffmpeg.

A GoPro splits a long recording into chapters (about 4 GB each, 12 GB on newer cameras; GoPro Labs, "Larger Chapter
Support", https://gopro.github.io/labs/control/chapters). Names (GoPro's "Camera File Naming Convention" support
article, https://community.gopro.com/s/article/GoPro-Camera-File-Naming-Convention , a script-only page that
couldn't be read automatically; the rules below agree with GoPro's media list in the Open GoPro spec and with
third-party write-ups such as https://flaviocopes.com/apps/tutorials/gopro-file-names-explained/):
- HERO6 and newer: GXccnnnn.MP4 (HEVC) or GHccnnnn.MP4 (H.264): cc = chapter from 01, nnnn = file number.
  GLccnnnn.LRV is the low-resolution proxy (not merged).
- HERO5 and older: GOPRnnnn.MP4 is the first chapter, then GP01nnnn.MP4 the second, GP02nnnn.MP4 the third...
- MAX: GSccnnnn.360. Grouped, but not merged (see NO_360).

Merging uses ffmpeg's concat demuxer with stream copy (no re-encoding). ffmpeg is an optional external program,
like exiftool and ffprobe: without it, merge says how to install it; grouping and the GPX export don't need it.
The command (exact text in `MergePlan.cmd`, shown by a dry run):

    ffmpeg -hide_banner -nostdin -loglevel error -n -f concat -safe 0 -i LIST
           -map 0:V -map 0:A -map 0:G -c copy -tag:d gpmd -metadata creation_time=T -f mp4
           -progress pipe:1 -nostats OUT.partial

where V, A and G are the video, audio and GPMF ('gpmd') stream indexes ffprobe finds in the first chapter (every
chapter must have the same layout). Kept: video, audio, the GPMF telemetry track (sample entry 'gpmd', handler
'meta', so the merged file still gives a GPX) and the first chapter's creation time. Dropped: the 'tmcd' timecode
track (ffmpeg can't copy it into MP4 and it only holds chapter 1's start timecode), GoPro's undocumented 'fdsc'
track, and the moov/udta box (camera settings, HiLights; GoPro's own recipe restores it with their udtacopy tool).
The originals are never modified or deleted; the output is written as a hidden .partial file, checked (duration
within 1 s or 0.5 % of the chapters' sum, the gpmd track present with all its samples), then renamed.

On ffmpeg 4.4.2 the commonly posted recipe `-map 0:v -map 0:a -map 0:d? -copy_unknown -c copy -tag:d gpmd
-ignore_unknown` gives the same streams on synthesized GoPro-like files (tmcd is an unknown codec there and is
ignored). Explicit indexes are used instead so what's kept doesn't depend on how a given ffmpeg classifies tmcd
and fdsc, and `-tag:d gpmd` can only ever apply to the real gpmd stream.

API (also for the GUI):
    recs = group(paths) / scan(paths)            # Recordings with ordered chapters, gaps, mergeability
    plans = plan_merges(imported_paths, out_dir) # one MergePlan per recording with 2+ chapters (problems listed)
    res = merge(plan, ctx, progress=cb)          # dry-run aware, cancellable (ctx.cancel_event), progress dicts
"""
from __future__ import annotations

import os
import queue
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable

from ..common import NO_WINDOW, BadInput, Ctx, host_os

_NEW = re.compile(r"^G([HX])(\d\d)(\d{4})\.(MP4)$", re.I)        # HERO6+: GX010123.MP4 / GH010123.MP4
_OLD_FIRST = re.compile(r"^GOPR(\d{4})\.(MP4)$", re.I)           # HERO5 and older, first chapter
_OLD_NEXT = re.compile(r"^GP(\d\d)(\d{4})\.(MP4)$", re.I)        # HERO5 and older, chapter cc+1
_MAX = re.compile(r"^GS(\d\d)(\d{4})\.(360)$", re.I)             # MAX
VIDEO_EXTS = {".mp4", ".360", ".mov"}

NO_360 = ("MAX .360 recordings are grouped but not merged: a .360 file holds two video streams (one per lens) and "
          "GoPro metadata in the file header (udta) that GoPro Player and Quik need to recognise it as 360 video. "
          "ffmpeg's concat doesn't carry that header, so a merged file wouldn't open as 360 video. GoPro's own recipe "
          "(GoPro Labs, Larger Chapter Support) needs their udtacopy tool afterwards; or join the chapters on export "
          "in GoPro Player.")
TOLERANCE_S, TOLERANCE_FRAC = 1.0, 0.005


# ---- naming and grouping ---------------------------------------------------------------------------------------
@dataclass
class Chapter:
    path: Path
    chapter: int                         # 1 = first
    size: int = -1


@dataclass
class Recording:
    folder: Path
    family: str                          # 'GX', 'GH', 'GOPR', 'GS' ('' for a loose, non-GoPro-named file)
    number: str                          # the 4-digit file number (or the file stem for a loose file)
    ext: str                             # extension of the files, as on disk ('MP4', '360')
    chapters: list[Chapter] = field(default_factory=list)

    @property
    def kind(self) -> str:
        return "360" if self.family == "GS" else "video"

    @property
    def name(self) -> str:
        """The first chapter's stem, whether or not it is present: GX010123, GOPR0123, GS010123."""
        if self.family == "GOPR":
            return f"GOPR{self.number}"
        if self.family:
            return f"{self.family}01{self.number}"
        return self.number

    @property
    def missing(self) -> list[int]:
        have = {c.chapter for c in self.chapters}
        return [n for n in range(1, max(have, default=0) + 1) if n not in have]

    @property
    def size(self) -> int:
        return sum(max(c.size, 0) for c in self.chapters)

    @property
    def merged_name(self) -> str:
        return f"{self.name}-merged.{self.ext}"

    def chapter_file(self, n: int) -> str:
        if self.family == "GOPR":
            return f"GOPR{self.number}.{self.ext}" if n == 1 else f"GP{n - 1:02d}{self.number}.{self.ext}"
        return f"{self.family}{n:02d}{self.number}.{self.ext}"

    def gap_message(self) -> str:
        if not self.missing:
            return ""
        names = ", ".join(f"{n} ({self.chapter_file(n)})" for n in self.missing)
        return (f"{self.name}: chapter{'s' if len(self.missing) > 1 else ''} {names} missing from {self.folder}; "
                "a merge would leave a jump in the video, so it is refused. Copy the missing file(s) from the card "
                "and try again.")

    def mergeable(self) -> tuple[bool, str]:
        if self.kind == "360":
            return False, NO_360
        if self.missing:
            return False, self.gap_message()
        if len(self.chapters) < 2:
            return False, f"{self.name}: a single chapter, nothing to merge"
        return True, ""


def parse_name(name: str) -> tuple[str, str, int, str] | None:
    """File name -> (family, file number, chapter (1 = first), extension), or None if it isn't a GoPro chapter."""
    if m := _NEW.match(name):
        ch = int(m[2])
        return (f"G{m[1].upper()}", m[3], ch, m[4]) if ch >= 1 else None
    if m := _OLD_FIRST.match(name):
        return "GOPR", m[1], 1, m[2]
    if m := _OLD_NEXT.match(name):
        ch = int(m[1])
        return ("GOPR", m[2], ch + 1, m[3]) if ch >= 1 else None
    if m := _MAX.match(name):
        ch = int(m[1])
        return ("GS", m[2], ch, m[3]) if ch >= 1 else None
    return None


def _size(p: Path) -> int:
    try:
        return p.stat().st_size
    except OSError:
        return -1


def group(paths: Iterable, *, loose: bool = False) -> list[Recording]:
    """Group files into recordings (same folder, family and file number), chapters in order. Non-GoPro names are
    ignored, or with loose=True each video file (.mp4/.360/.mov) becomes a one-file recording of its own."""
    recs: dict[tuple, Recording] = {}
    seen: set[str] = set()
    for p in paths:
        p = Path(p)
        key_path = os.path.normcase(os.path.abspath(p))
        if key_path in seen:
            continue
        seen.add(key_path)
        info = parse_name(p.name)
        if info is None:
            if loose and p.suffix.lower() in VIDEO_EXTS:
                recs[(str(p.parent), "", p.name)] = Recording(p.parent, "", p.stem, p.suffix.lstrip("."),
                                                               [Chapter(p, 1, _size(p))])
            continue
        fam, num, ch, ext = info
        k = (str(p.parent), fam, num)
        rec = recs.get(k)
        if rec is None:
            rec = recs[k] = Recording(p.parent, fam, num, ext)
        if any(c.chapter == ch for c in rec.chapters):
            continue
        rec.chapters.append(Chapter(p, ch, _size(p)))
    out = list(recs.values())
    for r in out:
        r.chapters.sort(key=lambda c: c.chapter)
        first = next((c for c in r.chapters if c.chapter == 1), r.chapters[0])
        r.ext = first.path.suffix.lstrip(".") or r.ext
    out.sort(key=lambda r: (str(r.folder), r.number, r.family))
    return out


def scan(paths: Iterable, *, recursive: bool = True) -> list[Path]:
    """Files given, plus the files inside folders given (hidden folders skipped). Order is stable."""
    files: list[Path] = []
    for p in paths:
        p = Path(p)
        if p.is_dir():
            if recursive:
                for root, dirs, names in os.walk(p):
                    dirs[:] = sorted(d for d in dirs if not d.startswith("."))
                    files += [Path(root) / n for n in sorted(names) if not n.startswith(".")]
            else:
                files += sorted(c for c in p.iterdir() if c.is_file() and not c.name.startswith("."))
        elif p.exists():
            files.append(p)
        else:
            raise BadInput(f"{p}: no such file or folder")
    return files


# ---- ffmpeg ----------------------------------------------------------------------------------------------------
def install_hint(platform: str | None = None) -> str:
    plat = host_os(platform)
    if plat == "windows":
        return ("ffmpeg isn't installed. Install it with `winget install Gyan.FFmpeg` (or a build linked from "
                "https://ffmpeg.org/download.html, e.g. gyan.dev or BtbN), make sure ffmpeg.exe and ffprobe.exe are "
                "on PATH (or set GADGETRY_FFMPEG to ffmpeg.exe), then restart Gadgetry.")
    if plat == "mac":
        return ("ffmpeg isn't installed. Install it with Homebrew: `brew install ffmpeg` (or a build linked from "
                "https://ffmpeg.org/download.html), then restart Gadgetry.")
    return ("ffmpeg isn't installed. Install it with `sudo apt install ffmpeg` (Debian, Ubuntu, Pop!_OS; Fedora: "
            "`sudo dnf install ffmpeg`), then try again.")


def find_ffmpeg(env: dict | None = None, platform: str | None = None) -> tuple[str | None, str | None]:
    """(ffmpeg, ffprobe) paths, or None for each one not found. $GADGETRY_FFMPEG names ffmpeg (ffprobe is looked
    for next to it); then PATH; then Homebrew's folders on macOS and the winget/Scoop/Chocolatey shims on Windows."""
    env = os.environ if env is None else env
    plat = host_os(platform)
    exe = ".exe" if plat == "windows" else ""
    dirs: list[str] = []
    if env.get("GADGETRY_FFMPEG"):
        dirs.append(str(Path(env["GADGETRY_FFMPEG"]).parent))
    dirs += (env.get("PATH") or "").split(os.pathsep)
    if plat == "mac":
        dirs += ["/opt/homebrew/bin", "/usr/local/bin"]
    elif plat == "windows":
        local = env.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        dirs += [str(Path(sys.executable).parent), str(Path(local) / "Microsoft" / "WinGet" / "Links"),
                 str(Path.home() / "scoop" / "shims"), r"C:\ProgramData\chocolatey\bin"]

    def look(name: str) -> str | None:
        if name == "ffmpeg" and env.get("GADGETRY_FFMPEG") and os.path.isfile(env["GADGETRY_FFMPEG"]):
            return env["GADGETRY_FFMPEG"]
        for d in dirs:
            if d and os.path.isfile(c := os.path.join(d, name + exe)) and os.access(c, os.X_OK):
                return c
        return None
    return look("ffmpeg"), look("ffprobe")


def _ffprobe(ffprobe: str, path: Path) -> dict:
    import json
    cmd = [ffprobe, "-v", "error", "-show_entries",
           "format=duration:format_tags=creation_time:stream=index,codec_type,codec_name,codec_tag_string:"
           "stream_tags=handler_name", "-of", "json", str(path)]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=120, **NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise BadInput(f"ffprobe couldn't read {path.name}: {e}")
    if r.returncode != 0:
        raise BadInput(f"ffprobe couldn't read {path.name}: {(r.stderr or '').strip()[:300]}")
    try:
        return json.loads(r.stdout or "{}")
    except ValueError:
        raise BadInput(f"ffprobe gave unreadable output for {path.name}")


DROP_WHY = {"tmcd": "timecode track: ffmpeg can't copy it into MP4; it only holds chapter 1's start timecode",
            "fdsc": "GoPro's undocumented fdsc track"}


def select_streams(info: dict) -> tuple[list[dict], list[dict]]:
    """(kept, dropped) streams of a chapter: video, audio and the GPMF 'gpmd' track are kept."""
    kept, dropped = [], []
    for s in info.get("streams") or []:
        tag = str(s.get("codec_tag_string") or "")
        row = {"index": int(s.get("index", -1)), "type": s.get("codec_type") or "?", "codec": s.get("codec_name") or "",
               "tag": tag, "handler": str((s.get("tags") or {}).get("handler_name", "")).strip()}
        if row["type"] in ("video", "audio") or tag == "gpmd":
            kept.append(row)
        else:
            row["why"] = DROP_WHY.get(tag, f"{row['type']} stream {tag or row['codec'] or '?'}: not needed")
            dropped.append(row)
    return kept, dropped


def _layout(kept: list[dict]) -> list[tuple]:
    return [(s["index"], s["type"], s["tag"] if s["tag"] == "gpmd" else s["codec"]) for s in kept]


@dataclass
class MergePlan:
    recording: Recording
    output: Path
    inputs: list[Path]
    kept: list[dict] = field(default_factory=list)
    dropped: list[dict] = field(default_factory=list)
    durations: list[float] = field(default_factory=list)
    creation_time: str = ""
    cmd: list[str] = field(default_factory=list)
    concat_list: Path | None = None
    concat_text: str = ""
    problems: list[str] = field(default_factory=list)
    ffmpeg: str | None = None
    ffprobe: str | None = None

    @property
    def ok(self) -> bool:
        return not self.problems

    @property
    def partial(self) -> Path:
        return self.output.with_name(f".{self.output.stem}.partial{self.output.suffix}")

    @property
    def total_duration(self) -> float:
        return sum(self.durations)

    @property
    def input_size(self) -> int:
        return self.recording.size

    def command_text(self) -> str:
        if not self.cmd:
            return ""
        return subprocess.list2cmdline(self.cmd) if host_os() == "windows" else shlex.join(self.cmd)

    def to_dict(self) -> dict:
        return {"recording": self.recording.name, "output": str(self.output), "inputs": [str(p) for p in self.inputs],
                "kept": self.kept, "dropped": self.dropped, "duration_s": round(self.total_duration, 3),
                "size": self.input_size, "cmd": self.command_text(), "concat_list": self.concat_text,
                "problems": self.problems}


def _concat_line(p: Path) -> str:
    s = str(p.resolve())
    if "\n" in s or "\r" in s:
        raise BadInput(f"{p}: a file name with a line break can't go into ffmpeg's concat list")
    return "file '" + s.replace("'", "'\\''") + "'"


def build_command(plan: MergePlan) -> None:
    gp = any(s["tag"] == "gpmd" for s in plan.kept)
    cmd = [plan.ffmpeg or "ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-n",
           "-f", "concat", "-safe", "0", "-i", str(plan.concat_list)]
    for s in plan.kept:
        cmd += ["-map", f"0:{s['index']}"]
    cmd += ["-c", "copy"]
    if gp:
        cmd += ["-tag:d", "gpmd"]
    if plan.creation_time:
        cmd += ["-metadata", f"creation_time={plan.creation_time}"]
    cmd += ["-f", "mp4", "-progress", "pipe:1", "-nostats", str(plan.partial)]
    plan.cmd = cmd
    plan.concat_text = "ffconcat version 1.0\n" + "".join(_concat_line(p) + "\n" for p in plan.inputs)


def plan_merge(rec: Recording, out_dir=None, *, ffmpeg: tuple | None = None) -> MergePlan:
    """A MergePlan for one recording. Reads the chapters with ffprobe (read-only) when ffmpeg is installed.
    Problems (gaps, .360, ffmpeg missing, output exists, chapters that differ) are listed, never raised."""
    out = Path(out_dir) if out_dir else rec.folder
    plan = MergePlan(rec, out / rec.merged_name, [c.path for c in rec.chapters])
    plan.concat_list = out / f".{Path(rec.merged_name).stem}.concat.txt"
    ok, why = rec.mergeable()
    if not ok:
        plan.problems.append(why)
        return plan
    if plan.output.exists():
        plan.problems.append(f"{plan.output} already exists (delete or move it to merge again)")
    if out_dir and not out.is_dir():
        plan.problems.append(f"{out}: no such folder")
    plan.ffmpeg, plan.ffprobe = ffmpeg or find_ffmpeg()
    if not plan.ffmpeg or not plan.ffprobe:
        plan.problems.append(install_hint())
        return plan
    try:
        layouts = []
        for i, p in enumerate(plan.inputs):
            info = _ffprobe(plan.ffprobe, p)
            kept, dropped = select_streams(info)
            if i == 0:
                plan.kept, plan.dropped = kept, dropped
                plan.creation_time = str(((info.get("format") or {}).get("tags") or {}).get("creation_time", ""))
            layouts.append(_layout(kept))
            try:
                plan.durations.append(float((info.get("format") or {}).get("duration") or 0))
            except ValueError:
                plan.durations.append(0.0)
        if not any(s["type"] == "video" for s in plan.kept):
            plan.problems.append(f"{rec.name}: ffprobe finds no video stream in {plan.inputs[0].name}")
        for p, lay in zip(plan.inputs[1:], layouts[1:]):
            if lay != layouts[0]:
                plan.problems.append(f"{p.name} has different streams from {plan.inputs[0].name} "
                                     f"({lay} vs {layouts[0]}): not chapters of one recording?")
        build_command(plan)
    except BadInput as e:
        plan.problems.append(str(e))
    return plan


def plan_merges(paths: Iterable, out_dir=None, *, ffmpeg: tuple | None = None) -> list[MergePlan]:
    """For the import-time option and the CLI: files and/or folders -> one MergePlan per recording that has more
    than one chapter (or a gap: a lone GX020123 is reported, not silently skipped). Check plan.ok / plan.problems."""
    recs = group(scan(paths))
    tools = ffmpeg or find_ffmpeg()
    return [plan_merge(r, out_dir, ffmpeg=tools) for r in recs if len(r.chapters) > 1 or r.missing]


# ---- running ffmpeg --------------------------------------------------------------------------------------------
class _Failed(Exception):
    pass


def _pump(stream, put) -> None:
    try:
        for line in stream:
            put(line)
    except (OSError, ValueError):                  # closed underneath us after a cancel
        pass


def _unlink(p: Path | None) -> None:
    if p is None:
        return
    try:
        p.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        pass


def verify(plan: MergePlan, path: Path) -> dict:
    """Duration about the chapters' sum and, when the chapters had one, a gpmd track (ffprobe and gpmf.py agree:
    sample entry 'gpmd', handler 'meta', no samples lost). Raises _Failed with the reason."""
    from . import gpmf
    info = _ffprobe(plan.ffprobe, path)
    try:
        dur = float((info.get("format") or {}).get("duration") or 0)
    except ValueError:
        dur = 0.0
    want = plan.total_duration
    if want and abs(dur - want) > max(TOLERANCE_S, TOLERANCE_FRAC * want):
        raise _Failed(f"the merged file is {dur:.2f} s long, the chapters add up to {want:.2f} s")
    res = {"duration_s": round(dur, 3), "streams": [(s.get("codec_type"), s.get("codec_tag_string"))
                                                    for s in info.get("streams") or []]}
    if any(s["tag"] == "gpmd" for s in plan.kept):
        if not any(s.get("codec_tag_string") == "gpmd" for s in info.get("streams") or []):
            raise _Failed("the GPMF telemetry stream (gpmd) is missing from the merged file")
        try:
            mv = gpmf.probe(path)
            tr = mv.telemetry_track()
            want_n = sum((gpmf.probe(p).telemetry_track() or gpmf.Track()).count for p in plan.inputs)
        except (OSError, gpmf.GPMFError) as e:
            raise _Failed(f"couldn't read the merged file's tracks: {e}")
        if tr is None or tr.handler != "meta":
            raise _Failed("the merged file's telemetry track lost its 'meta' handler / 'gpmd' sample entry")
        if tr.count < want_n - len(plan.inputs):
            raise _Failed(f"the merged telemetry track has {tr.count} samples, the chapters {want_n}")
        res["gpmd_samples"] = tr.count
    return res


def merge(plan: MergePlan, ctx: Ctx | None = None, progress: Callable[[dict], None] | None = None) -> dict:
    """Run one plan. Dry run: logs the exact command and the concat list, runs nothing. Otherwise checks free
    space, runs ffmpeg (progress(dict) with fraction, out_time_s, total_s, bytes; cancel via ctx), verifies, and
    renames the .partial into place; on any failure or cancel the partial output is deleted. Returns a dict with
    status 'merged' | 'dry-run' | 'cancelled' | 'failed' and details. Raises BadInput if the plan has problems."""
    ctx = ctx or Ctx(log=lambda m: None)
    if plan.problems:
        raise BadInput("; ".join(plan.problems))
    res = {"recording": plan.recording.name, "output": str(plan.output), "inputs": [str(p) for p in plan.inputs],
           "kept": plan.kept, "dropped": plan.dropped, "cmd": plan.command_text(), "status": ""}
    if ctx.dry_run:
        ctx.log(f"[dry-run] {plan.command_text()}")
        ctx.log(f"[dry-run] concat list {plan.concat_list}:\n" + plan.concat_text.rstrip())
        res["status"] = "dry-run"
        return res
    out_dir = plan.output.parent
    free = shutil.disk_usage(out_dir).free
    if free < plan.input_size:
        raise BadInput(f"not enough free space in {out_dir}: the merged file needs about {plan.input_size} bytes, "
                       f"{free} are free")
    if plan.output.exists():
        raise BadInput(f"{plan.output} already exists")
    _unlink(plan.partial)
    t0 = time.monotonic()
    proc, readers = None, []
    try:
        plan.concat_list.write_text(plan.concat_text, encoding="utf-8")
        ctx.log(f"merging {len(plan.inputs)} chapters of {plan.recording.name} into {plan.output.name}")
        proc = subprocess.Popen(plan.cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
                                text=True, encoding="utf-8", errors="replace", **NO_WINDOW)
        if ctx.job is not None and hasattr(ctx.job, "procs"):
            ctx.job.procs.append(proc)
        lines: queue.Queue = queue.Queue()
        errs: deque = deque(maxlen=40)
        readers = [threading.Thread(target=_pump, args=(proc.stdout, lines.put), daemon=True),
                   threading.Thread(target=_pump, args=(proc.stderr, lambda l: errs.append(l.rstrip())), daemon=True)]
        for r in readers:
            r.start()
        state: dict = {}
        total = plan.total_duration
        while True:
            if ctx.cancelled():
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                ctx.log("merge cancelled; the partial file was deleted")
                res["status"] = "cancelled"
                return res
            try:
                line = lines.get(timeout=0.25)
            except queue.Empty:
                if proc.poll() is not None and lines.empty():
                    break
                continue
            k, _, v = line.strip().partition("=")
            state[k] = v
            if k == "progress" and progress:
                us = state.get("out_time_us") or state.get("out_time_ms") or "0"
                try:
                    t = max(0.0, int(us) / 1e6)
                except ValueError:
                    t = 0.0
                try:
                    nbytes = int(state.get("total_size") or 0)
                except ValueError:
                    nbytes = 0
                progress({"fraction": min(1.0, t / total) if total else 0.0, "out_time_s": t, "total_s": total,
                          "bytes": nbytes, "bytes_total": plan.input_size, "done": v == "end"})
        rc = proc.wait()
        if rc != 0:
            raise _Failed(f"ffmpeg failed (exit {rc}): " + (" | ".join(errs) or "no message"))
        check = verify(plan, plan.partial)
        try:
            os.link(plan.partial, plan.output)           # never over a file that appeared meanwhile (the .partial
        except FileExistsError:                          # name is removed in `finally`)
            raise _Failed(f"{plan.output} appeared while merging; not overwritten")
        except OSError:                                  # no hard links here (exFAT/FAT)
            if plan.output.exists():
                raise _Failed(f"{plan.output} appeared while merging; not overwritten")
            os.replace(plan.partial, plan.output)
        res.update(check)
        res["status"] = "merged"
        res["seconds"] = round(time.monotonic() - t0, 1)
        ctx.log(f"wrote {plan.output} ({check['duration_s']} s; kept "
                + ", ".join(f"{s['type']} {s['tag'] or s['codec']}" for s in plan.kept)
                + (f"; dropped {', '.join(s['tag'] or s['codec'] for s in plan.dropped)}" if plan.dropped else "") + ")")
        return res
    except (_Failed, BadInput) as e:
        res["status"], res["error"] = "failed", str(e)
        ctx.log(f"merge of {plan.recording.name} failed: {e}")
        return res
    except OSError as e:
        res["status"], res["error"] = "failed", f"couldn't run ffmpeg: {e}"
        ctx.log(res["error"])
        return res
    finally:
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait()
        if proc is not None:
            for r in readers:
                r.join(timeout=2)
            for s in (proc.stdout, proc.stderr):
                try:
                    s.close()
                except (OSError, ValueError):
                    pass
            if ctx.job is not None and proc in getattr(ctx.job, "procs", []):
                ctx.job.procs.remove(proc)
        _unlink(plan.partial)
        _unlink(plan.concat_list)


def merge_all(plans: list[MergePlan], ctx: Ctx | None = None,
              progress: Callable[[MergePlan, dict], None] | None = None) -> list[dict]:
    """Every plan that can run, one after another; plans with problems give status 'skipped' with the reason.
    A failure doesn't stop the others; cancel stops after the current one."""
    ctx = ctx or Ctx(log=lambda m: None)
    out = []
    for p in plans:
        if ctx.cancelled():
            break
        if p.problems:
            out.append({"recording": p.recording.name, "status": "skipped", "error": "; ".join(p.problems)})
            continue
        out.append(merge(p, ctx, (lambda st, p=p: progress(p, st)) if progress else None))
    return out
