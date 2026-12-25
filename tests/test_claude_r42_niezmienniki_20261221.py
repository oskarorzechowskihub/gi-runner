"""GI-I39: jawne niezmienniki znaczeniowe liczb, osobno dla każdego wskaźnika (nie reguła globalna).

Przyczyna (audyt Codexa, runda 4, 21 XII 2026): adaptery WDI sprawdzały tylko typ wartości (magazyn: skończoność), Skarb USA
tylko konwersję tekstu na float, każde pole osobno. Liczba ludności -12, dostęp do elektryczności 125% i dzień długu
z total=100, held_by_public=60, intragovernmental=50 trafiały do magazynu jako zwykłe dane, przebieg OK, rejected=0.

Oczekiwanie (zapisane przed poprawką; dane fikcyjne, zegar 25 XI 2026 09:00 w Warszawie, bez sieci):
- WDI: SP.POP.TOTL < 0 i EG.ELC.ACCS.ZS > 100 odrzucone z jawnym powodem (INVARIANT:<wskaźnik>:<zakres>), poprzednia
  poprawna wartość zostaje bieżąca; granice zakresu przechodzą; wzrost PKB ujemny lub > 100 i handel > 100% PKB przechodzą;
- każdy wskaźnik każdego adaptera WDI ma jawny wpis niezmiennika (także „bez granic”); wskaźniki sektorowe (energia
  odnawialna 0–100, indeks LPI 1–5, badacze na mln 0–1 000 000, B+R ≥ 0);
- Skarb USA: dzień, w którym total ≠ held_by_public + intragovernmental poza tolerancją wynikającą z precyzji tekstów
  (Decimal), odrzucony w całości (żadne z trzech pól), poprzedni poprawny stan zostaje; zgodny dzień (także o różnej
  precyzji) przechodzi; brak jednego pola to nie zero — pozostałe zapisane bez sprawdzania sumy; wartość ujemna odrzuca
  dzień; tekst nieskończony nadal odrzuca tylko swoje pole (VALUE_RANGE, R31).
"""
from __future__ import annotations

from datetime import datetime
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import test_claude_review_sources_20261218 as review  # noqa: E402
from test_claude_r42_tozsamosc_serii_20261221 import ECONOMIES, wdi_page, wdi_row  # noqa: E402
from gi_sources.adapters.usa import UsTreasuryDebtToPenny  # noqa: E402
from gi_sources.adapters.worldbank import WorldBankCoreIndicators  # noqa: E402
from gi_sources.adapters.worldbank_sector_indicators import (WorldBankHistoricalLogistics,  # noqa: E402
                                                             WorldBankRenewableEnergy, WorldBankResearchActivity)

reply = review.reply
TREASURY = r"api\.fiscaldata\.treasury\.gov"
DAY = "2026-11-24"


def debt(total, public, intragov, day: str = DAY) -> dict:
    row = {"record_date": day, "tot_pub_debt_out_amt": total, "debt_held_public_amt": public, "intragov_hold_amt": intragov}
    return {key: value for key, value in row.items() if value is not None}


class Base(review.StoreCase):
    def notes_of(self, source_id: str) -> tuple[dict, dict]:
        run = dict(self.store.runs(source_id, 1)[0])
        return run, json.loads(run["notes_json"] or "{}")

    def reasons(self, notes: dict) -> list[str]:
        return sorted(entry["code"] for entry in notes.get("rejections", []))

    def current(self, series_id: str) -> dict[str, str]:
        return {r[0]: r[1] for r in self.store.db.execute(
            "SELECT period, value_text FROM observations WHERE series_id=? AND is_current=1", (series_id,))}


