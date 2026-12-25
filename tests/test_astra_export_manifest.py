"""Odtworzenie z katalogu głównego po utracie pliku generacji."""
import tempfile
import unittest
from pathlib import Path

from gi_sources import portal_export as pe
from test_v51_r18_czytelnik_eksportu_20261224 import A, NOW, tags


class ManifestRecovery(unittest.TestCase):
    def test_fallback_requires_matching_bytes_for_same_generation(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            pe.write_export(A(), out, snapshot=True)
            (out / "generations/1/index.json").write_bytes(b"{")

            def read():
                return pe.read_export(out, now=NOW, attempts=1)

            self.assertEqual((read()["mode"], tags(read())), ("legacy", {"A"}))
            for name, before, after in (("countries/PL.json", b"PL-A", b"PL-X"),
                                        ("index.json", b'"sources":{}', b'"sources":[]')):
                with self.subTest(name=name):
                    path = out / name
                    original = path.read_bytes()
                    self.assertIn(before, original)
                    path.write_bytes(original.replace(before, after))
                    result = read()
                    path.write_bytes(original)
                    self.assertEqual(result["state"], "NIEPELNY")
                    self.assertNotIn("countries", result)
            self.assertEqual(read()["state"], "OK")
