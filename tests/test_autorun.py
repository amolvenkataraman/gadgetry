"""Automations (autorun.py, indicator.py, tray.py): rules, safety, the runner, status sinks, the watcher, the daemon
lock, the CLI. Fakes only: no real adb, D-Bus, UDisks, gvfs, network or display; temp GADGETRY_HOME and config."""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

from harness import PKG, SCRATCH

import test_gopro  # noqa: F401  (its guard: GoPro HTTP only to 127.0.0.1, no real interfaces)
from gadgetry.automation import automations, autorun, indicator, tray
from gadgetry.automation.autorun import Device, RuleError, Runner, RunLog
from gadgetry.common import BadInput, Ctx
from gadgetry.sources import MediaItem

TOOLS = str(PKG.parent)


def wait_for(cond, timeout=10.0, step=0.02):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(step)
    return cond()


class Env(unittest.TestCase):
    """Each test gets its own GADGETRY_HOME and XDG_CONFIG_HOME (automations.json lives in the config dir)."""

    def setUp(self):
        Path(SCRATCH).mkdir(parents=True, exist_ok=True)
        self.dir = Path(tempfile.mkdtemp(prefix="gk-auto-", dir=SCRATCH))
        self.old = {k: os.environ.get(k) for k in ("GADGETRY_HOME", "XDG_CONFIG_HOME", "PHONE_BACKUP_DEST")}
        os.environ["GADGETRY_HOME"] = str(self.dir / "home")
        os.environ["XDG_CONFIG_HOME"] = str(self.dir / "cfg")
        os.environ["PHONE_BACKUP_DEST"] = str(self.dir / "backups")
        self.runlog = RunLog(self.dir / "runs.jsonl")

    def tearDown(self):
        for k, v in self.old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.dir, ignore_errors=True)

    def runner(self, rules, ops=None, **kw):
        kw.setdefault("settle_s", 0)
        kw.setdefault("poll_s", 0.05)
        kw.setdefault("paused", False)
        self.lines = []
        return Runner(indicator.Status(), ops=ops or FakeOps(), runlog=self.runlog, rules=rules,
                      log=self.lines.append, **kw)


def card(ident="AAAA-1111", serial="SER1", label="CARD", mounts=("/media/x/CARD",)):
    return {"drive": "/org/freedesktop/UDisks2/drives/X_" + serial, "serial": serial, "device": "/dev/sdz",
            "label": "Generic SD card", "media_available": True,
            "volumes": [{"uuid": ident, "label": label, "mounts": list(mounts), "mountable": True,
                         "device": "/dev/sdz1", "block": "/org/freedesktop/UDisks2/block_devices/sdz1"}]}


def card_dev(ident="AAAA-1111", **kw):
    return autorun.device_from_card(card(ident, **kw))


def phone(serial="R5CT00FAKE", state="device", conns=("adb",)):
    return Device("phone", serial, "SM S908U", tuple(conns), state)


class FakeOps(autorun.Ops):
    """Records what would have touched a device. Readiness is the real logic, with the lock check faked."""

    def __init__(self):
        self.calls = []
        self.locked = False
        self.fail = {}                                  # method -> exception to raise
        self.slow = {}                                  # method -> seconds to sleep (cancel-aware)
        self.source = None

    def _do(self, name, dev, ctx, extra=None):
        self.calls.append((name, dev.key, ctx.dry_run, extra))
        if name in self.slow:
            end = time.monotonic() + self.slow[name]
            while time.monotonic() < end and not ctx.cancelled():
                time.sleep(0.02)
        if name in self.fail:
            raise self.fail[name]
        return {}

    def phone_locked(self, dev):
        return self.locked

    def mtp_ready(self, dev):
        return True

    def import_source(self, dev, ctx, task):
        self.calls.append(("import_source", dev.key, ctx.dry_run, task.get("dest")))
        return self.source

    def phone_backup(self, dev, ctx, task):
        return self._do("backup", dev, ctx, task.get("only"))

    def set_clock(self, dev, ctx):
        return self._do("set_clock", dev, ctx)

    def gopro_preset(self, dev, ctx, task):
        return self._do("gopro_preset", dev, ctx, task.get("preset"))

    def screenshot(self, dev, ctx):
        self._do("screenshot", dev, ctx)
        return "" if ctx.dry_run else "/x/shot.png"

    def apk_backup(self, dev, ctx, task):
        return self._do("apk_backup", dev, ctx)

    def eject(self, dev, ctx):
        return self._do("eject", dev, ctx)

    def names(self):
        return [c[0] for c in self.calls]


class FakeSource:
    """A MediaSource without a local path: the import engine checks each copy's size. `bad` names come back short,
    so their copy fails verification."""
    kind = "storage"

    def __init__(self, files: dict, bad=()):
        self.id, self.label = "fake-card", "Fake card"
        self.files = dict(files)
        self.bad = set(bad)
        self.deleted = []

    def list_media(self):
        return [MediaItem(id=f"DCIM/100TEST/{n}", name=n, size=len(b), mtime=1700000000.0, folder="DCIM/100TEST")
                for n, b in self.files.items()]

    def fetch(self, item, dest, progress=None):
        data = self.files[item.name]
        dest.write_bytes(data[:-1] if item.name in self.bad else data)

    def can_delete(self):
        return True

    def delete(self, item):
        self.deleted.append(item.name)


def rule(kind="card", ident="*", tasks=({"do": "eject"},), conn="any", **kw):
    return autorun.new_rule(kind, ident, [dict(t) for t in tasks], connection=conn, **kw)


