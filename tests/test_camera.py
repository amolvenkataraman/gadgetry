"""PTP/MTP cameras through GIO: discovery and classification from fake volume monitors, a fake DCIM tree served
as file:// (GIO works on local files), fetch with progress and cancellation, delete refusals, the optional
gphoto2 command (a fake script on PATH), and the plain-language error explanations."""
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

from harness import HERE, SCRATCH

import gi

gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib  # noqa: E402

from gadgetry.devices import camera  # noqa: E402
from gadgetry.devices.camera import HELP, CameraSource, GioFS, GPhoto2  # noqa: E402
from gadgetry.common import BadInput, Ctx  # noqa: E402
from gadgetry.sources import MediaSource  # noqa: E402


def gerr(code, msg):
    return GLib.Error.new_literal(Gio.io_error_quark(), msg, code)


def tmpdir(prefix):
    Path(SCRATCH).mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix=prefix, dir=SCRATCH))


# ---- fake GIO volume monitor ----------------------------------------------------------------------------
class FakeMount:
    def __init__(self, uri, name="", icon="camera-photo", volume=None):
        self.uri, self.name, self.icon, self.volume = uri, name, icon, volume

    def get_root(self):
        return Gio.File.new_for_uri(self.uri)

    get_default_location = get_root

    def get_name(self):
        return self.name

    def get_icon(self):
        return Gio.ThemedIcon.new(self.icon)

    def get_volume(self):
        return self.volume


class FakeVolume:
    def __init__(self, uri, name, icon="camera-photo", unix_device="", mount=None, mount_to=None, fail=None,
                 hang=False):
        self.uri, self.name, self.icon, self.dev = uri, name, icon, unix_device
        self.mount_obj, self.mount_to, self.fail, self.hang = mount, mount_to, fail, hang
        self.mount_calls = 0

    def get_activation_root(self):
        return Gio.File.new_for_uri(self.uri) if self.uri else None

    def get_mount(self):
        return self.mount_obj

    def get_name(self):
        return self.name

    def get_icon(self):
        return Gio.ThemedIcon.new(self.icon)

    def get_identifier(self, kind):
        return self.dev if kind == "unix-device" else None

    def mount(self, flags, op, cancellable, callback):      # answers on the caller's thread-default context
        self.mount_calls += 1
        if self.hang:
            return
        src = GLib.idle_source_new()
        src.set_callback(lambda *_a: callback(self, None) or False)
        src.attach(GLib.MainContext.get_thread_default())

    def mount_finish(self, res):
        if self.fail:
            raise self.fail
        self.mount_obj = FakeMount(self.mount_to, self.name, volume=self)
        return True


class FakeMonitor:
    def __init__(self, volumes=(), mounts=()):
        self.volumes, self.mounts = list(volumes), list(mounts)

    def get_volumes(self):
        return self.volumes

    def get_mounts(self):
        return self.mounts + [v.mount_obj for v in self.volumes if v.mount_obj]


def fake_sysfs(root: Path, devices: dict) -> Path:
    for name, (bus, dev, vid, pid, man, prod, serial) in devices.items():
        d = root / "bus" / "usb" / "devices" / name
        d.mkdir(parents=True)
        for k, v in dict(busnum=bus, devnum=dev, idVendor=vid, idProduct=pid, manufacturer=man, product=prod,
                         serial=serial).items():
            (d / k).write_text(f"{v}\n")
    return root


