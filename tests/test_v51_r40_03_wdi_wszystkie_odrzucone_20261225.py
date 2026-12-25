"""V51 R40-03: WDI (Bank Światowy: wskaźniki podstawowe, energia, logistyka, B+R) — odpowiedź, w której każdy wiersz
odrzucono, nie jest „bez zmian”.

Przed poprawką (83a767d + R39): po zmianie formatu u źródła (np. wartość jako tekst) wszystkie wiersze są odrzucane, a przebieg
kończy się OK_NO_CHANGE — źródło FRESH i pokrycie FULL w API, eksporcie portalu i stanie kanału, choć nic nie przeczytano.
Ta sama klasa co R39-01/03/04 (RSS, EBC, Skarb USA, KPRM). Oczekiwanie: PARTIAL z ALL_ROWS_REJECTED; jeden przyjęty wiersz =
jak dotąd; odpowiedź bez opublikowanych wartości (same null) = jak dotąd (to nie odrzucenie). Dane TEST_FIXTURE, bez sieci.
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_claude_r42_strony_wdi_20261221 as wdi  # noqa: E402
from gi_sources.adapters.worldbank import WorldBankCoreIndicators  # noqa: E402
from gi_sources.adapters.worldbank_sector_indicators import WorldBankRenewableEnergy  # noqa: E402

page, row = wdi.page, wdi.row


class AllWdiRowsRejected(wdi.review.StoreCase):
    def script(self, adapter, special: dict) -> None:
        self.source.on(r"/v2/country\?format=json", wdi.reply(wdi.ECONOMIES))
        for code in adapter.INDICATORS:
            self.source.on(r"/indicator/" + code.replace(".", r"\.") + r"\?", special.get(code) or page(code, [row(code)]))

    def go(self, adapter):
        result = self.run_adapter(adapter)
        run = dict(self.store.runs(adapter.source_id, 1)[0])
        return result, run, json.loads(run["notes_json"] or "{}")

    def test_every_row_rejected_is_partial(self) -> None:
        for adapter in (WorldBankCoreIndicators(), WorldBankRenewableEnergy()):
            with self.subTest(source=adapter.source_id):
                self.script(adapter, {code: page(code, [dict(row(code), value="1.0")]) for code in adapter.INDICATORS})
                result, run, notes = self.go(adapter)
                self.assertEqual(result.status, "PARTIAL", run)
                self.assertEqual(notes["partial_reason"], "ALL_ROWS_REJECTED")
                self.clock.advance(8 * 86400)

    def test_one_accepted_row_keeps_the_run_as_before(self) -> None:
        adapter = WorldBankCoreIndicators()
        codes = list(adapter.INDICATORS)
        self.script(adapter, {code: page(code, [dict(row(code), value="1.0")]) for code in codes[1:]})
        result, run, notes = self.go(adapter)
        self.assertEqual(result.status, "OK", run)
        self.assertNotIn("partial_reason", notes)

    def test_no_published_value_is_not_a_rejection(self) -> None:
        adapter = WorldBankRenewableEnergy()
        self.script(adapter, {code: page(code, [dict(row(code), value=None)]) for code in adapter.INDICATORS})
        result, run, notes = self.go(adapter)
        self.assertIn(result.status, ("OK", "OK_NO_CHANGE"), run)
        self.assertNotIn("partial_reason", notes)


if __name__ == "__main__":
    unittest.main()
