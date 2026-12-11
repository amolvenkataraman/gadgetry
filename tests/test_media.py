"""Import engine: layout, dedupe, clashes, groups, verification, delete-after, dry run, cancel/resume. Uses an
in-memory fake MediaSource (like a camera or GoPro: no local path) and the temp-dir StorageSource."""
import datetime as dt
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from harness import SCRATCH

from gadgetry.library import media
from gadgetry.devices import storage
from gadgetry.common import BadInput, Ctx
from gadgetry.sources import MediaItem, MediaSource

T0 = dt.datetime(2024, 5, 1, 10, 30).timestamp()
DAY = 86400


class FakeSource:
    """Remote-style source: bytes in memory, no local_path. `corrupt` ids get wrong bytes from fetch."""
    kind = "camera"

    def __init__(self, files: dict, id="cam1", label="Test Cam", deletable=True):
        self.id, self.label, self.deletable = id, label, deletable
        self.files = {k: (v if isinstance(v, tuple) else (v, T0)) for k, v in files.items()}
        self.corrupt: set[str] = set()
        self.short: set[str] = set()
        self.deleted: list[str] = []
        self.fetched: list[str] = []
        self.on_fetch = None

    def list_media(self):
        for rel, (data, mt) in self.files.items():
            name = rel.rsplit("/", 1)[-1]
            yield MediaItem(id=rel, name=name, size=len(data), mtime=mt, kind=media.kind_of(name),
                            folder=rel.rsplit("/", 1)[0] if "/" in rel else "")

    def fetch(self, item, dest, progress=None):
        self.fetched.append(item.id)
        if self.on_fetch:
            self.on_fetch(item)
        data = self.files[item.id][0]
        if item.id in self.corrupt:
            data = bytes([data[0] ^ 1]) + data[1:]
        if item.id in self.short:
            data = data[:-1]
        Path(dest).write_bytes(data)
        if progress:
            progress(len(data))

    def can_delete(self):
        return self.deletable

    def delete(self, item):
        self.deleted.append(item.id)
        del self.files[item.id]


def ctx(dry=False, cancel=None, lines=None):
    return Ctx(log=(lines.append if lines is not None else (lambda m: None)), dry_run=dry, cancel=cancel)


def lib_files(lib: Path) -> list[str]:
    return sorted(p.relative_to(lib).as_posix() for p in lib.rglob("*")
                  if p.is_file() and not p.name.startswith(".import"))


class Base(unittest.TestCase):
    def setUp(self):
        Path(SCRATCH).mkdir(parents=True, exist_ok=True)
        self.td = tempfile.TemporaryDirectory(prefix="pk-media-", dir=SCRATCH)
        self.dir = Path(self.td.name)
        self.lib = self.dir / "lib"
        self.patches = [mock.patch.object(media, "EXIFTOOL", None), mock.patch.object(media, "FFPROBE", None),
                        mock.patch.dict(os.environ, {"GADGETRY_HOME": str(self.dir / "home")})]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.td.cleanup()

    def assertProtocol(self, src):
        self.assertIsInstance(src, MediaSource)


