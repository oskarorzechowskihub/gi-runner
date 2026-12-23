"""Zegar, który się spieszył: zapytania i terminy z datą z przyszłości nie zatrzymują źródła — regresja 23 XII 2026.

Okno limitu dostawcy nie miało górnej granicy, więc po poprawieniu zegara dziennik pobrań z datą np. o 30 dni późniejszą
wypełniał każde kolejne okno i źródło było pomijane (SKIPPED_REQUEST_WINDOW) aż do tamtej daty. Granica jest wspólną regułą
zegara GI-I43: teraz + FUTURE_TOLERANCE_SECONDS. Tak samo termin następnego pobrania i przerwa po porażce, zapisane przy takim
zegarze, kazały harmonogramowi czekać do tamtej daty, a blokada po zabitym procesie nie wpuszczała nikogo. Źródło fikcyjne,
kontrolowany zegar, bez sieci."""
from __future__ import annotations

import sys
import unittest
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import test_claude_review_sources_20261218 as review  # noqa: E402
from gi_sources.adapter import Limits, RunContext  # noqa: E402
from gi_sources.adapters.eli import EliLegalActs  # noqa: E402
from gi_sources.adapters.sejm import SejmLegislation  # noqa: E402
from gi_sources.runner import Scheduler  # noqa: E402
from gi_sources.store import utc_text  # noqa: E402
from gi_sources.transport import WireResponse  # noqa: E402
from test_claude_backoff_host_20261219 import feed, timed_out  # noqa: E402

SOURCE = "fikcyjna-lista"
WINDOW = 3600


class RequestWindow(review.StoreCase):
    def setUp(self) -> None:
        super().setUp()
        self.adapter = feed(SOURCE)
        self.adapter.limits = Limits(minimum_interval_seconds=0.0, max_requests_per_run=1, window_seconds=WINDOW, window_max_requests=2)
        self.source.on(r"/" + SOURCE + "$", review.reply({"items": [1]}))
        self.today = self.clock.moment

    def statuses(self, count: int) -> list[str]:
        return [self.run_adapter(self.adapter).status for _ in range(count)]

    def test_requests_from_a_clock_that_ran_ahead_do_not_block_the_source(self) -> None:
        self.clock.moment = self.today + timedelta(days=30)
        self.assertEqual(self.statuses(3), ["OK", "OK_NO_CHANGE", "SKIPPED_REQUEST_WINDOW"])
        self.clock.moment = self.today                                  # zegar poprawiony; przed poprawką trzy razy SKIPPED…
        self.assertEqual(self.statuses(3), ["OK_NO_CHANGE", "OK_NO_CHANGE", "SKIPPED_REQUEST_WINDOW"])      # limit działa dalej

    def test_both_ends_of_the_window(self) -> None:
        for seconds, counted in ((-WINDOW - 1, False), (-WINDOW, True), (60, True), (61, False)):
            with self.subTest(seconds=seconds):
                self.store.db.execute("DELETE FROM fetch_receipts")
                self.store.db.commit()
                self.clock.moment = self.today
                for attempt in (1, 2):
                    self.store.record_fetch(run_id="fixture", source_id=SOURCE, url="https://api.example.gov.pl/", attempt=attempt, status=200,
                                            requested_at=utc_text(self.today + timedelta(seconds=seconds)), outcome="HTTP_200", byte_length=1,
                                            elapsed_ms=1, response_sha256=None, etag=None, last_modified=None)
                self.assertEqual(self.statuses(1) == ["SKIPPED_REQUEST_WINDOW"], counted)


