"""GI-I14 (audyt A–D): stan źródła i świeżość dla zamkniętego wydania liczone na chwilę cutoffu, późniejszy stan bieżący
osobno. Rozszerzenie GI-I14/GI-068/R10-R4-01 (bez nowego ID): wykaz luk zaczyna od całej skonfigurowanej populacji
źródeł, a nie od wierszy tabeli stanu.

Przed poprawką plan wydania oceniał świeżość według stanu źródła i zegara w chwili BUDOWY: awaria źródła kilka minut po
cutoffie zamieniała zweryfikowane zdarzenie w NEEDS_CHECK, powrót źródła po cutoffie weryfikował zdarzenie ze źródła
niedostępnego w chwili zamknięcia, potwierdzenia niezależne zależały od godziny przebudowy, a cytowanie podawało datę
dostępu spoza okna. Ten sam pakiet liczył luki źródeł na chwilę cutoffu, więc mógł zawierać dwie sprzeczne oceny.

Bez sieci: magazyn TEST_FIXTURE, źródła-fixture, kontrolowany zegar, fikcyjne przebiegi przed granicą i po niej.
python -m unittest discover -s tests -p test_claude_r42_stan_na_cutoff_20261221.py -v"""
from __future__ import annotations

import io
import json
import sqlite3
import sys
import unittest
from contextlib import closing, redirect_stdout
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "tests"))

from gi_sources import newsroom  # noqa: E402
from gi_sources.adapters.sejm import SejmVotings  # noqa: E402
from gi_sources.registry import build_adapters  # noqa: E402
from gi_sources.runner import MAX_FAILURE_BACKOFF_SECONDS  # noqa: E402
from gi_sources.store import Link, Observation, Record, Series, SourceStore, utc_text  # noqa: E402
import gi_editorial_handoff  # noqa: E402
from test_claude_v51_newsroom_20261220 import NOW, UNTIL, Base, source  # noqa: E402

LATER = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)      # przebudowa tego samego wydania następnego dnia
BEFORE, AFTER = "2026-12-17T19:30:00Z", "2026-12-17T19:50:00Z"   # 15 min przed cutoffem 19:45Z i 5 min po nim
OLD = "2026-12-16T01:00:00Z"                                      # starsze niż okno świeżości fixture (6 h)


class Runs(Base):
    """Przebiegi zapisane tak jak w runnerze: finish_run i update_state_after_run z tym samym czasem zakończenia."""

    def run_(self, source_id: str, at: str, status: str) -> None:
        run_id = "%s@%s" % (source_id, at)
        self.store.start_run(run_id=run_id, source_id=source_id, trigger="schedule", correlation_id="c", now=at,
                             app_version="t", parser_version="1")
        self.store.finish_run(run_id, now=at, status=status, duration_ms=1, counters={}, error_code=None, error_detail=None,
                              notes={})
        success = status in ("OK", "OK_NO_CHANGE", "PARTIAL")
        self.store.update_state_after_run(source_id, status=status, now=at, success=success, changed=False, next_due_at=at,
                                          backoff_until=None if success else "2026-12-17T21:00:00Z")

    def feed_at(self, now: datetime) -> dict:
        return newsroom.build_feed(self.store, self.adapters, edition=date(2026, 12, 17), now=now)

    def later(self, feed: dict) -> dict:
        return {entry["source_id"]: entry for entry in feed["source_state_after_cutoff"]}


