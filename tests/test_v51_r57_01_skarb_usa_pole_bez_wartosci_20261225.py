"""V51 R57-01: pole kwoty Skarbu USA, które zniknęło z każdego dnia odpowiedzi, to nie „bez zmian”.

Debt to the Penny: przebieg czyta 400 dni trzech kwot (ogółem, w rękach publicznych, wewnątrzrządowy). Kwota pusta albo
nieobecna to „nie opublikowano” (nigdy zero), więc pole przemianowane u źródła dawało na 4f58900 przebieg OK bez jednego
odrzucenia: seria traciła wszystkie wartości, a świeżość źródła zostawała FRESH dzięki dwóm pozostałym. Bank Światowy i
GUS BDL mają już na to osłonę (R52-GI-131, ctx.check_values, #167). Oczekiwanie: seria, która miała wartości w oknie
400 dni i w tym przebiegu nie dostała żadnej, daje PARTIAL SERIES_WITHOUT_VALUES (REVIEW_PARSER, bez wczesnego ponowienia),
zapisane wartości zostają; pierwszy przebieg bez historii, brak kwoty w części dni, sprzeczny dzień (INCONSISTENT_TOTAL)
i dni w całości odrzucone (ALL_ROWS_REJECTED) — jak dotąd. Dane TEST_FIXTURE, bez sieci.
"""
from __future__ import annotations

import json
import unittest
from datetime import timedelta

from gi_sources.adapters.usa import UsTreasuryDebtToPenny
from gi_sources.audit_export import next_action_of
from gi_sources.store import utc_text
from tests.test_claude_review_sources_20261218 import StoreCase, reply

SOURCE = "us-treasury-debt-to-penny"


def debt(day, total="110.00", public="60.00", intragov="50.00", drop=()):
    row = {"record_date": day, "tot_pub_debt_out_amt": total, "debt_held_public_amt": public, "intragov_hold_amt": intragov}
    return {key: value for key, value in row.items() if key not in drop}


class TreasuryFieldLost(StoreCase):
    def treasury(self, *rows):
        self.source.on(r"api\.fiscaldata\.treasury\.gov", reply({"data": list(rows), "meta": {"total-pages": 1, "total-count": len(rows)}}))
        result = self.run_adapter(UsTreasuryDebtToPenny())
        self.clock.advance(12 * 3600)
        return result

    def last_notes(self) -> dict:
        return json.loads(self.store.runs(SOURCE, 1)[0]["notes_json"] or "{}")

    def current(self, key: str) -> int:
        return self.count("SELECT COUNT(*) FROM observations WHERE series_id=? AND is_current=1", "us-treasury:debt:" + key)

    def test_a_field_gone_from_every_day_is_not_an_ordinary_run(self) -> None:
        self.assertEqual(self.treasury(debt("2026-11-23"), debt("2026-11-24")).status, "OK")
        result = self.treasury(debt("2026-11-24", drop=("intragov_hold_amt",)), debt("2026-11-25", total="111.00", public="61.00",
                                                                                      drop=("intragov_hold_amt",)))
        self.assertEqual(result.status, "PARTIAL")
        notes = self.last_notes()
        self.assertEqual((notes.get("partial_reason"), notes.get("series_without_values")), ("SERIES_WITHOUT_VALUES", ["intragovernmental"]))
        self.assertEqual(next_action_of("PARTIAL", None, json.dumps(notes)), "REVIEW_PARSER")
        self.assertEqual(self.current("intragovernmental"), 2)                       # zapisane wartości zostają
        self.assertEqual(self.current("total"), 3)                                   # pozostałe pola czytane jak dotąd
        due = self.store.source_state(SOURCE)["next_due_at"]
        self.assertGreaterEqual(due, utc_text(self.clock.now() - timedelta(hours=12) + timedelta(seconds=12 * 3600 - 60)))

    def test_an_empty_text_on_every_day_is_the_same(self) -> None:
        self.treasury(debt("2026-11-24"))
        self.assertEqual(self.treasury(debt("2026-11-24", public=""), debt("2026-11-25", public="")).status, "PARTIAL")
        self.assertEqual(self.last_notes().get("series_without_values"), ["held_by_public"])

    def test_all_fields_present_is_an_ordinary_run(self) -> None:
        self.treasury(debt("2026-11-24"))
        self.assertIn(self.treasury(debt("2026-11-24"), debt("2026-11-25", total="111.00", public="61.00")).status, ("OK", "OK_NO_CHANGE"))
        self.assertNotIn("series_without_values", self.last_notes())

    def test_a_field_missing_on_some_days_only_is_no_alarm(self) -> None:
        self.treasury(debt("2026-11-24"))
        result = self.treasury(debt("2026-11-24"), debt("2026-11-25", total="111.00", public="61.00", drop=("intragov_hold_amt",)))
        self.assertIn(result.status, ("OK", "OK_NO_CHANGE"))

    def test_a_first_run_without_history_is_no_alarm(self) -> None:
        self.assertEqual(self.treasury(debt("2026-11-24", drop=("intragov_hold_amt",))).status, "OK")
        self.assertNotIn("series_without_values", self.last_notes())

    def test_stronger_reasons_keep_their_place(self) -> None:
        self.treasury(debt("2026-11-24"))
        self.treasury(debt("2026-11-25", total="100.00"))
        self.assertEqual(self.last_notes().get("partial_reason"), "INCONSISTENT_TOTAL")
        self.treasury(debt("2026/11/25"))
        self.assertEqual(self.last_notes().get("partial_reason"), "ALL_ROWS_REJECTED")


if __name__ == "__main__":
    unittest.main()
