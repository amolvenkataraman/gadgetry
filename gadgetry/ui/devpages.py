"""Pages for cameras, GoPros, SD cards and USB drives, and the Import page they all share.

Imported by gui.devpages() the first time such a device is picked; each page imports its device module (storage,
camera, gopro, media) only when it is built. Same patterns as the phone pages: reads run in the window's bg(),
changes run as jobs that honour the Preview/Live switch, and anything that erases data asks for the card's confirm
token first. Mounting, ejecting and listing are not changes to the device's contents and run in Preview mode too.
"""
from __future__ import annotations

import datetime as dt
import re
import time
from pathlib import Path

from gi.repository import GLib, Gtk

from ..common import BadInput, Ctx, tilde
from .app import (KIND_ICONS, Page, UndoPage, card_kind, card_volume, fmt_bytes, note, plural, result_messages,
                  spinner_row)
from . import mtphelp
from .widgets import (ActionBar, ActionRow, BoxedList, Group, ListView, button, clear, cls, entry, esc, hbox, icon,
                      is_dark, label, mono_text, pill, scrolled, set_kind, vbox)

FS_NAMES = {"vfat": "FAT32", "exfat": "exFAT", "ntfs": "NTFS", "ext4": "ext4", "btrfs": "Btrfs", "": "no filesystem"}
KIND_WORDS = {"photo": ("photo", "photos", "image-x-generic-symbolic"), "raw": ("RAW file", "RAW files",
              "image-x-generic-symbolic"), "video": ("video", "videos", "video-x-generic-symbolic"),
              "audio": ("audio file", "audio files", "audio-x-generic-symbolic"),
              "sidecar": ("sidecar", "sidecars", "text-x-generic-symbolic"),
              "other": ("other file", "other files", "text-x-generic-symbolic")}
LAYOUTS = ("{year}/{year}-{month}-{day}", "{year}/{month}", "{camera}/{year}-{month}-{day}",
           "{year}/{year}-{month}-{day}/{kind}", "{source}/{year}-{month}-{day}")


def row_with(*widgets) -> Gtk.ListBoxRow:
    """A plain boxed-list row holding arbitrary widgets (a level bar, a progress bar)."""
    r = Gtk.ListBoxRow(activatable=False, selectable=False)
    r.add(cls(vbox(*widgets, spacing=8), "pk-row"))
    return r


def switch_row(title, sub, active=False, on_change=None, prefix=None):
    sw = Gtk.Switch(active=active, valign=Gtk.Align.CENTER)
    if on_change:
        sw.connect("notify::active", lambda *_: on_change(sw.get_active()))
    return ActionRow(title, sub, suffix=[sw], prefix=prefix), sw


def facts(group: Group, rows):
    """Fill a Group with (title, value[, icon]) rows, skipping empty values."""
    group.clear()
    for r in rows:
        title, value, ic = (tuple(r) + (None,))[:3]
        if value not in (None, ""):
            group.add_row(ActionRow(title, str(value), prefix=ic, selectable_sub=True))


def parse_offset(text: str) -> int:
    """"+1:30", "-0:05", "2", "" -> seconds (hours[:minutes])."""
    t = (text or "").strip().replace(" ", "")
    if not t:
        return 0
    m = re.match(r"^([+-]?)(\d{1,3})(?::(\d\d))?$", t)
    if not m or (m[3] and int(m[3]) > 59):
        raise BadInput(f"clock offset {text!r}: use hours or hours:minutes, e.g. +1:00 or -0:05")
    secs = int(m[2]) * 3600 + int(m[3] or 0) * 60
    return -secs if m[1] == "-" else secs


# ---- import settings, sources and jobs shared by the Import page and automatic imports ----------------------
AUTO_TITLE = "Import automatically when this is connected"
MERGE_SUB = ("Joins GX01…, GX02… into one -merged file, losslessly with ffmpeg. The chapters stay; recordings with a "
             "missing chapter are left alone.")
ALL_KINDS = ("photo", "raw", "video", "audio")


def default_library() -> str:
    return GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_PICTURES) or str(Path.home() / "Pictures")


def import_settings(app) -> dict:
    """The import settings last used on the Import page (remembered in gui.json): library, layout, kinds, proxies."""
    cfg = app.cfg
    kinds = cfg.get("kinds")
    return {"library": str(Path(cfg.get("library") or default_library()).expanduser()), "layout": cfg.get("layout") or LAYOUTS[0],
            "kinds": [k for k in kinds if k in ALL_KINDS] or None if isinstance(kinds, list) else None,
            "proxies": bool(cfg.get("proxies")), "merge_chapters": bool(cfg.get("merge_chapters")),
            "gpx": bool(cfg.get("gpx"))}


def library_for(app, kind, thing) -> str:
    """The library a device imports into: its automatic import's, else the Import page's."""
    from ..automation import automations
    rule = automations.rule_for(kind, automations.device_id(kind, thing))
    if rule and automations.is_simple_import(rule) and rule["tasks"][0].get("dest"):
        return rule["tasks"][0]["dest"]
    return import_settings(app)["library"]


def plan_kinds(kinds) -> list | None:
    """Ticked media kinds -> media.plan_import's kinds (None = everything; sidecars ride along)."""
    kinds = [k for k in kinds or () if k in ALL_KINDS]
    return None if not kinds or len(kinds) == len(ALL_KINDS) else kinds + ["sidecar"]


def device_ident(kind, thing) -> str:
    """The window's own id of a card / camera / GoPro (drive path, camera id, address): the job lock key."""
    return thing["drive"] if kind == "card" else thing.id if kind == "camera" else thing["address"]


def source_maker(app, kind, thing, proxies=False):
    """make(ctx) -> the MediaSource for that device, built inside the worker / job (cameras mount, GoPros answer
    HTTP). Works for any connected device, not only the one on show (automatic imports)."""
    addr = thing.get("address") if kind == "gopro" else None

    def make(ctx):
        if kind == "card":
            from ..devices import storage
            v = card_volume(thing)
            if not v or not v.get("mounts"):
                raise BadInput("Mount the card first (Overview › Mount)")
            return storage.StorageSource.from_volume(v, thing)
        if kind == "camera":
            from ..devices import camera
            return camera.CameraSource.from_device(thing, ctx)
        from ..devices import gopro
        return gopro.GoProSource(gopro.GoPro(addr, ctx), include_proxies=proxies, ctx=ctx)
    return make


def import_runner(make, o, *, delete=False, confirm=False, progress=None):
    """run(ctx) for a job: plan with the options o (library, layout, since, kinds, clock_offset), then import."""
    from ..library import media

    def run(ctx):
        src = make(ctx)
        plan = media.plan_import(src, o["library"], layout=o["layout"], since=o.get("since"), kinds=o.get("kinds"),
                                 clock_offset=o.get("clock_offset") or 0)
        s = plan.summary()
        ctx.log(f"plan: {s['copy']} new ({fmt_bytes(s['copy_bytes'])}), {s['duplicate'] + s['imported']} already in "
                f"the library ({s['imported']} imported before, {s['duplicate']} identical to files there)")
        res = media.run_import(plan, ctx, verify=o.get("verify", True), delete_after=delete, confirm_delete=confirm,
                               progress=progress)
        if (o.get("merge_chapters") or o.get("gpx")) and not ctx.cancelled():
            res["after"] = after_import(o, plan, res, ctx)
            res["problems"] = [r["error"] for r in res["after"]["merges"] if r.get("status") == "failed"]
        return res
    return run


# ---- GoPro follow-up steps: join chapters (chapters.py), GPS tracks (gpmf.py) ------------------------------------
def log_merges(ctx, results):
    """One line per recording: merged / skipped with the reason / failed / stopped."""
    for r in results:
        st, name = r.get("status"), r.get("recording", "?")
        if st == "merged":
            ctx.log(f"  merged {name} -> {r.get('output')}")
        elif st == "skipped":
            ctx.log(f"  not merged {name}: {r.get('error')}")
        elif st == "failed":
            ctx.log(f"  merge FAILED {name}: {r.get('error')}")
        elif st == "cancelled":
            ctx.log(f"  merge of {name} stopped; nothing was written")


def log_gpx(ctx, results):
    """One line per recording: GPX written / would be written / no GPS (why) / already there / unreadable."""
    for r in results:
        st, name = r.get("status"), r.get("recording", "?")
        if st == "written":
            n = (r.get("summary") or {}).get("points")
            ctx.log(f"  GPX written for {name}: {r.get('gpx')}" + (f" ({n} points)" if n else ""))
        elif st == "dry-run":
            pass                                          # export_recording logged "[dry-run] would write ..."
        elif st in ("no-gps", "no-telemetry", "no-fix"):
            ctx.log(f"  no GPS track for {name}: {r.get('message')}")
        elif st == "exists":
            ctx.log(f"  GPX for {name} not written: {r.get('message')}")
        else:
            ctx.log(f"  couldn't read GPS from {name}: {r.get('message')}")


def after_text(after, dry=False) -> str:
    """'joined 1 split recording, saved 2 GPS tracks' (or 'would ...') for a toast; '' if nothing to say."""
    if not after:
        return ""
    m, g = after.get("merges") or [], after.get("gpx") or []
    st = lambda rs, *k: sum(r.get("status") in k for r in rs)
    if dry:
        parts = [f"would join {plural(st(m, 'dry-run'), 'split recording')}" if st(m, "dry-run") else "",
                 f"would save {plural(st(g, 'dry-run'), 'GPS track')}" if st(g, "dry-run") else ""]
    else:
        parts = [f"joined {plural(st(m, 'merged'), 'split recording')}" if st(m, "merged") else "",
                 f"saved {plural(st(g, 'written'), 'GPS track')}" if st(g, "written") else ""]
    parts += [f"{st(m, 'skipped')} not joined (see the log)" if st(m, "skipped") else "",
              f"{st(m, 'failed')} merge(s) failed" if st(m, "failed") else "",
              f"{st(g, 'no-gps', 'no-telemetry', 'no-fix')} without GPS" if st(g, "no-gps", "no-telemetry", "no-fix")
              else ""]
    return ", ".join(x for x in parts if x)


def ffmpeg_missing() -> str:
    """chapters.install_hint() when ffmpeg or ffprobe can't be found (merging needs both), else ''."""
    from ..library import chapters
    return "" if all(chapters.find_ffmpeg()) else chapters.install_hint()


def has_gopro_videos(names) -> bool:
    from ..library import chapters
    return any(chapters.parse_name(n) for n in names)


def _merge_progress(ctx):
    last = [0.0]

    def cb(plan, st):
        if time.monotonic() - last[0] > 5 or st.get("done"):
            last[0] = time.monotonic()
            ctx.log(f"  merging {plan.recording.name}: {int(st.get('fraction', 0) * 100)}%")
    return cb


def after_import(o, plan, res, ctx) -> dict:
    """The import's follow-up steps, on the newly imported GoPro videos only: join split recordings, then save a GPX
    per recording. Preview: works out what would happen from the files on a card (the ffmpeg command, the GPX files
    that would be written) and writes nothing; from a camera or GoPro (nothing local to read) it lists the
    recordings. Never raises for one recording."""
    from ..library import chapters, gpmf
    out = {"merges": [], "gpx": []}
    lib = plan.library
    if ctx.dry_run:
        copies = [e for e in plan.entries if e.action == "copy" and chapters.parse_name(e.item.name)]
        if not copies:
            ctx.log("after import: no new GoPro videos")
            return out
        local = getattr(plan.source, "local_path", None)
        src = {}
        for e in copies:
            p = local(e.item) if callable(local) else None
            src[Path(p) if p else lib / e.target] = lib / e.target
        recs = chapters.group(src)
        if o.get("merge_chapters"):
            ctx.log("after import: join split recordings")
            for rec in recs:
                if ctx.cancelled():
                    break
                if len(rec.chapters) < 2 and not rec.missing:
                    continue
                tdir = src[rec.chapters[0].path].parent
                if not callable(local):
                    ctx.log(f"[dry-run] would merge {rec.name} ({plural(len(rec.chapters), 'chapter')}) into "
                            f"{tdir / rec.merged_name} after copying (the ffmpeg command is worked out from the copies)")
                    continue
                mp = chapters.plan_merge(rec)          # reads the card's chapters (ffprobe, read-only)
                mp.problems = [x for x in mp.problems if "already exists" not in x]
                if (tdir / rec.merged_name).exists():
                    mp.problems.append(f"{tdir / rec.merged_name} already exists")
                if not mp.problems and mp.cmd:          # the command as it will run: on the copies, in the library
                    mp.inputs = [src[q] for q in mp.inputs]
                    mp.output = tdir / rec.merged_name
                    mp.concat_list = tdir / f".{Path(rec.merged_name).stem}.concat.txt"
                    chapters.build_command(mp)
                if mp.problems:
                    ctx.log(f"  would not merge {rec.name}: {'; '.join(mp.problems)}")
                    out["merges"].append({"recording": rec.name, "status": "skipped", "error": "; ".join(mp.problems)})
                    continue
                ctx.log(f"[dry-run] would merge {rec.name} ({plural(len(rec.chapters), 'chapter')}, "
                        f"{fmt_bytes(rec.size)}) into {mp.output}:")
                ctx.log(f"[dry-run] {mp.command_text()}")
                out["merges"].append({"recording": rec.name, "status": "dry-run", "cmd": mp.command_text(),
                                      "output": str(mp.output)})
        if o.get("gpx") and not ctx.cancelled():
            ctx.log("after import: GPS tracks")
            for rec in recs:
                if ctx.cancelled():
                    break
                files = [c.path for c in rec.chapters]
                target = src[files[0]].parent / (src[files[0]].stem + ".gpx")
                if not callable(local):
                    ctx.log(f"[dry-run] would read GPS from {rec.name} after copying and write {target} if it has any")
                    continue
                try:
                    r = gpmf.export_recording(files, target, hilights=True, name=rec.name, ctx=ctx)
                except (OSError, BadInput) as e:
                    r = {"recording": rec.name, "status": "error", "message": str(e)}
                out["gpx"].append(r)
            log_gpx(ctx, out["gpx"])
        return out
    vids = [Path(p) for p in res.get("copied_paths") or [] if chapters.parse_name(Path(p).name)]
    if not vids:
        ctx.log("after import: no new GoPro videos")
        return out
    if o.get("merge_chapters"):
        ctx.log("after import: join split recordings")
        plans = chapters.plan_merges(vids)
        if not plans:
            ctx.log("  no split recordings among the new videos")
        out["merges"] = chapters.merge_all(plans, ctx, progress=_merge_progress(ctx))
        log_merges(ctx, out["merges"])
    if o.get("gpx") and not ctx.cancelled():
        ctx.log("after import: GPS tracks")
        out["gpx"] = gpmf.export_gpx_for(vids, hilights=True, ctx=ctx)
        log_gpx(ctx, out["gpx"])
    return out


