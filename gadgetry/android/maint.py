"""Maintenance and misc tools: screenshot, screen record, scrcpy, logcat, file browser, reboot, cache trim,
kill background apps, battery stats reset, accessibility / notification listeners, device admins, text/URL."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path, PurePosixPath

from . import caps
from .adbx import Device, adb_bin
from ..common import (COMPONENT_RE, NO_WINDOW, PKG_RE, BadInput, Ctx, home, is_windows, q, safe_name, sdcard_path,
                      stamp, win_name)
from ..undo import UndoLog


def captures_dir(dev: Device) -> Path:
    d = home() / "captures" / safe_name(dev.key())
    d.mkdir(parents=True, exist_ok=True)
    return d


# ---- screenshot / record / mirror --------------------------------------------------------------------------
def screenshot(dev: Device) -> Path:
    """Read-only for the phone: `exec-out screencap -p` straight into a PNG on the laptop."""
    data = dev.out("screencap -p", check=True)
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise RuntimeError("screencap did not return a PNG (screen off or secure window?)")
    f = captures_dir(dev) / f"screenshot-{stamp()}.png"
    f.write_bytes(data)
    return f


ENCODER_FAIL_RE = re.compile(r"encoder|codec|err=-38|configure|unable to get output buffers", re.I)


def screenrecord(dev: Device, ctx: Ctx, seconds: int = 30, bitrate_mbps: int = 6, display_id: int | None = None,
                 size: str | None = None) -> Path | None:
    """Record on the phone, pull, delete. Up to 180 s (Android 14+: up to 30 min, verify). If the encoder can't
    handle the panel's native resolution, retry once at 1280x720. display_id: foldables/external displays."""
    dev.ctx = ctx                                     # one context: dry-run/log/cancel agree
    limit = 1800 if dev.sdk() >= 34 else 180
    seconds = max(1, min(int(seconds), limit))
    bitrate = max(1, min(int(bitrate_mbps), 40)) * 1_000_000
    if size is not None and not re.match(r"^\d{2,4}x\d{2,4}$", size):
        raise BadInput("size must look like 1280x720")
    extra = ""
    if display_id is not None:
        if dev.sdk() < 29:
            ctx.log("  --display-id needs Android 10+; recording the main display")
        else:
            extra = f" --display-id {int(display_id)}"
    remote = f"/sdcard/gadgetry-rec-{stamp()}.mp4"

    def rec(sz):
        cmd = f"screenrecord --time-limit {seconds} --bit-rate {bitrate}{f' --size {sz}' if sz else ''}{extra} {remote}"
        return dev.change(cmd, timeout=seconds + 30)
    ctx.log(f"recording {seconds}s on the phone...")
    r = rec(size)
    if not r.ok and not r.dry and not size and ENCODER_FAIL_RE.search(r.out):
        ctx.log("  the encoder refused the native resolution; retrying at 1280x720")
        r = rec("1280x720")
    if r.dry:
        ctx.log("  [dry-run] then: adb pull, and delete the file from the phone")
        return None
    if not r.ok:
        dev.change(f"rm -f {q(remote)}")
        raise RuntimeError("screenrecord failed: " + r.out.strip()[:300])
    local = captures_dir(dev) / Path(remote).name
    p = dev.pull(remote, str(local))
    if not p.ok:                                      # keep the only copy on the phone
        raise RuntimeError(f"could not pull the recording (it is still on the phone: {remote}): "
                           + p.out.strip()[:300])
    dev.change(f"rm -f {q(remote)}")
    ctx.log(f"saved {local}")
    return local


_SCRCPY: dict[str, subprocess.Popen] = {}


def scrcpy_start(serial: str, max_size: int = 1280, max_fps: int = 30, turn_screen_off: bool = False,
                 stay_awake: bool = True) -> dict:
    exe = shutil.which("scrcpy")
    if not exe:
        raise RuntimeError("scrcpy is not installed")
    old = _SCRCPY.get(serial)
    if old and old.poll() is None:
        return {"running": True, "pid": old.pid, "note": "already running"}
    args = [exe, "-s", serial, "--max-size", str(int(max_size)), "--max-fps", str(int(max_fps))]
    if turn_screen_off:
        args.append("--turn-screen-off")
    if stay_awake:
        args.append("--stay-awake")
    env = dict(os.environ)
    if os.environ.get("GADGETRY_ADB"):
        env["ADB"] = os.environ["GADGETRY_ADB"]               # scrcpy honours $ADB
    elif os.sep in adb_bin() and not os.environ.get("ADB"):
        env["ADB"] = adb_bin()                                # found off PATH (Windows/macOS SDK folders)
    p = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env, start_new_session=True,
                         **NO_WINDOW)
    _SCRCPY[serial] = p
    return {"running": True, "pid": p.pid, "cmd": " ".join(args)}


