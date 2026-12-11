"""gphoto2 backend (camera_gphoto, the macOS default) against a fake runner that answers like gphoto2 2.5 in the C
locale: --auto-detect, --summary, --storage-info, --list-folders, --list-files --parsable, --get-file, --delete-file.
Discovery and classification (Canon PTP, Samsung MTP, GoPro MTP), listing filters, parsers (also the verbose listing
of an old gphoto2), safe file-name handling, an import with delete-after through media.run_import, the macOS
ptpcamerad hint and platform_support(). Never runs gphoto2."""
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from harness import SCRATCH

from gadgetry.devices import camera, camera_gphoto
from gadgetry.library import media
from gadgetry.devices.camera import HELP
from gadgetry.devices.camera_gphoto import GPhotoCLI, GPhotoSource
from gadgetry.common import BadInput, Ctx
from gadgetry.sources import MediaSource

T0 = 1714559400

AUTODETECT = """Model                          Port
----------------------------------------------------------
Canon EOS R6                   usb:001,005
Samsung Galaxy models (MTP)    usb:001,007
GoPro HERO12 Black             usb:002,003
"""
SUMMARIES = {
    "usb:001,005": "Camera summary:\nManufacturer: Canon Inc.\nModel: Canon EOS R6\n  Version: 3-1.8.2\n"
                   "  Serial Number: 0123456789ab\nVendor Extension ID: 0xb (1.0)\n",
    "usb:001,007": "Camera summary:\nManufacturer: Samsung Electronics Co., Ltd.\nModel: SM-S911B\n  Version: 1.0\n"
                   "  Serial Number: R5CT00FAKE\nVendor Extension ID: 0x6 (1.0)\n"
                   "Vendor Extension Description: microsoft.com: 1.0; android.com: 1.0;\n",
    "usb:002,003": "Camera summary:\nManufacturer: GoPro\nModel: HERO12 Black\n  Serial Number: C3501324500000\n"
                   "Vendor Extension ID: 0x6 (1.0)\n",
}
STORAGE = """[Storage 0]
label=SD1
description=
basedir=/store_00010001
access=0 - Read-Write
type=4 - Removable RAM
fstype=3 - Camera layout (DCIM)
totalcapacity=62500000 KB
free=31250000 KB
freeimages=2000
[Storage 1]
label=SD2
description=
basedir=/store_00020001
access=1 - Read-Only
type=4 - Removable RAM
fstype=3 - Camera layout (DCIM)
totalcapacity=1000 KB
free=0 KB
freeimages=0
"""
FOLDERS = {"/store_00010001": "/store_00010001/DCIM\n/store_00010001/MISC\n/store_00010001/PRIVATE\n",
           "/store_00020001": "/store_00020001/DCIM\n"}
Q = "IMG_'quote' 100%.JPG"
FILES = {
    "/store_00010001/DCIM": [
        ("/store_00010001/DCIM/100CANON/IMG_0001.CR3", "rd", b"R" * 30, "image/x-canon-cr3", T0),
        ("/store_00010001/DCIM/100CANON/IMG_0001.JPG", "rd", b"J" * 10, "image/jpeg", T0),
        ("/store_00010001/DCIM/100CANON/MVI_0002.MP4", "r-", b"V" * 50, "video/mp4", T0 + 60),
        ("/store_00010001/DCIM/100CANON/" + Q, "rd", b"Q" * 4, "image/jpeg", T0 + 120),
        ("/store_00010001/DCIM/100CANON/.hidden.jpg", "rd", b"h", "image/jpeg", T0),
        ("/store_00010001/DCIM/CANONMSC/M0100.CTG", "rd", b"c", "application/octet-stream", T0),
        ("/store_00010001/DCIM/a/b/c/d/e/f/deep.jpg", "rd", b"d", "image/jpeg", T0)],
    "/store_00010001/PRIVATE": [("/store_00010001/PRIVATE/M4ROOT/CLIP/C0001.MP4", "rd", b"C" * 8, "video/mp4", T0)],
    "/store_00020001/DCIM": [("/store_00020001/DCIM/100CANON/IMG_0001.JPG", "rd", b"K" * 9, "image/jpeg", T0)],
}


