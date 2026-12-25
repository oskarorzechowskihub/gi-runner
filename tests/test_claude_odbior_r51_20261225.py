"""Odbiór R49-01 i R51-01: ucięte sprawdzenie luk GUS DBW idzie dalej, a nie od nowa; krótka odpowiedź FCDO to nie pojemność.

Sama łatka R51-01 (znacznik gaps_checked dopiero po całej kolejce) miała dwa skutki uboczne, których nie było przed nią:
- stary okres, który stale kończy się błędem, zatrzymywał źródło bez końca, bo każdy przebieg pytał najpierw o niego;
- wolne źródło z wieloma lukami co 20 minut zaczynało sprawdzenie od początku i nie dochodziło do drugiego wskaźnika.
Teraz okres, o który sprawdzenie już pytało (gaps_asked), czeka na następne. Dane TEST_FIXTURE, bez sieci.
"""
from __future__ import annotations

import sys
import unittest
from collections import Counter
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_claude_review_sources_20261218 as review  # noqa: E402
import test_v51_r49_01_pojemnosc_zapytania_bez_dokonczenia_20261225 as capacity  # noqa: E402
from gi_sources.adapters.fcdo import FcdoAdviceUpdates  # noqa: E402
from gi_sources.adapters.gus_dbw import GusDbwIndicators  # noqa: E402

MEASURES = {875: (95,), 376: (243, 184)}
RETRY = GusDbwIndicators.schedule.partial_retry_seconds / 86400


class FewRequests(GusDbwIndicators):
    limits = replace(GusDbwIndicators.limits, max_requests_per_run=14)


class WeeklyCheck(review.DbwCase):
    def setUp(self) -> None:
        super().setUp()
        self.published, self.broken = {8, 9, 10}, None                    # miesiące 2026 z danymi; okres z trwałym błędem
        self.half = None                                                  # opublikowany okres z jedną pustą miarą
        self.asked: list[tuple[int, int, int]] = []
        self.source.on(review.DATA_SECTION, self.answer)

    def answer(self, _url, match):
        variable, section, year, period = (int(group) for group in match.groups())
        self.asked.append((variable, year, period - 246))
        if self.asked[-1] == self.broken:
            return review.WireResponse(500, {}, b"")
        if year != 2026 or period - 246 not in self.published:
            return review.WireResponse(404, {}, b"")
        return review.reply({"page-number": 0, "page-count": 0,
                             "data": [review.dbw_row(variable, section, measure, None if self.asked[-1] == self.half and measure == 184 else 100.0,
                                                     period, year) for measure in MEASURES[variable]]})

    def go(self, days: float = 0, adapter: type = GusDbwIndicators) -> tuple[str, int, list[str]]:
        self.clock.advance(timedelta(days=days).total_seconds())
        self.asked.clear()
        result = self.run_adapter(adapter())
        return result.status, result.counters["requests"], [self.state(indicator.key).get("gaps_checked") for indicator in adapter.indicators]

    def state(self, key: str) -> dict:
        return self.store.checkpoint(GusDbwIndicators.source_id, "periods." + key) or {}

    def first_reads(self) -> list[str]:
        for _ in range(4):                                # 24 miesiące × 2 wskaźniki nie mieszczą się w jednym przebiegu
            status, _requests, checked = self.go()
            if status != "PARTIAL":
                return checked
        raise AssertionError("pierwszy odczyt nie kończy się w 4 przebiegach")

    def test_only_the_weekly_check_moves_its_mark(self) -> None:
        first = self.first_reads()
        for _ in range(6):
            _status, requests, checked = self.go(days=1)
            self.assertEqual(checked, first)
            self.assertLess(requests, 15)
        self.assertGreater(self.go(days=1)[1], 30)        # the seventh day: the gaps are asked again

    def test_a_cut_check_goes_on_where_it_stopped(self) -> None:
        first = self.first_reads()
        gaps: Counter = Counter()
        for step in range(20):
            status, _requests, checked = self.go(days=RETRY if step else 8, adapter=FewRequests)
            gaps.update(asked for asked in self.asked if asked[1:] < (2026, 8))
            if status != "PARTIAL":
                break
        self.assertEqual(status, "OK_NO_CHANGE")
        self.assertGreater(min(checked), max(first))
        self.assertEqual((len(gaps), set(gaps.values())), (2 * 19, {1}))             # every gap of both, each asked once
        self.assertNotIn("gaps_asked", self.state("wages-enterprise"))

    def test_a_check_left_unfinished_for_a_week_starts_again(self) -> None:
        self.first_reads()
        self.assertEqual(self.go(days=8, adapter=FewRequests)[0], "PARTIAL")
        old = [asked for asked in self.asked if asked[1:] < (2026, 8)]
        self.go(days=8)
        self.assertTrue(old and set(old) <= set(self.asked))

    def test_the_newest_periods_are_read_in_every_run(self) -> None:
        self.half = (376, 2026, 9)                        # incomplete, but still inside the re-read window
        self.first_reads()
        for step in range(3):
            self.go(days=RETRY if step else 8)
            self.assertIn(self.half, self.asked)

    def test_an_old_period_that_keeps_failing_does_not_stop_the_source(self) -> None:
        first = self.first_reads()
        self.broken = (875, 2026, 3)
        self.published.add(11)                            # November comes out at the source
        self.assertEqual(self.go(days=8)[0], "FAILED_SOURCE_UNAVAILABLE")
        status, _requests, checked = self.go(days=0.5)
        self.assertNotIn(self.broken, self.asked)
        if status == "PARTIAL":                           # the other gaps of both do not fit in one run
            status, _requests, checked = self.go(days=RETRY)
            self.assertNotIn(self.broken, self.asked)
        self.assertIn(status, ("OK", "OK_NO_CHANGE"))
        self.assertGreater(min(checked), max(first))
        self.assertIn("2026-11", self.state("wages-enterprise")["published"])
        self.broken = None
        self.published.add(3)                             # the next weekly check asks for it again
        self.go(days=8)
        self.assertIn("2026-03", self.state("unemployment-rate")["published"])

    def test_an_incomplete_period_that_keeps_failing_does_not_stop_it_either(self) -> None:
        self.half = (376, 2026, 3)                        # published with one empty measure, outside the re-read window
        self.published.add(3)
        first = self.first_reads()
        self.assertIn("2026-03", self.state("wages-enterprise")["incomplete"])
        self.broken = self.half
        runs = [self.go(days=RETRY if step else 8) for step in range(5)]
        self.assertEqual([status for status, _requests, _checked in runs].count("FAILED_SOURCE_UNAVAILABLE"), 1)
        self.assertIn(runs[-1][0], ("OK", "OK_NO_CHANGE"))
        self.assertGreater(min(runs[-1][2]), max(first))
        self.assertIn("2026-03", self.state("wages-enterprise")["incomplete"])       # still incomplete, asked again next week


class ShortAnswer(review.StoreCase):
    step, wait, go, fcdo_rows = (getattr(capacity.FixedCapacityPartial, name) for name in ("step", "wait", "go", "fcdo_rows"))

    def test_an_answer_shorter_than_the_query_is_not_its_capacity(self) -> None:
        adapter = FcdoAdviceUpdates()
        self.source.on(capacity.FCDO_API, capacity.reply({"results": self.fcdo_rows(100), "total": 226}))
        result, wait, step = self.go(adapter)
        self.assertEqual((result.status, step), ("PARTIAL", "CHECK_PROVIDER"))
        self.assertGreaterEqual(wait, adapter.schedule.interval_seconds - 60)


if __name__ == "__main__":
    unittest.main()