# ---- rules: matching, validation, safety -------------------------------------------------------------------------
class MatchTest(Env):
    def test_precedence_and_wildcards(self):
        wild = rule(name="any card")
        mine = rule(ident="AAAA-1111", name="my card")
        other = rule(ident="BBBB-2222", name="other card")
        off = rule(ident="CCCC-3333", name="off", enabled=False)
        rules = [wild, other, mine, off]
        self.assertIs(autorun.match_rule(rules, card_dev("AAAA-1111")), mine)       # per-device beats a wildcard
        self.assertIs(autorun.match_rule(rules, card_dev("DDDD-4444")), wild)
        self.assertIs(autorun.match_rule(rules, card_dev("CCCC-3333")), wild)       # disabled rule skipped
        second = rule(ident="AAAA-1111", name="second")
        self.assertIs(autorun.match_rule([wild, mine, second], card_dev("AAAA-1111")), mine)   # first one wins
        self.assertIsNone(autorun.match_rule([mine], card_dev("ZZZZ")))
        self.assertIsNone(autorun.match_rule([rule(kind="phone")], card_dev()))
        # a card reader's drive serial works as an alias of the card
        self.assertIs(autorun.match_rule([rule(ident="SER1")], card_dev("AAAA-1111", serial="SER1")).get("match")["id"],
                      "SER1")

    def test_connections(self):
        adb_rule = rule("phone", "R5CT00FAKE", [{"do": "screenshot"}], conn="adb", name="adb")
        mtp_rule = rule("phone", "R5CT00FAKE", [{"do": "import", "dest": "/x"}], conn="mtp", name="mtp")
        rules = [adb_rule, mtp_rule]
        self.assertIs(autorun.match_rule(rules, phone()), adb_rule)
        self.assertIs(autorun.match_rule(rules, phone(conns=("mtp",))), mtp_rule)
        self.assertIs(autorun.match_rule(rules, phone(conns=("adb", "mtp"))), adb_rule)
        g_usb = rule("gopro", "*", [{"do": "set_clock"}], conn="usb")
        g = autorun.device_from_gopro({"address": "10.5.5.9", "serial": "C35", "via": "wifi", "model": "HERO12 Black"})
        self.assertEqual((g.connections, g.label), (("wifi",), "GoPro HERO12 Black"))
        self.assertIsNone(autorun.match_rule([g_usb], g))
        self.assertIsNotNone(autorun.match_rule([rule("gopro", "*", [{"do": "set_clock"}], conn="wifi")], g))

    def test_merge_devices(self):
        """A phone on adb and in MTP at once is one device with both connections; cameras keep their kind."""
        class Cam:
            def __init__(self, kind, serial, ident, protocol="mtp", label="X"):
                self.kind, self.serial, self.id, self.protocol, self.label = kind, serial, ident, protocol, label
        devs = autorun.merge_devices(
            adb=[{"serial": "R5CT00FAKE", "state": "device", "model": "SM_S908U"}],
            cameras=[Cam("phone", "R5CT00FAKE", "x"), Cam("camera", "S1", "054c:0e78:S1", "ptp", "Sony"),
                     Cam("gopro", "C3501", "2672:0059:C3501")],
            cards=[card(), dict(card("EEEE"), media_available=False)])
        by = {d.key: d for d in devs}
        self.assertEqual(set(by), {"phone:R5CT00FAKE", "camera:054c:0e78:S1", "gopro:C3501", "card:AAAA-1111"})
        self.assertEqual(by["phone:R5CT00FAKE"].connections, ("adb", "mtp"))
        self.assertEqual(by["phone:R5CT00FAKE"].label, "SM S908U")
        self.assertEqual(by["camera:054c:0e78:S1"].connections, ("usb",))
        self.assertEqual(by["gopro:C3501"].connections, ("mtp",))

    def test_parse_task_and_device(self):
        t = autorun.parse_task("import:dest=~/Pictures/Imports,kinds=photo,video,verify=true")
        self.assertEqual(t, {"do": "import", "dest": "~/Pictures/Imports", "kinds": ["photo", "video"], "verify": True})
        self.assertEqual(autorun.parse_task("backup:only=messages,calls,contacts")["only"],
                         ["messages", "calls", "contacts"])
        self.assertEqual(autorun.parse_task('{"do": "eject"}'), {"do": "eject"})
        self.assertEqual(autorun.parse_task("gopro_preset:preset=4k60"), {"do": "gopro_preset", "preset": "4k60"})
        d = autorun.parse_device("phone:ABC:mtp")
        self.assertEqual((d.kind, d.id, d.connections, d.fake), ("phone", "ABC", ("mtp",), True))
        with self.assertRaises(BadInput):
            autorun.parse_device("toaster:1")


class SafetyTest(Env):
    def test_allow_list_refusal(self):
        for bad in ("format", "restore", "debloat", "uninstall", "settings", "reboot", "wipe", "factory_reset"):
            r = rule(tasks=[{"do": "import", "dest": "/x"}, {"do": bad}])
            errs = autorun.validate_rule(r)
            self.assertTrue(any("never allowed" in e and bad in e for e in errs), (bad, errs))
            with self.assertRaises(RuleError):
                autorun.add_rule(r)
        errs = autorun.validate_rule(rule(tasks=[{"do": "make_coffee"}]))
        self.assertIn("unknown task", errs[0])
        self.assertTrue(autorun.validate_rule(rule("card", "*", [{"do": "backup"}])))     # backup is phones only
        self.assertTrue(autorun.validate_rule(rule("phone", "*", [{"do": "import", "dest": "/x"}], conn="adb")))
        self.assertTrue(autorun.validate_rule(rule("phone", "*", [{"do": "backup"}], conn="mtp")))
        self.assertTrue(autorun.validate_rule(rule("gopro", "*", [{"do": "set_clock"}], conn="mtp")))
        self.assertTrue(autorun.validate_rule(rule(tasks=[{"do": "import", "kinds": ["photo", "pdf"]}])))
        self.assertTrue(autorun.validate_rule(rule(tasks=[])))
        self.assertTrue(autorun.validate_rule(rule(conn="wifi")))
        self.assertEqual(autorun.validate_rule(rule("phone", "*", [{"do": "backup", "only": "messages,calls"},
                                                                   {"do": "screenshot"}, {"do": "apk_backup"}])), [])
        # a forbidden rule written into the file by hand is refused at load time and never matched
        bad = rule(tasks=[{"do": "format"}])
        automations.save({"version": 1, "rules": [bad, rule(name="good")]})
        ok, refused = autorun.load_rules()
        self.assertEqual([r["name"] for r in ok], ["good"])
        self.assertIn(bad["id"], refused)
        self.assertIsNone(autorun.match_rule([bad], card_dev()))
        listed = autorun.list_rules()
        self.assertTrue(listed[0]["errors"] and not listed[1]["errors"])

    def test_delete_after_gating(self):
        t = {"do": "import", "dest": "/x", "delete_after": True}
        errs = autorun.validate_rule(rule(tasks=[t]))
        self.assertEqual(len(errs), 2)                  # needs verify: true and allow_delete_after
        self.assertEqual(len(autorun.validate_rule(rule(tasks=[{**t, "verify": True}]))), 1)
        self.assertEqual(len(autorun.validate_rule(rule(tasks=[t], allow_delete_after=True))), 1)
        self.assertEqual(autorun.validate_rule(rule(tasks=[{**t, "verify": True}, {"do": "eject"}],
                                                    allow_delete_after=True)), [])
        self.assertTrue(autorun.rule_warnings(rule(tasks=[{**t, "verify": True}], allow_delete_after=True)))

    def _import(self, r, src, dry=False):
        ops = FakeOps()
        ops.source = src
        run = self.runner([r], ops)
        c = autorun.Conn(card_dev())
        c.rule = r
        return run.execute(c, write_log=False), ops

    def test_delete_after_deletes_only_verified(self):
        lib = self.dir / "lib"
        files = {"IMG_0001.JPG": b"a" * 100, "IMG_0002.JPG": b"b" * 200}
        r = rule(tasks=[{"do": "import", "dest": str(lib), "verify": True, "delete_after": True}],
                 allow_delete_after=True)
        src = FakeSource(files, bad={"IMG_0002.JPG"})
        rec, _ = self._import(r, src)
        self.assertEqual(src.deleted, ["IMG_0001.JPG"])            # the copy that failed verification stays
        self.assertEqual(rec["result"], "error")                   # and the run says something went wrong
        undo = list((Path(os.environ["GADGETRY_HOME"]) / "devices").glob("media-*/undo.jsonl"))
        self.assertEqual(len(undo), 1)                              # deletions go to the device history
        # without allow_delete_after on the rule, the task's own flags aren't enough (checked again at run time)
        src2 = FakeSource({"IMG_0003.JPG": b"c" * 10})
        r2 = rule(tasks=[{"do": "import", "dest": str(lib), "verify": True, "delete_after": True}])
        env = autorun.TaskEnv(card_dev(), Ctx(log=lambda m: None), FakeOps(), r2, {})
        env.ops.source = src2
        autorun._t_import(env, r2["tasks"][0])
        self.assertEqual(src2.deleted, [])
        self.assertTrue((lib / "2023").exists())

    def test_preview_changes_nothing(self):
        lib = self.dir / "lib"
        cardroot = self.dir / "card" / "DCIM" / "100CANON"
        cardroot.mkdir(parents=True)
        (cardroot / "IMG_0001.JPG").write_bytes(b"x" * 50)
        r = rule(tasks=[{"do": "import", "dest": str(lib), "verify": True, "delete_after": True}, {"do": "eject"}],
                 allow_delete_after=True)
        dev = autorun.parse_device("card:TEST")
        dev.path = str(self.dir / "card")
        rec = autorun.preview(r, dev)
        self.assertEqual(rec["result"], "ok", rec)
        self.assertTrue(rec["dry_run"])
        self.assertIn("would copy 1", rec["tasks"][0]["message"])
        self.assertFalse(lib.exists())
        self.assertTrue((cardroot / "IMG_0001.JPG").exists())


