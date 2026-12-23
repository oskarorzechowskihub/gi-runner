"""V51 r48: odczyt serii zapisany przed odcięciem wydania przez przebieg, który kończy się po nim.

Przebieg zapisuje obserwację w chwili odczytu, a jej wpis OBSERVATION_NEW (z wpisów składa się wydanie) dopiero na swoim
końcu, po przerwaniu przy następnym starcie źródła. Dla przebiegu 20:40 → odczyt 20:43 → koniec 20:47 wydanie D nie miało
więc wpisu, a wydanie D+1 uznawało odczyt za znany wcześniej (zapisany przed jego początkiem) i liczyło go jako uzupełnienie
starego okresu: nowy odczyt nie był nowością w żadnym wydaniu. Gdy seria miała w D jeszcze inny wpis, D podawało odczyt,
którego nie zapowiedziało, a D+1 znów liczyło go jako stary.

Oczekiwanie: odczyt jest znany od chwili swojego wpisu. Każdy jest nowością w dokładnie jednym wydaniu, „poprzednia wartość”
to ta z poprzedniego wydania, a przebudowa wydania daje to samo. Korekty i rekordy dostają wpis w chwili zapisu, więc
przebieg przecinający odcięcie dzieli je według godziny (sprawdzone tu dla całej klasy zdarzeń).

Bez sieci: prawdziwe przebiegi (run_source) fikcyjnego źródła, kontrolowany zegar; 20:45 w Warszawie = 19:45Z.
python3 -m unittest discover -s tests -p test_claude_v51_odczyt_przy_odcieciu_20261222.py -v"""
from __future__ import annotations

import sqlite3
import sys
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_claude_review_sources_20261218 as review  # noqa: E402
from gi_sources import newsroom  # noqa: E402
from gi_sources.adapter import Limits, Rights, RunContext, SchedulePolicy, SourceAdapter  # noqa: E402
from gi_sources.briefing import build_brief  # noqa: E402
from gi_sources.store import Observation, Record, Series, parse_utc  # noqa: E402

SOURCE, RATE, PRICES = "fikcyjna-statystyka", "fikcyjna:stopa:PL", "fikcyjna:ceny:PL"
EARLIER, D, NEXT, LATER = (date(2026, 12, day) for day in (1, 17, 18, 19))


def moment(day: date, clock: str) -> datetime:
    return datetime.fromisoformat("%sT%s+00:00" % (day, clock)).astimezone(timezone.utc)


def series(series_id: str = RATE, unit: str = "%"):
    return lambda ctx: ctx.put_series(Series(series_id, SOURCE, series_id, "Seria " + series_id, unit, "M", "PL", "LEVEL",
                                             "https://example.gov.pl/dane", metadata={"dashboard": True}))


def reading(period: str, value: str, series_id: str = RATE):
    return lambda ctx: ctx.put_observation(Observation(series_id, period, period + "-01", period + "-28", value, "a" * 64))


def notice(number: str, title: str, occurred_at: str = "2026-12-17T12:00:00Z"):
    return lambda ctx: ctx.put_record(Record("fikcyjna:" + number, "press_release", SOURCE, number, {"institution": "test"}, "a" * 64,
                                             title=title, occurred_at=occurred_at, document_url="https://example.gov.pl/" + number))


class Scripted(SourceAdapter):
    """Źródło bez zapytań: kolejne zapisy o podanych godzinach, każdy zatwierdzany osobno jak w adapterach statystyk."""
    source_id = title = SOURCE
    allowed_hosts = ("example.gov.pl",)
    rights = Rights(ref="test", attribution="test", terms_url="https://example.gov.pl/", public_projection="ALLOW")
    schedule = SchedulePolicy(interval_seconds=3600, freshness_seconds=86400, partial_retry_seconds=300)
    limits = Limits(minimum_interval_seconds=0.0, max_requests_per_run=1)

    def __init__(self, clock: review.Clock) -> None:
        self.clock, self.steps = clock, []

    def run(self, ctx: RunContext) -> None:
        for at, write in self.steps:
            self.clock.moment = at
            write(ctx)


