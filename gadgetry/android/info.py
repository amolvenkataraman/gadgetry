"""Read-only device facts: dashboard (model, Android, battery, storage, uptime, temps) and storage summary."""
from __future__ import annotations

import json
import re

from . import caps
from .adbx import Device, wifi_ip

BATTERY_HEALTH = {"1": "unknown", "2": "good", "3": "overheat", "4": "dead", "5": "over voltage",
                  "6": "failure", "7": "cold"}
BATTERY_STATUS = {"1": "unknown", "2": "charging", "3": "discharging", "4": "not charging", "5": "full"}
THERMAL_TYPES = {"0": "CPU", "1": "GPU", "2": "battery", "3": "skin", "4": "USB port", "5": "power amp",
                 "6": "BCL voltage", "7": "BCL current", "8": "BCL %", "9": "NPU"}


def parse_battery(txt: str) -> dict:
    kv = dict(re.findall(r"^\s*([A-Za-z][A-Za-z ]*?):\s*(.*?)\s*$", txt, re.M))
    b: dict = {}
    if "level" in kv:
        try:
            scale = int(kv.get("scale", "100") or 100)
            b["level"] = round(int(kv["level"]) * 100 / (scale or 100))
        except ValueError:
            pass
    if kv.get("temperature", "").lstrip("-").isdigit():
        b["temp_c"] = int(kv["temperature"]) / 10
    if kv.get("voltage", "").isdigit():
        b["voltage_mv"] = int(kv["voltage"])
    b["health"] = BATTERY_HEALTH.get(kv.get("health", ""), kv.get("health"))
    b["status"] = BATTERY_STATUS.get(kv.get("status", ""), kv.get("status"))
    b["technology"] = kv.get("technology")
    plugged = [s for s in ("AC", "USB", "Wireless", "Dock") if kv.get(f"{s} powered") == "true"]
    b["plugged"] = ", ".join(plugged) or "no"
    for k in ("Charge counter", "charge counter"):
        if kv.get(k, "").isdigit():
            b["charge_counter_uah"] = int(kv[k])
    if kv.get("cycle count", "").isdigit() or kv.get("Cycle count", "").isdigit():
        b["cycles"] = int(kv.get("cycle count") or kv.get("Cycle count"))
    return b


def parse_df(txt: str) -> list[dict]:
    """toybox `df -k`: Filesystem 1K-blocks Used Available Use% Mounted on"""
    out = []
    for line in txt.splitlines()[1:]:
        p = line.split()
        if len(p) >= 6 and p[1].isdigit():
            out.append({"fs": p[0], "total": int(p[1]) * 1024, "used": int(p[2]) * 1024,
                        "free": int(p[3]) * 1024, "mount": p[5]})
    return out


def parse_thermal(txt: str) -> list[dict]:
    """dumpsys thermalservice: 'Temperature{mValue=41.2, mType=0, mName=CPU0, mStatus=0}' (current HAL values)."""
    sect = txt.split("Current temperatures from HAL:", 1)
    body = sect[1].split("Current cooling devices", 1)[0] if len(sect) > 1 else txt
    out = []
    for m in re.finditer(r"Temperature\{mValue=([-\d.]+), mType=(-?\d+), mName=([^,]+), mStatus=(\d+)\}", body):
        out.append({"name": m[3], "type": THERMAL_TYPES.get(m[2], m[2]), "c": round(float(m[1]), 1),
                    "status": int(m[4])})
    return out


def parse_sysfs_thermal(txt: str) -> list[dict]:
    out = []
    for line in txt.splitlines():
        p = line.split()
        if len(p) == 2 and p[1].lstrip("-").isdigit():
            v = int(p[1])
            c = v / 1000 if abs(v) > 1000 else float(v)
            if -30 < c < 150:
                out.append({"name": p[0], "type": "cpu" if "cpu" in p[0].lower() else "", "c": round(c, 1)})
    return out


def parse_meminfo(txt: str) -> dict:
    kv = {k: int(v) * 1024 for k, v in re.findall(r"^(\w+):\s+(\d+) kB", txt, re.M)}
    return {"total": kv.get("MemTotal"), "available": kv.get("MemAvailable")}


