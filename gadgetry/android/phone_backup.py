#!/usr/bin/env python3
"""phone_backup: plug in an Android phone, back up everything over ADB. No root, no phone-side app needed.

  phone_backup.py devices                  list connected phones and who they belong to
  phone_backup.py pull [--only ...]        back up the connected phone (incremental)
  phone_backup.py push --dry-run           show what a restore would put back (restore itself: not built yet)

What it does:
  providers  SMS + MMS + RCS (Google Messages mirrors RCS into the telephony mms table) and the call log,
             written in SMS Import/Export's exact format, so tools that read SMS IE exports import them
             unchanged and SMS IE's own Import can restore them. Contacts as one standard .vcf (any contacts app can
             import it). Only the latest export is kept. Device info: plain JSON. (Calendar isn't backed up.)
  files      shared-storage folders mirrored at their phone paths (files/sdcard/...). Changed files are
             overwritten (--keep-versions keeps old copies under versions/<run>/); files deleted on the phone
             are kept. manifest.sqlite remembers size/mtime/sha256 per phone path, all a later restore needs.

Output is counts only; it never prints message, contact or file contents.
Plain Python 3.10+, standard library only. Needs `adb` and USB debugging authorized on the phone.
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import datetime as dt
import fnmatch
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import time
import zipfile
from pathlib import Path, PurePosixPath

DEFAULT_DEST = Path(os.environ.get("PHONE_BACKUP_DEST", Path.home() / "PhoneBackups"))
REMOTE_TMP = "/data/local/tmp/phone_backup"

# ---- what to back up ---------------------------------------------------------------------------------------
# name: (phone dir, include globs (None = everything), exclude globs, on by default)
FILE_SETS: dict[str, tuple[str, list[str] | None, list[str], bool]] = {
    "recordings":   ("/sdcard/Recordings", None, [], True),                        # call recordings
    "gadgetbridge": ("/sdcard/Gadgetbridge", None, [], True),                      # daily DB auto-export, FIT, GPX
    "whatsapp":     ("/sdcard/Android/media/com.whatsapp/WhatsApp", None,
                     ["*/.Shared/*", "*/.trash/*", "*/.Thumbs/*", "*/.StickerThumbs/*",
                      "*/Databases/msgstore-*"], True),                # WhatsApp's dated rotations/increments
    "pictures":     ("/sdcard/Pictures", None, ["*/.thumbnails/*"], True),         # screenshots, screen recordings
    "movies":       ("/sdcard/Movies", None, [], True),
    "download":     ("/sdcard/Download", None, [], True),
    "documents":    ("/sdcard/Documents", None, [], True),
    "music":        ("/sdcard/Music", None, [], True),                        # includes audio recordings
    "voicerecorder": ("/sdcard/Android/data/com.dimowner.audiorecorder/files", None, [], True),
    "organicmaps":  ("/sdcard/Android/data/app.organicmaps/files", ["*.kml", "*.kmz", "*.kmb", "*.gpx"], [], True),
    "dcim":         ("/sdcard/DCIM", None, ["*/.thumbnails/*"], False),             # Syncthing handles it; --with dcim
}
# Calendar is left to its own sync app.
PROVIDER_PARTS = ("messages", "calls", "contacts", "device")
# Caches no set should ever copy.
GLOBAL_EXCLUDE = ("*/.thumbnails/*",)
# Top-level /sdcard dirs that are known and deliberately not backed up (so the "unknown folders" check is quiet).
KNOWN_SKIP = {"Android", "Alarms", "Audiobooks", "Notifications", "Podcasts", "Ringtones"}

# ---- Windows ---------------------------------------------------------------------------------------------
# Only on Windows: no console window per adb call (from a windowed app), and phone paths mapped to names Windows
# accepts. Elsewhere both are no-ops, so Linux backups keep their exact layout (importers that read it rely on that).
WINDOWS = os.name == "nt"
_NOWIN: dict = {"creationflags": subprocess.CREATE_NO_WINDOW} if WINDOWS else {}
# Windows refuses < > : " / \ | ? * and control characters, trailing dots/spaces, and the device names CON, PRN,
# AUX, NUL, COM1-9, LPT1-9 (https://learn.microsoft.com/windows/win32/fileio/naming-a-file). They map to look-alike
# full-width characters: readable, deterministic (a re-run finds the same file) and distinct. /sdcard itself is
# case-insensitive, so two phone files never differ only in case. Same mapping as gadgetry's common.win_name.
_WIN_MAP = {ord(c): chr(ord(c) + 0xFEE0) for c in '<>:"\\|?*'}
_WIN_MAP.update({c: chr(0x2400 + c) for c in range(32)})
_WIN_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10)),
                 "COM\u00b9", "COM\u00b2", "COM\u00b3", "LPT\u00b9", "LPT\u00b2", "LPT\u00b3", "CONIN$", "CONOUT$"}


def win_segment(name: str) -> str:
    s = name.translate(_WIN_MAP)
    n = len(s.rstrip(". "))
    s = s[:n] + s[n:].replace(".", "\uff0e").replace(" ", "\u3000")
    stem, dot, ext = s.partition(".")
    if stem.upper().rstrip(" ") in _WIN_RESERVED:
        s = stem + "_" + dot + ext
    return s or "_"


def local_rel(phone_path: str, windows: bool | None = None) -> str:
    """/sdcard/DCIM/a:b.jpg -> 'sdcard/DCIM/a:b.jpg' (Linux, macOS: unchanged) or 'sdcard/DCIM/a\uff1ab.jpg' (Windows)."""
    rel = phone_path.lstrip("/")
    if not (WINDOWS if windows is None else windows):
        return rel
    return "/".join(win_segment(seg) for seg in rel.split("/"))


def _seg(name: str) -> str:
    return win_segment(name) if WINDOWS else name


PDU_FROM = "137"
ROW_RE = re.compile(r"^Row: (\d+) ", re.M)


def log(*a):
    print(*a, flush=True)


# ---- adb ---------------------------------------------------------------------------------------------------
class Adb:
    def __init__(self, serial: str):
        self.serial = serial

    def _cmd(self, *args):
        return ["adb", "-s", self.serial, *args]

    @staticmethod
    def _gone(stderr: bytes) -> bool:
        return any(m in stderr for m in (b"not found", b"offline", b"no devices", b"closed"))

    def alive(self) -> bool:
        p = subprocess.run(["adb", "-s", self.serial, "get-state"], capture_output=True, text=True, **_NOWIN)
        return p.stdout.strip() == "device"

    def wait_back(self, timeout=120):
        """The USB link can reset for a second (seen on a Moto mid-pull); wait for the phone to come back."""
        log(f"  phone disconnected; waiting up to {timeout}s for it to come back...")
        try:
            subprocess.run(["adb", "-s", self.serial, "wait-for-device"], timeout=timeout, capture_output=True,
                           **_NOWIN)
        except subprocess.TimeoutExpired:
            raise RuntimeError("phone did not come back; re-run to resume (only missing files are pulled)")
        time.sleep(2)
        log("  phone is back")

    def out(self, cmd: str, check=True) -> bytes:
        """Run a shell command on the phone; stdout as bytes (exec-out: binary-safe, no CRLF mangling)."""
        p = subprocess.run(self._cmd("exec-out", cmd), capture_output=True, **_NOWIN)
        if p.returncode != 0 and self._gone(p.stderr) and not self.alive():
            self.wait_back()
            p = subprocess.run(self._cmd("exec-out", cmd), capture_output=True, **_NOWIN)
        if check and p.returncode != 0:
            raise RuntimeError(f"adb failed ({p.returncode}): {cmd[:120]}: {p.stderr.decode(errors='replace')[:300]}")
        return p.stdout

    def text(self, cmd: str) -> str:
        return self.out(cmd).decode("utf-8", errors="surrogateescape")

    def prop(self, name: str) -> str:
        return self.text(f"getprop {name}").strip()

    def push_bytes(self, data: bytes, remote: str):
        p = subprocess.run(self._cmd("shell", f"cat > {shlex.quote(remote)}"), input=data, capture_output=True,
                           **_NOWIN)
        if p.returncode != 0 and self._gone(p.stderr) and not self.alive():
            self.wait_back()
            p = subprocess.run(self._cmd("shell", f"cat > {shlex.quote(remote)}"), input=data, capture_output=True,
                           **_NOWIN)
        if p.returncode != 0:
            raise RuntimeError(f"writing {remote} failed: {p.stderr.decode(errors='replace')[:200]}")

    def stream(self, cmd: str) -> subprocess.Popen:
        return subprocess.Popen(self._cmd("exec-out", cmd), stdout=subprocess.PIPE, stderr=subprocess.PIPE, **_NOWIN)


def connected_devices() -> list[dict]:
    p = subprocess.run(["adb", "devices", "-l"], capture_output=True, text=True, **_NOWIN)
    devs = []
    for line in p.stdout.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2:
            # the state can be several words ("no permissions (...udev rules...); see [url]"): up to the first k:v
            i = 1
            while i < len(parts) and not re.match(r"^[a-z_]+:\S", parts[i]):
                i += 1
            state = " ".join(parts[1:i])
            d = {"serial": parts[0], "state": "no permissions" if state.startswith("no permissions") else state}
            for kv in parts[i:]:
                if ":" in kv:
                    k, v = kv.split(":", 1)
                    d[k] = v
            devs.append(d)
    return devs


# ---- content provider dumping ------------------------------------------------------------------------------
# `content query` prints "Row: N col=val, col=val, ..." with raw values (newlines included), NULL as "NULL" and
# blobs as "BLOB". We discover the column list once, validate it against the provider (a bogus column makes the
# query fail), then split every row on the known ", <col>=" boundaries in order. That's unambiguous unless a
# value literally contains ", <next column name>=", and the row count is cross-checked.
class Provider:
    def __init__(self, adb: Adb):
        self.adb = adb

    def _query_raw(self, uri, projection=None, where=None, sort=None) -> str:
        cmd = f"content query --uri {shlex.quote(uri)}"
        if projection:
            cmd += " --projection " + shlex.quote(":".join(projection))
        if where:
            cmd += " --where " + shlex.quote(where)
        if sort:
            cmd += " --sort " + shlex.quote(sort)
        return self.adb.text(cmd + " 2>&1")

    def columns(self, uri, where=None) -> list[str]:
        first = self._query_raw(uri, where=where, sort="_id LIMIT 1") if where is None else \
            self._query_raw(uri, where=where)
        m = ROW_RE.search(first)
        if not m:
            if re.search(r"SecurityException|Permission Denial", first):   # refused (Xiaomi/Oppo security switch):
                raise RuntimeError(f"{uri}: access denied: {first.strip().splitlines()[0][:200]}")   # not "0 rows"
            return []
        line = first[m.end():]
        nxt = ROW_RE.search(line)
        rec = line[: nxt.start()] if nxt else line
        cands = []
        for mm in re.finditer(r"(?:^|, )([A-Za-z_][A-Za-z0-9_]*)=", rec):
            if mm.group(1) not in cands:
                cands.append(mm.group(1))
        # Validate: drop anything the provider rejects (a key-looking string inside a value).
        for _ in range(len(cands)):
            out = self._query_raw(uri, projection=cands, sort="_id LIMIT 1" if "_id" in cands else None)
            bad = re.search(r"no such column: ([A-Za-z0-9_]+)|Invalid column ([A-Za-z0-9_]+)", out)
            if not bad:
                break
            cands.remove(bad.group(1) or bad.group(2))
        return cands

    def query(self, uri, columns=None, where=None, sort=None) -> list[dict]:
        cols = columns or self.columns(uri, where=None)
        if not cols:
            return []
        raw = self._query_raw(uri, projection=cols, where=where, sort=sort)
        if raw.startswith("No result found"):
            return []
        if not raw.startswith("Row: "):
            raise RuntimeError(f"{uri}: unexpected output: {raw[:200]!r}")
        # Row starts: "Row: <n> <col0>=" with n counting up from 0.
        starts, n, pos = [], 0, 0
        head = f" {cols[0]}="
        while True:
            tok = f"Row: {n}{head}"
            i = raw.find(tok, pos) if n == 0 else raw.find("\n" + tok, pos)
            if i < 0:
                break
            i = i if n == 0 else i + 1
            starts.append(i)
            pos = i + len(tok)
            n += 1
        rows = []
        for k, s in enumerate(starts):
            e = starts[k + 1] - 1 if k + 1 < len(starts) else len(raw)
            rec = raw[s:e]
            rec = rec[rec.index(" ", 5) + 1:]          # drop "Row: n "
            if k + 1 == len(starts):
                rec = rec.rstrip("\n")
            rows.append(self._split(rec, cols))
        return rows

    @staticmethod
    def _split(rec: str, cols: list[str]) -> dict:
        row, pos = {}, 0
        for i, c in enumerate(cols):
            key = f"{c}="
            if not rec.startswith(key, pos):
                raise RuntimeError(f"row parse error at column {c}")
            vstart = pos + len(key)
            if i + 1 < len(cols):
                nxt = rec.find(f", {cols[i + 1]}=", vstart)
                if nxt < 0:
                    raise RuntimeError(f"row parse error after column {c}")
                val, pos = rec[vstart:nxt], nxt + 2
            else:
                val = rec[vstart:]
            row[c] = val
        return row

    def count(self, uri, where=None) -> int:
        return len(ROW_RE.findall(self._query_raw(uri, projection=["_id"], where=where)))


def strip_nulls(row: dict) -> dict:
    """SMS IE format: every value is a string, NULL columns are simply absent."""
    return {k: v for k, v in row.items() if v != "NULL"}


# ---- backup store ------------------------------------------------------------------------------------------
SCHEMA = """
CREATE TABLE IF NOT EXISTS file (
  path TEXT PRIMARY KEY,          -- phone path, e.g. /sdcard/Recordings/Call/x.ogg
  fileset TEXT NOT NULL,
  size INTEGER NOT NULL, mtime INTEGER NOT NULL, sha256 TEXT NOT NULL,
  first_seen TEXT NOT NULL, last_seen TEXT NOT NULL,
  gone_since TEXT                 -- set when the file disappears from the phone (the copy is kept)
);
CREATE TABLE IF NOT EXISTS export (
  run TEXT NOT NULL, part TEXT NOT NULL, file TEXT NOT NULL, sha256 TEXT NOT NULL, rows INTEGER,
  PRIMARY KEY (run, part)
);
CREATE TABLE IF NOT EXISTS run (
  id TEXT PRIMARY KEY, started TEXT, finished TEXT, summary TEXT
);
"""


class Store:
    def __init__(self, root: Path):
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(root / "manifest.sqlite")
        self.db.executescript(SCHEMA)

    def local_path(self, phone_path: str) -> Path:
        return self.root / "files" / local_rel(phone_path)


def load_devices(dest: Path) -> dict:
    f = dest / "devices.json"
    return json.loads(f.read_text()) if f.exists() else {}


def save_devices(dest: Path, devs: dict):
    dest.mkdir(parents=True, exist_ok=True)
    tmp = dest / "devices.json.tmp"
    tmp.write_text(json.dumps(devs, indent=2, sort_keys=True))
    tmp.replace(dest / "devices.json")


def identify(adb: Adb, dest: Path) -> tuple[dict, Path]:
    """Device -> owner. Unknown phones are registered as 'unassigned' (edit devices.json to assign a user)."""
    info = {
        "serial": adb.prop("ro.serialno") or adb.serial,
        "model": adb.prop("ro.product.model"),
        "manufacturer": adb.prop("ro.product.manufacturer"),
        "android": adb.prop("ro.build.version.release"),
        "build": adb.prop("ro.build.display.id"),
    }
    devs = load_devices(dest)
    rec = devs.get(info["serial"])
    if not rec:
        rec = {"user": "unassigned", "label": f"{info['manufacturer']} {info['model']}".strip(),
               "first_seen": dt.datetime.now().isoformat(timespec="seconds")}
        devs[info["serial"]] = rec
        log(f"new device {info['model']} registered as user 'unassigned' (set its user in {dest / 'devices.json'})")
    rec.update({k: info[k] for k in ("model", "android", "build")})
    rec["last_seen"] = dt.datetime.now().isoformat(timespec="seconds")
    save_devices(dest, devs)
    model = re.sub(r"[^A-Za-z0-9._-]+", "_", info["model"]).strip("_") or "phone"
    root = dest / _seg(rec["user"]) / _seg(f"{model}-{info['serial']}")
    return {**info, **rec}, root


# ---- providers ---------------------------------------------------------------------------------------------
class ProviderBackup:
    """Writes exports/<part>-DATE.<ext>, keeping only the latest export of each part (no dated history)."""

    def __init__(self, adb: Adb, store: Store, run_id: str, stamp: str):
        self.adb, self.store, self.run_id, self.stamp = adb, store, run_id, stamp
        self.p = Provider(adb)
        self.out_dir = store.root / "exports"
        self.summary: dict[str, int] = {}

    def _previous(self, part: str) -> tuple[Path, str] | None:
        r = self.store.db.execute("SELECT file, sha256 FROM export WHERE part=? ORDER BY run DESC LIMIT 1",
                                  (part,)).fetchone()
        return (self.store.root / r[0], r[1]) if r and (self.store.root / r[0]).exists() else None

    def _finish(self, part: str, tmp: Path, final: Path, rows: int):
        """tmp is the freshly written export. Replace the previous one unless the content is identical."""
        if rows == 0:                                              # nothing on the phone: keep any older export
            tmp.unlink()
            log(f"  {part}: 0 rows on the phone, nothing written")
            self.summary[part] = 0
            return
        sha = sha256_file(tmp)
        prev = self._previous(part)
        if prev and prev[1] == sha:
            tmp.unlink()
            log(f"  {part}: {rows} rows, unchanged since last run")
        else:
            tmp.replace(final)
            if prev and prev[0] != final:
                prev[0].unlink()
            self.store.db.execute("DELETE FROM export WHERE part=?", (part,))
            self.store.db.execute("INSERT INTO export VALUES (?,?,?,?,?)",
                                  (self.run_id, part, final.relative_to(self.store.root).as_posix(), sha, rows))
            log(f"  {part}: {rows} rows -> {final.relative_to(self.store.root)}")
        self.store.db.commit()
        self.summary[part] = rows

    def _write_json(self, part: str, ext_obj):
        final = self.out_dir / f"{part}-{self.stamp}.json"
        tmp = self.out_dir / f".{part}.tmp"
        write_json(tmp, ext_obj)
        return tmp, final

    def calls(self):
        rows = [strip_nulls(r) for r in self.p.query("content://call_log/calls")]
        tmp, final = self._write_json("calls", rows)
        self._finish("calls", tmp, final, len(rows))

    def contacts(self):
        """Every contact as one vCard file. First choice is Android's own exporter (as_multi_vcard, what the
        Contacts app's Export uses: complete, photos included). If the shell may not read it, the vCards are
        built from the data table instead (names, numbers, emails, addresses, org, notes, birthdays; no photos)."""
        ids = self.p.query("content://com.android.contacts/contacts", columns=["_id", "lookup"], sort="_id")
        keys = [r["lookup"] for r in ids if r.get("lookup") not in (None, "", "NULL")]
        vcf = self._vcards_exported(keys) if keys else ""
        how = "Android's exporter"
        if keys and vcf.count("BEGIN:VCARD") < len(keys):
            vcf, how = self._vcards_built(), "built from contact data, no photos"
        final = self.out_dir / f"contacts-{self.stamp}.vcf"
        tmp = self.out_dir / ".contacts.tmp"
        tmp.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(vcf, encoding="utf-8", newline="")
        n = vcf.count("BEGIN:VCARD")
        if n:
            log(f"  contacts: {how}")
        self._finish("contacts", tmp, final, n)

    def _vcards_exported(self, keys: list[str], chunk=50) -> str:
        import urllib.parse
        out = []
        for i in range(0, len(keys), chunk):
            uri = ("content://com.android.contacts/contacts/as_multi_vcard/"
                   + urllib.parse.quote(":".join(keys[i:i + chunk]), safe=""))
            b = self.adb.out(f"content read --uri {shlex.quote(uri)}", check=False)
            text = b.decode("utf-8", "replace")
            if not text.lstrip().startswith("BEGIN:VCARD"):
                return ""                                          # refused or unsupported: use the fallback
            out.append(text.replace("\r\n", "\n").replace("\n", "\r\n").rstrip("\r\n") + "\r\n")
        return "".join(out)

    def _vcards_built(self) -> str:
        cols = ["contact_id", "display_name", "mimetype"] + [f"data{i}" for i in range(1, 11)]
        rows = self.p.query("content://com.android.contacts/data", columns=cols, sort="contact_id")
        return vcards_from_rows(rows)

    def messages(self):
        sms = [strip_nulls(r) for r in self.p.query("content://sms")]
        mms = [strip_nulls(r) for r in self.p.query("content://mms")]
        addrs = [strip_nulls(r) for r in self.p.query("content://mms/addr")]
        parts = [strip_nulls(r) for r in self.p.query("content://mms/part")]
        addr_by_msg: dict[str, list] = {}
        for a in addrs:
            addr_by_msg.setdefault(a.get("msg_id"), []).append(a)
        part_by_msg: dict[str, list] = {}
        need: list[tuple[str, str]] = []                           # (part _id, file name)
        mms_ids = {m.get("_id") for m in mms}
        for p in sorted(parts, key=lambda p: (int(p.get("mid", 0)), int(p.get("seq", 0) or 0))):
            if p.get("mid") not in mms_ids:                        # orphan part (no message row): SMS IE skips these
                continue
            if p.get("_data"):
                fname = PurePosixPath(p["_data"]).name or f"MISSING_FILENAME{p['_id']}{p.get('cl', '')}"
                p["_data"] = p["_data"] if PurePosixPath(p["_data"]).name else fname
                need.append((p["_id"], fname))
            part_by_msg.setdefault(p.get("mid"), []).append(p)
        for m in mms:
            mine = addr_by_msg.get(m.get("_id"), [])
            sender = next((a for a in mine if a.get("type") == PDU_FROM), None)
            if sender:
                m["__sender_address"] = sender
            if mine:
                m["__recipient_addresses"] = [a for a in mine if a.get("type") != PDU_FROM]
            if m.get("_id") in part_by_msg:
                m["__parts"] = part_by_msg[m["_id"]]

        # Attachments: reuse the bytes already in the previous zip; only fetch new ones from the phone.
        prev = self._previous("messages")
        try:
            old = zipfile.ZipFile(prev[0]) if prev else None
        except (zipfile.BadZipFile, OSError):                      # damaged: fetch everything again instead
            old = None
        old_names = set(old.namelist()) if old else set()
        todo = [(pid, f) for pid, f in need if "data/" + f not in old_names]
        with cf.ThreadPoolExecutor(6) as ex:                       # each `content` call costs ~1 s on the phone
            fetched = dict(zip((f for _, f in todo),
                               ex.map(lambda it: self.adb.out(f"content read --uri content://mms/part/{it[0]}",
                                                              check=False), todo)))
        final = self.out_dir / f"messages-{self.stamp}.zip"
        tmp = self.out_dir / ".messages.tmp"
        tmp.parent.mkdir(parents=True, exist_ok=True)
        nd = "".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n" for r in sms + mms)
        missing = 0
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr(zinfo("messages.ndjson"), nd)
            for _, fname in need:
                b = fetched.get(fname) or (old.read("data/" + fname) if "data/" + fname in old_names else None)
                if not b:
                    missing += 1
                    continue
                zi = zinfo("data/" + fname)
                zi.compress_type = zipfile.ZIP_STORED
                z.writestr(zi, b)
        if old:
            old.close()
        n_new = sum(1 for b in fetched.values() if b)
        rcs = sum(1 for m in mms if m.get("tr_id", "").startswith("proto:"))
        self.summary.update(sms=len(sms), mms=len(mms) - rcs, rcs=rcs, mms_files=len(need),
                            mms_files_fetched=n_new, mms_files_missing=missing)
        log(f"  messages: {len(sms)} SMS, {len(mms) - rcs} MMS, {rcs} RCS, {len(need)} attachments "
            f"({n_new} newly fetched, {missing} unreadable)")
        self._finish("messages", tmp, final, len(sms) + len(mms))

    def device(self):
        """App list and settings: what you'd want in front of you when setting up a replacement phone."""
        pk = ""
        for flags in ("-f -U -i --show-versioncode", "-f -U -i", "-f -i"):      # Android 9+, 8, older
            pk = self.adb.out(f"pm list packages {flags} --user 0", check=False).decode("utf-8", "surrogateescape")
            if "package:" in pk:
                break
        else:
            raise RuntimeError("pm list packages printed nothing")
        apps = []
        for line in pk.splitlines():
            m = re.match(r"package:(\S+)=(\S+)\s*(.*)$", line)      # apk path=pkg  versionCode:N installer=X uid:N
            if m:
                kv = dict(re.findall(r"(\w+)[:=](\S+)", m[3]))
                apps.append({"apk": m[1], "package": m[2], "version_code": kv.get("versionCode"),
                             "uid": kv.get("uid"), "installer": kv.get("installer"),
                             "system": not m[1].startswith("/data/")})
        user_pk = set(self.adb.text("pm list packages -3 --user 0").replace("package:", "").split())
        for a in apps:
            a["user_installed"] = a["package"] in user_pk
        settings = {ns: dict(l.split("=", 1) for l in self.adb.text(f"settings list {ns}").splitlines() if "=" in l)
                    for ns in ("system", "secure", "global")}
        props = dict(re.findall(r"^\[([^\]]+)\]: \[(.*)\]$", self.adb.text("getprop"), re.M))
        tmp, final = self._write_json("device", {"apps": apps, "settings": settings, "props": props})
        self._finish("device", tmp, final, len(apps))