def scrcpy_stop(serial: str) -> dict:
    p = _SCRCPY.pop(serial, None)
    if p and p.poll() is None:
        p.terminate()
        try:
            p.wait(5)
        except subprocess.TimeoutExpired:
            p.kill()
    return {"running": False}


def scrcpy_stop_all():
    for s in list(_SCRCPY):
        scrcpy_stop(s)


# ---- logcat ------------------------------------------------------------------------------------------------
PRIORITIES = ("V", "D", "I", "W", "E", "F")


def pid_of(dev: Device, package: str, cp: caps.Caps | None = None) -> str:
    """The app's main process id, or ''. `pidof` where it exists, else `ps` (Android 6 has no pidof)."""
    cp = cp or caps.get(dev)
    if cp.has_tool("pidof"):
        pid = dev.read(f"pidof {package}").strip().split()
        return pid[0] if pid else ""
    for line in dev.read("ps" if cp.sdk < 26 else "ps -A").splitlines():
        cols = line.split()
        if len(cols) > 2 and cols[-1] == package and cols[1].isdigit():
            return cols[1]
    return ""


def logcat(dev: Device, ctx: Ctx, package: str = "", priority: str = "I", grep: str = "", tail: int = 300,
           max_lines: int = 20000) -> dict:
    """Stream logcat into the job log until stopped (or max_lines). Filtered by app pid, priority, text.
    Phones without `logcat --pid` (Android 6) are filtered here by the pid column instead."""
    dev.ctx = ctx                                     # one context: dry-run/log/cancel agree
    if priority not in PRIORITIES:
        raise BadInput(f"priority must be one of {PRIORITIES}")
    args = ["logcat", "-v", "threadtime", "-T", str(max(1, min(int(tail), 5000)))]
    pid_rx = None
    if package:
        if not PKG_RE.match(package):
            raise BadInput("invalid package")
        cp = caps.get(dev)
        pid = pid_of(dev, package, cp)
        if not pid:
            ctx.log(f"{package} is not running; start it and try again (showing nothing)")
            return {"lines": 0}
        if cp.has_tool("logcat --pid"):
            args += [f"--pid={pid}"]
        else:
            pid_rx = re.compile(rf"^\S+ \S+\s+{pid}\s")
    args.append(f"*:{priority}")
    p = subprocess.Popen(dev._cmd(*args), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **NO_WINDOW)
    if ctx.job:
        ctx.job.procs.append(p)
    n = 0
    rx = re.compile(re.escape(grep), re.I) if grep else None
    try:
        for raw in p.stdout:
            if ctx.cancelled():
                break
            line = raw.decode("utf-8", errors="replace").rstrip()
            if (rx and not rx.search(line)) or (pid_rx and not pid_rx.match(line)):
                continue
            ctx.log(line)
            n += 1
            if n >= max_lines:
                ctx.log(f"(stopped after {max_lines} lines)")
                break
    finally:
        if p.poll() is None:
            p.terminate()
            try:
                p.wait(3)
            except subprocess.TimeoutExpired:
                p.kill()
        p.stdout.close()
    return {"lines": n}


# ---- files under /sdcard -------------------------------------------------------------------------------------
def ls(dev: Device, path: str = "/sdcard") -> list[dict]:
    path = sdcard_path(path)
    out = dev.read(f"find {q(path + '/')} -mindepth 1 -maxdepth 1 -print0 | xargs -0 stat -c '%F|%s|%Y|%n' "
                   f"2>/dev/null")
    rows = []
    for line in out.splitlines():
        parts = line.split("|", 3)
        if len(parts) == 4 and parts[1].isdigit():
            name = parts[3].rstrip("/").rsplit("/", 1)[-1]
            rows.append({"name": name, "path": f"{path.rstrip('/')}/{name}", "dir": "directory" in parts[0],
                         "size": int(parts[1]), "mtime": int(parts[2]) if parts[2].isdigit() else 0})
    rows.sort(key=lambda r: (not r["dir"], r["name"].lower()))
    return rows


def downloads_dir(dev: Device) -> Path:
    d = home() / "downloads" / safe_name(dev.key())
    d.mkdir(parents=True, exist_ok=True)
    return d


def pull(dev: Device, ctx: Ctx, path: str, dest: str | None = None) -> Path:
    dev.ctx = ctx                                     # one context: dry-run/log/cancel agree
    path = sdcard_path(path)
    local = Path(dest).expanduser() if dest else downloads_dir(dev)
    local.mkdir(parents=True, exist_ok=True)
    ctx.log(f"pull {path} -> {local}")
    name = PurePosixPath(path).name
    if is_windows():                                  # "a:b.jpg" would become an NTFS stream; name the target
        name = win_name(name)
        r = dev.pull(path, str(local / name))
    else:
        r = dev.pull(path, str(local))
    if not r.ok:
        raise RuntimeError(r.out.strip()[:300])
    return local / name