class LayoutTest(Base):
    def test_date_layout_and_tokens(self):
        src = FakeSource({"DCIM/100CANON/IMG_0001.JPG": b"a", "DCIM/100CANON/MVI_0002.MP4": (b"bb", T0 + DAY)})
        self.assertProtocol(src)
        plan = media.plan_import(src, self.lib)
        t = {e.item.name: e.target for e in plan.entries}
        self.assertEqual(t, {"IMG_0001.JPG": "2024/2024-05-01/IMG_0001.JPG", "MVI_0002.MP4": "2024/2024-05-02/MVI_0002.MP4"})
        self.assertEqual(plan.entries[0].date_source, "mtime")
        plan = media.plan_import(src, self.lib, layout="{camera}/{kind}/{ext}/{year}", clock_offset=dt.timedelta(days=-365))
        self.assertEqual({e.target for e in plan.entries},
                         {"Test Cam/photo/jpg/2023/IMG_0001.JPG", "Test Cam/video/mp4/2023/MVI_0002.MP4"})
        with self.assertRaises(BadInput):
            media.plan_import(src, self.lib, layout="{year}/{nope}")
        with self.assertRaises(BadInput):
            media.plan_import(src, self.lib, layout="../{year}")

    def test_filters(self):
        src = FakeSource({"a/IMG_1.CR3": b"r", "a/IMG_1.JPG": b"j", "a/IMG_1.CR3.xmp": b"x", "a/OLD.JPG": (b"o", T0 - 30 * DAY)})
        rows = media.plan_import(src, self.lib, since="2024-04-15").rows()
        self.assertEqual(sorted(r["name"] for r in rows), ["IMG_1.CR3", "IMG_1.CR3.xmp", "IMG_1.JPG"])
        plan = media.plan_import(src, self.lib, kinds={"raw", "sidecar"})
        self.assertEqual(sorted(e.item.name for e in plan.entries), ["IMG_1.CR3", "IMG_1.CR3.xmp"])
        self.assertEqual(plan.filtered, 2)
        plan = media.plan_import(src, self.lib, only=["a/IMG_1.JPG"])        # selecting one member brings the group
        self.assertEqual(len(plan.entries), 3)

    def test_parsers(self):
        d, cam = media.date_from_exiftool({"SourceFile": "x", "EXIF:DateTimeOriginal": "2023:12:31 23:59:58",
                                           "EXIF:Make": "Canon", "EXIF:Model": "Canon EOS R6"})
        self.assertEqual((d, cam), (dt.datetime(2023, 12, 31, 23, 59, 58), "Canon EOS R6"))
        d, cam = media.date_from_exiftool({"QuickTime:CreateDate": "2024:01:02 03:04:05", "QuickTime:Make": "GoPro",
                                           "QuickTime:Model": "HERO12 Black"})
        self.assertEqual((d, cam), (dt.datetime(2024, 1, 2, 3, 4, 5), "GoPro HERO12 Black"))   # local, not shifted
        d, _ = media.date_from_exiftool({"QuickTime:CreateDate": "2024:01:02 03:04:05", "QuickTime:Make": "Apple"})
        self.assertEqual(d, media._utc_to_local(dt.datetime(2024, 1, 2, 3, 4, 5)))
        self.assertEqual(media.date_from_exiftool({"EXIF:DateTimeOriginal": "0000:00:00 00:00:00"})[0], None)
        self.assertEqual(media.date_from_ffprobe({"format": {"tags": {"creation_time": "2024-06-01T08:00:00.000000Z"}}}),
                         dt.datetime(2024, 6, 1, 8, 0))

    def test_exiftool_protocol(self):
        if not media.shutil.which("exiftool"):
            self.skipTest("exiftool not installed")
        p = self.dir / "plain.jpg"
        p.write_bytes(b"not really a jpeg")
        et = media.ExifTool(media.shutil.which("exiftool"))
        try:
            recs = et.read([p])
            self.assertIn(str(p), recs)
            self.assertEqual(media.date_from_exiftool(recs[str(p)])[0], None)
        finally:
            et.close()


