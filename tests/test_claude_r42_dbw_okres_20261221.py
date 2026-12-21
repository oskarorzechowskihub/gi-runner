"""GI-I20: GUS DBW — liczba z odpowiedzi trafia tylko do okresu, o który pytano (id-daty i id-okres sprawdzane).

Oczekiwanie (zapisane przed poprawką, dane fikcyjne, zegar 25 XI 2026, bez sieci):
- zapytanie o XI 2026, odpowiedź z id-daty=2025 i id-okres=X → wiersz odrzucony (PERIOD_MISMATCH), brak obserwacji
  2026-11, checkpoint published bez „2026-11” (dotąd: 2026-11 = 5.8 i published=['2026-11']);
- ten sam rok, inny miesiąc → odrzucony tak samo;
- odpowiedź mieszana (zgodny wiersz jednej miary i niezgodny innej) → zgodny zapisany, niezgodny odrzucony;
- zgodna odpowiedź → zapis jak dotąd.
"""
from __future__ import annotations

import test_claude_review_sources_20261218 as review
from gi_sources.adapters.gus_dbw import INDICATORS, GusDbwIndicators

reply, dbw_row = review.reply, review.dbw_row
NOV, OCT = 246 + 11, 246 + 10


class OneDbw(GusDbwIndicators):
    indicators = (INDICATORS[1],)                  # wynagrodzenia 376/16, miary 243 i 184
    history_periods = {"M": 1, "Q": 1}


class DbwPeriodOfTheAnswer(review.DbwCase):
    def answer(self, rows_for):
        def data(_url, match):
            variable, section, year, period = (int(group) for group in match.groups())
            rows = rows_for(year, period)
            return reply({"page-number": 0, "page-count": 0, "data": rows}) if rows else review.WireResponse(404, {}, b"")
        self.source.on(review.DATA_SECTION, data)

    def stored(self, period: str) -> int:
        return self.count("SELECT COUNT(*) FROM observations WHERE series_id LIKE 'gus:dbw:376:%' AND period=?", period)

    def published(self) -> list:
        return (self.store.checkpoint("gus-dbw-indicators", "periods.wages-enterprise") or {}).get("published", [])

    def test_other_year_is_rejected(self) -> None:
        self.answer(lambda year, period: [dbw_row(376, 16, 243, 5.8, OCT, 2025)] if (year, period) == (2026, NOV) else [])
        result = self.run_adapter(OneDbw())
        run = dict(self.store.runs("gus-dbw-indicators", 1)[0])
        self.assertIn(result.status, ("OK", "OK_NO_CHANGE"), run)
        self.assertEqual(run["rejected"], 1)
        self.assertEqual(self.stored("2026-11"), 0)
        self.assertNotIn("2026-11", self.published())

    def test_other_month_of_the_same_year_is_rejected(self) -> None:
        self.answer(lambda year, period: [dbw_row(376, 16, 243, 5.8, OCT, 2026)] if (year, period) == (2026, NOV) else [])
        self.run_adapter(OneDbw())
        self.assertEqual(self.stored("2026-11"), 0)
        self.assertNotIn("2026-11", self.published())

    def test_mixed_answer_keeps_the_matching_row(self) -> None:
        self.answer(lambda year, period: [dbw_row(376, 16, 243, 9405.19, NOV, 2026), dbw_row(376, 16, 184, 106.1, OCT, 2026)]
                    if (year, period) == (2026, NOV) else [])
        self.run_adapter(OneDbw())
        run = dict(self.store.runs("gus-dbw-indicators", 1)[0])
        self.assertEqual(run["rejected"], 1)
        self.assertEqual(self.count("SELECT COUNT(*) FROM observations WHERE series_id='gus:dbw:376:16:243' AND period='2026-11'"), 1)
        self.assertEqual(self.count("SELECT COUNT(*) FROM observations WHERE series_id='gus:dbw:376:16:184'"), 0)

    def test_matching_answer_is_stored(self) -> None:
        self.answer(lambda year, period: [dbw_row(376, 16, 243, 9405.19, NOV, 2026)] if (year, period) == (2026, NOV) else [])
        self.run_adapter(OneDbw())
        self.assertEqual(self.stored("2026-11"), 1)
        self.assertIn("2026-11", self.published())
