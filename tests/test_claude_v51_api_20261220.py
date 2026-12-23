"""Audyt V51 G5a: API odczytu i serwer lokalny — GI-036…046.

Bez sieci: magazyn tymczasowy (TEST_FIXTURE), serwer tylko na 127.0.0.1 z portem 0, kontrolowany zegar.
python -m unittest tests.test_claude_v51_api_20261220 -v"""
from __future__ import annotations

import http.client
import json
import shutil
import socket
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from gi_sources.adapters.sejm import SejmLegislation, SejmProceedings, SejmVotings
from gi_sources.api import PREFIX, TECHNICAL_TYPES, Api
from gi_sources.server import Worker, make_app
from gi_sources.store import Record, Series, SourceStore

NOW = datetime(2026, 12, 17, 20, 0, tzinfo=timezone.utc)
STAMP = "2026-12-17T20:00:00Z"


class Base(unittest.TestCase):
    def setUp(self) -> None:
        directory = Path(tempfile.mkdtemp(prefix="gi-v51-api-"))
        self.addCleanup(shutil.rmtree, directory, True)
        self.path = directory / "store.sqlite3"
        SourceStore(self.path, data_nature="TEST_FIXTURE").close()
        self.adapters = {cls.source_id: cls() for cls in (SejmProceedings, SejmVotings, SejmLegislation)}
        self.api = Api(self.path, self.adapters, now=lambda: NOW)

    def get(self, route: str, query: dict | None = None) -> tuple[int, dict]:
        return self.api.get(PREFIX + route, query or {})

    def ok(self, route: str, query: dict | None = None) -> dict:
        status, body = self.get(route, query)
        self.assertEqual(status, 200, body)
        return body["data"]

    def sql(self, statement: str, rows: list[tuple]) -> None:
        con = sqlite3.connect(self.path)
        try:
            con.executemany(statement, rows)
            con.commit()
        finally:
            con.close()

    def put(self, *records: Record, now: str = STAMP) -> None:
        with closing(SourceStore(self.path, data_nature="TEST_FIXTURE")) as store:
            for record in records:
                store.put_record(record, run_id="fixture", now=now, parser_version="1", rights_ref="fixture")

    def change(self, n: int, record_type: str | None, detected_at: str = "2026-12-17T10:00:00Z") -> tuple:
        return (detected_at, "run", "sejm-votings", "NEW", "record" if record_type else "series", "ent-%04d" % n,
                record_type, "t%d" % n, "{}")


class TechnicalFilterBeforeLimit(Base):
    """GI-036: techniczne zmiany odfiltrowane w SQL przed LIMIT; all=1 daje pełny widok."""

    def setUp(self) -> None:
        super().setUp()
        rows = [self.change(n, "sejm_voting") for n in range(5)]
        rows += [self.change(100 + n, sorted(TECHNICAL_TYPES)[n % len(TECHNICAL_TYPES)]) for n in range(100)]
        self.sql("INSERT INTO changes(detected_at,run_id,source_id,kind,entity_kind,entity_id,record_type,title,detail_json) "
                 "VALUES (?,?,?,?,?,?,?,?,?)", rows)

    def test_five_visible_under_a_hundred_technical(self) -> None:
        data = self.ok("/changes", {"limit": "5"})
        self.assertEqual(sorted(row["entity_id"] for row in data["changes"]), ["ent-%04d" % n for n in range(5)])
        self.assertIsNone(data["next_offset"])
        full = self.ok("/changes", {"limit": "200", "all": "1"})
        self.assertEqual(len(full["changes"]), 105)

    def test_pages_of_the_full_view_never_repeat(self) -> None:
        seen: list[str] = []
        offset = 0
        while offset is not None:
            data = self.ok("/changes", {"limit": "40", "offset": str(offset), "all": "1"})
            seen += [row["entity_id"] for row in data["changes"]]
            offset = data["next_offset"]
        self.assertEqual(len(seen), 105)
        self.assertEqual(len(set(seen)), 105)