def killed(_ctx: RunContext) -> None:
    raise KeyboardInterrupt


class CrossingBase(review.StoreCase):
    def setUp(self) -> None:
        super().setUp()
        self.adapter = Scripted(self.clock)
        self.crawl(EARLIER, "10:00:00", ("10:00:10", series()), ("10:00:20", reading("2026-08", "1")),
                   ("10:00:30", reading("2026-09", "2")), end="10:01:00")

    def crawl(self, day: date, start: str, *steps, end: str) -> None:
        """Przebieg źródła: start, zapisy o podanych godzinach (UTC) i koniec."""
        self.clock.moment = moment(day, start)
        self.adapter.steps = [(moment(day, at), write) for at, write in (*steps, (end, lambda ctx: None))]
        self.run_adapter(self.adapter)

    def edition(self, day: date, built: datetime | None = None) -> dict:
        """Co wydanie `day` mówi o serii: nowe odczyty z poprzednią wartością, korekty, liczba uzupełnień i pierwszych importów."""
        feed = newsroom.build_feed(self.store, {SOURCE: self.adapter}, edition=day, now=built or moment(LATER, "22:00"))
        keys = ("period", "value", "previous_period", "previous_value")
        return {"nowe": [tuple(item[key] for key in keys) for item in feed["statistics"]["releases"] if item["series_id"] == RATE],
                "korekty": [(r["period"], r["before"], r["after"]) for item in feed["statistics"]["revisions_not_news"]
                            for r in item["revisions"]],
                "uzupełnienia": feed["statistics"]["older_periods_backfilled"], "pierwszy import": feed["excluded"]["backfill_first_import"]}

    def package(self, day: date) -> list[tuple]:
        """Wskaźnik serii w pakiecie dnia `day` (zbudowanym na odcięcie)."""
        since, until = newsroom.edition_window(day)
        found = build_brief(self.store, {SOURCE: self.adapter}, since=since, now=parse_utc(until))["indicators"]
        return [(i["latest_period"], i["latest_value"], i["previous_period"], i["previous_value"]) for i in found if i["series_id"] == RATE]

    def expect(self, day: date, **changed) -> None:
        self.assertEqual(self.edition(day), {"nowe": [], "korekty": [], "uzupełnienia": 0, "pierwszy import": 0, **changed}, day)