# ---- the runner ----------------------------------------------------------------------------------------------------
class RunnerTest(Env):
    def test_one_run_per_connection_and_replug(self):
        ops = FakeOps()
        run = self.runner([rule(tasks=[{"do": "eject"}])], ops, done_linger_s=0)
        dev = card_dev()
        run.on_devices([dev])
        run.wait_idle()
        run.on_devices([card_dev()])                    # still connected (e.g. remounted): no second run
        run.on_devices([card_dev(), phone()])           # another device arriving doesn't re-run the card either
        run.wait_idle()
        self.assertEqual(ops.names(), ["eject"])
        self.assertEqual(run.status.get("card:AAAA-1111")["state"], "done")
        self.assertEqual(run.status.get("phone:R5CT00FAKE")["state"], "idle")   # no rule: shown, not run
        run.on_devices([])                              # unplugged
        self.assertIsNone(run.status.get("card:AAAA-1111"))
        run.on_devices([card_dev()])                    # plugged in again: runs again
        run.wait_idle()
        self.assertEqual(ops.names(), ["eject", "eject"])
        recs = self.runlog.recent(10)
        self.assertEqual(len(recs), 2)
        self.assertEqual(recs[0]["result"], "ok")
        self.assertNotEqual(recs[0]["conn"], recs[1]["conn"])

    def test_paused(self):
        ops = FakeOps()
        run = self.runner([rule()], ops, paused=True)
        run.on_devices([card_dev()])
        run.wait_idle()
        self.assertEqual(ops.names(), [])
        self.assertTrue(run.status.snapshot()["paused"])
        run.set_paused(False)                           # resuming doesn't run what is already connected
        run.on_devices([card_dev()])
        run.wait_idle()
        self.assertEqual(ops.names(), [])
        run.on_devices([])
        run.on_devices([card_dev()])
        run.wait_idle()
        self.assertEqual(ops.names(), ["eject"])

    def test_waits_for_unauthorized_then_locked_phone(self):
        ops = FakeOps()
        r = rule("phone", "R5CT00FAKE", [{"do": "screenshot"}, {"do": "backup", "only": ["messages"]}], name="Gran")
        run = self.runner([r], ops)
        run.on_devices([phone(state="unauthorized")])
        self.assertTrue(wait_for(lambda: (run.status.get("phone:R5CT00FAKE") or {}).get("state") == "attention"))
        st = run.status.get("phone:R5CT00FAKE")
        self.assertIn("tap Allow", st["message"])
        self.assertEqual(st["label"], "Gran")
        self.assertEqual(run.status.snapshot()["state"], "attention")
        ops.locked = True
        run.on_devices([phone(state="device")])         # authorized, but the screen is locked
        self.assertTrue(wait_for(lambda: run.status.get("phone:R5CT00FAKE")["message"] == "Unlock the phone."))
        self.assertEqual(ops.names(), [])
        ops.locked = False                              # unlocked (noticed by the readiness re-check)
        run.wait_idle()
        self.assertEqual(ops.names(), ["screenshot", "backup"])
        self.assertEqual(run.status.get("phone:R5CT00FAKE")["state"], "done")
        self.assertEqual(self.runlog.recent(1)[0]["result"], "ok")

    def test_needs_adb_but_mtp_and_gives_up(self):
        ops = FakeOps()
        r = rule("phone", "*", [{"do": "screenshot"}], wait_minutes=0.003)
        run = self.runner([r], ops)
        run.on_devices([phone(conns=("mtp",))])
        self.assertTrue(wait_for(lambda: (run.status.get("phone:R5CT00FAKE") or {}).get("state") == "attention"))
        self.assertIn("USB debugging", run.status.get("phone:R5CT00FAKE")["message"])
        run.wait_idle()
        st = run.status.get("phone:R5CT00FAKE")
        self.assertEqual(st["state"], "error")
        self.assertIn("Gave up waiting", st["message"])
        self.assertEqual(ops.names(), [])

    def test_failure_isolation_and_timeout(self):
        ops = FakeOps()
        ops.fail["set_clock"] = RuntimeError("camera said no")
        g = autorun.device_from_gopro({"address": "127.0.0.1", "serial": "C35", "via": "usb"})
        run = self.runner([rule("gopro", "*", [{"do": "set_clock"}, {"do": "eject"}])], ops)
        run.on_devices([g])
        run.wait_idle()
        self.assertEqual(ops.names(), ["set_clock", "eject"])          # the next task still ran
        rec = self.runlog.recent(1)[0]
        self.assertEqual(rec["result"], "error")
        self.assertEqual([t["status"] for t in rec["tasks"]], ["failed", "ok"])
        self.assertIn("camera said no", rec["message"])
        self.assertEqual(run.status.get("gopro:C35")["state"], "error")
        # stop_on_error skips the rest
        ops2 = FakeOps()
        ops2.fail["set_clock"] = RuntimeError("no")
        run2 = self.runner([rule("gopro", "*", [{"do": "set_clock"}, {"do": "eject"}], stop_on_error=True)], ops2)
        run2.on_devices([g])
        run2.wait_idle()
        self.assertEqual(ops2.names(), ["set_clock"])
        # a task that hangs is stopped after its timeout and the run carries on
        ops3 = FakeOps()
        ops3.slow["eject"] = 5
        run3 = self.runner([], ops3)
        c = autorun.Conn(card_dev())
        c.rule = rule()
        t0 = time.monotonic()
        res = run3.run_task(c, {"do": "eject", "timeout": 0.2}, False, lambda m: None, {})
        self.assertLess(time.monotonic() - t0, 3)
        self.assertEqual((res["ok"], res["status"]), (False, "timeout"))
        # a crash outside any task (readiness) doesn't take the runner down either
        ops4 = FakeOps()
        ops4.readiness = lambda *a, **k: (_ for _ in ()).throw(ValueError("boom"))
        run4 = self.runner([rule()], ops4)
        run4.on_devices([card_dev()])
        run4.wait_idle()
        self.assertEqual(run4.status.get("card:AAAA-1111")["state"], "error")
        run4.on_devices([card_dev(), card_dev("BBBB")])
        run4.wait_idle()
        self.assertEqual(run4.status.get("card:BBBB")["state"], "error")

    def test_unavailable_tasks(self):
        ops = FakeOps()
        ops.optional = lambda name: None
        g = autorun.device_from_gopro({"address": "127.0.0.1", "serial": "C35", "via": "usb"})
        run = self.runner([rule("gopro", "*", [{"do": "gpx"}, {"do": "merge_chapters"}, {"do": "eject"}])], ops)
        run.on_devices([g])
        run.wait_idle()
        rec = self.runlog.recent(1)[0]
        self.assertEqual([t["status"] for t in rec["tasks"]], ["unavailable", "unavailable", "ok"])
        self.assertIn("available yet", rec["tasks"][0]["message"])

    def test_gpx_and_merge_chapters_get_the_imported_videos(self):
        import types as _t
        got = {}

        def export_gpx_for(paths, dest=None, csv=False, ctx=None, **kw):
            got["gpx"] = (sorted(p.name for p in paths), dest, csv, all(p.exists() for p in paths))
            return [{"status": "written"}]

        def plan_merges(paths, out_dir=None):
            got["plan"] = sorted(p.name for p in paths)
            return ["plan-1"]

        def merge_all(plans, ctx, progress=None):
            got["merge"] = (plans, ctx.dry_run)
            return [{"status": "merged", "size": 30}]
        mods = {"gpmf": _t.SimpleNamespace(export_gpx_for=export_gpx_for),
                "chapters": _t.SimpleNamespace(plan_merges=plan_merges, merge_all=merge_all)}
        ops = FakeOps()
        ops.optional = mods.get
        ops.source = FakeSource({"GX010042.MP4": b"a" * 20, "GX020042.MP4": b"b" * 10, "GOPR0001.JPG": b"c"})
        lib = self.dir / "lib"
        g = autorun.device_from_gopro({"address": "127.0.0.1", "serial": "C35", "via": "usb"})
        r = rule("gopro", "*", [{"do": "import", "dest": str(lib), "proxies": True}, {"do": "gpx", "csv": True},
                                {"do": "merge_chapters"}])
        self.assertEqual(autorun.validate_rule(r), [])
        run = self.runner([r], ops)
        run.on_devices([g])
        run.wait_idle()
        rec = self.runlog.recent(1)[0]
        self.assertEqual(rec["result"], "ok", rec)
        self.assertEqual(got["gpx"], (["GOPR0001.JPG", "GX010042.MP4", "GX020042.MP4"], None, True, True))
        self.assertEqual(got["plan"], ["GOPR0001.JPG", "GX010042.MP4", "GX020042.MP4"])
        self.assertEqual(got["merge"], (["plan-1"], False))
        self.assertEqual([t["files"] for t in rec["tasks"]], [3, 1, 1])
        # in a preview nothing is copied, so there is nothing to convert: it says what it would do
        got.clear()
        rec = autorun.preview(r, autorun.Device("gopro", "C35", "GoPro", ("usb",), fake=True,
                                                path=str(self.dir)), ops=ops)
        self.assertEqual(rec["result"], "ok", rec)
        self.assertNotIn("gpx", got)
        self.assertIn("would export GPS tracks", rec["tasks"][1]["message"])

    def test_import_task_gopro_switches_run_once(self):
        """The app's Import page stores merge_chapters/gpx on the import task: the service honours them, and a
        stand-alone gpx task in the same rule does the work instead (never twice)."""
        import types as _t
        calls = []
        mods = {"gpmf": _t.SimpleNamespace(export_gpx_for=lambda paths, **kw: calls.append("gpx") or
                                           [{"status": "written"}]),
                "chapters": _t.SimpleNamespace(plan_merges=lambda paths, out_dir=None: calls.append("plan") or ["p"],
                                               merge_all=lambda plans, ctx, progress=None: calls.append("merge") or
                                               [{"status": "merged", "size": 1}])}
        ops = FakeOps()
        ops.optional = mods.get
        ops.source = FakeSource({"GX010042.MP4": b"a" * 20, "GX020042.MP4": b"b" * 10})
        g = autorun.device_from_gopro({"address": "127.0.0.1", "serial": "C35", "via": "usb"})
        r = rule("gopro", "*", [{"do": "import", "dest": str(self.dir / "lib"), "merge_chapters": True, "gpx": True}])
        self.assertEqual(autorun.validate_rule(r), [])
        run = self.runner([r], ops)
        run.on_devices([g])
        run.wait_idle()
        rec = self.runlog.recent(1)[0]
        self.assertEqual(rec["result"], "ok", rec)
        self.assertEqual(calls, ["plan", "merge", "gpx"])
        self.assertIn("1 GPX file(s) written", rec["tasks"][0]["detail"])
        calls.clear()
        ops.source = FakeSource({"GX010043.MP4": b"c" * 5})
        r2 = rule("gopro", "*", [{"do": "import", "dest": str(self.dir / "lib2"), "gpx": True}, {"do": "gpx"}])
        run2 = self.runner([r2], ops)
        run2.on_devices([autorun.device_from_gopro({"address": "127.0.0.1", "serial": "C36", "via": "usb"})])
        run2.wait_idle()
        self.assertEqual(calls, ["gpx"])

    def test_rule_summary_keeps_sd_capitals(self):
        self.assertTrue(autorun.describe_rule(rule("card", "X", [{"do": "eject"}])).startswith("SD card or USB drive X"))

    def test_eject_keeps_green_and_unplug_mid_run_is_red(self):
        ops = FakeOps()
        run = self.runner([rule()], ops, done_linger_s=30)
        run.on_devices([card_dev()])
        run.wait_idle()
        run.on_devices([])                              # ejected cards vanish: stay green for a while
        self.assertEqual(run.status.snapshot()["state"], "done")
        run.on_devices([card_dev("BBBB")])              # the next device clears it
        run.wait_idle()
        self.assertIsNone(run.status.get("card:AAAA-1111"))
        ops2 = FakeOps()
        ops2.slow["backup"] = 0.6
        r = rule("phone", "*", [{"do": "backup"}, {"do": "screenshot"}])
        run2 = self.runner([r], ops2, error_linger_s=30)
        run2.on_devices([phone()])
        self.assertTrue(wait_for(lambda: "backup" in ops2.names()))
        run2.on_devices([])                             # pulled out while backing up
        self.assertTrue(wait_for(lambda: (run2.status.get("phone:R5CT00FAKE") or {}).get("state") == "error"))
        self.assertIn("Unplugged", run2.status.get("phone:R5CT00FAKE")["message"])
        self.assertEqual(ops2.names(), ["backup"])

    def test_replug_mid_run_waits_for_the_old_run(self):
        """Unplugged and back while a task still runs: the new run starts only after the old one ended (never two
        backups / imports of one device at once)."""
        ops = FakeOps()
        ops.slow["backup"] = 0.6
        active, peak = [0], [0]
        real = ops._do

        def do(name, dev, ctx, extra=None):
            active[0] += 1
            peak[0] = max(peak[0], active[0])
            try:
                return real(name, dev, ctx, extra)
            finally:
                active[0] -= 1
        ops._do = do
        run = self.runner([rule("phone", "*", [{"do": "backup"}])], ops, error_linger_s=0, done_linger_s=0)
        run.on_devices([phone()])
        self.assertTrue(wait_for(lambda: "backup" in ops.names()))
        run.on_devices([])                              # a glitch: gone and back at once
        run.on_devices([phone()])
        self.assertEqual(run.status.get("phone:R5CT00FAKE")["message"], "Finishing the previous run…")
        self.assertTrue(wait_for(lambda: ops.names() == ["backup", "backup"]))
        self.assertTrue(run.wait_idle())
        self.assertEqual(peak[0], 1)
        self.assertEqual(run.status.get("phone:R5CT00FAKE")["state"], "done")

    def test_shutdown_cancels_running_tasks_and_waiting_devices(self):
        ops = FakeOps()
        ops.slow["backup"] = 30
        ops.locked = True
        run = self.runner([rule("phone", "A", [{"do": "backup"}]), rule("phone", "B", [{"do": "screenshot"}])], ops)
        run.on_devices([phone("A"), phone("B")])        # both wait for the screen to be unlocked
        self.assertTrue(wait_for(lambda: run.status.get("phone:B")["message"] == "Unlock the phone."))
        t0 = time.monotonic()
        self.assertTrue(run.shutdown(wait=5))
        self.assertLess(time.monotonic() - t0, 3)
        self.assertEqual(ops.names(), [])
        self.assertTrue(all(r["result"] == "error" for r in self.runlog.recent(5)))
        ops2 = FakeOps()
        ops2.slow["eject"] = 30
        run2 = self.runner([rule()], ops2)
        run2.on_devices([card_dev()])
        self.assertTrue(wait_for(lambda: "eject" in ops2.names()))
        t0 = time.monotonic()
        self.assertTrue(run2.shutdown(wait=5))           # the task saw its cancel flag
        self.assertLess(time.monotonic() - t0, 3)
        self.assertEqual(self.runlog.recent(1)[0]["result"], "error")

    def test_run_log_cap(self):
        log = RunLog(self.dir / "r.jsonl", cap=5)
        for i in range(12):
            log.append({"id": i})
        self.assertEqual(len((self.dir / "r.jsonl").read_text().splitlines()), 5)
        self.assertEqual([r["id"] for r in log.recent(3)], [11, 10, 9])
        self.assertEqual(autorun.RUNS_MAX, 200)
        big = RunLog(self.dir / "big.jsonl")
        for i in range(205):
            big.append({"id": i})
        self.assertEqual(len(big.recent(1000)), 200)
        self.assertEqual(big.recent(1)[0]["id"], 204)