def tmpdir(prefix):
    Path(SCRATCH).mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix=prefix, dir=SCRATCH))


class FakeGP:
    """Fake runner: answers by the action option; files live in `self.files` (path -> (perms, bytes, type, mtime))."""

    def __init__(self, mode=""):
        self.mode, self.calls = mode, []
        self.files = {p: (perm, data, t, mt) for rows in FILES.values() for p, perm, data, t, mt in rows}

    def run(self, argv, *, timeout=60, env=None, cwd=None, input=None, cancel=None):
        assert argv[0] == "/fake/gphoto2" and env["LC_ALL"] == "C" and env["LANG"] == "C"
        a = argv[1:]
        self.calls.append(a)
        port = a[1] if a[:1] == ["--port"] else ""
        opt = lambda k: a[a.index(k) + 1] if k in a else None  # noqa: E731
        if self.mode == "busy" and "--auto-detect" not in a:
            return 1, "", ("*** Error ***\nAn error occurred in the io-library ('Could not claim the USB device'): "
                           "Could not claim interface 0 (Permission denied).\n*** Error (-53: 'Could not claim the USB "
                           "device') ***\n")
        if "--auto-detect" in a:
            return 0, AUTODETECT, ""
        if "--summary" in a:
            return 0, SUMMARIES[port], ""
        if "--storage-info" in a:
            return 0, STORAGE, ""
        if "--list-folders" in a:
            return 0, FOLDERS.get(opt("--folder"), ""), ""
        if "--list-files" in a:
            top = opt("--folder")
            lines = [f"FILENAME='{p}' PERMS={v[0]} FILESIZE={len(v[1])} FILETYPE={v[2]} FILEMTIME={v[3]}"
                     for p, v in sorted(self.files.items()) if p.startswith(top + "/")]
            return 0, "\n".join(lines) + "\n", ""
        if "--get-file" in a:
            assert a.index("--filename") < a.index("--get-file")    # settings before the action
            path, out = opt("--get-file"), opt("--filename").replace("%%", "%")
            if path not in self.files:
                return 1, "", f"*** Error ***\nFile '{path}' does not exist.\n*** Error (-108: 'File not found') ***\n"
            data = self.files[path][1]
            Path(out).write_bytes(data[:-1] if self.mode == "short" else data)
            return 0, "", ""
        if "--delete-file" in a:
            path = opt("--delete-file")
            if self.mode == "nodelete" or "d" not in self.files[path][0]:
                return 1, "", "*** Error ***\nError deleting file\n*** Error (-6: 'Unsupported operation') ***\n"
            del self.files[path]
            return 0, "", ""
        return 1, "", "*** Error (-1: 'Unspecified error') ***\n"


def devices(fake=None):
    return {d.label: d for d in camera_gphoto.list_devices(fake or FakeGP(), exe="/fake/gphoto2")}