class DiscoveryTest(unittest.TestCase):
    def setUp(self):
        self.dir = tmpdir("pk-cam-")
        self.sys = fake_sysfs(self.dir / "sys", {
            "1-4": (1, 5, "04a9", "32b4", "Canon Inc.", "Canon Digital Camera", "0123456789ab"),
            "1-5": (1, 7, "04e8", "6860", "SAMSUNG", "SAMSUNG_Android", "R5CT00FAKE"),
            "2-1": (2, 3, "2672", "0059", "GoPro", "HERO12 Black", "C3501"),
            "2-2": (2, 4, "054c", "0e78", "Sony", "ILCE-7M4", "S1"),
            "2-3": (2, 9, "0fce", "01f9", "Sony", "Xperia 1 V", "QV1")})

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_classify_from_fake_monitor(self):
        card = FakeVolume("", "64 GB Volume", "drive-removable-media", "/dev/mmcblk0p1",
                          mount=FakeMount(self.dir.as_uri() + "/card/", "CARD"))
        mon = FakeMonitor([
            FakeVolume("gphoto2://Canon_Inc._Canon_Digital_Camera_0123456789ab/", "Canon Digital Camera",
                       unix_device="/dev/bus/usb/001/005"),
            FakeVolume("mtp://SAMSUNG_SAMSUNG_Android_R5CT00FAKE/", "SAMSUNG Android", "phone", "/dev/bus/usb/001/007"),
            FakeVolume("mtp://GoPro_HERO12_Black_C3501/", "HERO12 Black", unix_device="/dev/bus/usb/002/003"),
            FakeVolume("mtp://Sony_ILCE-7M4_S1/", "Sony ILCE-7M4", unix_device="/dev/bus/usb/002/004"),
            FakeVolume("mtp://Sony_Xperia_1_V_QV1/", "Sony Xperia 1 V", "multimedia-player", "/dev/bus/usb/002/009"),
            FakeVolume("gphoto2://Nikon_Corp._DSC_D850_3001/", "Nikon DSC D850", unix_device="/dev/bus/usb/003/002"),
            FakeVolume("gphoto2://Apple_Inc._iPhone_0000/", "Apple Inc. iPhone", unix_device="/dev/bus/usb/003/003"),
            card],
            [FakeMount("smb://nas/photos/", "photos", "folder-remote"),
             FakeMount("gphoto2://%5Busb%3A003%2C011%5D/", "Fujifilm X-T5")])
        devs = {d.label: d for d in camera.list_cameras(mon, self.sys)}
        kinds = {k: d.kind for k, d in devs.items()}
        self.assertEqual(kinds, {"Canon Digital Camera": "camera", "SAMSUNG Android": "phone", "HERO12 Black": "gopro",
                                 "Sony ILCE-7M4": "camera", "Sony Xperia 1 V": "phone", "Nikon DSC D850": "camera",
                                 "Apple Inc. iPhone": "phone", "Fujifilm X-T5": "camera"})
        c = devs["Canon Digital Camera"]
        self.assertEqual((c.protocol, c.vendor_id, c.model, c.usb_port, c.id, c.mounted, c.icon),
                         ("ptp", "04a9", "Canon Digital Camera", "usb:001,005", "04a9:32b4:0123456789ab", False,
                          "camera-photo"))
        s = devs["SAMSUNG Android"]
        self.assertEqual((s.protocol, s.serial), ("mtp", "R5CT00FAKE"))
        self.assertIn("USB debugging", s.help)
        n = devs["Nikon DSC D850"]                     # no sysfs entry: id falls back to the URI host
        self.assertEqual((n.vendor_id, n.id), ("", "Nikon_Corp._DSC_D850_3001"))
        f = devs["Fujifilm X-T5"]                      # mounted by URI, no volume
        self.assertTrue(f.mounted)
        self.assertEqual(f.id, "[usb:003,011]")
        self.assertNotIn("volume", json.dumps(c.as_dict()))
        self.assertEqual(camera.classify(self.dir.as_uri(), unix_device="/dev/sdb1"), "storage")
        self.assertEqual(camera.classify("smb://nas/x"), "")
        self.assertEqual(camera.classify("mtp://Garmin_Edge_1/", "Garmin Edge"), "mtp")

    def test_find_and_mount(self):
        tree = self.dir / "cam"
        tree.mkdir()
        vol = FakeVolume("gphoto2://Canon_Inc._Canon_Digital_Camera_0123456789ab/", "Canon Digital Camera",
                         unix_device="/dev/bus/usb/001/005", mount_to=tree.as_uri() + "/")
        mon = FakeMonitor([vol])
        with self.assertRaises(BadInput) as cm:
            camera.find_camera("nope", mon)
        self.assertIn("USB mode", str(cm.exception))
        d = camera.find_camera("Canon_Inc._Canon_Digital_Camera_0123456789ab", mon)
        self.assertEqual(camera.mount(d).rstrip("/"), tree.as_uri())
        self.assertTrue(d.mounted)
        self.assertEqual(camera.mount(d).rstrip("/"), tree.as_uri())
        self.assertEqual(vol.mount_calls, 1)
        src = CameraSource.from_device(d)
        self.assertIsInstance(src, MediaSource)
        self.assertEqual((src.kind, src.label), ("camera", "Canon Digital Camera"))

    def test_mount_failures_explained(self):
        busy = GLib.Error.new_literal(Gio.io_error_quark(), "Error initializing camera: -53: Could not claim the USB "
                                      "device", Gio.IOErrorEnum.FAILED)
        d = camera.list_cameras(FakeMonitor([FakeVolume("gphoto2://X/", "X", fail=busy)]), self.sys)[0]
        with self.assertRaises(BadInput) as cm:
            camera.mount(d)
        self.assertIn(HELP["busy_app"], str(cm.exception))
        d = camera.list_cameras(FakeMonitor([FakeVolume("gphoto2://X/", "X", hang=True)]), self.sys)[0]
        t0 = time.monotonic()
        with self.assertRaises(BadInput) as cm:
            camera.mount(d, timeout=0.3)
        self.assertIn("auto power-off", str(cm.exception))
        self.assertLess(time.monotonic() - t0, 7)
        ctx = Ctx(log=lambda m: None)
        ctx.cancel_event.set()
        with self.assertRaises(camera.Cancelled):
            camera.mount(d, ctx, timeout=30)