class SinceIsARealMoment(Base):
    """GI-037: since sprawdzane semantycznie, jednakowo na każdej ścieżce; błąd klienta = 400."""

    BAD = ("2026-02-30", "2026-13-01", "2026-01-01T25:00:00Z", "2026-01-01T23:60:00Z", "0000-01-01", "9999-01-01",
           "1700-01-01", "2026-01-01T00:00:00+01:00", "2026-01-01T00:00:00", "٢٠٢٦-٠١-٠١", "2026-1-1")

    def test_every_route_refuses_impossible_dates(self) -> None:
        for route in ("/changes", "/events", "/ecosystem/audit", "/editorial/brief"):
            for value in self.BAD:
                with self.subTest(route=route, since=value):
                    status, body = self.get(route, {"since": value})
                    self.assertEqual((status, body.get("error")), (400, "INVALID_DATE"))

    def test_valid_values(self) -> None:
        for route in ("/changes", "/events"):
            for value in ("2028-02-29", "2026-01-01T00:00:00Z", "2026-12-17"):
                with self.subTest(route=route, since=value):
                    self.assertEqual(self.get(route, {"since": value})[0], 200)
        self.assertEqual(self.get("/ecosystem/audit", {"since": "2026-01-01T00:00:00Z"})[0], 200)
        self.assertEqual(self.get("/ecosystem/audit", {"since": "2026-01-01"})[0], 400)     # ten kontrakt wymaga godziny
        self.assertEqual(self.get("/editorial/brief", {"since": "2026-12-16T19:45:00Z"})[0], 200)

    def test_a_day_that_does_not_exist_is_refused_not_ignored(self) -> None:
        """Dzień spoza kalendarza potraktowany jak brak daty dałby odpowiedź dla dzisiaj, wyglądającą na prawidłową."""
        with closing(SourceStore(self.path, data_nature="TEST_FIXTURE")) as store:
            store.put_series(Series("s:1", "sejm-votings", "s:1", "Seria", "%", "M", "PL", "LEVEL", "https://sejm.gov.pl/1"),
                             now=STAMP, parser_version="1", rights_ref="fixture")
        for route, name, rest in (("/calendar", "from", {}), ("/calendar", "to", {}), ("/editorial/newsroom", "date", {}),
                                  ("/overview/current", "date", {}), ("/poland/sejm/votings", "date", {}),
                                  ("/poland/sejm/overview", "date", {}), ("/economy/observations", "since", {"id": "s:1"})):
            self.assertEqual(self.get(route, {**rest, name: "2026-12-17"})[0], 200, route)
            for value in ("2026-02-30", "2027-02-29", "2026-04-31", "2026-13-01", "2026-00-10", "2026-12-00"):
                with self.subTest(route=route, name=name, value=value):
                    status, body = self.get(route, {**rest, name: value})
                    self.assertEqual((status, body.get("error")), (400, "INVALID_DATE"), body)