# ---- status and sinks ----------------------------------------------------------------------------------------------
class Recorder:
    def __init__(self):
        self.snaps = []

    def update(self, snap):
        self.snaps.append(snap)


class StatusTest(Env):
    def test_transitions_and_priority(self):
        rec = Recorder()
        st = indicator.Status([rec])
        self.assertEqual(rec.snaps[-1]["state"], "idle") if rec.snaps else None
        st.set("a", "waiting", "Getting ready", "Card")
        st.set("a", "working", "Importing", "Card")
        st.set("b", "done", "Done", "Phone")
        self.assertEqual(st.snapshot()["state"], "working")        # not green while something still works
        st.set("a", "done", "Done", "Card")
        self.assertEqual(st.snapshot()["state"], "done")
        st.set("b", "attention", "Unlock the phone.", "Phone")
        snap = st.snapshot()
        self.assertEqual((snap["state"], snap["device"], snap["message"]), ("attention", "Phone", "Unlock the phone."))
        st.set("a", "error", "Import: disk full", "Card")
        self.assertEqual(st.snapshot()["state"], "error")
        n = len(rec.snaps)
        st.set("a", "error", "Import: disk full", "Card")          # no change, no emission
        self.assertEqual(len(rec.snaps), n)
        st.remove("a")
        st.remove("b")
        self.assertEqual(st.snapshot()["state"], "idle")
        st.set_paused(True)
        self.assertEqual(st.snapshot()["message"], "Automations paused")
        with self.assertRaises(ValueError):
            st.set("x", "green")

    def test_state_file(self):
        p = self.dir / "run" / "state.json"
        st = indicator.Status([indicator.StateFileSink(p)])
        st.set("phone:1", "working", "Backing up… (1 of 2)", "Gran's phone")
        text = p.read_text()
        self.assertEqual(text.count("\n"), 1)
        d = json.loads(text)
        self.assertEqual((d["state"], d["device"], d["message"]), ("working", "Gran's phone", "Backing up… (1 of 2)"))
        self.assertEqual(d["devices"][0]["key"], "phone:1")
        self.assertEqual([f.name for f in p.parent.iterdir()], ["state.json"])     # no temp files left

    def hook(self, body):
        script = self.dir / "hook.py"
        script.write_text(f"#!{sys.executable}\n" + textwrap.dedent(body))
        script.chmod(0o755)
        return script

    def test_command_hook_argv_env_and_debounce(self):
        out = self.dir / "calls.jsonl"
        script = self.hook(f"""
            import json, os, sys
            with open({str(out)!r}, "a") as f:
                f.write(json.dumps({{"argv": sys.argv[1:], "state": os.environ["GADGETRY_STATE"],
                                    "device": os.environ["GADGETRY_DEVICE"], "msg": os.environ["GADGETRY_MESSAGE"]}}) + "\\n")
        """)
        sink = indicator.CommandSink(f"{script} --led", debounce_s=0.3)
        st = indicator.Status([sink])
        st.set("c", "waiting", "Getting ready", "SD card")
        st.set("c", "working", "Import… (1 of 2)", "SD card")
        st.set("c", "done", "Done: safe to unplug", "SD card")
        self.assertTrue(wait_for(lambda: out.exists() and len(out.read_text().splitlines()) >= 1, 5))
        time.sleep(0.5)
        calls = [json.loads(x) for x in out.read_text().splitlines()]
        self.assertEqual(len(calls), 1, calls)                      # the burst went out once, as its last state
        self.assertEqual(calls[0], {"argv": ["--led", "done"], "state": "done", "device": "SD card",
                                    "msg": "Done: safe to unplug"})
        st.remove("c")
        sink.close(st.snapshot())
        self.assertEqual(json.loads(out.read_text().splitlines()[-1])["argv"], ["--led", "idle"])

    def test_command_hook_stops_previous_loop(self):
        pids = self.dir / "pids"
        script = self.hook(f"""
            import os, sys, time
            with open({str(pids)!r}, "a") as f:
                f.write(f"{{os.getpid()}} {{sys.argv[1]}}\\n")
            if sys.argv[1] == "working":
                while True:
                    time.sleep(0.05)
        """)
        sink = indicator.CommandSink([str(script)], debounce_s=0)
        sink.update({"state": "working", "device": "x", "message": "m"})
        self.assertTrue(wait_for(lambda: pids.exists() and "working" in pids.read_text()))
        first = sink.proc
        sink.update({"state": "done", "device": "x", "message": "m2"})
        self.assertIsNotNone(first.poll())                          # the blinking hook was stopped
        sink.close()
        self.assertTrue(wait_for(lambda: "done" in pids.read_text()))

    def test_led_example_hook_with_fake_gpioset(self):
        hookfile = PKG.parent / "packaging" / "sbc" / "led-hook.example.sh"
        bindir = self.dir / "bin"
        bindir.mkdir()
        log = self.dir / "gpio.log"
        (bindir / "gpioset").write_text(f"#!/bin/sh\nif [ \"$1\" = --version ]; then echo 'gpioset (libgpiod) v2.1'; "
                                        f"exit 0; fi\necho \"$@\" >> {log}\nexec sleep 30\n")
        (bindir / "gpioset").chmod(0o755)
        env = dict(os.environ, PATH=f"{bindir}{os.pathsep}{os.environ['PATH']}")
        sink = indicator.CommandSink(["sh", str(hookfile)], debounce_s=0, env=env)
        sink.update({"state": "done", "device": "x", "message": ""})
        self.assertTrue(wait_for(lambda: log.exists() and log.read_text().strip()))
        self.assertEqual(log.read_text().split("\n")[0], "-c gpiochip0 17=0 27=1 22=0")    # solid green
        p = sink.proc
        sink.update({"state": "error", "device": "x", "message": ""})
        self.assertIsNotNone(p.poll())
        self.assertTrue(wait_for(lambda: "17=1 27=0 22=0" in log.read_text()))           # solid red
        p2 = sink.proc
        sink.close(wait=0.2)
        self.assertTrue(wait_for(lambda: p2.poll() is not None))
        time.sleep(0.2)
        left = subprocess.run(["pgrep", "-f", f"{log}"], capture_output=True, text=True).stdout.strip()
        self.assertEqual(left, "")

    def test_log_and_notify_sinks(self):
        lines = []
        sent = []

        class App:
            def send_notification(self, nid, n):
                sent.append((nid, n.get_title() if hasattr(n, "get_title") else n))
        st = indicator.Status([indicator.LogSink(lines.append), indicator.NotifySink(App())])
        st.set("c", "working", "Import… (1 of 1)", "SD card")
        st.set("c", "done", "Done: safe to unplug", "SD card")
        st.set("c", "done", "Done: safe to unplug", "SD card")
        self.assertEqual(len(lines), 2)
        self.assertIn("working", lines[0])
        self.assertIn("SD card: Done: safe to unplug", lines[1])
        self.assertEqual([s[0] for s in sent], ["gadgetry-c"])      # only done/error/attention notify, once

    def test_sinks_from_config(self):
        sinks = indicator.sinks_from_config({"command": "/bin/true", "state_file": str(self.dir / "s")}, log=True)
        kinds = [type(s).__name__ for s in sinks]
        self.assertEqual(kinds, ["StateFileSink", "StateFileSink", "CommandSink", "LogSink"])
        self.assertEqual(sinks[0].path, Path(os.environ["GADGETRY_HOME"]) / "autorun-state.json")
        from io import StringIO
        from contextlib import redirect_stderr
        with redirect_stderr(StringIO()):                # typos in automations.json: no hook, but the service runs
            for bad in ({"command": "led 'unclosed"}, {"command": "/bin/true", "debounce_s": "soon"}):
                self.assertEqual([type(s).__name__ for s in indicator.sinks_from_config(bad)], ["StateFileSink"])
        self.assertEqual(indicator.sinks_from_config({"command": "/bin/true", "debounce_s": 0})[1].debounce_s, 0)
        autorun.set_indicator_config(command="/bin/true", debounce_s=1)
        self.assertEqual(autorun.set_indicator_config(debounce_s=None), {"command": "/bin/true"})   # None clears


