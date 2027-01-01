"""Astra R5, łatki 11, 12, 17, 18 i 21: odczyt API z jednego stanu bazy, awaria pliku jako 503, a nie 500, i strony list bez zbędnej pracy."""
from __future__ import annotations

import contextlib
import gc
from http.client import HTTPConnection
import io
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest import mock
import weakref

sys.path[:0] = [str(Path(__file__).resolve().parents[1])]

from gi_sources import api as api_module, audit_export  # noqa: E402
from gi_sources.api import PREFIX, Api  # noqa: E402
from gi_sources.server import make_app  # noqa: E402
from gi_sources.store import Record, SourceStore, is_store_failure  # noqa: E402

NOW = "2026-12-19T10:00:00Z"
LIFECYCLE = PREFIX + "/poland/legislation/lifecycle"


class Reading(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Path(temp.name) / "prywatna.sqlite3"
        SourceStore(self.db, data_nature="TEST_FIXTURE").close()
        self.api = Api(self.db, {})


class FailingStore(Reading):
    """Łatka 11."""

    @contextlib.contextmanager
    def client(self):
        with make_app(0, self.db, {}, auto=False) as app:
            thread = threading.Thread(target=app.serve_forever, args=(0.02,))
            thread.start()

            def get(route):
                client = HTTPConnection(*app.server_address, timeout=10)
                try:
                    client.request("GET", PREFIX + route)
                    response = client.getresponse()
                    return response.status, json.loads(response.read())
                finally:
                    client.close()
            try:
                yield get
            finally:
                app.shutdown()
                thread.join()

    def test_a_damaged_file_is_an_unavailable_store_until_it_is_back(self):
        with self.client() as get:
            original = self.db.read_bytes()
            for broken in (b"uszkodzona baza " * 100, original[:100] + b"\xff" * (len(original) - 100)):
                with self.subTest(length=len(broken)):
                    self.db.write_bytes(broken)
                    status, body = get("/events")
                    self.assertEqual((status, body["error"]), (503, "STORE_ERROR"))
                    self.assertNotIn(self.db.name, json.dumps(body))
                    self.db.write_bytes(original)
                    self.assertEqual(get("/events")[0], 200)
            self.assertEqual(self.db.read_bytes(), original)

    def test_what_counts_as_a_failure_of_the_file(self):
        def error(code):
            fault = sqlite3.OperationalError("x")
            if code is not None:
                fault.sqlite_errorcode = code
            return fault
        for code in (5, 13, 14, 517, 522, 1544):                    # BUSY, FULL, CANTOPEN, BUSY_SNAPSHOT, IOERR_SHORT_READ, READONLY_DIRECTORY
            self.assertTrue(is_store_failure(error(code)), code)
        for code in (1, 19, 787, None):                             # ERROR, CONSTRAINT, CONSTRAINT_FOREIGNKEY, no code
            self.assertFalse(is_store_failure(error(code)), code)

    def test_a_wrong_query_is_still_a_fault_of_the_program(self):
        wrong = {"no column": lambda store: store.db.execute("SELECT nie_ma FROM records"),
                 "parameters": lambda store: store.db.execute("SELECT ?", ())}
        for name, query in wrong.items():
            with self.subTest(name), mock.patch.object(Api, "envelope", lambda _self, store, *_: query(store)):
                with self.assertRaises(sqlite3.DatabaseError):
                    self.api.get(PREFIX + "/events", {})
                said = io.StringIO()
                with self.client() as get, contextlib.redirect_stderr(said):
                    self.assertEqual((get("/events")[0], get("/events")[1]["error"]), (500, "INTERNAL_ERROR"))
                self.assertIn("failureType", said.getvalue())


class OneState(Reading):
    """Łatka 12."""

    def test_a_run_that_ends_during_the_answer_is_either_running_or_finished(self):
        with SourceStore(self.db) as writer:
            writer.ensure_source("test", 900)
            writer.start_run(run_id="r", source_id="test", trigger="schedule", correlation_id="c", now=NOW, app_version="t", parser_version="1")
            finished = audit_export.finished_runs

            def interleave(*args, **kwargs):
                result = finished(*args, **kwargs)
                writer.finish_run("r", now=NOW, status="OK", duration_ms=1, counters={"requests": 0}, error_code=None, error_detail=None, notes={})
                return result

            with mock.patch.object(audit_export, "finished_runs", interleave):
                status, first = self.api.get(PREFIX + "/ecosystem/audit", {})
            self.assertEqual((status, first["data"]["total"], len(first["data"]["running"])), (200, 0, 1))
            second = self.api.get(PREFIX + "/ecosystem/audit", {})[1]["data"]
            self.assertEqual((second["total"], second["running"]), (1, []))
            self.assertEqual(writer.db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0], 0)     # odczyt niczego nie trzyma

    def test_nothing_is_held_after_a_refused_question(self):
        with SourceStore(self.db) as writer:
            for route, query in (("/events", {"limit": "0"}), ("/records/history", {"id": "nie:ma"})):
                self.assertIn(self.api.get(PREFIX + route, query)[0], (400, 404))
                writer.ensure_source(route.strip("/").replace("/", "-"), 900)
                self.assertEqual(writer.db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0], 0)