class CalendarPagesForward(Base):
    """GI-038: każda strona kalendarza posuwa się naprzód; dzień ponad limit nie zapętla czytelnika."""

    def committees(self, day: str, count: int) -> list[Record]:
        return [Record("sejm:10:committee-sitting:%s:%03d" % (day, n), "sejm_committee_sitting", "sejm-proceedings",
                       "%s/%d" % (day, n), {"committee_code": "K%d" % n}, "a" * 64, title="Komisja %d" % n,
                       occurred_at="%sT%02d:%02d:00Z" % (day, 6 + n // 60, n % 60), effective_from=day, status="PLANNED")
                for n in range(count)]

    def walk(self, start: str, end: str) -> tuple[list[str], int]:
        ids, pages, current = [], 0, start
        while current <= end:
            data = self.ok("/calendar", {"from": current, "to": end})
            pages += 1
            self.assertGreaterEqual(data["complete_to"], current)           # zawsze krok naprzód
            ids += [entry["canonical_id"] for entry in data["entries"] if entry["kind"] == "COMMITTEE_SITTING"]
            current = (date.fromisoformat(data["complete_to"]) + timedelta(days=1)).isoformat()
            self.assertLess(pages, 100)
        return ids, pages

    def test_207_sittings_over_the_range_match_sql(self) -> None:
        records = []
        for offset in range(46):                       # 15 XI - 30 XII: 207 posiedzeń jak w kopii 17 XII
            day = (date(2026, 11, 15) + timedelta(days=offset)).isoformat()
            records += self.committees(day, 4 if offset < 27 else 5)[:4 if offset < 27 else 5]
        records = records[:207]
        self.put(*records)
        ids, pages = self.walk("2026-11-15", "2026-12-30")
        self.assertGreater(pages, 1)
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(sorted(ids), sorted(r.canonical_id for r in records))

    def test_one_day_over_the_cap(self) -> None:
        records = self.committees("2026-12-18", 130) + self.committees("2026-12-19", 3)
        self.put(*records)
        first = self.ok("/calendar", {"from": "2026-12-18", "to": "2026-12-31"})
        self.assertEqual(first["complete_to"], "2026-12-18")
        self.assertEqual(len([e for e in first["entries"] if e["kind"] == "COMMITTEE_SITTING"]), 130)
        self.assertTrue(first["truncated"])
        ids, _ = self.walk("2026-12-18", "2026-12-31")
        self.assertEqual(sorted(ids), sorted(r.canonical_id for r in records))

    def test_without_a_cap_the_answer_is_unchanged(self) -> None:
        self.put(*self.committees("2026-12-18", 5))
        data = self.ok("/calendar", {"from": "2026-12-01", "to": "2026-12-31"})
        self.assertEqual((data["complete_to"], data["truncated"], len(data["entries"])), ("2026-12-31", False, 5))


class HistoricalSittingsStay(Base):
    """GI-039: odbyte posiedzenie zostaje w historii; pusta lista źródła nie jest dowodem odwołania."""

    def sitting(self, number: int, dates: list[str], status: str = "NUMBERED") -> Record:
        canonical = "sejm:10:proceeding:%s" % (number if number else "PLANNED-" + dates[0])
        return Record(canonical, "sejm_sitting", "sejm-proceedings", canonical, {"number": number, "dates": dates,
                      "agenda": [], "term": 10}, "c" * 64, title="%d. Posiedzenie" % number if number else "Planowane",
                      occurred_at=dates[0], effective_from=dates[0], effective_to=dates[-1], status=status)

    def state(self, last_success_at: str) -> None:
        with closing(SourceStore(self.path, data_nature="TEST_FIXTURE")) as store:
            store.ensure_source("sejm-proceedings", 900)
            store.db.execute("UPDATE source_state SET last_success_at=? WHERE source_id='sejm-proceedings'", (last_success_at,))
            store.db.commit()

    def kinds(self, start: str, end: str) -> list[str]:
        return [e["canonical_id"] for e in self.ok("/calendar", {"from": start, "to": end})["entries"]]

    def test_past_sitting_survives_a_listing_without_it(self) -> None:
        self.put(self.sitting(40, ["2026-11-05", "2026-11-06"]), now="2026-11-07T10:00:00Z")
        self.put(self.sitting(0, ["2026-11-20"], "PLANNED"), now="2026-11-07T10:00:00Z")      # plan, potem numer 41
        self.put(self.sitting(41, ["2026-11-20"]), self.sitting(48, ["2026-12-22"]), now="2026-12-17T19:00:00Z")
        self.state("2026-12-17T19:00:00Z")
        listed = self.kinds("2026-11-01", "2026-12-31")
        self.assertIn("sejm:10:proceeding:40", listed)                                     # historia zostaje
        self.assertNotIn("sejm:10:proceeding:PLANNED-2026-11-20", listed)                 # zastąpiony plan znika
        self.assertIn("sejm:10:proceeding:48", listed)

    def test_an_empty_listing_cancels_nothing(self) -> None:
        self.put(self.sitting(0, ["2026-12-22"], "PLANNED"), now="2026-12-10T10:00:00Z")
        self.state("2026-12-17T19:00:00Z")            # udany przebieg z pustą listą: nic nie odświeżone
        self.assertIn("sejm:10:proceeding:PLANNED-2026-12-22", self.kinds("2026-12-18", "2026-12-31"))
        self.put(self.sitting(49, ["2026-12-30"]), now="2026-12-17T19:00:00Z")    # lista z innym wpisem = dowód
        self.assertNotIn("sejm:10:proceeding:PLANNED-2026-12-22", self.kinds("2026-12-18", "2026-12-31"))


class StatisticsAnnouncements(Base):
    """GI-040: zapowiedzi bez indicator_key nie zlewają się; ta sama publikacja nadal raz."""

    def series(self, series_id: str, source: str, upcoming: str, indicator: str | None) -> Series:
        metadata = {"next_update": upcoming, **({"indicator_key": indicator} if indicator else {})}
        return Series(series_id, source, series_id, series_id + " — opis", "%", "M", "PL", "LEVEL",
                      "https://stat.gov.pl/" + series_id, metadata=metadata)

    def test_distinct_publications_stay_distinct(self) -> None:
        with closing(SourceStore(self.path, data_nature="TEST_FIXTURE")) as store:
            for item in (self.series("gus:a", "gus-dbw-indicators", "2026-12-21", None),
                         self.series("ecb:b", "ecb-data", "2026-12-21", None),
                         self.series("gus:c1", "gus-dbw-indicators", "2026-12-22", "CPI"),
                         self.series("gus:c2", "gus-dbw-indicators", "2026-12-22", "CPI"),
                         self.series("gus:d", "gus-dbw-indicators", "2026-12-22", "PPI")):
                store.put_series(item, now=STAMP, parser_version="1", rights_ref="fixture")
        entries = [e for e in self.ok("/calendar", {"from": "2026-12-18", "to": "2026-12-31"})["entries"]
                   if e["kind"] == "STATISTICS_RELEASE"]
        self.assertEqual(sorted((e["date"], e["canonical_id"]) for e in entries),
                         [("2026-12-21", "ecb:b"), ("2026-12-21", "gus:a"), ("2026-12-22", "gus:c1"), ("2026-12-22", "gus:d")])

    def test_neither_a_missing_key_nor_a_shared_one_merges_two_publications(self) -> None:
        with closing(SourceStore(self.path, data_nature="TEST_FIXTURE")) as store:
            for item in (self.series("gus:a", "gus-dbw-indicators", "2026-12-21", None),      # jedno źródło, dwie serie bez wskaźnika
                         self.series("gus:b", "gus-dbw-indicators", "2026-12-21", None),
                         self.series("gus:c", "gus-dbw-indicators", "2026-12-22", "CPI"),     # ten sam wskaźnik dwóch źródeł
                         self.series("ecb:c", "ecb-data", "2026-12-22", "CPI")):
                store.put_series(item, now=STAMP, parser_version="1", rights_ref="fixture")
        entries = [e for e in self.ok("/calendar", {"from": "2026-12-18", "to": "2026-12-31"})["entries"]
                   if e["kind"] == "STATISTICS_RELEASE"]
        self.assertEqual(sorted((e["date"], e["canonical_id"]) for e in entries),
                         [("2026-12-21", "gus:a"), ("2026-12-21", "gus:b"), ("2026-12-22", "ecb:c"), ("2026-12-22", "gus:c")])


class WholeProcesses(Base):
    """GI-041: etapy dnia całymi procesami, z licznikiem; żaden proces nie jest urwany w połowie."""

    def processes(self, count: int, stages: int, day: str = "2026-12-17") -> None:
        self.put(*[Record("sejm:10:process:%04d" % n, "sejm_process", "sejm-legislative-processes", str(n),
                          {"term": 10, "stages": [{"name": "Etap %d" % k, "date": day, "depth": k % 2} for k in range(stages)]},
                          "d" * 64, title="Proces %d" % n, status="IN_PROGRESS") for n in range(count)])

    def test_more_than_400_stage_rows(self) -> None:
        self.processes(150, 3)                             # 450 wierszy etapów
        data = self.ok("/poland/sejm/overview", {"date": "2026-12-17"})
        self.assertEqual(len(data["process_events"]), 150)
        self.assertTrue(all(len(item["stages"]) == 3 for item in data["process_events"]))
        self.assertEqual((data["process_events_total"], data["process_events_truncated"]), (150, False))

    def test_more_processes_than_the_cap_are_stated(self) -> None:
        self.processes(320, 2)
        data = self.ok("/poland/sejm/overview", {"date": "2026-12-17"})
        self.assertEqual(len(data["process_events"]), 300)
        self.assertTrue(all(len(item["stages"]) == 2 for item in data["process_events"]))
        self.assertEqual((data["process_events_total"], data["process_events_truncated"]), (320, True))


class OffsetIsHonoured(Base):
    """GI-042: offset na /changes, /events, /search: rozłączne strony przy równych znacznikach; złe wartości = 400."""

    def setUp(self) -> None:
        super().setUp()
        self.sql("INSERT INTO changes(detected_at,run_id,source_id,kind,entity_kind,entity_id,record_type,title,detail_json) "
                 "VALUES (?,?,?,?,?,?,?,?,?)", [self.change(n, "sejm_voting") for n in range(25)])
        self.sql("INSERT INTO event_log VALUES (?, '2026-12-17T10:00:00Z', 'operational', 'runner', 'run', 'OK', ?, NULL, "
                 "1, NULL, 't', '{}')", [("ev-%02d" % n, "c%d" % n) for n in range(25)])
        self.put(*[Record("sejm:10:process:%02d" % n, "sejm_process", "sejm-legislative-processes", str(n),
                          {"term": 10, "stages": []}, "e" * 64, title="Ustawa o podatku %d" % n,
                          published_at="2026-12-01", status="IN_PROGRESS") for n in range(25)])

    def pages(self, route: str, key: str, ident: str, extra: dict) -> list[str]:
        seen, offset = [], 0
        while offset is not None:
            data = self.ok(route, {"limit": "10", "offset": str(offset), **extra})
            seen += [row[ident] for row in data[key]]
            offset = data["next_offset"]
        return seen

    def test_three_pages_are_disjoint_and_complete(self) -> None:
        con = sqlite3.connect(self.path)
        try:
            expected = {"/changes": sorted(r[0] for r in con.execute("SELECT entity_id FROM changes")),
                        "/events": sorted(r[0] for r in con.execute("SELECT event_id FROM event_log")),
                        "/search": ["sejm:10:process:%02d" % n for n in range(25)]}
        finally:
            con.close()
        self.assertEqual(len(expected["/changes"]), 50)          # 25 wstawionych + 25 zmian NEW z zapisu rekordów
        for route, key, ident, extra in (("/changes", "changes", "entity_id", {}), ("/events", "events", "event_id", {}),
                                         ("/search", "results", "canonical_id", {"q": "podatku"})):
            with self.subTest(route):
                seen = self.pages(route, key, ident, extra)
                self.assertEqual(len(seen), len(set(seen)))         # strony rozłączne
                self.assertEqual(sorted(seen), expected[route])     # i razem kompletne

    def test_bad_offsets(self) -> None:
        for route, extra in (("/changes", {}), ("/events", {}), ("/search", {"q": "podatku"})):
            for value in ("-1", "100001", "abc", "²"):
                with self.subTest(route=route, offset=value):
                    self.assertEqual(self.get(route, {"offset": value, **extra}), (400, {"error": "INVALID_PAGING", "message": ""}))
            past = self.ok(route, {"offset": "100000", **extra})
            self.assertIsNone(past["next_offset"])


class LocalServer(unittest.TestCase):
    """GI-043/044/045: serwer lokalny odpowiada kontrolowanym 400/403 i dalej obsługuje kolejne żądania."""

    def setUp(self) -> None:
        directory = Path(tempfile.mkdtemp(prefix="gi-v51-server-"))
        self.addCleanup(shutil.rmtree, directory, True)
        path = directory / "store.sqlite3"
        SourceStore(path, data_nature="TEST_FIXTURE").close()
        self.app = make_app(0, path, {SejmProceedings.source_id: SejmProceedings()}, auto=False)   # worker nie startuje
        thread = threading.Thread(target=self.app.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(self.app.server_close)
        self.addCleanup(self.app.shutdown)
        self.port = self.app.server_port
        self.host = "127.0.0.1:%d" % self.port

    def call(self, method: str, path: str, headers: dict, body: bytes | None = None) -> tuple[int, dict, bytes]:
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        try:
            connection.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
            for key, value in {"Host": self.host, **headers}.items():
                connection.putheader(key, value if isinstance(value, bytes) else value.encode("utf-8"))   # surowe bajty
            connection.endheaders(body)
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            connection.close()

    def session(self) -> dict:
        status, headers, raw = self.call("GET", PREFIX + "/session", {})
        self.assertEqual(status, 200)
        return {"X-CSRF-Token": json.loads(raw)["csrfToken"], "Cookie": headers["Set-Cookie"].split(";")[0],
                "Origin": "http://" + self.host, "Content-Type": "application/json"}

    def still_serving(self) -> None:
        self.assertEqual(self.call("GET", PREFIX + "/session", {})[0], 200)

    def test_content_length_values(self) -> None:
        good = self.session()
        cases = {"5000 cyfr ASCII": "9" * 5000, "cyfra Unicode": "\u00b2", "ujemna": "-1", "spacja w środku": "1 0",
                 "ponad limit": "4097", "zera i ponad limit": "0" * 5000 + "4097"}
        for name, value in cases.items():
            with self.subTest(name):
                status, _, raw = self.call("POST", PREFIX + "/sources/nieznane/refresh", {**good, "Content-Length": value}, b"{}")
                self.assertEqual((status, json.loads(raw)["error"]), (400, "CONTENT_LENGTH_INVALID"))
                self.still_serving()
        status, _, raw = self.call("POST", PREFIX + "/sources/nieznane/refresh", {**good, "Content-Length": "0" * 5000 + "2"}, b"{}")
        self.assertEqual(status, 404)                     # długość 2 z zerami wiodącymi: trasa, nie 500

    def test_csrf_token_shapes(self) -> None:
        good = self.session()
        for name, token in {"ASCII obcy": "A" * 43, "Unicode": "ą" * 43, "Latin-1": "é".encode("latin-1") * 43, "pusty": "",
                            "za długi": "A" * 5000, "krótki": good["X-CSRF-Token"][:-1]}.items():
            with self.subTest(name):
                status, _, raw = self.call("POST", PREFIX + "/sources/nieznane/refresh",
                                           {**good, "X-CSRF-Token": token, "Content-Length": "0"}, b"")
                self.assertEqual((status, json.loads(raw)["error"]), (403, "CSRF_REJECTED"))
                echo = token if isinstance(token, bytes) else token.encode("utf-8")
                self.assertNotIn(echo[:40] if echo else b"\x00", raw)
        status, _, _ = self.call("POST", PREFIX + "/sources/nieznane/refresh", {**good, "Content-Length": "0"}, b"")
        self.assertEqual(status, 404)                     # poprawny token przechodzi do trasy

    def test_short_body_is_refused_without_side_effect(self) -> None:
        good = self.session()
        head = ("POST %s/sources/sejm-proceedings/refresh HTTP/1.1\r\nHost: %s\r\nOrigin: %s\r\nCookie: %s\r\n"
                "X-CSRF-Token: %s\r\nContent-Type: application/json\r\nContent-Length: 10\r\n\r\n"
                % (PREFIX, self.host, good["Origin"], good["Cookie"], good["X-CSRF-Token"])).encode("ascii")
        with socket.create_connection(("127.0.0.1", self.port), timeout=30) as sock:
            sock.sendall(head + b"{}")
            sock.shutdown(socket.SHUT_WR)
            answer = b""
            while chunk := sock.recv(65536):
                answer += chunk
        self.assertTrue(answer.startswith(b"HTTP/1.1 400"), answer[:80])
        self.assertIn(b"BODY_INCOMPLETE", answer)
        self.assertEqual(self.app.worker.snapshot()["queued"], [])
        status, _, _ = self.call("POST", PREFIX + "/sources/sejm-proceedings/refresh", {**good, "Content-Length": "2"}, b"{}")
        self.assertEqual(status, 202)                     # dokładna długość działa
        self.assertEqual(self.app.worker.snapshot()["queued"], ["sejm-proceedings"])


class QueueSnapshot(unittest.TestCase):
    """GI-046: odczyt kolejki pod tą samą blokadą co zmiany; spójny obraz przy wielu czytelnikach."""

    def worker(self) -> Worker:
        directory = Path(tempfile.mkdtemp(prefix="gi-v51-worker-"))
        self.addCleanup(shutil.rmtree, directory, True)
        path = directory / "store.sqlite3"
        SourceStore(path, data_nature="TEST_FIXTURE").close()
        return Worker(path, {}, auto=False)

    def test_snapshot_waits_for_a_change_in_progress(self) -> None:
        worker = self.worker()
        got: list[dict] = []
        lock, reached = worker.lock, threading.Event()

        class Watched:                                    # ta sama blokada, która mówi, że czytelnik do niej doszedł
            def __enter__(self) -> None:
                reached.set()
                lock.acquire()

            def __exit__(self, *_: object) -> None:
                lock.release()
        worker.lock = Watched()
        lock.acquire()
        reader = threading.Thread(target=lambda: got.append(worker.snapshot()))
        reader.start()
        while reader.is_alive() and not reached.wait(0.01):
            pass
        self.assertEqual((reached.is_set(), got), (True, []))     # bariera: czytelnik czeka na zakończenie zmiany
        worker.queued.add("a")
        worker.current = "b"
        lock.release()
        reader.join(5)
        self.assertEqual(got, [{"auto": False, "running": "b", "queued": ["a"]}])

    def test_concurrent_requests_and_readers(self) -> None:
        worker = self.worker()
        errors: list[BaseException] = []
        stop = threading.Event()

        def writer(prefix: str) -> None:
            n = 0
            while not stop.is_set():
                source = "%s-%d" % (prefix, n % 40)
                if worker.request(source, "c"):
                    with worker.lock:
                        worker.queued.discard(source)
                    worker.requests.get_nowait()
                n += 1

        def reader() -> None:
            try:
                while not stop.is_set():
                    snap = worker.snapshot()
                    assert snap["queued"] == sorted(set(snap["queued"]))
            except BaseException as error:  # noqa: BLE001
                errors.append(error)
        threads = [threading.Thread(target=writer, args=(p,)) for p in "ab"] + [threading.Thread(target=reader) for _ in range(3)]
        for thread in threads:
            thread.start()
        time.sleep(1.0)
        stop.set()
        for thread in threads:
            thread.join(5)
        self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
