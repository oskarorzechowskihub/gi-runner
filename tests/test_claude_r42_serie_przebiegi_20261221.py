"""V51 r42 GI-I06: kilka przebiegów jednej serii w oknie wydania — nowy okres i uzupełnienie starego rozdzielone.

Każdy przebieg zapisuje jedną zmianę OBSERVATION_NEW na serię (z najnowszym okresem, jaki przyniósł). W oknie liczyła się
tylko pierwsza z nich (`seen` po (rodzaj, seria)): gdy wcześniejszy przebieg uzupełnił stary okres, a późniejszy przyniósł
nowy, nowy odczyt trafiał do uzupełnień i znikał z wydania; w odwrotnej kolejności uzupełnienie nie było policzone.
Wynik ma nie zależeć od kolejności ani liczby przebiegów.

Bez sieci: magazyn tymczasowy (TEST_FIXTURE), fikcyjne serie, kontrolowany zegar (NOW 17 XII 19:54Z, cutoff 19:45Z).
python3 -m unittest discover -s tests -p test_claude_r42_serie_przebiegi_20261221.py -v"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from gi_sources.store import Observation, Series  # noqa: E402
from test_claude_v51_newsroom_20261220 import Base  # noqa: E402

SERIES = "fixture:rate:PL"
FIRST = "2026-12-01T10:00:00Z"
MORNING, NOON, AFTER_CUTOFF = "2026-12-17T08:00:00Z", "2026-12-17T12:00:00Z", "2026-12-17T20:00:00Z"
PERIODS = {"2026-03": ("2026-03-01", "2026-03-31"), "2026-09": ("2026-09-01", "2026-09-30"),
           "2026-10": ("2026-10-01", "2026-10-31"), "2026-11": ("2026-11-01", "2026-11-30")}


class RunsBase(Base):
    def setUp(self) -> None:
        super().setUp()
        series = Series(SERIES, "src-a", SERIES, "Stopa fikcyjna", "%", "M", "PL", "LEVEL", "https://src-a.gov.pl/dane")
        self.store.put_series(series, now=FIRST, parser_version="1", rights_ref="fixture")
        self.observe("2026-09", "12", FIRST)          # znany przed oknem: wyznacza granicę „nowego okresu”
        self.changes: dict[str, int] = {}

    def observe(self, period: str, value: str, at: str) -> None:
        start, end = PERIODS[period]
        self.store.put_observation(Observation(SERIES, period, start, end, value, "a" * 64), run_id="run-" + at, now=at)

    def bring(self, period: str, value: str, at: str) -> None:
        """One run that brought `period` (its change carries that period, as RunContext.flush_series_changes)."""
        self.observe(period, value, at)
        self.store.add_change(now=at, run_id="run-" + at, source_id="src-a", kind="OBSERVATION_NEW", entity_kind="series",
                              entity_id=SERIES, record_type=None, title=None,
                              detail={"period_start": PERIODS[period][0], "value": value})
        self.changes[period] = self.store.db.execute("SELECT MAX(change_id) FROM changes").fetchone()[0]

    def releases(self, feed: dict) -> list[dict]:
        return [r for r in feed["statistics"]["releases"] if r["series_id"] == SERIES]

    def backfilled(self, feed: dict) -> int:
        return feed["statistics"]["older_periods_backfilled"]


class NewPeriodAndBackfillInOneWindow(RunsBase):
    def check_both(self) -> None:
        feed = self.feed()
        found = self.releases(feed)
        self.assertEqual(len(found), 1)
        self.assertEqual((found[0]["period"], found[0]["value"]), ("2026-10", "14"))
        self.assertEqual(found[0]["change_id"], self.changes["2026-10"])   # dowód: przebieg, który przyniósł nowy okres
        self.assertEqual(self.backfilled(feed), 1)

    def test_backfill_first_then_new_period(self) -> None:
        self.bring("2026-03", "7", MORNING)
        self.bring("2026-10", "14", NOON)
        self.check_both()

    def test_new_period_first_then_backfill(self) -> None:
        self.bring("2026-10", "14", MORNING)
        self.bring("2026-03", "7", NOON)
        self.check_both()


class ManyRunsOfOneSeries(RunsBase):
    def test_two_new_periods_give_one_release_of_the_latest(self) -> None:
        self.bring("2026-10", "14", MORNING)
        self.bring("2026-11", "15", NOON)
        feed = self.feed()
        found = self.releases(feed)
        self.assertEqual(len(found), 1)
        self.assertEqual((found[0]["period"], found[0]["previous_period"]), ("2026-11", "2026-10"))
        self.assertEqual(found[0]["change_id"], self.changes["2026-11"])
        self.assertEqual(self.backfilled(feed), 0)

    def test_only_backfills_give_no_release_and_one_backfilled_series(self) -> None:
        self.bring("2026-03", "7", MORNING)
        self.observe("2026-09", "12", FIRST)       # bez zmiany
        self.bring("2026-03", "8", NOON)              # drugi przebieg poprawia ten sam stary okres
        feed = self.feed()
        self.assertEqual(self.releases(feed), [])
        self.assertEqual(self.backfilled(feed), 1)

    def test_new_period_read_after_the_cutoff_belongs_to_the_next_edition(self) -> None:
        self.bring("2026-03", "7", MORNING)
        self.bring("2026-10", "14", AFTER_CUTOFF)
        feed = self.feed()
        self.assertEqual(self.releases(feed), [])
        self.assertEqual(self.backfilled(feed), 1)


if __name__ == "__main__":
    unittest.main()