# ---- a fake camera tree ------------------------------------------------------------------------------------
def put(root: Path, rel: str, data: bytes = b"x", mtime: float = 1700000000.0):
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    os.utime(p, (mtime, mtime))
    return p


class TreeBase(unittest.TestCase):
    def setUp(self):
        self.dir = tmpdir("pk-cam-")
        self.root = self.dir / "camera"
        s1, s2 = "store_00010001", "store_00020001"
        for rel, data in [
            (f"{s1}/DCIM/100CANON/IMG_0001.CR3", b"R" * 3000), (f"{s1}/DCIM/100CANON/IMG_0001.JPG", b"J" * 1000),
            (f"{s1}/DCIM/100CANON/IMG_0002.JPG", b"J" * 10), (f"{s1}/DCIM/100CANON/IMG_0003.CR3", b"R"),
            (f"{s1}/DCIM/100CANON/IMG_0003.CR3.xmp", b"<x/>"), (f"{s1}/DCIM/100CANON/MVI_0004.MP4", b"V" * 50),
            (f"{s1}/DCIM/100CANON/.hidden.jpg", b"h"), (f"{s1}/DCIM/CANONMSC/M0100.CTG", b"c"),
            (f"{s1}/DCIM/101CANON/IMG_0101.jpeg", b"j"), (f"{s1}/PRIVATE/M4ROOT/CLIP/C0001.MP4", b"v"),
            (f"{s1}/MISC/notmedia.jpg", b"n"), (f"{s1}/DCIM/a/b/c/d/e/in.jpg", b"i"),
            (f"{s1}/DCIM/a/b/c/d/e/f/deep.jpg", b"d"), (f"{s2}/DCIM/100CANON/IMG_0001.JPG", b"K" * 900)]:
            put(self.root, rel, data)
        self.uri = self.root.as_uri()

    def tearDown(self):
        for p in self.dir.rglob("*"):
            if p.is_dir():
                p.chmod(0o755)
        shutil.rmtree(self.dir, ignore_errors=True)

    def src(self, ctx=None, fs=None, **kw):
        return CameraSource(self.uri, "cam1", "Test Camera", ctx=ctx or Ctx(log=self.lines.append), fs=fs, **kw)

    lines: list = []