def start_auto_import(app, ident, kind, thing, rule):
    """Start the automatic import of one device as a regular job (never delete-after), with a toast to stop it."""
    from ..library import autoimport
    task = (rule.get("tasks") or [{}])[0]
    o = autoimport.job_options(task, import_settings(app))
    o["kinds"] = plan_kinds(o.get("kinds"))
    name = app.thing_text(kind, thing)[0]
    dry = app.dry
    dev = device_ident(kind, thing)

    def done(sm):
        r = sm.get("result") if isinstance(sm.get("result"), dict) else {}
        if sm["state"] == "cancelled" or r.get("cancelled"):
            app.toast(f"Stopped importing from {name}. Files already copied stay; the next import carries on.")
        elif sm["state"] == "failed":
            reason = mtphelp.mtp_trouble(sm.get("error")) if kind == "camera" else None
            if reason:
                app.transfer_trouble[dev] = reason
            app.toast(f"Couldn't import from {name}: {(sm.get('error') or '').splitlines()[0] if sm.get('error') else ''}"
                      + (" · open its Import page for faster ways" if reason else ""), True)
        elif r.get("dry_run"):
            n = len(r.get("would_copy") or [])
            extra = after_text(r.get("after"), True)
            app.toast(f"Preview: {plural(n, 'new file')} on {name} would be imported" + (f", then {extra}" if extra
                      else "") + ". Nothing was copied; turn on Live to import.")
        else:
            extra = after_text(r.get("after"))
            app.toast(f"Imported {plural(r.get('copied', 0), 'new file')} from {name} automatically"
                      + (f", {len(r['failed'])} failed" if r.get("failed") else "") + (f"; {extra}" if extra else "")
                      + ".", bool(r.get("failed") or r.get("problems")))
        app.mark_stale(ImportPage, CardOverviewPage, CameraOverviewPage, GoProOverviewPage)
    job = app.run_job(f"Import from {name} (automatic)", import_runner(source_maker(app, kind, thing, o.get("proxies")),
                                                                         o), kind="import", serial=f"{kind}:{dev}",
                      on_done=done)
    app.toast(("Preview: checking what would be imported from " if dry else "Importing from ") + f"{name} automatically",
              action=("Stop", job.stop))
    return job


def adb_phone(app):
    """(serial, name) of a phone adb can use right now, or None."""
    d = next((d for d in app.devices if d.get("usable", d.get("state") == "device")), None)
    return (d["serial"], app.device_name(d["serial"]) or d["serial"]) if d else None


class HelpBar(Gtk.Box):
    """A non-blocking info bar for slow or failing file transfer from a camera or a phone in file-transfer mode:
    the faster routes and what to check. Hidden until show_for(); the close button hides it again."""

    def __init__(self, app):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        cls(self, "pk-note", "info")
        self.app, self.reason, self.phone = app, None, None
        self.title = label("", css="pk-group-title", wrap=True)
        self.lines = vbox(spacing=4)
        self.files_btn = button("Open the phone's Files page", self._files)
        close = button("", self.dismiss, icon="window-close-symbolic", flat=True, tooltip="Hide")
        head = hbox(icon("dialog-information-symbolic"), spacing=10)
        head.pack_start(self.title, True, True, 0)
        head.pack_end(close, False, False, 0)
        self.btns = hbox(self.files_btn, spacing=8)
        for w in (head, self.lines, self.btns):
            self.pack_start(w, False, False, 0)
        self.set_no_show_all(True)

    def show_for(self, device_kind: str, reason: str):
        self.reason, self.phone = reason, adb_phone(self.app)
        heading, lines = mtphelp.help_lines(device_kind, reason, self.phone[1] if self.phone else "")
        self.title.set_text(heading)
        clear(self.lines)
        for ln in lines:
            self.lines.pack_start(label("•  " + ln, wrap=True, max_chars=90), False, False, 0)
        self.set_no_show_all(False)
        self.show_all()
        self.btns.set_visible(bool(self.phone) and device_kind in ("phone", "mtp"))

    def dismiss(self):
        self.reason = None
        self.hide()

    def _files(self):
        from .app import FilesPage
        if self.phone:
            self.app.select("phone", self.phone[0])
            self.app.goto(FilesPage)


class ImportGroup(Group):
    """On a card / camera / GoPro page: how much is new since the last import, and the auto-import switch."""

    def __init__(self, page):
        self.page, self.app, self._sync = page, page.app, False
        self.count_row = ActionRow("New since the last import", "", prefix="folder-download-symbolic",
                                   suffix=[button("Import…", lambda: self.app.goto(ImportPage))])
        self.count_row.set_no_show_all(True)
        self.auto_row, self.auto_sw, self.auto_lbl = auto_row(self._toggled)
        super().__init__("Import", "", self.count_row, self.auto_row)

    def sync(self):
        auto_sync(self.app, self.auto_row, self.auto_sw, self.auto_lbl, self)

    def _toggled(self, on):
        if not self._sync:
            auto_toggle(self.app, on)

    def show_count(self, c):
        """c: media.count_new(), or None to hide the row."""
        if not c:
            self.count_row.hide()
            return
        if c["new"]:
            title = f"{c['new']} new since the last import" if c["imported"] else \
                f"{c['new']} new: nothing imported from it yet"
        else:
            title = "Nothing new since the last import"
        self.count_row.set_title(title)
        self.count_row.set_subtitle(f"{fmt_bytes(c['new_bytes'])} to copy into {tilde(c['library'])}" if c["new"] else
                                    f"Everything is already in {c['library']}")
        self.count_row.set_no_show_all(False)
        self.count_row.show_all()


def auto_row(on_change):
    """(row, switch, "Automation: N tasks" pill) for the auto-import setting."""
    sw = Gtk.Switch(valign=Gtk.Align.CENTER)
    sw.connect("notify::active", lambda *_: on_change(sw.get_active()))
    tag = pill("", "info")
    tag.set_no_show_all(True)
    return ActionRow(AUTO_TITLE, "", prefix="emblem-synchronizing-symbolic", suffix=[tag, sw]), sw, tag


def auto_sync(app, row, sw, tag, holder):
    """Show the auto-import state of the device on show: the switch (with where the copies go), "Handled by the
    background service", or "Automation: N tasks" for a rule with more than one import (left alone here)."""
    from ..automation import automations
    kind, thing = app.kind, app.current()
    dev = automations.device_id(kind, thing) if kind in ("card", "camera", "gopro") else ""
    rule = automations.rule_for(kind, dev) if dev else None
    holder._sync = True
    try:
        complex_rule = rule is not None and rule.get("tasks") and not automations.is_simple_import(rule)
        on = bool(rule and rule.get("enabled", True) and not complex_rule)
        sw.set_active(on)
        sw.set_visible(not complex_rule)
        sw.set_sensitive(bool(dev))
        tag.set_visible(bool(complex_rule))
        if complex_rule:
            n = len(rule.get("tasks") or [])
            tag.set_text(f"Automation: {n} tasks")
            row.set_subtitle(f"Automation: {n} tasks (edit in Automations)")
        elif not on:
            row.set_subtitle("Off: nothing happens when it's plugged in. On: new photos and videos are copied with the "
                             "Import page's settings. Nothing is ever deleted from it.")
        else:
            s = automations.task_settings(rule["tasks"][0])
            row.set_subtitle(f"On: new photos and videos go to {s['library'] or 'your library'} when it's connected"
                             + ". Nothing is ever deleted from it."
                             + (" Handled by the background service." if automations.daemon_running() else "")
                             + (" Automations are paused." if automations.load().get("paused") else ""))
    finally:
        holder._sync = False


def auto_toggle(app, on):
    from ..library import autoimport
    from ..automation import automations
    kind, thing = app.kind, app.current()
    dev = automations.device_id(kind, thing) if thing is not None else ""
    if not dev:
        return app.toast("This device doesn't report a serial number, so it can't be recognised next time", True)
    name = app.thing_text(kind, thing)[0]
    try:
        automations.set_simple_import(kind, dev, name, import_settings(app) if on else None, on)
    except OSError as e:
        app.toast(f"Couldn't save the setting: {e}", True)
    if on:
        app.auto.mark_done(autoimport.identity(kind, thing))       # this connection: no import; the next one
        app.toast(f"{name} will be imported automatically the next time it's connected")
    app.auto_changed()


def nav_groups(app):
    """Sidebar sections for the kind of device on show (phones use gui.PAGES / gui.GROUPS)."""
    if app.kind == "card":
        d = app.current("card")
        head = "USB DRIVE" if d and card_kind(d) == "drive" else "SD CARD"
        return [(head, [CardOverviewPage, ImportPage, CardHealthPage, CardFormatPage]), ("MORE", [UndoPage])]
    if app.kind == "camera":
        c = app.current("camera")
        if c is None or c.kind == "camera":
            return [("CAMERA", [CameraOverviewPage, ImportPage, CameraSettingsPage]), ("MORE", [UndoPage])]
        head = {"phone": "PHONE · FILES", "gopro": "GOPRO · FILES"}.get(c.kind, "MEDIA DEVICE")
        return [(head, [CameraOverviewPage, ImportPage]), ("MORE", [UndoPage])]
    return [("GOPRO", [GoProOverviewPage, ImportPage, GoProSettingsPage, GoProToolsPage]), ("MORE", [UndoPage])]


class DevicePage(Page):
    """A page about the card / camera / GoPro on show. kind "" = whichever it is (the Import page)."""
    kind = ""
    needs_device = False
    group = "DEVICE"

    def device(self):
        if self.app.kind == "phone" or (self.kind and self.app.kind != self.kind):
            return None
        return self.app.current()

    def activate(self):
        if self.device() is None:
            self._show_in_empty(self.app.gone_page())
            return
        self._show_main()

    def lock(self) -> str:
        """Job lock key: one change at a time per device."""
        return f"{self.app.kind}:{self.app._ident(self.app.kind)}"

    def job(self, title, fn, *, kind="device", dry=None, on_done=None):
        return self.app.run_job(title, fn, kind=kind, serial=self.lock(), dry=dry, on_done=on_done)