class ImportTest(Base):
    def test_dry_run_copies_nothing(self):
        src = FakeSource({"d/A.JPG": b"a", "d/B.JPG": b"b"})
        lines = []
        res = media.run_import(media.plan_import(src, self.lib), ctx(True, lines=lines), delete_after=True)
        self.assertFalse(self.lib.exists())
        self.assertEqual(src.fetched, [])
        self.assertEqual(src.deleted, [])
        self.assertEqual([w["target"] for w in res["would_copy"]], ["2024/2024-05-01/A.JPG", "2024/2024-05-01/B.JPG"])
        self.assertEqual(sorted(res["would_delete"]), ["d/A.JPG", "d/B.JPG"])
        self.assertTrue(any("2024-05-01/A.JPG" in ln for ln in lines))

    def test_import_and_dedupe_across_sources(self):
        a = FakeSource({"d/A.JPG": b"same-bytes", "d/B.MP4": b"video!"}, id="cardA")
        res = media.run_import(media.plan_import(a, self.lib), ctx())
        self.assertEqual((res["copied"], res["failed"]), (2, []))
        self.assertEqual(lib_files(self.lib), ["2024/2024-05-01/A.JPG", "2024/2024-05-01/B.MP4"])
        self.assertEqual((self.lib / "2024/2024-05-01/A.JPG").read_bytes(), b"same-bytes")
        idx = json.loads((self.lib / media.INDEX).read_text())
        self.assertEqual(len(idx["files"]), 2)
        log = [json.loads(ln) for ln in (self.lib / media.LOG).read_text().splitlines()]
        self.assertEqual([r["status"] for r in log], ["copied", "copied"])
        self.assertTrue((self.dir / "home/imports/import-log.jsonl").exists())
        # same files again from the same source: skipped without downloading
        a.fetched.clear()
        plan = media.plan_import(a, self.lib)
        self.assertEqual({e.action for e in plan.entries}, {"imported"})
        media.run_import(plan, ctx())
        self.assertEqual(a.fetched, [])
        # the same bytes under another name on another device, a different day: found after download, not copied
        b = FakeSource({"x/COPY.JPG": (b"same-bytes", T0 + 9 * DAY), "x/NEW.JPG": b"new"}, id="cardB")
        res = media.run_import(media.plan_import(b, self.lib), ctx())
        self.assertEqual((res["copied"], res["duplicates"]), (1, 1))
        self.assertEqual(lib_files(self.lib), ["2024/2024-05-01/A.JPG", "2024/2024-05-01/B.MP4", "2024/2024-05-01/NEW.JPG"])

    def test_local_source_dedupes_at_plan_time(self):
        card = self.dir / "card"
        storage_files = {"DCIM/100CANON/IMG_0001.JPG": b"one", "DCIM/101CANON/IMG_0001.JPG": b"two"}
        for rel, data in storage_files.items():
            (card / rel).parent.mkdir(parents=True, exist_ok=True)
            (card / rel).write_bytes(data)
            os.utime(card / rel, (T0, T0))
        src = storage.StorageSource(card, id="UUID-1", label="CARD")
        self.assertProtocol(src)
        plan = media.plan_import(src, self.lib)
        self.assertEqual(sorted(e.target for e in plan.entries),       # name clash: second one renamed
                         ["2024/2024-05-01/IMG_0001.JPG", "2024/2024-05-01/IMG_0001_1.JPG"])
        res = media.run_import(plan, ctx())
        self.assertEqual(res["copied"], 2)
        log = [json.loads(ln) for ln in (self.lib / media.LOG).read_text().splitlines()]
        self.assertEqual({r["verified"] for r in log}, {"sha256 re-read"})
        # the same card content seen as a different source (e.g. a card reader vs. the camera): duplicates by hash
        src2 = storage.StorageSource(card, id="other-id", label="CARD")
        plan = media.plan_import(src2, self.lib)
        self.assertEqual({e.action for e in plan.entries}, {"duplicate"})
        self.assertTrue(all(e.sha256 for e in plan.entries))

    def test_name_clash_keeps_pairs_together(self):
        self.lib.mkdir()
        (self.lib / "2024/2024-05-01").mkdir(parents=True)
        (self.lib / "2024/2024-05-01/IMG_7.JPG").write_bytes(b"someone else's photo")
        src = FakeSource({"d/IMG_7.CR3": b"raw-7", "d/IMG_7.JPG": b"jpg-7", "d/IMG_7.CR3.xmp": b"xmp"})
        plan = media.plan_import(src, self.lib)
        self.assertEqual(sorted(e.target for e in plan.entries),
                         ["2024/2024-05-01/IMG_7_1.CR3", "2024/2024-05-01/IMG_7_1.CR3.xmp", "2024/2024-05-01/IMG_7_1.JPG"])
        media.run_import(plan, ctx())
        self.assertEqual((self.lib / "2024/2024-05-01/IMG_7.JPG").read_bytes(), b"someone else's photo")
        self.assertEqual((self.lib / "2024/2024-05-01/IMG_7_1.JPG").read_bytes(), b"jpg-7")

    def test_groups_share_the_primary_date(self):
        src = FakeSource({"100GOPRO/GX010042.MP4": (b"c1", T0), "100GOPRO/GX020042.MP4": (b"c2", T0 + DAY),
                          "100GOPRO/GL010042.LRV": (b"l", T0 + 2 * DAY), "100GOPRO/GX010042.THM": (b"t", T0 + 3 * DAY),
                          "a/IMG_1.CR3": (b"r", T0 + 5 * DAY), "a/IMG_1.JPG": (b"j", T0 + 6 * DAY)})
        plan = media.plan_import(src, self.lib)
        dirs = {e.item.name: e.target.rsplit("/", 1)[0] for e in plan.entries}
        self.assertEqual({dirs[n] for n in ("GX010042.MP4", "GX020042.MP4", "GL010042.LRV", "GX010042.THM")},
                         {"2024/2024-05-01"})
        self.assertEqual(dirs["IMG_1.JPG"], dirs["IMG_1.CR3"])
        self.assertEqual(dirs["IMG_1.CR3"], "2024/2024-05-06")
        self.assertEqual(len(plan.groups()), 2)

    def test_verify_failure_not_indexed_not_deleted(self):
        src = FakeSource({"d/IMG_1.CR3": b"raw-bytes", "d/IMG_1.JPG": b"jpg-bytes", "d/OK.JPG": b"fine"})
        src.short.add("d/IMG_1.JPG")                                  # remote: size check catches it
        res = media.run_import(media.plan_import(src, self.lib), ctx(), delete_after=True, confirm_delete=True)
        self.assertEqual([f["id"] for f in res["failed"]], ["d/IMG_1.JPG"])
        self.assertEqual(sorted(src.deleted), ["d/OK.JPG"])           # the RAW stays with its failed JPG
        idx = json.loads((self.lib / media.INDEX).read_text())
        self.assertFalse(any("IMG_1.JPG" in v for v in idx["files"].values()))
        self.assertFalse(list((self.lib / media.TMP).glob("*")) if (self.lib / media.TMP).exists() else [])
        # local source whose copy comes out with the right size but wrong bytes: the re-read hash catches it
        card = self.dir / "card"
        (card / "DCIM/100X").mkdir(parents=True)
        (card / "DCIM/100X/P.JPG").write_bytes(b"pixels")
        s2 = storage.StorageSource(card, id="c2")
        real_fetch = s2.fetch

        def bad_fetch(item, dest, progress=None):
            real_fetch(item, dest, progress)
            Path(dest).write_bytes(b"pixelz")
        s2.fetch = bad_fetch
        res = media.run_import(media.plan_import(s2, self.lib), ctx(), delete_after=True, confirm_delete=True)
        self.assertIn("checksum", res["failed"][0]["error"])
        self.assertTrue((card / "DCIM/100X/P.JPG").exists())
        self.assertNotIn("P.JPG", " ".join(lib_files(self.lib)))

    def test_delete_after_rules(self):
        src = FakeSource({"d/A.JPG": b"a"}, deletable=False)
        with self.assertRaises(BadInput):
            media.run_import(media.plan_import(src, self.lib), ctx(True), delete_after=True)
        src = FakeSource({"d/A.JPG": b"a", "d/B.JPG": b"b"})
        plan = media.plan_import(src, self.lib)
        with self.assertRaises(BadInput):
            media.run_import(plan, ctx(), delete_after=True)                       # not confirmed
        with self.assertRaises(BadInput):
            media.run_import(plan, ctx(), delete_after=True, confirm_delete=True, verify=False)
        self.assertEqual(src.fetched, [])
        res = media.run_import(plan, ctx(), delete_after=True, confirm_delete=True)
        self.assertEqual((res["copied"], res["deleted"]), (2, 2))
        self.assertEqual(src.files, {})
        undo = list((self.dir / "home/devices").glob("*/undo.jsonl"))
        rec = json.loads(undo[0].read_text().splitlines()[0])
        self.assertEqual((rec["action"], rec["reversible"]), ("delete-from-device", False))

    def test_delete_after_reverifies_earlier_imports(self):
        src = FakeSource({"d/A.JPG": b"aaa"})
        media.run_import(media.plan_import(src, self.lib), ctx())
        src.fetched.clear()
        src.corrupt.add("d/A.JPG")                                    # the device now returns different bytes
        res = media.run_import(media.plan_import(src, self.lib), ctx(), delete_after=True, confirm_delete=True)
        self.assertEqual(res["deleted"], 0)
        self.assertEqual(src.fetched, ["d/A.JPG"])
        src.corrupt.clear()
        res = media.run_import(media.plan_import(src, self.lib), ctx(), delete_after=True, confirm_delete=True)
        self.assertEqual(res["deleted"], 1)

    def test_cancel_then_resume(self):
        files = {f"d/IMG_{i}.JPG": f"photo {i}".encode() for i in range(6)}
        src = FakeSource(files)
        ev = threading.Event()
        src.on_fetch = lambda item: ev.set() if len(src.fetched) == 3 else None
        res = media.run_import(media.plan_import(src, self.lib), ctx(cancel=ev))
        self.assertTrue(res["cancelled"])
        self.assertEqual(res["copied"], 2)                            # the third was abandoned mid-copy
        self.assertEqual(len(lib_files(self.lib)), 2)
        self.assertFalse((self.lib / media.TMP).exists())
        src.on_fetch, src.fetched = None, []
        plan = media.plan_import(src, self.lib)
        self.assertEqual(sum(e.action == "imported" for e in plan.entries), 2)
        res = media.run_import(plan, ctx())
        self.assertEqual((res["copied"], res["cancelled"]), (4, False))
        self.assertEqual(len(src.fetched), 4)
        self.assertEqual(len(lib_files(self.lib)), 6)

    def test_crash_after_rename_before_index(self):
        src = FakeSource({"d/A.JPG": b"abc"})
        media.run_import(media.plan_import(src, self.lib), ctx())
        (self.lib / media.INDEX).unlink()                             # as if we died before saving the index
        res = media.run_import(media.plan_import(src, self.lib), ctx())
        self.assertEqual((res["copied"], res["duplicates"]), (0, 1))
        self.assertEqual(lib_files(self.lib), ["2024/2024-05-01/A.JPG"])

    def test_index_library(self):
        (self.lib / "old").mkdir(parents=True)
        (self.lib / "old/X.JPG").write_bytes(b"xyz")
        r = media.index_library(self.lib, ctx(True))
        self.assertEqual(r["added"], 1)
        self.assertFalse((self.lib / media.INDEX).exists())
        media.index_library(self.lib, ctx())
        src = FakeSource({"d/Y.JPG": b"xyz"})
        res = media.run_import(media.plan_import(src, self.lib), ctx())
        self.assertEqual((res["copied"], res["duplicates"]), (0, 1))

    def test_stale_index_entry_is_not_a_duplicate(self):
        # A.JPG was imported, then removed from the library; another photo now has its path. The index still maps
        # A's bytes there: a later delete-after of A from another card must copy it, not trust the index and delete
        a = FakeSource({"d/A.JPG": b"photo A"}, id="cardA")
        media.run_import(media.plan_import(a, self.lib), ctx())
        (self.lib / "2024/2024-05-01/A.JPG").write_bytes(b"something else entirely")
        b = FakeSource({"x/A.JPG": b"photo A"}, id="cardB")
        res = media.run_import(media.plan_import(b, self.lib), ctx(), delete_after=True, confirm_delete=True)
        self.assertEqual((res["copied"], res["duplicates"], res["deleted"]), (1, 0, 1))
        self.assertIn(b"photo A", [(self.lib / f).read_bytes() for f in lib_files(self.lib)])
        idx = json.loads((self.lib / media.INDEX).read_text())
        self.assertEqual((self.lib / idx["files"][f"{media.hashlib.sha256(b'photo A').hexdigest()}:7"]).read_bytes(),
                         b"photo A")

    def test_unknown_size_needs_two_matching_downloads_before_delete(self):
        class NoSize(FakeSource):
            def list_media(self):
                for it in super().list_media():
                    it.size = -1
                    yield it
        src = NoSize({"d/G0010001.JPG": b"burst-1", "d/G0010002.JPG": b"burst-2"})
        flaky = {"n": 0}
        real = src.fetch

        def fetch(item, dest, progress=None):              # the first download of frame 2 comes back cut short
            real(item, dest, progress)
            if item.id == "d/G0010002.JPG" and flaky["n"] == 0:
                flaky["n"] += 1
                Path(dest).write_bytes(b"burst")
        src.fetch = fetch
        res = media.run_import(media.plan_import(src, self.lib), ctx(), delete_after=True, confirm_delete=True)
        self.assertIn("differ", res["failed"][0]["error"])
        self.assertEqual(src.deleted, [])                              # the group stays on the device
        self.assertEqual(sorted(src.fetched), ["d/G0010001.JPG"] * 2 + ["d/G0010002.JPG"] * 2)
        res = media.run_import(media.plan_import(src, self.lib), ctx(), delete_after=True, confirm_delete=True)
        self.assertEqual(sorted(src.deleted), ["d/G0010001.JPG", "d/G0010002.JPG"])
        self.assertEqual(sorted((self.lib / f).read_bytes() for f in lib_files(self.lib)), [b"burst-1", b"burst-2"])

    def test_verification_reads_past_the_page_cache(self):
        card = self.dir / "card"
        (card / "DCIM/100X").mkdir(parents=True)
        (card / "DCIM/100X/P.JPG").write_bytes(b"pixels")
        dropped = []
        real = media._uncache
        with mock.patch.object(media, "_uncache", lambda p: (dropped.append(Path(p)), real(p))):
            media.run_import(media.plan_import(storage.StorageSource(card, id="c"), self.lib), ctx())
        self.assertEqual([p.suffix for p in dropped], [".part", ".JPG"])     # the copy, then the original
        self.assertEqual(dropped[1], (card / "DCIM/100X/P.JPG").resolve())

    def test_disk_full_stops_the_run(self):
        src = FakeSource({f"d/IMG_{i}.JPG": f"photo {i}".encode() for i in range(4)})

        def full(item, dest, progress=None):
            src.fetched.append(item.id)
            raise OSError(media.errno.ENOSPC, "No space left on device")
        src.fetch = full
        res = media.run_import(media.plan_import(src, self.lib), ctx(), delete_after=True, confirm_delete=True)
        self.assertTrue(res["disk_full"])
        self.assertEqual((len(src.fetched), len(res["failed"]), src.deleted), (1, 1, []))

    def test_odd_device_dates_and_since_with_time_zone(self):
        src = FakeSource({"d/A.JPG": (b"a", 1e20), "d/B.JPG": b"b"})
        plan = media.plan_import(src, self.lib, since="2024-04-30T00:00:00+00:00")
        self.assertEqual([e.item.name for e in plan.entries], ["B.JPG"])          # A: no usable date, filtered
        self.assertEqual(plan.filtered, 1)
        self.assertEqual(media.plan_import(src, self.lib).entries[0].target, "undated/A.JPG")

    def test_suffixed(self):
        self.assertEqual(media.suffixed("IMG_1.JPG", 2), "IMG_1_2.JPG")
        self.assertEqual(media.suffixed("IMG_1.CR3.xmp", 1), "IMG_1_1.CR3.xmp")
        self.assertEqual(media.suffixed("README", 1), "README_1")
        self.assertEqual(media.suffixed("a.b.jpg", 1), "a.b_1.jpg")


if __name__ == "__main__":
    unittest.main()