_MT = "vnd.android.cursor.item/"
_PHONE_TYPE = {"1": "HOME", "2": "CELL", "3": "WORK", "4": "WORK,FAX", "5": "HOME,FAX", "6": "PAGER", "7": "OTHER",
               "12": "MAIN"}
_EMAIL_TYPE = {"1": "HOME", "2": "WORK", "3": "OTHER", "4": "CELL"}
_ADR_TYPE = {"1": "HOME", "2": "WORK", "3": "OTHER"}


def _vesc(v) -> str:
    v = "" if v in (None, "NULL") else str(v)
    return v.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\r\n", "\\n").replace("\n", "\\n")


def vcards_from_rows(rows: list[dict]) -> str:
    """contacts data-table rows (contact_id, display_name, mimetype, data1..data10) -> vCard 3.0 text, CRLF."""
    by: dict[str, list[dict]] = {}
    for r in rows:
        by.setdefault(r.get("contact_id", ""), []).append(r)
    cards = []
    for cid in sorted(by, key=lambda c: int(c) if c.isdigit() else 0):
        rs = by[cid]
        g = lambda r, i: "" if r.get(f"data{i}") in (None, "NULL") else r[f"data{i}"]
        lines = ["BEGIN:VCARD", "VERSION:3.0"]
        fn = next((r["display_name"] for r in rs if r.get("display_name") not in (None, "", "NULL")), "")
        name = next((r for r in rs if r.get("mimetype") == _MT + "name"), None)
        if name:
            fn = fn or g(name, 1)
            lines.append("N:" + ";".join(_vesc(g(name, i)) for i in (3, 2, 5, 4, 6)))
        else:
            lines.append("N:" + _vesc(fn) + ";;;;")
        lines.insert(2, "FN:" + _vesc(fn))
        for r in rs:
            mt = (r.get("mimetype") or "").removeprefix(_MT)
            if mt == "phone_v2" and g(r, 1):
                lines.append(f"TEL;TYPE={_PHONE_TYPE.get(g(r, 2), 'VOICE')}:{_vesc(g(r, 1))}")
            elif mt == "email_v2" and g(r, 1):
                lines.append(f"EMAIL;TYPE=INTERNET,{_EMAIL_TYPE.get(g(r, 2), 'OTHER')}:{_vesc(g(r, 1))}")
            elif mt == "postal-address_v2" and (g(r, 1) or g(r, 4)):
                parts = [g(r, 5), g(r, 6), g(r, 4) or g(r, 1), g(r, 7), g(r, 8), g(r, 9), g(r, 10)]
                lines.append(f"ADR;TYPE={_ADR_TYPE.get(g(r, 2), 'OTHER')}:" + ";".join(_vesc(x) for x in parts))
            elif mt == "organization" and (g(r, 1) or g(r, 4)):
                if g(r, 1):
                    lines.append("ORG:" + _vesc(g(r, 1)))
                if g(r, 4):
                    lines.append("TITLE:" + _vesc(g(r, 4)))
            elif mt == "note" and g(r, 1):
                lines.append("NOTE:" + _vesc(g(r, 1)))
            elif mt == "nickname" and g(r, 1):
                lines.append("NICKNAME:" + _vesc(g(r, 1)))
            elif mt == "website" and g(r, 1):
                lines.append("URL:" + _vesc(g(r, 1)))
            elif mt == "contact_event" and g(r, 2) == "3" and g(r, 1):
                lines.append("BDAY:" + _vesc(g(r, 1)))
        lines.append("END:VCARD")
        cards.append("\r\n".join(lines) + "\r\n")
    return "".join(cards)


