"""Windows / macOS portability, tested on any OS by faking the platform: data and config folders, file names that
Windows refuses, case-insensitive clashes, GoPro interface discovery from captured ipconfig / ifconfig / PowerShell
output, where adb is looked for, and how the CLI and GUI behave when a module says it can't work on this computer.
Nothing here runs ipconfig, ifconfig, adb or a real device; the GoPro guard from test_gopro is in force."""
import contextlib
import io
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path, PureWindowsPath
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import SCRATCH  # noqa: E402  (puts the package on sys.path)

import test_gopro  # noqa: E402,F401  (guard: camera HTTP only to 127.0.0.1, no real interfaces)

from gadgetry.android import phone_backup  # noqa: E402
from gadgetry.android import adbx
from gadgetry import cli, common
from gadgetry.devices import gopro
from gadgetry.library import media  # noqa: E402
from gadgetry.common import Ctx  # noqa: E402
from test_media import FakeSource, lib_files  # noqa: E402

# ---- captured output (realistic samples; the USB NCM adapter is a GoPro whose serial ends in 590) ------------------
IPCONFIG_EN = """
Windows IP Configuration

   Host Name . . . . . . . . . . . . : DESKTOP-4KQ2F1L
   Primary Dns Suffix  . . . . . . . :
   Node Type . . . . . . . . . . . . : Hybrid
   IP Routing Enabled. . . . . . . . : No
   WINS Proxy Enabled. . . . . . . . : No

Ethernet adapter Ethernet:

   Media State . . . . . . . . . . . : Media disconnected
   Connection-specific DNS Suffix  . :
   Description . . . . . . . . . . . : Realtek PCIe GbE Family Controller
   Physical Address. . . . . . . . . : 00-D8-61-12-34-56
   DHCP Enabled. . . . . . . . . . . : Yes
   Autoconfiguration Enabled . . . . : Yes

Ethernet adapter Ethernet 3:

   Connection-specific DNS Suffix  . :
   Description . . . . . . . . . . . : UsbNcm Host Device
   Physical Address. . . . . . . . . : 06-57-41-90-12-34
   DHCP Enabled. . . . . . . . . . . : Yes
   Autoconfiguration Enabled . . . . : Yes
   Link-local IPv6 Address . . . . . : fe80::a1b2:c3d4:e5f6:1234%17(Preferred)
   IPv4 Address. . . . . . . . . . . : 172.25.190.50(Preferred)
   Subnet Mask . . . . . . . . . . . : 255.255.255.0
   Lease Obtained. . . . . . . . . . : Saturday, December 5, 2026 10:02:11
   Lease Expires . . . . . . . . . . : Saturday, December 5, 2026 11:02:11
   Default Gateway . . . . . . . . . :
   DHCP Server . . . . . . . . . . . : 172.25.190.51
   NetBIOS over Tcpip. . . . . . . . : Enabled

Wireless LAN adapter Wi-Fi:

   Connection-specific DNS Suffix  . : lan
   Description . . . . . . . . . . . : Intel(R) Wi-Fi 6 AX201 160MHz
   Physical Address. . . . . . . . . : 3C-A9-F4-11-22-33
   DHCP Enabled. . . . . . . . . . . : Yes
   Autoconfiguration Enabled . . . . : Yes
   IPv4 Address. . . . . . . . . . . : 192.168.1.23(Preferred)
   Subnet Mask . . . . . . . . . . . : 255.255.255.0
   Default Gateway . . . . . . . . . : 192.168.1.1

Ethernet adapter Ethernet 5:

   Connection-specific DNS Suffix  . :
   Description . . . . . . . . . . . : Remote NDIS Compatible Device
   Physical Address. . . . . . . . . : 02-11-22-33-44-55
   DHCP Enabled. . . . . . . . . . . : Yes
   Autoconfiguration Enabled . . . . : Yes
   Autoconfiguration IPv4 Address. . : 169.254.12.7(Preferred)
   Subnet Mask . . . . . . . . . . . : 255.255.0.0
"""

IPCONFIG_DE = """
Windows-IP-Konfiguration

Ethernet-Adapter Ethernet 2:

   Verbindungsspezifisches DNS-Suffix:
   Beschreibung. . . . . . . . . . . : UsbNcm Host Device #2
   Physische Adresse . . . . . . . . : 06-57-41-90-AB-CD
   DHCP aktiviert. . . . . . . . . . : Ja
   IPv4-Adresse  . . . . . . . . . . : 172.21.145.53(Bevorzugt)
   Subnetzmaske  . . . . . . . . . . : 255.255.255.0
   Standardgateway . . . . . . . . . :
"""

