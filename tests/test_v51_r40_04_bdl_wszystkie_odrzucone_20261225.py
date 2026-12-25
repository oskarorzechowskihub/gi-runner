"""V51 R40-04: GUS BDL (dane regionalne: Polska i 16 województw) — odpowiedzi, w których każdą wartość odrzucono, nie są
„bez zmian”.

Przed poprawką (83a767d + R39): po zmianie formatu u źródła (np. wartość jako tekst) wszystkie wartości są odrzucane
(FIELD_TYPE), a przebieg kończy się OK_NO_CHANGE — źródło FRESH i pokrycie FULL dla danych województw na mapie, choć nic
nie przeczytano. Klasa jak R39-03 i R40-03. Oczekiwanie: PARTIAL z ALL_ROWS_REJECTED; poprawne odpowiedzi = jak dotąd;
lata bez wartości (atrybut „brak informacji”) = jak dotąd. Dane TEST_FIXTURE, bez sieci.
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_claude_r42_data_zbioru_20261221 as base  # noqa: E402
from gi_sources.adapters.gus_bdl import VOIVODESHIPS, GusBdlRegional  # noqa: E402


class AllBdlValuesRejected(base.review.StoreCase):
    def serve(self, value, attr: int = 1) -> None:
        self.source.on(r"/attributes\?", base.reply({"results": [{"id": 1, "name": "wartość", "symbol": ""}]}))

        def unit(unit_id: str, name: str) -> dict:
            return {"id": unit_id, "name": name, "values": [{"year": "2024", "val": value, "attrId": attr}]}

        def data(_url, match):
            variable, level = int(match.group(1)), int(match.group(2))
            units = [unit("000000000000", "POLSKA")] if level == 0 else \
                [unit("01%s00000000" % code, "WOJ. %s" % code) for code in sorted(VOIVODESHIPS)]
            return base.reply({"variableId": variable, "totalRecords": len(units), "lastUpdate": "2026-11-20T07:15:00", "results": units})
        self.source.on(r"/data/by-variable/(\d+)\?.*unit-level=(\d)", data)

    def notes(self) -> dict:
        return json.loads(self.store.runs(GusBdlRegional.source_id, 1)[0]["notes_json"] or "{}")

    def test_every_value_rejected_is_partial(self) -> None:
        self.serve("10.5")
        result = self.run_adapter(GusBdlRegional())
        self.assertEqual(result.status, "PARTIAL")
        self.assertEqual(self.notes()["partial_reason"], "ALL_ROWS_REJECTED")

    def test_valid_values_as_before(self) -> None:
        self.serve(10.5)
        self.assertEqual(self.run_adapter(GusBdlRegional()).status, "OK")
        self.assertNotIn("partial_reason", self.notes())

    def test_no_information_is_not_a_rejection(self) -> None:
        self.serve(None, attr=2)                              # attribute outside the plain-value set: not a value, not an error
        self.assertIn(self.run_adapter(GusBdlRegional()).status, ("OK", "OK_NO_CHANGE"))
        self.assertNotIn("partial_reason", self.notes())


if __name__ == "__main__":
    unittest.main()
