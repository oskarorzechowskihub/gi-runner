"""Rytm źródła: odpytywanie według kalendarza źródła — regresje 19 XII 2026 (20 czerwonych cykli, API Sejmu).

19 XII (sobota, dzień po 72. posiedzeniu 17–18 XII; następne 13 I 2027) cykl zakończył się exit 1 dwadzieścia razy, prawie
wyłącznie przez TIMEOUT pierwszego zapytania listowego źródeł Sejmu: sejm-votings 10 razy (w tym 7 po 06:00 czasu
warszawskiego), sejm-legislative-processes 6, sejm-proceedings 4. Serwer zawieszał pojedyncze zapytania (odpowiedzi
udane: p90 ~5 s, porażki: 3 × 20–61 s), więc każde zapytanie niesie ryzyko porażki. Historia 26 XI – 17 XII (baza gen1739):
głosowania zmieniały się wyłącznie w dni posiedzeń (12 z 166 przebiegów), 0 zmian w 509 przebiegach poza nimi, gdzie
wypadło 14 z 17 porażek transportowych; procesy legislacyjne: 0 zmian w 96 przebiegach w soboty i niedziele, 6 porażek.
Odpytywanie co 30 min w dni, w których głosowań być nie może, dokładało tylko czerwonych cykli.

Poprawka: ogólny mechanizm runnera (SchedulePolicy.quiet_interval_seconds + SourceAdapter.quiet, runner.quiet_delay) —
gdy kalendarz źródła wyklucza nowe dane w całym oknie, następne zapytanie po quiet_interval_seconds (3 h) zamiast po
zwykłym odstępie. Głosowania: poza dniami posiedzeń (kalendarz z API Sejmu, źródło sejm-proceedings, i dni głosowań z
indeksu; dzień po posiedzeniu do 06:00). Procesy legislacyjne: dni wolne od pracy (sobota, niedziela, święta ustawowe), bez
dnia posiedzenia. Kalendarz niepewny (brak, starszy niż 2 doby, bez przyszłych dat), zaległa praca źródła, PARTIAL albo
błąd odczytu = zwykły odstęp. Porażka nadal jest porażką: status, kod wyjścia i powiadomienia bez zmian; rytm decyduje tylko
o tym, kiedy źródło zostanie zapytane ponownie. Podsumowanie cyklu: `quiet`.

Bez sieci: skryptowany nadawca, kontrolowany zegar.
"""
from __future__ import annotations

import json
import sys
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

from gi_sources.adapter import Limits, Rights, RunContext, SchedulePolicy, SourceAdapter  # noqa: E402
from gi_sources.adapters.sejm import (SejmLegislation, SejmProceedings, SejmVotings, easter_sunday,  # noqa: E402
                                      poland_day_off)
from gi_sources.runner import BACKOFF_RELEASE_ACTION, Scheduler  # noqa: E402
from gi_sources.store import Record, parse_utc, utc_text  # noqa: E402
from gi_sources.transport import WireResponse  # noqa: E402
from runner import cycle  # noqa: E402
from test_claude_review_sources_20261218 import StoreCase, reply  # noqa: E402

SEJM = r"api\.sejm\.gov\.pl/sejm"
HOUR = 3600
SATURDAY = datetime(2026, 12, 19, 9, 37, tzinfo=timezone.utc)        # 10:37 w Warszawie; porażka głosowań 09:37Z


def at(text: str) -> datetime:
    return parse_utc(text)


def timed_out(_url, _match):
    raise TimeoutError("read timed out")


def sitting(number: int, dates: list[str], current: bool = False) -> dict:
    return {"number": number, "dates": dates, "title": "Posiedzenie Sejmu", "current": current, "agenda": ""}


CALENDAR = [sitting(71, ["2026-12-04"]), sitting(72, ["2026-12-17", "2026-12-18"], current=True),
            sitting(0, ["2027-01-13", "2027-01-14", "2027-01-15"]), sitting(0, ["2027-01-27", "2027-01-28", "2027-01-29"])]


