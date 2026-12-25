"""IND-009. Pliki kopii mają należeć do katalogu kopii."""
import sys
import unittest
from test_claude_v51_kopie_lokalne_20261222 import Store
from runner.local_copies import FILES, MANIFEST, CopyError, restore, verdict


class Members(Store):
    def test_nested_json_does_not_block_recovery(self):
        first = self.make()["name"]
        self.slot()
        last = self.make()["name"]
        (self.folder / last / MANIFEST).write_bytes(b"[" * 100000 + b"]" * 100000)
        result = restore(self.folder, self.base / "new")
        self.assertEqual((result["name"], result["damaged"]), (first, [last]))

    @unittest.skipUnless(sys.platform == "linux", "symlinks without elevated privileges")
    def test_link_outside_is_not_a_backup_member(self):
        for name in (MANIFEST, *FILES):
            with self.subTest(name=name):
                self.slot()
                copy = self.folder / self.make()["name"]
                outside = self.base / name
                member = copy / name
                member.rename(outside)
                member.symlink_to(outside)
                self.assertEqual(verdict(copy), "DAMAGED")
                with self.assertRaisesRegex(CopyError, "NONE_USABLE"):
                    restore(self.folder, self.base / "new")
                self.assertFalse((self.base / "new").exists())
                self.assertTrue(outside.is_file())