# ---- SD cards and USB drives ------------------------------------------------------------------------------
class CardOverviewPage(DevicePage):
    title, icon, kind = "Overview", "media-flash-symbolic", "card"
    subtitle = ""

    def build(self):
        from ..devices import storage                                            # noqa: F401 (imported for the page)
        self.summary_data = None
        self.mount_btn = button("Mount", self._mount, tooltip="Make its files available (not a change to the card)")
        self.open_btn = button("Open folder", self._open)
        self.eject_btn = button("Eject", self._eject, style="suggested-action",
                                tooltip="Unmount and eject, so it is safe to take out")
        self.facts = Group("This card")
        self.use_lbl = label("", markup=True)
        self.use_bar = Gtk.LevelBar(min_value=0, max_value=1)
        self.use_bar.set_mode(Gtk.LevelBarMode.CONTINUOUS)
        self.space = Group("Space", "", row_with(self.use_lbl, self.use_bar))
        self.contents = Group("Photos and videos")
        self.guard = note("Only removable cards and USB drives are ever listed. The disk this computer runs from is "
                          "never offered, and Format and Restore check that again right before they start.", "info")
        self.imp = ImportGroup(self)
        return self.layout(self.facts, self.space, self.contents, self.imp, self.guard,
                           actions=[self.open_btn, self.mount_btn, self.eject_btn])

    def refresh(self):
        from ..devices import storage
        d = self.device()
        v = card_volume(d)
        name, sub, _ic = self.app.thing_text("card", d)
        self.facts.set_title("This drive" if card_kind(d) == "drive" else "This card")
        self.head_title.set_text(name)
        self.head_sub.set_text(" · ".join(x for x in (d["label"], f"{d['vendor']} {d['model']}".strip()) if x))
        mounted = (v or {}).get("mounts") or []
        fs = v and (FS_NAMES.get(v["fstype"], v["fstype"]) + (f" {v['version']}" if v.get("version") else ""))
        facts(self.facts, [("Label", (v or {}).get("label") or "(no label)", "tag-symbolic"),
                           ("Capacity", f"{fmt_bytes(d['size'])} ({d['size']:,} bytes)", "drive-harddisk-symbolic"),
                           ("Filesystem", fs or "none: format it to use it", "folder-symbolic"),
                           ("Device", f"{d['device']} · {d['bus'] or 'unknown bus'}"
                            + (f" · {d['partition_table'].upper()} partition table" if d.get("partition_table") else ""),
                            KIND_ICONS[card_kind(d)]),
                           ("Mounted at", tilde(mounted[0]) if mounted else "not mounted", "folder-open-symbolic"),
                           ("Lock switch", "on: read-only" if d.get("read_only") else "", "changes-prevent-symbolic")])
        if len(d.get("volumes") or []) > 1:
            for x in d["volumes"]:
                self.facts.add_row(ActionRow(f"Partition {x.get('partition') or ''}: {x.get('label') or x['device']}",
                                             f"{FS_NAMES.get(x['fstype'], x['fstype'])} · {fmt_bytes(x['size'])}"
                                             + (f" · {x['mounts'][0]}" if x.get("mounts") else ""),
                                             prefix="drive-multidisk-symbolic"))
        self.mount_btn.set_visible(bool(v) and not mounted)
        self.open_btn.set_visible(bool(mounted))
        self.contents.clear()
        self.imp.sync()
        self.imp.show_count(None)
        if not mounted:
            self.use_lbl.set_text("Mount it to see how full it is and what's on it.")
            self.use_bar.set_value(0)
            self.contents.add_row(ActionRow("Not mounted", "Press Mount (top right) to read its files.",
                                            prefix="dialog-information-symbolic"))
            return
        self.contents.add_row(ActionRow("Reading the card…", prefix=Gtk.Spinner(active=True)))
        mp = mounted[0]
        lib = library_for(self.app, "card", d)

        def work():
            from ..library import media
            src = storage.StorageSource.from_volume(v, d)
            items = list(src.list_media())
            return storage.usage(mp), storage.card_summary(mp, items), media.count_new(items, src.id, lib)
        self.app.bg(work, self._show,
                    lambda e: (self.contents.clear(), self.contents.add_row(
                        ActionRow("Couldn't read the card", str(e), prefix="dialog-error-symbolic"))))

    def _show(self, r):
        u, cs, cn = r
        self.summary_data = cs
        self.imp.show_count(cn if cs["files"] else None)
        frac = u["used"] / u["total"] if u["total"] else 0
        self.use_bar.set_value(frac)
        set_kind(self.use_bar, "bad" if frac > 0.95 else "warn" if frac > 0.85 else None, ("warn", "bad"))
        self.use_lbl.set_markup(f"<b>{fmt_bytes(u['used'])}</b> used of {fmt_bytes(u['total'])} · "
                                f"{fmt_bytes(u['free'])} free" + (" · <b>read-only</b> (is the lock switch on?)"
                                                                 if u["read_only"] else ""))
        g = self.contents
        g.clear()
        g.set_description(f"{plural(cs['files'], 'file')} · {fmt_bytes(cs['bytes'])}" if cs["files"] else "")
        if not cs["files"]:
            g.add_row(ActionRow("No photos or videos", "It has camera folders, but they're empty." if cs["camera_card"]
                                else "No DCIM folder: this doesn't look like a camera card.",
                                prefix="dialog-information-symbolic"))
            return
        for k in ("photo", "raw", "video", "audio", "sidecar", "other"):
            n = cs["counts"].get(k)
            if n:
                one, many, ic = KIND_WORDS[k]
                g.add_row(ActionRow(plural(n, one, many), fmt_bytes(cs["sizes"].get(k, 0)), prefix=ic))
        if cs.get("first"):
            first, last = cs["first"][:10], cs["last"][:10]
            g.add_row(ActionRow("Taken", f"on {first}" if first == last else f"between {first} and {last}",
                                prefix="x-office-calendar-symbolic"))
        if cs.get("camera_card"):
            what = cs.get("camera_hint") or "a camera"
            extra = [x for x, on in (("AVCHD", cs.get("avchd")), ("XAVC", cs.get("xavc")), ("print orders (MISC)",
                                                                                          cs.get("misc"))) if on]
            g.add_row(ActionRow(f"Camera card from {what}", "Folders: " + ", ".join(cs["dcf_folders"][:8] + extra),
                                prefix="camera-photo-symbolic"))

    def _mount(self):
        from ..devices import storage
        v = card_volume(self.device())
        self.job(f"Mount {v.get('label') or v['device']}", lambda ctx: {"mount_point": storage.mount(ctx, v["block"])},
                 kind="storage", dry=False, on_done=lambda _sm: self.app.scan_cards())

    def _open(self):
        v = card_volume(self.device())
        if v and v.get("mounts"):
            self.app.open_path(v["mounts"][0])

    def _eject(self):
        from ..devices import storage
        d = self.device()
        name = self.app.thing_text("card", d)[0]
        if not self.app.ask(f"Eject {name}?", "Every volume on it is unmounted, then it's ejected (cards) or powered "
                            "off (USB drives), so it's safe to take out. Nothing on it changes, so this runs in "
                            "Preview mode too.", ok="Eject", show_dry=False):
            return
        self.job(f"Eject {name}", lambda ctx: storage.eject(ctx, d["drive"]), kind="storage", dry=False,
                 on_done=lambda sm: (sm["state"] == "done" and self.app.toast(f"{name} can be taken out now"),
                                     self.app.scan_cards()))


class CardHealthPage(DevicePage):
    title, icon, kind = "Health", "emblem-ok-symbolic", "card"
    subtitle = "Check the filesystem for errors, and find out whether the card really holds what it claims."
    LIMITS = (("all", "All free space (most reliable)"), ("1", "Quick check: 1 GB"), ("8", "8 GB"))

    def build(self):
        from ..devices import storage
        self.check_btn = button("Check", self._check)
        self.check_row = ActionRow("Check for errors", "Reads the filesystem without repairing anything. The card is "
                                   "unmounted first (a mounted filesystem changes under the checker).",
                                   prefix="system-search-symbolic", suffix=[self.check_btn])
        self.check_result = vbox(spacing=6)
        fsg = Group("Filesystem check", "", self.check_row)
        self.repair_btn = None
        if callable(getattr(storage, "repair_filesystem", None)):     # macOS and Windows backends
            self.repair_btn = button("Repair…", self._repair, style="destructive-action")
            fsg.add_row(ActionRow("Repair errors", "Fixes the filesystem (diskutil repairVolume on macOS, Repair-Volume on "
                              "Windows). It can change or drop damaged files, so copy what you can first.",
                              prefix="emblem-system-symbolic", suffix=[self.repair_btn]))
        self.optin = Gtk.CheckButton(label="I understand: write test files to fill this card, then read them back")
        self.optin.connect("toggled", lambda *_: self._gate())
        self.limit = Gtk.ComboBoxText()
        for k, t in self.LIMITS:
            self.limit.append(k, t)
        self.limit.set_active_id("all")
        self.cap_btn = button("Start test", self._capacity, style="suggested-action")
        self.cap_result = vbox(spacing=6)
        capg = Group("Real capacity test", "Fake or failing cards claim more space than they have and silently lose "
                     "photos once they fill up. This writes a known pattern, reads it back and compares.",
                     ActionRow("How much to test", "Existing files are never touched", prefix="drive-harddisk-symbolic",
                               suffix=[self.limit]))
        self.warning = note(storage.CAPACITY_WARNING)
        return self.layout(fsg, self.check_result, capg, self.warning, self.optin,
                           hbox(self.cap_btn, spacing=8), self.cap_result)

    def _gate(self):
        self.cap_btn.set_sensitive(self.optin.get_active())
        self.cap_btn.set_tooltip_text(None if self.optin.get_active() else "Tick the box above first")

    def refresh(self):
        from ..devices import storage
        self.optin.set_active(False)
        self._gate()
        v = card_volume(self.device())
        if self.repair_btn is not None:
            self.repair_btn.set_sensitive(bool(v))
        if not v:
            self.check_btn.set_sensitive(False)
            self.check_row.set_subtitle("No filesystem to check.")
            return

        def show(r):
            ok, util = r
            self.check_btn.set_sensitive(ok)
            self.check_btn.set_tooltip_text(None if ok else "Not available on this computer")
            if not ok:
                self.check_row.set_subtitle(f"Checking {FS_NAMES.get(v['fstype'], v['fstype'])} isn't available here"
                                            + (f": needs {util}" if util and " " not in util else "")
                                            + (". exFAT checks need exfatprogs (fsck.exfat)." if v["fstype"] == "exfat"
                                               else "."))
        self.app.bg(lambda: storage.can(storage.bus(), "CanCheck", v["fstype"]), show)

    def _check(self):
        from ..devices import storage
        d = self.device()
        v = card_volume(d)

        def done(sm):
            clear(self.check_result)
            r = sm.get("result") or {}
            if r.get("checked"):
                w = note("No errors found.", "info") if r.get("consistent") else note(
                    "The filesystem has errors. Copy your files off it, then format it (Format & image).", "bad")
            elif r.get("reason"):
                w = note(r["reason"])
            else:
                return
            self.check_result.pack_start(w, False, False, 0)
            self.check_result.show_all()
            self.app.scan_cards()
        self.job(f"Check {v.get('label') or v['device']}",
                 lambda ctx: storage.check_filesystem(ctx, v["block"], unmount_first=True), kind="storage",
                 on_done=done)

    def _repair(self):
        from ..devices import storage
        d = self.device()
        v = card_volume(d)
        if not v:
            return self.app.toast("No filesystem to repair", True)
        name = self.app.thing_text("card", d)[0]
        try:                                              # dry run: the exact steps, nothing touched
            pv = storage.repair_filesystem(Ctx(log=lambda m: None, dry_run=True), v["block"])
        except BadInput as e:
            return self.app.toast(str(e), True)
        items = [(f"Repair the filesystem on {name}", f"{d['label']} · {v.get('device') or d['device']}",
                  ("May change files", "warn"))]
        tok = CardFormatPage.token_dialog(self, f"Repair {name}?", "Damaged files can be changed or dropped while "
                                          "the filesystem is fixed. The card is unmounted first.", items,
                                          pv.get("steps") or [], pv.get("problems") or [], d["confirm_token"], "Repair")
        if tok is None:
            return

        def done(sm):
            r = sm.get("result") or {}
            clear(self.check_result)
            if "repaired" in r:
                self.check_result.pack_start(note("Repaired." if r["repaired"] else "The repair didn't finish: "
                                                  "see the log.", "info" if r["repaired"] else "bad"), False, False, 0)
                self.check_result.show_all()
            self.app.scan_cards()
        self.job(f"Repair {name}", lambda ctx: storage.repair_filesystem(ctx, v["block"], confirm=tok,
                                                                  expect=pv.get("card_id")),
                 kind="storage", on_done=done)

    def _capacity(self):
        from ..devices import storage
        if not self.optin.get_active():
            return self.app.toast("Tick the box first: the test fills the card", True)
        v = card_volume(self.device())
        if not v or not v.get("mounts"):
            return self.app.toast("Mount the card first (Overview › Mount)", True)
        mp = v["mounts"][0]
        lim = self.limit.get_active_id()
        limit = None if lim == "all" else int(lim) * 1000 ** 3

        def done(sm):
            clear(self.cap_result)
            r = sm.get("result") or {}
            if r.get("passed") is True:
                w = note(f"Passed: {fmt_bytes(r['ok'])} written and read back intact.", "info")
            elif r.get("passed") is False:
                w = note(f"Failed: {fmt_bytes(r['corrupted'])} corrupted, {fmt_bytes(r['overwritten'])} overwritten, "
                         f"{fmt_bytes(r['lost'])} lost. Don't trust this card with photos.", "bad")
            else:
                return
            self.cap_result.pack_start(w, False, False, 0)
            self.cap_result.show_all()
        self.job("Capacity test", lambda ctx: storage.capacity_test(ctx, mp, limit_bytes=limit), kind="storage",
                 on_done=done)