class SejmRhythm(StoreCase):
    """Prawdziwe adaptery Sejmu, API ze skryptu: kalendarz z sejm-proceedings, potem głosowania i procesy."""

    def setUp(self) -> None:
        super().setUp()
        self.clock.moment = SATURDAY - timedelta(hours=2)
        self.adapters = {a.source_id: a for a in (SejmProceedings(), SejmVotings(), SejmLegislation())}
        self.scheduler = Scheduler(self.path, self.adapters, sender=self.source, now=self.clock.now,
                                   sleeper=self.clock.sleep, monotonic=self.clock.monotonic)
        self.scheduler.register(self.store)
        self.source.on(SEJM + r"/term$", reply([{"num": 10, "current": True, "from": "2023-11-13"}]))
        self.source.on(SEJM + r"/term10/proceedings$", reply(CALENDAR))
        self.source.on(SEJM + r"/term10/committees$", reply([]))
        self.source.on(SEJM + r"/term10/committees/sittings/[0-9-]+$", reply([]))
        self.source.on(SEJM + r"/term10/votings$", reply([{"proceeding": 72, "date": "2026-12-17", "votingsNum": 0},
                                                          {"proceeding": 72, "date": "2026-12-18", "votingsNum": 0}]))
        self.source.on(SEJM + r"/term10/votings/\d+$", reply([]))
        self.source.on(SEJM + r"/term10/processes\?", reply([]))
        self.source.on(SEJM + r"/term10/prints$", reply([]))
        self.assertEqual(self.go("sejm-proceedings").status, "OK")      # kalendarz posiedzeń w bazie

    def go(self, source_id: str, *answers):
        if answers:
            self.source.on(*answers)
        return self.scheduler.run_one(self.store, source_id, "schedule")

    def due_in(self, source_id: str) -> float:
        """Za ile godzin źródło będzie należne, licząc od końca jego ostatniego przebiegu."""
        state, run = self.store.source_state(source_id), self.store.runs(source_id, 1)[0]
        return round((parse_utc(state["next_due_at"]) - parse_utc(run["finished_at"])).total_seconds() / HOUR, 2)

    def notes(self, source_id: str, runs: int = 1) -> dict:
        return json.loads(self.store.runs(source_id, runs)[0]["notes_json"] or "{}")

    def jump(self, moment: datetime) -> None:
        self.clock.moment = moment

    # ------------------------------------------------------------------ odtworzenie 19 XII

    def test_votings_on_the_saturday_after_the_sitting_are_asked_every_3_h_not_every_30_min(self) -> None:
        self.jump(SATURDAY)
        self.assertEqual(self.go("sejm-votings").status, "OK_NO_CHANGE")
        # przed poprawką: 0,5 h — 7 z 10 porażek głosowań 19 XII przypadło po 06:00, gdy żadne głosowanie nie było możliwe
        self.assertEqual(self.due_in("sejm-votings"), 3.0)
        self.assertEqual(self.notes("sejm-votings")["quiet_interval_seconds"], 3 * HOUR)

    def test_a_failure_on_a_quiet_day_is_still_a_failure_and_waits_3_h(self) -> None:
        self.jump(SATURDAY)
        result = self.go("sejm-votings", SEJM + r"/term10/votings$", timed_out)
        self.assertEqual((result.status, result.error_code), ("FAILED_SOURCE_UNAVAILABLE", "TIMEOUT"))
        state = self.store.source_state("sejm-votings")
        self.assertEqual((state["last_status"], state["consecutive_failures"]), ("FAILED_SOURCE_UNAVAILABLE", 1))
        self.assertEqual(self.due_in("sejm-votings"), 3.0)          # przed poprawką: backoff 0,5 h i kolejna porażka
        self.assertEqual(state["backoff_until"], state["next_due_at"])
        self.assertIn("TIMEOUT", self.store.runs("sejm-votings", 1)[0]["error_code"])

    def test_legislative_processes_on_a_saturday_are_asked_every_3_h(self) -> None:
        self.jump(SATURDAY)
        self.assertIn(self.go("sejm-legislative-processes").status, ("OK", "OK_NO_CHANGE"))
        self.assertEqual(self.due_in("sejm-legislative-processes"), 3.0)   # przed poprawką: 1 h

    def test_a_day_long_replay_of_19_december_asks_far_less_often(self) -> None:
        """Doba od 06:00 czasu warszawskiego: same cykle co 15 min, jak w produkcji."""
        self.jump(at("2026-12-19T05:00:00Z"))
        counts = {"sejm-votings": 0, "sejm-legislative-processes": 0}
        end = self.clock.now() + timedelta(hours=24)
        while self.clock.now() < end:
            for result in self.scheduler.run_due(self.store):
                if result.source_id in counts:
                    counts[result.source_id] += 1
            self.jump(self.clock.now() + timedelta(minutes=15))
        # przed poprawką: 48 i 24 zapytania; do 06:00 niedzieli dzień wolny i bez posiedzeń
        self.assertLessEqual(counts["sejm-votings"], 9)
        self.assertLessEqual(counts["sejm-legislative-processes"], 9)
        self.assertGreaterEqual(min(counts.values()), 7)              # źródła nie znikają: nadal pytane co 3 h

    # ------------------------------------------------------------------ dni, w których zostaje zwykły odstęp

    def test_on_a_sitting_day_votings_stay_at_30_min_and_processes_at_1_h(self) -> None:
        self.jump(at("2026-12-17T10:00:00Z"))
        self.go("sejm-votings")
        self.go("sejm-legislative-processes")
        self.assertEqual((self.due_in("sejm-votings"), self.due_in("sejm-legislative-processes")), (0.5, 1.0))

    def test_the_night_after_the_last_sitting_day_counts_until_6_am_warsaw(self) -> None:
        for moment, hours in (("2026-12-19T02:00:00Z", 0.5), ("2026-12-19T04:59:00Z", 0.5), ("2026-12-19T05:00:00Z", 3.0)):
            with self.subTest(moment=moment):
                self.jump(at(moment))
                self.go("sejm-votings")
                self.assertEqual(self.due_in("sejm-votings"), hours)

    def test_the_window_must_not_reach_into_the_next_sitting(self) -> None:
        self.store.db.execute("UPDATE source_state SET last_success_at=? WHERE source_id='sejm-proceedings'",
                              ("2027-01-12T18:00:00Z",))
        self.store.db.commit()
        for moment, hours in (("2027-01-12T19:59:00Z", 3.0), ("2027-01-12T21:00:00Z", 0.5)):   # 13 I od 23:00Z
            with self.subTest(moment=moment):
                self.jump(at(moment))
                self.go("sejm-votings")
                self.assertEqual(self.due_in("sejm-votings"), hours)

    def test_an_uncertain_calendar_keeps_the_normal_interval(self) -> None:
        cases = (   # (przypadek, ostatni sukces kalendarza, chwila przebiegu głosowań) — chronologicznie
            ("kalendarz nigdy nie pobrany", None, SATURDAY),
            ("kalendarz starszy niż 2 doby", "2026-12-17T09:00:00Z", SATURDAY + timedelta(hours=1)),
            ("bez przyszłego posiedzenia", "2027-02-01T09:00:00Z", at("2027-02-01T10:00:00Z")),
        )
        for name, success, moment in cases:
            with self.subTest(name):
                self.store.db.execute("UPDATE source_state SET last_success_at=? WHERE source_id='sejm-proceedings'",
                                      (success,))
                self.store.db.commit()
                self.jump(moment)
                self.go("sejm-votings")
                self.assertEqual(self.due_in("sejm-votings"), 0.5)
                self.assertNotIn("quiet_interval_seconds", self.notes("sejm-votings"))

    def test_a_voting_day_known_from_the_index_but_missing_in_the_calendar_counts_as_a_sitting(self) -> None:
        self.jump(SATURDAY)
        self.go("sejm-votings", SEJM + r"/term10/votings$", reply([{"proceeding": 72, "date": "2026-12-18", "votingsNum": 0},
                                                                   {"proceeding": 73, "date": "2026-12-19", "votingsNum": 0}]))
        self.assertEqual(self.due_in("sejm-votings"), 0.5)          # posiedzenie spoza kalendarza: zwykły odstęp

    def test_waiting_vote_details_keep_the_normal_interval(self) -> None:
        self.jump(SATURDAY)
        self.go("sejm-votings")
        self.store.set_checkpoint("sejm-votings", "pending_details", [[72, 5]], utc_text(self.clock.now()))
        self.assertFalse(self.adapters["sejm-votings"].quiet(self.store, self.clock.now(), self.clock.now() + timedelta(hours=3)))

    def test_processes_keep_1_h_on_workdays_on_the_eve_of_a_workday_and_with_a_deferred_detail(self) -> None:
        legislation = self.adapters["sejm-legislative-processes"]
        quiet = lambda moment: legislation.quiet(self.store, at(moment), at(moment) + timedelta(hours=3))  # noqa: E731
        self.store.set_checkpoint("sejm-legislative-processes", "term", {"num": 10}, utc_text(self.clock.now()))
        self.assertTrue(quiet("2026-12-19T09:37:00Z"))              # sobota
        self.assertFalse(quiet("2026-12-18T12:00:00Z"))             # piątek, dzień posiedzenia
        self.assertFalse(quiet("2026-12-16T12:00:00Z"))             # środa bez posiedzenia: dzień roboczy
        self.assertFalse(quiet("2026-12-20T21:30:00Z"))             # niedziela 22:30, okno sięga poniedziałku
        self.assertFalse(quiet("2026-12-20T20:00:00Z"))             # niedziela 21:00 – poniedziałek 00:00
        self.assertTrue(quiet("2026-12-20T19:59:00Z"))              # niedziela 20:59 – 23:59
        self.store.set_checkpoint("sejm-legislative-processes", "deferred_details",
                                  {"123": {"mark": "x", "attempts": 1, "next": "2026-12-19T10:00:00Z"}}, utc_text(self.clock.now()))
        self.assertFalse(quiet("2026-12-19T09:37:00Z"))             # odłożony szczegół czeka na swoją próbę
        self.store.set_checkpoint("sejm-legislative-processes", "deferred_details",
                                  {"123": {"mark": "x", "attempts": 6, "next": None}}, utc_text(self.clock.now()))
        self.assertTrue(quiet("2026-12-19T09:37:00Z"))              # porzucony do zmiany procesu: nic nie czeka

    def test_a_saturday_sitting_keeps_processes_at_1_h(self) -> None:
        self.source.on(SEJM + r"/term10/proceedings$", reply(CALENDAR + [sitting(74, ["2026-12-19"])]))
        self.jump(SATURDAY - timedelta(hours=1))
        self.go("sejm-proceedings")
        self.store.db.execute("UPDATE source_state SET backoff_until=NULL, next_due_at=NULL")
        self.store.db.commit()
        self.jump(SATURDAY)
        self.go("sejm-legislative-processes")
        self.go("sejm-votings")
        self.assertEqual((self.due_in("sejm-legislative-processes"), self.due_in("sejm-votings")), (1.0, 0.5))


