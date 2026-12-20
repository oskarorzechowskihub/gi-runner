"""Audyt V51 G5b: pakiet źródłowy dla redakcji (gi_sources/briefing.py) — GI-050…054.

Bez sieci: magazyn tymczasowy (TEST_FIXTURE), kontrolowany zegar, druga sesja SQLite jako równoległy zapis.
python -m unittest tests.test_claude_v51_brief_20261220 -v"""
from __future__ import annotations

import json
import shutil
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from gi_sources.adapters.sejm import SejmLegislation, SejmProceedings, SejmVotings
from gi_sources.api import PREFIX, Api
from gi_sources import briefing
from gi_sources.store import Record, Series, SourceStore, utc_text

NOW = datetime(2026, 12, 17, 18, 45, tzinfo=timezone.utc)          # 19:45 w Warszawie
SINCE = "2026-12-16T18:45:00Z"
UNTIL = utc_text(NOW)
ADAPTERS = {cls.source_id: cls() for cls in (SejmProceedings, SejmVotings, SejmLegislation)}


class Base(unittest.TestCase):
    def setUp(self) -> None:
        directory = Path(tempfile.mkdtemp(prefix="gi-v51-brief-"))
        self.addCleanup(shutil.rmtree, directory, True)
        self.path = directory / "store.sqlite3"
        self.store = SourceStore(self.path, data_nature="TEST_FIXTURE")
        self.addCleanup(self.store.close)

    def put(self, *records: Record, now: str = "2026-12-17T10:00:00Z") -> None:
        for record in records:
            self.store.put_record(record, run_id="fixture", now=now, parser_version="1", rights_ref="fixture")

    def brief(self, since: str = SINCE, now: datetime = NOW) -> dict:
        return briefing.build_brief(self.store, ADAPTERS, since=since, now=now)

    def pages(self, name: str, since: str = SINCE, until: str = UNTIL, size: int = 37) -> list[dict]:
        items, offset = [], 0
        while offset is not None:
            page = briefing.brief_list(self.store, ADAPTERS, name=name, since=since, until=until, offset=offset, limit=size)
            items += page["items"]
            offset = page["next_offset"]
        return items


def act(n: int, *, published: str = "2026-12-17", effective: str | None = None, title: str | None = None) -> Record:
    return Record("eli:DU/2026/%d" % (5000 + n), "legal_act", "sejm-eli-legal-acts", "DU/2026/%d" % (5000 + n),
                  {"display_address": "Dz.U. 2026 poz. %d" % (5000 + n), "position": 5000 + n}, "b" * 64,
                  title=title or "Rozporządzenie %d" % n, published_at=published, effective_from=effective,
                  document_url="https://dziennikustaw.gov.pl/DU/2026/%d" % (5000 + n))


