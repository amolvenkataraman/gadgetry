"""Contacts backup in gadgetry/android/phone_backup.py against a fake phone (no adb, no real device)."""
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness  # noqa: E402,F401  (puts the repository on sys.path)
from gadgetry.android import phone_backup as pb  # noqa: E402

VCARD = ("BEGIN:VCARD\nVERSION:2.1\nFN:Ada Lovelace\nTEL;CELL:+44 20 0000 0001\nEND:VCARD\n"
         "BEGIN:VCARD\nVERSION:2.1\nFN:Bob\nEND:VCARD\n")


def rows(cols, data):
    return "\n".join(f"Row: {i} " + ", ".join(f"{c}={v}" for c, v in zip(cols, r)) for i, r in enumerate(data)) + "\n"


DATA_COLS = ["contact_id", "display_name", "mimetype"] + [f"data{i}" for i in range(1, 11)]
MT = "vnd.android.cursor.item/"
DATA = [
    ["1", "Ada Lovelace", MT + "name", "Ada Lovelace", "Ada", "Lovelace"] + ["NULL"] * 7,
    ["1", "Ada Lovelace", MT + "phone_v2", "+44 20 0000 0001", "2"] + ["NULL"] * 8,
    ["1", "Ada Lovelace", MT + "email_v2", "ada@example.org", "1"] + ["NULL"] * 8,
    ["1", "Ada Lovelace", MT + "organization", "Analytical; Engines, Ltd", "NULL", "NULL", "Programmer"] + ["NULL"] * 6,
    ["1", "Ada Lovelace", MT + "contact_event", "1815-12-10", "3"] + ["NULL"] * 8,
    ["2", "Bob", MT + "phone_v2", "555-0100", "1"] + ["NULL"] * 8,
]


class FakeAdb:
    def __init__(self, exporter_works: bool, contacts=(("1", "0r1-ABC"), ("2", "0r2-DEF"))):
        self.exporter_works, self.contacts, self.cmds = exporter_works, contacts, []

    def text(self, cmd):
        self.cmds.append(cmd)
        if "contacts/contacts" in cmd:
            return rows(["_id", "lookup"], self.contacts) if self.contacts else "No result found.\n"
        if "contacts/data" in cmd:
            return rows(DATA_COLS, DATA)
        raise AssertionError(cmd)

    def out(self, cmd, check=True):
        self.cmds.append(cmd)
        assert cmd.startswith("content read --uri ") and "as_multi_vcard/" in cmd, cmd
        assert "%3A" in cmd                                          # lookup keys joined by an encoded colon
        if self.exporter_works:
            return VCARD.encode()
        return b"Error while accessing provider:com.android.contacts\njava.io.FileNotFoundException: No files supported"


class ContactsBackupTest(unittest.TestCase):
    def setUp(self):
        base = os.environ.get("GADGETRY_TEST_TMP")
        self.tmp = tempfile.TemporaryDirectory(dir=base)
        self.store = pb.Store(Path(self.tmp.name) / "phone")

    def tearDown(self):
        self.store.db.close()
        self.tmp.cleanup()

    def run_backup(self, adb):
        b = pb.ProviderBackup(adb, self.store, "20261205T120000", "2026-12-05")
        b.contacts()
        return b, self.store.root / "exports" / "contacts-2026-12-05.vcf"

    def test_android_exporter_is_used_when_readable(self):
        b, f = self.run_backup(FakeAdb(exporter_works=True))
        text = f.read_bytes().decode()
        self.assertEqual(text.count("BEGIN:VCARD"), 2)
        self.assertIn("\r\nFN:Ada Lovelace\r\n", text)
        self.assertNotIn("\n\n", text.replace("\r\n", "\n").rstrip("\n") + "x")
        self.assertEqual(b.summary["contacts"], 2)

    def test_fallback_builds_vcards_from_data_rows(self):
        adb = FakeAdb(exporter_works=False)
        b, f = self.run_backup(adb)
        text = f.read_bytes().decode()
        self.assertEqual(text.count("BEGIN:VCARD"), 2)
        self.assertIn("FN:Ada Lovelace\r\nN:Lovelace;Ada;;;\r\n", text)
        self.assertIn("TEL;TYPE=CELL:+44 20 0000 0001", text)
        self.assertIn("EMAIL;TYPE=INTERNET,HOME:ada@example.org", text)
        self.assertIn("ORG:Analytical\\; Engines\\, Ltd", text)              # vCard escaping
        self.assertIn("TITLE:Programmer", text)
        self.assertIn("BDAY:1815-12-10", text)
        self.assertIn("FN:Bob\r\nN:Bob;;;;\r\nTEL;TYPE=HOME:555-0100", text)
        self.assertTrue(text.endswith("END:VCARD\r\n"))
        self.assertEqual(b.summary["contacts"], 2)

    def test_unchanged_second_run_is_not_rewritten_and_no_contacts_keeps_old(self):
        _, f = self.run_backup(FakeAdb(exporter_works=False))
        mtime = f.stat().st_mtime_ns
        self.run_backup(FakeAdb(exporter_works=False))
        self.assertEqual(f.stat().st_mtime_ns, mtime)
        b, _ = self.run_backup(FakeAdb(exporter_works=True, contacts=()))
        self.assertTrue(f.exists())                                          # 0 contacts: older export kept
        self.assertEqual(b.summary["contacts"], 0)

    def test_contacts_is_a_default_provider_part(self):
        self.assertIn("contacts", pb.PROVIDER_PARTS)


