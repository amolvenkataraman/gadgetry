"""UAD-ng community list import: parse, convert, filter, write. Synthetic fixture only; no network."""
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))                  # harness (also puts tools/ on sys.path for `import gadgetry`)
from harness import SCRATCH, FakeAdb           # noqa: E402

from gadgetry.android import debloat, uadimport        # noqa: E402
from gadgetry.android.adbx import Device               # noqa: E402
from gadgetry.common import BadInput, Ctx      # noqa: E402

FIXTURE = HERE / "fixtures" / "uad_lists_sample.json"
DATA = json.loads(FIXTURE.read_text())


def tmpdir() -> Path:
    Path(SCRATCH).mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix="pk-uad-", dir=SCRATCH))


def rows(prof):
    return {r["package"]: r for r in prof["packages"]}


class ParseTest(unittest.TestCase):
    def test_parse(self):
        es = {e["package"]: e for e in uadimport.parse(DATA)}
        self.assertNotIn("not a package!", es)
        self.assertEqual(len(es), 10)
        self.assertEqual(es["com.samsung.android.game.gos"]["needed_by"], ["com.samsung.android.game.gamehome"])
        self.assertEqual(es["com.example.brandx.weather"]["labels"], ["Xiaomi"])

    def test_bad_shapes(self):
        for bad in ([], {}, "x", {"com.a.b": "Oem"}, {"com.a.b": {"list": "Oem"}},
                    {"com.a.b": {"list": "Oem", "removal": "Expert", "neededBy": "com.c.d"}}):
            with self.assertRaises(BadInput):
                uadimport.parse(bad)


class ConvertTest(unittest.TestCase):
    def test_groups_and_mapping(self):
        profs = uadimport.to_profiles(DATA, source="test")
        self.assertEqual(sorted(profs), ["uad-carrier", "uad-google", "uad-misc", "uad-oem-samsung",
                                         "uad-oem-xiaomi", "uad-pending"])   # aosp: only a protected row
        sam = profs["uad-oem-samsung"]
        r = rows(sam)
        self.assertEqual(r["com.samsung.android.bixby.agent"]["risk"], "caution")
        self.assertEqual(r["com.samsung.android.game.gos"]["risk"], "risky")
        self.assertTrue(all(x["action"] == "disable" for p in profs.values() for x in p["packages"]))
        self.assertIn("needed by: com.samsung.android.game.gamehome", r["com.samsung.android.game.gos"]["note"])
        self.assertTrue(r["com.samsung.android.bixby.agent"]["note"].startswith("UAD Recommended: Made-up test entry: voice assistant. Safe"))
        self.assertNotIn("com.samsung.android.messaging", r)                       # Unsafe: never a row
        self.assertEqual([x["package"] for x in sam["excluded"]], ["com.samsung.android.messaging"])
        self.assertIn("Unsafe", sam["excluded"][0]["reason"])
        self.assertIn("depends on: com.example.brandx.location",
                      rows(profs["uad-oem-xiaomi"])["com.example.brandx.weather"]["note"])
        self.assertEqual(rows(profs["uad-oem-xiaomi"])["com.example.brandx.weather"]["risk"], "risky")
        self.assertEqual(sam["preselect"], [])
        self.assertEqual(sam["import"]["licence"], "GPL-3.0 (UAD-ng)")
        self.assertEqual(sam["import"]["source"], "test")
        self.assertEqual(profs["uad-google"]["vendor"], "google")

    def test_protected_always_dropped(self):
        profs = uadimport.to_profiles(DATA)
        allrows = {r["package"] for p in profs.values() for r in p["packages"]}
        self.assertNotIn("com.android.systemui", allrows)
        self.assertNotIn("com.google.android.gms", allrows)
        self.assertIn("com.example.google.extra", allrows)
        self.assertIn("protected", profs["uad-google"]["excluded"][0]["reason"])

    def test_installed_and_oem_filters(self):
        inst = {"com.samsung.android.bixby.agent", "com.samsung.android.messaging", "com.microsoft.skydrive",
                "com.android.systemui"}
        profs = uadimport.to_profiles(DATA, installed=inst)
        self.assertEqual(sorted(profs), ["uad-misc", "uad-oem-samsung"])
        self.assertEqual(list(rows(profs["uad-oem-samsung"])), ["com.samsung.android.bixby.agent"])
        profs = uadimport.to_profiles(DATA, oem="Samsung")
        self.assertNotIn("uad-oem-xiaomi", profs)
        self.assertIn("uad-oem-samsung", profs)
        self.assertIn("uad-misc", profs)                                         # non-OEM lists stay