IFCONFIG_MAC = """lo0: flags=8049<UP,LOOPBACK,RUNNING,MULTICAST> mtu 16384
\toptions=1203<RXCSUM,TXCSUM,TXSTATUS,SW_TIMESTAMP>
\tinet 127.0.0.1 netmask 0xff000000
\tinet6 ::1 prefixlen 128
\tnd6 options=201<PERFORMNUD,DAD>
gif0: flags=8010<POINTOPOINT,MULTICAST> mtu 1280
en0: flags=8863<UP,BROADCAST,SMART,RUNNING,SIMPLEX,MULTICAST> mtu 1500
\toptions=6460<TSO4,TSO6,CHANNEL_IO,PARTIAL_CSUM,ZEROINVERT_CSUM>
\tether 3c:22:fb:12:34:56
\tinet6 fe80::1c2a:1b3c:4d5e:6f70%en0 prefixlen 64 secured scopeid 0xb
\tinet 192.168.1.40 netmask 0xffffff00 broadcast 192.168.1.255
\tnd6 options=201<PERFORMNUD,DAD>
\tmedia: autoselect
\tstatus: active
en7: flags=8863<UP,BROADCAST,SMART,RUNNING,SIMPLEX,MULTICAST> mtu 1500
\toptions=404<VLAN_MTU,CHANNEL_IO>
\tether 06:57:41:90:56:78
\tinet6 fe80::857:41ff:fe90:5678%en7 prefixlen 64 secured scopeid 0x14
\tinet 172.20.145.53 netmask 0xffffff00 broadcast 172.20.145.255
\tnd6 options=201<PERFORMNUD,DAD>
\tmedia: autoselect (100baseTX <full-duplex>)
\tstatus: active
en8: flags=8863<UP,BROADCAST,SMART,RUNNING,SIMPLEX,MULTICAST> mtu 1500
\tether 06:57:41:90:00:01
\tinet 169.254.33.9 netmask 0xffff0000 broadcast 169.254.255.255
\tstatus: active
utun3: flags=8051<UP,POINTOPOINT,RUNNING,MULTICAST> mtu 1380
\tinet 10.8.0.2 --> 10.8.0.2 netmask 0xffffffff
"""

PS_ADDRS = ('[{"InterfaceAlias":"Ethernet 3","IPAddress":"172.25.190.50","PrefixLength":24},'
            '{"InterfaceAlias":"Wi-Fi","IPAddress":"192.168.1.23","PrefixLength":24},'
            '{"InterfaceAlias":"Loopback Pseudo-Interface 1","IPAddress":"127.0.0.1","PrefixLength":8}]')
PS_ADAPTERS = ('[{"Name":"Ethernet 3","InterfaceDescription":"UsbNcm Host Device","Status":"Up"},'
               '{"Name":"Wi-Fi","InterfaceDescription":"Intel(R) Wi-Fi 6 AX201 160MHz","Status":"Up"}]')


def fake_run(table):
    """args -> canned stdout; records every call (and fails the test for anything not in the table)."""
    calls = []

    def run(args):
        calls.append(list(args))
        for prefix, out in table:
            if list(args[:len(prefix)]) == prefix:
                return out
        raise AssertionError(f"unexpected command {args}")
    run.calls = calls
    return run


# ---- paths -----------------------------------------------------------------------------------------------------------
class PathsTest(unittest.TestCase):
    def test_data_and_config_dirs_per_platform(self):
        h = Path.home()
        self.assertEqual(common.home("linux", {}), h / ".local" / "share" / "gadgetry")
        self.assertEqual(common.home("linux", {"XDG_DATA_HOME": "/x/data"}), Path("/x/data/gadgetry"))
        self.assertEqual(common.config_dir("linux", {}), h / ".config" / "gadgetry")
        self.assertEqual(common.config_dir("linux", {"XDG_CONFIG_HOME": "/x/cfg"}), Path("/x/cfg/gadgetry"))
        win = {"LOCALAPPDATA": r"C:\Users\ana\AppData\Local", "APPDATA": r"C:\Users\ana\AppData\Roaming"}
        self.assertEqual(PureWindowsPath(common.home("win32", win)), PureWindowsPath(r"C:\Users\ana\AppData\Local\Gadgetry"))
        self.assertEqual(PureWindowsPath(common.config_dir("win32", win)),
                         PureWindowsPath(r"C:\Users\ana\AppData\Roaming\Gadgetry"))
        self.assertEqual(common.home("darwin", {}), h / "Library" / "Application Support" / "Gadgetry")
        self.assertEqual(common.config_dir("darwin", {}), common.home("darwin", {}))
        for plat in ("linux", "win32", "darwin"):                     # $GADGETRY_HOME overrides the data folder
            self.assertEqual(common.home(plat, {**win, "GADGETRY_HOME": "/t/h"}), Path("/t/h"))
        self.assertEqual(common.host_os("win32"), "windows")
        self.assertEqual(common.host_os("darwin"), "mac")
        self.assertEqual(common.host_os("freebsd14"), "linux")

    def test_linux_defaults_unchanged(self):
        """The real (Linux) answer is what it always was: XDG, lower-case folder name."""
        if not sys.platform.startswith("linux"):
            self.skipTest("Linux only")
        with mock.patch.dict(os.environ, {"XDG_DATA_HOME": "/d", "XDG_CONFIG_HOME": "/c"}):
            os.environ.pop("GADGETRY_HOME", None)
            self.assertEqual(common.home(), Path("/d/gadgetry"))
            self.assertEqual(common.config_dir(), Path("/c/gadgetry"))

    def test_legacy_migration_is_linux_only(self):
        with tempfile.TemporaryDirectory(dir=SCRATCH) as td, mock.patch.dict(os.environ, {"XDG_DATA_HOME": td}), \
                mock.patch.object(sys, "platform", "win32"):
            os.environ.pop("GADGETRY_HOME", None)
            (Path(td) / "phonekit").mkdir()
            self.assertEqual(common.migrate_legacy_dirs(), [])
            self.assertTrue((Path(td) / "phonekit").is_dir())