# ---- watcher, lock, daemon ------------------------------------------------------------------------------------------
class WatcherTest(Env):
    def test_track_frames(self):
        frames, rest = autorun.parse_track_frames(b"0018R5CT00FAKE\tunauthorized\n0012R5CT00FA")
        self.assertEqual(frames, ["R5CT00FAKE\tunauthorized\n"])
        frames, rest = autorun.parse_track_frames(rest + b"KE\tdevice\n0000")
        self.assertEqual(frames, ["R5CT00FAKE\tdevice\n", ""])
        self.assertEqual(rest, b"")

    def test_adb_source_with_fake_track_devices(self):
        """A fake `adb track-devices` streams: unauthorized, device, gone; the runner sees each change."""
        script = self.dir / "track.py"
        script.write_text(textwrap.dedent("""
            import sys, time
            def frame(s):
                b = s.encode()
                sys.stdout.buffer.write(b"%04x" % len(b) + b)
                sys.stdout.buffer.flush()
            frame("R5CT00FAKE\\tunauthorized\\n"); time.sleep(0.3)
            frame("R5CT00FAKE\\tdevice\\n"); time.sleep(0.3)
            frame(""); time.sleep(30)
        """))
        seen = []
        loop = autorun.PyLoop()
        src = autorun.AdbSource(spawn=lambda: subprocess.Popen([sys.executable, str(script)], stdout=subprocess.PIPE),
                                details=lambda: [{"serial": "R5CT00FAKE", "model": "SM_S908U"}])
        w = autorun.Watcher(lambda devs: seen.append([(d.key, d.state, d.label) for d in devs]), loop, [src])
        w.start()
        end = time.monotonic() + 8
        while time.monotonic() < end and len(seen) < 3:
            loop.pump(0.1)
        w.stop()
        self.assertEqual(seen[:3], [[("phone:R5CT00FAKE", "unauthorized", "SM S908U")],
                                    [("phone:R5CT00FAKE", "device", "SM S908U")], []])

    def test_adb_restarts_after_exit(self):
        n = [0]
        script = self.dir / "dies.py"
        script.write_text("import sys\nsys.stdout.buffer.write(b'000bX1\\tdevice\\n')\n")

        def spawn():
            n[0] += 1
            return subprocess.Popen([sys.executable, str(script)], stdout=subprocess.PIPE)
        loop = autorun.PyLoop()
        src = autorun.AdbSource(spawn=spawn, details=lambda: [], backoff=(0.05,))
        w = autorun.Watcher(lambda d: None, loop, [src])
        w.start()
        self.assertTrue(wait_for(lambda: n[0] >= 3, 10))
        w.stop()

    def test_cards_and_cameras_from_fake_inputs(self):
        """UDisks drives from the fake bus of test_storage and cameras from the fake volume monitor of test_camera
        become devices; signals re-scan after a debounce."""
        from test_storage import FakeBus
        from test_camera import FakeMonitor, FakeVolume, fake_sysfs
        from gadgetry.devices import camera, storage
        drives = storage.list_removable(FakeBus())
        loop = autorun.PyLoop()
        got = []
        w = autorun.Watcher(lambda devs: got.append(devs), loop, [])
        w.set("cards", drives)
        keys = {d.key for d in got[-1]}
        self.assertTrue(keys and all(k.startswith("card:") for k in keys), keys)
        sysfs = fake_sysfs(self.dir / "sys", {"1-5": (1, 7, "04e8", "6860", "SAMSUNG", "SAMSUNG_Android", "R5CT00FAKE")})

        class SigMonitor(FakeMonitor):
            def __init__(self, *a):
                super().__init__(*a)
                self.handlers = []

            def connect(self, sig, fn):
                self.handlers.append((sig, fn))
                return len(self.handlers)

            def disconnect(self, hid):
                pass

            def fire(self, sig):
                for s, fn in self.handlers:
                    if s == sig:
                        fn(self)
        mon = SigMonitor()
        old = camera.default_backend
        camera.default_backend = lambda: "gvfs"
        try:
            cw = autorun.CameraWatch(monitor=mon, lister=lambda m: camera.list_cameras(m, sysfs))
            w.sources = [cw]
            cw.start(w)
            mon.volumes.append(FakeVolume("mtp://SAMSUNG_SAMSUNG_Android_R5CT00FAKE/", "SAMSUNG Android", "phone",
                                          "/dev/bus/usb/001/007"))
            mon.fire("volume-added")
            self.assertTrue(wait_for(lambda: loop.pump(0.05) >= 0 and any(
                d.key == "phone:R5CT00FAKE" for d in (got[-1] if got else [])), 5))
            ph = next(d for d in got[-1] if d.key == "phone:R5CT00FAKE")
            self.assertEqual(ph.connections, ("mtp",))
        finally:
            camera.default_backend = old
            w.stop()

    def test_an_older_scan_ending_late_is_dropped(self):
        import threading
        loop = autorun.PyLoop()
        got = []
        w = autorun.Watcher(lambda devs: got.append([d.key for d in devs]), loop, [])
        slow_go = threading.Event()

        def old_scan():                                 # started first, sees the card, answers last
            slow_go.wait(5)
            return [card()]
        w.bg(old_scan, lambda r: w.set("cards", r), "cards")
        w.bg(lambda: [], lambda r: w.set("cards", r), "cards")      # newer: the card was pulled out meanwhile
        self.assertTrue(wait_for(lambda: loop.pump(0.05) >= 0 and got == [[]], 5))
        slow_go.set()
        time.sleep(0.2)
        loop.pump(0.2)
        self.assertEqual(got, [[]])

    def test_lock(self):
        path = self.dir / "home" / "autorun.lock"
        a, b = autorun.DaemonLock(path), autorun.DaemonLock(path)
        self.assertTrue(a.acquire())
        self.assertFalse(b.acquire())
        self.assertTrue(automations.daemon_running())               # what the desktop app checks
        other = subprocess.run([sys.executable, "-c", f"import sys; sys.path.insert(0, {TOOLS!r}); "
                                "from gadgetry.automation.autorun import DaemonLock; "
                                f"print(DaemonLock({str(path)!r}).acquire())"], capture_output=True, text=True)
        self.assertEqual(other.stdout.strip(), "False", other.stderr)
        d = autorun.Daemon(headless=True, tray=False, loop=autorun.PyLoop(), sources=[], lock=b,
                           log=lambda m: None)
        from io import StringIO
        from contextlib import redirect_stderr
        err = StringIO()
        with redirect_stderr(err):
            self.assertEqual(d.run(), 1)                            # a second service refuses to start
        self.assertIn("already running", err.getvalue())
        self.assertIn(str(os.getpid()), err.getvalue())
        a.release()
        self.assertFalse(automations.daemon_running())
        self.assertTrue(b.acquire())
        b.release()

    def test_headless_daemon_end_to_end(self):
        """A headless service in its own process, a fake card source, a fake eject: runs once, writes the state
        file and the run log, imports no GTK."""
        script = self.dir / "d.py"
        script.write_text(textwrap.dedent(f"""
            import json, sys, threading, time
            sys.path.insert(0, {TOOLS!r})
            from gadgetry.automation import autorun, indicator
            DRIVE = json.loads({json.dumps(card())!r})
            class Src:
                def start(self, w):
                    w.emit("cards", [DRIVE])
                def stop(self):
                    pass
            class Ops(autorun.Ops):
                def eject(self, dev, ctx):
                    ctx.log("fake eject of " + dev.label)
                    return {{}}
            autorun.add_rule(autorun.new_rule("card", "*", [{{"do": "eject"}}], name="SD card"))
            autorun.set_indicator_config(state_file={str(self.dir / "led.json")!r})
            loop = autorun.PyLoop()
            d = autorun.Daemon(headless=True, tray=False, loop=loop, sources=[Src()], ops=Ops(),
                               runner_kw={{"settle_s": 0}})
            seen = []
            def stopper():
                for _ in range(300):
                    s = indicator.read_state_file({str(self.dir / "led.json")!r}) or {{}}
                    seen.append(s.get("state"))
                    if s.get("state") == "done":
                        break
                    time.sleep(0.02)
                loop.idle_add(d.quit)
            threading.Thread(target=stopper, daemon=True).start()
            rc = d.run()
            print("RESULT " + json.dumps({{"rc": rc, "gtk": "gi.repository.Gtk" in sys.modules,
                                           "runs": autorun.recent_runs(5), "seen": seen,
                                           "final": indicator.read_state_file()}}))
        """))
        p = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, timeout=60, env=os.environ)
        line = next((ln for ln in p.stdout.splitlines() if ln.startswith("RESULT ")), None)
        self.assertIsNotNone(line, p.stdout + p.stderr)
        res = json.loads(line[7:])
        self.assertEqual(res["rc"], 0)
        self.assertFalse(res["gtk"])
        self.assertIn("done", res["seen"])
        self.assertEqual(len(res["runs"]), 1)
        self.assertEqual(res["runs"][0]["result"], "ok")
        self.assertEqual(res["final"]["message"], "Service stopped")
        self.assertIn("done      SD card: Done: safe to unplug", p.stdout)


