"""SQLITE_FULL na prywatnej bazie, bez zapełniania dysku."""
from pathlib import Path
import sqlite3
import tempfile
import unittest

from gi_sources.store import SourceStore

STAMP = "2026-12-20T10:04:00Z"


class Full(unittest.TestCase):
    def test_full_preserves_error_and_atomicity(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "db"
            with SourceStore(path, data_nature="TEST_FIXTURE") as store:
                store.set_checkpoint("x", "cursor", 1, STAMP)
                pages = store.db.execute("PRAGMA page_count").fetchone()[0]
                store.db.execute(f"PRAGMA max_page_count={pages}")
                with self.assertRaises(sqlite3.OperationalError) as failure:
                    with store.unit():
                        store.set_checkpoint("x", "cursor", 2, STAMP)
                        store.set_checkpoint("x", "data", "X" * 524288, STAMP)
                self.assertEqual(failure.exception.sqlite_errorcode, sqlite3.SQLITE_FULL, str(failure.exception))
                self.assertFalse(store.db.in_transaction)
                self.assertEqual(store.checkpoint("x", "cursor"), 1)
                self.assertIsNone(store.checkpoint("x", "data"))
                store.db.execute(f"PRAGMA max_page_count={pages + 256}")
                with store.unit():
                    store.set_checkpoint("x", "cursor", 2, STAMP)
                    store.set_checkpoint("x", "data", "X" * 524288, STAMP)
            with SourceStore(path, readonly=True) as check:
                self.assertEqual(check.checkpoint("x", "cursor"), 2)
                self.assertEqual(check.checkpoint("x", "data"), "X" * 524288)
                self.assertEqual(check.db.execute("SELECT count(*) FROM checkpoints").fetchone()[0], 2)
                self.assertTrue(check.integrity())