class StoreStateAtAMoment(Runs):
    """SourceStore.source_state_at: ostatni sukces, pełny sukces i status ostatniego zakończonego przebiegu do chwili `at`."""

    def test_failure_after_the_moment_is_not_seen_then(self) -> None:
        self.run_("src-a", BEFORE, "OK")
        self.run_("src-a", AFTER, "FAILED_SOURCE_UNAVAILABLE")
        then = self.store.source_state_at("src-a", UNTIL)
        self.assertEqual((then["last_status"], then["last_success_at"], then["last_full_success_at"], then["backoff_until"]),
                         ("OK", BEFORE, BEFORE, None))
        self.assertEqual(self.store.source_state("src-a")["last_status"], "FAILED_SOURCE_UNAVAILABLE")   # stan bieżący bez zmian

    def test_recovery_after_the_moment_is_not_seen_then(self) -> None:
        self.run_("src-a", OLD, "OK")
        self.run_("src-a", "2026-12-17T19:00:00Z", "FAILED_SOURCE_UNAVAILABLE")
        self.run_("src-a", AFTER, "OK")
        then = self.store.source_state_at("src-a", UNTIL)
        self.assertEqual((then["last_status"], then["last_success_at"]), ("FAILED_SOURCE_UNAVAILABLE", OLD))

    def test_partial_is_success_but_not_full_success(self) -> None:
        self.run_("src-a", OLD, "OK")
        self.run_("src-a", BEFORE, "PARTIAL")
        then = self.store.source_state_at("src-a", UNTIL)
        self.assertEqual((then["last_status"], then["last_success_at"], then["last_full_success_at"]), ("PARTIAL", BEFORE, OLD))

    def test_only_runs_after_the_moment_mean_nothing_known_then(self) -> None:
        self.store.ensure_source("src-new", 900)
        self.run_("src-new", AFTER, "OK")
        then = self.store.source_state_at("src-new", UNTIL)
        self.assertEqual((then["last_status"], then["last_success_at"], then["last_full_success_at"]), (None, None, None))

    def test_state_without_run_history_is_used_only_up_to_the_moment(self) -> None:
        # Base.ready(): stan zapisany bez przebiegów (sukces 19:30Z) — jak stan starszy niż historia przebiegów.
        then = self.store.source_state_at("src-a", UNTIL)
        self.assertEqual((then["last_status"], then["last_success_at"]), ("OK", BEFORE))
        earlier = self.store.source_state_at("src-a", "2026-12-17T19:00:00Z")
        self.assertIsNone(earlier["last_success_at"])

    def test_all_sources_at_once_match_one_by_one(self) -> None:
        self.run_("src-a", BEFORE, "OK")
        self.run_("src-a", AFTER, "FAILED_SOURCE_UNAVAILABLE")
        self.assertEqual(self.store.source_states_at(UNTIL), [self.store.source_state_at("src-a", UNTIL)])


class EditionJudgedAtItsCutoff(Runs):
    """build_feed: weryfikacja wydania według stanu źródeł na cutoff; stan późniejszy osobno, w source_state_after_cutoff."""

    def test_failure_after_cutoff_keeps_the_event_verified(self) -> None:
        self.run_("src-a", BEFORE, "OK")
        self.run_("src-a", AFTER, "FAILED_SOURCE_UNAVAILABLE")
        self.put(self.press("p:src-a:1"))
        feed = self.feed_at(NOW)
        self.assertEqual(self.event(feed, "p:src-a:1")["verification"]["status"], "VERIFIED_OFFICIAL_SOURCE")
        self.assertEqual(self.later(feed)["src-a"], {"source_id": "src-a", "at_cutoff": "FRESH", "current": "UNAVAILABLE",
                                                     "current_status": "FAILED_SOURCE_UNAVAILABLE", "current_last_success_at": BEFORE})

    def test_recovery_after_cutoff_does_not_verify_the_event(self) -> None:
        self.run_("src-a", OLD, "OK")
        self.run_("src-a", "2026-12-17T19:00:00Z", "FAILED_SOURCE_UNAVAILABLE")
        self.run_("src-a", AFTER, "OK")
        self.put(self.press("p:src-a:1"))
        feed = self.feed_at(NOW)
        verification = self.event(feed, "p:src-a:1")["verification"]
        self.assertEqual((verification["status"], verification["missing"]), ("NEEDS_CHECK", ["source_fresh"]))
        self.assertEqual(self.later(feed)["src-a"]["at_cutoff"], "UNAVAILABLE")
        self.assertEqual(self.later(feed)["src-a"]["current"], "FRESH")

    def test_rebuild_next_day_gives_the_same_edition(self) -> None:
        self.run_("src-a", BEFORE, "OK")
        self.put(self.press("p:src-a:1"))
        first = self.feed_at(NOW)
        self.run_("src-a", "2026-12-17T23:00:00Z", "FAILED_SOURCE_UNAVAILABLE")
        second = self.feed_at(LATER)
        for key in ("cases", "events", "edition_plan", "statistics", "portal_projection"):
            self.assertEqual(first[key], second[key], key)
        self.assertEqual(self.event(second, "p:src-a:1")["verification"]["status"], "VERIFIED_OFFICIAL_SOURCE")
        self.assertEqual(self.later(first), {})                     # 9 min po cutoffie: bez zmian stanu
        self.assertEqual(self.later(second)["src-a"]["current"], "UNAVAILABLE")

    def test_open_plan_has_no_after_cutoff_section(self) -> None:
        self.run_("src-a", BEFORE, "OK")
        self.put(self.press("p:src-a:1"))
        feed = self.feed_at(datetime(2026, 12, 17, 19, 40, tzinfo=timezone.utc))
        self.assertEqual(feed["plan_status"], "OPEN_BEFORE_CUTOFF")
        self.assertEqual(feed["source_state_after_cutoff"], [])
        self.assertEqual(self.event(feed, "p:src-a:1")["verification"]["status"], "VERIFIED_OFFICIAL_SOURCE")