def zinfo(name):
    zi = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))     # fixed: same content -> same zip bytes
    zi.compress_type = zipfile.ZIP_DEFLATED
    return zi


def write_json(path: Path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    tmp.replace(path)


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# ---- files -------------------------------------------------------------------------------------------------
class FileBackup:
    BATCH_BYTES = 1 << 30

    def __init__(self, adb: Adb, store: Store, run_id: str, keep_versions=False):
        self.adb, self.store, self.run_id, self.keep_versions = adb, store, run_id, keep_versions
        self.now = dt.datetime.now().isoformat(timespec="seconds")

    def list_remote(self, base: str) -> list[tuple[str, int, int]]:
        q = shlex.quote(base)
        # Not `find -exec stat {} +`: toybox silently drops most files in big trees ("Argument list too long";
        # 2,679 of 77,890 listed on a Moto). xargs -0 batches correctly.
        out = self.adb.text(f"[ -d {q} ] && find {q} -type f -print0 | xargs -0 stat -c '%s %Y %n' 2>/dev/null")
        files, odd = [], 0
        for line in out.splitlines():
            m = re.match(r"(\d+) (\d+) (.+)$", line)
            if m:
                try:
                    m[3].encode("utf-8")
                except UnicodeEncodeError:                         # name isn't valid UTF-8 (surrogateescape'd):
                    odd += 1                                       # the list file / manifest can't hold it
                    continue
                files.append((m[3], int(m[1]), int(m[2])))
        if odd:
            log(f"  {base}: {odd} file(s) with names that aren't valid UTF-8 skipped (rename them on the phone)")
        return files

    def gadgetbridge_export(self, base: str):
        """Ask Gadgetbridge for a fresh DB export (needs Settings -> Intent API -> allow database export)."""
        if not self.adb.text("pm path nodomain.freeyourgadget.gadgetbridge").strip():
            return
        db = shlex.quote(f"{base}/Gadgetbridge.db")
        before = self.adb.text(f"stat -c %Y {db} 2>/dev/null").strip()
        self.adb.out("am broadcast -a nodomain.freeyourgadget.gadgetbridge.command.TRIGGER_EXPORT "
                     "-p nodomain.freeyourgadget.gadgetbridge", check=False)
        for _ in range(30):
            time.sleep(1)
            now = self.adb.text(f"stat -c %Y {db} 2>/dev/null").strip()
            if now and now != before:
                time.sleep(2)                                      # let the copy finish
                log("  gadgetbridge: fresh DB export written")
                return
        log("  gadgetbridge: export trigger got no response; using the last auto-export")

    @staticmethod
    def wanted(path: str, inc, exc) -> bool:
        if any(fnmatch.fnmatch(path, g) for g in (*exc, *GLOBAL_EXCLUDE)):
            return False
        return inc is None or any(fnmatch.fnmatch(PurePosixPath(path).name, g) for g in inc)

    def readable(self, base: str) -> bool:
        """Android 11+ restricts /sdcard/Android/data; some phones let adb read it, some don't. A refusal must
        not look like "0 files". Other folders are always readable when they exist."""
        if "/Android/data/" not in base + "/":
            return True
        q = shlex.quote(base)
        res = self.adb.out(f"if [ -d {q} ]; then ls {q} >/dev/null 2>&1 && echo ok || echo no; "
                           f"elif ls /sdcard/Android/data >/dev/null 2>&1; then echo ok; else echo no; fi",
                           check=False).decode(errors="replace").strip()
        return res != "no"

    def run(self, name: str, base: str, inc, exc) -> dict:
        db = self.store.db
        if not self.readable(base):
            log(f"  {name}: {base} is not readable on this phone (Android 11+ keeps Android/data private on some "
                f"phones); nothing backed up for it")
            return {"files": 0, "pulled": 0, "bytes": 0, "gone": 0, "unreadable": True}
        if name == "gadgetbridge":
            self.gadgetbridge_export(base)
        remote = [f for f in self.list_remote(base) if self.wanted(f[0], inc, exc)]
        known = {r[0]: (r[1], r[2]) for r in db.execute("SELECT path, size, mtime FROM file WHERE fileset=?", (name,))}
        todo = [f for f in remote if known.get(f[0]) != (f[1], f[2]) or not self.store.local_path(f[0]).exists()]
        seen = {f[0] for f in remote}
        db.executemany("UPDATE file SET last_seen=?, gone_since=NULL WHERE path=?",
                       [(self.now, p) for p in seen if p in known])
        gone = [p for p in known if p not in seen]
        db.executemany("UPDATE file SET gone_since=coalesce(gone_since, ?) WHERE path=?", [(self.now, p) for p in gone])
        db.commit()
        total = sum(f[1] for f in todo)
        log(f"  {name}: {len(remote)} files on phone, {len(todo)} new/changed ({total / 1e6:.1f} MB), "
            f"{len(gone)} gone from phone")
        got = 0
        batch, size = [], 0
        for f in todo:
            batch.append(f)
            size += f[1]
            if size >= self.BATCH_BYTES:
                got += self._pull_batch(name, batch)
                batch, size = [], 0
        if batch:
            got += self._pull_batch(name, batch)
        return {"files": len(remote), "pulled": got, "bytes": total, "gone": len(gone)}

    def _pull_batch(self, name, batch, attempt=0) -> int:
        """One tar stream for many files: far faster than adb pull per file, and keeps mtimes. If the USB link
        drops mid-stream, wait for the phone and continue with the files not yet written."""
        listing = "".join(p + "\n" for p, _, _ in batch).encode()
        lst = f"{REMOTE_TMP}/list"
        self.adb.out(f"mkdir -p {REMOTE_TMP}")
        self.adb.push_bytes(listing, lst)
        expect = {p.lstrip("/"): (p, s, m) for p, s, m in batch}
        proc = self.adb.stream(f"tar -cf - -T {lst} 2>/dev/null")
        n, t0, nbytes, done = 0, time.time(), 0, set()
        tmp = None
        finished, local_err = False, None
        try:
            with tarfile.open(fileobj=proc.stdout, mode="r|") as tar:
                for ti in tar:
                    if not ti.isfile() or ti.name not in expect:
                        continue
                    phone_path, _, mtime = expect[ti.name]
                    dst = self.store.local_path(phone_path)
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    tmp = dst.with_name(dst.name + ".part")
                    h = hashlib.sha256()
                    src = tar.extractfile(ti)
                    with open(tmp, "wb") as fh:
                        for chunk in iter(lambda: src.read(1 << 20), b""):
                            h.update(chunk)
                            fh.write(chunk)
                        if fh.tell() != ti.size:
                            raise tarfile.ReadError("truncated member")
                    sha = h.hexdigest()
                    old = self.store.db.execute("SELECT sha256 FROM file WHERE path=?", (phone_path,)).fetchone()
                    if self.keep_versions and dst.exists() and old and old[0] != sha:   # keep the old version
                        v = self.store.root / "versions" / self.run_id / local_rel(phone_path)
                        v.parent.mkdir(parents=True, exist_ok=True)
                        shutil.move(dst, v)
                    tmp.replace(dst)
                    tmp = None
                    os.utime(dst, (mtime, mtime))
                    self.store.db.execute(
                        "INSERT INTO file VALUES (?,?,?,?,?,?,?,NULL) ON CONFLICT(path) DO UPDATE SET "
                        "size=excluded.size, mtime=excluded.mtime, sha256=excluded.sha256, "
                        "last_seen=excluded.last_seen, gone_since=NULL",
                        (phone_path, name, ti.size, mtime, sha, self.now, self.now))
                    done.add(phone_path)
                    n += 1
                    nbytes += ti.size
                    if n % 200 == 0:
                        self.store.db.commit()
            finished = True
        except (tarfile.ReadError, EOFError):
            pass                                                   # stream cut off; handled below
        except OSError as e:                                       # writing here failed (disk full, permissions):
            local_err = e                                          # not the phone's fault, so don't hide it
        finally:
            if tmp is not None and tmp.exists():
                tmp.unlink()                                       # never leave a half-written file
            if not finished and proc.poll() is None:
                proc.kill()                                        # nobody reads the rest: tar would block forever
        proc.communicate()                                         # reap it and close its pipes
        self.store.db.commit()
        if local_err is not None:
            raise local_err
        secs = max(time.time() - t0, 0.001)
        if nbytes > 20e6:
            log(f"    {n} files, {nbytes / 1e6:.0f} MB at {nbytes / 1e6 / secs:.1f} MB/s")
        rest = [f for f in batch if f[0] not in done]
        if rest and not self.adb.alive() and attempt < 3:
            self.adb.wait_back()
            return n + self._pull_batch(name, rest, attempt + 1)
        if rest:
            log(f"    {len(rest)} files could not be read (changed or deleted mid-run?)")
        return n

    def unknown_dirs(self, enabled_sets) -> list[str]:
        tops = [l.strip() for l in self.adb.text("ls -1 /sdcard").splitlines() if l.strip()]
        covered = {PurePosixPath(FILE_SETS[s][0]).parts[2] for s in FILE_SETS
                   if FILE_SETS[s][0].count("/") == 2}
        out = []
        for t in tops:
            if t in covered or t in KNOWN_SKIP:
                continue
            q = shlex.quote(f"/sdcard/{t}")
            if self.adb.text(f"[ -d {q} ] && find {q} -type f | head -1").strip():
                out.append(t)
        return out


# ---- phone UI (for apps with no API: drives the screen by resource id / text) ------------------------------
class Ui:
    def __init__(self, adb: Adb):
        self.adb = adb

    def screen_ready(self) -> bool:
        p = self.adb.text("dumpsys power | grep -m1 mWakefulness=; dumpsys window | grep -m1 isKeyguardShowing")
        return "Awake" in p and "isKeyguardShowing=false" in p

    def nodes(self) -> list[dict]:
        x = self.adb.text(f"uiautomator dump {REMOTE_TMP}/ui.xml >/dev/null 2>&1; cat {REMOTE_TMP}/ui.xml; "
                          f"rm -f {REMOTE_TMP}/ui.xml")
        out = []
        for m in re.finditer(r"<node [^>]*>", x):
            a = dict(re.findall(r'([a-z-]+)="([^"]*)"', m.group(0)))
            out.append({"text": a.get("text", ""), "desc": a.get("content-desc", ""),
                        "rid": a.get("resource-id", "").split("/")[-1], "bounds": a.get("bounds", "")})
        return out

    def find(self, q: str, nodes=None) -> dict | None:
        return next((n for n in (nodes if nodes is not None else self.nodes())
                     if q in (n["rid"], n["text"], n["desc"])), None)

    def tap_node(self, n: dict):
        a, b, c, d = map(int, re.findall(r"\d+", n["bounds"]))
        self.adb.out(f"input tap {(a + c) // 2} {(b + d) // 2}")

    def tap(self, q: str, timeout=10, scroll=False) -> bool:
        """Tap the first element whose resource id, text or description equals q (waits; optionally scrolls)."""
        end = time.time() + timeout
        while time.time() < end:
            n = self.find(q)
            if n:
                self.tap_node(n)
                time.sleep(1.2)
                return True
            if scroll:
                self.adb.out("input swipe 540 1900 540 1000 300")
            time.sleep(0.8)
        return False

    def key(self, k: str):
        self.adb.out(f"input keyevent {k}")


class WhatsAppBackup:
    """Settings -> Chats -> Chat backup -> Back up. WhatsApp writes a fresh local msgstore.db.crypt15 within
    seconds, then starts a Google Drive upload. Once the local file is copied off the phone the Drive part is
    pointless, so it's cancelled ("Cancel backup" -> "Cancel this backup"). WhatsApp ignores the cancel while it's
    "Preparing storage backup…", so if the backup is still running after that it's force-stopped and relaunched
    once (a force-stopped app gets no push notifications until it's started again), then closed."""
    PKG = "com.whatsapp"
    DB = "/sdcard/Android/media/com.whatsapp/WhatsApp/Databases/msgstore.db.crypt15"

    def __init__(self, adb: Adb):
        self.adb, self.ui = adb, Ui(adb)
        self.before = None
        self.started = False

    def _mtime(self):
        return self.adb.text(f"stat -c %Y {self.DB} 2>/dev/null").strip()

    def running(self) -> bool:
        # Live notifications are NotificationRecord lines; StatusBarNotification lines are the history archive.
        return any("NotificationRecord(" in l and "chat_history_backup" in l
                   for l in self.adb.text("dumpsys notification").splitlines())

    def start(self) -> bool:
        if not self.adb.text(f"pm path {self.PKG}").strip():
            return False
        if not self.ui.screen_ready():
            log("  whatsapp: phone is locked, can't trigger a backup (using the last automatic one)")
            return False
        self.adb.out(f"mkdir -p {REMOTE_TMP}")
        self.before = self._mtime()
        if self.running():
            log("  whatsapp: a backup is already running; waiting for it")
            self.started = True
            return True
        self.adb.out(f"monkey -p {self.PKG} -c android.intent.category.LAUNCHER 1 >/dev/null 2>&1")
        time.sleep(2.5)
        for _ in range(6):                                         # back out to the chat list if elsewhere
            nodes = self.ui.nodes()
            if self.ui.find("search_bar_inner_layout", nodes) and self.ui.find("More options", nodes):
                break
            self.ui.key("KEYCODE_BACK")
            time.sleep(1)
            if self.PKG not in self.adb.text("dumpsys activity activities | grep -m1 topResumedActivity"):
                self.adb.out(f"monkey -p {self.PKG} -c android.intent.category.LAUNCHER 1 >/dev/null 2>&1")
                time.sleep(2.5)
        steps = [("More options", False), ("Settings", False), ("Chats", True), ("Chat backup", True),
                 ("google_drive_backup_now_btn", False)]
        for q, scroll in steps:
            if not self.ui.tap(q, scroll=scroll):
                log(f"  whatsapp: couldn't find '{q}' on screen; backup not triggered")
                self.close()
                return False
        self.started = True
        log("  whatsapp: backup triggered")
        return True

    def wait_local(self, timeout=180) -> bool:
        if not self.started:
            return False
        end = time.time() + timeout
        while time.time() < end:
            if self._mtime() != self.before:
                time.sleep(3)                                      # let the write finish
                log("  whatsapp: fresh local backup written")
                return True
            time.sleep(3)
        log("  whatsapp: no new local backup yet; copying the last one")
        return False

    def finish(self, grace=30):
        """Called after the local backup has been copied: stop the Drive upload, close WhatsApp."""
        if not self.started:
            return
        if self.running():
            self.adb.out(f"monkey -p {self.PKG} -c android.intent.category.LAUNCHER 1 >/dev/null 2>&1")
            time.sleep(2)                                          # brings back the Chat backup screen
            if self.ui.tap("cancel_download", timeout=5):
                self.ui.tap("Cancel this backup", timeout=5)
            end = time.time() + grace
            while self.running() and time.time() < end:
                time.sleep(3)
            if self.running():
                self.adb.out(f"am force-stop {self.PKG}")
                self.adb.out(f"monkey -p {self.PKG} -c android.intent.category.LAUNCHER 1 >/dev/null 2>&1")
                time.sleep(3)
                log("  whatsapp: Drive upload stopped (force-stop + relaunch)")
            else:
                log("  whatsapp: Drive upload cancelled")
        self.close()
        log("  whatsapp: closed")

    def close(self):
        self.ui.key("KEYCODE_HOME")
        for tid in re.findall(r"taskId=(\d+): " + re.escape(self.PKG) + "/", self.adb.text("am stack list")):
            self.adb.out(f"am stack remove {tid}", check=False)


def decrypt_whatsapp(store: Store, key_file: Path) -> None:
    """Decrypt msgstore + wa.db from the mirror into exports/whatsapp/ (latest only, overwritten each run)."""
    if __package__:                                                # gadgetry.android.phone_backup (or the tools/ wrapper)
        from . import wa_decrypt
    else:                                                          # run as a plain script: its folder is on sys.path
        import wa_decrypt
    key = wa_decrypt.derive_key(wa_decrypt.load_root_key(key_file, None))
    wa = store.local_path("/sdcard/Android/media/com.whatsapp/WhatsApp")
    out = store.root / "exports" / "whatsapp"
    out.mkdir(parents=True, exist_ok=True)
    for src in (wa / "Databases" / "msgstore.db.crypt15", wa / "Backups" / "wa.db.crypt15"):
        if not src.exists():
            continue
        data, kind = wa_decrypt.inflate(wa_decrypt.decrypt(src.read_bytes(), key))
        dst = out / src.name.removesuffix(".crypt15")
        tmp = dst.with_name(dst.name + ".tmp")
        tmp.write_bytes(data)
        tmp.replace(dst)
        log(f"  whatsapp: decrypted {src.name} ({kind}, {len(data) / 1e6:.1f} MB) -> exports/whatsapp/")


# ---- commands ----------------------------------------------------------------------------------------------
def pick_device(serial: str | None) -> Adb:
    devs = [d for d in connected_devices() if d["state"] == "device"]
    if serial:
        devs = [d for d in devs if d["serial"] == serial]
    if not devs:
        bad = [d for d in connected_devices() if d["state"] != "device"]
        fix = ("Linux can't open the USB device: add a udev rule with TAG+=\"uaccess\" (or join plugdev), then "
               "replug" if bad and bad[0]["state"] == "no permissions" else
               "unlock the phone and accept the USB debugging prompt")
        hint = f" ({bad[0]['serial']} is '{bad[0]['state']}': {fix})" if bad else " (plug it in and enable USB debugging)"
        raise SystemExit("no phone ready" + hint)
    if len(devs) > 1:
        raise SystemExit("several phones connected; pass --serial: " + ", ".join(d["serial"] for d in devs))
    return Adb(devs[0]["serial"])


def cmd_devices(args):
    reg = load_devices(args.dest)
    for d in connected_devices():
        adb = Adb(d["serial"])
        ser = adb.prop("ro.serialno") if d["state"] == "device" else d["serial"]
        r = reg.get(ser, {})
        log(f"{d['serial']:<16} {d['state']:<12} {d.get('model', '?'):<12} user={r.get('user', '(new)')}")
    if not connected_devices():
        log("no phones connected")


def cmd_pull(args):
    adb = pick_device(args.serial)
    info, root = identify(adb, args.dest)
    store = Store(root)
    run_id = dt.datetime.now().strftime("%Y%m%dT%H%M%S")
    stamp = dt.date.today().isoformat()
    store.db.execute("INSERT INTO run (id, started) VALUES (?,?)", (run_id, dt.datetime.now().isoformat()))
    store.db.commit()
    log(f"{info['model']} (Android {info['android']}) -> {root}")
    only = set(args.only.split(",")) if args.only else None
    skip = set(args.skip.split(",")) if args.skip else set()
    summary: dict = {"device": {k: info.get(k) for k in ("serial", "model", "android", "build", "user")}}

    sets = [s for s, (_, _, _, on) in FILE_SETS.items()
            if (on or s in (args.with_ or [])) and (only is None or s in only or "files" in only) and s not in skip]
    stay_on = adb.text("settings get global stay_on_while_plugged_in").strip()
    adb.out("svc power stayon usb", check=False)                   # don't let the screen time out mid-run
    import atexit
    import signal

    def restore_stay_on():
        adb.out(f"settings put global stay_on_while_plugged_in {stay_on if stay_on.isdigit() else 0}", check=False)
    atexit.register(restore_stay_on)                               # even on a crash
    try:                                                           # and when stopped (gadgetry's Stop sends SIGTERM,
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))    # which skips atexit unless turned into an exit)
    except ValueError:                                             # not the main thread: leave signals alone
        pass
    wa = WhatsAppBackup(adb)
    if "whatsapp" in sets and not args.no_whatsapp_trigger:
        log("whatsapp")
        wa.start()                                                 # runs on the phone while we do the rest

    parts = [p for p in PROVIDER_PARTS if (only is None or p in only or "providers" in only) and p not in skip]
    if parts:
        log("providers")
        pb = ProviderBackup(adb, store, run_id, stamp)
        for p in parts:
            try:
                getattr(pb, p)()
            except Exception as e:                                 # back up as much as possible; report at the end
                log(f"  {p}: FAILED: {e}")
                summary.setdefault("errors", []).append(f"{p}: {e}")
        summary["providers"] = pb.summary

    if sets:
        log("files")
        sets.sort(key=lambda s: s == "whatsapp")                   # last: give WhatsApp time to write its backup
        fb = FileBackup(adb, store, run_id, keep_versions=args.keep_versions)
        summary["files"] = {}
        for s in sets:
            base, inc, exc, _ = FILE_SETS[s]
            try:
                if s == "whatsapp":
                    wa.wait_local()
                summary["files"][s] = fb.run(s, base, inc, exc)
                if s == "whatsapp" and args.wa_key_file:
                    decrypt_whatsapp(store, args.wa_key_file)
            except Exception as e:
                log(f"  {s}: FAILED: {e}")
                summary.setdefault("errors", []).append(f"{s}: {e}")
        if only is None:
            # Top-level folders no set covers (app folders like Snapseed/): back them up too, as other:<name>.
            for t in ([] if "other" in skip else fb.unknown_dirs(sets)):
                name = f"other:{t}"
                try:
                    summary["files"][name] = fb.run(name, f"/sdcard/{t}", None, ["*/.thumbnails/*"])
                except Exception as e:
                    log(f"  {name}: FAILED: {e}")
                    summary.setdefault("errors", []).append(f"{name}: {e}")
    try:
        wa.finish()
    except Exception as e:
        log(f"  whatsapp: {e}")
    adb.out(f"rm -rf {REMOTE_TMP}", check=False)
    restore_stay_on()
    atexit.unregister(restore_stay_on)                             # done: a phone unplugged now mustn't stall the exit
    if not args.no_lock:
        adb.out("input keyevent KEYCODE_SLEEP", check=False)       # same as pressing power to lock
        log("phone locked")
    store.db.execute("UPDATE run SET finished=?, summary=? WHERE id=?",
                     (dt.datetime.now().isoformat(), json.dumps(summary), run_id))
    store.db.commit()
    log("done" + (f" with {len(summary['errors'])} error(s)" if summary.get("errors") else ""))


