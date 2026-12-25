"""Po automatycznym rollbacku zagnieżdżony zapis nie może przejść w autocommit."""
from pathlib import Path
import sqlite3
import tempfile
import unittest

from gi_sources.store import SourceStore


class Nested(unittest.TestCase):
    def test_no_autocommit_after_caught_full(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "db"
            with SourceStore(path, data_nature="TEST_FIXTURE") as store:
                pages = store.db.execute("PRAGMA page_count").fetchone()[0]
                store.db.execute(f"PRAGMA max_page_count={pages}")
                with self.assertRaises(sqlite3.OperationalError):
                    with store.unit():
                        store.ensure_source("first", 900)
                        with self.assertRaises(sqlite3.OperationalError) as failure:
                            store.set_checkpoint("x", "data", "X" * 524288, "2026-12-20T10:04:00Z")
                        self.assertEqual(failure.exception.sqlite_errorcode, sqlite3.SQLITE_FULL)
                        store.ensure_source("second", 900)
                self.assertFalse(store.db.in_transaction)
                with SourceStore(path, readonly=True) as other:
                    self.assertEqual([s["source_id"] for s in other.source_states()], [])
                with store.unit():
                    for name in ("first", "second"):
                        store.ensure_source(name, 900)
            with SourceStore(path, readonly=True) as check:
                self.assertEqual(sorted(s["source_id"] for s in check.source_states()), ["first", "second"])
                self.assertTrue(check.integrity())
