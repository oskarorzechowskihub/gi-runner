"""IND-009. O kolejności kopii decyduje kwadrans zapisany w nazwie."""
import json
from test_claude_v51_kopie_lokalne_20261222 import Store
from runner.local_copies import MANIFEST, restore, verdict


class CopyDate(Store):
    def test_old_copy_with_future_name_does_not_replace_newer_data(self):
        old = self.folder / self.make()["name"]
        self.slot()
        newer = self.make()["name"]
        future = old.rename(self.folder / "gi-20991220T1004Z")
        result = restore(self.folder, self.base / "target")
        self.assertEqual((result["name"], result["damaged"]), (newer, [future.name]))
        self.slot()
        self.assertEqual(self.make()["copy"], "SAVED")
        future.rename(old)                                       # przywrócona nazwa: kopia nic nie straciła
        self.assertEqual(verdict(old), "OK")

    def test_invalid_calendar_does_not_block_next_backup(self):
        old = self.folder / self.make()["name"]
        old.rename(self.folder / "gi-20261320T1004Z")
        self.slot()
        self.assertEqual(self.make()["copy"], "SAVED")

    def test_manifest_slot_different_from_name(self):
        copy = self.folder / self.make()["name"]
        path = copy / MANIFEST
        manifest = json.loads(path.read_bytes())
        manifest["slot"] += 900
        path.write_text(json.dumps(manifest), encoding="utf-8")
        self.assertEqual(verdict(copy), "DAMAGED")