class ConfirmationJudgedAtCutoff(Runs):
    """GI-062 + GI-I14: niezależne potwierdzenie liczy się według świeżości źródła potwierdzającego w chwili cutoffu."""

    SOURCES = ("src-a", "src-g")

    def setUp(self) -> None:
        super().setUp()
        self.run_("src-a", BEFORE, "OK")
        self.put(self.press("p:src-a:1"))
        self.put(self.press("p:src-g:niezalezny", source_id="src-g"), at="2026-12-16T10:00:00Z")
        self.store.put_link(Link("p:src-a:1", "SAME_EVENT_AS", "p:src-g:niezalezny", {"rule": "fixture"},
                                 status="CANDIDATE_BY_PROXIMITY"), source_id="fixture", now="2026-12-17T10:30:00Z")

    def verification(self) -> tuple:
        found = self.event(self.feed_at(NOW), "p:src-a:1")["verification"]
        return found["status"], found["confirmations"]

    def test_confirming_source_failing_after_cutoff_still_confirms(self) -> None:
        self.run_("src-g", BEFORE, "OK")
        self.run_("src-g", AFTER, "FAILED_SOURCE_UNAVAILABLE")
        self.assertEqual(self.verification(), ("VERIFIED_CROSS_SOURCE", 1))

    def test_confirming_source_recovering_after_cutoff_does_not_confirm(self) -> None:
        self.run_("src-g", OLD, "OK")
        self.run_("src-g", AFTER, "OK")
        self.assertEqual(self.verification(), ("VERIFIED_OFFICIAL_SOURCE", 0))


class CitationAccessDate(Runs):
    """Cytowanie z dniem dostępu (np. WHO) podaje pobranie znane na cutoff, nie późniejsze."""

    def setUp(self) -> None:
        super().setUp()
        adapter = self.adapters["src-a"]
        adapter.cite = lambda accessed=None: "Źródło src-a (dostęp %s)" % accessed
        series_id = "src-a:wskaznik:PL"
        self.store.put_series(Series(series_id, "src-a", series_id, "Wskaźnik — PL", "% r/r", "M", "PL", "RATE",
                                     "https://src-a.gov.pl/wskaznik"), now="2026-12-15T10:00:00Z", parser_version="1",
                              rights_ref="fixture")
        self.store.put_observation(Observation(series_id, "2026-10", "2026-10-01", "2026-10-31", "4.0", "a" * 64),
                                   run_id="fixture", now="2026-12-15T10:00:00Z")
        self.store.put_observation(Observation(series_id, "2026-11", "2026-11-01", "2026-11-30", "3.7", "a" * 64),
                                   run_id="fixture", now="2026-12-17T10:00:00Z")
        self.store.add_change(now="2026-12-17T10:00:00Z", run_id="fixture", source_id="src-a", kind="OBSERVATION_NEW",
                              entity_kind="series", entity_id=series_id, record_type=None, title=None,
                              detail={"period_start": "2026-11-01"})

    def test_access_date_is_the_last_success_known_at_cutoff(self) -> None:
        self.run_("src-a", BEFORE, "OK")
        self.run_("src-a", AFTER, "OK")
        releases = self.feed_at(NOW)["statistics"]["releases"]
        self.assertEqual([item["source"] for item in releases], ["Źródło src-a (dostęp %s)" % BEFORE])


