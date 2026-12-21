"""GI-I22: NBP — data spoza zapytania (albo z przyszłości) nie jest zapisywana i nie przesuwa checkpointu.

Oczekiwanie (zapisane przed poprawką, dane fikcyjne, zegar 25 XI 2026 09:00 w Warszawie, bez sieci):
- złoto: odpowiedź z datą 2027-01-01 → rekord odrzucony, brak obserwacji, gold.last_date nie jest datą przyszłą
  (dotąd: zapis 500 zł na 2027-01-01 i last_date=2027-01-01, a kolejne przebiegi nie pytały o bieżące dni);
- złoto: data przed początkiem zapytania → odrzucona; data równa końcowi zapytania (dziś) → zapisana;
- pusta data (złoto i tabela) → rekord odrzucony, przebieg kończy się normalnie;
- checkpoint, który już wskazuje przyszłość, jest naprawiany: przebieg pyta o bieżący zakres i zapisuje dzień dzisiejszy;
- tabele walut: tabela z effectiveDate spoza zapytania → odrzucona razem z kursami, last_date bez zmian;
  zgodna tabela w tej samej odpowiedzi zapisuje się normalnie; przyszły checkpoint tabeli też jest naprawiany.
"""
from __future__ import annotations

import test_claude_review_sources_20261218 as review
from gi_sources.adapters.nbp import NbpExchangeRates, NbpGoldPrice

reply = review.reply
TODAY = "2026-11-25"
GOLD = r"/cenyzlota/(\d{4}-\d{2}-\d{2})/(\d{4}-\d{2}-\d{2})/"
TABLES = r"/exchangerates/tables/([ABC])/(\d{4}-\d{2}-\d{2})/(\d{4}-\d{2}-\d{2})/"


class TableA(NbpExchangeRates):
    tables = ("A",)


def table(effective: str, number: str = "230/A/NBP/2026", mid: float = 4.0) -> dict:
    return {"table": "A", "no": number, "effectiveDate": effective, "rates": [{"currency": "dolar amerykański", "code": "USD", "mid": mid}]}


class NbpDates(review.StoreCase):
    def gold(self, *items):
        def answer(_url, match):
            begin, stop = match.groups()
            return reply([{"data": day, "cena": price} for day, price in items]) if begin <= TODAY <= stop else review.WireResponse(404, {}, b"")
        self.source.on(GOLD, answer)

    def fx(self, *tables):
        def answer(_url, match):
            _table, begin, stop = match.groups()
            return reply(list(tables)) if begin <= TODAY <= stop else review.WireResponse(404, {}, b"")
        self.source.on(TABLES, answer)

    def gold_days(self) -> list[str]:
        return [row[0] for row in self.store.db.execute("SELECT period FROM observations WHERE series_id='nbp:gold' ORDER BY period")]

    def rejected(self, source_id: str) -> int:
        return dict(self.store.runs(source_id, 1)[0])["rejected"]

    def test_gold_from_the_future_is_rejected(self) -> None:
        self.gold(("2027-01-01", 500.0), (TODAY, 300.0))
        self.run_adapter(NbpGoldPrice())
        self.assertEqual(self.gold_days(), [TODAY])
        self.assertEqual(self.store.checkpoint("nbp-gold-price", "gold.last_date"), TODAY)
        self.assertEqual(self.rejected("nbp-gold-price"), 1)

    def test_gold_before_the_query_is_rejected(self) -> None:
        self.gold(("2020-01-02", 200.0), (TODAY, 300.0))
        self.run_adapter(NbpGoldPrice())
        self.assertEqual(self.gold_days(), [TODAY])
        self.assertEqual(self.rejected("nbp-gold-price"), 1)

    def test_gold_without_a_day_is_rejected(self) -> None:
        self.gold(("", 250.0), (TODAY, 300.0))
        result = self.run_adapter(NbpGoldPrice())
        self.assertIn(result.status, ("OK", "OK_NO_CHANGE"))
        self.assertEqual(self.gold_days(), [TODAY])
        self.assertEqual(self.rejected("nbp-gold-price"), 1)

    def test_gold_checkpoint_in_the_future_is_repaired(self) -> None:
        self.store.set_checkpoint("nbp-gold-price", "gold.last_date", "2027-01-01", self.now_text())
        self.store.set_checkpoint("nbp-gold-price", "gold.earliest_date", "2024-11-25", self.now_text())
        self.gold((TODAY, 300.0))
        self.run_adapter(NbpGoldPrice())
        self.assertEqual(self.gold_days(), [TODAY])
        self.assertEqual(self.store.checkpoint("nbp-gold-price", "gold.last_date"), TODAY)

    def test_table_from_the_future_is_rejected(self) -> None:
        self.fx(table("2027-01-01", "001/A/NBP/2027", 9.0), table(TODAY))
        self.run_adapter(TableA())
        days = [row[0] for row in self.store.db.execute("SELECT period FROM observations WHERE series_id='nbp:A:USD'")]
        self.assertEqual(days, [TODAY])
        self.assertEqual(self.store.checkpoint("nbp-exchange-rates", "table_A.last_date"), TODAY)
        self.assertEqual(self.rejected("nbp-exchange-rates"), 1)

    def test_table_without_a_day_is_rejected(self) -> None:
        self.fx(table(""), table(TODAY))
        result = self.run_adapter(TableA())
        self.assertIn(result.status, ("OK", "OK_NO_CHANGE"))
        self.assertEqual(self.count("SELECT COUNT(*) FROM observations WHERE series_id='nbp:A:USD'"), 1)
        self.assertEqual(self.rejected("nbp-exchange-rates"), 1)

    def test_table_checkpoint_in_the_future_is_repaired(self) -> None:
        self.store.set_checkpoint("nbp-exchange-rates", "table_A.last_date", "2027-01-01", self.now_text())
        self.store.set_checkpoint("nbp-exchange-rates", "table_A.earliest_date", "2024-11-25", self.now_text())
        self.fx(table(TODAY))
        self.run_adapter(TableA())
        self.assertEqual(self.count("SELECT COUNT(*) FROM observations WHERE series_id='nbp:A:USD' AND period=?", TODAY), 1)
        self.assertEqual(self.store.checkpoint("nbp-exchange-rates", "table_A.last_date"), TODAY)