class DiscoveryTest(unittest.TestCase):
    def test_devices(self):
        devs = devices()
        self.assertEqual({k: (d.kind, d.protocol, d.serial, d.port) for k, d in devs.items()}, {
            "Canon EOS R6": ("camera", "ptp", "0123456789ab", "usb:001,005"),
            "Samsung SM-S911B": ("phone", "mtp", "R5CT00FAKE", "usb:001,007"),
            "GoPro HERO12 Black": ("gopro", "mtp", "C3501324500000", "usb:002,003")})
        c = devs["Canon EOS R6"]
        self.assertEqual((c.id, c.usb_port, c.backend, c.manufacturer), ("0123456789ab", "usb:001,005", "gphoto2",
                                                                         "Canon Inc."))
        self.assertIn("USB debugging", devs["Samsung SM-S911B"].help)
        self.assertEqual(c.as_dict()["port"], "usb:001,005")

    def test_busy_device_still_listed_with_hint(self):
        with mock.patch.object(sys, "platform", "darwin"):
            devs = camera_gphoto.list_devices(FakeGP("busy"), exe="/fake/gphoto2")
        self.assertEqual(len(devs), 3)
        canon = next(d for d in devs if d.port == "usb:001,005")
        self.assertEqual((canon.kind, canon.label), ("camera", "Canon EOS R6"))    # from the model name alone
        self.assertIn("killall ptpcamerad", canon.help)
        self.assertIn(HELP["busy_app"], canon.help)
        phone = next(d for d in devs if d.port == "usb:001,007")
        self.assertEqual((phone.kind, phone.protocol), ("phone", "mtp"))
        with mock.patch.object(sys, "platform", "linux"):
            with self.assertRaises(BadInput) as cm:
                GPhotoCLI("/fake/gphoto2", FakeGP("busy")).run("--summary", port="usb:001,005")
        self.assertIn("eject it in the file manager", str(cm.exception))
        self.assertNotIn("ptpcamerad", str(cm.exception))

    def test_vendor_guess(self):
        g = camera_gphoto.vendor_guess
        self.assertEqual((g("Sony Corporation", "ILCE-7M4"), g("Sony", "Xperia 1 V"), g("Nikon DSC D850"), g("Acme X")),
                         ("054c", "0fce", "04b0", ""))

    def test_missing_gphoto2(self):
        with mock.patch.object(camera, "gphoto2_bin", lambda: ""), mock.patch.object(sys, "platform", "darwin"):
            with self.assertRaises(BadInput) as cm:
                GPhotoCLI()
        self.assertIn("brew install gphoto2", str(cm.exception))
        with self.assertRaises(BadInput):
            GPhotoCLI("/fake/gphoto2", FakeGP()).run("--summary", port="usb:1,5; rm -rf")


class ParserTest(unittest.TestCase):
    def test_autodetect_without_cameras(self):
        rule = "Model                          Port\n" + "-" * 58
        for out in (rule, rule + "\n", rule + "\r\n", "", "garbage"):              # the rule may end the output
            self.assertEqual(camera.parse_autodetect(out), [], repr(out))
        self.assertEqual(camera.parse_autodetect(rule + "\r\nCanon EOS R6   usb:001,005\r\n"),
                         [{"model": "Canon EOS R6", "port": "usb:001,005"}])

    def test_storage_info(self):
        st = camera_gphoto.parse_storage_info(STORAGE)
        self.assertEqual([(s["basedir"], s["label"], s["readonly"], s["size"], s["free"]) for s in st],
                         [("/store_00010001", "SD1", False, 62500000 * 1024, 31250000 * 1024),
                          ("/store_00020001", "SD2", True, 1024000, 0)])
        self.assertEqual(camera_gphoto.parse_storage_info("Getting storage information not supported for this camera.\n"),
                         [])

    def test_list_files(self):
        out = camera_gphoto.parse_list_files(
            f"FILENAME='/store_00010001/DCIM/100CANON/{Q}' PERMS=rd FILESIZE=4 IMGWIDTH=6000 IMGHEIGHT=4000 "
            f"FILETYPE=image/jpeg FILEMTIME={T0}\nFILENAME='/x/y.jpg'\n")
        self.assertEqual(out, [{"path": f"/store_00010001/DCIM/100CANON/{Q}", "perms": "rd", "size": 4,
                                "type": "image/jpeg", "mtime": T0},
                               {"path": "/x/y.jpg", "perms": "", "size": -1, "type": "", "mtime": None}])
        verbose = ("There is no file in folder '/'.\nThere are 2 files in folder '/store_00010001/DCIM/100CANON':\n"
                   "#1     IMG_0001.JPG               rd  2345 KB 6000x4000 image/jpeg 1714559400\n"
                   "#2     MVI_0002.MP4               rd 51200 KB           video/mp4 1714559460\n")
        self.assertEqual([(r["path"], r["size"], r["type"], r["mtime"]) for r in camera_gphoto.parse_list_files(verbose)],
                         [("/store_00010001/DCIM/100CANON/IMG_0001.JPG", -1, "image/jpeg", T0),
                          ("/store_00010001/DCIM/100CANON/MVI_0002.MP4", -1, "video/mp4", T0 + 60)])
        self.assertEqual(camera_gphoto.parse_folders("There are 2 folders in folder '/'.\n/store_1\n/store_2\n"),
                         ["/store_1", "/store_2"])


