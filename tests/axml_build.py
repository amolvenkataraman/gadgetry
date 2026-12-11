"""Builds synthetic binary AndroidManifest.xml files and APK/APKS/XAPK zips for tests (an AXML *writer*,
independent of gadgetry's reader, following the same aapt2 chunk layout)."""
from __future__ import annotations

import io
import json
import struct
import zipfile

ANDROID_NS = "http://schemas.android.com/apk/res/android"
RES_IDS = {"versionCode": 0x0101021b, "versionName": 0x0101021c, "minSdkVersion": 0x0101020c,
           "targetSdkVersion": 0x01010270, "label": 0x01010001, "versionCodeMajor": 0x01010576,
           "isSplitRequired": 0x01010591}
T_STRING, T_INT_DEC, T_BOOL = 0x03, 0x10, 0x12


def _pool(strings, utf8):
    data = b""
    offsets = []
    for s in strings:
        offsets.append(len(data))
        if utf8:
            b = s.encode()
            assert len(b) < 128
            data += bytes([len(s), len(b)]) + b + b"\x00"
        else:
            data += struct.pack("<H", len(s)) + s.encode("utf-16-le") + b"\x00\x00"
    while len(data) % 4:
        data += b"\x00"
    hdr = 28
    start = hdr + 4 * len(strings)
    size = start + len(data)
    return struct.pack("<HHIIIIII", 0x0001, hdr, size, len(strings), 0, (1 << 8) if utf8 else 0, start, 0) + \
        struct.pack(f"<{len(strings)}I", *offsets) + data


def build_manifest(package, version_code, version_name="1.0", *, split=None, min_sdk=21, target_sdk=34,
                   label="Test", major=0, utf8=False, obfuscate=False) -> bytes:
    man_attrs = [("versionCode", version_code), ("versionName", version_name)]
    if major:
        man_attrs.append(("versionCodeMajor", major))
    res_names = [n for n in RES_IDS if n in {a for a, _ in man_attrs} | {"minSdkVersion", "targetSdkVersion", "label"}]
    strings = list(res_names) + [ANDROID_NS, "android", "manifest", "package", "uses-sdk", "application", "split",
                                 package, version_name, label] + ([split] if split else [])
    idx = {s: i for i, s in enumerate(strings)}
    if obfuscate:                                          # names stripped: only the resource map tells them apart
        strings = ["" if i < len(res_names) else s for i, s in enumerate(strings)]
    NO = 0xFFFFFFFF
    ns = idx[ANDROID_NS]

    def attr(name, value, android=True):
        if isinstance(value, bool):
            return struct.pack("<IIIHBBI", ns if android else NO, idx[name], NO, 8, 0, T_BOOL, 1 if value else 0)
        if isinstance(value, int):
            return struct.pack("<IIIHBBI", ns if android else NO, idx[name], NO, 8, 0, T_INT_DEC, value)
        return struct.pack("<IIIHBBI", ns if android else NO, idx[name], idx[value], 8, 0, T_STRING, idx[value])

    def start(tag, attrs):
        body = struct.pack("<IIHHHHHH", NO, idx[tag], 20, 20, len(attrs), 0, 0, 0) + b"".join(attrs)
        return struct.pack("<HHIII", 0x0102, 16, 16 + len(body), 1, NO) + body

    def end(tag):
        return struct.pack("<HHIIIII", 0x0103, 16, 24, 1, NO, NO, idx[tag])

    m_attrs = [attr(n, v) for n, v in man_attrs] + [attr("package", package, android=False)]
    if split:
        m_attrs.append(attr("split", split, android=False))
    nodes = (struct.pack("<HHIIIII", 0x0100, 16, 24, 1, NO, idx["android"], ns)
             + start("manifest", m_attrs)
             + start("uses-sdk", [attr("minSdkVersion", min_sdk), attr("targetSdkVersion", target_sdk)]) + end("uses-sdk")
             + start("application", [attr("label", label)]) + end("application")
             + end("manifest")
             + struct.pack("<HHIIIII", 0x0101, 16, 24, 1, NO, idx["android"], ns))
    resmap = struct.pack("<HHI", 0x0180, 8, 8 + 4 * len(res_names)) + \
        struct.pack(f"<{len(res_names)}I", *[RES_IDS[n] for n in res_names])
    body = _pool(strings, utf8) + resmap + nodes
    return struct.pack("<HHI", 0x0003, 8, 8 + len(body)) + body


def apk_bytes(package, version_code, **kw) -> bytes:
    bio = io.BytesIO()
    with zipfile.ZipFile(bio, "w") as z:
        z.writestr("AndroidManifest.xml", build_manifest(package, version_code, **kw))
        z.writestr("classes.dex", b"dex\n035\x00")
    return bio.getvalue()


def write_apk(path, package, version_code, **kw):
    path.write_bytes(apk_bytes(package, version_code, **kw))


def write_apks(path, package, version_code, splits, xapk=False, obb=False):
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("splits/base-master.apk" if not xapk else f"{package}.apk", apk_bytes(package, version_code))
        for s in splits:
            z.writestr(f"splits/base-{s.split('.', 1)[1]}.apk" if not xapk else f"{s}.apk",
                       apk_bytes(package, version_code, split=s))
        if xapk:
            z.writestr("manifest.json", json.dumps({"package_name": package, "version_code": str(version_code)}))
        if obb:
            z.writestr(f"Android/obb/{package}/main.{version_code}.{package}.obb", b"obbdata")
