"""GI-I23: NBP — dzień, w którym kurs (albo cena złota) został odrzucony, jest czytany ponownie, a nie zamykany.

Oczekiwanie (zapisane przed poprawką, dane fikcyjne, zegar 25 XI 2026 09:00 w Warszawie, bez sieci):
- tabela A z jednym błędnym kursem (USD) i jednym poprawnym (EUR) → EUR zapisany, USD odrzucony, przebieg PARTIAL
  z jawną listą niepełnych dni; następny przebieg pyta o ten dzień ponownie i zapisuje poprawiony USD, stan OK
  (dotąd: last_date przesunięty na ten dzień, następny przebieg bez żadnego zapytania, USD utracony);
- cała tabela odrzucona → tak samo;
- kolejność tabel w odpowiedzi (nowsza pierwsza) nie zmienia wyniku: last_date = najnowszy dzień,
  ponownie czytany jest tylko starszy, niepełny dzień;
- dzień niepełny dłużej niż tydzień przestaje być czytany, z jawnym śladem w notes (bez pętli bez końca);
- złoto: dzień z błędną ceną wraca w kolejnym przebiegu tak samo.
"""
from __future__ import annotations

import test_claude_review_sources_20261218 as review
from gi_sources.adapters.nbp import NbpExchangeRates, NbpGoldPrice

reply = review.reply
TODAY, BEFORE = "2026-11-25", "2026-11-24"
GOLD = r"/cenyzlota/(\d{4}-\d{2}-\d{2})/(\d{4}-\d{2}-\d{2})/"
TABLES = r"/exchangerates/tables/([ABC])/(\d{4}-\d{2}-\d{2})/(\d{4}-\d{2}-\d{2})/"


class TableA(NbpExchangeRates):
    tables = ("A",)


def table(effective: str, usd, eur=4.3, number: str = "230/A/NBP/2026") -> dict:
    return {"table": "A", "no": number, "effectiveDate": effective,
            "rates": [{"currency": "dolar amerykański", "code": "USD", "mid": usd}, {"currency": "euro", "code": "EUR", "mid": eur}]}


class NbpIncompleteDay(review.StoreCase):
    def setUp(self) -> None:
        super().setUp()
        self.days: dict[str, dict] = {}
        self.order_newest_first = False

        def answer(_url, match):
            _table, begin, stop = match.groups()
            found = sorted((day for day in self.days if begin <= day <= stop), reverse=self.order_newest_first)
            return reply([self.days[day] for day in found]) if found else review.WireResponse(404, {}, b"")
        self.source.on(TABLES, answer)

    def stored(self, code: str, day: str) -> int:
        return self.count("SELECT COUNT(*) FROM observations WHERE series_id=? AND period=?", "nbp:A:" + code, day)

    def asked_for_day(self, day: str) -> int:
        return len(self.source.urls("/tables/A/%s/%s/" % (day, day)))

    def test_bad_rate_is_read_again(self) -> None:
        self.days = {TODAY: table(TODAY, "4,0")}
        first = self.run_adapter(TableA())
        self.assertEqual((self.stored("EUR", TODAY), self.stored("USD", TODAY)), (1, 0))
        self.assertEqual(first.status, "PARTIAL")
        self.assertIn(TODAY, self.notes("nbp-exchange-rates"))
        self.days = {TODAY: table(TODAY, 4.0)}
        self.clock.advance(3600)
        second = self.run_adapter(TableA())
        self.assertEqual(self.stored("USD", TODAY), 1)
        self.assertIn(second.status, ("OK", "OK_NO_CHANGE"))
        self.assertEqual(self.store.checkpoint("nbp-exchange-rates", "table_A.incomplete") or {}, {})

    def test_wholly_rejected_table_is_read_again(self) -> None:
        self.days = {TODAY: table(TODAY, None, None)}
        self.run_adapter(TableA())
        self.assertEqual(self.count("SELECT COUNT(*) FROM observations"), 0)
        self.days = {TODAY: table(TODAY, 4.0)}
        self.clock.advance(3600)
        self.run_adapter(TableA())
        self.assertEqual((self.stored("EUR", TODAY), self.stored("USD", TODAY)), (1, 1))

    def test_only_the_older_incomplete_day_is_read_again(self) -> None:
        self.order_newest_first = True
        self.days = {TODAY: table(TODAY, 4.0), BEFORE: table(BEFORE, "x", number="229/A/NBP/2026")}
        self.run_adapter(TableA())
        self.assertEqual(self.store.checkpoint("nbp-exchange-rates", "table_A.last_date"), TODAY)
        self.days[BEFORE] = table(BEFORE, 3.9, number="229/A/NBP/2026")
        self.clock.advance(3600)
        self.run_adapter(TableA())
        self.assertEqual(self.stored("USD", BEFORE), 1)
        self.assertEqual(self.asked_for_day(BEFORE), 1)
        self.assertEqual(self.asked_for_day(TODAY), 0)

    def test_incomplete_day_is_given_up_after_a_week(self) -> None:
        self.days = {TODAY: table(TODAY, "x")}
        self.run_adapter(TableA())
        self.clock.advance(8 * 86400)
        self.run_adapter(TableA())
        self.assertEqual(self.asked_for_day(TODAY), 0)
        self.assertIn("incomplete_given_up", self.notes("nbp-exchange-rates"))
        self.assertEqual(self.store.checkpoint("nbp-exchange-rates", "table_A.incomplete") or {}, {})

    def test_gold_day_with_a_bad_price_is_read_again(self) -> None:
        prices = {BEFORE: "300", TODAY: 301.0}            # a newer good day moves last_date past the bad one

        def answer(_url, match):
            begin, stop = match.groups()
            found = [{"data": day, "cena": price} for day, price in prices.items() if begin <= day <= stop]
            return reply(found) if found else review.WireResponse(404, {}, b"")
        self.source.on(GOLD, answer)
        self.run_adapter(NbpGoldPrice())
        self.assertEqual(self.count("SELECT COUNT(*) FROM observations WHERE series_id='nbp:gold' AND period=?", BEFORE), 0)
        prices[BEFORE] = 300.0
        self.clock.advance(6 * 3600)
        self.run_adapter(NbpGoldPrice())
        self.assertEqual(self.count("SELECT COUNT(*) FROM observations WHERE series_id='nbp:gold' AND period=?", BEFORE), 1)