class Schedule(review.StoreCase):
    """Zegar +30 dni i powrót: harmonogram pracuje dalej od razu, a nie od tamtej daty."""

    ANSWERS = {"zwykle": review.reply({"items": [1]}), "zawodzi": timed_out, "przerwane": review.reply({"items": [2]}),
               "ograniczone": WireResponse(429, {"retry-after": "7200"}, b""), "zajete": WireResponse(503, {"retry-after": "7200"}, b""), "bez-naglowka": WireResponse(429, {}, b"")}

    def setUp(self) -> None:
        super().setUp()
        self.today = self.clock.moment

    def schedule(self, *names: str) -> Scheduler:
        adapters = {name: feed(name, host=name + ".example.gov.pl") for name in names}      # sukces na wspólnym hoście zwalnia przerwę
        for name in names:
            self.source.on("/%s$" % name, self.ANSWERS[name])
        scheduler = Scheduler(self.path, adapters, sender=self.source, now=self.clock.now, sleeper=self.clock.sleep, monotonic=self.clock.monotonic)
        scheduler.register(self.store)
        return scheduler

    def ahead(self, scheduler: Scheduler, **by: float) -> list[str]:
        """Wszystkie źródła pobrane przy zegarze spieszącym się o `by`, potem zegar poprawiony."""
        self.clock.moment = self.today + timedelta(**by)
        statuses = [result.status for result in scheduler.run_due(self.store)]
        self.clock.moment = self.today
        return statuses

    def test_the_schedule_goes_on_at_once_with_its_usual_interval(self) -> None:
        scheduler = self.schedule("zwykle", "zawodzi")
        self.assertEqual(self.ahead(scheduler, days=30), ["FAILED_SOURCE_UNAVAILABLE", "OK"])
        self.assertEqual(scheduler.due(self.store), ["zawodzi", "zwykle"])      # przed poprawką: nic aż do tamtej daty
        self.assertEqual([result.status for result in scheduler.run_due(self.store)], ["FAILED_SOURCE_UNAVAILABLE", "OK_NO_CHANGE"])
        self.assertEqual(scheduler.due(self.store), [])                         # jedno pobranie, a dalej zwykły odstęp
        self.assertLess(self.store.source_state("zwykle")["next_due_at"], utc_text(self.today + timedelta(hours=2)))
        self.assertEqual(scheduler.run_one(self.store, "zawodzi", "schedule").status, "SKIPPED_BACKOFF")

    def test_an_interrupted_run_after_the_correction_does_not_bring_the_wrong_date_back(self) -> None:
        def stopped(_url, _match):
            raise KeyboardInterrupt
        scheduler = self.schedule("przerwane")
        self.ahead(scheduler, days=30)
        self.source.on("/przerwane$", stopped)
        for _ in range(2):
            with self.assertRaises(KeyboardInterrupt):
                scheduler.run_due(self.store)
            self.assertEqual(scheduler.due(self.store), ["przerwane"])

    def test_up_to_the_tolerance_the_dates_hold(self) -> None:
        for seconds, due in ((60, []), (61, ["zwykle"])):
            with self.subTest(seconds=seconds):
                scheduler = self.schedule("zwykle")
                self.today += timedelta(days=1)
                self.clock.moment = self.today + timedelta(seconds=seconds - 0.05)              # odpowiedź zajmuje 0,05 s
                self.assertTrue(scheduler.run_one(self.store, "zwykle", "manual").ok)
                self.clock.moment = self.today
                self.assertEqual(scheduler.due(self.store), due)

    def test_a_pause_the_source_asked_for_keeps_its_length(self) -> None:
        """429 i Retry-After: ile czasu minęło przy złym zegarze, nie wiadomo, więc przerwa liczy się od pierwszego dobrego odczytu."""
        for name in ("ograniczone", "zajete"):
            with self.subTest(name):
                alone = self.schedule(name)
                self.ahead(alone, days=30)
                self.assertEqual(alone.due(self.store), [])                     # nie ma jeszcze od czego liczyć
                self.clock.moment = self.today + timedelta(hours=1)
                both = self.schedule(name, "zwykle")
                self.assertEqual([both.run_one(self.store, "zwykle", "manual").ok, both.due(self.store)], [True, []])
                self.clock.moment = self.today + timedelta(hours=2)             # następny przebieg innego źródła nie przesuwa przerwy
                self.assertTrue(both.run_one(self.store, "zwykle", "manual").ok)
                calls = len(self.source.calls)
                for hours, due in ((2.99, False), (3, True)):
                    self.clock.moment = self.today + timedelta(hours=hours)
                    self.assertEqual(name in both.due(self.store), due, hours)
                    if not due:
                        self.assertEqual(both.run_one(self.store, name, "schedule").status, "SKIPPED_BACKOFF")
                self.assertEqual(len(self.source.calls), calls)
                self.today += timedelta(days=60)

    def test_a_rate_limit_without_retry_after_keeps_its_pause(self) -> None:
        scheduler = self.schedule("bez-naglowka", "zwykle")
        self.ahead(scheduler, days=30)
        self.assertEqual(scheduler.due(self.store), ["zwykle"])
        scheduler.run_due(self.store)
        self.clock.moment = self.today + timedelta(minutes=30)
        self.assertEqual(scheduler.run_one(self.store, "bez-naglowka", "schedule").status, "SKIPPED_BACKOFF")

    def test_a_process_killed_while_the_clock_was_ahead_keeps_nobody_out(self) -> None:
        for seconds, free in ((60, False), (61, True)):
            with self.subTest(seconds=seconds):
                scheduler = self.schedule("zwykle")
                moment = self.today + timedelta(seconds=seconds)
                for name in (scheduler.LEASE, "source:zwykle"):                 # tyle zostaje w bazie po zabitym procesie
                    self.store.db.execute("INSERT OR REPLACE INTO leases VALUES(?,?,?,?)",
                                          (name, "zabity", utc_text(moment), utc_text(moment + timedelta(days=30))))
                self.assertEqual(scheduler.acquire(self.store), free)
                self.assertEqual(scheduler.run_one(self.store, "zwykle", "schedule").ok, free)

    def test_a_working_run_keeps_its_source_when_the_clock_is_set_back(self) -> None:
        """Przebieg zaczęty przy złym zegarze trwa dalej: pierwszy jego krok po poprawieniu zegara odnawia blokadę."""
        self.clock.moment = self.today + timedelta(days=30)
        self.assertTrue(self.store.acquire_lease("source:zwykle", "pracuje", self.clock.now(), 600))
        context = RunContext(store=self.store, adapter=feed("zwykle"), run_id="fikcyjny", client=None, budget=None,
                             now=self.clock.now, lease=("source:zwykle", "pracuje", 600))
        self.clock.moment = self.today
        with context.unit():
            pass
        self.assertFalse(self.store.acquire_lease("source:zwykle", "drugi", self.clock.now(), 600))


