"""R31 (M04): liczba podana TEKSTEM, która rozwija się do ±Inf/NaN, nie trafia do magazynu ani do API. Bez sieci.
python -m unittest tests.test_claude_r31_nonfinite_values -v

GI-029 (transport.decode_json) odrzuca 1e309 i NaN/Infinity jako liczby JSON. Źródła podające liczby tekstem omijały tę
kontrolę: Skarb USA (pola "tot_pub_debt_out_amt": "…" sprawdzane tylko float(text)) i CSV EBC (decimal_text odrzucał tylko
nan/inf/-inf, nie „Infinity”, „+inf”, „1e999”). Skutek: observations.value = inf, a API (server.respond → json.dumps)
zwracało `Infinity` — JSON.parse w przeglądarce rzuca SyntaxError. Teraz: jeden rekord odrzucony (VALUE_RANGE / FIELD_TYPE),
policzony w rejected, pozostałe zapisane, źródło OK. Kopia rzeczywistej bazy gen1739: 64 491 obserwacji, 0 nieskończonych.
"""
from __future__ import annotations

import json
import math
import unittest

import test_claude_review_sources_20261218 as review
from gi_sources import api
from gi_sources.adapter import SchemaError
from gi_sources.adapters.europe import EcbKeyInterestRates, decimal_text
from gi_sources.adapters.usa import UsTreasuryDebtToPenny
from gi_sources.store import Observation, StoreError

TREASURY = r"api\.fiscaldata\.treasury\.gov"


class TreasuryTextNumbers(review.StoreCase):
    def run_treasury(self, total, public, intragov="7000000000000.12"):
        self.source.on(TREASURY, review.reply({"data": [{"record_date": "2026-11-24", "tot_pub_debt_out_amt": total,
                                                          "debt_held_public_amt": public, "intragov_hold_amt": intragov}],
                                               "meta": {"total-pages": 1, "total-count": 1}}))
        result = self.run_adapter(UsTreasuryDebtToPenny())
        return result, dict(self.store.runs("us-treasury-debt-to-penny", 1)[0])

    def test_text_infinity_and_overflow_are_one_rejection_each_and_never_stored(self):
        for total, public in (("Infinity", "1e999"), ("+inf", "-Infinity"), ("NaN", "nan")):
            with self.subTest(total=total, public=public):
                self.setUp()
                result, run = self.run_treasury(total, public)
                self.assertEqual(result.status, "OK", run)
                self.assertEqual(run["rejected"], 2)
                self.assertIn("VALUE_RANGE", run["notes_json"])
                rows = self.store.db.execute("SELECT series_id, value, value_text FROM observations").fetchall()
                self.assertEqual([tuple(r) for r in rows],
                                 [("us-treasury:debt:intragovernmental", 7000000000000.12, "7000000000000.12")])

    def test_api_answer_is_strict_json(self):
        self.run_treasury("Infinity", "36218601882012.88")
        observations = [api._observation(dict(row)) for row in self.store.db.execute("SELECT * FROM observations")]
        self.assertEqual(len(observations), 2)
        json.dumps(observations, allow_nan=False)                # rzucałoby ValueError przy `Infinity`

    def test_store_refuses_a_non_finite_value_from_any_caller(self):
        observation = Observation(series_id="x:y", period="2026-11-24", period_start="2026-11-24", period_end="2026-11-24",
                                  value_text="1e999", response_sha256="0" * 64)
        with self.assertRaises(StoreError) as refused:
            self.store.put_observation(observation, run_id="r", now=self.now_text())
        self.assertEqual(refused.exception.code, "VALUE_NOT_FINITE")


class EcbDecimalText(unittest.TestCase):
    def test_every_spelling_of_a_non_finite_number_is_refused(self):
        for text in ("nan", "NaN", "inf", "-inf", "+inf", "Infinity", "-Infinity", "infinity", "1e999", "-1e400", ""):
            with self.subTest(text=text), self.assertRaises(SchemaError):
                decimal_text(text, "ecb[0].OBS_VALUE")

    def test_finite_decimals_keep_their_exact_text(self):
        for text in ("4.15", "0", "-0.5", "1e3", " 3.75 "):
            with self.subTest(text=text):
                self.assertEqual(decimal_text(text, "w"), text.strip())
                self.assertTrue(math.isfinite(float(decimal_text(text, "w"))))


class EcbCsvRow(review.StoreCase):
    def test_csv_infinity_is_a_rejected_row_not_a_stored_rate(self):
        csv_text = ("KEY,FREQ,REF_AREA,CURRENCY,PROVIDER_FM,INSTRUMENT_FM,PROVIDER_FM_ID,DATA_TYPE_FM,TIME_PERIOD,OBS_VALUE,OBS_STATUS\n"
                    "FM.D.U2.EUR.4F.KR.MRR_FR.LEV,D,U2,EUR,4F,KR,MRR_FR,LEV,2026-11-24,Infinity,A\n"
                    "FM.D.U2.EUR.4F.KR.DFR.LEV,D,U2,EUR,4F,KR,DFR,LEV,2026-11-24,2.00,A\n")
        self.source.on(r"data-api\.ecb\.europa\.eu", review.WireResponse(200, {"content-type": "text/csv"}, csv_text.encode()))
        result = self.run_adapter(EcbKeyInterestRates())
        run = dict(self.store.runs("ecb-key-interest-rates", 1)[0])
        values = [tuple(r) for r in self.store.db.execute("SELECT value_text FROM observations")]
        self.assertNotIn(("Infinity",), values, run)
        self.assertIn(("2.00",), values, run)                     # sąsiedni poprawny wiersz zapisany
        self.assertEqual(run["rejected"], 1, run)
        self.assertIn(result.status, ("OK", "OK_NO_CHANGE"), run)


if __name__ == "__main__":
    unittest.main()