class ListingTest(TreeBase):
    def setUp(self):
        super().setUp()
        self.lines = []

    def test_listing(self):
        gen = self.src().list_media()
        self.assertTrue(hasattr(gen, "__next__"))       # lazy
        items = list(gen)
        by = {(i.extra["storage"], i.folder, i.name): i for i in items}
        s1, s2 = "store_00010001", "store_00020001"
        self.assertEqual(set(by), {
            (s1, "DCIM/100CANON", "IMG_0001.CR3"), (s1, "DCIM/100CANON", "IMG_0001.JPG"),
            (s1, "DCIM/100CANON", "IMG_0002.JPG"), (s1, "DCIM/100CANON", "IMG_0003.CR3"),
            (s1, "DCIM/100CANON", "IMG_0003.CR3.xmp"), (s1, "DCIM/100CANON", "MVI_0004.MP4"),
            (s1, "DCIM/101CANON", "IMG_0101.jpeg"), (s1, "PRIVATE/M4ROOT/CLIP", "C0001.MP4"),
            (s1, "DCIM/a/b/c/d/e", "in.jpg"), (s2, "DCIM/100CANON", "IMG_0001.JPG")})
        raw = by[(s1, "DCIM/100CANON", "IMG_0001.CR3")]
        self.assertEqual((raw.kind, raw.size, raw.mtime), ("raw", 3000, 1700000000.0))
        self.assertTrue(raw.id.startswith("file://") and raw.id == raw.extra["uri"])
        self.assertEqual(by[(s1, "DCIM/100CANON", "IMG_0003.CR3.xmp")].kind, "sidecar")
        self.assertEqual(by[(s1, "DCIM/100CANON", "MVI_0004.MP4")].kind, "video")
        self.assertEqual(by[(s1, "DCIM/101CANON", "IMG_0101.jpeg")].kind, "photo")
        groups = {}
        for i in items:
            groups.setdefault(i.group, set()).add((i.extra["storage"], i.name))
        self.assertEqual(groups["DCIM/100CANON/IMG_0001"], {(s1, "IMG_0001.CR3"), (s1, "IMG_0001.JPG"),
                                                            (s2, "IMG_0001.JPG")})   # RAW slot 1 + JPG slot 2
        self.assertEqual(groups["DCIM/100CANON/IMG_0003"], {(s1, "IMG_0003.CR3"), (s1, "IMG_0003.CR3.xmp")})
        self.assertEqual(len(groups["DCIM/100CANON/IMG_0002"]), 1)
        other = [i.name for i in self.src(include_other=True).list_media() if i.kind == "other"]
        self.assertEqual(other, ["M0100.CTG"])
        shallow = [i.name for i in self.src(max_depth=2).list_media()]
        self.assertNotIn("C0001.MP4", shallow)
        self.assertIn("IMG_0002.JPG", shallow)

    def test_flat_root_and_phone_layout(self):
        self.uri = (self.root / "store_00010001").as_uri()
        self.assertEqual([s[0] for s in self.src().storages()], [""])
        self.assertIn("IMG_0002.JPG", [i.name for i in self.src().list_media()])
        phone = self.dir / "phone"
        put(phone, "Internal shared storage/DCIM/Camera/PXL_1.jpg")
        put(phone, "Internal shared storage/DCIM/.thumbnails/t.jpg")
        put(phone, "Internal shared storage/Pictures/Screenshots/s.png")
        put(phone, "Internal shared storage/Android/data/x.jpg")
        self.uri = phone.as_uri()
        self.assertEqual(sorted(i.folder + "/" + i.name for i in self.src().list_media()),
                         ["DCIM/Camera/PXL_1.jpg", "Pictures/Screenshots/s.png"])

    def test_unreadable_folder_skipped_and_cancel(self):
        if os.geteuid() != 0:
            (self.root / "store_00010001/DCIM/101CANON").chmod(0)
            names = [i.name for i in self.src().list_media()]
            self.assertNotIn("IMG_0101.jpeg", names)
            self.assertIn("IMG_0001.CR3", names)
            self.assertTrue(any("skipped DCIM/101CANON" in m for m in self.lines))
        ctx = Ctx(log=lambda m: None)
        it = self.src(ctx).list_media()
        next(it)
        ctx.cancel_event.set()
        self.assertLess(len(list(it)), 6)

    def test_info(self):
        info = self.src().info()
        self.assertEqual([s["name"] for s in info["storages"]], ["store_00010001", "store_00020001"])
        self.assertGreater(info["storages"][0]["size"], 0)
        self.assertIn("free", info["storages"][0])


