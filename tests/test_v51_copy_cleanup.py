"""IND-009. Obok katalogów roboczych są prywatne pliki użytkownika."""
import errno
from pathlib import Path
import shutil
import sys
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_claude_v51_kopie_lokalne_20261222 import Store
from runner.local_copies import CopyError, FILES, restore


class Cleanup(Store):
    def marker(self, directory):
        directory.mkdir()
        note = directory / "notatka.txt"
        note.write_bytes(b"synthetic")
        return note

    def test_failed_restore_preserves_neighbour(self):
        note = self.marker(self.base / ".nowe-szkic.czesc")
        with self.assertRaisesRegex(CopyError, "NONE_USABLE"):
            restore(self.folder, self.base / "nowe")
        self.assertTrue(note.exists())
        self.assertEqual(note.read_bytes(), b"synthetic")

    def test_restore_preserves_unknown_files_and_resumes(self):
        self.make()
        note = self.marker(self.base / ".nowe-0123456789abcdef.czesc")
        target = self.base / "nowe"
        result = restore(self.folder, target)
        self.assertEqual(result["restore"], "RESTORED")
        self.assertTrue(note.exists())
        self.assertEqual(note.read_bytes(), b"synthetic")
        self.assertEqual(result["not_removed"], [note.parent.name])
        self.assertEqual(self.slot(target)["status"], "SUCCESS")

    def test_backup_does_not_remove_unrelated_directory(self):
        note = self.marker(self.folder / ".gi-szkic.czesc")
        self.assertEqual(self.make()["copy"], "SAVED")
        self.assertTrue(note.exists())
        self.assertEqual(note.read_bytes(), b"synthetic")

    def test_restore_cleans_partial_database_only(self):
        self.make()
        partial = self.base / ".nowe-fedcba9876543210.czesc"
        partial.mkdir()
        (partial / FILES[0]).write_bytes(b"partial")
        restore(self.folder, self.base / "nowe")
        self.assertFalse(partial.exists())

    def test_leftovers_of_a_killed_process_are_removed_with_sqlite_files(self):
        """Proces zabity w trakcie zapisu zostawia obok bazy plik SQLite. Bez tego prywatna kopia bazy zostawałaby na dysku na stałe."""
        for end in ("-journal", "-wal", "-shm"):
            for name in FILES:
                with self.subTest(file=name + end):
                    unfinished = self.folder / ".gi-0123456789abcdef.czesc", self.base / ".nowe-0123456789abcdef.czesc"
                    for work in unfinished:
                        work.mkdir()
                        for file in (FILES[0], name + end):
                            (work / file).write_bytes(b"partial")
                    self.slot()
                    made = self.make(hours=0)
                    self.assertEqual((made["copy"], made.get("not_removed")), ("SAVED", None))
                    self.assertNotIn("not_removed", restore(self.folder, self.base / "nowe"))
                    self.assertEqual([work for work in unfinished if work.exists()], [])
                    shutil.rmtree(self.base / "nowe")

    def test_directory_io_failure_stops_before_cleanup(self):
        with patch("runner.local_copies.copies", side_effect=OSError(errno.EIO, "synthetic")), \
                self.assertRaisesRegex(CopyError, "^LOCAL_COPY_FOLDER_UNREADABLE$"):
            self.make()
        self.assertFalse(list(self.folder.iterdir()))