class FileBackupStreamTest(unittest.TestCase):
    """The tar stream from the phone (no adb: `stream` runs a local Python that writes a tar)."""
    TAR = ("import io, sys, tarfile\n"
           "t = tarfile.open(fileobj=sys.stdout.buffer, mode='w|')\n"
           "for name, n in (('sdcard/x/a.bin', 1 << 20), ('sdcard/x/b.bin', 4 << 20)):\n"
           "    ti = tarfile.TarInfo(name); ti.size = n; ti.mtime = 1700000000\n"
           "    t.addfile(ti, io.BytesIO(b'z' * n))\n"
           "t.close()\n")

    class StreamAdb:
        def __init__(self, script):
            self.script = script

        def out(self, cmd, check=True):
            return b""

        def push_bytes(self, data, remote):
            data.decode("utf-8")

        def stream(self, cmd):
            import subprocess
            return subprocess.Popen([sys.executable, "-c", self.script], stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE)

        def alive(self):
            return True

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=os.environ.get("GADGETRY_TEST_TMP"))
        self.store = pb.Store(Path(self.tmp.name) / "phone")
        self.batch = [("/sdcard/x/a.bin", 1 << 20, 1700000000), ("/sdcard/x/b.bin", 4 << 20, 1700000000)]

    def tearDown(self):
        self.store.db.close()
        self.tmp.cleanup()

    def run_batch(self):
        import threading
        box = {}

        def go():                                                        # sqlite: its own connection per thread
            store = pb.Store(self.store.root)
            try:
                box["n"] = pb.FileBackup(self.StreamAdb(self.TAR), store, "r")._pull_batch("test", self.batch)
            except Exception as e:                                       # noqa: BLE001
                box["err"] = e
            finally:
                store.db.close()
        t = threading.Thread(target=go, daemon=True)
        t.start()
        t.join(60)
        self.assertFalse(t.is_alive(), "hung: the tar stream was left blocked on a full pipe")
        return box

    def test_ok(self):
        box = self.run_batch()
        self.assertEqual(box.get("n"), 2)
        f = self.store.local_path("/sdcard/x/b.bin")
        self.assertEqual((f.stat().st_size, int(f.stat().st_mtime)), (4 << 20, 1700000000))

    def test_local_write_error_is_raised_not_reported_as_unreadable_and_never_hangs(self):
        self.store.local_path("/sdcard/x").parent.mkdir(parents=True)
        self.store.local_path("/sdcard/x").write_text("a file where the folder should be")
        box = self.run_batch()
        self.assertIsInstance(box.get("err"), OSError)

    def test_names_that_are_not_utf8_are_skipped_not_fatal(self):
        class ListAdb:
            def text(self, cmd):
                return (b"12 1700000000 /sdcard/Music/bad\xff.mp3\n5 1700000001 /sdcard/Music/ok.mp3\n"
                        ).decode("utf-8", "surrogateescape")
        fb = pb.FileBackup(ListAdb(), self.store, "r")
        self.assertEqual(fb.list_remote("/sdcard/Music"), [("/sdcard/Music/ok.mp3", 5, 1700000001)])

    def test_provider_permission_refusal_is_an_error_not_zero_rows(self):
        class DeniedAdb:
            def text(self, cmd):
                return ("Error while accessing provider:sms\njava.lang.SecurityException: Permission Denial: "
                        "reading com.android.providers.telephony.SmsProvider uri content://sms\n")
        with self.assertRaises(RuntimeError):
            pb.Provider(DeniedAdb()).query("content://sms")

        class EmptyAdb:
            def text(self, cmd):
                return "No result found.\n"
        self.assertEqual(pb.Provider(EmptyAdb()).query("content://sms"), [])


class WaDecryptTest(unittest.TestCase):
    def test_roundtrip_and_short_files(self):
        import hashlib
        import zlib
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        from gadgetry.android import wa_decrypt as wd
        root = bytes(range(32))
        key = wd.derive_key(root)
        iv = bytes(range(100, 116))
        prefix = b"\x0a\x12\x0a\x10" + iv                              # BackupPrefix{c15_iv{IV}}
        plain = b"SQLite format 3\x00" + b"x" * 1000
        body = AESGCM(key).encrypt(iv, zlib.compress(plain), None)
        data = bytes([len(prefix), 1]) + prefix + body
        data += hashlib.md5(data).digest()
        self.assertEqual(wd.inflate(wd.decrypt(data, key)), (plain, "sqlite"))
        with self.assertRaises(ValueError):
            wd.decrypt(data, wd.derive_key(bytes(32)))                 # wrong key
        for short in (b"", b"\x05", data[:10]):
            with self.assertRaises(ValueError):                         # an empty/cut-off pull: no IndexError
                wd.decrypt(short, key)
        with tempfile.TemporaryDirectory(dir=os.environ.get("GADGETRY_TEST_TMP")) as td:   # phone_backup's step
            store = pb.Store(Path(td) / "phone")
            src = store.local_path("/sdcard/Android/media/com.whatsapp/WhatsApp/Databases/msgstore.db.crypt15")
            src.parent.mkdir(parents=True)
            src.write_bytes(data)
            (Path(td) / "key.txt").write_text(root.hex() + "\n")
            pb.decrypt_whatsapp(store, Path(td) / "key.txt")
            self.assertEqual((store.root / "exports" / "whatsapp" / "msgstore.db").read_bytes(), plain)
            store.db.close()


if __name__ == "__main__":
    unittest.main()