# ---- tray ----------------------------------------------------------------------------------------------------------
def _port_open(port):
    with socket.socket() as s:
        s.settimeout(0.2)
        return s.connect_ex(("127.0.0.1", port)) == 0


class TrayTest(Env):
    SNAP = {"state": "working", "message": "Import… (1 of 2)", "device": "SD card", "paused": False,
            "devices": [{"key": "card:A", "label": "SD card", "state": "working", "message": "Import… (1 of 2)"},
                        {"key": "phone:B", "label": "Gran's phone", "state": "done", "message": "Done: safe to unplug"}]}
    RUNS = [{"id": "r1", "ts": "2026-12-05T14:02:03", "result": "ok", "message": "Done: safe to unplug",
             "rule": {"name": "SD card"}},
            {"id": "r2", "ts": "2026-12-05T13:00:00", "result": "error", "message": "Import: disk full",
             "rule": {"name": "GoPro"}, "dry_run": True}]

    def test_menu_model(self):
        m = tray.menu_model(self.SNAP, self.RUNS * 8, paused=True)
        labels = [i.get("label") for i in m if not i.get("separator")]
        self.assertEqual(labels[:2], ["⟳ SD card: Import… (1 of 2)", "✔ Gran's phone: Done: safe to unplug"])
        self.assertEqual(labels[2:], ["Pause automations", "Open Gadgetry", "Recent runs…", "Edit automations…", "Quit"])
        pause = next(i for i in m if i.get("id") == "pause")
        self.assertTrue(pause["toggle"] and pause["active"])
        runs = next(i for i in m if i.get("id") == "runs")["children"]
        self.assertEqual(len(runs), 10)
        self.assertEqual(runs[0]["icon"], "emblem-ok-symbolic")
        self.assertTrue(runs[1]["label"].startswith("✖ 05 Dec 13:00  GoPro: Import: disk full"))
        self.assertTrue(runs[1]["label"].endswith("(preview)"))
        empty = tray.menu_model({"state": "idle", "message": "Nothing connected", "devices": []}, [], False)
        self.assertEqual(empty[0], {"label": "Nothing connected", "sensitive": False})
        self.assertEqual(next(i for i in empty if i.get("id") == "runs")["children"][0]["label"], "No runs yet")
        self.assertEqual(tray.icon_for({"state": "done"}, True), "gadgetry-status-done")
        self.assertEqual(tray.icon_for({"state": "idle", "paused": True}, False), "media-playback-pause-symbolic")
        self.assertIn("Gran's phone: Done", tray.tooltip(self.SNAP))
        self.assertEqual(tray.gui_command("automations")[-3:], ["gui", "--page", "automations"])
        d = tray.status_icon_dir()
        self.assertIsNotNone(d)
        for st in indicator.STATES + ("paused",):
            self.assertTrue((d / f"gadgetry-status-{st}.svg").is_file(), st)

    @unittest.skipUnless(shutil.which("broadwayd"), "needs broadwayd (GTK 3's headless backend)")
    def test_gtk_menu_under_broadway(self):
        """The real Gtk.Menu, built on a private Broadway display (never the desktop) and never shown. No tray icon
        is created (backend none), so nothing registers on the session bus."""
        proc, disp = None, ""
        for i in range(40):
            n = 60 + (os.getpid() + i) % 120
            if _port_open(8080 + n):
                continue
            proc = subprocess.Popen(["broadwayd", "--address", "127.0.0.1", f":{n}"], stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL)
            if wait_for(lambda: proc.poll() is not None or _port_open(8080 + n), 5) and proc.poll() is None:
                disp = f":{n}"
                break
            proc = None
        if proc is None:
            self.skipTest("no free Broadway display")
        try:
            script = self.dir / "t.py"
            script.write_text(textwrap.dedent(f"""
                import json, sys
                sys.path.insert(0, {TOOLS!r})
                from gadgetry.automation import tray
                class D:
                    class runner: paused = False
                    def __init__(self): self.calls = []
                    def set_paused(self, p): self.calls.append(("pause", p))
                    def quit(self): self.calls.append(("quit",))
                d, launched = D(), []
                t = tray.Tray(d, backend="none", runs=lambda: json.loads({json.dumps(self.RUNS)!r}), launch=launched.append)
                t.apply(json.loads({json.dumps(self.SNAP)!r}))
                items = {{mi.get_label(): mi for mi in t.menu.get_children() if mi.get_label()}}
                items["Pause automations"].set_active(True)
                items["Edit automations…"].activate()
                items["Open Gadgetry"].activate()
                items["Quit"].activate()
                sub = [mi.get_label() for mi in items["Recent runs…"].get_submenu().get_children()]
                print("RESULT " + json.dumps({{"labels": list(items), "calls": d.calls, "launched": launched,
                                               "sub": sub, "visible": t.menu.get_mapped(), "backend": t.backend}}))
            """))
            env = {k: v for k, v in os.environ.items() if k not in ("DISPLAY", "WAYLAND_DISPLAY")}
            env.update(GDK_BACKEND="broadway", BROADWAY_DISPLAY=disp, NO_AT_BRIDGE="1", GTK_THEME="Adwaita")
            p = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, timeout=60, env=env)
            line = next((ln for ln in p.stdout.splitlines() if ln.startswith("RESULT ")), None)
            self.assertIsNotNone(line, p.stdout + p.stderr)
            res = json.loads(line[7:])
            self.assertEqual(res["backend"], "none")
            self.assertFalse(res["visible"])
            self.assertIn("✔ Gran's phone: Done: safe to unplug", res["labels"])
            self.assertEqual(res["calls"], [["pause", True], ["quit"]])
            self.assertEqual(res["launched"], ["automations", None])
            self.assertEqual(len(res["sub"]), 2)
        finally:
            proc.terminate()
            proc.wait(5)


