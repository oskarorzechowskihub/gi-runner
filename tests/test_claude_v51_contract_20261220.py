"""Audyt V51 G5d: kontrakty dla odbiorców — GI-063…068.

GI-063/064: gi-portal-current/2 (relacje i przegląd) według jednej specyfikacji producenta i bramki.
GI-065/066/067: sd-audit/1 (rodzaj danych, przebiegi trwające, ponowienia z paragonów).
GI-068: świeżość danych ≠ pełne pokrycie po przebiegu PARTIAL.
Bez sieci: magazyny tymczasowe (TEST_FIXTURE), kontrolowany zegar.
python -m unittest tests.test_claude_v51_contract_20261220 -v"""
from __future__ import annotations

import copy
import json
import shutil
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import jsonschema

from gi_sources import audit_export, portal_contract_v2 as v2
from gi_sources.adapters.sejm import SejmLegislation, SejmProceedings, SejmVotings
from gi_sources.api import PREFIX, Api
from gi_sources import runner
from gi_sources.store import SourceStore

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import gi_editorial_handoff  # noqa: E402

NOW = datetime(2026, 12, 17, 19, 54, tzinfo=timezone.utc)
ITEM = {"case_id": "gi-case:eli:DU/2026/1709", "title": "Rozporządzenie w sprawie …", "topic": "prawo-polska", "geo": ["PL", "PL-18"],
        "facts": ["Opublikowano w Dzienniku Ustaw.", "Wchodzi w życie po 14 dniach."], "links": ["https://isap.sejm.gov.pl/x"],
        "sources": ["Źródło: ISAP / Sejm RP"]}
STAT = {"case_id": "gi-case:stat:eurostat-eu:prc_hicp_manr", "title": "Nowy odczyt: HICP", "topic": "dane-gospodarcze",
        "geo": ["EA20", "EU", "PL"], "facts": [], "links": [], "sources": ["Eurostat"]}
INDEX = {"contract": "gi-portal-current/1", "generated_at": "2026-12-17T19:54:00Z", "generation": 2001,
         "sources": {"sejm-votings": {"freshness": "FRESH", "coverage": "FULL", "last_success_at": "2026-12-17T19:30:00Z"}},
         "overview": [ITEM, STAT]}
RELATION = {"gi_id": "eli:DU/2026/1709", "kind": "REPORTED_IN", "edition_revision": "2026-12-17/r1", "article_id": "a03",
            "article_title": "Tytuł artykułu", "evidence_url": "https://isap.sejm.gov.pl/x", "basis": "weryfikacja tez",
            "format": "Ekspres", "article_key": "art-03"}


class Contract(unittest.TestCase):
    def good(self) -> dict:
        return v2.upgrade(copy.deepcopy(INDEX), relations=[dict(RELATION)], public_revisions={"2026-12-17/r1"})

    def refused(self, doc: dict, reason: str) -> None:
        with self.assertRaises(ValueError) as caught:
            v2.validate_v2(doc)
        self.assertIn(reason, str(caught.exception))