def restore_unsupported() -> str:
    """Why image restore is refused on this computer ('' where it works: Linux/UDisks)."""
    from ..devices import storage
    if getattr(storage, "BACKEND", "udisks") == "udisks":
        return ""
    impl = storage._backend_module(storage.BACKEND)
    return getattr(impl, "RESTORE_UNSUPPORTED", "") or "Restoring an image isn't supported on this computer."


def token_meaning() -> str:
    """What the confirm token is, in the dialog's words."""
    import sys
    if sys.platform == "darwin":
        return "the disk identifier, such as disk4: diskutil reports no serial number"
    return "its serial number, or its device when the reader reports none"


class CardFormatPage(DevicePage):
    title, icon, kind = "Format & image", "drive-harddisk-symbolic", "card"
    subtitle = "Erase and format, or save the whole card to an image file and write it back later."

    def build(self):
        self.label_e = entry("NO NAME", width=14)
        self.label_e.set_max_length(11)
        self.fs = Gtk.ComboBoxText()
        for k, t in (("auto", "Automatic"), ("exfat", "exFAT"), ("vfat", "FAT32")):
            self.fs.append(k, t)
        self.fs.set_active_id("auto")
        self.ptable_row, self.ptable = switch_row("New partition table", "Recommended: one partition, aligned like the "
                                                  "SD Association's formatter does it", True,
                                                  prefix="drive-multidisk-symbolic")
        self.fs_row = ActionRow("Filesystem", "Automatic: FAT32 up to 32 GB, exFAT above (what cameras expect)",
                                prefix="folder-symbolic", suffix=[self.fs])
        fmt = Group("Format", "Erases everything on the card. Cameras like a card formatted in the camera best; this is "
                    "the same layout.",
                    ActionRow("Label", "Up to 11 characters", prefix="tag-symbolic", suffix=[self.label_e]),
                    self.fs_row, self.ptable_row,
                    ActionRow("Format the card", "Shows exactly what will happen first",
                              prefix="edit-clear-all-symbolic", suffix=[button("Format…", self._format,
                                                                               style="destructive-action")]))
        self.compress_row, self.compress = switch_row("Compress the image", "gzip: smaller, slower", False,
                                                      prefix="package-x-generic-symbolic")
        img = Group("Image", "A byte-for-byte copy of the whole card, with a checksum, to keep or to clone onto "
                    "another card.", self.compress_row,
                    ActionRow("Back up to an image file", "Reads the card; nothing on it changes",
                              prefix="document-save-symbolic", suffix=[button("Back up…", self._backup)]),
                    self._restore_row())
        self.token_lbl = label("", css="pk-caption", wrap=True, selectable=True)
        guard = note("The system disk is never offered here: only removable cards and USB drives appear, and Format "
                     "and Restore re-check that right before they start. Both need the card's confirm token typed in.",
                     "info")
        return self.layout(guard, fmt, img, self.token_lbl)

    def _restore_row(self):
        """Linux: the Restore button. macOS / Windows refuse a restore, so the button is off and the row says why."""
        b = button("Restore…", self._restore, style="destructive-action")
        why = restore_unsupported()
        if why:
            b.set_sensitive(False)
            b.set_tooltip_text(why)
        self.restore_btn = b
        return ActionRow("Restore an image", why or "Erases the card and writes the image onto it",
                         prefix="document-revert-symbolic", suffix=[b])

    def refresh(self):
        d = self.device()
        name = self.app.thing_text("card", d)[0]
        self.head_title.set_text(f"Format & image: {name}")
        self.token_lbl.set_text(f"Confirm token for {d['label']} ({d['device']}): {d['confirm_token']}")

    def _opts(self):
        fs = self.fs.get_active_id()
        return {"label": self.label_e.get_text().strip(), "fstype": None if fs == "auto" else fs,
                "partition_table": self.ptable.get_active()}

    def token_dialog(self, title, text, items, steps, problems, token, ok):
        """The erase confirmation: what happens, the dry run's problems and exact steps, and (Live) the confirm
        token typed in before the button wakes up. Returns the typed token ("" in Preview) or None."""
        live = not self.app.dry
        ent = entry("type the confirm token", width=28)
        if live:
            box = vbox(label(f"Type this card's confirm token to go ahead: <b><tt>{esc(token)}</tt></b> "
                             f"({esc(token_meaning())}). This can't be undone.",
                             markup=True, wrap=True, max_chars=70), ent, spacing=6)
        else:
            box = vbox(label(f"Preview: nothing is erased. In Live mode you'll type the card's confirm token "
                             f"(<tt>{esc(token)}</tt>) here.", markup=True, wrap=True, max_chars=70), spacing=6)
        exp = Gtk.Expander(label="Show the exact steps")
        exp.add(cls(vbox(scrolled(mono_text("\n".join(steps)), max_h=160, vexpand=False), spacing=0), "pk-logframe"))
        box.pack_start(exp, False, False, 0)
        dlg = self.app.build_confirm(title, text, ok=ok, danger=True, items=items, notes=problems, extra=box)
        okb = dlg.get_widget_for_response(Gtk.ResponseType.OK)
        if live:
            okb.set_sensitive(False)
            ent.connect("changed", lambda e: okb.set_sensitive(e.get_text().strip() == token))
        dlg.token_entry, dlg.ok_button = ent, okb
        dlg.show_all()
        r = self.app.run_dialog(dlg)
        typed = ent.get_text().strip()
        dlg.destroy()
        if r != Gtk.ResponseType.OK or (live and typed != token):
            return None
        return typed

    def _format(self):
        from ..devices import storage
        d, o = self.device(), self._opts()
        name = self.app.thing_text("card", d)[0]
        lines = []
        try:                                              # the dry run: steps and problems, no bus changes at all
            pv = storage.format_card(Ctx(log=lines.append, dry_run=True), d["drive"], **o)
        except BadInput as e:
            return self.app.toast(str(e), True)
        fsn = FS_NAMES.get(pv["fstype"], pv["fstype"])
        items = [(f"Erase everything on {name}", f"{d['label']} · {d['device']}", ("Permanent", "bad")),
                 (f"Format as {fsn}" + (f", labelled {pv['label']}" if pv["label"] else ""),
                  "with a new partition table" if o["partition_table"] else "the volume only", None)]
        tok = self.token_dialog(f"Format {name}?", "Every photo, video and file on it is erased.", items, pv["steps"],
                                pv["problems"], d["confirm_token"], "Format")
        if tok is None:
            return
        self.job(f"Format {name}", lambda ctx: storage.format_card(ctx, d["drive"], confirm=tok,
                                                                       expect=pv.get("card_id"), **o),
                 kind="storage", on_done=lambda sm: (sm["dry_run"] or self.app.mark_stale(UndoPage),
                                                    self.app.scan_cards()))

    def _backup(self):
        from ..devices import storage
        d = self.device()
        name = self.app.thing_text("card", d)[0]
        gz = self.compress.get_active()
        dest = self.app.choose_path("Save the card image", save=True,
                                    name=f"{name}-{dt.date.today():%Y%m%d}.img" + (".gz" if gz else ""))
        if not dest:
            return
        self.job(f"Image of {name}", lambda ctx: storage.backup_image(ctx, d["drive"], dest, compress=gz),
                 kind="storage")

    def _restore(self):
        from ..devices import storage
        if restore_unsupported():
            return self.app.toast(restore_unsupported(), True)
        d = self.device()
        name = self.app.thing_text("card", d)[0]
        img = self.app.choose_path("Pick the image to write onto the card")
        if not img:
            return
        try:
            pv = storage.restore_image(Ctx(log=lambda m: None, dry_run=True), d["drive"], img)
        except BadInput as e:
            return self.app.toast(str(e), True)
        items = [(f"Erase everything on {name}", f"{d['label']} · {d['device']}", ("Permanent", "bad")),
                 (f"Write {Path(img).name}", fmt_bytes(pv["size"]) + ", then read it back to verify", None)]
        tok = self.token_dialog(f"Restore onto {name}?", "The card's current contents are replaced by the image.",
                                items, pv["steps"], pv.get("problems") or [], d["confirm_token"], "Restore")
        if tok is None:
            return
        self.job(f"Restore {Path(img).name} onto {name}",
                 lambda ctx: storage.restore_image(ctx, d["drive"], img, confirm=tok,
                                                           expect=pv.get("card_id")), kind="storage",
                 on_done=lambda sm: (sm["dry_run"] or self.app.mark_stale(UndoPage), self.app.scan_cards()))


# ---- cameras and MTP devices -----------------------------------------------------------------------------
class CameraOverviewPage(DevicePage):
    title, icon, kind = "Overview", "camera-photo-symbolic", "camera"

    def build(self):
        self.info = None
        self.facts = Group("This camera")
        self.stor = Group("Storage", "Cards or internal memory, with the space left")
        self.extra = vbox(spacing=8)
        self.release_btn = button("Release", self._release, tooltip="Let another program (or gphoto2) use it")
        self.release_btn.set_no_show_all(True)              # gvfs only: wpd and gphoto2 hold nothing between calls
        self.help_bar = HelpBar(self.app)
        self.imp = ImportGroup(self)
        return self.layout(self.help_bar, self.facts, self.stor, self.imp, self.extra, actions=[
            self.release_btn, button("Import…", lambda: self.app.goto(ImportPage), style="suggested-action")])

    def refresh(self):
        from ..devices import camera
        dev = self.device()
        self.head_title.set_text(dev.label)
        what = {"camera": "Camera", "phone": "Phone in file-transfer mode", "gopro": "GoPro in MTP mode",
                "mtp": "Media device"}.get(dev.kind, "Camera")
        self.head_sub.set_text(f"{what} · {dev.protocol.upper()} over USB")
        self.facts.set_title("This camera" if dev.kind == "camera" else "This device")
        facts(self.facts, [("Model", " ".join(x for x in (dev.manufacturer, dev.model) if x) or dev.label,
                            KIND_ICONS.get(dev.kind, "camera-photo-symbolic")),
                           ("Connection", f"USB {dev.usb_port.replace('usb:', 'port ')}".strip() + f" · {dev.protocol.upper()}",
                            "network-wired-symbolic"),
                           ("Serial number", dev.serial, "dialog-information-symbolic"),
                           ("USB id", f"{dev.vendor_id}:{dev.product_id}" if dev.vendor_id else "", None)])
        clear(self.extra)
        if dev.help:
            self.extra.pack_start(note(dev.help, "info"), False, False, 0)
        self.release_btn.set_visible(dev.backend == "gvfs")
        if dev.kind == "camera" and dev.backend != "wpd" and not camera.gphoto2_bin():
            self.extra.pack_start(note("Battery level, the camera clock and settings need the gphoto2 command: "
                                       f"{camera.gphoto2_install_hint()}. Importing works without it.", "info"),
                                  False, False, 0)
        self.extra.show_all()
        self.stor.clear()
        self.stor.add_row(ActionRow("Connecting…", prefix=Gtk.Spinner(active=True)))
        self.imp.sync()
        self.imp.show_count(None)
        reason = self.app.transfer_trouble.get(dev.id)
        if reason:
            self.help_bar.show_for(dev.kind, reason)
        else:
            self.help_bar.dismiss()

        def work():
            camera.mount(dev)                               # not a change to the camera: allowed in Preview
            return camera.camera_info(dev)
        self.app.bg(work, self._show, self._failed)

    def _failed(self, e):
        self.stor.clear()
        self.stor.add_row(ActionRow("Couldn't open it", str(e), prefix="dialog-error-symbolic", selectable_sub=True))
        dev, reason = self.device(), mtphelp.mtp_trouble(e)
        if reason and dev is not None:
            self.app.transfer_trouble[dev.id] = reason
            self.help_bar.show_for(dev.kind, reason)

    def _show(self, info):
        self.info = info
        self.stor.clear()
        for s in info.get("storages") or []:
            if s.get("error"):
                self.stor.add_row(ActionRow(s.get("name") or "Storage", s["error"], prefix="dialog-warning-symbolic"))
                continue
            free, size = s.get("free"), s.get("size")
            sub = (f"{fmt_bytes(free)} free of {fmt_bytes(size)}" if free is not None and size else
                   f"{fmt_bytes(free)} free" if free is not None else "free space not reported")
            self.stor.add_row(ActionRow(s.get("name") or "Card", sub + (" · read-only" if s.get("readonly") else ""),
                                        prefix="media-flash-symbolic"))
        if not info.get("storages"):
            self.stor.add_row(ActionRow("No storage reported", "Is a card in the camera?", prefix="dialog-information-symbolic"))
        if info.get("battery"):
            self.facts.add_row(ActionRow("Battery", str(info["battery"]), prefix="battery-good-symbolic"))
        dev = self.device()
        if dev is not None and dev.kind in ("camera", "gopro") and dev.backend == "gvfs":
            # cheap there; a phone over MTP lists slowly, and gphoto2 / WPD start a process per listing
            lib = library_for(self.app, "camera", dev)

            def count():
                from ..devices import camera
                from ..library import media
                src = camera.CameraSource.from_device(dev)
                return media.count_new(list(src.list_media()), src.id, lib)
            self.app.bg(count, lambda c: self.device() is dev and self.imp.show_count(c), lambda e: None)

    def _release(self):
        from ..devices import camera
        dev = self.device()
        self.app.bg(lambda: camera.unmount(dev), lambda _r: self.app.toast(f"Released {dev.label}"))