class PolishDaysOff(unittest.TestCase):
    def test_easter_and_statutory_days_off(self) -> None:
        self.assertEqual([easter_sunday(y) for y in (2025, 2026, 2027, 2028)],
                         [date(2025, 4, 20), date(2026, 4, 5), date(2027, 3, 28), date(2028, 4, 16)])
        off = [date(2026, 12, 24), date(2026, 12, 25), date(2026, 12, 26), date(2027, 1, 1), date(2027, 1, 6),
               date(2027, 3, 29), date(2027, 5, 3), date(2027, 5, 27), date(2027, 8, 16) - timedelta(days=1),
               date(2027, 11, 11), date(2026, 12, 19), date(2026, 12, 20)]
        work = [date(2026, 12, 21), date(2026, 12, 23), date(2026, 12, 28), date(2026, 12, 31), date(2027, 1, 7),
                date(2027, 3, 30), date(2024, 12, 24)]
        self.assertEqual([d for d in off if not poland_day_off(d)], [])
        self.assertEqual([d for d in work if poland_day_off(d)], [])


# ------------------------------------------------------------------ mechanizm ogólny runnera

RIGHTS = Rights(ref="test", attribution="test", terms_url="https://example.gov.pl/", public_projection="ALLOW")
HOST = "api.example-sejm.gov.pl"


