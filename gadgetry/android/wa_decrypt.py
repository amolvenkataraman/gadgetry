#!/usr/bin/env python3
"""Decrypt WhatsApp .crypt15 backups (end-to-end encrypted local backups) with the 64-digit backup key.

  wa_decrypt.py --key-file key.txt msgstore.db.crypt15 [more.crypt15 ...] -o OUTDIR

The key file is read by this script only and never printed. It may hold the 64 hex digits (spaces/newlines
allowed), or be WhatsApp's binary `encrypted_backup.key` (the key is its last 32 bytes). Later this can take the
key from a password manager instead (`--key-cmd 'bw get notes ...'`).

Format (crypt15): [1 byte protobuf length][optional 0x01 feature byte][BackupPrefix protobuf, holds the 16-byte
GCM IV][AES-256-GCM ciphertext][16-byte GCM tag][16-byte MD5 of everything before it: msgstore only].
Encryption key = HKDF-SHA256(root key, salt=32 zero bytes, info="backup encryption"). Plaintext is zlib-deflated;
inflated, it's an SQLite DB (or a zip for multi-file backups such as stickers/wallpapers).
Needs only `cryptography` (python3-cryptography on Debian/Ubuntu). The format follows the community's
reverse-engineering in wa-crypt-tools (https://github.com/ElDavoo/wa-crypt-tools).
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import re
import subprocess
import sys
import zlib
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.exceptions import InvalidTag


def load_root_key(key_file: Path | None, key_cmd: str | None) -> bytes:
    raw = subprocess.run(key_cmd, shell=True, capture_output=True, check=True).stdout if key_cmd \
        else Path(key_file).expanduser().read_bytes()
    txt = re.sub(rb"[\s-]", b"", raw)
    if re.fullmatch(rb"[0-9a-fA-F]{64}", txt):
        return bytes.fromhex(txt.decode())
    if len(raw) >= 32 and not re.fullmatch(rb"[\x20-\x7e\s]*", raw):   # binary encrypted_backup.key
        return raw[-32:]
    raise SystemExit("key file: expected 64 hex digits or WhatsApp's binary encrypted_backup.key")


def derive_key(root: bytes) -> bytes:
    prk = hmac.new(b"\x00" * 32, root, hashlib.sha256).digest()        # HKDF-Extract
    return hmac.new(prk, b"backup encryption" + b"\x01", hashlib.sha256).digest()   # HKDF-Expand, 1 block


def _varint(b: bytes, i: int) -> tuple[int, int]:
    n = shift = 0
    while True:
        c = b[i]
        i += 1
        n |= (c & 0x7F) << shift
        if not c & 0x80:
            return n, i
        shift += 7


def _iv_candidates(pb: bytes, depth=0) -> list[bytes]:
    """All 16-byte length-delimited fields in a protobuf, recursively (the IV is BackupPrefix.c15_iv.IV)."""
    out, i = [], 0
    try:
        while i < len(pb):
            tag, i = _varint(pb, i)
            wt = tag & 7
            if wt == 0:
                _, i = _varint(pb, i)
            elif wt == 1:
                i += 8
            elif wt == 5:
                i += 4
            elif wt == 2:
                ln, i = _varint(pb, i)
                v = pb[i:i + ln]
                i += ln
                if ln == 16:
                    out.append(v)
                if depth < 4:
                    out += _iv_candidates(v, depth + 1)
            else:
                break
    except IndexError:
        pass
    return out


def decrypt(data: bytes, key: bytes) -> bytes:
    gcm = AESGCM(key)
    if len(data) < 2 + 16:                                               # empty / truncated copy: no IndexError
        raise ValueError("could not decrypt: file too short (empty or cut off)")
    plen = data[0]
    for off in (1, 2):                                                   # with/without the 0x01 feature byte
        if off == 2 and data[1] != 1:
            continue
        prefix = data[off:off + plen]
        body = data[off + plen:]
        for iv in _iv_candidates(prefix):
            for trailer in (16, 0):                                      # MD5 checksum present / absent
                blob = body[:-trailer] if trailer else body
                try:
                    plain = gcm.decrypt(iv, blob, None)
                except InvalidTag:
                    continue
                if trailer and hashlib.md5(data[:-16]).digest() != data[-16:]:
                    print("  warning: MD5 trailer mismatch (GCM tag was fine)", file=sys.stderr)
                return plain
    raise ValueError("could not decrypt: wrong key, or not a crypt15 file")


def inflate(plain: bytes) -> tuple[bytes, str]:
    try:
        out = zlib.decompress(plain)
    except zlib.error:
        out = plain
    kind = "sqlite" if out.startswith(b"SQLite format 3\x00") else "zip" if out.startswith(b"PK") else "unknown"
    return out, kind


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("files", nargs="+", type=Path)
    k = ap.add_mutually_exclusive_group(required=True)
    k.add_argument("--key-file", type=Path)
    k.add_argument("--key-cmd", help="shell command that prints the key (e.g. from a password manager)")
    ap.add_argument("-o", "--out", type=Path, required=True)
    a = ap.parse_args()
    key = derive_key(load_root_key(a.key_file, a.key_cmd))
    a.out.mkdir(parents=True, exist_ok=True)
    bad = 0
    for f in a.files:
        try:
            out, kind = inflate(decrypt(f.read_bytes(), key))
        except ValueError as e:
            print(f"{f.name}: {e}")
            bad += 1
            continue
        name = f.name.removesuffix(".crypt15")
        if kind == "zip" and not name.endswith(".zip"):
            name += ".zip"
        dst = a.out / name
        tmp = dst.with_name(dst.name + ".tmp")
        tmp.write_bytes(out)
        tmp.replace(dst)
        print(f"{f.name}: {kind}, {len(out) / 1e6:.1f} MB -> {dst}")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