# ---- file names --------------------------------------------------------------------------------------------------------
class WindowsNamesTest(unittest.TestCase):
    def test_win_name(self):
        cases = {"IMG_0001.JPG": "IMG_0001.JPG", "Screenshot 10:30:00.png": "Screenshot 10\uff1a30\uff1a00.png",
                 'a<b>c"d|e?f*g\\h.mp4': "a\uff1cb\uff1ec\uff02d\uff5ce\uff1ff\uff0ag\uff3ch.mp4",
                 "trailing. ": "trailing\uff0e\u3000", "dots...": "dots\uff0e\uff0e\uff0e", "CON": "CON_",
                 "con.txt": "con_.txt", "Aux.tar.gz": "Aux_.tar.gz", "COM1.jpg": "COM1_.jpg", "COM10.jpg": "COM10.jpg",
                 "LPT9": "LPT9_", "CONSOLE.txt": "CONSOLE.txt", "tab\there": "tab\u2409here", "": "_"}
        for raw, want in cases.items():
            self.assertEqual(common.win_name(raw), want, raw)
            self.assertEqual(common.win_name(common.win_name(raw)), want, f"not idempotent: {raw}")
        self.assertNotEqual(common.win_name("a:b"), common.win_name("a?b"))     # different names stay different
        for out in map(common.win_name, cases):
            self.assertFalse(set(out) & set('<>:"/\\|?*'), out)
            self.assertFalse(out.endswith((".", " ")), out)

    def test_phone_backup_mapping_is_windows_only(self):
        p = "/sdcard/Download/what? a:b*.pdf"
        self.assertEqual(phone_backup.local_rel(p, windows=False), "sdcard/Download/what? a:b*.pdf")
        self.assertEqual(phone_backup.local_rel(p, windows=True), "sdcard/Download/what\uff1f a\uff1ab\uff0a.pdf")
        self.assertEqual(phone_backup.local_rel("/sdcard/x/AUX/ok. ", windows=True), "sdcard/x/AUX_/ok\uff0e\u3000")
        for name in ("a:b", "CON.txt", "x. ", "q?"):                  # same mapping as gadgetry's own
            self.assertEqual(phone_backup.win_segment(name), common.win_name(name))
        with tempfile.TemporaryDirectory(dir=SCRATCH) as td:
            store = phone_backup.Store.__new__(phone_backup.Store)
            store.root = Path(td)
            with mock.patch.object(phone_backup, "WINDOWS", False):  # Linux layout: the phone path, byte for byte
                self.assertEqual(store.local_path(p), Path(td) / "files" / "sdcard/Download/what? a:b*.pdf")
            with mock.patch.object(phone_backup, "WINDOWS", True):
                self.assertEqual(store.local_path(p).name, "what\uff1f a\uff1ab\uff0a.pdf")

    def test_maint_pull_names_the_target_on_windows(self):
        from gadgetry.android import maint
        seen = []
        dev = types.SimpleNamespace(ctx=None, pull=lambda r, l: (seen.append(l), types.SimpleNamespace(ok=True))[1])
        with tempfile.TemporaryDirectory(dir=SCRATCH) as td:
            with mock.patch.object(maint, "is_windows", lambda: True):
                got = maint.pull(dev, Ctx(log=lambda m: None), "/sdcard/DCIM/a:b.jpg", td)
            self.assertEqual(got.name, "a\uff1ab.jpg")
            self.assertEqual(seen, [str(Path(td) / "a\uff1ab.jpg")])
            with mock.patch.object(maint, "is_windows", lambda: False):
                got = maint.pull(dev, Ctx(log=lambda m: None), "/sdcard/DCIM/a:b.jpg", td)
            self.assertEqual((got.name, seen[-1]), ("a:b.jpg", td))