class ImportTest(unittest.TestCase):
    def test_import_file(self):
        d = tmpdir()
        res = uadimport.import_file(FIXTURE, d)
        self.assertEqual(res["licence"], "GPL-3.0 (UAD-ng)")
        self.assertEqual({p["id"] for p in res["profiles"]}, {f.stem for f in d.glob("*.json")})
        saved = json.loads((d / "uad-oem-samsung.json").read_text())
        self.assertEqual(saved["import"]["source"], str(FIXTURE.resolve()))
        self.assertTrue(saved["import"]["date"])
        norm = debloat.normalise(saved, str(d / "uad-oem-samsung.json"))
        self.assertEqual(norm["preselect"], [])
        self.assertEqual({r["risk"] for r in norm["packages"]}, {"caution", "risky"})

    def test_rejects_garbage_and_oversize(self):
        d = tmpdir()
        (d / "junk.json").write_text("this is not json")
        (d / "list.json").write_text("[1, 2, 3]")
        (d / "notuad.json").write_text('{"id": "samsung", "packages": []}')
        big = d / "big.json"
        with big.open("wb") as f:
            f.truncate(uadimport.MAX_BYTES + 1)                                  # sparse: no real 10 MB write
        for name in ("junk.json", "list.json", "notuad.json", "big.json", "missing.json"):
            with self.assertRaises(BadInput, msg=name):
                uadimport.import_file(d / name, d / "out")
        self.assertFalse((d / "out").exists())
        with self.assertRaises(BadInput):
            uadimport.import_file(FIXTURE, d / "out", installed={"com.nothing.here"})

    def test_import_url_no_network(self):
        d = tmpdir()
        for url in ("http://example.com/x.json", "file:///etc/passwd", "ftp://x/y"):
            with self.assertRaises(BadInput):
                uadimport.import_url(url, d)

        class Resp(io.BytesIO):
            def __init__(self, body, url=uadimport.DEFAULT_URL, length=None):
                super().__init__(body)
                self.headers = {"Content-Length": str(length if length is not None else len(body))}
                self._url = url

            def geturl(self):
                return self._url

        with mock.patch("urllib.request.urlopen", return_value=Resp(FIXTURE.read_bytes())) as m:
            res = uadimport.import_url(dest_dir=d, timeout=5)
            self.assertEqual(m.call_args.kwargs["timeout"], 5)
        self.assertEqual(res["source"], uadimport.DEFAULT_URL)
        self.assertTrue((d / "uad-oem-samsung.json").exists())
        for resp in (Resp(b"x", length=uadimport.MAX_BYTES + 1), Resp(b"<html>nope</html>"),
                     Resp(FIXTURE.read_bytes(), url="http://evil.example/x")):
            with mock.patch("urllib.request.urlopen", return_value=resp), self.assertRaises(BadInput):
                uadimport.import_url(dest_dir=d / "never")
        with mock.patch("urllib.request.urlopen", side_effect=OSError("offline")), self.assertRaises(BadInput):
            uadimport.import_url(dest_dir=d / "never")
        self.assertFalse((d / "never").exists())

    def test_default_dir_and_preview_selects_nothing(self):
        with FakeAdb() as fa:
            uadimport.import_file(FIXTURE)                                       # -> $GADGETRY_HOME/profiles
            prof = debloat.get_profile("uad-oem-samsung")
            self.assertFalse(prof["builtin"])
            pv = debloat.preview(Device("R5CT00FAKE", Ctx(log=lambda m: None)), prof, include_risky=True)
            r = {x["package"]: x for x in pv["rows"]}
            self.assertTrue(r["com.samsung.android.bixby.agent"]["actionable"])
            self.assertFalse(any(x["selected"] for x in pv["rows"]))             # nothing pre-ticked
            self.assertEqual(fa.mutating(), [])


if __name__ == "__main__":
    unittest.main()