class ReadingAcrossTheCutoff(CrossingBase):
    def test_reading_is_news_of_exactly_one_edition(self) -> None:
        self.crawl(D, "19:40:00", ("19:43:00", reading("2026-10", "3")), end="19:47:00")
        self.crawl(LATER, "12:00:00", ("12:01:00", reading("2026-11", "4")), end="12:02:00")
        october, november = [("2026-10", "3", "2026-09", "2")], [("2026-11", "4", "2026-10", "3")]
        self.expect(D)
        self.expect(NEXT, nowe=october)                                  # przed poprawką: uzupełnienie starego okresu
        self.expect(LATER, nowe=november)
        self.assertEqual([self.package(day) for day in (D, NEXT, LATER)], [[], october, november])

    def test_edition_shows_only_the_reading_it_announces(self) -> None:
        self.crawl(D, "08:00:00", ("08:00:30", reading("2026-10", "3")), end="08:01:00")
        self.crawl(D, "19:40:00", ("19:43:00", reading("2026-11", "4")), end="19:47:00")
        self.expect(D, nowe=[("2026-10", "3", "2026-09", "2")])         # przed poprawką: listopad, którego D nie zapowiada
        self.expect(NEXT, nowe=[("2026-11", "4", "2026-10", "3")])
        self.assertEqual([self.package(day) for day in (D, NEXT)],
                         [[("2026-10", "3", "2026-09", "2")], [("2026-11", "4", "2026-10", "3")]])

    def test_correction_by_the_crossing_run_keeps_its_own_hour(self) -> None:
        self.crawl(D, "19:40:00", ("19:42:00", reading("2026-09", "2.5")), ("19:43:00", reading("2026-10", "3")),
                   ("19:46:00", reading("2026-08", "1.5")), end="19:47:00")
        self.expect(D, korekty=[("2026-09", "2", "2.5")])
        self.expect(NEXT, nowe=[("2026-10", "3", "2026-09", "2.5")], korekty=[("2026-08", "1", "1.5")])
        self.assertEqual([self.package(day) for day in (D, NEXT)],
                         [[("2026-09", "2.5", "2026-08", "1")], [("2026-10", "3", "2026-09", "2.5")]])

    def test_second_of_the_cutoff(self) -> None:
        self.crawl(D, "19:40:00", ("19:43:00", reading("2026-10", "3")), end="19:45:00")
        self.expect(D, nowe=[("2026-10", "3", "2026-09", "2")])         # wpis z samej chwili odcięcia należy jeszcze do D
        self.crawl(D, "19:45:00", ("19:45:00", reading("2026-11", "4")), end="19:45:01")
        self.expect(D, nowe=[("2026-10", "3", "2026-09", "2")])         # przebieg, który wtedy dopiero ruszył, już nie
        self.expect(NEXT, nowe=[("2026-11", "4", "2026-10", "3")])

    def test_older_period_stays_a_backfill(self) -> None:
        self.crawl(D, "19:40:00", ("19:43:00", reading("2026-07", "0.5")), end="19:47:00")
        self.expect(D)
        self.expect(NEXT, **{"uzupełnienia": 1})

    def test_first_import_of_a_series(self) -> None:
        self.crawl(D, "19:40:00", ("19:42:00", series(PRICES)), ("19:43:00", reading("2026-10", "7", PRICES)), end="19:47:00")
        self.expect(D)
        self.expect(NEXT, **{"pierwszy import": 1})                     # przed poprawką: „uzupełnienie starego okresu”

    def test_the_store_leaves_out_an_unannounced_reading_by_itself(self) -> None:
        self.crawl(D, "19:40:00", ("19:43:00", reading("2026-10", "3")), end="19:47:00")
        until = newsroom.edition_window(D)[1]
        known = self.store.latest_observations(RATE, until=until)       # bez `unannounced` od wywołującego
        self.assertEqual([(o["period"], o["value_text"]) for o in known], [("2026-09", "2"), ("2026-08", "1")])
        self.assertEqual(known, self.store.latest_observations(RATE, until=until, unannounced=self.store.unannounced(until)))

    def test_a_correction_after_the_cutoff_is_not_an_unannounced_reading(self) -> None:
        self.crawl(D, "19:40:00", ("19:46:00", reading("2026-09", "2.5")), end="19:47:00")
        self.assertEqual(self.store.unannounced(newsroom.edition_window(D)[1]), {})