# ---- CLI and the shared file -----------------------------------------------------------------------------------------
class CliTest(Env):
    def cli(self, *args):
        p = subprocess.run([sys.executable, str(PKG), *args], capture_output=True, text=True,
                           timeout=120, env=dict(os.environ))
        return p.returncode, p.stdout + p.stderr

    def test_rules_round_trip(self):
        lib, src = self.dir / "lib", self.dir / "card"
        (src / "DCIM" / "100CANON").mkdir(parents=True)
        (src / "DCIM" / "100CANON" / "IMG_0001.JPG").write_bytes(b"x" * 10)
        rc, out = self.cli("rules", "add", "--kind", "card", "--id", "*", "--connection", "any",
                           "--task", f"import:dest={lib}", "--task", "eject", "--name", "SD card")
        self.assertEqual(rc, 0, out)
        rc, out = self.cli("--json", "rules", "list")
        rules = json.loads(out)
        self.assertEqual(len(rules), 1)
        rid = rules[0]["id"]
        self.assertEqual(rules[0]["created_by"], "cli")
        rc, out = self.cli("rules", "list")
        self.assertIn("SD card", out)
        self.assertIn("service: not running", out)
        rc, out = self.cli("rules", "test", rid[:6], "--device", "card:TEST", "--path", str(src))
        self.assertEqual(rc, 0, out)
        self.assertIn("would copy 1", out)
        self.assertIn("would eject", out)
        self.assertFalse(lib.exists())                             # a test is a preview
        rc, out = self.cli("rules", "disable", rid)
        self.assertIn("off", out)
        self.assertFalse(automations.load()["rules"][0]["enabled"])
        rc, out = self.cli("rules", "enable", rid)
        self.assertTrue(automations.load()["rules"][0]["enabled"])
        rc, out = self.cli("rules", "add", "--kind", "card", "--id", "X", "--task", "format")
        self.assertEqual(rc, 2)
        self.assertIn("never allowed", out)
        rc, out = self.cli("rules", "add", "--kind", "card", "--id", "X", "--task",
                           f"import:dest={lib},delete_after=true,verify=true")
        self.assertEqual(rc, 2)
        self.assertIn("allow_delete_after", out)
        rc, out = self.cli("rules", "add", "--kind", "card", "--id", "X", "--allow-delete-after", "--task",
                           f"import:dest={lib},delete_after=true,verify=true", "--task", "eject")
        self.assertEqual(rc, 0, out)
        rc, out = self.cli("rules", "remove", rid)
        self.assertEqual(rc, 0, out)
        self.assertEqual(len(automations.load()["rules"]), 1)
        rc, out = self.cli("runs")
        self.assertIn("no automation runs yet", out)
        RunLog().append({"ts": "2026-12-05T10:00:00", "result": "ok", "message": "Done", "rule": {"name": "SD"},
                         "device": {"connection": "mass-storage"}, "tasks": [{"do": "eject", "ok": True}]})
        rc, out = self.cli("runs", "-n", "5")
        self.assertIn("SD", out)
        self.assertIn("eject", out)

    def test_indicator_test_runs_hook(self):
        out_file = self.dir / "hook.txt"
        script = self.dir / "hook.sh"
        script.write_text(f"#!/bin/sh\necho \"$1 $GADGETRY_STATE $GADGETRY_DEVICE\" >> {out_file}\n")
        script.chmod(0o755)
        autorun.set_indicator_config(command=str(script), state_file=str(self.dir / "state"))
        rc, out = self.cli("indicator", "test", "attention", "--message", "Unlock the phone.")
        self.assertEqual(rc, 0, out)
        self.assertTrue(wait_for(lambda: out_file.exists()))
        self.assertEqual(out_file.read_text().strip(), "attention attention Test device")
        self.assertEqual(json.loads((self.dir / "state").read_text())["message"], "Unlock the phone.")
        rc, out = self.cli("indicator", "test", "green")
        self.assertNotEqual(rc, 0)

    def test_autostart_entry(self):
        if not sys.platform.startswith("linux"):
            self.skipTest("Linux only")
        msg = autorun.install_autostart({"XDG_CONFIG_HOME": str(self.dir / "cfg")})
        f = self.dir / "cfg" / "autostart" / "com.amolven.gadgetry.daemon.desktop"
        self.assertIn(str(f), msg)
        text = f.read_text()
        self.assertIn(f"{PKG} daemon", text)
        self.assertIn("NoDisplay=true", text)


