"""Windows WPD backend (camera_win) against faked PowerShell: discovery JSON for a Samsung phone, a Canon camera and a
GoPro in MTP mode; serial parsing (also from the parent instance id of a composite device); listing; how scripts and
requests carry names (unicode, quotes); the long-running copy/delete helper as a fake process; an import through
media.run_import with delete-after only after verification; the backend dispatcher in camera.py; and camera.py
importing without PyGObject. Nothing here starts PowerShell or touches a device."""
import base64
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from harness import PKG, SCRATCH

from gadgetry.devices import camera, camera_win
from gadgetry.library import media
from gadgetry.devices.camera import HELP
from gadgetry.devices.camera_win import MARK, WpdSource, b64json, unb64json
from gadgetry.common import BadInput, Ctx
from gadgetry.sources import MediaSource

GUID = "{6ac27878-a6fa-4155-ba85-f98f491d4f33}"
PC = "::{20D04FE0-3AEA-1069-A2D8-08002B30309D}\\"
SAMSUNG = PC + "\\\\?\\usb#vid_04e8&pid_6860&mi_00#6&2b4f8a2c&0&0000#" + GUID
CANON = PC + "\\\\?\\usb#vid_04a9&pid_32b4#0123456789ab#" + GUID
GOPRO = PC + "\\\\?\\usb#vid_2672&pid_0059#C3501324500000#" + GUID
PIXEL = PC + "\\\\?\\usb#vid_18d1&pid_4ee1#1A2B3C4D5E#" + GUID
T0 = 1714559400                      # 2024-05-01 10:30 UTC

ENUM_ANSWER = {"devices": [
    {"name": "Galaxy S23", "path": SAMSUNG, "type": "Mobile Phone", "parent": "USB\\VID_04E8&PID_6860\\R5CT00FAKE",
     "error": "", "storages": [{"name": "Internal storage", "free": 100_000_000_000, "size": 256_000_000_000}]},
    {"name": "Canon EOS R6", "path": CANON, "type": "Digital Camera", "parent": "", "error": "",
     "storages": [{"name": "SD1", "free": "30000000000", "size": "64000000000"}, {"name": "SD2", "free": None,
                                                                                    "size": None}]},
    {"name": "HERO12 Black", "path": GOPRO, "type": "Portable Device", "parent": "", "error": "",
     "storages": [{"name": "External Memory", "free": 1, "size": 2}]},
    {"name": "Pixel 8", "path": PIXEL, "type": "Mobile Phone", "parent": "", "error": "", "storages": []},
    {"name": "USB stick", "path": PC + "\\\\?\\swd#wpdbusenum#_??_usbstor#disk&ven_x#{guid}", "storages": []},
]}

WEIRD = "it's \"quoted\" $(calc) `tick` Ünïcødé 写真 😀.jpg"
LIST_FILES = [
    {"s": "Internal storage", "f": "DCIM/Camera", "n": "20240501_103000.jpg", "z": 11, "t": T0},
    {"s": "Internal storage", "f": "DCIM/Camera", "n": "20240501_103500.mp4", "z": 21, "t": T0 + 300},
    {"s": "Internal storage", "f": "DCIM/Camera", "n": WEIRD, "z": 5, "t": T0 + 600},
    {"s": "Internal storage", "f": "DCIM/Camera", "n": ".pending-123.jpg", "z": 3, "t": T0},
    {"s": "Internal storage", "f": "DCIM/Camera", "n": "notes.txt", "z": 3, "t": T0},
    {"s": "Internal storage", "f": "Pictures/Screenshots", "n": "Screenshot_1.png", "z": 7, "t": None},
    {"s": "Internal storage", "f": "DCIM/Camera", "n": "IMG_0002.JPG", "z": -1, "t": 0},
]


def tmpdir(prefix):
    Path(SCRATCH).mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix=prefix, dir=SCRATCH))


def script_of(argv) -> str:
    i = argv.index("-EncodedCommand")
    return base64.b64decode(argv[i + 1]).decode("utf-16-le")


def params_of(script: str):
    m = re.search(r"^\$P = FromB64 '([A-Za-z0-9+/=]*)'$", script, re.M)
    return unb64json(m[1])


def answer(obj) -> str:
    return "WARNING: some PowerShell noise\n" + MARK + b64json(obj) + "\n"