def push(dev: Device, ctx: Ctx, local: str, remote_dir: str) -> dict:
    dev.ctx = ctx                                     # one context: dry-run/log/cancel agree
    remote_dir = sdcard_path(remote_dir)
    lp = Path(local).expanduser()
    if not lp.exists():
        raise BadInput(f"no such local file: {local}")
    target = f"{remote_dir.rstrip('/')}/{lp.name}"
    exists = dev.read(f"[ -e {q(target)} ] && echo yes").strip() == "yes"
    if exists:
        raise BadInput(f"{target} already exists on the phone; delete or rename it first")
    r = dev.change_adb(["push", str(lp), target], timeout=3600)
    if r.ok and not r.dry:
        UndoLog(dev.key()).add("push-file", target, [{"op": "adb", "args": ["push", lp.name, target]}],
                               [{"op": "shell", "cmd": f"rm -rf {q(target)}"}], batch=f"files-{stamp()}")
    return {"ok": r.ok, "dry": r.dry, "remote": target, "out": r.out.strip()[:300]}


TRASH_LIMIT = 2 << 30


def delete(dev: Device, ctx: Ctx, path: str, permanent: bool = False) -> dict:
    """Soft delete: copy to <home>/trash first so undo can push it back. Refuses /sdcard itself."""
    dev.ctx = ctx                                     # one context: dry-run/log/cancel agree
    path = sdcard_path(path)
    if path.rstrip("/") in ("/sdcard", "/storage/emulated/0", "/storage/self/primary") or path.count("/") < 2:
        raise BadInput("refusing to delete the root of shared storage")
    size = dev.read(f"du -sk {q(path)} 2>/dev/null").split()
    kb = int(size[0]) if size and size[0].isdigit() else 0
    undo = None
    if not permanent:
        if kb * 1024 > TRASH_LIMIT:
            raise BadInput(f"{path} is {kb // 1024} MB; too big for the trash. Pull it first or delete permanently.")
        trash_root = home() / "trash" / safe_name(dev.key())
        if ctx.dry_run:
            ctx.log(f"  [dry-run] would copy {path} to {trash_root / stamp()} before deleting")
        else:
            # one new folder per delete: two same-named files deleted within a second must not share a trash copy
            trash_root.mkdir(parents=True, exist_ok=True)
            trash = Path(tempfile.mkdtemp(prefix=stamp() + "-", dir=trash_root))
            r = dev.pull(path, str(trash))
            if not r.ok:
                raise RuntimeError(f"could not copy to trash first, nothing deleted: {r.out.strip()[:200]}")
            parent = path.rsplit("/", 1)[0] or "/sdcard"
            undo = [{"op": "push", "local": str(trash / Path(path).name), "remote": parent + "/"}]
    r = dev.change(f"rm -rf {q(path)}")
    if r.ok and not r.dry:
        UndoLog(dev.key()).add("delete-file", path, [{"op": "shell", "cmd": f"rm -rf {q(path)}"}], undo,
                               batch=f"files-{stamp()}", note="" if undo else "permanent", detail=f"{kb} KB")
    return {"ok": r.ok, "dry": r.dry, "trash": bool(undo)}


# ---- one-shot device commands --------------------------------------------------------------------------------
SIMPLE = {
    "trim-caches": ("pm trim-caches 999999999999", "Clear all app caches (Android frees cache until this much is free)"),
    "kill-all": ("am kill-all", "Kill all background processes"),
    "batterystats-reset": ("dumpsys batterystats --reset", "Reset battery statistics"),
    "wake": ("input keyevent KEYCODE_WAKEUP", "Wake the screen"),
    "lock": ("input keyevent KEYCODE_SLEEP", "Lock (screen off)"),
    "media-rescan": ("cmd media_provider scan /sdcard 2>/dev/null || am broadcast -a "
                     "android.intent.action.MEDIA_SCANNER_SCAN_FILE -d file:///sdcard", "Rescan media"),
}
REBOOT_MODES = {"system": [], "recovery": ["recovery"], "bootloader": ["bootloader"]}


def _why(dev: Device, r) -> dict:
    """Explanation for a refused change (Xiaomi/Oppo security switches block `input` and `settings put`)."""
    if r.ok or r.dry:
        return {}
    info = caps.classify(r.out, caps.get(dev))
    return {"why": info["message"]} if info else {}


