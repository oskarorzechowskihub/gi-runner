"""R52-GI-112 i R52-GI-93. Oczekiwanie zapisane przed poprawką, dane fikcyjne, bez sieci:

- `status` w folderze bez bazy odmawia jak `brief` i `audit-export` (STORE_MISSING, kod 1) i niczego nie zakłada; z bazą działa jak dotąd,
  a pierwszą bazę nadal zakłada `run`;
- przebieg przywrócony z archiwum retencji nie staje się ostatnim: przyczyna przerwy w stanie kanału i przebieg, który ustawił następny termin,
  są te same co przed przywróceniem. Dawne przebiegi wracają w kolejności swoich dat, przed wszystkimi, które są w bazie.
"""
from __future__ import annotations

import contextlib
import io
import json
import shutil
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from gi_sources import __main__ as cli
from gi_sources.audit_export import module_status
from gi_sources.store import SourceStore
from runner import retention

NOW = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)
SOURCE = "fixture-source"
ADAPTER = SimpleNamespace(source_id=SOURCE, parser_version="1")


class Folder(unittest.TestCase):
    def setUp(self) -> None:
        self.folder = Path(tempfile.mkdtemp(prefix="gi-r86-"))
        self.addCleanup(shutil.rmtree, self.folder, True)


class StatusWithoutAStore(Folder):
    def command(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("sys.argv", ["gi_sources", *argv]), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli._command()
        return code, out.getvalue(), err.getvalue()

    def test_a_missing_store_is_named_and_nothing_is_created(self) -> None:
        for name, make in (("literowka", False), ("pusty", True)):
            with self.subTest(name):
                where = self.folder / name
                if make:
                    where.mkdir()
                code, out, err = self.command("--data-dir", str(where), "status")
                self.assertEqual((code, out, json.loads(err)), (1, "", {"error": "STORE_MISSING"}))
                self.assertEqual((where.exists(), list(self.folder.rglob("*.sqlite3*"))), (make, []))

    def test_an_existing_store_is_shown_as_before(self) -> None:
        SourceStore(self.folder / "gi_sources.sqlite3").close()
        code, out, err = self.command("--data-dir", str(self.folder), "status")
        shown = json.loads(out)
        self.assertEqual((code, err, shown["counts"]["runs"]), (0, "", 0))
        self.assertIn("nbp-exchange-rates", {item["source_id"] for item in shown["sources"]})

    def test_the_first_run_still_creates_the_store(self) -> None:
        with mock.patch.object(cli.Scheduler, "run_due", return_value=[]):
            code, out, _ = self.command("--data-dir", str(self.folder / "nowy"), "run", "--due")
        self.assertEqual((code, json.loads(out)), (0, []))
        self.assertTrue((self.folder / "nowy" / "gi_sources.sqlite3").is_file())


class RestoredRunsStayInThePast(Folder):
    def setUp(self) -> None:
        super().setUp()
        self.db, self.objects = self.folder / "gi.sqlite3", {}
        with contextlib.closing(SourceStore(self.db, data_nature="TEST_FIXTURE")) as store:
            store.ensure_source(SOURCE, 3600)
            # w archiwum kolejność jest według run_id, więc nazwy celowo nie idą za datami
            self.failed(store, "c-first", "2026-01-01T10:00:00Z", "TIME_BUDGET_EXHAUSTED")
            self.failed(store, "a-second", "2026-01-02T10:00:00Z", "NETWORK_ERROR")
            self.failed(store, "b-third", "2026-01-03T10:00:00Z", "NETWORK_ERROR")
            self.failed(store, "latest", "2026-12-21T11:00:00Z", "NETWORK_ERROR")

    @staticmethod
    def failed(store: SourceStore, run_id: str, at: str, code: str) -> None:
        store.start_run(run_id=run_id, source_id=SOURCE, trigger="manual", correlation_id=run_id, now=at, app_version="t", parser_version="1")
        store.finish_run(run_id, now=at, status="FAILED_SOURCE_UNAVAILABLE", duration_ms=1, counters={}, error_code=code, error_detail=None,
                         notes={})
        store.update_state_after_run(SOURCE, status="FAILED_SOURCE_UNAVAILABLE", now=at, success=False, changed=False, next_due_at=at,
                                     backoff_until=None)

    def seen(self) -> tuple:
        with contextlib.closing(SourceStore(self.db, readonly=True)) as store:
            state, origin = module_status(store, ADAPTER, "UNAVAILABLE"), store.schedule_set_by(SOURCE)
        return state["blocker"], state["next_action"], origin["finished_at"]

    def order(self) -> list[str]:
        with contextlib.closing(sqlite3.connect(self.db)) as con:
            return [row[0] for row in con.execute("SELECT run_id FROM runs ORDER BY rowid")]

    def retain(self) -> bytes:
        summary = retention.apply(self.db, NOW, put=self.objects.__setitem__, get=self.objects.get, generation=7, sleep=lambda _s: None)
        self.assertEqual((summary["status"], summary["rows"]["runs"]), ("ARCHIVED", 3))
        return next(iter(self.objects.values()))

    def test_the_cause_and_the_schedule_come_from_the_latest_run(self) -> None:
        before = self.seen()
        self.assertEqual(before[0], "PROVIDER_UNAVAILABLE")
        blob = self.retain()
        self.assertEqual((self.order(), self.seen()), (["latest"], before))
        report = retention.restore(self.db, blob)
        self.assertEqual((report["status"], report["inserted"], report["conflict"]), ("RESTORED", report["rows"], 0))
        self.assertEqual(self.seen(), before)
        self.assertEqual(self.order(), ["c-first", "a-second", "b-third", "latest"])

    def test_a_second_restore_changes_nothing(self) -> None:
        blob = self.retain()
        retention.restore(self.db, blob)
        order = self.order()
        report = retention.restore(self.db, blob)
        self.assertEqual((report["inserted"], report["identical"], self.order()), (0, report["rows"], order))

    def test_new_runs_are_still_written_after_the_latest(self) -> None:
        retention.restore(self.db, self.retain())
        with contextlib.closing(SourceStore(self.db)) as store:
            self.failed(store, "after", "2026-12-21T11:30:00Z", "NETWORK_ERROR")
        self.assertEqual(self.order()[-2:], ["latest", "after"])

    def test_the_old_runs_go_before_every_run_in_the_store(self) -> None:
        blob = self.retain()
        with contextlib.closing(SourceStore(self.db)) as store:
            self.failed(store, "after", "2026-12-21T11:30:00Z", "NETWORK_ERROR")
        self.assertEqual(retention.restore(self.db, blob)["status"], "RESTORED")
        self.assertEqual(self.order(), ["c-first", "a-second", "b-third", "latest", "after"])

    def test_a_store_that_lost_every_run_takes_them_in_order(self) -> None:
        blob = self.retain()
        with contextlib.closing(sqlite3.connect(self.db)) as con:
            con.execute("DELETE FROM runs")
            con.commit()
        retention.restore(self.db, blob)
        self.assertEqual(self.order(), ["c-first", "a-second", "b-third"])

    def test_a_file_without_the_runs_table_is_refused_by_name(self) -> None:
        blob, empty = self.retain(), self.folder / "pusty.sqlite3"
        empty.write_bytes(b"")
        with self.assertRaises(retention.RestoreFailed):
            retention.restore(empty, blob)
        self.assertEqual(empty.read_bytes(), b"")

    def test_two_archives_restored_from_the_newest_keep_the_order(self) -> None:
        older = self.retain()
        with contextlib.closing(SourceStore(self.db)) as store:
            self.failed(store, "d-fourth", "2026-01-04T10:00:00Z", "NETWORK_ERROR")
            self.failed(store, "after", "2026-12-21T11:30:00Z", "NETWORK_ERROR")
        self.objects.clear()
        summary = retention.apply(self.db, NOW, put=self.objects.__setitem__, get=self.objects.get, generation=8, sleep=lambda _s: None)
        self.assertEqual(summary["rows"]["runs"], 1)
        for blob in (next(iter(self.objects.values())), older):
            retention.restore(self.db, blob)
        self.assertEqual(self.order(), ["c-first", "a-second", "b-third", "d-fourth", "latest", "after"])


if __name__ == "__main__":
    unittest.main()