class FetchDeleteTest(TreeBase):
    def setUp(self):
        super().setUp()
        self.lines = []
        self.out = self.dir / "out"
        self.out.mkdir()

    def item(self, name="IMG_0001.CR3", **kw):
        return next(i for i in self.src(**kw).list_media() if i.name == name)

    def test_fetch_with_progress(self):
        put(self.root, "store_00010001/DCIM/100CANON/BIG_0001.MOV", os.urandom(3_000_000), 1600000000.0)
        it = self.item("BIG_0001.MOV")
        seen = []
        self.src().fetch(it, self.out / "BIG_0001.MOV", seen.append)
        dest = self.out / "BIG_0001.MOV"
        self.assertEqual(dest.read_bytes(), (self.root / "store_00010001/DCIM/100CANON/BIG_0001.MOV").read_bytes())
        self.assertEqual(seen[-1], 3_000_000)
        self.assertEqual(seen, sorted(seen))
        self.assertGreater(len(seen), 1)
        self.assertEqual(dest.stat().st_mtime, 1600000000.0)
        self.assertEqual(list(self.out.iterdir()), [dest])

    def test_fetch_short_copy_and_missing(self):
        it = self.item()
        it.size = 9999
        with self.assertRaises(BadInput) as cm:
            self.src().fetch(it, self.out / "a.cr3")
        self.assertIn("3000 of 9999", str(cm.exception))
        (self.root / "store_00010001/DCIM/100CANON/IMG_0002.JPG").unlink()
        with self.assertRaises(BadInput) as cm:
            self.src().fetch(self.item("IMG_0001.JPG").__class__(id=self.uri + "/store_00010001/DCIM/100CANON/"
                                                                    "IMG_0002.JPG", name="IMG_0002.JPG", size=10),
                             self.out / "b.jpg")
        self.assertIn("disconnected", str(cm.exception))
        self.assertEqual(list(self.out.iterdir()), [])

    def test_cancel(self):
        ctx = Ctx(log=lambda m: None)
        ctx.cancel_event.set()
        with self.assertRaises(camera.Cancelled):
            self.src(ctx).fetch(self.item(), self.out / "x")
        put(self.root, "store_00010001/DCIM/100CANON/BIG.MOV", b"\0" * 8_000_000)
        ctx = Ctx(log=lambda m: None)

        def slow(n):                                    # first chunk: user presses Cancel, device is slow
            if not ctx.cancelled():
                ctx.cancel_event.set()
                time.sleep(0.6)
        with self.assertRaises(camera.Cancelled):
            self.src(ctx).fetch(self.item("BIG.MOV"), self.out / "BIG.MOV", slow)
        self.assertEqual(list(self.out.iterdir()), [])

    def test_delete(self):
        it = self.item()
        p = Path(Gio.File.new_for_uri(it.id).get_path())
        dry = Ctx(log=self.lines.append, dry_run=True)
        self.src(dry).delete(it)
        self.assertTrue(p.exists())
        self.assertIn("[dry-run] delete DCIM/100CANON/IMG_0001.CR3", self.lines[-1])
        s = self.src()
        self.assertTrue(s.can_delete())
        s.delete(it)
        self.assertFalse(p.exists())

    def test_delete_refused(self):
        class NoDelete(GioFS):
            def delete(self, uri, cancellable=None):
                raise gerr(Gio.IOErrorEnum.NOT_SUPPORTED, "Operation not supported")
        s = self.src(fs=NoDelete())
        self.assertTrue(s.can_delete())
        with self.assertRaises(BadInput) as cm:
            s.delete(self.item())
        self.assertIn(HELP["no_delete"], str(cm.exception))
        self.assertFalse(s.can_delete())                # sticky for the session

        it = self.item("IMG_0002.JPG")
        it.extra["can_delete"] = False                  # protected on the camera (access::can-delete false)
        with self.assertRaises(BadInput) as cm:
            self.src().delete(it)
        self.assertIn("protected", str(cm.exception))
        self.assertTrue(Path(Gio.File.new_for_uri(it.id).get_path()).exists())

        class ReadOnly(GioFS):
            def fsinfo(self, uri):
                return {"free": 0, "size": 1, "readonly": True, "fs_type": "gphoto2"}
        self.assertFalse(self.src(fs=ReadOnly()).can_delete())

        if os.geteuid() != 0:                           # a real GIO refusal: folder not writable
            folder = self.root / "store_00010001/DCIM/101CANON"
            folder.chmod(0o555)
            with self.assertRaises(BadInput) as cm:
                self.src().delete(self.item("IMG_0101.jpeg"))
            self.assertIn(HELP["no_delete"], str(cm.exception))