# ---- fakes --------------------------------------------------------------------------------------------------------
class FakeServerProc:
    """Stands in for the SERVER_PS process: decodes request lines, 'copies' from an in-memory device into the dest
    folder, deletes, and answers in the same marker format. `events` records what happened, in order."""

    def __init__(self, device: dict, events: list, deletable=True, short=(), hang=False):
        self.device, self.events, self.deletable, self.short, self.hang = device, events, deletable, set(short), hang
        self.out, self.rc, self.buf = queue.Queue(), None, b""
        self.stdin = self
        self.stdout = iter(self.out.get, None)
        self._say({"ready": True})

    def _say(self, obj):
        self.out.put((MARK + b64json(obj) + "\n").encode("ascii"))

    def write(self, b):
        assert isinstance(b, bytes) and b.isascii()
        self.buf += b

    def flush(self):
        while b"\n" in self.buf:
            line, self.buf = self.buf.split(b"\n", 1)
            self._handle(unb64json(line.decode("ascii")))

    def _handle(self, req):
        rid = req["id"]
        if req["op"] == "quit":
            self.events.append(("quit",))
            self.rc = 0
            self.out.put(None)
            return
        if self.hang:
            return
        if req["op"] == "copy":
            for it in req["items"]:
                k = (it["storage"], it["folder"], it["name"])
                if k not in self.device:
                    self._say({"id": rid, "key": it["key"], "ok": False, "error": "GONE: the file is no longer on the device"})
                    continue
                data = self.device[k]
                if it["name"] in self.short:
                    data = data[:-1]
                Path(it["dest"], it["name"]).write_bytes(data)
                self.events.append(("copy", it["name"], it["dest"]))
                self._say({"id": rid, "key": it["key"], "progress": len(data) // 2})
                self._say({"id": rid, "key": it["key"], "progress": len(data)})
                self._say({"id": rid, "key": it["key"], "ok": True, "file": str(Path(it["dest"], it["name"]))})
            self._say({"id": rid, "done": True})
        elif req["op"] == "delete":
            r = req["item"]
            k = (r["storage"], r["folder"], r["name"])
            if not self.deletable:
                self._say({"id": rid, "ok": False, "done": True,
                           "error": "NODELETE: the file is still on the device (deleting was refused or not confirmed)"})
                return
            self.device.pop(k)
            self.events.append(("delete", r["name"]))
            self._say({"id": rid, "ok": True, "done": True})

    def poll(self):
        return self.rc

    def kill(self):
        self.events.append(("kill",))
        if self.rc is None:
            self.rc = -9
            self.out.put(None)

    def wait(self, timeout=None):
        return self.rc


class FakeRunner:
    """run(): answers ENUM_PS / LIST_PS from fixtures; spawn(): a FakeServerProc. Records every script."""

    def __init__(self, device=None, list_files=None, **server_kw):
        self.device = device if device is not None else {}
        self.list_files = list_files if list_files is not None else LIST_FILES
        self.server_kw, self.scripts, self.spawned, self.events = server_kw, [], [], []

    def run(self, argv, *, timeout=60, env=None, cwd=None, input=None, cancel=None):
        assert argv[0].lower().endswith(("powershell.exe", "powershell", "pwsh")) and "-EncodedCommand" in argv
        s = script_of(argv)
        self.scripts.append(s)
        if "Emit @{ devices = $out }" in s:
            return 0, answer(ENUM_ANSWER), ""
        if "Emit @{ ok = $true; files = $files" in s:
            return 0, answer({"ok": True, "files": self.list_files, "skipped": [{"f": "DCIM/.thumbnails", "e": "x"}]}), ""
        return 1, "", "unexpected script"

    def spawn(self, argv, *, env=None):
        s = script_of(argv)
        assert "Emit @{ ready = $true }" in s and "CopyHere($it, 1556)" in s
        self.scripts.append(s)
        p = FakeServerProc(self.device, self.events, **self.server_kw)
        self.spawned.append(p)
        return p


def devices(runner=None):
    return {d.label: d for d in camera_win.list_devices(runner or FakeRunner(), exe="powershell.exe")}


# ---- tests -----------------------------------------------------------------------------------------------------------
class DiscoveryTest(unittest.TestCase):
    def test_classify_and_serials(self):
        devs = devices()
        self.assertEqual(sorted(devs), ["Canon EOS R6", "Galaxy S23", "HERO12 Black", "Pixel 8"])  # USB stick left out
        self.assertEqual({k: (d.kind, d.protocol) for k, d in devs.items()},
                         {"Galaxy S23": ("phone", "mtp"), "Canon EOS R6": ("camera", "ptp"),
                          "HERO12 Black": ("gopro", "mtp"), "Pixel 8": ("phone", "mtp")})
        s = devs["Galaxy S23"]
        self.assertEqual((s.vendor_id, s.product_id, s.serial, s.id, s.backend), ("04e8", "6860", "R5CT00FAKE",
                                                                                 "04e8:6860:R5CT00FAKE", "wpd"))
        self.assertIn("USB debugging", s.help)
        self.assertEqual(s.storages, [{"name": "Internal storage", "free": 100_000_000_000, "size": 256_000_000_000}])
        c = devs["Canon EOS R6"]
        self.assertEqual((c.serial, c.id, c.path), ("0123456789ab", "04a9:32b4:0123456789ab", CANON))
        self.assertEqual(c.storages[0], {"name": "SD1", "free": 30_000_000_000, "size": 64_000_000_000})
        self.assertEqual(devs["HERO12 Black"].serial, "C3501324500000")
        self.assertIn("File transfer", devs["Pixel 8"].help)       # no storages: locked / charging only
        d = c.as_dict()
        self.assertEqual((d["backend"], d["usb_port"], d["path"]), ("wpd", "", CANON))
        json.dumps(d)

    def test_parse_device_path(self):
        p = camera_win.parse_device_path
        self.assertEqual(p(CANON), {"vendor_id": "04a9", "product_id": "32b4", "serial": "0123456789ab",
                                    "interface": ""})
        self.assertEqual(p(SAMSUNG)["serial"], "")                  # composite, no parent known
        self.assertEqual(p(SAMSUNG)["interface"], "00")
        self.assertEqual(p(SAMSUNG, "USB\\VID_04E8&PID_6860\\R5CT00FAKE")["serial"], "R5CT00FAKE")
        self.assertEqual(p(SAMSUNG, "USB\\VID_04E8&PID_6860\\5&1234&0&3")["serial"], "")   # parent without serial
        self.assertEqual(p(PC + "\\\\?\\USB#VID_04E8&PID_6860&MS_COMP_MTP&SAMSUNG_Android#7&abc&0&0000#" + GUID,
                           "USB\\VID_04E8&PID_6860\\RZ8N")["vendor_id"], "04e8")
        self.assertEqual(p("C:\\"), {})

    def test_adb_merge_by_serial(self):
        """gui._merge_mtp hides a files-only entry whose serial is an adb serial: the WPD serial must match adb's."""
        adb_serials = {"R5CT00FAKE"}
        shown = [d.label for d in devices().values() if not (d.serial and d.serial in adb_serials)]
        self.assertNotIn("Galaxy S23", shown)
        self.assertIn("Canon EOS R6", shown)

    def test_no_answer(self):
        class Silent(FakeRunner):
            def run(self, argv, **kw):
                return 1, "", "Exception calling CopyHere: 0x80070015"
        with self.assertRaises(BadInput) as cm:
            camera_win.list_devices(Silent())
        self.assertIn("no answer", str(cm.exception))


class EncodingTest(unittest.TestCase):
    def test_scripts_carry_names_as_base64(self):
        dev = camera.CameraDevice(uri="wpd://x/", label="P", kind="phone", protocol="mtp", backend="wpd",
                                  path=PC + "\\\\?\\usb#vid_04e8&pid_6860#it's\"$(x)`#" + GUID)
        src = WpdSource(dev, runner=FakeRunner())
        s = src.list_script()
        self.assertTrue(s.isascii())
        self.assertNotIn("it's", s)
        self.assertEqual(params_of(s), {"path": dev.path, "dirs": list(camera.MEDIA_DIRS), "depth": camera.MAX_DEPTH})
        argv = camera_win.ps_argv(s, "powershell.exe")
        self.assertEqual(argv[:2], ["powershell.exe", "-NoLogo"])
        self.assertIn("-NonInteractive", argv)
        self.assertEqual(script_of(argv), s)                        # UTF-16LE base64, decodes back exactly
        self.assertLess(sum(len(a) + 3 for a in argv), camera_win.MAX_CMDLINE)
        for body in (camera_win.ENUM_PS, camera_win.SERVER_PS):
            a = camera_win.ps_argv(camera_win.build_script(body))
            self.assertLess(sum(len(x) + 3 for x in a), camera_win.MAX_CMDLINE)
            self.assertTrue(camera_win.build_script(body).isascii())

    def test_copy_batch_request(self):
        dev = devices()["Galaxy S23"]
        src = WpdSource(dev, runner=FakeRunner())
        names = [WEIRD, "a'b.jpg", 'c"d.JPG', "e\\f.mp4", "ü\u200b.heic"]
        items = [camera.MediaItem(id=f"Internal storage/DCIM/Camera/{n}", name=n, size=9, folder="DCIM/Camera",
                                  extra={"storage": "Internal storage", "wpd": {"storage": "Internal storage",
                                                                                "folder": "DCIM/Camera", "name": n}})
                 for n in names]
        dests = [Path("C:/Users/O'Brien/Pictures/Lib/.import-tmp/.wpd-staging/0" + str(i)) for i in range(len(items))]
        req = src.copy_request(list(zip(items, dests)))
        line = b64json({**req, "id": 7})
        self.assertTrue(line.isascii())
        self.assertTrue(re.fullmatch(r"[A-Za-z0-9+/=]+", line))      # nothing PowerShell could interpret
        back = unb64json(line)
        self.assertEqual([i["name"] for i in back["items"]], names)
        self.assertEqual([i["dest"] for i in back["items"]], [str(d) for d in dests])
        self.assertEqual({i["path"] for i in back["items"]}, {SAMSUNG})
        self.assertEqual([i["key"] for i in back["items"]], ["0", "1", "2", "3", "4"])
        self.assertEqual(back["op"], "copy")

    def test_answers_and_errors(self):
        txt = "noise\r\n" + MARK + b64json({"a": "写真 'x'"}) + "\r\n" + MARK + "%%%bad\n"
        self.assertEqual(camera_win.parse_answers(txt), [{"a": "写真 'x'"}])
        self.assertEqual(camera_win.explain_win("Exception from HRESULT: 0x80070020"), HELP["busy_app"])
        self.assertEqual(camera_win.explain_win("x 0x8007048F y"), HELP["gone"])
        self.assertEqual(camera_win.explain_win("TIMEOUT: no progress"), HELP["asleep"])
        self.assertEqual(camera_win.explain_win("NODELETE: still there", "delete"), HELP["no_delete"])
        self.assertEqual(camera_win.explain_win("all fine"), "")


class SourceTest(unittest.TestCase):
    def setUp(self):
        self.dir = tmpdir("pk-wpd-")
        self.dev = devices()["Galaxy S23"]
        st = "Internal storage"
        self.device = {(st, "DCIM/Camera", "20240501_103000.jpg"): b"J" * 11,
                       (st, "DCIM/Camera", "20240501_103500.mp4"): b"V" * 21,
                       (st, "DCIM/Camera", WEIRD): b"W" * 5,
                       (st, "Pictures/Screenshots", "Screenshot_1.png"): b"P" * 7}
        self.patches = [mock.patch.object(media, "EXIFTOOL", None), mock.patch.object(media, "FFPROBE", None),
                        mock.patch.dict(os.environ, {"GADGETRY_HOME": str(self.dir / "home")})]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        shutil.rmtree(self.dir, ignore_errors=True)

    def runner(self, device=None, **kw):
        return FakeRunner(self.device if device is None else device, LIST_FILES[:-1], **kw)

    def src(self, runner, ctx=None, **kw):
        return WpdSource(self.dev, ctx or Ctx(log=lambda m: None), runner=runner, exe="powershell.exe", **kw)

    def test_listing(self):
        r = self.runner()
        lines = []
        src = self.src(r, Ctx(log=lines.append))
        self.assertIsInstance(src, MediaSource)
        items = list(src.list_media())
        self.assertEqual([i.id for i in items], [
            "Internal storage/DCIM/Camera/20240501_103000.jpg", "Internal storage/DCIM/Camera/20240501_103500.mp4",
            f"Internal storage/DCIM/Camera/{WEIRD}", "Internal storage/Pictures/Screenshots/Screenshot_1.png"])
        jpg, mp4, weird, png = items
        self.assertEqual((jpg.kind, jpg.size, jpg.mtime, jpg.folder, jpg.group), ("photo", 11, float(T0), "DCIM/Camera",
                                                                                 "DCIM/Camera/20240501_103000"))
        self.assertEqual((mp4.kind, weird.name, png.mtime), ("video", WEIRD, None))
        self.assertEqual(jpg.extra["wpd"], {"storage": "Internal storage", "folder": "DCIM/Camera",
                                            "name": "20240501_103000.jpg"})
        self.assertTrue(any("skipped DCIM/.thumbnails" in m for m in lines))
        other = [i.name for i in self.src(FakeRunner(self.device), include_other=True).list_media() if i.kind == "other"]
        self.assertEqual(other, ["notes.txt"])
        unknown = [i for i in self.src(FakeRunner(self.device)).list_media() if i.name == "IMG_0002.JPG"][0]
        self.assertEqual((unknown.size, unknown.mtime), (-1, None))
        self.assertFalse(hasattr(src, "local_path"))
        self.assertEqual(r.spawned, [])                              # listing is one one-shot call

    def test_import_delete_after_verify(self):
        r = self.runner()
        src = self.src(r)
        lib = self.dir / "lib"
        plan = media.plan_import(src, lib, layout="{year}")
        res = media.run_import(plan, Ctx(log=lambda m: None), delete_after=True, confirm_delete=True)
        self.assertEqual((res["copied"], res["deleted"], res["failed"]), (4, 4, []))
        self.assertEqual(len(r.spawned), 1)                           # one helper for the whole import
        self.assertEqual(r.events[-1], ("quit",))                     # closed by session()
        self.assertEqual((lib / "2024" / WEIRD).read_bytes(), b"W" * 5)
        self.assertEqual((lib / "2024" / "20240501_103500.mp4").read_bytes(), b"V" * 21)
        self.assertEqual((lib / "2024" / WEIRD).stat().st_mtime, T0 + 600)
        self.assertEqual(self.device, {})
        copied = set()
        for ev in r.events:                                           # every delete comes after its copy
            if ev[0] == "copy":
                copied.add(ev[1])
                self.assertIn(".wpd-staging", ev[2])
            elif ev[0] == "delete":
                self.assertIn(ev[1], copied)
        self.assertFalse((lib / media.TMP).exists())

    def test_short_copy_not_deleted(self):
        r = self.runner(short={"20240501_103500.mp4"})
        src = self.src(r)
        plan = media.plan_import(src, self.dir / "lib", layout="{year}")
        res = media.run_import(plan, Ctx(log=lambda m: None), delete_after=True, confirm_delete=True)
        self.assertEqual(res["copied"], 3)
        self.assertEqual([f["id"] for f in res["failed"]], ["Internal storage/DCIM/Camera/20240501_103500.mp4"])
        self.assertIn("got 20 of 21 bytes", res["failed"][0]["error"])
        self.assertEqual(list(self.device), [("Internal storage", "DCIM/Camera", "20240501_103500.mp4")])
        self.assertNotIn(("delete", "20240501_103500.mp4"), r.events)

    def test_dry_run_and_refused_delete(self):
        r = self.runner()
        plan = media.plan_import(self.src(r), self.dir / "lib")
        res = media.run_import(plan, Ctx(log=lambda m: None, dry_run=True), delete_after=True)
        self.assertEqual((len(res["would_copy"]), len(res["would_delete"]), r.spawned), (4, 4, []))

        r = self.runner(deletable=False)
        src = self.src(r)
        plan = media.plan_import(src, self.dir / "lib2", layout="{year}")
        res = media.run_import(plan, Ctx(log=lambda m: None), delete_after=True, confirm_delete=True)
        self.assertEqual((res["copied"], res["deleted"]), (4, 0))
        self.assertIn(HELP["no_delete"], res["failed"][0]["error"])
        self.assertFalse(src.can_delete())                            # sticky for the session
        self.assertEqual(len(self.device), 4)
        with self.assertRaises(BadInput):
            media.run_import(plan, Ctx(log=lambda m: None), delete_after=True, confirm_delete=True)

    def test_fetch_gone_cancel_and_hang(self):
        out = self.dir / "out"
        out.mkdir()
        items = {i.name: i for i in self.src(self.runner()).list_media()}
        r = self.runner({})
        with self.assertRaises(BadInput) as cm:
            self.src(r).fetch(items["Screenshot_1.png"], out / "a.png")
        self.assertIn(HELP["gone"], str(cm.exception))
        self.assertEqual(list(out.iterdir()), [])                     # staging cleaned up

        ctx = Ctx(log=lambda m: None)
        r = self.runner()

        def prog(n):                                                  # the user cancels mid-copy
            ctx.cancel_event.set()
            raise camera.Cancelled("stop")
        with self.assertRaises(camera.Cancelled):
            self.src(r, ctx).fetch(items["20240501_103500.mp4"], out / "b.mp4", prog)
        self.assertIn(("kill",), r.events)                            # helper killed: it was mid-request
        self.assertEqual(list(out.iterdir()), [])
        with self.assertRaises(camera.Cancelled):
            self.src(r, ctx).fetch(items["20240501_103500.mp4"], out / "b.mp4")

        r = self.runner(hang=True)
        src = self.src(r, reply_timeout=0.5)                          # python-side limit on helper silence
        with self.assertRaises(BadInput) as cm:
            src.fetch(items["Screenshot_1.png"], out / "c.png")
        self.assertIn("no answer", str(cm.exception))
        self.assertIn(("kill",), r.events)
        self.assertEqual(list(out.iterdir()), [])

    def test_info(self):
        st = WpdSource(self.dev, runner=FakeRunner()).info()["storages"]
        self.assertEqual([(s["name"], s["free"], s["size"]) for s in st],
                         [("Internal storage", 100_000_000_000, 256_000_000_000)])


class DispatchTest(unittest.TestCase):
    def test_backend_dispatch(self):
        r = FakeRunner()
        devs = camera.list_cameras(backend="wpd", runner=r)
        self.assertEqual(len(devs), 4)
        with mock.patch.dict(os.environ, {"GADGETRY_CAMERA_BACKEND": "wpd"}):
            self.assertEqual(camera.default_backend(), "wpd")
            d = camera.find_camera("04e8:6860:R5CT00FAKE", runner=r)
        self.assertEqual(camera.mount(d), d.uri)
        camera.unmount(d)                                             # nothing to release
        src = camera.CameraSource.from_device(d, runner=r)
        self.assertIsInstance(src, WpdSource)
        info = camera.camera_info(d)
        self.assertEqual(info["storages"][0]["name"], "Internal storage")
        self.assertEqual(info["serial"], "R5CT00FAKE")
        with mock.patch.dict(os.environ, {"GADGETRY_CAMERA_BACKEND": "nonsense"}), \
                mock.patch.object(sys, "platform", "win32"):
            self.assertEqual(camera.default_backend(), "wpd")
        with mock.patch.object(sys, "platform", "linux"):
            self.assertEqual(camera.default_backend(), "gvfs")
        with self.assertRaises(BadInput):
            camera.list_cameras(backend="bogus")

    def test_platform_support(self):
        with mock.patch.object(sys, "platform", "win32"), \
                mock.patch.object(camera_win, "powershell_exe", lambda: r"C:\Windows\System32\powershell.exe"):
            ok, msg = camera.platform_support()
        self.assertTrue(ok)
        self.assertIn("Windows Portable Devices", msg)
        with mock.patch.object(sys, "platform", "win32"), mock.patch.object(camera_win, "powershell_exe", lambda: ""):
            self.assertFalse(camera.platform_support()[0])
        ok, msg = camera.platform_support("gvfs")
        self.assertEqual(ok, camera.Gio is not None)


class NoPyGObjectTest(unittest.TestCase):
    def test_imports_without_gi(self):
        code = (
            "import sys; sys.modules['gi'] = None\n"
            f"sys.path.insert(0, {str(PKG.parent)!r})\n"
            "from gadgetry.devices import camera, camera_win, camera_gphoto\n"
            "assert camera.Gio is None and camera.GI_ERROR\n"
            "ok, msg = camera.platform_support('gvfs'); assert not ok and 'PyGObject' in msg, msg\n"
            "d = camera.CameraDevice(uri='gphoto2cli://Canon%20EOS@usb%3A001%2C005/', label='x', kind='camera', "
            "protocol='ptp', backend='gphoto2', port='usb:001,005')\n"
            "assert d.id == 'Canon EOS@usb:001,005', d.id\n"
            "assert d.usb_port == 'usb:001,005'\n"
            "assert camera.explain('Error: -53: Could not claim the USB device') == camera.HELP['busy_app']\n"
            "assert not camera._is_cancel(ValueError('x'))\n"
            "try:\n    camera.list_cameras(backend='gvfs')\nexcept camera.BadInput as e:\n    print('gvfs:', e)\n"
            "print('OK')\n")
        p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60,
                           env={**os.environ, "GADGETRY_CAMERA_BACKEND": ""})
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("OK", p.stdout)
        self.assertIn("PyGObject", p.stdout)


if __name__ == "__main__":
    unittest.main()
