"""IND-010. Test a private, file-only exchange. No Drive, KV or publisher."""
from hashlib import sha256
from pathlib import Path
import json
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

from gi_projection_input import input_name, pack_input
from gi_local_projection_input import preserve, recover


class LocalInputTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.vault = self.root / "private"
        self.src, self.identity = self.make_source(81)

    def make_source(self, generation):
        source = self.root / str(generation)
        (source / "countries").mkdir(parents=True)
        for key in ("index.json", "countries/PL.json", "countries/ES.json"):
            (source / key).write_bytes((json.dumps({"generation": generation, "file": key}) + "\n").encode())
        return source, {"generation": str(generation), "manifest_sha256": sha256(pack_input(source)).hexdigest()}

    def test_round_trip_then_rollback_in_separate_directories(self):
        newer, newer_id = self.make_source(82)
        with patch("socket.socket.connect", side_effect=AssertionError("offline test")):
            for src, ident in ((self.src, self.identity), (newer, newer_id)):
                self.assertEqual(preserve(src, self.vault, ident), "STORED")
                self.assertEqual(preserve(src, self.vault, ident), "IDENTICAL")
            for n, (src, ident) in enumerate(((self.src, self.identity), (newer, newer_id), (self.src, self.identity))):
                target = self.root / ("recovered-" + str(n))
                self.assertEqual(recover(self.vault, target, ident), "RESTORED_LOCAL")
                self.assertEqual(pack_input(target), pack_input(src))
        self.assertEqual(len(list(self.vault.iterdir())), 2)

    def test_mismatch_and_wrong_generation_are_not_stored(self):
        for bad in (dict(self.identity, generation="82"), dict(self.identity, manifest_sha256="a" * 64)):
            with self.assertRaises(ValueError):
                preserve(self.src, self.vault, bad)
            self.assertFalse((self.vault / input_name(bad)).exists())

    def test_different_content_is_not_replaced_or_recovered(self):
        preserve(self.src, self.vault, self.identity)
        file = self.vault / input_name(self.identity)
        file.write_bytes(b"partial")
        with self.assertRaises(ValueError):
            preserve(self.src, self.vault, self.identity)
        self.assertEqual(file.read_bytes(), b"partial")
        with self.assertRaises(ValueError):
            recover(self.vault, self.root / "output", self.identity)
        self.assertFalse((self.root / "output").exists())

    def test_occupied_target_is_not_overwritten(self):
        preserve(self.src, self.vault, self.identity)
        with self.assertRaises(FileExistsError):
            recover(self.vault, self.src, self.identity)
        self.assertEqual(sha256(pack_input(self.src)).hexdigest(), self.identity["manifest_sha256"])

    def test_interrupted_restore_does_not_publish_partial_folder(self):
        preserve(self.src, self.vault, self.identity)
        target = self.root / "interrupted"
        with patch("gi_local_projection_input.restore_input", side_effect=OSError("test I/O")):
            with self.assertRaises(OSError):
                recover(self.vault, target, self.identity)
        self.assertFalse(target.exists())
        self.assertEqual(recover(self.vault, target, self.identity), "RESTORED_LOCAL")
