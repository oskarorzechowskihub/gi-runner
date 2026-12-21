"""GI-I35: niejednoznaczny klucz (seria, okres) w jednej odpowiedzi nie tworzy rewizji przy każdym odczycie.

Przyczyna (audyt Codexa, runda 4, 21 XII 2026): adaptery zapisywały każdy wiersz od razu, a magazyn traktował inny tekst
wartości jako korektę. Dwa wiersze tego samego dnia z różnymi liczbami w jednej odpowiedzi dawały przy każdym cyklu dwie
nowe rewizje (100 → 200 → 100 → 200…), a o wartości końcowej decydowała kolejność wierszy.

Oczekiwanie (zapisane przed poprawką; dane fikcyjne, zegar 25 XI 2026 09:00 w Warszawie, bez sieci):
- Skarb USA, jedna strona z dwoma wierszami 2026-11-24 o różnych kwotach: wszystkie sprzeczne klucze odrzucone
  (DUPLICATE_CONFLICT, oba wiersze), nic nie zapisane pod tym kluczem, 0 rewizji; ten sam odczyt powtórzony — dalej 0 rewizji
  i 0 nowych wpisów feedu; kolejność A/B i B/A daje ten sam stan;
- poprzednia poprawna wartość (wcześniejszy jednoznaczny odczyt) zostaje bez zmian;
- pełna kopia identycznych wierszy = jeden fakt: zapis raz, bez odrzuceń, kolejny odczyt OK_NO_CHANGE;
- dwie osobne, jednoznaczne odpowiedzi (100, potem 200): dokładnie jedna rewizja, powtórka drugiej bez zmian;
- ta sama zasada we wspólnej warstwie dla innego adaptera (EBC: dwa wiersze jednego klucza i dnia z różną stopą).
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import test_claude_review_sources_20261218 as review  # noqa: E402
from gi_sources.adapters.europe import EcbKeyInterestRates  # noqa: E402
from gi_sources.adapters.usa import UsTreasuryDebtToPenny  # noqa: E402
from gi_sources.transport import WireResponse  # noqa: E402

reply = review.reply
DAY = "2026-11-24"
# Wiersze wewnętrznie spójne (ogółem = publiczny + wewnątrzrządowy), różne między sobą: sprzeczność dotyczy tylko duplikatu.
A = {"record_date": DAY, "tot_pub_debt_out_amt": "100.00", "debt_held_public_amt": "60.00", "intragov_hold_amt": "40.00"}
B = {"record_date": DAY, "tot_pub_debt_out_amt": "200.00", "debt_held_public_amt": "120.00", "intragov_hold_amt": "80.00"}
EARLIER = {"record_date": "2026-11-23", "tot_pub_debt_out_amt": "90.00", "debt_held_public_amt": "50.00", "intragov_hold_amt": "40.00"}


def treasury(rows: list[dict]) -> WireResponse:
    return reply({"data": rows, "meta": {"total-count": len(rows), "total-pages": 1}})


class TreasuryDuplicates(review.StoreCase):
    def go(self, rows: list[dict]):
        self.source.on(r"fiscaldata\.treasury\.gov", treasury(rows))
        result = self.run_adapter(UsTreasuryDebtToPenny())
        run = dict(self.store.runs("us-treasury-debt-to-penny", 1)[0])
        self.clock.advance(13 * 3600)
        return result, run, json.loads(run["notes_json"] or "{}")

    def versions(self, key: str = "total", day: str = DAY) -> list[tuple]:
        return [tuple(r) for r in self.store.db.execute(
            "SELECT revision, value_text, is_current FROM observations WHERE series_id=? AND period=? ORDER BY revision",
            ("us-treasury:debt:" + key, day))]

    def feed(self) -> int:
        return self.count("SELECT COUNT(*) FROM changes WHERE entity_kind='series'")

    def test_conflicting_rows_store_nothing_and_never_revise(self) -> None:
        result, run, notes = self.go([EARLIER, A, B])
        self.assertEqual(result.status, "OK", run)                     # inny dzień zapisany, sprzeczny odrzucony
        self.assertEqual(run["observations_new"], 3, run)
        self.assertEqual(self.versions(), [])
        self.assertEqual(run["observations_revised"], 0, run)
        self.assertEqual(run["rejected"], 6, run)                       # 3 pola × 2 wiersze
        self.assertEqual({entry["code"] for entry in notes["rejections"]}, {"DUPLICATE_CONFLICT"})
        feed = self.feed()
        for _ in range(2):                                              # te same bajty jeszcze dwa razy
            result, run, _notes = self.go([EARLIER, A, B])
            self.assertEqual((result.status, run["observations_revised"], run["observations_new"], run["rejected"]),
                             ("OK_NO_CHANGE", 0, 0, 6), run)
            self.assertEqual(self.versions(), [])
            self.assertEqual(self.feed(), feed)

    def test_order_does_not_decide(self) -> None:
        self.go([EARLIER])
        self.go([A, B])
        first = (self.versions(), self.versions("total", "2026-11-23"))
        self.go([B, A])
        self.assertEqual((self.versions(), self.versions("total", "2026-11-23")), first)
        self.assertEqual(first[1], [(1, "90.00", 1)])

    def test_previous_correct_value_is_kept(self) -> None:
        self.go([A])
        self.assertEqual(self.versions(), [(1, "100.00", 1)])
        feed = self.feed()
        result, run, _ = self.go([B, A])
        self.assertEqual(self.versions(), [(1, "100.00", 1)])
        self.assertEqual((run["observations_revised"], run["rejected"]), (0, 6), run)
        self.assertEqual(self.feed(), feed)

    def test_identical_copy_is_one_fact(self) -> None:
        result, run, _ = self.go([A, dict(A)])
        self.assertEqual((result.status, run["rejected"], run["observations_new"]), ("OK", 0, 3), run)
        self.assertEqual(self.versions(), [(1, "100.00", 1)])
        result, run, _ = self.go([dict(A), A])
        self.assertEqual((result.status, run["observations_revised"]), ("OK_NO_CHANGE", 0), run)

    def test_two_separate_answers_are_one_revision(self) -> None:
        self.go([A])
        result, run, _ = self.go([B])
        self.assertEqual(run["observations_revised"], 3, run)
        self.go([B])
        self.assertEqual(self.versions(), [(1, "100.00", 0), (2, "200.00", 1)])


ECB_HEAD = "KEY,FREQ,REF_AREA,CURRENCY,PROVIDER_FM,INSTRUMENT_FM,PROVIDER_FM_ID,DATA_TYPE_FM,TIME_PERIOD,OBS_VALUE,OBS_STATUS\n"


def ecb(*lines: tuple[str, str, str]) -> WireResponse:
    body = ECB_HEAD + "".join("FM.D.U2.EUR.4F.KR.%s.LEV,D,U2,EUR,4F,KR,%s,LEV,%s,%s,A\n" % (code, code, day, value)
                              for code, day, value in lines)
    return WireResponse(200, {"content-type": "text/csv"}, body.encode("utf-8"))


class SharedLayerOtherAdapter(review.StoreCase):
    def go(self, answer: WireResponse):
        self.source.on(r"data-api\.ecb\.europa\.eu", answer)
        result = self.run_adapter(EcbKeyInterestRates())
        self.clock.advance(13 * 3600)
        return result, dict(self.store.runs("ecb-key-interest-rates", 1)[0])

    def test_ecb_duplicate_day_with_two_rates(self) -> None:
        conflicting = ecb(("MRR_FR", DAY, "2.15"), ("DFR", DAY, "2.00"), ("MRR_FR", DAY, "2.40"))
        for _ in range(2):
            result, run = self.go(conflicting)
            self.assertEqual((run["rejected"], run["observations_revised"]), (2, 0), run)
        rows = [tuple(r) for r in self.store.db.execute("SELECT series_id, revision, value_text FROM observations ORDER BY series_id")]
        self.assertEqual(rows, [("ecb:KR:DFR", 1, "2.00")])


if __name__ == "__main__":
    unittest.main()
