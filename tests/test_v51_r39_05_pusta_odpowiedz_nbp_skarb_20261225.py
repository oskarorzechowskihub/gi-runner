"""V51 R39-05: pusta odpowiedź 200 NBP i Skarbu USA nie jest „bez zmian” (jak EMPTY_RESULT EBC).

NBP dokumentuje „brak tabeli/notowań w zakresie” jako HTTP 404 (api.nbp.pl; adapter tak to czyta). Skarb USA: okno 400 dni
dziennej serii nigdy nie jest puste. Odpowiedź 200 z pustą listą ([] albo data: [] z total-count 0) kończyła przebieg jako
OK_NO_CHANGE — źródło wyglądało na świeże i pełne, choć nic nie odczytano; EBC ma na to osłonę EMPTY_RESULT
(test_claude_ebc_pusty_wynik_20261220). Na 8ecb2a5 test pada. Oczekiwanie: FAILED_SOURCE_FORMAT / EMPTY_RESULT; 404 NBP nadal
jest odpowiedzią „brak danych”; odpowiedź z wierszami — jak dotąd. Dane TEST_FIXTURE, bez sieci.
"""
from __future__ import annotations

from gi_sources.adapters.nbp import NbpExchangeRates, NbpGoldPrice
from gi_sources.adapters.usa import UsTreasuryDebtToPenny
from tests.test_claude_review_sources_20261218 import StoreCase, reply

NBP_TABLES = r"api\.nbp\.pl/api/exchangerates/tables/"
NBP_GOLD = r"api\.nbp\.pl/api/cenyzlota/"
TREASURY = r"api\.fiscaldata\.treasury\.gov"


class EmptyAnswer(StoreCase):
    def run_with(self, adapter, pattern, answer):
        self.source.on(pattern, answer)
        result = self.run_adapter(adapter)
        return result.status, dict(self.store.runs(adapter.source_id, 1)[0])["error_code"]

    def test_an_empty_200_is_a_format_failure(self) -> None:
        for adapter, pattern, answer in ((NbpExchangeRates(), NBP_TABLES, reply([])), (NbpGoldPrice(), NBP_GOLD, reply([])),
                                         (UsTreasuryDebtToPenny(), TREASURY, reply({"data": [], "meta": {"total-pages": 0, "total-count": 0}}))):
            with self.subTest(source=adapter.source_id):
                self.assertEqual(self.run_with(adapter, pattern, answer), ("FAILED_SOURCE_FORMAT", "EMPTY_RESULT"))
                if adapter.source_id.startswith("nbp-"):          # nothing of the empty answer is stored, not even the series
                    self.assertEqual(self.count("SELECT COUNT(*) FROM series WHERE source_id=?", adapter.source_id), 0)

    def test_a_404_is_still_no_data_and_rows_are_read(self) -> None:
        status, _code = self.run_with(NbpGoldPrice(), NBP_GOLD, reply({}, status=404))
        self.assertFalse(status.startswith("FAILED"))
        self.clock.advance(86400)
        status, _code = self.run_with(NbpGoldPrice(), NBP_GOLD, reply([{"data": "2026-11-24", "cena": 512.34}]))
        self.assertEqual(status, "OK")
        row = {"record_date": "2026-11-24", "tot_pub_debt_out_amt": "110.00", "debt_held_public_amt": "60.00", "intragov_hold_amt": "50.00"}
        status, _code = self.run_with(UsTreasuryDebtToPenny(), TREASURY, reply({"data": [row], "meta": {"total-pages": 1, "total-count": 1}}))
        self.assertEqual(status, "OK")


if __name__ == "__main__":
    import unittest
    unittest.main()
