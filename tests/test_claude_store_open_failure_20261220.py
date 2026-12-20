"""Self-check: a SourceStore whose opening fails closes its SQLite connection before the error leaves the constructor.

The read API opens a SourceStore for every request (api.Api.get). While the store is not ready (schema of another
version, data nature refused, a damaged file) the constructor raised StoreError after sqlite3.connect, and the open
connection with its file handle stayed alive until a garbage-collection pass (ResourceWarning: unclosed database,
found 20 XII 2026 in the GI app product suite). On Windows such a handle also blocks replacing the store file.
The other connection owners (store.Store, ActivationRegistry in the GI app) already close on a failed open.
Same test as in global-intelligence (gi_sources is shared code).
"""
from __future__ import annotations

import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from gi_sources import store as store_module
from gi_sources.store import SourceStore, StoreError


class StoreOpenFailureClosesConnection(unittest.TestCase):
    def setUp(self) -> None:
        self.folder = Path(tempfile.mkdtemp(prefix="gi-store-open-"))
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.opened: list[sqlite3.Connection] = []
        real = sqlite3.connect

        def connect(*args, **kwargs):
            connection = real(*args, **kwargs)
            self.opened.append(connection)
            return connection
        patcher = mock.patch.object(store_module.sqlite3, "connect", connect)
        patcher.start()
        self.addCleanup(patcher.stop)

    def foreign_version(self) -> Path:
        path = self.folder / "other.sqlite3"
        with sqlite3.connect(path) as db:
            db.execute("PRAGMA user_version=999")
        db.close()
        return path

    def assert_all_closed(self) -> None:
        self.assertTrue(self.opened)
        for connection in self.opened:
            with self.assertRaises(sqlite3.ProgrammingError):     # "Cannot operate on a closed database."
                connection.total_changes  # noqa: B018 - the attribute read is the check

    def test_readonly_store_of_another_schema_version(self) -> None:
        with self.assertRaises(StoreError) as caught:
            SourceStore(self.foreign_version(), readonly=True)
        self.assertEqual(caught.exception.code, "STORE_SCHEMA_UNSUPPORTED")
        self.assert_all_closed()

    def test_writable_store_of_another_schema_version(self) -> None:
        with self.assertRaises(StoreError) as caught:
            SourceStore(self.foreign_version())
        self.assertEqual(caught.exception.code, "STORE_SCHEMA_UNSUPPORTED")
        self.assert_all_closed()

    def test_refused_data_nature(self) -> None:
        with self.assertRaises(StoreError) as caught:
            SourceStore(self.folder / "new.sqlite3", data_nature="GUESSED")
        self.assertEqual(caught.exception.code, "DATA_NATURE_INVALID")
        self.assert_all_closed()

    def test_damaged_file(self) -> None:
        path = self.folder / "damaged.sqlite3"
        path.write_bytes(b"not a database" * 100)
        with self.assertRaises(sqlite3.DatabaseError):
            SourceStore(path, readonly=True)
        self.assert_all_closed()

    def test_successful_open_stays_usable(self) -> None:
        with SourceStore(self.folder / "fresh.sqlite3", data_nature="TEST_FIXTURE") as store:
            self.assertEqual(store.db.execute("SELECT 1").fetchone()[0], 1)
        self.assert_all_closed()


if __name__ == "__main__":
    unittest.main()
