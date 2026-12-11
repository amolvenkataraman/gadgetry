"""Pure-Python reader for Android binary XML (AXML), enough to get the manifest out of an APK without aapt.

Layout (all little-endian): chunks of {u16 type, u16 header_size, u32 size}.
  0x0003 XML file  -> 0x0001 string pool, 0x0180 resource-id map, then tree nodes:
  0x0100/0x0101 namespace start/end, 0x0102 element start, 0x0103 element end, 0x0104 CDATA.
Attribute names are resolved through the resource-id map first (obfuscated APKs blank the name strings),
then the string pool.
"""
from __future__ import annotations

import struct
import zipfile

from ..common import PKG_RE

RES_STRING_POOL = 0x0001
RES_XML = 0x0003
RES_XML_START_NS = 0x0100
RES_XML_END_NS = 0x0101
RES_XML_START_ELEMENT = 0x0102
RES_XML_END_ELEMENT = 0x0103
RES_XML_CDATA = 0x0104
RES_XML_RESOURCE_MAP = 0x0180
UTF8_FLAG = 1 << 8

TYPE_NULL, TYPE_REFERENCE, TYPE_ATTRIBUTE, TYPE_STRING = 0, 1, 2, 3
TYPE_FLOAT, TYPE_INT_DEC, TYPE_INT_HEX, TYPE_INT_BOOLEAN = 4, 0x10, 0x11, 0x12

# android:* attribute resource ids we care about
ATTR_IDS = {
    0x01010001: "label", 0x01010003: "name", 0x0101020c: "minSdkVersion", 0x01010270: "targetSdkVersion",
    0x0101021b: "versionCode", 0x0101021c: "versionName", 0x01010576: "versionCodeMajor",
    0x010104ec: "isFeatureSplit", 0x01010591: "isSplitRequired", 0x01010002: "icon",
}
MAX_MANIFEST = 8 << 20


class AxmlError(ValueError):
    pass


def _strings(buf: bytes, off: int) -> list[str]:
    typ, hsz, size = struct.unpack_from("<HHI", buf, off)
    if typ != RES_STRING_POOL:
        raise AxmlError("expected string pool")
    count, _styles, flags, s_start, _ = struct.unpack_from("<IIIII", buf, off + 8)
    if count > 1_000_000 or off + size > len(buf):
        raise AxmlError("string pool out of bounds")
    utf8 = bool(flags & UTF8_FLAG)
    offsets = struct.unpack_from(f"<{count}I", buf, off + hsz)
    base = off + s_start
    out = []
    for o in offsets:
        p = base + o
        try:
            if utf8:
                n = buf[p]
                p += 2 if n & 0x80 else 1                      # utf-16 length (skipped)
                n = buf[p]
                if n & 0x80:
                    n = ((n & 0x7F) << 8) | buf[p + 1]
                    p += 2
                else:
                    p += 1
                out.append(buf[p:p + n].decode("utf-8", errors="replace"))
            else:
                n = struct.unpack_from("<H", buf, p)[0]
                p += 2
                if n & 0x8000:
                    n = ((n & 0x7FFF) << 16) | struct.unpack_from("<H", buf, p)[0]
                    p += 2
                out.append(buf[p:p + n * 2].decode("utf-16-le", errors="replace"))
        except (IndexError, struct.error):
            out.append("")
    return out


def _value(strings, raw, dtype, data):
    if raw != 0xFFFFFFFF and raw < len(strings):
        return strings[raw]
    if dtype == TYPE_STRING:
        return strings[data] if data < len(strings) else ""
    if dtype in (TYPE_INT_DEC, TYPE_INT_HEX):
        return data - (1 << 32) if data & 0x80000000 and dtype == TYPE_INT_DEC else data
    if dtype == TYPE_INT_BOOLEAN:
        return data != 0
    if dtype == TYPE_REFERENCE:
        return f"@0x{data:08x}"
    if dtype == TYPE_ATTRIBUTE:
        return f"?0x{data:08x}"
    if dtype == TYPE_FLOAT:
        return struct.unpack("<f", struct.pack("<I", data))[0]
    if dtype == TYPE_NULL:
        return None
    return data


