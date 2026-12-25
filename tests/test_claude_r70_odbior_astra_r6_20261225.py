"""Odbiór ASTRA R6: warianty, których testy autora nie łapią. Dane syntetyczne, bez sieci."""
import os
from pathlib import Path
import signal
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from gi_sources.store import SourceStore
import test_astra_r6_02 as r6

STAMP = "2026-12-20T10:04:00Z"
c = r6.c


class Copies(r6.Copies):
    def three(self):
        names = []
        for _ in range(3):
            self.slot()
            names.append(self.save()["name"])
        self.slot()
        return names

    def test_interval_counts_from_first_whole_copy(self):
        first, second, third = self.three()
        for name in (second, third):
            (self.folder / name / c.DB_NAME).write_bytes(b"short")
        self.assertEqual(self.save(hours=6), {"copy": "CURRENT", "name": first})

    def test_copy_closed_while_checked_is_not_called_damaged(self):
        third = self.three()[2]
        with patch.object(c, "verdict", side_effect=lambda copy, *_: "NO_ACCESS"), self.assertRaises(c.CopyError) as refused:
            self.save(hours=6)
        self.assertEqual((str(refused.exception), refused.exception.names), ("LOCAL_COPY_NO_ACCESS", [third]))

    def test_unread_schema_keeps_all_copies(self):
        for error in (c.CopyError("LOCAL_COPY_NO_ACCESS"), sqlite3.OperationalError("disk I/O error")):
            with self.subTest(error=str(error)), patch.object(c, "_schema_problem", side_effect=error):
                before = {copy.name for copy in c.copies(self.folder)} | set(self.three())
                self.assertEqual(self.save(keep=2)["copy"], "SAVED")
                self.assertLessEqual(before, {copy.name for copy in c.copies(self.folder)})

    def test_reordered_slots_are_refused(self):
        self.slot()
        new = self.folder / self.save()["name"]
        for sql in ("ALTER TABLE slots RENAME TO old",
                    "CREATE TABLE slots(slot INTEGER PRIMARY KEY, finished_at TEXT, started_at TEXT, status TEXT, missed_slots INTEGER, counts TEXT, error TEXT)",
                    "INSERT INTO slots SELECT slot,finished_at,started_at,status,missed_slots,counts,error FROM old", "DROP TABLE old"):
            r6.changed(new, c.LEDGER, sql)
        with self.assertRaisesRegex(c.CopyError, "^LOCAL_COPY_SCHEMA_UNSUPPORTED$"):
            c.restore(self.folder, self.root / "restored")
        self.assertFalse((self.root / "restored").exists())


class Unit(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "db"
        self.store = SourceStore(self.path, data_nature="TEST_FIXTURE")
        self.addCleanup(self.store.close)

    def test_swallowed_full_is_never_a_success(self):
        self.store.db.execute("PRAGMA max_page_count=%d" % self.store.db.execute("PRAGMA page_count").fetchone()[0])
        with self.assertRaises(sqlite3.OperationalError):
            with self.store.unit():
                self.store.ensure_source("first", 900)
                with self.assertRaises(sqlite3.OperationalError):
                    self.store.set_checkpoint("x", "data", "X" * 524288, STAMP)
        self.assertEqual(self.store.source_states(), [])

    @unittest.skipUnless(hasattr(signal, "setitimer"), "sygnał do własnego procesu w trakcie SQLite: Linux")
    def test_stop_while_waiting_for_the_writer_leaves_no_transaction(self):
        held = threading.Event()

        def writer():
            other = sqlite3.connect(self.path, isolation_level=None)
            other.execute("BEGIN IMMEDIATE")
            held.set()
            time.sleep(0.5)
            other.execute("COMMIT")
            other.close()

        self.addCleanup(signal.signal, signal.SIGINT, signal.signal(signal.SIGINT, signal.default_int_handler))
        thread = threading.Thread(target=writer)
        thread.start()
        held.wait()
        threading.Timer(0.1, os.kill, (os.getpid(), signal.SIGINT)).start()
        with self.assertRaises(KeyboardInterrupt):
            self.store.set_checkpoint("x", "cursor", 1, STAMP)
        thread.join()
        self.assertFalse(self.store.db.in_transaction)
        self.store.set_checkpoint("x", "cursor", 2, STAMP)
        self.assertEqual(self.store.checkpoint("x", "cursor"), 2)


if __name__ == "__main__":
    unittest.main()
