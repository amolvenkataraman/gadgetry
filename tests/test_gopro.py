"""GoPro over Open GoPro HTTP against a fake camera (http.server on 127.0.0.1, random port; never a real network)."""
import datetime as dt
import json
import os
import re
import shutil
import socket
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from harness import FIX, SCRATCH

from gadgetry.devices import gopro
from gadgetry.common import BadInput, Ctx
from gadgetry.undo import UndoLog

# Safety net for every test that imports this module (test_gui, test_cli_devices too): camera traffic may only reach
# the fake server on 127.0.0.1, and discovery never looks at this machine's real network interfaces (a real GoPro
# may be plugged in while the tests run). Anything else is refused before it leaves and recorded in BLOCKED.
BLOCKED: list[str] = []
_real_open = gopro._NOPROXY.open


def _local_only(req, *a, **k):
    url = getattr(req, "full_url", str(req))
    if urllib.parse.urlsplit(url).hostname not in ("127.0.0.1", "localhost"):
        BLOCKED.append(url)
        raise urllib.error.URLError("blocked by the test guard: not the fake camera")
    return _real_open(req, *a, **k)


gopro._NOPROXY.open = _local_only
gopro.interfaces = lambda *a, **k: []

SERIAL = "C3501324645504"


class FakeGoPro:
    """Answers the Open GoPro endpoints gopro.py uses, records every request, and can drop a download mid-way."""

    def __init__(self, model="HERO12 Black", info=True, ranges=True):
        self.model, self.info_ok, self.ranges = model, info, ranges
        self.requests: list[tuple[str, str, dict]] = []
        self.settings = {2: 100, 3: 8, 121: 0, 59: 4, 135: 4}
        self.status = {1: 1, 2: 3, 6: 0, 8: 0, 10: 0, 13: 0, 30: "GP24645504", 33: 0, 34: 999, 35: 180, 38: 12,
                       39: 7, 54: 1000, 69: 0, 70: 87, 82: 1, 85: 0, 113: 0, 115: 1, 116: 1, 117: 60000000}
        self.reject = {}                                  # (setting, option) -> error code (spec: 403Setting)
        self.supported = {}                               # setting -> options listed in a refusal (supported_options)
        self.date_reject_tz = False
        self.media = json.loads((FIX / "gopro_media_list.json").read_text())
        self.files = {"100GOPRO/GX010001.MP4": os.urandom(4000), "100GOPRO/GL010001.LRV": os.urandom(1000),
                      "101GOPRO/GH010005.MP4": os.urandom(300 * 1024)}
        self.drop = {}                                    # path -> bytes to send before dropping (once)
        self.date = None
        self.redirect = None                              # (path, Location): answer that path with a 302

    def __enter__(self):
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                u = urllib.parse.urlsplit(self.path)
                q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
                fake.requests.append(("GET", self.path, dict(self.headers)))
                fake.route(self, u.path, q)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.srv.daemon_threads = True
        threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.addr = f"127.0.0.1:{self.srv.server_address[1]}"
        return self

    def __exit__(self, *exc):
        self.srv.shutdown()
        self.srv.server_close()

    def paths(self):
        return [p for _, p, _ in self.requests]

    def send(self, h, code=200, obj=None):
        body = json.dumps({} if obj is None else obj).encode()
        h.send_response(code)
        h.send_header("Content-Type", "application/json")
        h.send_header("Content-Length", str(len(body)))
        h.end_headers()
        h.wfile.write(body)

    def route(self, h, path, q):
        if self.redirect and path == self.redirect[0]:
            h.send_response(302)
            h.send_header("Location", self.redirect[1])
            h.send_header("Content-Length", "0")
            h.end_headers()
            return
        if path == "/gopro/camera/info":
            if not self.info_ok:
                return self.send(h, 404)
            return self.send(h, 200, {"model_name": self.model, "model_number": "62", "firmware_version":
                                      "H23.01.01.10.00", "serial_number": SERIAL, "ap_ssid": "GP24645504",
                                      "ap_mac_addr": "065747046ceb"})
        if path == "/gopro/camera/state":
            return self.send(h, 200, {"status": {str(k): v for k, v in self.status.items()},
                                      "settings": {str(k): v for k, v in self.settings.items()}})
        if path == "/gopro/media/list":
            return self.send(h, 200, self.media)
        if path in ("/gopro/camera/keep_alive", "/gopro/camera/control/wired_usb",
                    "/gopro/camera/control/set_ui_controller"):
            return self.send(h)
        if path == "/gopro/media/turbo_transfer":
            self.status[113] = int(q["p"])
            return self.send(h)
        if path == "/gopro/camera/setting":
            sid = int(q["setting"])
            if "option" not in q:
                return self.send(h, 200, {"option": self.settings.get(sid)})
            opt = int(q["option"])
            if sid not in self.settings or (sid, opt) in self.reject:
                body = {"error": self.reject.get((sid, opt), 2), "setting_id": sid, "option_id": opt}
                if sid in self.supported:
                    body["supported_options"] = [{"id": o, "display_name": gopro.option_label(sid, o)}
                                                 for o in self.supported[sid]]
                return self.send(h, 403, body)
            self.settings[sid] = opt
            return self.send(h)
        if path == "/gopro/camera/set_date_time":
            if self.date_reject_tz and "tzone" in q:
                return self.send(h, 400)
            self.date = q
            return self.send(h)
        if path == "/gopro/media/delete/file":
            if self.files.pop(q["path"], None) is None:
                return self.send(h, 400)
            return self.send(h)
        m = re.match(r"^/videos/DCIM/([^/]+)/([^/]+)$", path)
        if m:
            key = f"{m[1]}/{m[2]}"
            data = self.files.get(key)
            if data is None:
                return self.send(h, 404)
            start = 0
            rng = re.match(r"bytes=(\d+)-$", h.headers.get("Range", ""))
            if rng and self.ranges:
                start = int(rng[1])
                h.send_response(206)
                h.send_header("Content-Range", f"bytes {start}-{len(data) - 1}/{len(data)}")
            else:
                h.send_response(200)
            h.send_header("Content-Length", str(len(data) - start))
            h.end_headers()
            cut = self.drop.pop(key, None)
            if cut is not None:
                h.wfile.write(data[start:start + cut])
                h.wfile.flush()
                h.connection.shutdown(socket.SHUT_RDWR)
                h.close_connection = True
                return
            h.wfile.write(data[start:])
            return
        self.send(h, 404)