# ---- optional gphoto2 command ----------------------------------------------------------------------------
class FakeGPhoto2:
    def __init__(self, mode=""):
        self.mode = mode

    def __enter__(self):
        self.dir = tmpdir("pk-gp-")
        b = self.dir / "bin"
        b.mkdir()
        exe = b / "gphoto2"
        exe.write_text(f"#!/bin/sh\nexec {sys.executable} {HERE / 'fake_gphoto2.py'} \"$@\"\n")
        exe.chmod(0o755)
        self.log = self.dir / "gp.log"
        self.log.touch()
        self.old = {k: os.environ.get(k) for k in ("PATH", "FAKE_GP_LOG", "FAKE_GP_MODE", "GADGETRY_GPHOTO2")}
        os.environ.update(PATH=f"{b}{os.pathsep}{os.environ['PATH']}", FAKE_GP_LOG=str(self.log),
                          FAKE_GP_MODE=self.mode)
        os.environ.pop("GADGETRY_GPHOTO2", None)
        return self

    def calls(self):
        return [json.loads(ln) for ln in self.log.read_text().splitlines()]

    def __exit__(self, *a):
        for k, v in self.old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.dir, ignore_errors=True)


class GPhoto2Test(unittest.TestCase):
    def test_clock_dry_run_vs_real(self):
        with FakeGPhoto2() as fg:
            lines = []
            self.assertEqual(GPhoto2("usb:001,005", Ctx(log=lines.append, dry_run=True)).set_clock(), "datetime")
            self.assertEqual(fg.calls(), [["--port", "usb:001,005", "--list-config"]])
            self.assertIn("[dry-run] gphoto2 --port usb:001,005 --set-config datetime=now", lines[-1])
            lines.clear()
            GPhoto2("usb:001,005", Ctx(log=lines.append)).set_clock()
            self.assertEqual(fg.calls()[-1], ["--port", "usb:001,005", "--set-config", "datetime=now"])
            self.assertIn("$ gphoto2 --port usb:001,005 --set-config datetime=now", lines[-1])
            self.assertTrue(any("clock" in m for m in lines))
        with FakeGPhoto2("utc") as fg:
            GPhoto2(ctx=Ctx(log=lambda m: None)).set_clock()
            self.assertEqual(fg.calls()[-1], ["--set-config", "datetimeutc=now"])
        with FakeGPhoto2("noclock") as fg:
            with self.assertRaises(BadInput) as cm:
                GPhoto2().set_clock()
            self.assertIn("camera's menu", str(cm.exception))
            self.assertFalse(any("--set-config" in c for c in fg.calls()))

    def test_reads(self):
        with FakeGPhoto2() as fg:
            g = GPhoto2("usb:001,005", Ctx(log=lambda m: None, dry_run=True))   # reads still run in dry runs
            self.assertEqual(g.autodetect(), [{"model": "Canon EOS R6", "port": "usb:001,005"}])
            s = g.summary()
            self.assertEqual((s["manufacturer"], s["model"], s["firmware"], s["serial"], s["battery"]),
                             ("Canon Inc.", "Canon EOS R6", "3-1.8.2", "0123456789ab", "75%"))
            self.assertEqual(g.battery(), "75%")
            self.assertIn("/main/settings/datetime", g.list_config())
            iso = g.get_config("iso")
            self.assertEqual((iso["label"], iso["type"], iso["current"], iso["readonly"], iso["choices"]),
                             ("ISO Speed", "RADIO", "Auto", False, ["Auto", "100", "200"]))
            self.assertFalse(any("--set-config" in c for c in fg.calls()))
            for bad in ("-x", "a b", "../x", ""):
                with self.assertRaises(BadInput):
                    g.get_config(bad)
            with self.assertRaises(BadInput):
                g.set_config("iso", "1\n2")
            with self.assertRaises(BadInput):
                GPhoto2("usb:1,5; rm")

    def test_busy_and_missing(self):
        with FakeGPhoto2("busy"):
            with self.assertRaises(BadInput) as cm:
                GPhoto2("usb:001,005").summary()
            msg = str(cm.exception)
            self.assertIn("-53", msg)
            self.assertIn(HELP["busy_app"], msg)
            self.assertIn("release camera", msg)
        old = os.environ["PATH"], os.environ.pop("GADGETRY_GPHOTO2", None)
        empty = tmpdir("pk-empty-")
        os.environ["PATH"] = str(empty)
        try:
            self.assertEqual(camera.gphoto2_bin(), "")
            with self.assertRaises(BadInput) as cm:
                GPhoto2()
            self.assertIn("isn't installed", str(cm.exception))
        finally:
            os.environ["PATH"] = old[0]
            empty.rmdir()

    def test_camera_info(self):
        d = tmpdir("pk-cam-")
        try:
            put(d, "DCIM/100CANON/IMG_1.JPG")
            dev = camera.CameraDevice(uri="gphoto2://X/", label="Canon EOS R6", kind="camera", protocol="ptp",
                                      mounted=True, mount_uri=d.as_uri() + "/", unix_device="/dev/bus/usb/001/005")
            with FakeGPhoto2():
                info = camera.camera_info(dev, use_gphoto2=True)
            self.assertEqual((info["label"], info["usb_port"], info["battery"], info["model"], info["gphoto2"]),
                             ("Canon EOS R6", "usb:001,005", "75%", "Canon EOS R6", True))
            self.assertEqual(info["storages"][0]["name"], "")
            self.assertGreater(info["storages"][0]["size"], 0)
        finally:
            shutil.rmtree(d, ignore_errors=True)


