"""Awaria po zatwierdzeniu wskaźnika przy cofniętym zegarze."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from gi_sources import portal_export as pe
from test_v51_r18_czytelnik_eksportu_20261224 import A, B, NOW, tags


class ClockRollback(unittest.TestCase):
    def test_newer_wall_time_cannot_restore_older_generation(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            pe.write_export(B(), out, snapshot=True)
            with patch.object(pe, "_replace", side_effect=OSError("interrupted")):
                with self.assertRaises(OSError):
                    pe.write_export(A(), out, snapshot=True)
            current = pe.read_export(out, now=NOW, attempts=1)
            self.assertEqual((current["state"], current["generation"], tags(current)), ("OK", 2, {"A"}))
            guarded = pe.read_export(out, now=NOW, last_generated_at=B()["generated_at"])
            self.assertEqual(guarded["state"], "STARSZY")
            self.assertNotIn("countries", guarded)
            (out / "generations/2/index.json").write_bytes(b"{")
            self.assertEqual(pe.read_export(out, now=NOW, attempts=1)["state"], "NIEPELNY")
            pe.write_export(A(), out, snapshot=True)
            self.assertEqual(pe.read_export(out, now=NOW)["generation"], 3)