class GoProCase(unittest.TestCase):
    def setUp(self):
        Path(SCRATCH).mkdir(parents=True, exist_ok=True)
        self.tmp = Path(tempfile.mkdtemp(prefix="pk-gopro-", dir=SCRATCH))
        self.old_home = os.environ.get("GADGETRY_HOME")
        os.environ["GADGETRY_HOME"] = str(self.tmp / "home")
        self.lines = []

    def tearDown(self):
        self.assertEqual(BLOCKED, [], "a test tried to reach something other than the fake camera")
        if self.old_home is None:
            os.environ.pop("GADGETRY_HOME", None)
        else:
            os.environ["GADGETRY_HOME"] = self.old_home
        shutil.rmtree(self.tmp, ignore_errors=True)

    def cam(self, fake, dry=False, **kw):
        return gopro.GoPro(fake.addr, Ctx(log=self.lines.append, dry_run=dry), timeout=3, **kw)

    def read_only(self, fake):
        """Every request a dry run made is a GET of a read-only endpoint (setting queries have no option)."""
        for method, p, _ in fake.requests:
            self.assertEqual(method, "GET")
            ok = p.startswith(gopro.READ_ONLY) or re.match(r"^/gopro/camera/setting\?setting=\d+$", p)
            self.assertTrue(ok, f"dry run sent a mutating request: {p}")