class SourceTest(unittest.TestCase):
    def setUp(self):
        self.dir = tmpdir("pk-gp2-")
        self.fake = FakeGP()
        self.dev = devices(self.fake)["Canon EOS R6"]
        self.fake.calls.clear()
        self.patches = [mock.patch.object(media, "EXIFTOOL", None), mock.patch.object(media, "FFPROBE", None),
                        mock.patch.dict(os.environ, {"GADGETRY_HOME": str(self.dir / "home")})]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        shutil.rmtree(self.dir, ignore_errors=True)

    def src(self, fake=None, ctx=None, **kw):
        return GPhotoSource(self.dev, ctx or Ctx(log=lambda m: None), runner=fake or self.fake, exe="/fake/gphoto2", **kw)

    def test_listing(self):
        src = self.src()
        self.assertIsInstance(src, MediaSource)
        items = list(src.list_media())
        by = {(i.extra["storage"], i.folder, i.name): i for i in items}
        s1, s2 = "store_00010001", "store_00020001"
        self.assertEqual(set(by), {(s1, "DCIM/100CANON", "IMG_0001.CR3"), (s1, "DCIM/100CANON", "IMG_0001.JPG"),
                                   (s1, "DCIM/100CANON", "MVI_0002.MP4"), (s1, "DCIM/100CANON", Q),
                                   (s1, "PRIVATE/M4ROOT/CLIP", "C0001.MP4"), (s2, "DCIM/100CANON", "IMG_0001.JPG")})
        raw = by[(s1, "DCIM/100CANON", "IMG_0001.CR3")]
        self.assertEqual((raw.id, raw.kind, raw.size, raw.mtime, raw.group, raw.extra["can_delete"]),
                         ("/store_00010001/DCIM/100CANON/IMG_0001.CR3", "raw", 30, float(T0), "DCIM/100CANON/IMG_0001",
                          True))
        self.assertFalse(by[(s1, "DCIM/100CANON", "MVI_0002.MP4")].extra["can_delete"])
        self.assertIn("M0100.CTG", [i.name for i in self.src(include_other=True).list_media()])
        listed = [c[c.index("--folder") + 1] for c in self.fake.calls if "--list-files" in c]
        self.assertEqual(sorted(set(listed)), ["/store_00010001/DCIM", "/store_00010001/PRIVATE", "/store_00020001/DCIM"])
        self.assertTrue(all("--port" in c and c[c.index("--port") + 1] == "usb:001,005" for c in self.fake.calls
                            if "--auto-detect" not in c))
        info = src.info()["storages"]
        self.assertEqual([(s["name"], s["readonly"]) for s in info], [("SD1", False), ("SD2", True)])
        self.assertTrue(src.can_delete())

    def test_fetch_percent_and_quote(self):
        out = self.dir / "out 100%"
        out.mkdir()
        it = next(i for i in self.src().list_media() if i.name == Q)
        seen = []
        self.src().fetch(it, out / Q, seen.append)
        self.assertEqual((out / Q).read_bytes(), b"Q" * 4)
        self.assertEqual(seen, [4])
        call = next(c for c in self.fake.calls if "--get-file" in c)
        self.assertEqual(call[call.index("--filename") + 1], str(out / Q).replace("%", "%%") + ".part")
        self.assertEqual(call[call.index("--get-file") + 1], it.id)    # one argv element: no shell, no quoting
        self.assertEqual((out / Q).stat().st_mtime, T0 + 120)
        it.size = 99
        with self.assertRaises(BadInput) as cm:
            self.src().fetch(it, out / "x.jpg")
        self.assertIn("got 4 of 99", str(cm.exception))
        self.assertEqual(sorted(p.name for p in out.iterdir()), [Q])
        it.id = "/store_00010001/DCIM/100CANON/GONE.JPG"
        with self.assertRaises(BadInput) as cm:
            self.src().fetch(it, out / "y.jpg")
        self.assertIn("-108", str(cm.exception))

    def test_import_delete_after_verify(self):
        lib = self.dir / "lib"
        src = self.src()
        plan = media.plan_import(src, lib, layout="{year}", kinds=["photo", "raw"])
        res = media.run_import(plan, Ctx(log=lambda m: None), delete_after=True, confirm_delete=True)
        self.assertEqual((res["copied"], res["deleted"], res["failed"]), (4, 4, []))
        self.assertEqual((lib / "2024" / Q).read_bytes(), b"Q" * 4)
        fetched = set()
        for c in self.fake.calls:                                     # deleted only after its own download
            if "--get-file" in c:
                fetched.add(c[c.index("--get-file") + 1])
            if "--delete-file" in c:
                self.assertIn(c[c.index("--delete-file") + 1], fetched)
        self.assertEqual(sum("--delete-file" in c for c in self.fake.calls), 4)
        self.assertNotIn("/store_00010001/DCIM/100CANON/IMG_0001.JPG", self.fake.files)
        self.assertIn("/store_00010001/DCIM/100CANON/MVI_0002.MP4", self.fake.files)   # not in this import

    def test_short_copy_and_refused_delete(self):
        fake = FakeGP("short")
        plan = media.plan_import(self.src(fake), self.dir / "lib", layout="{year}")
        res = media.run_import(plan, Ctx(log=lambda m: None), delete_after=True, confirm_delete=True)
        self.assertEqual((res["copied"], res["deleted"]), (0, 0))
        self.assertFalse(any("--delete-file" in c for c in fake.calls))

        fake = FakeGP("nodelete")
        src = self.src(fake)
        plan = media.plan_import(src, self.dir / "lib2", layout="{year}", kinds=["photo"])
        res = media.run_import(plan, Ctx(log=lambda m: None), delete_after=True, confirm_delete=True)
        self.assertEqual((res["copied"], res["deleted"]), (3, 0))
        self.assertIn(HELP["no_delete"], res["failed"][0]["error"])
        self.assertFalse(src.can_delete())

        it = next(i for i in self.src().list_media() if i.name == "MVI_0002.MP4")
        with self.assertRaises(BadInput) as cm:                      # PERMS=r-: protected on the camera
            self.src().delete(it)
        self.assertIn("protected", str(cm.exception))
        lines = []
        self.src(ctx=Ctx(log=lines.append, dry_run=True)).delete(it)
        self.assertIn("[dry-run]", lines[-1])

    def test_cancel(self):
        ctx = Ctx(log=lambda m: None)
        ctx.cancel_event.set()
        it = next(i for i in self.src().list_media() if i.name == Q)
        with self.assertRaises(camera.Cancelled):
            self.src(ctx=ctx).fetch(it, self.dir / "z.jpg")