class ListPages(Reading):
    def test_counting_does_not_keep_every_key(self):
        """Łatka 17: przy liczeniu wszystkich trafień w pamięci zostają tylko klucze żądanej strony."""
        class Key(str):
            pass

        live = weakref.WeakSet()

        def rows(*_):
            for number in range(1000):
                key = Key(str(number))
                live.add(key)
                yield key, "Łódź", "Łódź"
            gc.collect()
            self.assertLessEqual(len(live), 4)      # strona, zmienna pętli i iterator

        store = SimpleNamespace(db=SimpleNamespace(execute=rows), record=str)
        for offset, limit, page in ((201, 2, ["201", "202"]), (0, 2, ["0", "1"]), (999, 5, ["999"]), (1000, 5, [])):
            if limit == 2:
                self.assertEqual(Api._find(store, "test", "", (), "canonical_id", "łódź", ("title", "description"), limit, offset), (1000, page))
        store.db.execute = lambda *_: ((str(n), "Łódź", None) if n % 3 else (str(n), "Kraków", 7) for n in range(1000))
        for offset, limit in ((0, 5), (664, 5), (666, 5), (10, 200)):
            total, page = Api._find(store, "test", "", (), "canonical_id", "łódź", ("title", "description"), limit, offset)
            self.assertEqual((total, page), (666, [str(n) for n in range(1000) if n % 3][offset:offset + limit]))

    def test_only_the_processes_of_the_page_are_expanded(self):
        """Łatka 21: bez filtra etapu rozwijane są tylko widoczne procesy; liczba i zawartość stron się nie zmieniają."""
        with SourceStore(self.db) as store, store.unit():
            for number in range(401):
                key = str(number)
                store.put_record(Record("process:" + key, "sejm_process", "test", key, {"number": key}, "a" * 64, title="test"),
                                 run_id="r", now=NOW, parser_version="1", rights_ref="test")

        def page(offset, limit=3, **query):
            code, body = self.api.get(LIFECYCLE, dict(query, limit=str(limit), offset=str(offset)))
            self.assertEqual((code, body["data"]["total"]), (200, 401))      # V51-RUN-08: bez obcięcia do 400
            return body["data"]["items"]

        with mock.patch.object(api_module, "process_lifecycle", wraps=api_module.process_lifecycle) as expand:
            last = page(400)
            self.assertEqual((len(last), page(401), expand.call_count), (1, [], 1))
        phase = last[0]["current_phase"]
        everything = [item for offset in (0, 200) for item in page(offset, 200, phase=phase)]
        self.assertEqual([item for offset in (0, 200) for item in page(offset, 200)], everything)
        self.assertEqual(page(198, 5), everything[198:203])


class WholeAddress(Reading):
    """Łatka 18: znak nowego wiersza na końcu (`%0A`) jest częścią adresu, a nie jego końcem."""

    def test_a_trailing_newline_is_not_ignored(self):
        for route in ("/records/history", "/poland/government/project", "/economy/observations"):
            with self.subTest(route=route):
                self.assertEqual(self.api.get(PREFIX + route, {"id": "rm:agenda:1"})[0], 404)
                status, body = self.api.get(PREFIX + route, {"id": "rm:agenda:1\n"})
                self.assertEqual((status, body["error"]), (400, "INVALID_ID"))
        self.assertEqual(self.api.get(PREFIX + "/events\n", {})[0], 404)
        self.assertEqual(self.api.get(PREFIX + "/events", {})[0], 200)


if __name__ == "__main__":
    unittest.main()