def committee(day: str, n: int, title: str | None = None, code: str = "K") -> Record:
    return Record("sejm:10:committee-sitting:%s:%s%03d" % (day, code, n), "sejm_committee_sitting", "sejm-proceedings",
                  "%s/%s%d" % (day, code, n), {"committee_code": "%s%d" % (code, n)}, "a" * 64,
                  title=title or "Komisja %d" % n, occurred_at="%sT%02d:%02d:00Z" % (day, 6 + n // 60, n % 60),
                  effective_from=day, status="PLANNED",
                  document_url="https://www.sejm.gov.pl/komisje/%s/%s%d" % (day, code, n))


class EveryListStatesItsCut(Base):
    """GI-050: każda lista z limitem ma prawdziwy licznik i jawne skrócenie; pełna lista odzyskiwalna stronami."""

    def setUp(self) -> None:
        super().setUp()
        self.put(*[Record("sejm:10:voting:%03d" % n, "sejm_voting", "sejm-votings", "10/%d" % n,
                          {"topic": "głosowanie nad całością projektu" if n % 10 == 0 else "poprawka %d" % n,
                           "yes": 230, "no": 200, "abstain": 1}, "c" * 64, title="Głosowanie %d" % n,
                          occurred_at="2026-12-17T%02d:%02d:00Z" % (9 + n // 60, n % 60)) for n in range(229)])
        for n in range(4):                              # 4 procesy x 96 etapów z datą w oknie = 384 > 300 (+1 etap poza oknem)
            stages = [{"name": "Etap %d" % k, "date": "2026-12-17", "depth": 0} for k in range(96)]
            stages.append({"name": "Stary etap", "date": "2026-11-01", "depth": 0})
            self.put(Record("sejm:10:process:%d" % n, "sejm_process", "sejm-legislative-processes", "10/%d" % n,
                            {"stages": stages, "eli": None}, "d" * 64, title="Projekt %d" % n))
        self.put(*[act(n) for n in range(315)])
        self.put(*[act(1000 + n, published="2026-11-01", effective="2026-12-%02d" % (20 + n % 5)) for n in range(205)])
        self.put(*[committee("2026-12-%02d" % (19 + n % 3), n) for n in range(210)])
        self.put(*[Record("sejm:10:proceeding:%d" % n, "sejm_sitting", "sejm-proceedings", str(n),
                          {"number": n, "dates": ["2026-12-%02d" % (19 + n % 5)], "agenda": [], "term": 10}, "e" * 64,
                          title="%d. Posiedzenie Sejmu" % n, effective_from="2026-12-%02d" % (19 + n % 5),
                          effective_to="2026-12-%02d" % (19 + n % 5), status="NUMBERED") for n in range(204)])

    def test_true_totals_and_explicit_cuts(self) -> None:
        brief = self.brief()
        self.assertEqual(brief["sejm"]["votings_total"], 229)
        self.assertEqual(len(brief["sejm"]["votings_on_whole_bills"]), 23)                 # całość: bez limitu
        cut = {entry["name"]: (entry["shown"], entry["total"]) for entry in brief["lists_cut"]}
        self.assertEqual(cut, {"process_steps": (300, 384), "acts_published": (200, 315), "acts_ahead": (200, 205),
                               "sittings_ahead": (200, 204), "committee_sittings_ahead": (200, 210)})
        self.assertEqual(brief["counts"]["lists_total"]["process_steps"], 384)
        markdown = briefing.render_markdown(brief)
        self.assertIn("etapy procesów legislacyjnych (300 z 384)", markdown)
        self.assertIn("posiedzenia komisji (terminy) (200 z 210)", markdown)
        what = [entry["what"] for entry in brief["needs_verification"]]
        self.assertIn("Lista skrócona: akty wchodzące w życie (terminy) — pokazano 200 z 205", what)
        hint = next(e["why"] for e in brief["needs_verification"] if "akty ogłoszone" in e["what"])
        self.assertIn("/editorial/brief/list?list=acts_published&since=%s&until=%s" % (SINCE, UNTIL), hint)

    def test_pages_recover_every_item_exactly_once(self) -> None:
        brief = self.brief()
        for name, expected in (("acts_published", 315), ("acts_ahead", 205), ("sittings_ahead", 204),
                               ("committee_sittings_ahead", 210)):
            with self.subTest(name):
                ids = [item["canonical_id"] for item in self.pages(name)]
                self.assertEqual(len(ids), expected)
                self.assertEqual(len(set(ids)), expected)
        steps = [(item["canonical_id"], item["stage"]) for item in self.pages("process_steps")]
        self.assertEqual(len(steps), 384)
        self.assertEqual(len(set(steps)), 384)
        # pierwsza strona w rozmiarze limitu = dokładnie to, co pokazuje pakiet (ta sama kolejność)
        first = briefing.brief_list(self.store, ADAPTERS, name="acts_published", since=SINCE, until=UNTIL, limit=200)
        self.assertEqual([i["canonical_id"] for i in first["items"]],
                         [a["canonical_id"] for a in brief["legislation"]["acts_published"]])

    def test_the_api_serves_the_pages(self) -> None:
        api = Api(self.path, ADAPTERS, now=lambda: NOW)
        status, body = api.get(PREFIX + "/editorial/brief/list", {"list": "acts_published", "since": SINCE, "until": UNTIL,
                                                                   "limit": "200", "offset": "200"})
        self.assertEqual(status, 200, body)
        self.assertEqual((body["data"]["total"], len(body["data"]["items"]), body["data"]["next_offset"]), (315, 115, None))
        for query in ({"list": "nieznana", "since": SINCE, "until": UNTIL}, {"list": "acts_published", "since": SINCE},
                      {"list": "acts_published", "since": SINCE, "until": "2026-02-30T00:00:00Z"}):
            with self.subTest(query=query):
                self.assertEqual(api.get(PREFIX + "/editorial/brief/list", query)[0], 400)


class WindowIsHalfOpenAndConsistent(Base):
    """GI-051: okno wydań (since, until] jak newsroom.edition_window, jeden spójny odczyt; zapis równoległy nie wchodzi w połowie."""

    def change(self, at: str, entity: str, db: sqlite3.Connection | None = None) -> None:
        connection = db or self.store.db
        connection.execute("INSERT INTO changes(detected_at,run_id,source_id,kind,entity_kind,entity_id,record_type,title,"
                           "detail_json) VALUES (?, 'r', 'sejm-votings', 'NEW', 'record', ?, 'sejm_voting', ?, '{}')",
                           (at, entity, entity))
        if db is not None:
            db.commit()

    def test_boundary_belongs_to_exactly_one_edition(self) -> None:
        stamps = {"na-poprzedniej-granicy": SINCE, "tuz-po-poprzedniej": "2026-12-16T18:45:01Z", "tuz-przed": "2026-12-17T18:44:59Z",
                  "na-granicy": UNTIL, "po": "2026-12-17T18:45:01Z"}
        for entity, at in stamps.items():
            self.change(at, entity)
        editions = [("2026-12-15T18:45:00Z", NOW - timedelta(days=1)), (SINCE, NOW), (UNTIL, NOW + timedelta(days=1))]
        seen = []
        for since, now in editions:
            brief = self.brief(since=since, now=now)
            self.assertEqual(brief["counts"]["changes_in_window"], brief["counts"]["changes_in_window_total"])
            seen.append(brief["counts"]["changes_in_window"])
        self.assertEqual(seen, [1, 3, 1])                   # każda zmiana w dokładnie jednym wydaniu, granica w kończącym się
        self.assertEqual(sum(seen), len(stamps))

    def series_change(self, at: str, entity: str, db: sqlite3.Connection) -> None:
        db.execute("INSERT INTO changes(detected_at,run_id,source_id,kind,entity_kind,entity_id,record_type,title,detail_json) "
                   "VALUES (?, 'r', 'nbp-rates', 'OBSERVATION_NEW', 'series', ?, NULL, ?, '{}')", (at, entity, entity))
        db.commit()

    def test_a_concurrent_write_is_not_half_read(self) -> None:
        self.change("2026-12-17T10:00:00Z", "przed")
        self.series_change("2026-12-17T10:00:00Z", "seria-przed", self.store.db)
        other = sqlite3.connect(self.path)
        self.addCleanup(other.close)
        real = self.store.changes
        calls = []

        def changes_then_write(**kwargs):
            rows = real(**kwargs)
            if not calls:          # w trakcie budowy (po odczycie zmian rekordów): inny proces zapisuje rekord i szereg
                self.change("2026-12-17T11:00:00Z", "rownolegle-rekord", other)
                self.series_change("2026-12-17T11:00:01Z", "rownolegle-seria", other)
            calls.append(kwargs)
            return rows
        with mock.patch.object(self.store, "changes", side_effect=changes_then_write):
            brief = self.brief()
        # jeden spójny odczyt: ani zmiana rekordu (czytana przed zapisem), ani zmiana szeregu (czytana po nim)
        self.assertEqual((brief["counts"]["changes_in_window"], brief["counts"]["changes_in_window_total"]), (2, 2))
        self.assertFalse(brief["truncated"])
        again = self.brief()
        self.assertEqual(again["counts"]["changes_in_window"], 4)       # zapis zakończony przed odczytem: cały

    def test_a_run_writing_at_the_cutoff_is_named(self) -> None:
        self.store.start_run(run_id="run-trwa", source_id="sejm-votings", trigger="schedule", correlation_id="c",
                             now="2026-12-17T18:40:00Z", app_version="t", parser_version="1")
        what = [entry["what"] for entry in self.brief()["needs_verification"]]
        self.assertIn("Przebieg źródła sejm-votings trwał w chwili zamknięcia pakietu", what)

    def test_rebuild_of_a_pinned_copy_is_identical(self) -> None:
        self.change("2026-12-17T10:00:00Z", "a")
        self.put(act(1))
        first, second = self.brief(), self.brief()
        self.assertEqual(json.dumps(first, sort_keys=True), json.dumps(second, sort_keys=True))
        self.assertFalse(self.store.db.in_transaction)       # odczyt zamknięty, magazyn wolny dla zapisu

    def test_inside_a_callers_transaction_nothing_is_closed(self) -> None:
        self.store.db.execute("BEGIN")
        self.brief()
        self.assertTrue(self.store.db.in_transaction)
        self.store.db.execute("ROLLBACK")


class PlansNeedEvidence(Base):
    """GI-052: plan znika z terminów tylko po wiarygodnym dowodzie; brief i API mówią to samo."""

    def listing(self, status: str, at: str, *records: Record) -> None:
        run_id = "run-%s-%s" % (status, at)
        self.store.start_run(run_id=run_id, source_id="sejm-proceedings", trigger="schedule", correlation_id="c", now=at,
                             app_version="t", parser_version="1")
        self.put(*records, now=at)
        self.store.finish_run(run_id, now=at, status=status, duration_ms=1, counters={}, error_code=None,
                              error_detail=None, notes={})

    def sitting(self, number: int, day: str) -> Record:
        canonical = "sejm:10:proceeding:%s" % (number or "PLANNED-" + day)
        return Record(canonical, "sejm_sitting", "sejm-proceedings", canonical,
                      {"number": number, "dates": [day], "agenda": [], "term": 10}, "f" * 64,
                      title="%d. Posiedzenie Sejmu" % number if number else "Planowane posiedzenie Sejmu",
                      occurred_at=day, effective_from=day, effective_to=day, status="NUMBERED" if number else "PLANNED",
                      document_url="https://www.sejm.gov.pl/posiedzenie/%s" % canonical.rsplit(":", 1)[1])

    def ahead(self) -> list[str]:
        # tożsamość z odnośnika (pole canonical_id w terminach jest nowe — ta sama asercja działa na starym kodzie)
        brief = ["sejm:10:proceeding:" + e["official_url"].rsplit("/", 1)[1] for e in self.brief()["dates_ahead"]
                 if e["kind"] == "Posiedzenie Sejmu"]
        status, body = Api(self.path, ADAPTERS, now=lambda: NOW).get(PREFIX + "/calendar", {"from": "2026-12-18", "to": "2026-12-31"})
        self.assertEqual(status, 200)
        api = [e["canonical_id"] for e in body["data"]["entries"] if e["kind"] == "SEJM_SITTING"]
        self.assertEqual(sorted(brief), sorted(api))         # jedno kryterium w briefie i API
        return sorted(brief)

    def test_sequence(self) -> None:
        plan = self.sitting(0, "2026-12-22")
        self.listing("OK", "2026-12-15T10:00:00Z", plan)
        self.assertEqual(self.ahead(), [plan.canonical_id])
        self.listing("OK_NO_CHANGE", "2026-12-16T10:00:00Z")              # pełna, pusta lista: brak dowodu odwołania
        self.assertEqual(self.ahead(), [plan.canonical_id])
        other = self.sitting(50, "2026-12-29")
        self.listing("PARTIAL", "2026-12-17T10:00:00Z", other)             # przebieg niepełny nie jest dowodem
        self.assertEqual(self.ahead(), sorted([plan.canonical_id, other.canonical_id]))
        numbered = self.sitting(49, "2026-12-22")
        self.listing("OK", "2026-12-17T12:00:00Z", numbered, other)         # pełna lista bez planu: plan dostał numer
        self.assertEqual(self.ahead(), [numbered.canonical_id, other.canonical_id])
        moved = self.sitting(50, "2026-12-30")                          # ten sam rekord, późniejszy termin
        self.listing("OK", "2026-12-17T14:00:00Z", numbered, moved)
        self.assertEqual(self.ahead(), [numbered.canonical_id, other.canonical_id])
        self.assertEqual(self.store.record(other.canonical_id)["effective_from"], "2026-12-30")
        self.assertIsNotNone(self.store.record(plan.canonical_id))      # historia zostaje w magazynie

    def test_a_failed_run_is_no_evidence(self) -> None:
        plan = self.sitting(0, "2026-12-22")
        self.listing("OK", "2026-12-15T10:00:00Z", plan)
        self.listing("FAILED_SOURCE_UNAVAILABLE", "2026-12-17T10:00:00Z", self.sitting(51, "2026-12-29"))
        self.assertIn(plan.canonical_id, self.ahead())

    def test_a_committee_day_not_fetched_again_keeps_its_entries(self) -> None:
        self.put(committee("2026-12-30", 1), now="2026-12-15T10:00:00Z")      # dzień poza oknem kolejnych odczytów
        self.put(committee("2026-12-19", 2), now="2026-12-17T10:00:00Z")
        urls = [e["official_url"] for e in self.brief()["dates_ahead"] if e["kind"].startswith("Posiedzenie komisji")]
        self.assertEqual(len(urls), 2)


class IncompleteValidationIsCounted(Base):
    """GI-053: pierwsze 50 rekordów z niepełną walidacją, prawdziwy licznik i pełna lista stronami."""

    def setUp(self) -> None:
        super().setUp()
        self.put(*[act(n) for n in range(100)], now="2026-12-17T10:00:00Z")
        self.put(*[act(200 + n) for n in range(7)], now="2026-12-17T10:00:00Z")
        self.store.db.execute("UPDATE records SET validation_status='PARTIAL' WHERE canonical_id < 'eli:DU/2026/52'")

    def test_cut_count_and_recovery(self) -> None:
        brief = self.brief()
        listed = [e for e in brief["needs_verification"] if e["what"].startswith("Rekord z niepełną walidacją")]
        self.assertEqual(len(listed), 50)
        self.assertIn({"list": "rekordy z niepełną walidacją", "shown": 50, "total": 100, "name": "needs_validation"},
                      brief["lists_cut"])
        ids = [item["canonical_id"] for item in self.pages("needs_validation", size=30)]
        self.assertEqual(len(ids), 100)
        self.assertEqual(len(set(ids)), 100)
        self.assertEqual(sorted(ids), sorted(r[0] for r in self.store.db.execute(
            "SELECT canonical_id FROM records WHERE validation_status!='VALID'")))
        self.assertTrue(all(item["validation_status"] != "VALID" for item in self.pages("needs_validation")))

    def test_fifty_one_records(self) -> None:
        self.store.db.execute("UPDATE records SET validation_status='VALID' WHERE canonical_id >= 'eli:DU/2026/5051'")
        self.store.db.execute("UPDATE records SET validation_status='PARTIAL' WHERE canonical_id IN ('eli:DU/2026/5050')")
        brief = self.brief()
        self.assertIn({"list": "rekordy z niepełną walidacją", "shown": 50, "total": 51, "name": "needs_validation"},
                      brief["lists_cut"])


class DatesAheadKeepTheirIdentity(Base):
    """GI-054: różne wydarzenia o tej samej dacie, rodzaju i tytule zostają osobno, z własnymi odnośnikami."""

    def test_same_title_different_records(self) -> None:
        self.put(committee("2026-12-19", 1, "Rozpatrzenie petycji", "PET"), committee("2026-12-19", 1, "Rozpatrzenie petycji", "PET2"),
                 act(1, published="2026-11-01", effective="2026-12-21", title="Rozporządzenie w sprawie opłat"),
                 act(2, published="2026-11-01", effective="2026-12-21", title="Rozporządzenie w sprawie opłat"))
        for series_id, name, indicator in (("gus:a", "Inflacja", None), ("gus:b", "Inflacja", None),
                                           ("gus:c", "Produkcja", "IP"), ("gus:d", "Produkcja", "IPX")):
            self.store.put_series(Series(series_id, "gus-dbw-indicators", series_id, name, "%", "M", "PL", "LEVEL",
                                         "https://stat.gov.pl/" + series_id,
                                         metadata={"next_update": "2026-12-22", **({"indicator_key": indicator} if indicator else {})}),
                                  now="2026-12-17T10:00:00Z", parser_version="1", rights_ref="fixture")
        ahead = self.brief()["dates_ahead"]
        committees = [e for e in ahead if e["kind"].startswith("Posiedzenie komisji")]
        self.assertEqual(len(committees), 2)
        self.assertEqual(len({e["official_url"] for e in committees}), 2)
        acts = [e for e in ahead if e["kind"] == "Wejście aktu w życie"]
        self.assertEqual(sorted(e["official_url"] for e in acts),
                         ["https://dziennikustaw.gov.pl/DU/2026/5001", "https://dziennikustaw.gov.pl/DU/2026/5002"])
        releases = sorted(e["official_url"].rsplit("/", 1)[1] for e in ahead if e["kind"] == "Publikacja danych GUS")
        self.assertEqual(releases, ["gus:a", "gus:c", "gus:d"])          # ta sama nazwa i źródło = ta sama publikacja
        markdown = briefing.render_markdown(self.brief())
        for url in ("https://dziennikustaw.gov.pl/DU/2026/5001", "https://dziennikustaw.gov.pl/DU/2026/5002"):
            self.assertIn(url, markdown)
        self.assertEqual(len(ahead), len({e["canonical_id"] for e in ahead}))


if __name__ == "__main__":
    unittest.main()