class PlatformTest(unittest.TestCase):
    def test_dispatch_and_support(self):
        fake = FakeGP()
        with mock.patch.object(camera, "gphoto2_bin", lambda: "/fake/gphoto2"):
            devs = camera.list_cameras(backend="gphoto2", runner=fake)
            self.assertEqual(len(devs), 3)
            self.assertIsInstance(camera.CameraSource.from_device(devs[0], runner=fake), GPhotoSource)
            with mock.patch.object(sys, "platform", "darwin"), \
                    mock.patch.dict(os.environ, {"GADGETRY_CAMERA_BACKEND": ""}):
                self.assertEqual(camera.default_backend(), "gphoto2")
                ok, msg = camera.platform_support()
            self.assertTrue(ok)
            self.assertIn("killall ptpcamerad", msg)
        with mock.patch.object(camera, "gphoto2_bin", lambda: ""), mock.patch.object(sys, "platform", "darwin"):
            ok, msg = camera.platform_support("gphoto2")
        self.assertFalse(ok)
        self.assertIn("brew install gphoto2", msg)
        self.assertIn("OpenMTP", msg)

    def test_homebrew_paths(self):
        d = tmpdir("pk-brew-")
        try:
            exe = d / "gphoto2"
            exe.write_text("#!/bin/sh\nexit 1\n")
            exe.chmod(0o755)
            env = {k: v for k, v in os.environ.items() if k != "GADGETRY_GPHOTO2"}
            env["PATH"] = str(d / "nothing")
            with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(camera, "MAC_GPHOTO2_DIRS", (str(d),)):
                with mock.patch.object(sys, "platform", "darwin"):
                    self.assertEqual(camera.gphoto2_bin(), str(exe))
                with mock.patch.object(sys, "platform", "linux"):
                    self.assertEqual(camera.gphoto2_bin(), "")       # Linux behaviour unchanged
        finally:
            shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