class RelationsFollowOneSpecification(Contract):
    """GI-063: bramka v2 sprawdza nazwę kontraktu relacji i każdy element tą samą funkcją co producent."""

    def test_good_export_round_trips(self) -> None:
        doc = self.good()
        self.assertEqual(doc["relations"]["items"], [RELATION])
        self.assertEqual(v2.validate_v2(json.loads(json.dumps(doc, ensure_ascii=False))), doc)    # odbiorca dostaje to samo

    def test_empty_legal_items_pass(self) -> None:
        doc = v2.upgrade(copy.deepcopy(INDEX))
        self.assertEqual(doc["relations"]["items"], [])
        v2.validate_v2(doc)

    def test_faulty_relations_are_refused(self) -> None:
        doc = self.good()
        cases = {
            "wrong contract": ({**doc["relations"], "contract": "gi-relations/9"}, "relations"),
            "list instead of object": ([], "relations"),
            "empty element": ({**doc["relations"], "items": [{}]}, "relation_item"),
            "wrong kind": ({**doc["relations"], "items": [{**RELATION, "kind": "LIKES"}]}, "relation_item"),
            "unknown direction field": ({**doc["relations"], "items": [{**RELATION, "direction": "BOTH"}]}, "relation_field"),
            "id with newline": ({**doc["relations"], "items": [{**RELATION, "gi_id": "eli:DU/2026/1709\n"}]}, "relation_item"),
            "article id with newline": ({**doc["relations"], "items": [{**RELATION, "article_id": "a03\n"}]}, "relation_item"),
            "numeric id": ({**doc["relations"], "items": [{**RELATION, "gi_id": 1709}]}, "relation_item"),
            "plain http evidence": ({**doc["relations"], "items": [{**RELATION, "evidence_url": "http://isap.sejm.gov.pl/x"}]},
                                    "relation_item"),
            "duplicate": ({**doc["relations"], "items": [RELATION, dict(RELATION)]}, "relation_duplicate"),
        }
        for name, (relations, reason) in cases.items():
            with self.subTest(name):
                self.refused({**doc, "relations": relations}, reason)

    def test_producer_refuses_what_the_gate_refuses(self) -> None:
        for bad in ({**RELATION, "kind": "LIKES"}, {**RELATION, "gi_id": "x\n"}, {**RELATION, "article_title": 5}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                v2.upgrade(copy.deepcopy(INDEX), relations=[bad], public_revisions={"2026-12-17/r1"})
        with self.assertRaises(ValueError):
            v2.upgrade(copy.deepcopy(INDEX), relations=[RELATION, dict(RELATION)], public_revisions={"2026-12-17/r1"})


class OverviewHasTheShapeReadersUse(Contract):
    """GI-064: element przeglądu ma wszystkie pola, których używa portal (GiOverviewItem) i Sergio, we właściwych typach."""

    def test_good_items_pass(self) -> None:
        doc = self.good()
        self.assertEqual([i["case_id"] for i in doc["overview"]], [ITEM["case_id"], STAT["case_id"]])

    def test_empty_item_and_each_missing_field(self) -> None:
        doc = self.good()
        self.refused({**doc, "overview": [{}]}, "overview_field")
        for field in v2.OVERVIEW_FIELDS:
            with self.subTest(missing=field):
                self.refused({**doc, "overview": [{k: v for k, v in ITEM.items() if k != field}]}, "overview_field")

    def test_wrong_types(self) -> None:
        doc = self.good()
        for field, value in (("case_id", "eli:DU/2026/1709"), ("case_id", 7), ("case_id", "gi-case:x\n"), ("title", ""),
                             ("title", 5), ("topic", "Prawo Polska"), ("topic", None), ("geo", "PL"), ("geo", ["pl"]),
                             ("geo", [None]), ("facts", "Fakt."), ("facts", [""]), ("facts", [3]), ("links", ["http://x.pl/a"]),
                             ("links", "https://x.pl/a"), ("sources", [1]), ("sources", [""]), ("sources", None)):
            with self.subTest(field=field, value=value):
                self.refused({**doc, "overview": [{**ITEM, field: value}]}, "overview_item")

    def test_one_case_id_one_case(self) -> None:
        doc = self.good()
        self.refused({**doc, "overview": [ITEM, {**ITEM, "title": "Inna treść pod tym samym ID"}]}, "overview_duplicate")

    def test_refused_before_publication(self) -> None:
        with self.assertRaises(ValueError):
            v2.upgrade({**copy.deepcopy(INDEX), "overview": [{"case_id": "gi-case:x", "title": "Tytuł", "links": [], "sources": []}]})


class Store(unittest.TestCase):
    def setUp(self) -> None:
        directory = Path(tempfile.mkdtemp(prefix="gi-v51-contract-"))
        self.addCleanup(shutil.rmtree, directory, True)
        self.directory = directory
        self.path = directory / "store.sqlite3"
        self.store = SourceStore(self.path, data_nature="TEST_FIXTURE")
        self.addCleanup(self.store.close)
        self.adapters = {cls.source_id: cls() for cls in (SejmProceedings, SejmVotings, SejmLegislation)}

    def run_(self, run_id: str, source_id: str, start: str, status: str, *, requests: int = 0, finish: str | None = None) -> None:
        self.store.ensure_source(source_id, 900)
        self.store.start_run(run_id=run_id, source_id=source_id, trigger="schedule", correlation_id="c", now=start,
                             app_version="t", parser_version="1")
        if status != "RUNNING":
            self.store.finish_run(run_id, now=finish or start, status=status, duration_ms=1, counters={"requests": requests},
                                  error_code=None, error_detail=None, notes={})

    def receipt(self, run_id: str, source_id: str, url: str, attempt: int, at: str = "2026-12-17T10:00:00Z") -> None:
        self.store.record_fetch(run_id=run_id, source_id=source_id, url=url, requested_at=at, attempt=attempt, status=200,
                                outcome="OK", byte_length=1, elapsed_ms=1, response_sha256="a" * 64, etag=None, last_modified=None)

    def nature(self, value) -> None:
        con = sqlite3.connect(self.path)
        try:
            if value is ...:
                con.execute("DELETE FROM meta WHERE key='data_nature'")
            else:
                con.execute("DELETE FROM meta WHERE key='data_nature'")
                if value is not None:                           # meta.value jest NOT NULL: „null” = brak wartości w magazynie
                    con.execute("INSERT INTO meta VALUES('data_nature', ?)", (value,))
            con.commit()
        finally:
            con.close()


class DataNatureNeedsEvidence(Store):
    """GI-065: REAL tylko przy jawnym znaczniku REAL_PUBLIC_SOURCES; brak/null/obcy napis → UNKNOWN; fixture → SYNTHETIC."""

    def test_each_marker(self) -> None:
        self.run_("r1", "sejm-votings", "2026-12-17T10:00:00Z", "OK")
        schema = audit_export.load_schema("audit-event.v1.json")
        status_schema = audit_export.load_schema("module-status.v1.json")
        api = Api(self.path, self.adapters, now=lambda: NOW)
        adapter = self.adapters["sejm-votings"]
        for value, expected, envelope in ((..., "UNKNOWN", "UNKNOWN"), (None, "UNKNOWN", "UNKNOWN"),
                                          ("SOMETHING_ELSE", "UNKNOWN", "UNKNOWN"), ("TEST_FIXTURE", "SYNTHETIC", "TEST_FIXTURE"),
                                          ("REAL_PUBLIC_SOURCES", "REAL", "REAL_PUBLIC_SOURCES")):
            with self.subTest(value=value):
                self.nature(value)
                self.assertEqual(audit_export.execution_of(self.store), expected)
                event = audit_export.audit_events(self.store)[0]
                self.assertEqual(event["execution"], expected)
                jsonschema.validate(event, schema)
                status = audit_export.module_status(self.store, adapter, "FRESH")
                self.assertEqual(status["execution"], expected)
                jsonschema.validate(status, status_schema)
                self.assertEqual(api.get(PREFIX + "/status", {})[1]["data_nature"], envelope)

    def test_only_real_counts_as_real(self) -> None:
        """Odbiorca liczący fakty realne bierze execution == REAL; UNKNOWN i SYNTHETIC nie wchodzą do tej sumy."""
        self.run_("r1", "sejm-votings", "2026-12-17T10:00:00Z", "OK")
        counted = {}
        for value in (..., "TEST_FIXTURE", "REAL_PUBLIC_SOURCES"):
            self.nature(value)
            counted[str(value)] = sum(1 for e in audit_export.audit_events(self.store) if e["execution"] == "REAL")
        self.assertEqual(counted, {"Ellipsis": 0, "TEST_FIXTURE": 0, "REAL_PUBLIC_SOURCES": 1})


class RunningIsFilteredBeforeTheLimit(Store):
    """GI-066: przebiegi RUNNING nie zabierają miejsc na stronie zakończonych; mają własny widok."""

    def setUp(self) -> None:
        super().setUp()
        for n, source in enumerate(("s-a", "s-b", "s-c", "s-d")):           # starsze, porzucone w stanie RUNNING
            self.run_("run-%d" % n, source, "2026-12-17T10:0%d:00Z" % n, "RUNNING")
        for n in range(3):
            self.run_("done-%d" % n, "sejm-votings", "2026-12-17T11:0%d:00Z" % n, "OK_NO_CHANGE")

    def test_limit_counts_finished_runs(self) -> None:
        events = audit_export.audit_events(self.store, limit=3)
        self.assertEqual([e["log_id"] for e in events], [audit_export.id32("gi-source-run", "done-%d" % n) for n in range(3)])

    def test_count_cursor_and_running_view(self) -> None:
        first = audit_export.audit_page(self.store, limit=2)
        self.assertEqual((len(first["events"]), first["total"], first["offset"], first["next_offset"]), (2, 3, 0, 2))
        second = audit_export.audit_page(self.store, limit=2, offset=first["next_offset"])
        self.assertEqual((len(second["events"]), second["next_offset"]), (1, None))
        ids = [e["log_id"] for e in first["events"] + second["events"]]
        self.assertEqual(len(set(ids)), 3)
        self.assertEqual([e["status"] for e in first["running"]], ["RUNNING"] * 4)

    def test_api_pages(self) -> None:
        api = Api(self.path, self.adapters, now=lambda: NOW)
        status, body = api.get(PREFIX + "/ecosystem/audit", {"since": "2026-12-17T00:00:00Z", "limit": "2"})
        self.assertEqual(status, 200, body)
        self.assertEqual((len(body["data"]["events"]), body["data"]["total"], body["data"]["next_offset"], len(body["data"]["running"])),
                         (2, 3, 2, 4))
        self.assertEqual(api.get(PREFIX + "/ecosystem/audit", {"since": "2026-12-17T00:00:00Z", "offset": "-1"})[0], 400)

    def test_the_export_to_a_file_has_finished_runs_only(self) -> None:
        """`audit-export` czyta osobnym zapytaniem (bez stron) — przebieg w toku nie jest zdarzeniem zakończonym także tam."""
        done = [audit_export.id32("gi-source-run", "done-%d" % n) for n in range(3)]
        for schema in (audit_export.AUDIT_CONTRACT, audit_export.AUDIT_CONTRACT_V2):
            for since in (None, "2026-12-17T00:00:00Z"):
                with self.subTest(schema=schema, since=since):
                    events = list(audit_export.export_rows(self.store, since=since, schema=schema))
                    self.assertEqual([e["log_id"] for e in events], done)
                    self.assertNotIn("RUNNING", {e["status"] for e in events})


class RetriesComeFromReceipts(Store):
    """GI-067: retry_count z paragonów (attempt > 1); bez pełnego dowodu — nieznane, nie 0."""

    def test_each_case(self) -> None:
        source = "sejm-votings"
        self.run_("one", source, "2026-12-17T10:00:00Z", "OK", requests=1)
        self.receipt("one", source, "https://api.sejm.gov.pl/a", 1)
        self.run_("three", source, "2026-12-17T10:01:00Z", "OK", requests=3)
        for attempt in (1, 2, 3):
            self.receipt("three", source, "https://api.sejm.gov.pl/b", attempt)
        self.run_("two", source, "2026-12-17T10:02:00Z", "OK", requests=2)
        self.receipt("two", source, "https://api.sejm.gov.pl/c", 1)
        self.receipt("two", source, "https://api.sejm.gov.pl/d", 1)
        self.run_("none", source, "2026-12-17T10:03:00Z", "OK", requests=1)
        self.run_("idle", source, "2026-12-17T10:04:00Z", "OK_NO_CHANGE", requests=0)
        names = ("one", "three", "two", "none", "idle")
        events = dict(zip(names, audit_export.audit_events(self.store)))           # dotychczasowy eksport: zawsze 0
        self.assertEqual({k: e["retry_count"] for k, e in events.items()}, {"one": 0, "three": 2, "two": 0, "none": 0, "idle": 0})
        self.assertEqual(events["none"].get("next_action"), "VERIFY_RETRY_EVIDENCE")
        runs = [dict(r) for r in self.store.db.execute("SELECT * FROM runs ORDER BY started_at")]
        self.assertEqual(audit_export.retry_counts(self.store, runs), {"one": 0, "three": 2, "two": 0, "none": None, "idle": 0})

        page = audit_export.audit_page(self.store)
        by_run = dict(zip(names, page["events"]))
        self.assertEqual({k: e["retry_count"] for k, e in by_run.items()}, {"one": 0, "three": 2, "two": 0, "none": 0, "idle": 0})
        self.assertEqual(page["retry_count_unknown"], [by_run["none"]["log_id"]])
        self.assertEqual((by_run["none"]["next_action"], by_run["none"]["severity"]), ("VERIFY_RETRY_EVIDENCE", "WARN"))
        self.assertNotIn("next_action", by_run["one"])
        known = sum(e["retry_count"] for k, e in by_run.items() if k != "none")
        self.assertEqual(known, self.store.db.execute("SELECT COUNT(*) FROM fetch_receipts WHERE attempt>1").fetchone()[0])
        schema = audit_export.load_schema("audit-event.v1.json")
        for event in page["events"]:
            jsonschema.validate(event, schema)


class PartialIsNotFullCoverage(Store):
    """GI-068: PARTIAL potwierdza świeżość części danych, nie pełne pokrycie — kolejno: OK, PARTIAL, PARTIAL po czasie, OK."""

    def test_sequence(self) -> None:
        source = "sejm-votings"
        adapter = self.adapters[source]
        limit = adapter.schedule.freshness_seconds
        t0 = NOW - timedelta(seconds=limit + 7200)

        def step(run_id: str, at: datetime, status: str) -> None:
            stamp = at.strftime("%Y-%m-%dT%H:%M:%SZ")
            self.run_(run_id, source, stamp, status)
            self.store.update_state_after_run(source, status=status, now=stamp, success=True, changed=False,
                                              next_due_at=stamp, backoff_until=None)

        def seen(at: datetime) -> tuple:
            state = self.store.source_state(source)
            status = audit_export.module_status(self.store, adapter, runner.freshness(state, adapter, at))
            index = {**copy.deepcopy(INDEX), "sources": {source: {"freshness": runner.freshness(state, adapter, at), "coverage": runner.coverage(state),
                                                                    "last_success_at": state["last_success_at"]}}}
            summary = v2.upgrade(index)["freshness_summary"]
            return runner.freshness(state, adapter, at), runner.coverage(state), status.get("next_action"), summary["partial"]

        step("ok-1", t0, "OK")
        self.assertEqual(seen(t0 + timedelta(minutes=1)), ("FRESH", "FULL", None, []))
        step("partial-1", t0 + timedelta(hours=1), "PARTIAL")
        # dane z częściowego przebiegu są świeże (rekordy z niego nie tracą statusu), ale pokrycie jest częściowe
        self.assertEqual(seen(t0 + timedelta(hours=1, minutes=1)), ("FRESH", "PARTIAL", "CONTINUE_NEXT_RUN", [source]))
        step("partial-2", NOW - timedelta(minutes=30), "PARTIAL")
        state = self.store.source_state(source)
        self.assertEqual(state["last_full_success_at"], t0.strftime("%Y-%m-%dT%H:%M:%SZ"))
        self.assertEqual(seen(NOW), ("FRESH", "PARTIAL", "CONTINUE_NEXT_RUN", [source]))
        self.assertEqual(self.gaps(NOW), [(source, "PARTIAL")])               # pakiet: luka w chwili cutoffu
        step("ok-2", NOW - timedelta(minutes=5), "OK")
        self.assertEqual(seen(NOW), ("FRESH", "FULL", None, []))
        self.assertEqual(self.gaps(NOW), [])

    def test_api_states_both(self) -> None:
        source = "sejm-votings"
        for run_id, at, status in (("ok", "2026-12-17T18:00:00Z", "OK"), ("p", "2026-12-17T19:00:00Z", "PARTIAL")):
            self.run_(run_id, source, at, status)
            self.store.update_state_after_run(source, status=status, now=at, success=True, changed=False, next_due_at=at,
                                              backoff_until=None)
        api = Api(self.path, self.adapters, now=lambda: NOW)
        rows = {s["source_id"]: s for s in api.get(PREFIX + "/status", {})[1]["data"]["sources"]}
        self.assertEqual((rows[source]["freshness"], rows[source]["coverage"], rows[source]["last_full_success_at"]),
                         ("FRESH", "PARTIAL", "2026-12-17T18:00:00Z"))

    def gaps(self, at: datetime) -> list[tuple]:
        """source_gaps pakietu lokalnego czyta magazyn spod GI_CODE/../data — tu kopię tymczasową."""
        data = self.directory / "gi" / "data"
        data.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as src, closing(sqlite3.connect(data / "gi_sources.sqlite3")) as dst:
            src.backup(dst)
        old = gi_editorial_handoff.GI_CODE
        gi_editorial_handoff.GI_CODE = self.directory / "gi" / "code"
        try:
            found = gi_editorial_handoff.source_gaps(at.strftime("%Y-%m-%dT%H:%M:%SZ"))
        finally:
            gi_editorial_handoff.GI_CODE = old
        return [(g["source_id"], g["last_status"]) for g in found if g["source_id"] == "sejm-votings"]


if __name__ == "__main__":
    unittest.main()