class InfoStateTest(GoProCase):
    def test_info_and_state(self):
        with FakeGoPro() as f:
            c = self.cam(f)
            inf = c.info()
            self.assertEqual((inf["model"], inf["serial"], inf["firmware"]), ("HERO12 Black", SERIAL, "H23.01.01.10.00"))
            st = c.state()
            self.assertEqual(st["battery_pct"], 87)
            self.assertEqual(st["battery_bars"], 3)
            self.assertFalse(st["charging"])
            self.assertEqual(st["sd_status"], "OK")
            self.assertEqual(st["sd_free_bytes"], 1000 * 1024)
            self.assertEqual(st["video_remaining_min"], 180)
            self.assertFalse(st["recording"] or st["busy"])
            self.assertTrue(st["usb_controlled"])
            self.assertEqual(st["model"], "HERO12 Black")
            self.assertEqual(c.label(), "GoPro HERO12 Black")
            self.assertEqual(c.key(), "gopro-" + SERIAL)
            self.assertTrue(c.keep_alive())
            self.assertFalse(c.keep_alive_due())
            self.assertEqual(c.setting(2), 100)
            f.status.update({2: 4, 10: 1, 13: 42, 33: 2})
            st = c.state()
            self.assertTrue(st["charging"] and st["recording"])
            self.assertIsNone(st["battery_bars"])
            self.assertEqual((st["recording_s"], st["sd_status"], st["sd_ok"]), (42, "no SD card", False))

    def test_older_camera_without_info_endpoint(self):
        with FakeGoPro(info=False) as f:
            c = self.cam(f)
            self.assertEqual(c.info()["model"], "")
            self.assertEqual(c.key(), "gopro-GP24645504")       # AP SSID from status 30
            self.assertEqual(c.label(), "GoPro")

    def test_unreachable_camera_is_plain_error(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()                                              # nothing listens there now
        c = gopro.GoPro(f"127.0.0.1:{port}", timeout=1, retries=1)
        with self.assertRaises(gopro.GoProError) as e:
            c.raw_state()
        self.assertIn("no answer from the camera", str(e.exception))
        self.assertIsInstance(e.exception, BadInput)

    def test_redirect_is_not_followed(self):
        with FakeGoPro() as fake:                                   # camera traffic never leaves the picked address
            fake.redirect = ("/gopro/camera/state", "http://10.5.5.9:8080/gopro/camera/state")
            with self.assertRaises(gopro.GoProError) as e:
                self.cam(fake).raw_state()
            self.assertEqual(e.exception.status, 302)
            self.assertEqual(fake.paths(), ["/gopro/camera/state"])

    def test_address_validation(self):
        self.assertEqual(gopro.base_url("172.25.104.51"), "http://172.25.104.51:8080")
        self.assertEqual(gopro.base_url("http://10.5.5.9:8080/"), "http://10.5.5.9:8080")
        for bad in ("", "ftp://x", "http://h/x/y", "h:abc", "h:99999"):     # bad ports: BadInput, not ValueError
            with self.assertRaises(BadInput):
                gopro.base_url(bad)
        self.assertEqual(gopro.GoPro("10.5.5.9").via, "wifi")
        self.assertEqual(gopro.GoPro("172.25.104.51").via, "usb")


class MediaListTest(GoProCase):
    def test_grouping_chapters_bursts_raw(self):
        items = gopro.parse_media_list(json.loads((FIX / "gopro_media_list.json").read_text()))
        by = {i.id: i for i in items}
        self.assertNotIn("101GOPRO/../evil.MP4", by)
        ch1, ch2 = by["100GOPRO/GX010001.MP4"], by["100GOPRO/GX020001.MP4"]
        self.assertEqual(ch1.group, ch2.group)
        self.assertEqual(ch1.group, "100GOPRO/GX0001")
        self.assertEqual((ch1.extra["chapter"], ch2.extra["chapter"]), (1, 2))
        self.assertNotEqual(by["100GOPRO/GX010002.MP4"].group, ch1.group)
        self.assertEqual((ch1.size, ch1.mtime, ch1.kind, ch1.folder), (4000, 1696600109.0, "video", "DCIM/100GOPRO"))
        burst = sorted(i.name for i in items if i.group == "100GOPRO/G0010008.JPG")
        self.assertEqual(burst, ["G0010008.JPG", "G0010009.JPG", "G0010011.JPG", "G0010012.JPG"])
        self.assertEqual(by["100GOPRO/G0010009.JPG"].size, -1)
        gpr = by["100GOPRO/GOPR0003.GPR"]
        self.assertEqual((gpr.kind, gpr.group), ("raw", by["100GOPRO/GOPR0003.JPG"].group))
        self.assertFalse(any(i.kind == "sidecar" for i in items))

    def test_proxies_optional(self):
        items = gopro.parse_media_list(json.loads((FIX / "gopro_media_list.json").read_text()), include_proxies=True)
        by = {i.id: i for i in items}
        lrv, thm = by["100GOPRO/GL010001.LRV"], by["100GOPRO/GX010001.THM"]
        self.assertEqual((lrv.size, lrv.kind, lrv.group), (1000, "sidecar", "100GOPRO/GX0001"))
        self.assertEqual((thm.size, thm.group), (-1, "100GOPRO/GX0001"))
        self.assertEqual(by["100GOPRO/GL020001.LRV"].group, "100GOPRO/GX0001")
        self.assertNotIn("100GOPRO/GL010002.LRV", by)              # ls == -1: no LRV
        self.assertIn("100GOPRO/GX010002.THM", by)
        self.assertNotIn("100GOPRO/GOPR0003.THM", by)              # photos have no proxies

    def test_source_lists_from_camera(self):
        with FakeGoPro() as f:
            src = gopro.GoProSource(self.cam(f))
            self.assertIsInstance(src, gopro.sources.MediaSource)
            self.assertEqual((src.kind, src.id, src.label), ("gopro", "gopro-" + SERIAL, "GoPro HERO12 Black"))
            self.assertEqual(len(list(src.list_media())), 10)


class DownloadTest(GoProCase):
    def test_progress_and_resume_after_drop(self):
        with FakeGoPro() as f:
            f.drop["101GOPRO/GH010005.MP4"] = 100 * 1024
            src = gopro.GoProSource(self.cam(f))
            item = next(i for i in src.list_media() if i.name == "GH010005.MP4")
            dest = self.tmp / "GH010005.MP4"
            prog = []
            src.fetch(item, dest, prog.append)
            self.assertEqual(dest.read_bytes(), f.files["101GOPRO/GH010005.MP4"])
            self.assertFalse(dest.with_name(dest.name + ".part").exists())
            self.assertEqual(prog[-1], 300 * 1024)
            self.assertEqual(prog, sorted(prog))
            gets = [(p, hd) for _, p, hd in f.requests if p.startswith("/videos/")]
            self.assertEqual(len(gets), 2)
            self.assertNotIn("Range", gets[0][1])
            self.assertEqual(gets[1][1].get("Range"), f"bytes={100 * 1024}-")
            self.assertFalse(any("delete" in p for p in f.paths()))

    def test_restart_when_range_unsupported(self):
        with FakeGoPro(ranges=False) as f:
            f.drop["101GOPRO/GH010005.MP4"] = 50 * 1024
            c = self.cam(f)
            dest = self.tmp / "x.MP4"
            n = c.download("101GOPRO", "GH010005.MP4", dest, size=300 * 1024)
            self.assertEqual(n, 300 * 1024)
            self.assertEqual(dest.read_bytes(), f.files["101GOPRO/GH010005.MP4"])

    def test_cancel_keeps_partial_for_resume(self):
        with FakeGoPro() as f:
            c = self.cam(f)
            dest = self.tmp / "c.MP4"
            c.ctx.cancel_event.set()
            with self.assertRaises(gopro.GoProError):
                c.download("101GOPRO", "GH010005.MP4", dest, chunk=1024)
            self.assertFalse(dest.exists())
            c.ctx.cancel_event.clear()
            c.download("101GOPRO", "GH010005.MP4", dest, chunk=64 * 1024)
            self.assertEqual(dest.read_bytes(), f.files["101GOPRO/GH010005.MP4"])

    def test_source_cancel_from_progress_leaves_nothing(self):
        class Stop(Exception):
            pass

        def prog(n):
            raise Stop()
        with FakeGoPro() as f:
            src = gopro.GoProSource(self.cam(f))
            item = next(i for i in src.list_media() if i.name == "GH010005.MP4")
            with self.assertRaises(Stop):
                src.fetch(item, self.tmp / "s.MP4", prog)
            self.assertEqual(list(self.tmp.glob("s.MP4*")), [])

    def test_missing_and_bad_paths(self):
        with FakeGoPro() as f:
            src = gopro.GoProSource(self.cam(f), include_proxies=True)
            thm = next(i for i in src.list_media() if i.name == "GX010001.THM")
            with self.assertRaises(gopro.GoProError) as e:
                src.fetch(thm, self.tmp / "t.THM")
            self.assertIn("isn't on the camera", str(e.exception))
            with self.assertRaises(BadInput):
                src.cam.download("..", "x.MP4", self.tmp / "y")


class DeleteTest(GoProCase):
    def test_delete_only_when_asked(self):
        with FakeGoPro() as f:
            src = gopro.GoProSource(self.cam(f, dry=True), include_proxies=True)
            items = {i.name: i for i in src.list_media()}
            src.fetch(items["GX010001.MP4"], self.tmp / "a.MP4")
            src.delete(items["GX010001.MP4"])                     # dry run: logged, not sent
            self.assertFalse(any("delete" in p for p in f.paths()))
            self.read_only(f)
            self.assertTrue(any("[dry-run]" in m and "delete/file" in m for m in self.lines))
            src.ctx = Ctx(log=self.lines.append)
            self.assertTrue(src.can_delete())
            src.delete(items["GL010001.LRV"])                     # proxy: nothing sent
            self.assertFalse(any("delete" in p for p in f.paths()))
            src.delete(items["GX010001.MP4"])
            self.assertEqual([p for p in f.paths() if "delete" in p],
                             ["/gopro/media/delete/file?path=100GOPRO/GX010001.MP4"])
            self.assertNotIn("100GOPRO/GX010001.MP4", f.files)
            rec = UndoLog(src.id).entries()[0]
            self.assertEqual((rec["action"], rec["target"], rec["reversible"]),
                             ("gopro-delete", "100GOPRO/GX010001.MP4", False))
            with self.assertRaises(gopro.GoProError):              # already gone: 400 -> plain error
                src.delete(items["GX010001.MP4"])


class SettingsTest(GoProCase):
    def test_snapshot_diff_push_undo(self):
        with FakeGoPro() as f:
            c = self.cam(f)
            snap_path = gopro.save_snapshot(c, "before")
            snap = gopro.load_profile(str(snap_path))
            self.assertEqual(snap["settings"]["2"], 100)
            self.assertEqual(snap["meta"]["model"], "HERO12 Black")
            self.assertEqual(gopro.list_profiles()[0]["keys"], 5)
            rows = gopro.diff(c.settings(), gopro.preset_changes("4k60-wide"), "HERO12 Black")
            self.assertEqual([(r["setting"], r["status"]) for r in rows], [(2, "change"), (3, "change"), (121, "same")])
            self.assertEqual((rows[0]["current_label"], rows[0]["value_label"]), ("5.3K", "4K"))
            res = gopro.apply(c, c.ctx, gopro.preset_changes("4k60-wide"), label="4k60")
            self.assertEqual((res["done"], res["failed"], res["skipped"]), ([2, 3], [], []))
            sets = [p for p in f.paths() if "option=" in p]
            self.assertEqual(sets, ["/gopro/camera/setting?setting=2&option=1", "/gopro/camera/setting?setting=3&option=5"])
            self.assertIn("/gopro/camera/control/set_ui_controller?p=2", f.paths())
            self.assertEqual(f.paths()[-1], "/gopro/camera/control/set_ui_controller?p=0")
            self.assertEqual((f.settings[2], f.settings[3]), (1, 5))
            recs = UndoLog(c.key()).entries()
            self.assertEqual(len(recs), 2)
            r2 = next(r for r in recs if r["target"] == "setting/2")
            self.assertEqual(r2["undo"], [{"op": "http", "path": "/gopro/camera/setting?setting=2&option=100"}])
            self.assertEqual(r2["did"], [{"op": "http", "path": "/gopro/camera/setting?setting=2&option=1"}])
            self.assertEqual(r2["batch"], res["batch"])
            self.assertIn("5.3K -> 4K", r2["detail"])
            out = gopro.undo(c, c.ctx, [r["id"] for r in recs])
            self.assertEqual(out, {"undone": 2, "failed": 0, "skipped": 0})
            self.assertEqual((f.settings[2], f.settings[3]), (100, 8))
            self.assertEqual(gopro.undo(c, c.ctx, [recs[0]["id"]])["skipped"], 1)
            res = gopro.apply(c, c.ctx, snap)                      # a snapshot is a valid target: nothing to do
            self.assertEqual(res["done"], [])

    def test_unsupported_settings_skipped_and_reported(self):
        with FakeGoPro() as f:
            del f.settings[59]
            c = self.cam(f)
            rows = gopro.diff(c.settings(), gopro.preset_changes("no-auto-off"), "HERO12 Black")
            self.assertEqual(rows[0]["status"], "unsupported")
            res = gopro.apply(c, c.ctx, gopro.preset_changes("no-auto-off"))
            self.assertEqual((res["done"], res["skipped"][0]["setting"]), ([], 59))
            f.reject[(2, 1)] = 4                                  # option doesn't exist on this model -> skipped
            f.reject[(3, 5)] = 3                                  # not available with current settings -> failed
            res = gopro.apply(c, c.ctx, gopro.preset_changes("4k60-wide"))
            self.assertEqual(res["skipped"][0]["setting"], 2)
            self.assertEqual(res["failed"], [3])
            self.assertIn("current settings", res["errors"][3])
            recs = UndoLog(c.key()).entries()
            self.assertEqual([(r["target"], r["ok"], r["reversible"]) for r in recs], [("setting/3", False, False)])

    def test_preset_model_check(self):
        rows = gopro.diff({2: 1, 3: 8}, gopro.preset_changes("5k3-30"), "HERO9 Black")
        self.assertEqual({r["status"] for r in rows if r["setting"] == 2}, {"unsupported"})
        rows = gopro.diff({2: 1, 3: 5}, gopro.preset_changes("5k3-30"), "")   # model unknown: let the camera decide
        self.assertEqual([r["status"] for r in rows], ["change", "change"])
        with self.assertRaises(BadInput):
            gopro.preset_changes("nope")
        for p in gopro.PRESETS:
            self.assertTrue(p["models"] and p["changes"])
            for ch in p["changes"]:
                self.assertIn(ch["setting"], gopro.NAMES)

    def test_refuses_while_recording(self):
        with FakeGoPro() as f:
            f.status[10] = 1
            c = self.cam(f)
            with self.assertRaises(BadInput):
                gopro.apply(c, c.ctx, gopro.preset_changes("4k60-wide"))

    def test_tampered_undo_record_refused(self):
        with FakeGoPro() as f:
            c = self.cam(f)
            evil = [{"op": "http", "path": "/gopro/media/delete/file?path=100GOPRO/GX010001.MP4"}]
            rid = UndoLog(c.key()).add("gopro-setting", "setting/2", [], evil)
            self.assertEqual(gopro.undo(c, c.ctx, [rid])["skipped"], 1)
            self.assertFalse(any("delete" in p for p in f.paths()))


class ManualSettingsTest(GoProCase):
    def test_options_follow_the_model(self):
        h12 = gopro.options_for(2, "HERO12 Black")
        self.assertIn(107, h12)                                   # 5.3K 8:7 V2: HERO12/13 only (Setting_2 metadata)
        self.assertNotIn(25, h12)                                 # 5K 4:3: HERO10 only
        h10 = gopro.options_for(2, "GoPro HERO10 Black")
        self.assertIn(25, h10)
        self.assertNotIn(107, h10)
        self.assertEqual(gopro.options_for(135, "HERO10 Black"), [0, 2, 3, 100])
        self.assertEqual(gopro.options_for(83, "HERO12 Black"), [])   # no GPS on the HERO12
        self.assertEqual(gopro.options_for(175, "HERO10 Black"), [])  # Easy/Pro controls: HERO11+
        self.assertEqual(gopro.options_for(2, ""), list(gopro.MODEL_OPTIONS[2]))   # unknown model: everything
        self.assertFalse(gopro.model_known(""))
        self.assertTrue(gopro.model_known("HERO13 Black"))
        self.assertEqual(gopro.models_for(183, 2), ["Mission 1", "Mission 1 Pro", "MAX 2", "HERO13 Black",
                                                    "HERO12 Black"])

    def test_tables_are_consistent(self):
        manual = [sid for _, sids in gopro.MANUAL for sid in sids]
        self.assertEqual(sorted(manual), sorted(gopro.MODEL_OPTIONS))
        self.assertEqual(sorted(gopro.APPLY_ORDER + [175]), sorted(manual))
        for sid, table in gopro.MODEL_OPTIONS.items():
            self.assertIn(sid, gopro.NAMES)
            for opt, models in table.items():
                self.assertIn(opt, gopro.OPTIONS[sid], (sid, opt))    # every option has a label
                self.assertTrue(models.split(), (sid, opt))
        for p in gopro.PRESETS:                                   # presets only use options their models document
            for ch in p["changes"]:
                for m in p["models"]:
                    self.assertIn(m, gopro.models_for(ch["setting"], ch["option"]), (p["id"], ch, m))

    def test_manual_settings_rows(self):
        rows = gopro.manual_settings({"2": 100, "3": 8, "121": 0, "135": 4, "83": 1, "59": 4, "999": 1},
                                     "HERO12 Black")
        self.assertEqual([(r["group"], r["setting"]) for r in rows],
                         [("Video", 2), ("Video", 3), ("Video", 121), ("Video", 135), ("Camera", 59)])
        self.assertEqual((rows[0]["current_label"], rows[3]["name"]), ("5.3K", "HyperSmooth"))
        fps = [lab for _, lab in rows[1]["options"]]
        self.assertEqual(fps[:3], ["240", "200", "120"])          # fastest first
        rows = gopro.manual_settings({"135": 4}, "HERO10 Black")  # current option undocumented: still listed
        self.assertEqual([o for o, _ in rows[0]["options"]], [0, 2, 3, 100, 4])

    def test_manual_changes_order(self):
        ch = gopro.manual_changes({121: 4, 59: 0, 3: 5, 2: 1, 175: 1})
        self.assertEqual([c["setting"] for c in ch], [175, 2, 3, 121, 59])     # Pro first: it unlocks settings
        self.assertEqual([c["setting"] for c in gopro.manual_changes({175: 0, 3: 5})], [3, 175])  # Easy last
        self.assertIn("HERO12 Black", ch[1]["models"])

    def test_manual_apply_order_undo_and_refusal(self):
        with FakeGoPro() as f:
            f.reject[(135, 1)] = 3
            f.supported[135] = [0, 4]
            c = self.cam(f)
            tgt = gopro.manual_changes({135: 1, 121: 4, 3: 5, 2: 1})
            res = gopro.apply(c, c.ctx, tgt, only=[2, 3, 121, 135], label="manual")
            self.assertEqual([p for p in f.paths() if "option=" in p],
                             [f"/gopro/camera/setting?setting={s}&option={o}" for s, o in ((2, 1), (3, 5), (121, 4),
                                                                                           (135, 1))])
            self.assertEqual((res["done"], res["failed"]), ([2, 3, 121], [135]))
            self.assertIn("accepts now: Off, Auto Boost", res["errors"][135])
            recs = UndoLog(c.key()).entries()
            ok = [r for r in recs if r["ok"]]
            self.assertEqual(sorted(r["target"] for r in ok), ["setting/121", "setting/2", "setting/3"])
            gopro.undo(c, c.ctx, [r["id"] for r in ok])
            self.assertEqual((f.settings[2], f.settings[3], f.settings[121]), (100, 8, 0))


class DryRunTest(GoProCase):
    def test_dry_run_sends_nothing_mutating(self):
        with FakeGoPro() as f:
            c = self.cam(f, dry=True)
            res = gopro.apply(c, c.ctx, gopro.preset_changes("4k60-wide"))
            self.assertEqual(res["done"], [2, 3])
            self.assertEqual(c.set_datetime()["sent"], False)
            c.enable_wired_control()
            with c.turbo(force=True):
                pass
            src = gopro.GoProSource(c)
            src.delete(next(i for i in src.list_media() if i.name == "GX010001.MP4"))
            self.read_only(f)
            live = gopro.apply(self.cam(f), Ctx(log=lambda m: None), gopro.preset_changes("no-auto-off"))
            f.requests.clear()
            gopro.undo(c, c.ctx, [UndoLog(c.key()).entries()[0]["id"]])     # dry undo of the live push
            gopro.save_snapshot(c)
            gopro.apply(c, c.ctx, gopro.preset_changes("1080p120"))
            self.read_only(f)
            self.assertEqual(live["done"], [59])
            self.assertEqual((f.settings[2], f.settings[59]), (100, 0))
            self.assertIsNone(f.date)
            self.assertEqual(len(UndoLog(c.key()).entries()), 1)      # only the live push was logged


class ClockTurboTest(GoProCase):
    def test_set_datetime(self):
        with FakeGoPro() as f:
            c = self.cam(f)
            tz = dt.timezone(dt.timedelta(hours=5, minutes=30))
            out = c.set_datetime(dt.datetime(2026, 12, 5, 21, 7, 3), tz)
            self.assertTrue(out["sent"])
            self.assertEqual(f.date, {"date": "2026_12_05", "time": "21_07_03", "tzone": "330", "dst": "0"})
            rec = UndoLog(c.key()).entries()[0]
            self.assertEqual((rec["action"], rec["reversible"]), ("gopro-datetime", False))
            f.date_reject_tz = True                                 # e.g. HERO9/10 without the tz parameters
            c.set_datetime(dt.datetime(2026, 1, 2, 3, 4, 5, tzinfo=dt.timezone.utc))
            self.assertEqual(f.date, {"date": "2026_01_02", "time": "03_04_05"})

    def test_turbo_restored(self):
        with FakeGoPro() as f:
            c = self.cam(f)
            with c.turbo():                                         # USB (127.0.0.1 counts as "other"): untouched
                pass
            self.assertFalse(any("turbo" in p for p in f.paths()))
            with gopro.GoProSource(c).session(turbo=True):
                self.assertEqual(f.status[113], 1)
            self.assertEqual(f.status[113], 0)
            self.assertEqual([p for p in f.paths() if "turbo" in p],
                             ["/gopro/media/turbo_transfer?p=1", "/gopro/media/turbo_transfer?p=0"])
            f.requests.clear()
            f.status[113] = 1                                       # already on (someone else's): left on
            with c.turbo(force=True):
                pass
            self.assertFalse(any("turbo_transfer" in p for p in f.paths()))
            c.enable_wired_control()
            self.assertIn("/gopro/camera/control/wired_usb?p=1", f.paths())


class DiscoveryTest(GoProCase):
    def test_parse_and_candidates(self):
        ifs = gopro.parse_ip_json((FIX / "gopro_ip_addr.json").read_text())
        self.assertEqual([i["ifname"] for i in ifs][:3], ["lo", "wlp2s0", "enxd6a1b2c3d4e5"])
        self.assertEqual(ifs[1]["addrs"], [("192.168.1.20", 24)])
        cands = gopro.candidates(ifs)
        self.assertEqual([(c["address"], c["via"], c["ifname"]) for c in cands],
                         [("172.25.157.51", "usb", "enxd6a1b2c3d4e5"), ("10.5.5.9", "wifi", "wlx00c0ca000001")])
        self.assertEqual(gopro.ip_from_serial("C0000123456789"), "172.27.189.51")   # the spec's own example
        self.assertEqual(gopro.ip_from_serial(SERIAL), "172.25.104.51")
        self.assertEqual(gopro.camera_ip_for_host("172.25.157.54"), "172.25.157.51")
        self.assertIsNone(gopro.camera_ip_for_host("172.17.0.1"))
        self.assertEqual(gopro.parse_ip_json("not json"), [])
        with self.assertRaises(BadInput):
            gopro.ip_from_serial("C12")

    def test_discover_without_network(self):
        ifs = gopro.parse_ip_json((FIX / "gopro_ip_addr.json").read_text())
        ifs[3]["driver"] = "cdc_ncm"                               # USB network device, no address yet
        probed = []

        def fake_probe(addr, timeout):
            probed.append(addr)
            return {"address": addr, "ok": False, "error": "no answer"}
        out = gopro.discover(ifaces=ifs, probe_fn=fake_probe)
        self.assertEqual(probed, ["172.25.157.51", "10.5.5.9"])
        self.assertTrue(any("no address" in h and "enx0242ac110002" in h for h in out["hints"]))
        self.assertTrue(any("GoPro Connect" in h for h in out["hints"]))
        with FakeGoPro() as f:                                     # a manual address, really probed (localhost)
            out = gopro.discover(manual=[f.addr], ifaces=[])
            cam = out["cameras"][0]
            self.assertEqual((cam["ok"], cam["via"], cam["serial"], cam["model"]), (True, "manual", SERIAL, "HERO12 Black"))
            self.assertEqual(out["hints"], [])


if __name__ == "__main__":
    unittest.main()