class RunWithoutItsEntryAtTheCutoff(CrossingBase):
    """Wpis powstaje później niż na końcu przebiegu: proces zabity albo nieudany zapis samego wpisu."""

    OCTOBER, NOVEMBER = [("2026-10", "3", "2026-09", "2")], [("2026-11", "4", "2026-10", "3")]
    EVENING = ("19:32:00", reading("2026-08", "1.5")), ("19:33:00", reading("2026-11", "4"))

    def setUp(self) -> None:
        super().setUp()
        self.crawl(D, "08:00:00", ("08:00:30", reading("2026-10", "3")), end="08:01:00")

    def check(self) -> None:
        edition = {"nowe": self.OCTOBER, "korekty": [("2026-08", "1", "1.5")]}
        self.expect(D, **edition)                                        # zbudowane, zanim źródło ruszyło znowu
        self.assertEqual(self.package(D), self.OCTOBER)
        self.crawl(NEXT, "09:00:00", end="09:01:00")                     # ten start dopisuje brakujący wpis
        self.expect(D, **edition)                                        # przebudowane po nim: to samo wydanie
        self.assertEqual(self.package(D), self.OCTOBER)
        self.expect(NEXT, nowe=self.NOVEMBER)
        self.assertEqual(self.package(NEXT), self.NOVEMBER)
        self.expect(LATER)

    def test_interrupted_run(self) -> None:
        with self.assertRaises(KeyboardInterrupt):
            self.crawl(D, "19:30:00", *self.EVENING, ("19:34:00", killed), end="19:35:00")
        self.check()

    def test_interrupted_run_that_started_at_the_second_of_the_cutoff(self) -> None:
        with self.assertRaises(KeyboardInterrupt):
            self.crawl(D, "19:45:00", ("19:45:00", reading("2026-11", "4")), ("19:45:01", killed), end="19:45:02")
        self.expect(D, nowe=self.OCTOBER)
        self.assertEqual(self.package(D), self.OCTOBER)

    def test_failed_write_of_the_entry(self) -> None:
        original = self.store.add_change

        def failing(**kwargs):
            if kwargs["kind"] == "OBSERVATION_NEW":
                raise sqlite3.OperationalError("database is locked")
            return original(**kwargs)

        with mock.patch.object(self.store, "add_change", side_effect=failing):
            self.crawl(D, "19:30:00", *self.EVENING, end="19:34:00")
        self.check()

    def test_entry_written_but_run_not_closed(self) -> None:
        with mock.patch.object(self.store, "finish_run", side_effect=sqlite3.OperationalError("disk I/O error")):
            with self.assertRaises(sqlite3.OperationalError):
                self.crawl(D, "19:30:00", ("19:33:00", reading("2026-11", "4")), end="19:34:00")
        self.assertEqual(self.count("SELECT COUNT(*) FROM runs WHERE status='RUNNING'"), 1)
        self.expect(D, nowe=[("2026-11", "4", "2026-10", "3")])          # wpis z 19:34 należy do D, choć przebieg nadal otwarty

    def test_open_run_after_a_crossing_one(self) -> None:
        self.crawl(D, "19:40:00", ("19:43:00", reading("2026-11", "4")), end="19:47:00")
        with self.assertRaises(KeyboardInterrupt):
            self.crawl(NEXT, "09:00:00", ("09:01:00", reading("2026-12", "5")), ("09:02:00", killed), end="09:03:00")
        self.expect(D, nowe=self.OCTOBER)
        self.expect(NEXT, nowe=self.NOVEMBER)


class RecordsOfTheCrossingRun(CrossingBase):
    """Kontrola klasy: rekordy mają wpis w chwili zapisu, więc dzieli je sama godzina (tak było i przed poprawką)."""

    def events(self, day: date) -> list[tuple]:
        feed = newsroom.build_feed(self.store, {SOURCE: self.adapter}, edition=day, now=moment(LATER, "22:00"))
        return sorted((e["canonical_id"].rsplit(":", 1)[1], e["change_kind"], e["title"]) for e in feed["events"])

    def test_new_records_and_corrections_are_in_one_edition_each(self) -> None:
        self.crawl(D, "12:00:00", ("12:01:00", notice("a", "A")), ("12:01:00", notice("b", "B")), end="12:02:00")
        self.crawl(D, "19:40:00", ("19:43:00", notice("a", "A, wersja 2")), ("19:44:00", notice("c", "C")),
                   ("19:46:00", notice("b", "B, wersja 2")), ("19:46:00", notice("d", "D")), end="19:47:00")
        self.assertEqual(self.events(D), [("a", "NEW", "A, wersja 2"), ("a", "REVISED", "A, wersja 2"), ("b", "NEW", "B"), ("c", "NEW", "C")])
        self.assertEqual(self.events(NEXT), [("b", "REVISED", "B, wersja 2"), ("d", "NEW", "D")])
        self.assertEqual(self.events(LATER), [])


if __name__ == "__main__":
    unittest.main()