class WdiInvariants(Base):
    def go(self, adapter, special: dict):
        self.source.on(r"/v2/country\?format=json", reply(ECONOMIES))
        for code in adapter.INDICATORS:
            rows = special.get(code) or [wdi_row(code, "2021", 1.0)]
            self.source.on(r"/indicator/" + code.replace(".", r"\.") + r"\?", wdi_page(rows))
        result = self.run_adapter(adapter)
        self.clock.advance(2 * 86400)
        return (result, *self.notes_of(adapter.source_id))

    def test_negative_population_and_access_above_100_are_rejected(self) -> None:
        population, access = "SP.POP.TOTL", "EG.ELC.ACCS.ZS"
        result, run, notes = self.go(WorldBankCoreIndicators(), {
            population: [wdi_row(population, "2024", 36600000), wdi_row(population, "2023", 0)],
            access: [wdi_row(access, "2024", 100), wdi_row(access, "2023", 0.0)]})
        self.assertEqual((result.status, run["rejected"]), ("OK", 0), run)
        # następny odczyt: te same lata z liczbami sprzecznymi z definicją wskaźnika
        result, run, notes = self.go(WorldBankCoreIndicators(), {
            population: [wdi_row(population, "2024", -12), wdi_row(population, "2023", 0)],
            access: [wdi_row(access, "2024", 125), wdi_row(access, "2023", 100.0001)]})
        # R52-GI-131: dostęp do prądu stracił wszystkie wartości, więc to nie „bez zmian”; ludność ma jeszcze rok 2023
        self.assertEqual((result.status, notes.get("partial_reason"), notes.get("series_without_values")),
                         ("PARTIAL", "SERIES_WITHOUT_VALUES", [access]), run)
        self.assertEqual(run["rejected"], 3, run)
        self.assertEqual(self.reasons(notes), ["INVARIANT:EG.ELC.ACCS.ZS:0..100", "INVARIANT:EG.ELC.ACCS.ZS:0..100",
                                               "INVARIANT:SP.POP.TOTL:>=0"], notes)
        self.assertEqual(self.current("worldbank:%s:POL" % population), {"2024": "36600000", "2023": "0"})   # poprzedni stan
        self.assertEqual(self.current("worldbank:%s:POL" % access), {"2024": "100", "2023": "0.0"})
        self.assertEqual(self.count("SELECT COUNT(*) FROM observations WHERE value_text IN ('-12','125','100.0001')"), 0)

    def test_values_the_definition_allows_pass(self) -> None:
        growth, trade = "NY.GDP.MKTP.KD.ZG", "NE.TRD.GNFS.ZS"
        result, run, notes = self.go(WorldBankCoreIndicators(), {
            growth: [wdi_row(growth, "2020", -5.2), wdi_row(growth, "2021", 120.5)],
            trade: [wdi_row(trade, "2021", 320.5), wdi_row(trade, "2022", 0)]})
        self.assertEqual((result.status, run["rejected"]), ("OK", 0), notes)
        self.assertEqual(self.current("worldbank:%s:POL" % growth), {"2020": "-5.2", "2021": "120.5"})
        self.assertEqual(self.current("worldbank:%s:POL" % trade), {"2021": "320.5", "2022": "0"})

    def test_trade_cannot_be_negative(self) -> None:
        trade = "NE.TRD.GNFS.ZS"
        _result, run, notes = self.go(WorldBankCoreIndicators(), {trade: [wdi_row(trade, "2021", -0.5)]})
        self.assertEqual(self.reasons(notes), ["INVARIANT:NE.TRD.GNFS.ZS:>=0"], run)

    def test_sector_indicators(self) -> None:
        cases = ((WorldBankRenewableEnergy(), {"EG.FEC.RNEW.ZS": ("2021", 101, 99.9)}),
                 (WorldBankHistoricalLogistics(), {"LP.LPI.OVRL.XQ": ("2018", 0.5, 3.2)}),
                 (WorldBankResearchActivity(), {"SP.POP.SCIE.RD.P6": ("2021", -1, 4500.25), "GB.XPD.RSDV.GD.ZS": ("2021", -0.1, 1.46)}))
        for adapter, codes in cases:
            with self.subTest(adapter=adapter.source_id):
                special = {code: [wdi_row(code, year, wrong), wdi_row(code, str(int(year) - 1), right)]
                           for code, (year, wrong, right) in codes.items()}
                result, run, notes = self.go(adapter, special)
                self.assertEqual(result.status, "OK", run)
                self.assertEqual(run["rejected"], len(codes), notes)
                self.assertTrue(all(reason.startswith("INVARIANT:") for reason in self.reasons(notes)), notes)
                for code, (year, _wrong, right) in codes.items():
                    self.assertEqual(self.current("worldbank:%s:POL" % code), {str(int(year) - 1): str(right)})

    def test_every_indicator_has_an_explicit_invariant(self) -> None:
        for adapter in (WorldBankCoreIndicators, WorldBankRenewableEnergy, WorldBankHistoricalLogistics, WorldBankResearchActivity):
            with self.subTest(adapter=adapter.source_id):
                self.assertEqual(sorted(adapter.BOUNDS), sorted(adapter.INDICATORS))