class WindowsImportTest(unittest.TestCase):
    """The import engine as it behaves on Windows (names mapped, case-insensitive clashes), run on this disk."""

    def setUp(self):
        Path(SCRATCH).mkdir(parents=True, exist_ok=True)
        self.td = tempfile.TemporaryDirectory(prefix="pk-plat-", dir=SCRATCH)
        self.lib = Path(self.td.name) / "Library"
        self.patches = [mock.patch.object(media, "WINDOWS_NAMES", True), mock.patch.object(media, "_FOLD_NFC", True),
                        mock.patch.object(media, "_exiftool", lambda: None)]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.td.cleanup()

    def test_names_mapped_clashes_suffixed_index_stable(self):
        src = FakeSource({"DCIM/100/Shot 10:30.jpg": b"A" * 10, "DCIM/100/IMG_1.JPG": b"B" * 11,
                          "DCIM/101/img_1.jpg": b"C" * 12, "DCIM/101/CON.jpg": b"D" * 13})
        plan = media.plan_import(src, self.lib, layout="{camera}/{year}")
        targets = sorted(e.target for e in plan.entries)
        self.assertIn("Test Cam/2024/Shot 10\uff1a30.jpg", targets)
        self.assertIn("Test Cam/2024/CON_.jpg", targets)
        folded = [t.lower() for t in targets]
        self.assertEqual(len(folded), len(set(folded)), f"case clash not resolved: {targets}")
        res = media.run_import(plan, Ctx(log=lambda m: None))
        self.assertEqual((res["copied"], res["failed"]), (4, []))
        got = lib_files(self.lib)
        self.assertEqual(sorted(got), targets)
        self.assertTrue(all(not set(Path(g).name) & set('<>:"\\|?*') for g in got))
        again = media.plan_import(src, self.lib, layout="{camera}/{year}")      # re-run: all recognised
        self.assertEqual({e.action for e in again.entries}, {"imported"})
        self.assertEqual(sorted(e.target for e in again.entries), targets)

    def test_reserved_folder_names(self):
        self.assertEqual(media._safe_seg("AUX"), "AUX_")
        self.assertEqual(media._safe_seg("a:b"), "a_b")                 # folder segments: as on every system
        self.assertEqual(media.fs_name("a:b.jpg"), "a\uff1ab.jpg")

    def test_long_paths_get_the_prefix(self):
        short = Path("C:/Users/a/Pictures/x.jpg")
        self.assertEqual(media._long(short), short)
        long_ = "C:\\Users\\a\\" + "\\".join(["folder%02d" % i for i in range(30)]) + "\\x.jpg"
        with mock.patch("os.path.abspath", lambda s: s):
            self.assertTrue(str(media._long(Path(long_))).startswith("\\\\?\\"))
            unc = "\\\\server\\share\\" + "d" * 250
            self.assertTrue(str(media._long(Path(unc))).startswith("\\\\?\\UNC\\server"))
        with mock.patch.object(media, "WINDOWS_NAMES", False):
            self.assertEqual(media._long(Path(long_)), Path(long_))

    def test_library_lock_uses_msvcrt_without_fcntl(self):
        calls = []
        fake = types.SimpleNamespace(LK_NBLCK=2, locking=lambda fd, mode, n: calls.append((mode, n)))
        with tempfile.TemporaryFile("a+", dir=SCRATCH) as f, mock.patch.object(media, "fcntl", None), \
                mock.patch.object(media, "msvcrt", fake):
            self.assertTrue(media._lock(f))
        self.assertEqual(calls, [(2, 1)])

        def busy(*a):
            raise OSError(13, "locked")
        fake.locking = busy
        with tempfile.TemporaryFile("a+", dir=SCRATCH) as f, mock.patch.object(media, "fcntl", None), \
                mock.patch.object(media, "msvcrt", fake):
            self.assertFalse(media._lock(f))

    def test_no_hardlinks_fallback(self):
        """exFAT/FAT (and some network shares) have no hard links: the copy still lands, never over a file."""
        (self.lib / "d").mkdir(parents=True)
        (self.lib / "d" / "x.jpg").write_bytes(b"old")
        tmp = self.lib / "t.part"
        tmp.write_bytes(b"new")

        def no_link(a, b):
            raise OSError(1, "Operation not permitted")
        with mock.patch("os.link", no_link):
            rel = media._place(tmp, self.lib, "d", "X.JPG")
        self.assertEqual((self.lib / "d" / "x.jpg").read_bytes(), b"old")
        self.assertTrue((self.lib / rel).read_bytes() == b"new" and rel != "d/x.jpg")


