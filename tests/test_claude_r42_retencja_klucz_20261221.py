"""GI-I32: identyfikator zarchiwizowanego potwierdzenia pobrania nie może zostać przydzielony ponownie.

Oczekiwanie (zapisane przed poprawką; prawdziwy SQLite, SourceStore, retention.apply/restore; dane fikcyjne):
- stary pełny przebieg 1 I 2026 z jednym pobraniem (fetch_id 1), nowszy pełny przebieg 1 II bez pobrań;
- retencja 21 XII archiwizuje przebieg i pobranie (ARCHIVED, fetch_receipts 1);
- kolejne pobranie tego źródła dostaje identyfikator większy od każdego kiedykolwiek przydzielonego (2, nie 1);
- przywrócenie dokładnych bajtów archiwum: RESTORED, inserted 2, conflict 0 (dotąd HOLD_RESTORE_CONFLICT na kluczu 1);
  historyczny i bieżący wiersz są jednocześnie czytelne; ponowne przywrócenie jest idempotentne (identical 2);
- to samo po kompakcji (VACUUM INTO) i ponownym otwarciu bazy między retencją a nowym pobraniem;
- prawdziwy konflikt (inna treść pod tym samym kluczem) nadal daje HOLD_RESTORE_CONFLICT.
"""
from __future__ import annotations

import shutil
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from gi_sources.store import SourceStore
from runner import retention

NOW = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)
SOURCE = "fixture-source"


class FetchIdentity(unittest.TestCase):
    def setUp(self) -> None:
        directory = Path(tempfile.mkdtemp(prefix="gi-r42-i32-"))
        self.addCleanup(shutil.rmtree, directory, True)
        self.db = directory / "gi.sqlite3"
        self.objects: dict[str, bytes] = {}
        store = SourceStore(self.db, data_nature="TEST_FIXTURE")
        store.ensure_source(SOURCE, 3600)
        self.one_run(store, "old", "2026-01-01T10:00:00Z", fetch=True)
        self.one_run(store, "newer", "2026-02-01T10:00:00Z", fetch=False)
        store.close()

    @staticmethod
    def one_run(store: SourceStore, run_id: str, at: str, *, fetch: bool) -> None:
        store.start_run(run_id=run_id, source_id=SOURCE, trigger="manual", correlation_id=run_id, now=at, app_version="t",
                        parser_version="1")
        if fetch:
            FetchIdentity.fetch(store, run_id, at)
        store.finish_run(run_id, now=at, status="OK", duration_ms=1, counters={}, error_code=None, error_detail=None, notes={})
        store.update_state_after_run(SOURCE, status="OK", now=at, success=True, changed=True, next_due_at=at, backoff_until=None)

    @staticmethod
    def fetch(store: SourceStore, run_id: str, at: str, sha: str = "a" * 64) -> None:
        store.record_fetch(run_id=run_id, source_id=SOURCE, url="https://example.test/feed", requested_at=at, attempt=1,
                           status=200, outcome="OK", byte_length=1, elapsed_ms=1, response_sha256=sha, etag=None, last_modified=None)

    def retain(self) -> dict:
        return retention.apply(self.db, NOW, put=self.objects.__setitem__, get=self.objects.get, generation=7, sleep=lambda _s: None)

    def receipts(self) -> list[tuple]:
        con = sqlite3.connect(self.db)
        try:
            return con.execute("SELECT fetch_id, run_id FROM fetch_receipts ORDER BY fetch_id").fetchall()
        finally:
            con.close()

    def archive(self) -> bytes:
        (blob,) = self.objects.values()
        return blob

    def new_fetch(self) -> None:
        store = SourceStore(self.db)
        try:
            self.one_run(store, "latest", "2026-12-21T11:00:00Z", fetch=True)
        finally:
            store.close()

    def check_restore(self) -> None:
        self.assertEqual(self.receipts(), [(2, "latest")])
        report = retention.restore(self.db, self.archive())
        self.assertEqual((report["status"], report["inserted"], report["conflict"]), ("RESTORED", 2, 0))
        self.assertEqual(self.receipts(), [(1, "old"), (2, "latest")])
        again = retention.restore(self.db, self.archive())
        self.assertEqual((again["status"], again["identical"], again["conflict"]), ("RESTORED", 2, 0))

    def test_archived_key_is_not_reused(self) -> None:
        summary = self.retain()
        self.assertEqual((summary["status"], summary["rows"]["fetch_receipts"]), ("ARCHIVED", 1))
        self.assertEqual(self.receipts(), [])
        self.new_fetch()
        self.check_restore()

    def test_after_compaction_and_reopen(self) -> None:
        self.retain()
        self.db.write_bytes(retention.compact(self.db))
        self.new_fetch()
        self.check_restore()

    def test_no_receipts_to_archive(self) -> None:
        con = sqlite3.connect(self.db)
        try:
            con.execute("DELETE FROM fetch_receipts")
            con.commit()
        finally:
            con.close()
        summary = self.retain()
        self.assertEqual((summary["status"], summary["rows"]["runs"], summary["rows"]["fetch_receipts"]), ("ARCHIVED", 1, 0))
        self.new_fetch()
        self.assertEqual(self.receipts(), [(1, "latest")])      # nothing was ever archived under 1

    def test_real_conflict_still_holds(self) -> None:
        self.retain()
        con = sqlite3.connect(self.db)
        try:
            con.execute("INSERT INTO fetch_receipts(fetch_id,run_id,source_id,url,requested_at,attempt,status,outcome,byte_length,"
                        "elapsed_ms,response_sha256,etag,last_modified) VALUES(1,'newer',?,'https://example.test/other',"
                        "'2026-02-01T10:00:00Z',1,200,'OK',1,1,NULL,NULL,NULL)", (SOURCE,))
            con.commit()
        finally:
            con.close()
        report = retention.restore(self.db, self.archive())
        self.assertEqual((report["status"], report["conflict"]), ("HOLD_RESTORE_CONFLICT", 1))


if __name__ == "__main__":
    unittest.main()