class PackageGapsAtCutoffForTheWholePopulation(unittest.TestCase):
    """Wykaz luk pakietu lokalnego (gi_editorial_handoff.source_gaps): stan na cutoff i wszystkie skonfigurowane źródła."""

    CUTOFF = "2026-12-17T19:45:00Z"

    def setUp(self) -> None:
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.path = self.directory / "store.sqlite3"
        self.store = SourceStore(self.path, data_nature="TEST_FIXTURE")
        self.addCleanup(self.store.close)
        self.source = SejmVotings.source_id
        limit = SejmVotings.schedule.freshness_seconds
        self.recent = (datetime(2026, 12, 17, 19, 45, tzinfo=timezone.utc) - timedelta(seconds=limit // 4)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def run_(self, at: str, status: str) -> None:
        Runs.run_(self, self.source, at, status)

    def gaps(self) -> dict:
        data = self.directory / "gi" / "data"
        data.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as src, closing(sqlite3.connect(data / "gi_sources.sqlite3")) as dst:
            src.backup(dst)
        with patch.object(gi_editorial_handoff, "GI_CODE", self.directory / "gi" / "code"):
            return {g["source_id"]: g for g in gi_editorial_handoff.source_gaps(self.CUTOFF)}

    def test_failure_after_cutoff_is_not_a_gap_at_cutoff(self) -> None:
        self.store.ensure_source(self.source, 900)
        self.run_(self.recent, "OK")
        self.run_(AFTER, "FAILED_SOURCE_UNAVAILABLE")
        self.assertNotIn(self.source, self.gaps())

    def test_failure_at_cutoff_stays_a_gap_after_recovery(self) -> None:
        self.store.ensure_source(self.source, 900)
        self.run_(self.recent, "OK")
        self.run_("2026-12-17T19:40:00Z", "FAILED_SOURCE_UNAVAILABLE")
        self.run_(AFTER, "OK")
        gap = self.gaps()[self.source]
        self.assertEqual((gap["last_status"], gap["last_success_at"]), ("FAILED_SOURCE_UNAVAILABLE", self.recent))

    def test_configured_source_without_a_state_row_is_a_gap(self) -> None:
        self.store.ensure_source(self.source, 900)
        self.run_(self.recent, "OK")
        gaps = self.gaps()
        missing = sorted(set(build_adapters()) - {self.source})
        self.assertEqual(sorted(gaps), missing)
        self.assertTrue(all(gaps[sid]["last_success_at"] is None and gaps[sid]["last_status"] is None for sid in missing))

    def test_disabled_source_is_not_a_gap(self) -> None:
        self.store.ensure_source(self.source, 900, enabled=False)
        self.assertNotIn(self.source, self.gaps())

    def test_a_slowed_source_is_late_only_after_its_own_interval(self) -> None:
        # Właściciel wydłużył odstęp do tygodnia: próg jak w ocenie wydania (runner.freshness_limit), nie surowy próg adaptera.
        cutoff, limit = datetime(2026, 12, 17, 19, 45, tzinfo=timezone.utc), 7 * 86400 + MAX_FAILURE_BACKOFF_SECONDS
        self.store.ensure_source(self.source, 900)
        self.store.configure_source(self.source, interval_seconds=7 * 86400)
        for late, gap in ((1, True), (0, False)):
            self.run_(utc_text(cutoff - timedelta(seconds=limit + late)), "OK")
            self.assertEqual(self.source in self.gaps(), gap, late)


def _load_build():
    import importlib.util
    spec = importlib.util.spec_from_file_location("build_cloud_r42_stan", ROOT / "tools" / "Build-CloudGiPackage.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


build_cloud = _load_build()


class CloudPackageGapsForTheWholePopulation(unittest.TestCase):
    """Build-CloudGiPackage: wykaz luk od całej populacji skonfigurowanych źródeł; stan na cutoff; feed i luki zgodne."""

    def build(self, prepare) -> tuple[dict, str]:
        from CloudGiWindow import planned_window
        day = date(2026, 12, 17)
        _, cutoff = planned_window(day)
        now = (cutoff + timedelta(minutes=9)).astimezone(timezone.utc)

        class Clock(build_cloud.datetime):
            @classmethod
            def now(cls, tz=None):
                return now.astimezone(tz)

        with TemporaryDirectory() as temp:
            temp = Path(temp)
            with closing(SourceStore(temp / "kv.sqlite3")) as store:
                prepare(store, cutoff.astimezone(timezone.utc))
            load = Mock(return_value=({"generation": 7, "at": now.strftime("%Y-%m-%dT%H:%M:%SZ")}, (temp / "kv.sqlite3").read_bytes()))
            argv = ["Build-CloudGiPackage.py", "--date", day.isoformat(), "--planned-window", "--out", str(temp / "out"),
                    "--repo", str(ROOT), "--tools", str(ROOT / "tools")]
            with patch.object(sys, "argv", argv), patch.object(sys, "path", list(sys.path)), \
                    patch.object(build_cloud, "datetime", Clock), patch.object(build_cloud, "load_consistent", load), \
                    patch("runner.kv.KV.from_env", return_value="kv"), redirect_stdout(io.StringIO()):
                build_cloud.main()
            parts = {path.name: path.read_bytes() for path in (temp / "out").iterdir()}
        return json.loads(parts["GI_PAKIET.json"]), parts["GI_PAKIET.md"].decode()

    def test_population_and_moment(self) -> None:
        adapters = build_adapters()
        first, third = sorted(adapters)[:2]

        def prepare(store: SourceStore, cutoff: datetime) -> None:
            stamp = lambda moment: moment.strftime("%Y-%m-%dT%H:%M:%SZ")   # noqa: E731
            for sid in adapters:
                if sid == third:
                    continue                                   # skonfigurowane, bez wiersza stanu
                store.ensure_source(sid, 900)
                for offset, status in ((-10, "OK"), (5, "FAILED_SOURCE_UNAVAILABLE" if sid == first else "OK")):
                    at = stamp(cutoff + timedelta(minutes=offset))
                    run_id = "%s@%s" % (sid, at)
                    store.start_run(run_id=run_id, source_id=sid, trigger="schedule", correlation_id="c", now=at,
                                    app_version="t", parser_version="1")
                    store.finish_run(run_id, now=at, status=status, duration_ms=1, counters={}, error_code=None,
                                     error_detail=None, notes={})
                    store.update_state_after_run(sid, status=status, now=at, success=status == "OK", changed=False,
                                                 next_due_at=at, backoff_until=None)

        package, md = self.build(prepare)
        self.assertEqual([gap["source_id"] for gap in package["source_gaps"]], [third])   # awaria po cutoffie ≠ luka
        self.assertEqual((package["source_gaps"][0]["last_success_at"], package["source_gaps"][0]["last_status"]), (None, None))
        self.assertIn("`%s`" % third, md)
        self.assertEqual([entry["source_id"] for entry in package["source_state_after_cutoff"]], [first])

    def test_a_slowed_source_is_judged_as_in_the_plan(self) -> None:
        # Odstęp ustawiony na dobę: próg to 30 h. Lista luk liczyła surowy próg adaptera (6 h), więc ta sama pozycja była
        # w pakiecie zweryfikowana, a jej źródło stało na liście luk.
        adapters, slow, late = build_adapters(), "noaa-swpc-geomagnetic", "fcdo-advice-updates"

        def prepare(store: SourceStore, cutoff: datetime) -> None:
            for sid in adapters:
                store.ensure_source(sid, adapters[sid].schedule.interval_seconds)
                if sid in (slow, late):
                    store.configure_source(sid, interval_seconds=86400)
                Runs.run_(SimpleNamespace(store=store), sid, utc_text(cutoff - timedelta(hours={slow: 10, late: 31}.get(sid, 0))), "OK")
            at = utc_text(cutoff - timedelta(hours=10))
            store.record_fetch(run_id="fixture", source_id=slow, url="https://services.swpc.noaa.gov/", requested_at=at, attempt=1,
                               status=200, outcome="OK", byte_length=1, elapsed_ms=1, response_sha256="a" * 64, etag=None, last_modified=None)
            store.put_record(Record("noaa:fixture:1", "noaa_geomagnetic_bulletin", slow, "1", {"code": "WARK05", "serial": 1}, "a" * 64,
                                    title="Ostrzeżenie", occurred_at=at, document_url="https://www.swpc.noaa.gov/1"),
                             run_id="fixture", now=at, parser_version="1", rights_ref="fixture")

        package, _ = self.build(prepare)
        self.assertEqual([event["verification"] for event in package["events"]], ["VERIFIED_OFFICIAL_SOURCE"])
        self.assertEqual([gap["source_id"] for gap in package["source_gaps"]], [late])


if __name__ == "__main__":
    unittest.main()