class SejmCursors(review.StoreCase):
    """Kursory z przyszłości: po poprawieniu zegara źródło pyta o cały okres, którego przy złym zegarze nie widziało."""

    def after_the_correction(self, adapter, pattern: str) -> list[str]:
        self.today = self.clock.moment
        for days in (0, 30, 30.1, 1 / 24):                              # drugi przebieg przy złym zegarze pyta już tylko o przyszłość
            self.clock.moment = self.today + timedelta(days=days)
            before = len(self.source.urls(pattern))
            self.assertTrue(self.run_adapter(adapter).ok)
        return self.source.urls(pattern)[before:]

    def ago(self, days: int) -> str:
        return (self.today - timedelta(days=days)).date().isoformat()

    def test_processes_and_prints_are_read_again(self) -> None:
        self.source.on(r"/sejm/term$", review.reply([{"num": 10, "current": True, "from": "2023-11-13"}]))
        self.source.on(r"/term10/(processes\?|prints$)", review.reply([]))
        urls = self.after_the_correction(SejmLegislation(), "/term10/")
        self.assertIn("modifiedSince=" + self.ago(21), urls[0])         # przed poprawką: data z przyszłości
        self.assertTrue(urls[-1].endswith("/prints"), urls)             # przed poprawką: druki dopiero po tamtej dacie

    def test_acts_and_their_changes_are_read_again(self) -> None:
        self.source.on(r"/eli/", review.reply({"count": 0, "offset": 0, "totalCount": 0, "items": []}))
        search, _monitor, changes = self.after_the_correction(EliLegalActs(), "/eli/")
        self.assertIn("pubDateFrom=%s&pubDateTo=%s" % (self.ago(30), self.ago(0)), search)
        self.assertIn("since=" + self.ago(3), changes)


if __name__ == "__main__":
    unittest.main()
