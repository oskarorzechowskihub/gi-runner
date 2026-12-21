"""GI-I21: GUS DBW — okres bez liczby nie jest „opublikowany” i jest czytany ponownie, aż liczba się pojawi.

Oczekiwanie (zapisane przed poprawką, dane fikcyjne, zegar 25 XI 2026, bez sieci):
- jedyna komórka okresu ma wartosc=null → brak obserwacji, okres NIE trafia do published (dotąd trafiał),
  następny przebieg pyta o niego ponownie i zapisuje liczbę, gdy się pojawi;
- starszy pusty okres, po którym są trzy nowsze opublikowane: dotąd znikał z kolejki na zawsze (odświeżane są tylko
  3 najnowsze opublikowane); teraz wraca w cotygodniowym sprawdzeniu luk i liczba zostaje zapisana;
- okres mieszany (jedna miara z liczbą, druga pusta) → liczba zapisana, okres opublikowany, ale pusta miara jest
  zapamiętana jako brakująca i okres wraca w cotygodniowym sprawdzeniu, nawet gdy nie jest już wśród 3 najnowszych;
- pełny okres → zapis jak dotąd, bez śladu braków.
"""
from __future__ import annotations

from datetime import timedelta

import test_claude_review_sources_20261218 as review
from gi_sources.adapters.gus_dbw import INDICATORS, GusDbwIndicators

reply, dbw_row = review.reply, review.dbw_row
M = {month: 246 + month for month in range(1, 13)}


class OneDbw(GusDbwIndicators):
    indicators = (INDICATORS[1],)                  # wynagrodzenia 376/16, miary 243 i 184
    history_periods = {"M": 6, "Q": 1}             # 2026-06 .. 2026-11 (po tygodniu: 2026-07 .. 2026-12)


class DbwEmptyValue(review.DbwCase):
    def setUp(self) -> None:
        super().setUp()
        self.values: dict[tuple[int, int], dict[int, object]] = {}
        self.source.on(review.DATA_SECTION, self.answer)

    def answer(self, _url, match):
        variable, section, year, period = (int(group) for group in match.groups())
        cells = self.values.get((year, period))
        if cells is None:
            return review.WireResponse(404, {}, b"")
        rows = [dbw_row(376, 16, presentation, value, period, year) for presentation, value in cells.items()]
        return reply({"page-number": 0, "page-count": 0, "data": rows})

    def stored(self, series: int, period: str) -> int:
        return self.count("SELECT COUNT(*) FROM observations WHERE series_id=? AND period=?", "gus:dbw:376:16:%d" % series, period)

    def state(self) -> dict:
        return self.store.checkpoint("gus-dbw-indicators", "periods.wages-enterprise") or {}

    def asked(self, month: int) -> int:
        return len([url for url in self.source.urls("variable-data-section") if "id-rok=2026&id-okres=%d&" % M[month] in url])

    def test_only_empty_cell_is_not_published_and_is_read_again(self) -> None:
        self.values = {(2026, M[11]): {243: None}}
        self.run_adapter(OneDbw())
        self.assertEqual(self.stored(243, "2026-11"), 0)
        self.assertNotIn("2026-11", self.state().get("published", []))
        self.values = {(2026, M[11]): {243: 9405.19}}
        self.clock.advance(3600)
        self.run_adapter(OneDbw())
        self.assertEqual(self.stored(243, "2026-11"), 1)
        self.assertIn("2026-11", self.state()["published"])

    def test_older_empty_period_returns_after_newer_ones_are_published(self) -> None:
        self.values = {(2026, M[7]): {243: None}, (2026, M[8]): {243: 1.0}, (2026, M[9]): {243: 2.0}, (2026, M[10]): {243: 3.0}}
        self.run_adapter(OneDbw())
        self.assertNotIn("2026-07", self.state().get("published", []))
        self.values[(2026, M[7])] = {243: 7.0}
        self.clock.advance(timedelta(days=1).total_seconds())
        self.run_adapter(OneDbw())                 # within the week: an older gap is not asked again on every run
        self.assertEqual(self.stored(243, "2026-07"), 0)
        self.clock.advance(timedelta(days=7).total_seconds())
        self.run_adapter(OneDbw())                 # the weekly gap check reads it again
        self.assertEqual(self.stored(243, "2026-07"), 1)
        self.assertIn("2026-07", self.state()["published"])

    def test_partly_empty_period_is_remembered_and_completed(self) -> None:
        self.values = {(2026, M[7]): {243: 7.0, 184: None}, (2026, M[8]): {243: 1.0, 184: 101.0},
                       (2026, M[9]): {243: 2.0, 184: 102.0}, (2026, M[10]): {243: 3.0, 184: 103.0}}
        self.run_adapter(OneDbw())
        self.assertEqual(self.stored(243, "2026-07"), 1)
        self.assertEqual(self.stored(184, "2026-07"), 0)
        self.assertIn("2026-07", self.state()["published"])
        self.assertEqual(self.state().get("incomplete"), {"2026-07": [184]})
        self.values[(2026, M[7])] = {243: 7.0, 184: 107.0}
        self.clock.advance(timedelta(days=8).total_seconds())
        self.run_adapter(OneDbw())
        self.assertEqual(self.stored(184, "2026-07"), 1)
        self.assertEqual(self.state().get("incomplete", {}), {})

    def test_full_period_is_stored_without_gaps(self) -> None:
        self.values = {(2026, M[10]): {243: 3.0, 184: 103.0}}
        self.run_adapter(OneDbw())
        self.assertEqual(self.stored(243, "2026-10") + self.stored(184, "2026-10"), 2)
        self.assertIn("2026-10", self.state()["published"])
        self.assertEqual(self.state().get("incomplete", {}), {})
        self.assertEqual(self.asked(10), 1)
