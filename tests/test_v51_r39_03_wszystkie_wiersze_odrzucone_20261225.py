"""V51 R39-03: odpowiedź, w której każdy wiersz został odrzucony, to nie „bez zmian” — EBC (stopy) i Skarb USA (dług).

EBC: wiersze CSV ze zmienionym kluczem serii albo zapisem wartości są odrzucane (SERIES_IDENTITY, FIELD_TYPE). Skarb USA: dni
z datą w innym formacie albo kwotami, które nie są liczbą. Gdy odrzucono każdy wiersz, przebieg kończył się OK_NO_CHANGE —
świeżość FRESH, pokrycie FULL, w API i stanie kanału „sprawdzono, bez zmian” — choć nic nie odczytano. Pusta odpowiedź EBC
ma już osłonę (EMPTY_RESULT, test_claude_ebc_pusty_wynik_20261220), GOV.UK — ALL_ROWS_REJECTED. Na 8ecb2a5 test pada.
Oczekiwanie: PARTIAL z ALL_ROWS_REJECTED; jeden przyjęty wiersz = jak dotąd; sprzeczny dzień Skarbu zostaje przy swoim
INCONSISTENT_TOTAL (bez wczesnego ponowienia, test_claude_r42_niezmienniki). Dane TEST_FIXTURE, bez sieci.
"""
from __future__ import annotations

from datetime import timedelta

from gi_sources.adapters.europe import EcbKeyInterestRates
from gi_sources.adapters.usa import UsTreasuryDebtToPenny
from gi_sources.store import utc_text
from gi_sources.transport import WireResponse
from tests.test_claude_review_sources_20261218 import StoreCase, reply

HEAD = "KEY,FREQ,TIME_PERIOD,OBS_VALUE,OBS_STATUS\n"
GOOD = "FM.D.U2.EUR.4F.KR.MRR_FR.LEV,D,2026-11-20,2.15,A\n"
MOVED = "FM.D.U2.EUR.4F.KR.MRR_FR.LEV2,D,2026-11-20,2.15,A\nFM.D.U2.EUR.4F.KR.DFR.LEV,D,2026-11-20,n/a,A\n"


def debt(day, total="110.00", public="60.00", intragov="50.00"):
    return {"record_date": day, "tot_pub_debt_out_amt": total, "debt_held_public_amt": public, "intragov_hold_amt": intragov}


class EveryRowRejected(StoreCase):
    def ecb(self, body: str):
        self.source.on(r"data-api\.ecb\.europa\.eu", WireResponse(200, {"content-type": "text/csv"}, body.encode()))
        return self.run_adapter(EcbKeyInterestRates())

    def treasury(self, *rows):
        self.source.on(r"api\.fiscaldata\.treasury\.gov", reply({"data": list(rows), "meta": {"total-pages": 1, "total-count": len(rows)}}))
        return self.run_adapter(UsTreasuryDebtToPenny())

    def assert_ordinary_interval(self, adapter) -> None:
        """A changed format is not asked about every 5 minutes."""
        due = self.store.source_state(adapter.source_id)["next_due_at"]
        self.assertGreaterEqual(due, utc_text(self.clock.now() + timedelta(seconds=adapter.schedule.interval_seconds - 60)))

    def test_ecb_rows_that_all_fail_are_not_no_change(self) -> None:
        result = self.ecb(HEAD + MOVED)
        self.assertEqual((result.status, result.counters["rejected"]), ("PARTIAL", 2))
        self.assertIn("ALL_ROWS_REJECTED", self.notes("ecb-key-interest-rates"))
        self.assert_ordinary_interval(EcbKeyInterestRates())

    def test_treasury_days_that_all_fail_are_not_no_change(self) -> None:
        result = self.treasury(debt("2026/11/24"), debt("24.11.2026"))
        self.assertEqual((result.status, result.counters["rejected"]), ("PARTIAL", 2))
        self.assertIn("ALL_ROWS_REJECTED", self.notes("us-treasury-debt-to-penny"))
        self.assert_ordinary_interval(UsTreasuryDebtToPenny())

    def test_one_accepted_row_is_an_ordinary_run(self) -> None:
        self.assertEqual(self.ecb(HEAD + MOVED + GOOD).status, "OK")
        self.assertEqual(self.treasury(debt("2026-11-24"), debt("2026/11/23")).status, "OK")

    def test_a_contradictory_day_keeps_its_own_reason(self) -> None:
        result = self.treasury(debt("2026-11-24", total="100.00"))
        self.assertEqual(result.status, "PARTIAL")
        notes = self.notes("us-treasury-debt-to-penny")
        self.assertIn("INCONSISTENT_TOTAL", notes)
        self.assertNotIn("ALL_ROWS_REJECTED", notes)


if __name__ == "__main__":
    import unittest
    unittest.main()