class TreasuryInvariants(Base):
    SOURCE = "us-treasury-debt-to-penny"

    def go(self, *rows):
        self.source.on(TREASURY, reply({"data": list(rows), "meta": {"total-pages": 1, "total-count": len(rows)}}))
        result = self.run_adapter(UsTreasuryDebtToPenny())
        self.clock.advance(12 * 3600)
        return (result, *self.notes_of(self.SOURCE))

    def day(self, day: str = DAY) -> dict[str, str]:
        return {key: self.current("us-treasury:debt:" + key).get(day) for key in ("total", "held_by_public", "intragovernmental")}

    def test_contradictory_day_is_rejected_whole_and_the_previous_day_kept(self) -> None:
        result, run, _ = self.go(debt("110.00", "60.00", "50.00"))
        self.assertEqual((result.status, run["rejected"]), ("OK", 0), run)
        result, run, notes = self.go(debt("100.00", "60.00", "50.00"))
        self.assertEqual(result.status, "PARTIAL", run)
        self.assertEqual(run["rejected"], 1, run)
        self.assertEqual(self.reasons(notes), ["INVARIANT:total=held_by_public+intragovernmental"], notes)
        self.assertEqual(self.day(), {"total": "110.00", "held_by_public": "60.00", "intragovernmental": "50.00"})
        self.assertEqual(self.count("SELECT COUNT(*) FROM observations WHERE value_text='100.00'"), 0)

    def test_first_reading_of_a_contradictory_day_stores_nothing(self) -> None:
        result, run, notes = self.go(debt("100.00", "60.00", "50.00"), debt("90.00", "50.00", "40.00", day="2026-11-23"))
        self.assertEqual((result.status, run["rejected"]), ("PARTIAL", 1), run)
        self.assertEqual(self.reasons(notes), ["INVARIANT:total=held_by_public+intragovernmental"], notes)
        self.assertEqual(self.day(), {"total": None, "held_by_public": None, "intragovernmental": None})
        self.assertEqual(self.day("2026-11-23"), {"total": "90.00", "held_by_public": "50.00", "intragovernmental": "40.00"})

    def test_persistent_mismatch_waits_for_the_regular_source_interval(self) -> None:
        # The response was complete. Fetching the same 400 days every five minutes cannot fix their arithmetic.
        good = debt("90.00", "50.00", "40.00")
        old_bad = debt("100.00", "60.00", "50.00", day="2026-11-23")
        self.go(good)
        previous = self.store.source_state(self.SOURCE)["last_full_success_at"]
        for interval in (12 * 3600, 18 * 3600):
            self.store.configure_source(self.SOURCE, interval_seconds=interval)
            result, run, notes = self.go(good, old_bad)
            state = self.store.source_state(self.SOURCE)
            self.assertEqual((result.status, run["status"], state["last_status"]), ("PARTIAL",) * 3)
            self.assertEqual((result.counters["rejected"], run["rejected"], run["requests"]), (1, 1, 1))
            self.assertEqual(notes["partial_reason"], "INCONSISTENT_TOTAL")
            self.assertEqual(state["last_full_success_at"], previous)
            self.assertEqual((datetime.fromisoformat(state["next_due_at"]) -
                              datetime.fromisoformat(run["finished_at"])).total_seconds(), interval)
        result, run, _ = self.go(good, debt("110.00", "60.00", "50.00", day="2026-11-23"))
        self.assertEqual((result.status, run["rejected"]), ("OK", 0))
        self.assertEqual(self.day("2026-11-23")["total"], "110.00")

    def test_consistent_days_pass_within_the_precision_of_the_texts(self) -> None:
        result, run, notes = self.go(debt("36218605311838.06", "28950000000000.00", "7268605311838.06"),
                                     debt("100.0", "60.04", "40.00", day="2026-11-23"))      # |100.0 − 100.04| ≤ 0.05 + 0.005 + 0.005
        self.assertEqual((result.status, run["rejected"]), ("OK", 0), notes)
        self.assertEqual(self.day()["total"], "36218605311838.06")
        self.assertEqual(self.day("2026-11-23")["total"], "100.0")
        result, run, notes = self.go(debt("100.0", "60.10", "40.00", day="2026-11-20"))     # 0.10 > 0.06
        self.assertEqual(self.reasons(notes), ["INVARIANT:total=held_by_public+intragovernmental"], notes)

    def test_missing_component_is_not_zero(self) -> None:
        result, run, notes = self.go(debt("100.00", "60.00", None))
        self.assertEqual((result.status, run["rejected"]), ("OK", 0), notes)
        self.assertEqual(self.day(), {"total": "100.00", "held_by_public": "60.00", "intragovernmental": None})

    def test_negative_amount_rejects_the_day(self) -> None:
        _result, run, notes = self.go(debt("-10.00", "-20.00", "10.00"))
        self.assertEqual(self.reasons(notes), ["INVARIANT:total>=0"], notes)            # jeden powód na odrzucony dzień
        self.assertEqual(self.day(), {"total": None, "held_by_public": None, "intragovernmental": None})

    def test_non_finite_text_still_rejects_only_its_field(self) -> None:
        _result, run, notes = self.go(debt("Infinity", "60.00", "40.00"))
        self.assertEqual(self.reasons(notes), ["VALUE_RANGE"], notes)
        self.assertEqual(self.day(), {"total": None, "held_by_public": "60.00", "intragovernmental": "40.00"})


if __name__ == "__main__":
    unittest.main()