class ExplainTest(unittest.TestCase):
    def test_messages(self):
        cases = [
            ("Error initializing camera: -53: Could not claim the USB device", "", "busy_app"),
            ("*** Error (-60: 'Could not lock the device') ***", "", "busy_app"),
            ("Error initializing camera: -52: Could not find the requested device on the USB port", "", "asleep"),
            ("Error communicating with camera: -10: Timeout reading from or writing to the port", "", "asleep"),
            ("Error: -110: I/O in progress", "", "ptp_busy"),
            ("PTP Access Denied", "", "mode"),
            ("PTP Device Busy", "", "ptp_busy"),
            ("Unable to open MTP device '001,007'", "", "phone"),
            ("No storage found on device", "", "phone"),
            ("Operation not supported", "delete", "no_delete"),
            ("Error deleting file: -6: Unsupported operation", "delete", "no_delete"),
        ]
        for msg, action, key in cases:
            self.assertEqual(camera.explain(msg, action), HELP[key], msg)
        self.assertEqual(camera.explain("Operation not supported"), "")
        self.assertEqual(camera.explain("photo 2024-10: odd"), "")
        self.assertEqual(camera.explain(gerr(Gio.IOErrorEnum.NOT_SUPPORTED, "x"), "delete"), HELP["no_delete"])
        self.assertEqual(camera.explain(gerr(Gio.IOErrorEnum.PERMISSION_DENIED, "x"), "delete"), HELP["no_delete"])
        self.assertEqual(camera.explain(gerr(Gio.IOErrorEnum.READ_ONLY, "x")), HELP["read_only"])
        self.assertEqual(camera.explain(gerr(Gio.IOErrorEnum.NOT_FOUND, "x")), HELP["gone"])
        self.assertEqual(camera.explain(gerr(Gio.IOErrorEnum.PERMISSION_DENIED, "Permission denied")), HELP["perm"])

    def test_name_neutral_texts(self):
        texts = list(HELP.values()) + camera.no_camera_help()
        self.assertTrue(texts and not any("gadgetry" in t.lower() for t in texts))
        self.assertTrue(any("Charging only" in t for t in camera.no_camera_help()))


if __name__ == "__main__":
    unittest.main()