class CameraSettingsPage(DevicePage):
    title, icon, kind = "Camera settings", "emblem-system-symbolic", "camera"
    subtitle = "Set the camera's clock and read or change its settings through gphoto2."

    def build(self):
        from ..devices import camera
        self.has_gp = bool(camera.gphoto2_bin())
        self.clock_btn = button("Set clock", self._clock)
        self.read_btn = button("Read settings", self._read)
        clock = Group("Clock", "Photos get their dates from the camera clock; set it before a trip or after a battery "
                      "change.", ActionRow("Set the camera clock", "To this computer's time and time zone",
                                           prefix="preferences-system-time-symbolic", suffix=[self.clock_btn]))
        self.cfg_table = ListView(on_select=lambda keys: self._pick(keys), fill=False, max_h=320,
                                  empty=("Not read yet", "Read settings lists what the camera lets a computer change."))
        self.value = Gtk.ComboBoxText.new_with_entry()
        self.set_btn = button("Set", self._set)
        self.cur_row = ActionRow("Pick a setting", "", prefix="document-properties-symbolic",
                                 suffix=[self.value, self.set_btn])
        conf = Group("Settings", "Reading them releases the camera from the file manager for a moment.",
                     ActionRow("Camera settings", "Exposure, image quality, owner name…", prefix="emblem-system-symbolic",
                               suffix=[self.read_btn]))
        self.why = vbox(spacing=6)
        self._set_reason(self.unavailable())
        return self.layout(self.why, clock, conf, self.cfg_table.widget, BoxedList(self.cur_row))

    def unavailable(self) -> str:
        """Why the clock and settings can't be used for the camera on show ("" = they can). They go through gphoto2
        and its --port, which a Windows Portable Devices (wpd) device doesn't have."""
        from ..devices import camera
        dev = self.device()
        if dev is not None and dev.backend == "wpd":
            return ("The camera clock and settings go through gphoto2, and this camera is reached through Windows "
                    "Portable Devices, which doesn't offer them. Importing photos works.")
        if not self.has_gp:
            return f"Needs the gphoto2 command ({camera.gphoto2_install_hint()}). Importing photos works without it."
        if dev is not None and not dev.usb_port:
            return "gphoto2 can't tell which USB port this camera is on. Importing photos works."
        return ""

    def _set_reason(self, why: str):
        clear(self.why)
        if why:
            self.why.pack_start(note(why, "info"), False, False, 0)
            self.why.show_all()
        for w in (self.clock_btn, self.read_btn, self.value, self.set_btn):
            w.set_sensitive(not why)
            w.set_tooltip_text(why or None)

    def refresh(self):
        self._set_reason(self.unavailable())

    def _gp(self, ctx=None, dev=None):
        """gphoto2 for `dev`, taken on the GTK thread when the button was pressed (a job may start later, after
        another camera was picked)."""
        from ..devices import camera
        dev = dev or self.device()
        if dev is None:
            raise BadInput("the camera isn't connected any more")
        if dev.backend == "gvfs" and dev.mounted:
            camera.unmount(dev, ctx)                  # gvfs holds a mounted camera; gphoto2 needs it free
        return camera.GPhoto2(dev.usb_port, ctx)

    def _clock(self):
        dev = self.device()
        self.job("Set the camera clock", lambda ctx: {"entry": self._gp(ctx, dev).set_clock()}, kind="camera",
                 on_done=lambda sm: sm["dry_run"] or self.app.toast("Camera clock set"))

    def _read(self):
        self.cfg_table.set_rows([])
        dev = self.device()
        self.app.bg(lambda: self._gp(None, dev).list_config(), lambda names: self.device() is dev and self.cfg_table.set_rows(
            [{"key": n, "title": esc(n.rsplit("/", 1)[-1]), "subtitle": esc(n)} for n in names]),
            lambda e: self.app.toast(str(e), True))

    def _pick(self, keys):
        if not keys:
            return
        name, dev = keys[0], self.device()

        def show(c):
            if self.device() is not dev:                  # another camera was picked meanwhile
                return
            self.cur_row.set_title(c.get("label") or name)
            self.cur_row.set_subtitle(f"{name} · now {c.get('current', '?')}" + (" · read-only" if c.get("readonly")
                                                                                 else ""))
            self.value.remove_all()
            for ch in c.get("choices") or []:
                self.value.append(ch, ch)
            self.value.get_child().set_text(c.get("current", ""))
            self.set_btn.set_sensitive(not c.get("readonly"))
            self.picked = name
        self.app.bg(lambda: self._gp(None, dev).get_config(name), show, lambda e: self.app.toast(str(e), True))

    def _set(self):
        name = getattr(self, "picked", None)
        if not name:
            return self.app.toast("Pick a setting first")
        val, dev = self.value.get_child().get_text(), self.device()
        self.job(f"Camera setting {name}", lambda ctx: self._gp(ctx, dev).set_config(name, val), kind="camera")


# ---- GoPro ------------------------------------------------------------------------------------------------
class GoProOverviewPage(DevicePage):
    title, icon, kind = "Overview", "camera-video-symbolic", "gopro"

    def build(self):
        self.state = None
        self.status = Group("Status")
        self.about = Group("Camera")
        self.ka_row = ActionRow("Keep-alive", "", prefix="emblem-synchronizing-symbolic")
        self.conn = Group("Connection", "", self.ka_row)
        self.imp = ImportGroup(self)
        return self.layout(self.status, self.about, self.imp, self.conn,
                           actions=[button("", self._reload, icon="view-refresh-symbolic", tooltip="Read again"),
                                    button("Import…", lambda: self.app.goto(ImportPage), style="suggested-action")])

    def _reload(self):
        self.stale = True
        self.activate()

    def refresh(self):
        g = self.app.current("gopro")
        name = self.app.thing_text("gopro", g)[0]
        self.head_title.set_text(name)
        how = {"usb": "USB", "wifi": "Wi-Fi"}.get(g.get("via"), "the network")
        self.head_sub.set_text(f"Open GoPro over {how} · {g['address']}")
        self.status.clear()
        self.status.add_row(ActionRow("Reading the camera…", prefix=Gtk.Spinner(active=True)))
        cam = self.app.gp
        self.app.bg(cam.state, self._show, lambda e: (self.status.clear(), self.status.add_row(
            ActionRow("No answer", str(e), prefix="dialog-error-symbolic"))))
        self.keepalive_changed()
        self.imp.sync()
        self.imp.show_count(None)
        lib, addr = library_for(self.app, "gopro", g), g["address"]

        def count():
            from ..devices import gopro
            from ..library import media
            src = gopro.GoProSource(gopro.GoPro(addr))
            return media.count_new(src.list_media(), src.id, lib)
        self.app.bg(count, lambda c: self.app.gopro_addr == addr and self.imp.show_count(c), lambda e: None)

    def _show(self, st):
        self.state = st
        g = self.app.current("gopro") or {}
        bat = (f"{st['battery_pct']}%" if st.get("battery_pct") is not None else
               f"{st['battery_bars']} of 3 bars" if st.get("battery_bars") is not None else "unknown")
        if st.get("charging"):
            bat += " · charging"
        if st.get("battery_present") is False:
            bat = "no battery (running on USB power)"
        sd = st.get("sd_status") or "unknown"
        if st.get("sd_ok"):
            sd = " · ".join(x for x in (f"{fmt_bytes(st['sd_free_bytes'])} free" if st.get("sd_free_bytes") is not None
                                        else "OK", f"about {st['video_remaining_min']} min of video"
                                        if st.get("video_remaining_min") is not None else "",
                                        f"{st['videos']} videos, {st['photos']} photos" if st.get("videos") is not None
                                        else "") if x)
        busy = ("Recording" + (f" ({st['recording_s'] // 60}:{st['recording_s'] % 60:02d})" if st.get("recording_s")
                               else "") if st.get("recording") else "Busy" if st.get("busy") else "Ready")
        warn = [x for x, on in (("overheating", st.get("overheating")), ("too cold", st.get("cold"))) if on]
        facts(self.status, [("Battery", bat, "battery-good-symbolic"), ("SD card", sd, "media-flash-symbolic"),
                            ("State", busy + (" · " + ", ".join(warn) if warn else ""), "media-record-symbolic"
                             if st.get("recording") else "object-select-symbolic")])
        facts(self.about, [("Model", st.get("model") or "not reported (older model)", "camera-video-symbolic"),
                           ("Firmware", st.get("firmware"), "emblem-system-symbolic"),
                           ("Serial number", st.get("serial"), "dialog-information-symbolic"),
                           ("Camera Wi-Fi", st.get("ap_ssid") or st.get("ap_ssid_status"), "network-wireless-symbolic")])
        self.conn.clear()
        self.ka_row = ActionRow("Keep-alive", "", prefix="emblem-synchronizing-symbolic")
        via = g.get("via")
        facts(self.conn, [("Connected over", ("USB (GoPro Connect)" if via == "usb" else "Wi-Fi (camera's access point)"
                                              if via == "wifi" else "the network") + f" · {g.get('address', '')}",
                           "network-wired-symbolic" if via == "usb" else "network-wireless-symbolic"),
                          ("USB control", "on" if st.get("usb_controlled") else "", None),
                          ("Turbo transfer", "on" if st.get("turbo") else "", None)])
        self.conn.add_row(self.ka_row)
        self.keepalive_changed()

    def keepalive_changed(self):
        ok = self.app.keepalive_ok
        on = bool(self.app._ka_id)
        self.ka_row.set_subtitle("Running: a keep-alive every 3 s while this GoPro is shown, so it doesn't fall asleep"
                                 if on and ok is not False else "Not answering: is the camera still on?" if on else
                                 "Off")
        self.ka_row.set_suffix(pill("Running" if on and ok is not False else "No answer" if on else "Off",
                                    "ok" if on and ok is not False else "warn" if on else "mute"))


