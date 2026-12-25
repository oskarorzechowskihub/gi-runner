"""Przerwanie na COMMIT w SQLite bez zmiany schematu."""
from pathlib import Path
import sqlite3
import tempfile
import unittest

from gi_sources.store import SourceStore

STAMP = "2026-12-20T10:04:00Z"


class Commit(unittest.TestCase):
    def test_rejected_commit_releases_writer(self):
        def reject_commit(action, name, *_):
            if action == sqlite3.SQLITE_TRANSACTION and name == "COMMIT":
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "db"
            with SourceStore(path, data_nature="TEST_FIXTURE") as a, SourceStore(path) as b:
                a.set_checkpoint("x", "cursor", 1, STAMP)
                a.db.set_authorizer(reject_commit)
                try:
                    with self.assertRaises(sqlite3.DatabaseError) as refused:
                        a.set_checkpoint("x", "cursor", 2, STAMP)
                    self.assertEqual(refused.exception.sqlite_errorcode, sqlite3.SQLITE_AUTH)
                finally:
                    a.db.set_authorizer(None)
                self.assertFalse(a.db.in_transaction, "po odmowie COMMIT pozostała blokada zapisu")
                self.assertEqual([db.checkpoint("x", "cursor") for db in (a, b)], [1, 1])
                b.db.execute("PRAGMA busy_timeout=0")
                b.ensure_source("x", 900)
                a.set_checkpoint("x", "cursor", 2, STAMP)
            with SourceStore(path, readonly=True) as check:
                self.assertEqual(check.checkpoint("x", "cursor"), 2)
                self.assertEqual(len(check.source_states()), 1)
                self.assertTrue(check.integrity())
