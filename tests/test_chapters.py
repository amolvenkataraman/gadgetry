"""GoPro chapter grouping and the lossless ffmpeg merge (chapters.py). Merges run the real ffmpeg on tiny MP4s
synthesized by test_gpmf's builder (PNG video + tmcd + gpmd), in scratch folders only; skipped without ffmpeg."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from harness import PKG, SCRATCH

import test_gopro  # noqa: F401  (camera guard: requests only to 127.0.0.1)
from test_gpmf import T0, accl_payload, build_mp4, gps5_payload, hlmt_gpmf, track

from gadgetry.library import chapters, gpmf
from gadgetry.common import BadInput, Ctx

HAS_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))
QUIET = dict(log=lambda m: None)


def touch(p: Path, size: int = 10) -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"\0" * size)
    return p


def chapter_files(folder: Path, name: str = "GX0{ch}0123.MP4", n: int = 3, seconds: int = 2, **kw) -> list[Path]:
    """n chapters of one continuous walk (GPS5, 10 Hz), each with a PNG video track and a tmcd track."""
    tr = track(n * seconds, T0)
    folder.mkdir(parents=True, exist_ok=True)
    out = []
    for ch in range(1, n + 1):
        pl = [gps5_payload(tr[(ch - 1) * seconds + i], T0 + dt.timedelta(seconds=(ch - 1) * seconds + i))
              for i in range(seconds)]
        out.append(build_mp4(folder / name.format(ch=ch), pl, video=True, tmcd=True, **kw))
    return out


def sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


class Scratch(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="chapters-", dir=SCRATCH))

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)


class NamingTest(unittest.TestCase):
    def test_parse_names(self):
        p = chapters.parse_name
        self.assertEqual(p("GX010123.MP4"), ("GX", "0123", 1, "MP4"))
        self.assertEqual(p("GH030045.MP4"), ("GH", "0045", 3, "MP4"))
        self.assertEqual(p("gx020123.mp4"), ("GX", "0123", 2, "mp4"))           # lower case (FAT, other tools)
        self.assertEqual(p("GOPR0007.MP4"), ("GOPR", "0007", 1, "MP4"))          # HERO5 and older: first chapter
        self.assertEqual(p("GP010007.MP4"), ("GOPR", "0007", 2, "MP4"))          # GP01 is the SECOND chapter
        self.assertEqual(p("GP020007.MP4"), ("GOPR", "0007", 3, "MP4"))
        self.assertEqual(p("GS010009.360"), ("GS", "0009", 1, "360"))            # MAX
        for other in ("GL010123.LRV", "GX010123.THM", "GOPR0007.JPG", "G0010001.JPG", "GX000123.MP4", "GP000007.MP4",
                      "VID_20240501.mp4", "GX010123_1.MP4", "GS010009.MP4"):
            self.assertIsNone(p(other), other)


class GroupTest(Scratch):
    def test_all_schemes_grouped_and_ordered(self):
        d = self.dir
        files = [touch(d / n, s) for n, s in (("GX030123.MP4", 3), ("GX010123.MP4", 1), ("GX020123.MP4", 2),
                                               ("GH010123.MP4", 5),                     # other codec: other recording
                                               ("GP010007.MP4", 7), ("GOPR0007.MP4", 7), ("GP020007.MP4", 7),
                                               ("GS020009.360", 9), ("GS010009.360", 9),
                                               ("GL010123.LRV", 1), ("GOPR0008.JPG", 1), ("notes.txt", 1))]
        recs = {r.name: r for r in chapters.group(files)}
        self.assertEqual(sorted(recs), ["GH010123", "GOPR0007", "GS010009", "GX010123"])
        gx = recs["GX010123"]
        self.assertEqual([c.path.name for c in gx.chapters], ["GX010123.MP4", "GX020123.MP4", "GX030123.MP4"])
        self.assertEqual((gx.size, gx.missing, gx.merged_name), (6, [], "GX010123-merged.MP4"))
        self.assertEqual(gx.mergeable(), (True, ""))
        old = recs["GOPR0007"]
        self.assertEqual([(c.chapter, c.path.name) for c in old.chapters],
                         [(1, "GOPR0007.MP4"), (2, "GP010007.MP4"), (3, "GP020007.MP4")])
        self.assertEqual(old.merged_name, "GOPR0007-merged.MP4")
        mx = recs["GS010009"]
        self.assertEqual((mx.kind, len(mx.chapters)), ("360", 2))
        ok, why = mx.mergeable()
        self.assertFalse(ok)
        self.assertIn("udta", why)
        self.assertEqual(recs["GH010123"].mergeable()[0], False)                  # one chapter: nothing to merge

    def test_gaps_detected(self):
        d = self.dir
        recs = {r.name: r for r in chapters.group([touch(d / "GX010200.MP4"), touch(d / "GX030200.MP4"),
                                                   touch(d / "GX040200.MP4"), touch(d / "GX020300.MP4"),
                                                   touch(d / "GP010400.MP4"), touch(d / "GP020400.MP4")])}
        self.assertEqual(recs["GX010200"].missing, [2])
        ok, why = recs["GX010200"].mergeable()
        self.assertFalse(ok)
        self.assertIn("chapter 2 (GX020200.MP4) missing", why)
        self.assertEqual(recs["GX010300"].missing, [1])                          # first chapter not copied
        self.assertIn("GX010300.MP4", recs["GX010300"].gap_message())
        self.assertEqual(recs["GOPR0400"].missing, [1])
        self.assertIn("GOPR0400.MP4", recs["GOPR0400"].gap_message())

    def test_folders_kept_apart_and_scan(self):
        a, b = self.dir / "100GOPRO", self.dir / "2024" / "2024-05-01"
        touch(a / "GX010001.MP4")
        touch(b / "GX020001.MP4")
        touch(self.dir / ".hidden" / "GX010001.MP4")
        recs = chapters.group(chapters.scan([self.dir]))
        self.assertEqual(sorted((r.folder.name, [c.chapter for c in r.chapters]) for r in recs),
                         [("100GOPRO", [1]), ("2024-05-01", [2])])
        with self.assertRaises(BadInput):
            chapters.scan([self.dir / "missing"])
        same = chapters.group([a / "GX010001.MP4", a / "GX010001.MP4"])
        self.assertEqual(len(same[0].chapters), 1)
        loose = chapters.group([touch(self.dir / "ride.mp4"), touch(self.dir / "x.txt")], loose=True)
        self.assertEqual([(r.name, r.family) for r in loose], [("ride", "")])


class FfmpegLookupTest(unittest.TestCase):
    def test_install_hints(self):
        self.assertIn("sudo apt install ffmpeg", chapters.install_hint("linux"))
        self.assertIn("winget install Gyan.FFmpeg", chapters.install_hint("win32"))
        self.assertIn("ffmpeg.org/download.html", chapters.install_hint("win32"))
        self.assertIn("brew install ffmpeg", chapters.install_hint("darwin"))

    def test_find_ffmpeg(self):
        d = Path(tempfile.mkdtemp(dir=SCRATCH))
        try:
            for n in ("ffmpeg", "ffprobe"):
                touch(d / n).chmod(0o755)
            self.assertEqual(chapters.find_ffmpeg({"PATH": str(d)}, "linux"), (str(d / "ffmpeg"), str(d / "ffprobe")))
            self.assertEqual(chapters.find_ffmpeg({"PATH": "/nonexistent"}, "linux"), (None, None))
            self.assertEqual(chapters.find_ffmpeg({"PATH": "", "GADGETRY_FFMPEG": str(d / "ffmpeg")}, "linux"),
                             (str(d / "ffmpeg"), str(d / "ffprobe")))
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_missing_ffmpeg_is_a_plan_problem(self):
        d = Path(tempfile.mkdtemp(dir=SCRATCH))
        try:
            files = [touch(d / "GX010001.MP4"), touch(d / "GX020001.MP4")]
            plans = chapters.plan_merges(files, ffmpeg=(None, None))
            self.assertEqual(len(plans), 1)
            self.assertFalse(plans[0].ok)
            self.assertIn(chapters.install_hint(), plans[0].problems)
            with self.assertRaisesRegex(BadInput, "ffmpeg isn't installed"):
                chapters.merge(plans[0], Ctx(**QUIET))
        finally:
            shutil.rmtree(d, ignore_errors=True)


@unittest.skipUnless(HAS_FFMPEG, "ffmpeg/ffprobe not installed")
class MergeTest(Scratch):
    def setUp(self):
        super().setUp()
        self.src = self.dir / "card"
        self.files = chapter_files(self.src, n=3, seconds=2,
                                   udta=hlmt_gpmf([700]), created=dt.datetime(2024, 5, 1, 12, 0))
        self.hashes = {p: sha(p) for p in self.files}
        self.out = self.dir / "out"
        self.out.mkdir()

    def plan(self):
        plans = chapters.plan_merges([self.src], self.out)
        self.assertEqual(len(plans), 1)
        return plans[0]

    def test_dry_run_command_text(self):
        plan = self.plan()
        self.assertEqual(plan.problems, [])
        self.assertEqual(plan.durations, [2.0, 2.0, 2.0])
        partial = self.out / ".GX010123-merged.partial.MP4"
        listf = self.out / ".GX010123-merged.concat.txt"
        self.assertEqual(plan.cmd[1:], ["-hide_banner", "-nostdin", "-loglevel", "error", "-n", "-f", "concat",
                                        "-safe", "0", "-i", str(listf), "-map", "0:0", "-map", "0:2", "-c", "copy",
                                        "-tag:d", "gpmd", "-metadata", f"creation_time={plan.creation_time}",
                                        "-f", "mp4", "-progress", "pipe:1", "-nostats", str(partial)])
        self.assertTrue(plan.creation_time.startswith("2024-05-01T"))
        self.assertEqual([s["tag"] for s in plan.kept], ["png ", "gpmd"])
        self.assertEqual([s["tag"] for s in plan.dropped], ["tmcd"])
        self.assertEqual(plan.concat_text.splitlines(),
                         ["ffconcat version 1.0"] + [f"file '{p.resolve()}'" for p in self.files])
        logs = []
        res = chapters.merge(plan, Ctx(log=logs.append, dry_run=True))
        self.assertEqual(res["status"], "dry-run")
        self.assertIn("[dry-run] " + plan.command_text(), logs)
        self.assertEqual(sorted(os.listdir(self.out)), [])                 # nothing written, not even the list

    def test_merge_keeps_gpmd_and_originals(self):
        plan = self.plan()
        prog = []
        res = chapters.merge(plan, Ctx(**QUIET), progress=prog.append)
        self.assertEqual(res["status"], "merged", res)
        merged = self.out / "GX010123-merged.MP4"
        self.assertEqual(sorted(os.listdir(self.out)), ["GX010123-merged.MP4"])    # partial + list cleaned up
        self.assertEqual({p: sha(p) for p in self.files}, self.hashes)              # originals untouched
        self.assertTrue(prog and prog[-1]["done"])
        self.assertAlmostEqual(res["duration_s"], 6.0, delta=0.1)
        # ffprobe: video + gpmd, the tmcd track dropped, GoPro's handler name kept
        info = json.loads(subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,codec_tag_string:stream_tags=handler_name:"
             "format_tags=creation_time", "-of", "json", str(merged)], capture_output=True, text=True).stdout)
        tags = [(s["codec_type"], s["codec_tag_string"]) for s in info["streams"]]
        self.assertIn(("data", "gpmd"), tags)
        self.assertNotIn("tmcd", [t for _c, t in tags])
        gp = next(s for s in info["streams"] if s["codec_tag_string"] == "gpmd")
        self.assertEqual(gp["tags"]["handler_name"].strip(), "GoPro MET")
        self.assertEqual(info["format"]["tags"]["creation_time"], plan.creation_time)
        # our own parser: handler 'meta', sample entry 'gpmd', every sample, one continuous GPX
        tr = gpmf.probe(merged).telemetry_track()
        self.assertEqual((tr.handler, tr.entry, tr.count), ("meta", "gpmd", 6))
        joined = gpmf.read_recording(self.files)
        one = gpmf.read_telemetry(merged)
        self.assertEqual(len(one.points), len(joined.points))
        self.assertEqual([round(p.t, 3) for p in one.points], [round(p.t, 3) for p in joined.points])
        self.assertEqual([p.utc for p in one.points], [p.utc for p in joined.points])
        self.assertEqual(one.highlights, [])                               # udta isn't carried (documented)
        # a second plan refuses: the output exists
        again = self.plan()
        self.assertTrue(any("already exists" in p for p in again.problems))

    def test_no_space_fails_cleanly(self):
        plan = self.plan()
        with mock.patch.object(chapters.shutil, "disk_usage", return_value=shutil._ntuple_diskusage(1, 1, 10)):
            with self.assertRaisesRegex(BadInput, "not enough free space"):
                chapters.merge(plan, Ctx(**QUIET))
        self.assertEqual(os.listdir(self.out), [])

    def test_failed_verification_deletes_partial(self):
        plan = self.plan()
        with mock.patch.object(chapters, "verify", side_effect=chapters._Failed("gpmd missing (test)")):
            res = chapters.merge(plan, Ctx(**QUIET))
        self.assertEqual((res["status"], res["error"]), ("failed", "gpmd missing (test)"))
        self.assertEqual(os.listdir(self.out), [])

    def test_duration_check(self):
        plan = self.plan()
        plan.durations = [2.0, 2.0, 9.0]                                    # chapters "add up" to 13 s
        res = chapters.merge(plan, Ctx(**QUIET))
        self.assertEqual(res["status"], "failed")
        self.assertIn("13.00 s", res["error"])
        self.assertEqual(os.listdir(self.out), [])

    def test_ffmpeg_error_reported(self):
        plan = self.plan()
        plan.cmd = [plan.cmd[0], "-v", "error", "-i", str(self.dir / "nope.mp4"), str(plan.partial)]
        res = chapters.merge(plan, Ctx(**QUIET))
        self.assertEqual(res["status"], "failed")
        self.assertIn("ffmpeg failed", res["error"])
        self.assertEqual(os.listdir(self.out), [])

    def test_cancel(self):
        plan = self.plan()
        ctx = Ctx(**QUIET)
        ctx.cancel_event.set()
        res = chapters.merge(plan, ctx)
        self.assertEqual(res["status"], "cancelled")
        self.assertEqual(os.listdir(self.out), [])
        self.assertEqual({p: sha(p) for p in self.files}, self.hashes)

    def test_refusals(self):
        (self.src / "GX020123.MP4").rename(self.src / "keep.bin")             # a gap
        plan = self.plan()
        self.assertFalse(plan.ok)
        with self.assertRaisesRegex(BadInput, "chapter 2 \\(GX020123.MP4\\) missing"):
            chapters.merge(plan, Ctx(**QUIET))
        (self.src / "keep.bin").rename(self.src / "GX020123.MP4")
        build_mp4(self.src / "GX030123.MP4", [accl_payload()], video=False)  # no video, other streams
        plan = self.plan()
        self.assertTrue(any("different streams" in p for p in plan.problems), plan.problems)

    def test_merge_all_and_hero5_names(self):
        old = chapter_files(self.src, name="GP0{ch}0042.MP4", n=2, seconds=1)
        old[0].rename(self.src / "GOPR0042.MP4")                            # GOPR0042, GP01, (GP02 renamed below)
        old[1].rename(self.src / "GP010042.MP4")
        touch(self.dir / "max" / "GS010005.360")
        touch(self.dir / "max" / "GS020005.360")
        plans = chapters.plan_merges([self.src, self.dir / "max"], self.out)
        self.assertEqual([p.recording.name for p in plans], ["GOPR0042", "GX010123", "GS010005"])
        res = chapters.merge_all(plans, Ctx(**QUIET))
        self.assertEqual([r["status"] for r in res], ["merged", "merged", "skipped"])
        self.assertIn("360", res[2]["error"])
        self.assertTrue((self.out / "GOPR0042-merged.MP4").exists())


class CliTest(Scratch):
    def run_cli(self, *args):
        env = dict(os.environ, GADGETRY_HOME=str(self.dir / "home"))
        p = subprocess.run([sys.executable, str(PKG), *map(str, args)], capture_output=True, text=True,
                           env=env, timeout=120)
        return p.returncode, p.stdout + p.stderr

    def test_chapters_command(self):
        for n in ("GX010123.MP4", "GX020123.MP4", "GX010124.MP4", "GX030124.MP4", "GS010009.360"):
            touch(self.dir / n, 1000)
        rc, out = self.run_cli("gopro", "chapters", self.dir)
        self.assertEqual(rc, 0, out)
        self.assertRegex(out, r"GX010123\s+2 chapters\s+2\.0 KB\s+can merge")
        self.assertRegex(out, r"GX010124\s+2 chapters\s+2\.0 KB\s+GAP")
        self.assertIn("chapter 2 (GX020124.MP4) missing", out)
        self.assertRegex(out, r"GS010009\s+1 chapter\s+1\.0 KB\s+360: not merged")
        rc, out = self.run_cli("--json", "gopro", "chapters", self.dir)
        rows = {r["recording"]: r for r in json.loads(out)}
        self.assertEqual(rows["GX010124"]["missing"], ["GX020124.MP4"])
        self.assertTrue(rows["GX010123"]["mergeable"])

    @unittest.skipUnless(HAS_FFMPEG, "ffmpeg/ffprobe not installed")
    def test_merge_command(self):
        files = chapter_files(self.dir / "card", n=2, seconds=1)
        rc, out = self.run_cli("gopro", "merge", self.dir / "card", "-n")
        self.assertEqual(rc, 0, out)
        self.assertIn("[dry-run] ", out)
        self.assertIn("-f concat -safe 0 -i", out)
        self.assertIn("-tag:d gpmd", out)
        self.assertFalse((self.dir / "card" / "GX010123-merged.MP4").exists())
        rc, out = self.run_cli("gopro", "merge", *files, "-o", self.dir)
        self.assertEqual(rc, 0, out)
        self.assertIn("wrote ", out)
        self.assertTrue((self.dir / "GX010123-merged.MP4").exists())
        rc, out = self.run_cli("gopro", "merge", *files, "-o", self.dir)    # output exists now
        self.assertEqual(rc, 1, out)
        self.assertIn("already exists", out)

    def test_merge_without_ffmpeg(self):
        touch(self.dir / "GX010001.MP4")
        touch(self.dir / "GX020001.MP4")
        env = dict(os.environ, GADGETRY_HOME=str(self.dir / "home"), PATH=str(self.dir / "empty"))
        env.pop("GADGETRY_FFMPEG", None)
        p = subprocess.run([sys.executable, str(PKG), "gopro", "merge", str(self.dir)],
                           capture_output=True, text=True, env=env, timeout=120)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("sudo apt install ffmpeg", p.stdout + p.stderr)


if __name__ == "__main__":
    unittest.main()