class GoProSettingsPage(DevicePage):
    title, icon, kind = "Settings", "document-properties-symbolic", "gopro"
    subtitle = "Change settings one by one, or apply a preset or a saved snapshot. Nothing is sent until you review " \
               "it, and History can put it back."

    def build(self):
        from ..devices import gopro
        self.manual = None                        # gopro.manual_settings() rows, from the last state read
        self.model = ""
        self.staged: dict[int, int] = {}          # setting -> option picked here, not sent yet
        self.refused: dict[int, str] = {}         # setting -> why the camera refused it on the last apply
        self.pickers: dict[int, tuple] = {}       # setting -> (row, combo, pill)
        self.man_box = vbox(spacing=16)
        self.man_note = vbox(spacing=8)
        self.reset_btn = button("Reset", self._reset, tooltip="Put every picker back to what the camera has")
        self.review_btn = button("Review…", self._review, style="suggested-action")
        self.bar = ActionBar(self.reset_btn, self.review_btn)
        man = vbox(vbox(label("Manual settings", css="pk-section-title"),
                        label("Only the options documented for this model are listed. Changes are collected here "
                              "and sent together after you review them.", wrap=True, css="pk-group-desc"), spacing=2),
                   self.man_box, self.man_note, spacing=12)
        self.diff_rows = None
        self.diff_box = vbox(spacing=8)
        pre = Group("Presets", "Only settings documented for your model are changed.")
        for p in gopro.PRESETS:
            pre.add_row(ActionRow(p["label"], p["desc"], prefix="emblem-system-symbolic",
                                  suffix=[button("Preview", lambda p=p: self.diff_for(("preset", p["id"]), p["label"]))]))
        self.snap_name = entry("name (optional)", width=16)
        self.prof = Group("Snapshots", "Saved settings of your GoPros, to put back later or copy to another camera.")
        return self.layout(man, vbox(label("Presets and snapshots", css="pk-section-title"), spacing=0),
                           self.diff_box, pre, self.prof, footer=self.bar,
                           actions=[button("Save snapshot", self._snap,
                                           tooltip="Save every setting of this GoPro to the computer")])

    def refresh(self):
        from ..devices import gopro
        self.load_manual()
        self.prof.clear()
        self.prof.add_row(ActionRow("New snapshot", "Saves this camera's current settings", prefix="document-save-symbolic",
                                    suffix=[self.snap_name, button("Save", self._snap)]))
        for p in gopro.list_profiles():
            self.prof.add_row(ActionRow(p["name"], f"{p.get('model') or ''} · {p['keys']} settings".strip(" ·"),
                                        prefix="document-properties-symbolic", tooltip=p["path"],
                                        suffix=[button("Compare", lambda p=p: self.diff_for(("file", p["path"]),
                                                                                            p["name"]))]))

    # -- manual settings
    def load_manual(self, keep_refused=False):
        """One state read (model info is cached on the client), then rebuild the pickers. Staged picks are dropped:
        the pickers show what the camera has now."""
        from ..devices import gopro
        cam = self.app.gp
        if not keep_refused:
            self.refused = {}
        self.staged = {}
        self._bar()
        if cam is None:
            return
        clear(self.man_box)
        self.man_box.pack_start(spinner_row("Reading the camera's settings…"), False, False, 0)
        self.man_box.show_all()

        def work():
            st = cam.raw_state()
            model = cam.info()["model"]
            return model, gopro.manual_settings(st.get("settings", {}), model)
        self.app.bg(work, lambda r: self.app.gp is cam and self._fill(*r),     # dropped if another GoPro was picked
                    lambda e: self.app.gp is cam and (clear(self.man_box), self.man_box.pack_start(note(f"Couldn't read the settings: {e}",
                                                                                   "bad"), False, False, 0),
                               self.man_box.show_all()))

    def _fill(self, model, rows):
        from ..devices import gopro
        self.model, self.manual, self.pickers = model, rows, {}
        clear(self.man_box)
        clear(self.man_note)
        groups: dict[str, Group] = {}
        for r in rows:
            g = groups.get(r["group"])
            if g is None:
                g = groups[r["group"]] = Group(r["group"])
                self.man_box.pack_start(g, False, False, 0)
            combo = Gtk.ComboBoxText()
            for opt, lab in r["options"]:
                combo.append(str(opt), lab)
            combo.set_active_id(str(r["current"]))
            tag = pill("", "info")
            tag.set_no_show_all(True)
            row = ActionRow(r["name"], "", suffix=[tag, combo], wrap=True)
            self.pickers[r["setting"]] = (row, combo, tag)
            combo.connect("changed", lambda c, sid=r["setting"]: self._picked(sid, c.get_active_id()))
            g.add_row(row)
            self._row_state(r["setting"])
        if not rows:
            self.man_box.pack_start(note("This camera reports none of the settings Gadgetry can change one by one.",
                                         "info"), False, False, 0)
        if not gopro.model_known(model):
            self.man_note.pack_start(note("The camera doesn't say which model it is (HERO11 and older don't over this "
                                          "connection), so every documented option is listed. It refuses the ones it "
                                          "doesn't have.", "info"), False, False, 0)
        self.man_note.pack_start(note("Some options depend on others: a frame rate needs a resolution that offers it, "
                                      "and lenses and HyperSmooth vary with both. Open GoPro can't be asked which "
                                      "combinations work beforehand, so the camera checks each change as it arrives "
                                      "(resolution first, then frame rate, then lens) and may refuse one. The reason "
                                      "shows on that setting.", "info"), False, False, 0)
        self.man_box.show_all()
        self.man_note.show_all()
        self._bar()

    def _by(self):
        return {r["setting"]: r for r in self.manual or []}

    def _picked(self, sid, opt_id):
        r = self._by().get(sid)
        if r is None or opt_id is None:
            return
        opt = int(opt_id)
        if opt == r["current"]:
            self.staged.pop(sid, None)
        else:
            self.staged[sid] = opt
            self.refused.pop(sid, None)
        self._row_state(sid)
        self._bar()

    def _row_state(self, sid):
        from ..devices import gopro
        row, _combo, tag = self.pickers[sid]
        r = self._by()[sid]
        if sid in self.staged:
            row.set_subtitle(f"Now {r['current_label']}  →  {gopro.option_label(sid, self.staged[sid])}")
            tag.set_text("Changed")
            set_kind(tag, "info")
            tag.show()
        elif sid in self.refused:
            row.set_subtitle(f"Refused: {self.refused[sid]}")
            tag.set_text("Refused")
            set_kind(tag, "bad")
            tag.show()
        else:
            row.set_subtitle("")
            tag.hide()

    def _bar(self):
        n = len(self.staged)
        if not n:
            self.bar.hide()
            return
        self.bar.set_text(f"<b>{plural(n, 'change')}</b>", "not sent yet")
        self.bar.show()

    def _reset(self):
        by = self._by()
        for sid in list(self.staged):
            self.pickers[sid][1].set_active_id(str(by[sid]["current"]))    # fires _picked, which unstages it
        self.staged.clear()
        self._bar()

    def review_items(self):
        """[(name, "current → new", pill)] in the order the changes will be sent."""
        from ..devices import gopro
        by = self._by()
        return [(by[c["setting"]]["name"], f"{by[c['setting']]['current_label']}  →  "
                 f"{gopro.option_label(c['setting'], c['option'])}", ("Reversible", "ok"))
                for c in gopro.manual_changes(self.staged)]

    def _review(self):
        from ..devices import gopro
        if not self.staged:
            return self.app.toast("Nothing to change")
        addr, tgt = self.app.gopro_addr, gopro.manual_changes(self.staged)
        pick = [c["setting"] for c in tgt]
        fn = (lambda ctx: gopro.apply(gopro.GoPro(addr, ctx), ctx, tgt, only=pick, label="manual"))
        if not self.app.ask(f"Change {plural(len(pick), 'setting')} on the camera?",
                            "Sent one at a time in this order, waiting for the camera between them. Each old value is "
                            "kept in History, so you can put it back.", items=self.review_items(), ok="Apply",
                            commands=lambda: fn):
            return
        self.app.run_job(f"GoPro settings: {plural(len(pick), 'change')}", fn, kind="gopro", serial=self.lock(),
                         on_done=self._applied)

    def _applied(self, sm):
        if sm["dry_run"]:
            return
        res = sm.get("result") if isinstance(sm.get("result"), dict) else {}
        refused = {int(k): v for k, v in (res.get("errors") or {}).items()}
        picked = set(self.staged)
        refused.update({int(x["setting"]): x["reason"] for x in res.get("skipped") or []
                        if int(x["setting"]) in picked and x.get("reason")})
        self.refused = refused
        self.app.mark_stale(UndoPage)
        self.load_manual(keep_refused=True)

    def _snap(self):
        from ..devices import gopro
        cam, name = self.app.gp, self.snap_name.get_text().strip()
        self.app.bg(lambda: gopro.save_snapshot(cam, name), lambda f: (self.app.toast(f"Saved {f}"), self.refresh()),
                    lambda e: self.app.toast(str(e), True))

    @staticmethod
    def _target(t):
        from ..devices import gopro
        return gopro.preset_changes(t[1]) if t[0] == "preset" else gopro.load_profile(t[1])

    def diff_for(self, target, title):
        from ..devices import gopro
        clear(self.diff_box)
        self.diff_box.pack_start(spinner_row(f"Comparing “{title}” with the camera…"), False, False, 0)
        self.diff_box.show_all()
        cam = self.app.gp

        def work():
            return gopro.diff(cam.settings(), self._target(target), cam.info()["model"])
        self.app.bg(work, lambda rows: self.app.gp is cam and self._show(target, title, rows),
                    lambda e: (clear(self.diff_box), self.app.toast(str(e), True)))

    def _show(self, target, title, rows):
        from ..devices import gopro
        clear(self.diff_box)
        self.diff_rows = rows
        pills = {"change": ("Change", "info"), "same": ("Already set", "ok"), "unsupported": ("Not on this model", "warn")}
        t = self.diff_table = ListView(check=True, fill=False, max_h=320,
                                       empty=("Nothing to change", "The camera already matches."))
        t.set_rows([{"key": str(r["setting"]), "check": r["status"] == "change", "sensitive": r["status"] == "change",
                     "title": esc(r["name"]), "subtitle": f"now {esc(r['current_label'])}  →  {esc(r['value_label'])}"
                     + (f" · {esc(r['reason'])}" if r.get("reason") else ""), "pills": [pills[r["status"]]]}
                    for r in rows])
        by = {str(r["setting"]): r for r in rows}

        def push():
            pick = [int(k) for k in t.checked() if by[k]["status"] == "change"]
            if not pick:
                return self.app.toast("Nothing to change")
            addr, tgt = self.app.gopro_addr, self._target(target)
            fn = (lambda ctx: gopro.apply(gopro.GoPro(addr, ctx), ctx, tgt, only=pick, label=str(target[1])[-40:]))
            if not self.app.ask(f"Change {plural(len(pick), 'setting')} on the camera?", "Each old value is kept in "
                                "History, so you can put it back.",
                                items=[(by[str(k)]["name"], f"{by[str(k)]['current_label']} → {by[str(k)]['value_label']}",
                                        ("Reversible", "ok")) for k in pick], ok="Apply", commands=lambda: fn):
                return
            self.app.run_job(f"GoPro settings: {title}", fn, kind="gopro", serial=self.lock(),
                             on_done=lambda sm: sm["dry_run"] or (self.app.mark_stale(UndoPage), self.load_manual(),
                                                                  self.diff_for(target, title)))
        n = sum(r["status"] == "change" for r in rows)
        head = Gtk.Box(spacing=12)
        head.pack_start(vbox(label(f"Changes: {title}", css="pk-group-title"),
                             label(f"{plural(n, 'setting')} to change, {sum(r['status'] == 'same' for r in rows)} "
                                   "already set.", wrap=True, css="pk-group-desc"), spacing=2), True, True, 0)
        if n:
            self.apply_btn = button(f"Apply {plural(n, 'change')}…", push, style="suggested-action")
            self.apply_btn.set_valign(Gtk.Align.END)
            head.pack_start(self.apply_btn, False, False, 0)
        close = button("", lambda: clear(self.diff_box), icon="window-close-symbolic", flat=True, tooltip="Close")
        close.set_valign(Gtk.Align.START)
        head.pack_start(close, False, False, 0)
        self.diff_box.pack_start(vbox(head, t.widget, spacing=8), False, False, 0)
        self.diff_box.show_all()


class GoProToolsPage(DevicePage):
    title, icon, kind = "Tools", "preferences-other-symbolic", "gopro"
    subtitle = "One-off actions for this GoPro."

    def build(self):
        g = Group("Camera", "",
                  ActionRow("Set the clock", "To this computer's time and time zone, so files sort and import into "
                            "the right day", prefix="preferences-system-time-symbolic",
                            suffix=[button("Set clock", self._clock)]),
                  ActionRow("Enable wired control", "Lets the computer control the camera over the USB cable (HERO10 "
                            "and newer); needed for presets over USB on some models",
                            prefix="network-wired-symbolic", suffix=[button("Enable", self._wired)]))
        return self.layout(g, note("Both follow the Preview/Live switch. Setting the clock is listed in History as "
                                   "final: the old time isn't worth restoring.", "info"))

    def _clock(self):
        from ..devices import gopro
        addr = self.app.gopro_addr
        self.job("GoPro: set the clock", lambda ctx: gopro.GoPro(addr, ctx).set_datetime(), kind="gopro",
                 on_done=lambda sm: sm["dry_run"] or self.app.mark_stale(UndoPage))

    def _wired(self):
        from ..devices import gopro
        addr = self.app.gopro_addr
        self.job("GoPro: enable wired control", lambda ctx: {"answer": gopro.GoPro(addr, ctx).enable_wired_control(True)},
                 kind="gopro")