def parse(buf: bytes) -> list[dict]:
    """-> [{'tag', 'depth', 'attrs': {name: value}}] in document order."""
    if len(buf) < 8:
        raise AxmlError("too short")
    typ, hsz, size = struct.unpack_from("<HHI", buf, 0)
    if typ != RES_XML:
        raise AxmlError(f"not binary XML (type 0x{typ:04x})")
    end = min(size, len(buf))
    off = hsz
    strings: list[str] = []
    resmap: tuple = ()
    elems, depth = [], 0
    while off + 8 <= end:
        ctype, chsz, csize = struct.unpack_from("<HHI", buf, off)
        if csize < 8 or off + csize > end:
            raise AxmlError(f"bad chunk at {off}")
        if ctype == RES_STRING_POOL:
            strings = _strings(buf, off)
        elif ctype == RES_XML_RESOURCE_MAP:
            resmap = struct.unpack_from(f"<{(csize - chsz) // 4}I", buf, off + chsz)
        elif ctype == RES_XML_START_ELEMENT:
            ext = off + chsz
            _ns, name, a_start, a_size, a_count = struct.unpack_from("<IIHHH", buf, ext)
            attrs = {}
            for i in range(a_count):
                a = ext + a_start + i * (a_size or 20)
                _ans, aname, raw, _vsz, _r0, dtype, data = struct.unpack_from("<IIIHBBI", buf, a)
                key = ATTR_IDS.get(resmap[aname]) if aname < len(resmap) else None
                if key is None:
                    key = strings[aname] if aname < len(strings) else f"attr{aname}"
                attrs[key] = _value(strings, raw, dtype, data)
            elems.append({"tag": strings[name] if name < len(strings) else "?", "depth": depth, "attrs": attrs})
            depth += 1
        elif ctype == RES_XML_END_ELEMENT:
            depth = max(0, depth - 1)
        off += csize
    return elems


def manifest_info(buf: bytes) -> dict:
    """package, version_code (incl. versionCodeMajor), version_name, split, min/target sdk, label, feature split."""
    elems = parse(buf)
    man = next((e for e in elems if e["tag"] == "manifest"), None)
    if not man:
        raise AxmlError("no <manifest> element")
    a = man["attrs"]

    def as_int(v):
        if isinstance(v, int) and not isinstance(v, bool):
            return v
        try:
            return int(str(v), 0)
        except (TypeError, ValueError):
            return None
    vc = as_int(a.get("versionCode")) or 0
    major = as_int(a.get("versionCodeMajor")) or 0
    info = {"package": a.get("package"), "version_code": (major << 32) | (vc & 0xFFFFFFFF),
            "version_name": a.get("versionName") if not str(a.get("versionName", "")).startswith("@") else None,
            "split": a.get("split") or None, "is_feature_split": bool(a.get("isFeatureSplit")),
            "config_for_split": a.get("configForSplit") or None, "min_sdk": None, "target_sdk": None,
            "label": None, "is_split_required": False}
    for e in elems:
        if e["tag"] == "uses-sdk":
            info["min_sdk"] = as_int(e["attrs"].get("minSdkVersion"))
            info["target_sdk"] = as_int(e["attrs"].get("targetSdkVersion"))
        elif e["tag"] == "application":
            lab = e["attrs"].get("label")
            info["label"] = lab if isinstance(lab, str) and not lab.startswith("@") else None
            info["is_split_required"] = bool(e["attrs"].get("isSplitRequired"))
    if not info["package"]:
        raise AxmlError("manifest has no package attribute")
    # The name ends up in shell commands on the phone (undo: `pm uninstall ... <package>`); an APK is untrusted
    # input, so anything that isn't a plain Java-style package name is refused here.
    if not isinstance(info["package"], str) or not PKG_RE.match(info["package"]):
        raise AxmlError(f"invalid package name in the manifest: {info['package']!r}")
    return info


def apk_manifest(path_or_zip) -> dict:
    """Manifest info of an .apk (path or an open ZipFile)."""
    z = path_or_zip if isinstance(path_or_zip, zipfile.ZipFile) else zipfile.ZipFile(path_or_zip)
    try:
        zi = z.getinfo("AndroidManifest.xml")
        if zi.file_size > MAX_MANIFEST:
            raise AxmlError("manifest too large")
        return manifest_info(z.read(zi))
    except KeyError:
        raise AxmlError("no AndroidManifest.xml in the APK")
    finally:
        if z is not path_or_zip:
            z.close()
