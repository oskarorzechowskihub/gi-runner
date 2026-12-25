"""Odbiór R51-01: zwykły przebieg nie odsuwa cotygodniowego sprawdzenia luk, a długa lista luk kończy się przy ponowieniu.

Znacznik gaps_checked wolno zapisać tylko po sprawdzeniu tygodniowym: zapisany przy każdym przebiegu przesuwałby następne
sprawdzenie o 7 dni od każdego odczytu, czyli bez końca. Druga próba: oba wskaźniki z 21 lukami, limit 34 zapytań. Ucięte
sprawdzenie nie może wracać w kółko od początku, więc drugi przebieg pyta tylko o resztę. Dane TEST_FIXTURE, bez sieci.
"""
from __future__ import annotations

import sys
import unittest
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_claude_review_sources_20261218 as review  # noqa: E402
from gi_sources.adapters.gus_dbw import GusDbwIndicators  # noqa: E402

MEASURES = {875: (95,), 376: (243, 184)}


class WeeklyCheck(review.DbwCase):
    def setUp(self) -> None:
        super().setUp()
        self.source.on(review.DATA_SECTION, self.answer)

    def answer(self, _url, match):
        variable, section, year, period = (int(group) for group in match.groups())
        if year != 2026 or period - 246 not in (8, 9, 10):
            return review.WireResponse(404, {}, b"")
        return review.reply({"page-number": 0, "page-count": 0,
                             "data": [review.dbw_row(variable, section, measure, 100.0, period, year) for measure in MEASURES[variable]]})

    def go(self, days: float = 0) -> tuple[str, int, list[str]]:
        self.clock.advance(timedelta(days=days).total_seconds())
        result = self.run_adapter(GusDbwIndicators())
        checked = [self.store.checkpoint(GusDbwIndicators.source_id, "periods." + indicator.key).get("gaps_checked")
                   for indicator in GusDbwIndicators.indicators]
        return result.status, result.counters["requests"], checked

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

    def test_a_long_list_of_gaps_is_finished_by_the_retry(self) -> None:
        self.first_reads()
        cut, asked, marks = self.go(days=8)
        self.assertEqual((cut, asked, len(set(marks))), ("PARTIAL", 34, 2))        # one indicator checked, the other cut
        status, asked, marks = self.go(days=1200 / 86400)
        self.assertEqual((status, len(set(marks))), ("OK_NO_CHANGE", 1))
        self.assertGreater(asked, 20)
        self.assertLess(self.go(days=0.5)[1], 15)


if __name__ == "__main__":
    unittest.main()