# ---- the shared Import page -------------------------------------------------------------------------------
class ImportPage(DevicePage):
    title, icon = "Import", "folder-download-symbolic"
    subtitle = "Copy new photos and videos into your library, sorted into folders by date. Nothing is copied twice."

    def build(self):
        cfg = self.app.cfg
        s = import_settings(self.app)
        self.plan = None
        self._gen = 0                                     # bumped by every settings change: late plans are dropped
        self._sync = False
        self.confirm_delete = False
        self.delete_for = None                            # the device "delete after copying" was confirmed for
        self.last_result = None
        self.speed = None
        self.lib = entry("library folder", cfg.get("library") or default_library(), width=30)
        self.lib.connect("changed", lambda e: (self._remember("library", e.get_text().strip()), self._replan_hint()))
        self.layout_c = Gtk.ComboBoxText.new_with_entry()
        for lay in LAYOUTS:
            self.layout_c.append(lay, lay)
        self.layout_c.get_child().set_text(cfg.get("layout") or LAYOUTS[0])
        self.layout_c.get_child().set_width_chars(30)
        self.layout_c.get_child().connect("changed", lambda *_: self._layout_changed())
        self.example = ActionRow("Folder layout", "", prefix="view-list-symbolic", suffix=[self.layout_c], markup=True)
        self.proxies_row, self.proxies = switch_row("Include low-res proxies", "The .LRV preview videos and .THM "
                                                    "thumbnails GoPro records next to each video", s["proxies"],
                                                    lambda on: (self._remember("proxies", on), self._replan_hint()),
                                                    prefix="video-x-generic-symbolic")
        libg = Group("Library", "Where the copies go. Remembered for next time.",
                     ActionRow("Library folder", "", prefix="folder-pictures-symbolic",
                               suffix=[self.lib, button("Choose…", self._choose)]), self.example, self.proxies_row)
        self.kinds = {}
        kbox = hbox(spacing=12)
        for k in ALL_KINDS:
            cb = Gtk.CheckButton(label={"photo": "Photos", "raw": "RAW", "video": "Videos", "audio": "Audio"}[k],
                                 active=s["kinds"] is None or k in s["kinds"])
            cb.connect("toggled", lambda *_: self._kinds_changed())
            self.kinds[k] = cb
            kbox.pack_start(cb, False, False, 0)
        self.since = entry("YYYY-MM-DD", width=12)
        self.offset = entry("+0:00", width=8)
        for e in (self.since, self.offset):
            e.connect("changed", lambda *_: self._replan_hint())
        filt = Group("Filters", "",
                     ActionRow("Kinds", "Sidecars (.xmp, .wav notes) come along with their photo", prefix="edit-find-symbolic",
                               suffix=[kbox]),
                     ActionRow("Taken since", "Leave empty for everything", prefix="x-office-calendar-symbolic",
                               suffix=[self.since]),
                     ActionRow("Camera clock was off by", "Hours[:minutes] added to every date, e.g. -1:00 if the camera "
                               "was an hour ahead", prefix="preferences-system-time-symbolic", suffix=[self.offset]))
        self.del_row, self.delete = switch_row("Delete from the device after a verified copy", "Off: everything stays "
                                               "on the device", False, self._delete_toggled,
                                               prefix="user-trash-symbolic")
        self.del_note = label("Only files whose copy was verified are deleted (size checked, and the bytes compared "
                              "when the device can be read twice), one whole group at a time: RAW+JPG pairs and chaptered "
                              "videos go together or not at all. Anything that failed stays. Deleting can't be undone. "
                              "Automatic imports never delete.", css="pk-caption", wrap=True)
        self.auto_row, self.auto_sw, self.auto_lbl = auto_row(self._auto_toggled)
        delg = Group("After copying", "", self.del_row)
        # GoPro: follow-up steps for the videos just imported (chapters.py, gpmf.py), and the same for a folder
        self.merge_row, self.merge_sw = switch_row(
            "Merge split recordings (chapters) into one file", MERGE_SUB, s["merge_chapters"],
            lambda on: self._gopro_option("merge_chapters", on), prefix="media-playlist-consecutive-symbolic")
        self.gpx_row, self.gpx_sw = switch_row(
            "Save GPS tracks (GPX)", "One .gpx per recording next to its video, with HiLights as waypoints. HERO12 "
            "has no GPS.", s["gpx"], lambda on: self._gopro_option("gpx", on), prefix="mark-location-symbolic")
        self.gopro_after = Group("After import: GoPro videos", "For the videos this import copies. The chapters "
                                 "and the card are never changed.", self.merge_row, self.gpx_row)
        self.gp_folder = ActionRow("Folder", "", prefix="folder-videos-symbolic",
                                   suffix=[button("Choose…", self._gp_choose)])
        self.gp_find_btn = button("Find split recordings…", self._gp_find)
        self.gp_gpx_btn = button("Export GPS tracks…", self._gp_gpx)
        self.gp_tools = Group("GoPro videos already in your library", "Join a split recording or save GPS tracks "
                              "for videos imported earlier. Works on the files; no camera needed.", self.gp_folder,
                              ActionRow("", "", suffix=[self.gp_find_btn, self.gp_gpx_btn], chevron=False))
        self.gp_found = Group("Split recordings", "")
        self.gp_found.set_no_show_all(True)
        self._gp_show_folder()
        autog = Group("When it's connected", "", self.auto_row)
        self.help_bar = HelpBar(self.app)
        self.summary = label("Reading the device and the library…", css="pk-sub", wrap=True, markup=True)
        self.plan_table = ListView(prefix="icon", fill=False, max_h=380,
                                   empty=("No plan yet", "Preview lists every destination folder."))
        self.progress = Gtk.ProgressBar(show_text=True)
        self.prog_lbl = label("", css="pk-caption")
        self.prog_box = BoxedList(row_with(self.prog_lbl, self.progress))
        self.prog_box.set_no_show_all(True)
        self.preview_btn = button("Preview", self.preview)
        self.import_btn = button("Import", self._import, style="suggested-action")
        self.bar = ActionBar(self.preview_btn, self.import_btn)
        self.bar.set_text("<b>Nothing planned yet</b>", "Preview first")
        self._layout_changed()
        for g in (self.gopro_after, self.gp_tools):
            g.set_no_show_all(True)
        return self.layout(self.help_bar, libg, filt, delg, self.del_note, self.gopro_after, autog,
                           label("Plan", css="pk-group-title"), self.summary, self.prog_box, self.plan_table.widget,
                           self.gp_tools, self.gp_found, footer=self.bar)

    def after_build(self):
        self.bar.show()                                   # an ActionBar is no_show_all: always shown here

    def refresh(self):
        k = self.app.kind
        if self.delete.get_active() and self.delete_for != self._here():
            self.delete.set_active(False)                 # confirmed for another device: ask again for this one
        self.proxies_row.set_visible(k == "gopro")
        name = self.app.current_name()
        self.head_title.set_text(f"Import from {name}" if name else "Import")
        self.plan = None
        self.plan_table.set_rows([])
        self.import_btn.set_label("Import")
        self.bar.set_text("<b>Nothing planned yet</b>", "Preview first")
        self.sync()
        self._gopro_check()
        dev = self.device()
        reason = self.app.transfer_trouble.get(device_ident(k, dev)) if dev is not None and k == "camera" else None
        if reason:
            self.help_bar.show_for(dev.kind, reason)
        else:
            self.help_bar.dismiss()
        self.preview(auto=True)                           # new vs already in the library, before anything is copied

    def sync(self):
        auto_sync(self.app, self.auto_row, self.auto_sw, self.auto_lbl, self)

    def _auto_toggled(self, on):
        if not self._sync:
            auto_toggle(self.app, on)

    # -- GoPro follow-up steps and folder tools
    def _gopro_check(self, seen=False):
        """Show the GoPro groups when this is a GoPro, its plan or an earlier one had GoPro videos, or an option is
        on; grey out merging without ffmpeg (the hint says how to install it)."""
        cfg = self.app.cfg
        if seen and not cfg.get("gopro_seen"):
            self._remember("gopro_seen", True)
        show = (self.app.kind == "gopro" or (self.app.kind == "camera" and getattr(self.device(), "kind", "") == "gopro")
                or bool(cfg.get("gopro_seen") or cfg.get("merge_chapters") or cfg.get("gpx")))
        for g in (self.gopro_after, self.gp_tools):
            g.set_no_show_all(not show)
            if show:
                g.show_all()
            else:
                g.hide()
        hint = ffmpeg_missing()
        self.ffmpeg_hint = hint
        self.merge_sw.set_sensitive(not hint)              # before set_active: an insensitive switch saves nothing
        if hint:
            self.merge_sw.set_active(False)
            self.merge_row.set_subtitle(hint)
        else:
            self.merge_sw.set_active(bool(cfg.get("merge_chapters")))
            self.merge_row.set_subtitle(MERGE_SUB)

    def _gopro_option(self, key, on):
        if key == "merge_chapters" and not self.merge_sw.get_sensitive():
            return
        self._remember(key, on)
        self._follow_rule()

    def _follow_rule(self):
        """An enabled simple automation for this device takes the page's settings (the import it will run)."""
        from ..automation import automations
        kind, dev = self.app.kind, self.device()
        did = automations.device_id(kind, dev) if dev is not None else ""
        rule = automations.rule_for(kind, did) if did else None
        if rule and rule.get("enabled", True) and automations.is_simple_import(rule):
            try:
                automations.set_simple_import(kind, did, self.app.current_name(), import_settings(self.app), True)
            except OSError:
                pass

    def gp_folder_path(self) -> str:
        return str(Path(self.app.cfg.get("gopro_folder") or self.lib.get_text().strip() or default_library()).expanduser())

    def _gp_show_folder(self):
        self.gp_folder.set_subtitle(tilde(self.gp_folder_path()))

    def _gp_choose(self):
        p = self.app.choose_path("Folder with GoPro videos", folder=True, start=self.gp_folder_path())
        if p:
            self._remember("gopro_folder", p)
            self._gp_show_folder()
            self.gp_found.hide()

    def _gp_find(self):
        """List the split recordings in the folder (read-only): chapters, gaps, size, and a Merge button each."""
        from ..library import chapters
        folder = self.gp_folder_path()
        self.gp_find_btn.set_sensitive(False)

        def work():
            if not Path(folder).is_dir():
                raise BadInput(f"{folder}: no such folder")
            return [r for r in chapters.group(chapters.scan([folder])) if len(r.chapters) > 1 or r.missing]

        def fail(e):
            self.gp_find_btn.set_sensitive(True)
            self.app.toast(f"Couldn't look in {folder}: {e}", True)
        self.app.bg(work, lambda recs: self._gp_list(folder, recs), fail)

    def _gp_list(self, folder, recs, limit=40):
        self.gp_find_btn.set_sensitive(True)
        g = self.gp_found
        g.clear()
        self.gp_merge_btns = {}
        g.set_title(f"Split recordings in {Path(folder).name or folder}")
        hint = ffmpeg_missing()
        g.set_description("" if recs else f"No split recordings in {tilde(folder)}: every GoPro video there is one file.")
        if recs and hint:
            g.set_description(hint)
        for rec in recs[:limit]:
            ok, why = rec.mergeable()
            done = (rec.folder / rec.merged_name).exists()
            sub = ", ".join(c.path.name for c in rec.chapters[:4]) + (" …" if len(rec.chapters) > 4 else "")
            try:
                where = str(rec.folder.relative_to(folder))
            except ValueError:
                where = str(rec.folder)
            sub += f" · in {where}" if where != "." else ""
            pills = []
            if rec.missing:
                pills.append((f"gap: {plural(len(rec.missing), 'chapter')} missing", "warn"))
                sub += f"\nMissing {', '.join(rec.chapter_file(n) for n in rec.missing)}: a merge would jump."
            elif rec.kind == "360":
                pills.append(("360 file", "mute"))
                sub += "\nMAX .360 chapters are listed but not merged: GoPro Player joins them."
            if done:
                pills.append(("merged", "ok"))
                sub += f"\nAlready merged: {rec.merged_name}"
            btn = self.gp_merge_btns[rec.name] = button("Merge", lambda r=rec: self._gp_merge(r))
            btn.set_sensitive(ok and not done and not hint)
            btn.set_tooltip_text(why or (f"{rec.merged_name} already exists" if done else hint) or
                                 f"Join into {rec.merged_name} (lossless; the chapters stay)")
            title = (f"<b>{esc(rec.name)}</b>  ·  {plural(len(rec.chapters), 'chapter')}  ·  {fmt_bytes(rec.size)}"
                     + "".join(f"  <span size='small'>[{esc(t)}]</span>" for t, _ in pills))
            g.add_row(ActionRow(title, esc(sub), markup=True, prefix="video-x-generic-symbolic", suffix=[btn],
                                chevron=False))
        if len(recs) > limit:
            g.add_row(ActionRow(f"and {len(recs) - limit} more", "To merge them all: gadgetry gopro merge "
                                f"{folder}", chevron=False))
        g.set_no_show_all(False)
        g.show_all()

    def _gp_merge(self, rec):
        from ..library import chapters
        folder = self.gp_folder_path()

        def run(ctx):
            plan = chapters.plan_merge(rec)
            if plan.problems:
                raise BadInput("; ".join(plan.problems))
            if ctx.dry_run:
                ctx.log(f"[dry-run] would merge {plural(len(plan.inputs), 'chapter')} of {rec.name} "
                        f"({fmt_bytes(rec.size)}) into {plan.output}:")
            prog = _merge_progress(ctx)
            res = chapters.merge(plan, ctx, progress=lambda st: prog(plan, st))
            log_merges(ctx, [res])
            return {"merges": [res], "problems": [res["error"]] if res.get("status") == "failed" else []}

        def done(sm):
            r = (sm.get("result") or {}).get("merges") or [{}]
            st = r[0].get("status")
            if sm["state"] == "failed":
                return self.app.toast(f"Couldn't merge {rec.name}: {sm.get('error')}", True)
            if st == "merged":
                self.app.toast(f"Merged {rec.name} into {rec.merged_name}")
            elif st == "dry-run":
                self.app.toast(f"Preview: the ffmpeg command for {rec.name} is in the log. Nothing was written; turn "
                               "on Live to merge.")
            elif st == "failed":
                self.app.toast(f"Merging {rec.name} failed: {r[0].get('error')}", True)
            if st in ("merged", "failed", "cancelled"):
                self._gp_find()
        self.app.run_job(f"Merge {rec.name}", run, kind="merge", serial=f"gopro-files:{folder}", on_done=done)

    def _gp_gpx(self):
        from ..library import chapters, gpmf
        folder = self.gp_folder_path()

        def run(ctx):
            if not Path(folder).is_dir():
                raise BadInput(f"{folder}: no such folder")
            res = gpmf.export_gpx_for(chapters.scan([folder]), hilights=True, ctx=ctx)
            if not res:
                ctx.log(f"no GoPro videos in {folder}")
            log_gpx(ctx, res)
            return {"after": {"gpx": res}}

        def done(sm):
            if sm["state"] == "failed":
                return self.app.toast(f"Couldn't export GPS tracks: {sm.get('error')}", True)
            res = ((sm.get("result") or {}).get("after") or {}).get("gpx") or []
            if not res:
                return self.app.toast(f"No GoPro videos in {folder}")
            dry = sm.get("dry_run")
            text = after_text({"gpx": res}, dry) or "nothing new to save"
            exists = sum(r.get("status") == "exists" for r in res)
            self.app.toast(("Preview: " if dry else "") + text[0].upper() + text[1:]
                           + (f"; {exists} already had one" if exists else "") + (" (details in the log)."))
        self.app.run_job(f"GPS tracks for {Path(folder).name or folder}", run, kind="gpx",
                         serial=f"gopro-files:{folder}", on_done=done)

    # -- settings
    def _remember(self, key, val):
        self.app.cfg[key] = val
        self.app.save_cfg()

    def _kinds_changed(self):
        ticked = [k for k, cb in self.kinds.items() if cb.get_active()]
        self._remember("kinds", None if len(ticked) == len(ALL_KINDS) else ticked)
        self._replan_hint()

    def _choose(self):
        p = self.app.choose_path("Library folder", folder=True, start=self.lib.get_text())
        if p:
            self.lib.set_text(p)

    def layout_text(self) -> str:
        return self.layout_c.get_child().get_text().strip() or LAYOUTS[0]

    def _layout_changed(self):
        from ..library import media
        lay = self.layout_text()
        try:
            media._check_layout(lay)
            ex = media.target_dir(lay, dt.datetime(2026, 7, 14, 9, 30), "Canon EOS R6", "photo", "cr3",
                                  self.app.current_name() or "Card")
            self.example.set_subtitle(f"For example <tt>{esc(ex)}/IMG_0001.CR3</tt> · fields: "
                                      + ", ".join("{%s}" % k for k in media.LAYOUT_KEYS), markup=True)
            self._remember("layout", lay)
            self.layout_ok = True
        except BadInput as e:
            bad = "#ff7b7b" if is_dark(self) else "#c01c28"          # readable on a dark theme too (as autopage)
            self.example.set_subtitle(f"<span foreground='{bad}'>{esc(str(e))}</span>", markup=True)
            self.layout_ok = False
        self._replan_hint()

    def _replan_hint(self):
        self._gen = getattr(self, "_gen", 0) + 1
        if getattr(self, "plan", None) is not None:
            self.plan = None
            self.bar.set_text("<b>Settings changed</b>", "Preview again")

    def _here(self):
        return self.app.kind, self.app._ident(self.app.kind)

    def _delete_toggled(self, on):
        if not on:
            self.confirm_delete, self.delete_for = False, None
            self.del_row.set_subtitle("Off: everything stays on the device")
            return
        ok = self.app.ask("Delete from the device after copying?", "Each file is deleted from the device once its "
                          "copy in the library has been verified. This can't be undone: the device's copy is gone.",
                          ok="Delete after copying", danger=True, show_dry=False,
                          notes=["Only verified copies are deleted. Files that fail to copy or verify stay on the "
                                 "device."])
        if not ok:
            self.delete.set_active(False)
            return
        self.confirm_delete, self.delete_for = True, self._here()
        self.del_row.set_subtitle("On: verified copies are deleted from the device (can't be undone)")

    def options(self) -> dict:
        """The import options from the page (raises BadInput for a bad date, offset or layout)."""
        kinds = [k for k, cb in self.kinds.items() if cb.get_active()]
        if not kinds:
            raise BadInput("tick at least one kind of file")
        since = self.since.get_text().strip() or None
        if since:
            try:
                since = dt.date.fromisoformat(since)
            except ValueError:
                raise BadInput(f"“Taken since” {since!r}: use YYYY-MM-DD")
        lib = self.lib.get_text().strip()
        if not lib:
            raise BadInput("choose a library folder")
        if not self.layout_ok:
            raise BadInput("fix the folder layout first")
        gopro = self.gopro_after.get_visible() or self.app.kind == "gopro"
        return {"library": str(Path(lib).expanduser()), "layout": self.layout_text(), "since": since,
                "kinds": plan_kinds(kinds), "clock_offset": parse_offset(self.offset.get_text()),
                "merge_chapters": gopro and self.merge_sw.get_active() and self.merge_sw.get_sensitive(),
                "gpx": gopro and self.gpx_sw.get_active()}

    def source_factory(self):
        return source_maker(self.app, self.app.kind, self.device(), self.proxies.get_active())

    def _trouble(self, err) -> bool:
        """A typical MTP/PTP failure from the camera or phone on show: show the help bar. True if shown."""
        dev = self.device()
        reason = mtphelp.mtp_trouble(err) if self.app.kind == "camera" and dev is not None else None
        if reason:
            self.app.transfer_trouble[device_ident("camera", dev)] = reason
            self.help_bar.show_for(dev.kind, reason)
        return bool(reason)

    def preview(self, auto=False):
        """Plan the import (read-only): what's new and what's already in the library. auto: on showing the page,
        quietly (no error toast for bad settings)."""
        from ..library import media
        try:
            o = self.options()
        except BadInput as e:
            if auto:
                self.summary.set_text(f"Press Preview once the settings are right ({e}).")
                return
            return self.app.toast(str(e), True)
        make = self.source_factory()
        self.summary.set_text("Reading the device and the library…")
        self.preview_btn.set_sensitive(False)
        self._gen = getattr(self, "_gen", 0) + 1
        gen = self._gen

        def work():
            src = make(Ctx(log=lambda m: None, dry_run=True))
            return media.plan_import(src, o["library"], layout=o["layout"], since=o["since"], kinds=o["kinds"],
                                     clock_offset=o["clock_offset"])

        def fail(e):
            self.preview_btn.set_sensitive(True)
            if gen != self._gen:
                return
            self.summary.set_text(f"Couldn't plan the import: {e}")
            if not self._trouble(e) and not auto:
                self.app.toast(str(e), True)
        def ok(plan):
            if gen == self._gen:
                self._show_plan(plan)
            else:                                         # the settings changed meanwhile: Preview again
                self.preview_btn.set_sensitive(True)
        self.app.bg(work, ok, fail)

    def _show_plan(self, plan):
        self.preview_btn.set_sensitive(True)
        self.plan = plan
        if has_gopro_videos(e.item.name for e in plan.entries):
            self._gopro_check(seen=True)
        sm = plan.summary()
        folders: dict[str, dict] = {}
        for e in plan.entries:
            f = folders.setdefault(e.target.rsplit("/", 1)[0] if "/" in e.target else (e.target and ".") or "?",
                                   {"copy": 0, "bytes": 0, "duplicate": 0, "imported": 0, "names": []})
            f[e.action] += 1
            if e.action == "copy":
                f["bytes"] += max(e.item.size, 0)
            f["names"].append(e.item.name)
        rows = []
        for name, f in sorted(folders.items()):
            pl = [(f"{f['copy']} new", "info")] if f["copy"] else []
            pl += [(f"{f['duplicate']} already there", "mute")] if f["duplicate"] else []
            pl += [(f"{f['imported']} imported before", "ok")] if f["imported"] else []
            shown = ", ".join(f["names"][:4]) + (f" and {len(f['names']) - 4} more" if len(f["names"]) > 4 else "")
            rows.append({"key": name, "icon": "folder-symbolic", "pills": pl,
                         "title": f"<b>{esc(name)}</b>" + (f"  ·  {fmt_bytes(f['bytes'])}" if f["bytes"] else ""),
                         "subtitle": esc(shown)})
        self.plan_table.set_rows(rows)
        self.plan_table.set_empty("Nothing on the device", "No photos or videos matched.")
        old = sm["duplicate"] + sm["imported"]
        detail = " and ".join(x for x in (f"{sm['imported']} imported before" if sm["imported"] else "",
                                          f"{sm['duplicate']} identical to files already there" if sm["duplicate"]
                                          else "") if x)
        self.summary.set_markup(f"<b>{sm['copy']} new</b> to import ({fmt_bytes(sm['copy_bytes'])}) · <b>{old}</b> "
                                f"already in your library" + (f" ({detail})" if detail else "")
                                + (f" · {sm['filtered']} left out by the filters" if sm["filtered"] else "")
                                + f"\nInto {esc(sm['library'])}. Nothing has been copied yet.")
        self.import_btn.set_label(f"Import {plural(sm['copy'], 'new file')}" if sm["copy"] else "Import")
        self.bar.set_text(f"<b>{sm['copy']} new</b> · {old} already in the library" if sm["copy"] else
                          "<b>Nothing new</b>", fmt_bytes(sm["copy_bytes"]) if sm["copy"] else
                          "everything here is already in your library")

    def _import(self):
        from ..automation import automations
        try:
            o = self.options()
        except BadInput as e:
            return self.app.toast(str(e), True)
        if self.delete.get_active() and not (self.confirm_delete and self.delete_for == self._here()):
            return self.app.toast("Confirm deleting first (switch it off and on again)", True)
        delete, confirm = self.delete.get_active(), self.confirm_delete
        name, kind, dev = self.app.current_name(), self.app.kind, self.device()
        did = automations.device_id(kind, dev)
        rule = automations.rule_for(kind, did) if did else None
        if rule and rule.get("enabled", True) and automations.is_simple_import(rule):
            self._follow_rule()                           # the automatic import follows the last manual one
        last = [0.0]
        self.speed = mtphelp.SpeedWatch() if kind == "camera" else None
        self.help_bar.dismiss()

        def progress(st):
            if time.monotonic() - last[0] > 0.25 or st["files_done"] == st["files_total"]:
                last[0] = time.monotonic()
                GLib.idle_add(self._progress, dict(st))
        run = import_runner(self.source_factory(), o, delete=delete, confirm=confirm, progress=progress)
        self.prog_box.set_no_show_all(False)
        self.prog_box.show_all()
        self.progress.set_fraction(0)
        self.prog_lbl.set_text("Starting…")
        self.running = True
        self.job(f"Import from {name}", run, kind="import", on_done=self._done)

    def _progress(self, st):
        if not getattr(self, "running", False):          # a late update after the job ended
            return False
        bt = st["bytes_total"] or 0
        self.progress.set_fraction(min(1.0, st["bytes_done"] / bt) if bt else
                                   (st["files_done"] / st["files_total"] if st["files_total"] else 1.0))
        self.progress.set_text(f"{st['files_done']} of {st['files_total']} files")
        self.prog_lbl.set_text(f"{fmt_bytes(st['bytes_done'])} of {fmt_bytes(bt)}"
                               + (f" · {st['current']}" if st.get("current") else ""))
        if self.speed is not None and st["files_done"] < st["files_total"]:
            self.speed.add(time.monotonic(), st["bytes_done"])
            dev = self.device()
            if self.speed.slow() and dev is not None and self.help_bar.reason is None:
                self.help_bar.show_for(dev.kind, "slow")
        return False

    def _done(self, sm):
        self.running = False
        r = sm.get("result") or {}
        self.last_result = r
        if sm["state"] == "failed":
            self._trouble(sm.get("error"))
        for f in r.get("failed") or []:
            if self._trouble(f.get("error")):
                break
        if sm["state"] == "cancelled" or r.get("cancelled"):
            self.prog_lbl.set_text("Stopped. Press Resume to carry on: files already copied are skipped.")
            self.import_btn.set_label("Resume import")
            return
        if sm["state"] != "done":
            return
        if r.get("dry_run"):
            self.prog_box.hide()
            extra = after_text(r.get("after"), True)
            msg = (f"Preview: would copy {len(r.get('would_copy') or [])} file(s)"
                   + (f" and then delete {len(r.get('would_delete') or [])} from the device" if self.delete.get_active()
                      else "") + (f", then {extra}" if extra else "") + ". Turn on Live to import.")
        else:
            extra = after_text(r.get("after"))
            msg = (f"Copied {plural(r.get('copied', 0), 'file')} ({fmt_bytes(r.get('bytes', 0))}), "
                   f"{r.get('duplicates', 0)} duplicates and {r.get('skipped', 0)} already imported skipped"
                   + (f", {r['deleted']} deleted from the device" if r.get("deleted") else "")
                   + (f", {len(r['failed'])} failed" if r.get("failed") else "") + (f"; {extra}" if extra else "")
                   + ".")
            self.prog_lbl.set_text(msg)
            self.import_btn.set_label("Import")
            self.app.mark_stale(CardOverviewPage, CameraOverviewPage, GoProOverviewPage,
                                *([UndoPage] if r.get("deleted") else []))   # their "new since" counts
            self.preview(auto=True)                       # the new counts
        problems, _ = result_messages(r)
        self.app.toast(problems[0] if problems else msg, bool(problems))