def cmd_push(args):
    """Restore isn't built yet; this shows what the backup holds for it. Plan, when built:
       files     -> tar stream back to the same phone paths (adb exec-in 'tar -xf -'), then a media rescan;
                    by default only files missing on the phone, never overwriting newer phone copies.
       messages  -> SMS IE "Import messages" with messages-*.zip (needs SMS IE as default SMS app during
                    import; this is why the export uses its exact format). calls likewise.
       contacts  -> contacts-*.vcf: open it with the phone's Contacts app (Import from .vcf file)."""
    if not args.dry_run:
        raise SystemExit("restore isn't implemented yet; run with --dry-run to see what it would restore")
    adb = pick_device(args.serial)
    info, root = identify(adb, args.dest)
    if not (root / "manifest.sqlite").exists():
        raise SystemExit(f"no backup for this phone at {root}")
    store = Store(root)
    log(f"backup of {info['model']} at {root}")
    for fs, n, b, gone in store.db.execute(
            "SELECT fileset, count(*), sum(size), sum(gone_since IS NOT NULL) FROM file GROUP BY fileset"):
        log(f"  {fs}: {n} files, {b / 1e6:.0f} MB ({gone} no longer on the phone)")
    for part, f, rows in store.db.execute(
            "SELECT part, file, rows FROM export e WHERE run=(SELECT max(run) FROM export WHERE part=e.part)"):
        log(f"  {part}: {rows} rows in {f}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dest", type=Path, default=DEFAULT_DEST, help=f"backup root (default {DEFAULT_DEST})")
    ap.add_argument("--serial", help="adb serial, when several phones are connected")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("devices")
    p = sub.add_parser("pull")
    p.add_argument("--only", help="comma list: providers, files, or parts (" + ",".join(PROVIDER_PARTS) + ","
                   + ",".join(FILE_SETS) + ")")
    p.add_argument("--skip", help="comma list of parts/sets to leave out, e.g. whatsapp (also: other)")
    p.add_argument("--with", dest="with_", action="append", choices=[s for s, v in FILE_SETS.items() if not v[3]],
                   help="also back up a set that's off by default (dcim)")
    p.add_argument("--wa-key-file", type=Path, default=os.environ.get("WA_KEY_FILE"),
                   help="WhatsApp 64-digit key file: also decrypt msgstore/wa.db into exports/whatsapp/")
    p.add_argument("--no-whatsapp-trigger", action="store_true", help="don't open WhatsApp to run a backup")
    p.add_argument("--no-lock", action="store_true", help="don't lock the phone when done")
    p.add_argument("--keep-versions", action="store_true",
                   help="keep the old copy of files that changed on the phone (default: overwrite)")
    q = sub.add_parser("push")
    q.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    {"devices": cmd_devices, "pull": cmd_pull, "push": cmd_push}[args.cmd](args)


if __name__ == "__main__":
    main()
