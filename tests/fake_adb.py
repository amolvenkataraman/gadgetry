#!/usr/bin/env python3
"""A fake `adb` for tests. Never talks to a device or an adb server.

Every invocation is appended to $FAKE_ADB_LOG as a JSON argv list (with `-s SERIAL` kept as the first two items
when given). Responses come from $FAKE_ADB_RULES: a JSON list of [regex, response], tried in order against a key:
  shell / exec-out commands -> "sh <command string>"
  anything else             -> the args joined by spaces (e.g. "install -r --user 0 /x/a.apk")
response: {"out": text, "out_b64": base64 bytes, "rc": int, "err": text}
Built in: `getprop NAME` answers from the rule for "sh getprop"; `pull REMOTE LOCAL` creates the local file;
gadgetry's capability probe (one script of "echo ==pk:<section>; ..." parts) is answered section by section from
the rules for "caps:<section>" ("props" comes from the getprop rule; a section without a rule prints nothing).
Unmatched commands fail with rc 1 so tests notice anything unexpected.
"""
import base64
import json
import os
import re
import sys
from pathlib import PurePosixPath, Path


def main():
    argv = sys.argv[1:]
    with open(os.environ["FAKE_ADB_LOG"], "a") as f:
        f.write(json.dumps(argv) + "\n")
    args = argv[2:] if argv[:1] == ["-s"] else argv
    rules = json.load(open(os.environ["FAKE_ADB_RULES"]))
    if args and args[0] in ("shell", "exec-out"):
        key = "sh " + " ".join(args[1:])
    else:
        key = " ".join(args)

    def getprop_full():
        full = next((r[1].get("out", "") for r in rules if r[0] == "^sh getprop$"), "")
        serial = argv[1] if argv[:1] == ["-s"] else ""
        if serial and not re.match(r"^[\d.]+:\d+$", serial):    # each USB serial is its own phone; ip:port
            full = re.sub(r"(?m)^\[ro\.serialno\]: \[.*\]$", f"[ro.serialno]: [{serial}]", full)  # = same phone
        return full

    if key.startswith("sh ") and "echo ==pk:" in key:
        for name in re.findall(r"echo ==pk:(\w+)", key):
            sys.stdout.write(f"==pk:{name}\n")
            if name == "props":
                sys.stdout.write(getprop_full())
                continue
            resp = next((r for rx, r in rules if re.search(rx, f"caps:{name}")), {})
            sys.stdout.write(resp.get("out", ""))
        return 0

    m = re.match(r"^sh getprop ?(\S*)$", key)
    if m:
        full = getprop_full()
        if not m[1]:
            sys.stdout.write(full)
            return 0
        v = re.search(r"^\[" + re.escape(m[1]) + r"\]: \[(.*)\]$", full, re.M)
        sys.stdout.write((v[1] if v else "") + "\n")
        return 0
    if args and args[0] == "pull" and len(args) == 3:
        remote, local = args[1], Path(args[2])
        dst = local / PurePosixPath(remote).name if local.is_dir() else local
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(b"fake:" + remote.encode())
        sys.stdout.write(f"{remote}: 1 file pulled.\n")
        return 0

    for rx, resp in rules:
        if re.search(rx, key):
            if "out_b64" in resp:
                sys.stdout.buffer.write(base64.b64decode(resp["out_b64"]))
            else:
                sys.stdout.write(resp.get("out", ""))
            sys.stderr.write(resp.get("err", ""))
            return resp.get("rc", 0)
    sys.stderr.write(f"fake adb: no fixture for {key!r}\n")
    return 1


if __name__ == "__main__":
    sys.exit(main())