# ---- GoPro discovery ---------------------------------------------------------------------------------------------------
class GoProInterfacesTest(unittest.TestCase):
    def test_ipconfig_english(self):
        ifs = gopro.parse_ipconfig(IPCONFIG_EN)
        by = {i["ifname"]: i for i in ifs}
        self.assertEqual(by["Ethernet 3"]["addrs"], [("172.25.190.50", 24)])
        self.assertEqual(by["Ethernet 3"]["driver"], "cdc_ncm")
        self.assertEqual(by["Wi-Fi"]["addrs"], [("192.168.1.23", 24)])
        self.assertEqual(by["Ethernet 5"], {"ifname": "Ethernet 5", "state": "up", "addrs": [], "driver": "rndis_host"})
        self.assertNotIn("Ethernet", by)                                # disconnected, no address, not USB
        cands = gopro.candidates(ifs)
        self.assertEqual([(c["address"], c["via"], c["ifname"]) for c in cands], [("172.25.190.51", "usb", "Ethernet 3")])
        self.assertTrue(gopro.possible(ifs))
        hints = gopro.hints(ifs, [])
        self.assertTrue(any("Ethernet 5" in h and "no address" in h for h in hints))

    def test_ipconfig_german(self):
        ifs = gopro.parse_ipconfig(IPCONFIG_DE)
        self.assertEqual(ifs, [{"ifname": "Ethernet 2", "state": "up", "addrs": [("172.21.145.53", 24)],
                                "driver": "cdc_ncm"}])
        self.assertEqual(gopro.candidates(ifs)[0]["address"], "172.21.145.51")

    def test_ifconfig_mac(self):
        ifs = gopro.parse_ifconfig(IFCONFIG_MAC)
        by = {i["ifname"]: i for i in ifs}
        self.assertNotIn("lo0", by)
        self.assertEqual(by["en7"]["addrs"], [("172.20.145.53", 24)])
        self.assertEqual(by["en8"]["addrs"], [])                        # self-assigned 169.254: no DHCP answer
        self.assertEqual(by["utun3"]["addrs"], [("10.8.0.2", 32)])
        self.assertEqual(by["gif0"]["state"], "down")
        self.assertEqual([c["address"] for c in gopro.candidates(ifs)], ["172.20.145.51"])

    def test_powershell_json(self):
        ifs = gopro.parse_netip_json(PS_ADDRS, PS_ADAPTERS)
        self.assertEqual([(i["ifname"], i["driver"]) for i in ifs], [("Ethernet 3", "cdc_ncm"), ("Wi-Fi", "")])
        one = gopro.parse_netip_json('{"InterfaceAlias":"Ethernet 3","IPAddress":"172.25.190.50","PrefixLength":24}')
        self.assertEqual(one[0]["addrs"], [("172.25.190.50", 24)])         # ConvertTo-Json: one object, no list
        self.assertEqual(gopro.parse_netip_json("garbage"), [])

    def test_list_interfaces_per_platform_without_running_anything(self):
        run = fake_run([(["ipconfig", "/all"], IPCONFIG_EN)])
        self.assertEqual(len(gopro.candidates(gopro.list_interfaces(platform="win32", run=run))), 1)
        self.assertEqual(run.calls, [["ipconfig", "/all"]])
        outs = iter([PS_ADDRS, PS_ADAPTERS])                            # ipconfig gave nothing: PowerShell
        run2 = fake_run([(["ipconfig"], "")])

        def ps(args):
            return run2(args) if args[0] == "ipconfig" else next(outs)
        ifs = gopro.list_interfaces(platform="win32", run=ps)
        self.assertEqual(gopro.candidates(ifs)[0]["address"], "172.25.190.51")
        run = fake_run([(["/sbin/ifconfig"], IFCONFIG_MAC), (["ifconfig"], IFCONFIG_MAC)])
        self.assertEqual(gopro.candidates(gopro.list_interfaces(platform="darwin", run=run))[0]["address"],
                         "172.20.145.51")

    def test_troubleshooting_per_platform(self):
        self.assertIn("NetworkManager", gopro.troubleshoot("linux")[3])
        self.assertIn("UsbNcm", gopro.troubleshoot("win32")[3])
        self.assertIn("System Settings", gopro.troubleshoot("darwin")[3])
        self.assertEqual(len(gopro.troubleshoot("win32")), len(gopro.troubleshoot("linux")))