def simple(dev: Device, ctx: Ctx, what: str) -> dict:
    dev.ctx = ctx                                     # one context: dry-run/log/cancel agree
    if what not in SIMPLE:
        raise BadInput(f"unknown command {what}")
    cmd, label = SIMPLE[what]
    ctx.log(label)
    r = dev.change(cmd)
    if r.ok and not r.dry:
        UndoLog(dev.key()).add(what, "device", [{"op": "shell", "cmd": cmd}], None, note="not reversible (harmless)")
    res = {"ok": r.ok, "dry": r.dry, "out": r.out.strip()[:500], **_why(dev, r)}
    if res.get("why"):
        ctx.log(f"  {res['why']}")
    return res


def reboot(dev: Device, ctx: Ctx, mode: str = "system") -> dict:
    dev.ctx = ctx                                     # one context: dry-run/log/cancel agree
    if mode not in REBOOT_MODES:
        raise BadInput(f"reboot mode must be one of {list(REBOOT_MODES)}")
    r = dev.change_adb(["reboot", *REBOOT_MODES[mode]], timeout=30)
    if r.ok and not r.dry:
        UndoLog(dev.key()).add("reboot", mode, [{"op": "adb", "args": ["reboot", *REBOOT_MODES[mode]]}], None)
    return {"ok": r.ok, "dry": r.dry}


def send_text(dev: Device, ctx: Ctx, text: str) -> dict:
    """Type text into the focused field (ASCII; spaces become %s as `input text` needs)."""
    dev.ctx = ctx                                     # one context: dry-run/log/cancel agree
    if not text or len(text) > 1000 or any(ord(c) < 32 or ord(c) > 126 for c in text):
        raise BadInput("text must be 1-1000 printable ASCII characters")
    r = dev.change(f"input text {q(text.replace(' ', '%s'))}")
    res = {"ok": r.ok, "dry": r.dry, **_why(dev, r)}
    if res.get("why"):
        ctx.log(f"  {res['why']}")
    return res


def open_url(dev: Device, ctx: Ctx, url: str) -> dict:
    dev.ctx = ctx                                     # one context: dry-run/log/cancel agree
    if not re.match(r"^(https?|geo|tel|mailto):[^\s'\"]{1,2000}$", url or ""):
        raise BadInput("only http(s), geo, tel and mailto URLs")
    r = dev.change(f"am start -a android.intent.action.VIEW -d {q(url)}")
    return {"ok": r.ok, "dry": r.dry, **_why(dev, r)}


# ---- accessibility / notification listeners / device admins ---------------------------------------------------
LISTENER_KEYS = {"accessibility": "enabled_accessibility_services",
                 "notification": "enabled_notification_listeners"}


def listeners(dev: Device) -> dict:
    """Apps with powerful hooks: worth reviewing (stalkerware usually sits here)."""
    out = {}
    for kind, key in LISTENER_KEYS.items():
        v = dev.read(f"settings get secure {key}").strip()
        out[kind] = [c for c in v.split(":") if c and c != "null"]
    admins = re.findall(r"admin=ComponentInfo\{([^}]+)\}", dev.read("dumpsys device_policy"))
    out["device_admin"] = sorted(set(admins))
    return out


def set_listener(dev: Device, ctx: Ctx, kind: str, component: str, enable: bool) -> dict:
    """Add/remove one component in enabled_accessibility_services / enabled_notification_listeners."""
    dev.ctx = ctx                                     # one context: dry-run/log/cancel agree
    if kind not in LISTENER_KEYS:
        raise BadInput("kind must be accessibility or notification")
    if not COMPONENT_RE.match(component):
        raise BadInput("component must look like com.pkg/.Service or com.pkg/com.pkg.Service")
    key = LISTENER_KEYS[kind]
    old = dev.read(f"settings get secure {key}").strip()
    items = [c for c in old.split(":") if c and c != "null"]
    if enable == (component in items):
        ctx.log(f"{component} already {'enabled' if enable else 'disabled'}")
        return {"ok": True, "unchanged": True}
    new = items + [component] if enable else [c for c in items if c != component]
    cmd = f"settings put secure {key} {q(':'.join(new))}" if new else f"settings delete secure {key}"
    if kind == "accessibility":
        cmd += f"; settings put secure accessibility_enabled {1 if new else 0}"
    r = dev.change(cmd)
    if r.ok and not r.dry:
        undo_cmd = f"settings put secure {key} {q(old)}" if old and old != "null" else f"settings delete secure {key}"
        if kind == "accessibility":
            undo_cmd += f"; settings put secure accessibility_enabled {1 if items else 0}"
        UndoLog(dev.key()).add(f"{kind}-listener", component, [{"op": "shell", "cmd": cmd}],
                               [{"op": "shell", "cmd": undo_cmd}], detail="enable" if enable else "disable")
    return {"ok": r.ok, "dry": r.dry, **_why(dev, r)}