def feed(source_id: str, *, interval: int = 1800, quiet_interval: int = 3 * HOUR, quiet=lambda *_: True,
         partial: bool = False) -> SourceAdapter:
    class Feed(SourceAdapter):
        title = source_id
        allowed_hosts = (HOST,)
        rights = RIGHTS
        schedule = SchedulePolicy(interval_seconds=interval, freshness_seconds=86400, partial_retry_seconds=300,
                                  quiet_interval_seconds=quiet_interval)
        limits = Limits(minimum_interval_seconds=0.0, max_requests_per_run=1)

        def run(self, ctx: RunContext) -> None:
            data, response = ctx.get_json("https://%s/%s" % (HOST, source_id))
            with ctx.unit():
                for item in data["items"]:
                    ctx.put_record(Record(canonical_id="test:%s:%s" % (source_id, item), record_type="test_item",
                                          source_id=source_id, source_record_id=str(item), payload={"id": item},
                                          response_sha256=response.sha256, title="Pozycja %s" % item))
            if partial:
                ctx.mark_partial("TIME_BUDGET")
    adapter = Feed()
    adapter.source_id = source_id
    adapter.quiet = lambda store, start, end: quiet(store, start, end)
    return adapter


class RunnerRhythm(StoreCase):
    def run_feed(self, adapter, *answers):
        self.source.on(r"/%s$" % adapter.source_id, *(answers or (reply({"items": [1]}),)))
        scheduler = Scheduler(self.path, {adapter.source_id: adapter}, sender=self.source, now=self.clock.now,
                              sleeper=self.clock.sleep, monotonic=self.clock.monotonic)
        scheduler.register(self.store)
        return scheduler.run_one(self.store, adapter.source_id, "schedule")

    def delay(self, source_id: str) -> int:
        state, run = self.store.source_state(source_id), self.store.runs(source_id, 1)[0]
        return int((parse_utc(state["next_due_at"]) - parse_utc(run["finished_at"])).total_seconds())

    def notes(self, source_id: str) -> dict:
        return json.loads(self.store.runs(source_id, 1)[0]["notes_json"] or "{}")

    def test_the_adapter_is_asked_about_the_whole_window_up_to_the_stretched_due_time(self) -> None:
        seen = []
        adapter = feed("a", quiet=lambda store, start, end: seen.append((start, end)) or True)
        self.run_feed(adapter)
        (start, end), = seen
        self.assertEqual(utc_text(start), self.store.runs("a", 1)[0]["finished_at"])
        self.assertEqual((end - start).total_seconds(), 3 * HOUR)
        self.assertEqual(self.delay("a"), 3 * HOUR)

    def test_not_quiet_keeps_the_interval(self) -> None:
        self.run_feed(feed("a", quiet=lambda *_: False))
        self.assertEqual(self.delay("a"), 1800)
        self.assertNotIn("quiet_interval_seconds", self.notes("a"))

    def test_partial_keeps_its_retry_and_the_calendar_is_not_consulted(self) -> None:
        called = []
        result = self.run_feed(feed("a", partial=True, quiet=lambda *_: called.append(1) or True))
        self.assertEqual((result.status, self.delay("a"), called), ("PARTIAL", 300, []))

    def test_a_calendar_error_keeps_the_interval_and_is_noted(self) -> None:
        def broken(*_):
            raise ValueError("zły kalendarz")
        result = self.run_feed(feed("a", quiet=broken))
        self.assertEqual((result.status, self.delay("a")), ("OK", 1800))
        self.assertEqual(self.notes("a")["quiet_error"], "ValueError")

    def test_an_owner_interval_longer_than_the_quiet_one_is_kept_without_asking(self) -> None:
        called = []
        adapter = feed("a", quiet=lambda *_: called.append(1) or True)
        self.store.ensure_source("a", 1800)
        self.store.configure_source("a", interval_seconds=6 * HOUR)
        self.run_feed(adapter)
        self.assertEqual((self.delay("a"), called), (6 * HOUR, []))

    def test_retry_after_longer_than_the_quiet_interval_wins(self) -> None:
        result = self.run_feed(feed("a"), WireResponse(503, {"retry-after": "14400"}, b"busy"))
        self.assertEqual(result.status, "FAILED_SOURCE_UNAVAILABLE")
        self.assertEqual(self.delay("a"), 4 * HOUR)
        self.assertNotIn("quiet_interval_seconds", self.notes("a"))

    def test_a_long_failure_backoff_is_not_shortened(self) -> None:
        adapter = feed("a", interval=HOUR)
        self.store.ensure_source("a", HOUR)
        self.store.db.execute("UPDATE source_state SET consecutive_failures=3 WHERE source_id='a'")
        self.store.db.commit()
        self.run_feed(adapter, timed_out)
        self.assertEqual(self.delay("a"), 6 * HOUR)                 # 1 h × 2³ = 8 h, limit 6 h > 3 h rytmu

    def test_a_sibling_success_still_releases_a_quiet_backoff(self) -> None:
        quiet, other = feed("quiet"), feed("other", quiet=lambda *_: False)
        adapters = {"quiet": quiet, "other": other}
        for source_id in adapters:
            self.source.on(r"/%s$" % source_id, reply({"items": [1]}))
        scheduler = Scheduler(self.path, adapters, sender=self.source, now=self.clock.now,
                              sleeper=self.clock.sleep, monotonic=self.clock.monotonic)
        scheduler.register(self.store)
        self.source.on(r"/quiet$", timed_out)
        self.assertEqual(scheduler.run_one(self.store, "quiet", "schedule").status, "FAILED_SOURCE_UNAVAILABLE")
        self.assertEqual(self.delay("quiet"), 3 * HOUR)
        self.clock.advance(900)
        self.source.on(r"/quiet$", reply({"items": [1]}))
        scheduler.run_one(self.store, "other", "schedule")
        self.assertIn("quiet", scheduler.due(self.store))           # #55: host znów odpowiada — próba w następnym cyklu
        events = self.store.db.execute("SELECT COUNT(*) FROM event_log WHERE action=? AND subject='quiet'",
                                       (BACKOFF_RELEASE_ACTION,)).fetchone()[0]
        self.assertEqual(events, 1)

    def test_the_cycle_summary_names_quiet_sources_and_calendar_errors(self) -> None:
        def broken(*_):
            raise KeyError("x")
        self.run_feed(feed("a"))
        self.run_feed(feed("b", quiet=lambda *_: False))
        self.run_feed(feed("c", quiet=broken))
        run_ids = [self.store.runs(s, 1)[0]["run_id"] for s in ("a", "b", "c")]
        self.assertEqual(cycle.quiet_detail(self.path, run_ids), ({"a": 3 * HOUR}, {"c": "KeyError"}))
        self.assertEqual(cycle.quiet_detail(self.path, []), ({}, {}))


if __name__ == "__main__":
    unittest.main()