def dashboard(dev: Device) -> dict:
    p = dev.props(refresh=True)
    d: dict = {
        "serial": dev.serial, "serialno": p.get("ro.serialno", ""),
        "manufacturer": p.get("ro.product.manufacturer", ""), "brand": p.get("ro.product.brand", ""),
        "model": p.get("ro.product.model", ""), "device": p.get("ro.product.device", ""),
        "name": p.get("ro.product.marketname") or p.get("ro.config.marketing_name") or "",
        "android": p.get("ro.build.version.release", ""), "sdk": p.get("ro.build.version.sdk", ""),
        "security_patch": p.get("ro.build.version.security_patch", ""), "build": p.get("ro.build.display.id", ""),
        "abi": p.get("ro.product.cpu.abilist", p.get("ro.product.cpu.abi", "")),
        "soc": p.get("ro.soc.model") or p.get("ro.board.platform") or p.get("ro.hardware", ""),
        "bootloader_locked": p.get("ro.boot.verifiedbootstate", "") == "green",
        "one_ui": p.get("ro.build.version.oneui", ""),
    }
    cp = caps.get(dev)
    d.update(skin=cp.skin, skin_version=cp.skin_version, device_type=cp.device_type, low_ram=cp.low_ram,
             users=cp.users)
    d["battery"] = parse_battery(dev.read("dumpsys battery"))
    d["storage"] = parse_df(dev.read("df -k /data"))
    up = dev.read("cat /proc/uptime").split()
    d["uptime_s"] = int(float(up[0])) if up and re.match(r"^[\d.]+$", up[0]) else None
    d["memory"] = parse_meminfo(dev.read("cat /proc/meminfo"))
    temps = parse_thermal(dev.read("dumpsys thermalservice"))
    if not temps:                                          # older Android: sysfs, often unreadable without root
        temps = parse_sysfs_thermal(dev.read(
            "for z in /sys/class/thermal/thermal_zone*; do echo \"$(cat $z/type 2>/dev/null) "
            "$(cat $z/temp 2>/dev/null)\"; done"))
    d["temps"] = temps
    cpu = [t["c"] for t in temps if t.get("type", "").lower() == "cpu"]
    d["cpu_temp_c"] = max(cpu) if cpu else None
    d["wifi_ip"] = wifi_ip(dev)
    m = re.search(r"(\d+x\d+)", dev.read("wm size"))
    d["screen"] = m[1] if m else ""
    return d


def parse_diskstats(txt: str) -> dict:
    """dumpsys diskstats: category totals plus per-package sizes (cached by Android, cheap to read)."""
    res: dict = {"categories": {}, "apps": {}}
    for k, v in re.findall(r"^(App Size|App Data Size|App Cache Size|Photos Size|Videos Size|Audio Size|"
                           r"Downloads Size|System Size|Other Size): (\d+)$", txt, re.M):
        res["categories"][k.removesuffix(" Size")] = int(v)
    m = re.search(r"^Data-Free: (\d+)K / (\d+)K total", txt, re.M)
    if m:
        res["data_free"], res["data_total"] = int(m[1]) * 1024, int(m[2]) * 1024

    def arr(name):
        mm = re.search(rf"^{name}: (\[.*\])$", txt, re.M)
        try:
            return json.loads(mm[1]) if mm else []
        except ValueError:
            return []
    names, sizes, data, cache = arr("Package Names"), arr("App Sizes"), arr("App Data Sizes"), arr("Cache Sizes")
    for i, n in enumerate(names):
        res["apps"][n] = {"code": sizes[i] if i < len(sizes) else None,
                          "data": data[i] if i < len(data) else None,
                          "cache": cache[i] if i < len(cache) else None}
    return res


def storage_summary(dev: Device, top: int = 15) -> dict:
    ds = parse_diskstats(dev.read("dumpsys diskstats"))
    apps = sorted(ds["apps"].items(), key=lambda kv: -((kv[1]["code"] or 0) + (kv[1]["data"] or 0)))
    return {"df": parse_df(dev.read("df -k /data")), "categories": ds["categories"],
            "top_apps": [{"package": k, **v, "total": (v["code"] or 0) + (v["data"] or 0)} for k, v in apps[:top]],
            "cache_total": sum(v["cache"] or 0 for v in ds["apps"].values())}


def sdcard_usage(dev: Device) -> list[dict]:
    """Top-level /sdcard folders by size (du can take a while on big trees: run it as a job)."""
    out = dev.read("du -sk /sdcard/* 2>/dev/null")
    rows = []
    for line in out.splitlines():
        p = line.split("\t", 1) if "\t" in line else line.split(None, 1)
        if len(p) == 2 and p[0].isdigit():
            rows.append({"path": p[1].strip(), "bytes": int(p[0]) * 1024})
    return sorted(rows, key=lambda r: -r["bytes"])