class SharedFileTest(Env):
    def test_unknown_keys_and_gui_rules_survive(self):
        automations.save({"version": 1, "future": {"x": 1}, "indicator": {"command": None, "custom": 5},
                          "rules": [{"id": "gui-1", "name": "Anna's card", "enabled": True, "created_by": "gui",
                                     "match": {"kind": "card", "id": "AAAA-1111", "connection": "any"},
                                     "tasks": [{"do": "import", "dest": "/p", "verify": True, "delete_after": False,
                                                "gui_extra": "keep"}], "ui_color": "blue"}]})
        mine = autorun.add_rule(rule("phone", "R5CT", [{"do": "screenshot"}], name="phone", note_from_user="hi"))
        autorun.update_rule(mine["id"], name="Gran's phone")
        autorun.set_enabled(mine["id"], False)
        autorun.set_paused(True)
        autorun.set_indicator_config(command="/usr/local/bin/gadgetry-led")
        autorun.move_rule(mine["id"], -1)
        data = automations.load()
        self.assertEqual(data["future"], {"x": 1})
        self.assertEqual(data["indicator"], {"command": "/usr/local/bin/gadgetry-led", "custom": 5})
        self.assertTrue(data["paused"])
        self.assertEqual([r["id"] for r in data["rules"]], [mine["id"], "gui-1"])
        gui = data["rules"][1]
        self.assertEqual(gui["ui_color"], "blue")
        self.assertEqual(gui["tasks"][0]["gui_extra"], "keep")
        self.assertEqual(data["rules"][0]["note_from_user"], "hi")
        # the app's switch still works on its own rule and leaves ours alone
        automations.set_simple_import("card", "AAAA-1111", "Anna's card", {"library": "/q"}, False)
        data = automations.load()
        self.assertFalse(automations.rule_for("card", "AAAA-1111", data)["enabled"])
        self.assertEqual(automations.rule_for("phone", "R5CT", data)["name"], "Gran's phone")
        self.assertEqual(data["future"], {"x": 1})
        # a rule made by the app's switch is a valid automation
        automations.set_simple_import("card", "BBBB", "Bob's card", {"library": "/q", "kinds": ["photo"]}, True)
        r = automations.rule_for("card", "BBBB")
        self.assertEqual(autorun.validate_rule(r), [])
        self.assertEqual(autorun.match_rule(autorun.load_rules()[0], card_dev("BBBB"))["id"], r["id"])
        with self.assertRaises(RuleError):
            autorun.update_rule(mine["id"], tasks=[{"do": "reboot"}])
        self.assertEqual(automations.rule_for("phone", "R5CT")["tasks"], [{"do": "screenshot"}])
        autorun.remove_rule(mine["id"])
        self.assertIsNone(automations.rule_for("phone", "R5CT"))
        self.assertEqual(len(automations.load()["rules"]), 2)


if __name__ == "__main__":
    unittest.main()
