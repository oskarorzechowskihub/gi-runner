"""V51 R51-01: GUS DBW — przebieg przerwany limitem nie zalicza cotygodniowego sprawdzenia luk, którego nie wykonał.

Kolejka okresów jest czytana od najnowszego; luki (okresy bez odpowiedzi) i okresy z pustą miarą („incomplete”, GI-I21) wracają
tylko w cotygodniowym sprawdzeniu i stoją na końcu kolejki. Na d106f92 znacznik gaps_checked = dziś był ustawiany przed pętlą
i zapisywany razem ze stanem PIERWSZEGO przeczytanego okresu. Przebieg ucięty limitem zapytań/czasu (PARTIAL REQUEST_BUDGET,
TIME_BUDGET) albo przerwany po pierwszym okresie (restart procesu) zapisywał „luki sprawdzone dziś”, choć o żaden zaległy okres
nie zapytał — kolejne przebiegi pomijały je przez 7 dni, a liczba, która pojawiła się w źródle, czekała tydzień dłużej
(przy powtarzających się cięciach — dowolnie długo). Oczekiwanie: znacznik zapisany dopiero po przejściu całej kolejki;
następny przebieg (wczesne ponowienie PARTIAL po 1200 s) wykonuje zaległe sprawdzenie. Dane TEST_FIXTURE, bez sieci.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

from tests import test_claude_review_sources_20261218 as review
from gi_sources.adapters.gus_dbw import INDICATORS, GusDbwIndicators

reply, dbw_row = review.reply, review.dbw_row
M = {month: 246 + month for month in range(1, 13)}
SOURCE = "gus-dbw-indicators"


class OneDbw(GusDbwIndicators):
    indicators = (INDICATORS[1],)                  # wynagrodzenia 376/16, miary 243 i 184
    history_periods = {"M": 6, "Q": 1}


class OneDbwCut(OneDbw):
    limits = replace(GusDbwIndicators.limits, max_requests_per_run=3)   # metadane dnia + dwa okresy, potem limit


class WeeklyGapCheckAfterACutRun(review.DbwCase):
    def setUp(self) -> None:
        super().setUp()
        self.values: dict[tuple[int, int], dict[int, object]] = {}
        self.source.on(review.DATA_SECTION, self.answer)

    def answer(self, _url, match):
        _variable, _section, year, period = (int(group) for group in match.groups())
        cells = self.values.get((year, period))
        if cells is None:
            return review.WireResponse(404, {}, b"")
        return reply({"page-number": 0, "page-count": 0, "data": [dbw_row(376, 16, p, v, period, year) for p, v in cells.items()]})

    def state(self) -> dict:
        return self.store.checkpoint(SOURCE, "periods.wages-enterprise") or {}

    def stored(self, presentation: int, period: str) -> int:
        return self.count("SELECT COUNT(*) FROM observations WHERE series_id=? AND period=?", "gus:dbw:376:16:%d" % presentation, period)

    def asked(self, month: int) -> int:
        return len([url for url in self.source.urls("variable-data-section") if "id-rok=2026&id-okres=%d&" % M[month] in url])

    def test_a_cut_run_does_not_count_as_the_weekly_gap_check(self) -> None:
        self.values = {(2026, M[7]): {243: 7.0, 184: None}, (2026, M[8]): {243: 1.0, 184: 101.0},
                       (2026, M[9]): {243: 2.0, 184: 102.0}, (2026, M[10]): {243: 3.0, 184: 103.0}}
        self.assertEqual(self.run_adapter(OneDbw()).status, "OK")
        self.assertEqual(self.state()["incomplete"], {"2026-07": [184]})
        checked = self.state()["gaps_checked"]
        self.values[(2026, M[7])] = {243: 7.0, 184: 107.0}                # the missing measure arrives at the source
        self.clock.advance(timedelta(days=8).total_seconds())             # the weekly check is due
        cut = self.run_adapter(OneDbwCut())
        self.assertEqual(cut.status, "PARTIAL")
        self.assertEqual(self.asked(7), 1)                                # only the first run asked July: the cut run did not
        self.assertEqual(self.state()["gaps_checked"], checked)          # d106f92: today — a check that did not happen
        self.clock.advance(1200)                                          # the early retry of a PARTIAL run
        self.run_adapter(OneDbw())
        self.assertEqual(self.asked(7), 2)
        self.assertEqual(self.stored(184, "2026-07"), 1)                  # d106f92: 0 (asked a week later)
        self.assertEqual(self.state().get("incomplete", {}), {})
        self.assertGreater(self.state()["gaps_checked"], checked)         # recorded once the queue was read whole

    def test_a_run_stopped_by_a_timeout_after_its_first_period_does_not_count_either(self) -> None:
        self.values = {(2026, M[7]): {243: 7.0, 184: None}, (2026, M[8]): {243: 1.0, 184: 101.0},
                       (2026, M[9]): {243: 2.0, 184: 102.0}, (2026, M[10]): {243: 3.0, 184: 103.0}}
        self.run_adapter(OneDbw())
        checked = self.state()["gaps_checked"]
        self.values[(2026, M[7])] = {243: 7.0, 184: 107.0}
        self.clock.advance(timedelta(days=8).total_seconds())

        def answer(url, match):
            if int(match.group(4)) == M[11]:
                raise TimeoutError("fixture")                             # the run stops after the newest period was stored
            return self.answer(url, match)

        self.source.on(review.DATA_SECTION, answer)
        stopped = self.run_adapter(OneDbw())
        self.assertEqual((stopped.status, stopped.error_code), ("FAILED_SOURCE_UNAVAILABLE", "TIMEOUT"))
        self.assertEqual(self.state()["gaps_checked"], checked)          # d106f92: today
        self.source.on(review.DATA_SECTION, self.answer)
        self.clock.advance(timedelta(hours=13).total_seconds())
        self.run_adapter(OneDbw())
        self.assertEqual(self.stored(184, "2026-07"), 1)

    def test_an_uncut_weekly_run_records_the_check_as_before(self) -> None:
        self.values = {(2026, M[10]): {243: 3.0, 184: 103.0}}
        self.run_adapter(OneDbw())
        first = self.state()["gaps_checked"]
        self.clock.advance(timedelta(days=8).total_seconds())
        self.run_adapter(OneDbw())
        self.assertGreater(self.state()["gaps_checked"], first)
        self.clock.advance(timedelta(days=1).total_seconds())
        before = self.asked(6) + self.asked(7)
        self.run_adapter(OneDbw())                                        # within the week: old gaps are not asked again
        self.assertEqual(self.asked(6) + self.asked(7), before)


if __name__ == "__main__":
    import unittest
    unittest.main()