# ---- adb -------------------------------------------------------------------------------------------------------------
class AdbDiscoveryTest(unittest.TestCase):
    WIN = {"LOCALAPPDATA": r"C:\Users\ana\AppData\Local", "USERPROFILE": r"C:\Users\ana",
           "ProgramFiles": r"C:\Program Files", "ChocolateyInstall": r"C:\ProgramData\chocolatey"}

    def test_candidates(self):
        w = adbx.adb_candidates("win32", self.WIN)
        self.assertEqual(w[0], r"C:\Users\ana\AppData\Local\Android\Sdk\platform-tools\adb.exe")
        for want in (r"C:\Users\ana\scoop\shims\adb.exe", r"C:\ProgramData\chocolatey\bin\adb.exe",
                     r"C:\Program Files\platform-tools\adb.exe"):
            self.assertIn(want, w)
        self.assertEqual(adbx.adb_candidates("win32", {**self.WIN, "ANDROID_HOME": r"D:\sdk"})[0],
                         r"D:\sdk\platform-tools\adb.exe")
        m = adbx.adb_candidates("darwin", {"HOME": "/Users/ana"})
        self.assertEqual(m[:3], ["/Users/ana/Library/Android/sdk/platform-tools/adb", "/opt/homebrew/bin/adb",
                                 "/usr/local/bin/adb"])
        self.assertEqual(adbx.adb_candidates("linux", {"HOME": "/home/ana"}), [])

    def test_find_adb(self):
        self.assertEqual(adbx.find_adb("win32", self.WIN, which=lambda n: "C:\\x\\adb.exe", isfile=lambda p: True), "adb")
        hit = r"C:\ProgramData\chocolatey\bin\adb.exe"
        self.assertEqual(adbx.find_adb("win32", self.WIN, which=lambda n: None, isfile=lambda p: p == hit), hit)
        self.assertEqual(adbx.find_adb("darwin", {"HOME": "/Users/ana"}, which=lambda n: None,
                                       isfile=lambda p: p == "/opt/homebrew/bin/adb"), "/opt/homebrew/bin/adb")
        self.assertEqual(adbx.find_adb("darwin", {}, which=lambda n: None, isfile=lambda p: False), "adb")

    def test_env_override_and_linux_unchanged(self):
        with mock.patch.dict(os.environ, {"GADGETRY_ADB": "/opt/x/adb"}):
            self.assertEqual(adbx.adb_bin(), "/opt/x/adb")
        with mock.patch.dict(os.environ, {}, clear=False), mock.patch.object(sys, "platform", "linux"):
            os.environ.pop("GADGETRY_ADB", None)
            adbx._FOUND.clear()
            self.assertEqual(adbx.adb_bin(), "adb")
        adbx._FOUND.clear()

    def test_no_phone_checklist_per_platform(self):
        lin, win, mac = (adbx.no_device_checklist(p) for p in ("linux", "win32", "darwin"))
        self.assertTrue(any(c.startswith("Linux:") for c in lin))
        self.assertFalse(any(c.startswith("Windows:") for c in lin))
        self.assertFalse(any(c.startswith("Linux:") for c in win + mac))
        self.assertTrue(any("Samsung" in c and "USB Driver" in c for c in win))
        self.assertTrue(any("Google USB Driver" in c for c in win))
        self.assertTrue(any(c.startswith("macOS:") for c in mac))
        self.assertIn("Samsung", adbx.state_help("no permissions", "win32"))
        self.assertIn("udev", adbx.state_help("no permissions", "linux"))


# ---- CLI and GUI when a module can't work here -----------------------------------------------------------------------
def fake_module(ok, why=""):
    m = types.ModuleType("fake")
    m.platform_support = lambda: (ok, why)
    m.list_removable = lambda: (_ for _ in ()).throw(AssertionError("must not be called when unsupported"))
    m.list_cameras = m.list_removable
    return m


STORAGE_WHY = "SD cards on this computer need a storage backend; not available on Windows yet because test."
CAMERA_WHY = "Cameras need WPD; not available on Windows yet because test."


class GatingTest(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory(dir=SCRATCH)
        self.env = mock.patch.dict(os.environ, {"GADGETRY_HOME": self.td.name})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.td.cleanup()

    def mods(self):
        return mock.patch.dict(sys.modules, {"gadgetry.devices.storage": fake_module(False, STORAGE_WHY),
                                             "gadgetry.devices.camera": fake_module(False, CAMERA_WHY)})

    def cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(list(argv))
        return rc, out.getvalue(), err.getvalue()

    def test_feature_support(self):
        with self.mods():
            self.assertEqual(common.feature_support("storage"), (False, STORAGE_WHY))
        with mock.patch.dict(sys.modules, {"gadgetry.devices.storage": fake_module(True)}):
            self.assertEqual(common.feature_support("storage"), (True, ""))
        bare = types.ModuleType("bare")                     # before the other agents' platform_support() exists
        with mock.patch.dict(sys.modules, {"gadgetry.devices.storage": bare, "gadgetry.devices.camera": bare}):
            self.assertEqual(common.feature_support("storage", platform="linux"), (True, ""))
            ok, why = common.feature_support("storage", platform="win32")
            self.assertFalse(ok)
            self.assertIn("Windows", why)
            self.assertIn("drive letter", why)
            ok, why = common.feature_support("camera", platform="darwin")
            self.assertIn("macOS", why)
            self.assertIn("Image Capture", why)

        def broken():
            raise RuntimeError("no WPD")
        m = types.ModuleType("m")
        m.platform_support = broken
        with mock.patch.dict(sys.modules, {"gadgetry.devices.camera": m}):
            self.assertEqual(common.feature_support("camera")[0], False)

    def test_cli_devices_and_commands_say_why(self):
        with self.mods(), mock.patch.object(cli, "host_os", lambda platform=None: "windows"):
            rc, out, _ = self.cli("devices", "--kind", "storage,camera")
            self.assertEqual(rc, 0)
            self.assertIn(STORAGE_WHY, out)
            self.assertIn(CAMERA_WHY, out)
            rc, out, _ = self.cli("--json", "devices", "--kind", "storage")
            self.assertIn('"storage_error"', out)
            rc, _, err = self.cli("storage", "list")
            self.assertEqual(rc, 2)
            self.assertIn(STORAGE_WHY, err)
            rc, _, err = self.cli("camera", "list")
            self.assertEqual(rc, 2)
            self.assertIn(CAMERA_WHY, err)

    def test_cli_repair(self):
        calls = []
        m = fake_module(True)
        snap = types.SimpleNamespace(drive_info=lambda d: {"label": "SD card", "device": "disk4"},
                                     token=lambda d: "disk4")
        m._resolve = lambda b, t: (snap, "disk4", None)
        m.repair_filesystem = lambda ctx, t, confirm=None: (calls.append((ctx.dry_run, t, confirm)),
                                                            {"dry_run": ctx.dry_run, "repaired": True})[1]
        import gadgetry.devices                                         # `from .devices import storage` reads the package
        with mock.patch.dict(sys.modules, {"gadgetry.devices.storage": m}), mock.patch.object(gadgetry.devices, "storage", m), \
                mock.patch.object(cli, "host_os", lambda platform=None: "mac"):
            rc, _, err = self.cli("storage", "repair", "disk4")
            self.assertEqual(rc, 2)
            self.assertIn("--confirm disk4", err)                       # live needs the token
            rc, _, _ = self.cli("storage", "repair", "disk4", "-n")
            self.assertEqual((rc, calls[-1]), (0, (True, "disk4", None)))
            rc, _, _ = self.cli("storage", "repair", "disk4", "--confirm", "disk4", "-y")
            self.assertEqual((rc, calls[-1]), (0, (False, "disk4", "disk4")))
        bare = fake_module(True)                                        # Linux backend: no repair
        bare._resolve = m._resolve
        with mock.patch.dict(sys.modules, {"gadgetry.devices.storage": bare}), mock.patch.object(gadgetry.devices, "storage", bare):
            rc, _, err = self.cli("storage", "repair", "disk4", "-n")
            self.assertEqual(rc, 2)
            self.assertIn("fsck", err)

    def test_cli_on_linux_ignores_gating(self):
        with mock.patch.object(cli, "host_os", lambda platform=None: "linux"), self.mods():
            self.assertEqual(cli._support("storage"), (True, ""))

    def test_install_desktop_off_linux(self):
        for plat, word in (("windows", "Start"), ("mac", "Applications")):
            with mock.patch.object(cli, "host_os", lambda platform=None, p=plat: p):
                rc, out, _ = self.cli("install-desktop")
            self.assertEqual(rc, 0)
            self.assertIn(word, out)

    def test_mount_paths(self):
        self.assertTrue(cli._is_mount_path("E:", "win32"))
        self.assertTrue(cli._is_mount_path("E:\\", "win32"))
        self.assertTrue(cli._is_mount_path("/Volumes/EOS_DIGITAL", "darwin"))
        self.assertFalse(cli._is_mount_path("/dev/sdb1", "linux"))
        self.assertFalse(cli._is_mount_path("2", "win32"))
        self.assertTrue(cli._on_removable_root("/Volumes/EOS_DIGITAL", "darwin"))
        self.assertFalse(cli._on_removable_root("/Users/ana/Pictures", "darwin"))
        self.assertTrue(cli._on_removable_root("E:\\DCIM", "win32", {"SystemDrive": "C:"}))
        self.assertFalse(cli._on_removable_root("C:\\Users\\ana", "win32", {"SystemDrive": "C:"}))
        self.assertTrue(cli._on_removable_root("/run/media/ana/CARD", "linux"))

    def test_open_with_system(self):
        with tempfile.TemporaryDirectory(dir=SCRATCH) as td:
            got = []
            self.assertEqual(common.open_with_system(td, "win32", startfile=got.append), "")
            self.assertEqual(got, [os.path.abspath(td)])
            self.assertEqual(common.open_with_system(td, "darwin", run=got.append), "")
            self.assertEqual(got[-1], ["open", os.path.abspath(td)])
            self.assertIn("doesn't exist", common.open_with_system(os.path.join(td, "nope"), "darwin", run=got.append))


# The GUI's side of this (status pages, device menu, install-desktop off Linux) is in test_gui.py, PlatformGatingTest:
# it needs test_gui's private Broadway display, which test_gui shuts down when its module is done.



class CameraBackendCliTest(unittest.TestCase):
    """The CLI's camera commands on the wpd (Windows) and gphoto2 (macOS) backends, selected here with
    GADGETRY_CAMERA_BACKEND: no GIO volume monitor, so no PyGObject needed. Never runs PowerShell or gphoto2."""

    def setUp(self):
        self.td = tempfile.TemporaryDirectory(dir=SCRATCH)
        self.env = mock.patch.dict(os.environ, {"GADGETRY_HOME": self.td.name})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.td.cleanup()

    cli = GatingTest.cli

    @staticmethod
    def no_gio():
        raise AssertionError("the volume monitor (gi) must not be used on this backend")

    def test_wpd_list_devices_and_settings_refused(self):
        from gadgetry.devices import camera
        dev = camera.CameraDevice(uri="wpd:Canon EOS R6", label="Canon EOS R6", kind="camera", protocol="ptp",
                                  backend="wpd", serial="0123ABC", path="::{20D04FE0}\\?\\usb#vid_04a9")
        seen = []

        def lister(monitor=None, **kw):
            seen.append(monitor)
            return [dev]
        with mock.patch.dict(os.environ, {"GADGETRY_CAMERA_BACKEND": "wpd", "GADGETRY_POWERSHELL": "/fake/ps"}), \
                mock.patch.object(camera, "list_cameras", lister), mock.patch.object(cli, "_volume_monitor", self.no_gio):
            rc, out, err = self.cli("--json", "camera", "list")
            self.assertEqual(rc, 0, err)
            self.assertIn("Canon EOS R6", out)
            rc, out, err = self.cli("--json", "devices", "--kind", "camera")
            self.assertEqual(rc, 0, err)
            self.assertIn("0123ABC", out)
            self.assertNotIn("cameras_error", out)
            with mock.patch.object(camera, "find_camera", lambda i, m=None, **k: (seen.append(m), dev)[1]):
                rc, out, err = self.cli("-y", "camera", "set-clock", "0123ABC")
            self.assertNotEqual(rc, 0)
            self.assertIn("Windows Portable Devices", out + err)
        self.assertEqual(seen, [None, None, None])

    def test_gvfs_error_text_comes_from_the_backend(self):
        from gadgetry.devices import camera

        def no_gi():
            raise ImportError("No module named 'gi'")
        why = "Cameras are found through GIO/gvfs, which needs PyGObject (python3-gi): test"
        with mock.patch.dict(os.environ, {"GADGETRY_CAMERA_BACKEND": "gvfs"}), \
                mock.patch.object(cli, "_volume_monitor", no_gi), \
                mock.patch.object(camera, "platform_support", lambda backend=None: (False, why)):
            rc, out, err = self.cli("--json", "devices", "--kind", "camera")
            self.assertIn(why, out)
            rc, out, err = self.cli("camera", "list")
            self.assertNotEqual(rc, 0)
            self.assertIn("python3-gi", out + err)

    def test_gphoto2_camera_list_with_gi_blocked(self):
        """A separate Python where `import gi` fails, as on a Mac or Windows without PyGObject: `camera list` and
        `devices` still work through the (fake) gphoto2 command."""
        import json
        import subprocess
        tests = Path(__file__).resolve().parent
        wrapper = Path(self.td.name) / "gphoto2"
        wrapper.write_text(f"#!/bin/sh\nexec {sys.executable} {tests / 'fake_gphoto2.py'} \"$@\"\n")
        wrapper.chmod(0o755)
        log = Path(self.td.name) / "gp.log"
        env = {**os.environ, "GADGETRY_CAMERA_BACKEND": "gphoto2", "GADGETRY_GPHOTO2": str(wrapper),
               "FAKE_GP_LOG": str(log), "PYTHONPATH": str(tests.parent), "GADGETRY_ADB": "/nonexistent/adb"}
        code = ("import sys; sys.modules['gi'] = None\n"
                "from gadgetry import cli\n"
                "rc = cli.main(sys.argv[1:])\n"
                "assert sys.modules['gi'] is None\n"
                "sys.exit(rc)\n")
        for argv in (["--json", "camera", "list"], ["--json", "devices", "--kind", "camera"]):
            p = subprocess.run([sys.executable, "-c", code, *argv], env=env, capture_output=True, text=True,
                               timeout=60)
            self.assertEqual(p.returncode, 0, p.stderr)
            data = json.loads(p.stdout)
            cams = data if isinstance(data, list) else data["cameras"]
            self.assertEqual([(c["label"], c["backend"], c["port"]) for c in cams],
                             [("Canon EOS R6", "gphoto2", "usb:001,005")], p.stdout)
            self.assertEqual(cams[0]["serial"], "0123456789ab")
        self.assertIn("--auto-detect", log.read_text())


if __name__ == "__main__":
    unittest.main()
