"""V51 R62-01: miara HICP strefy euro pod nowym kodem albo zbiór bez wartości to nie „bez zmian”.

EurostatHicpEuroArea czyta trzy miary (I25, RCH_A, RCH_M) z prc_hicp_minr. Miara pod innym kodem jest pomijana bez odrzucenia
(„other measures exist”), wartość null — jako nieopublikowana. Na 07e1ac3 indeks przeniesiony na nowy rok bazowy (I25 → np.
I30; zmiana bazy właśnie nastąpiła: 2015=100 → 2025=100 z ECOICOP 2) albo odpowiedź z samymi null dawały przebieg OK /
OK_NO_CHANGE: seria traciła wszystkie wartości, a źródło było FRESH. Oczekiwanie: jak Bank Światowy, GUS BDL (#167) —
seria z wartościami w oknie zapytania (24 miesiące) i bez żadnej w tym przebiegu daje PARTIAL SERIES_WITHOUT_VALUES
(REVIEW_PARSER, bez wczesnego ponowienia), zapisane wartości zostają; pełna odpowiedź, brak jednego miesiąca i pierwszy
przebieg bez historii — jak dotąd. Dane TEST_FIXTURE, bez sieci.
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

import test_claude_review_sources_20261218 as review  # noqa: E402
from gi_sources.adapters.europe import EurostatHicpEuroArea  # noqa: E402
from gi_sources.audit_export import next_action_of  # noqa: E402
from test_claude_r42_okresy_eurostat_20261221 import cube  # noqa: E402

SOURCE = "eurostat-hicp-euro-area"
MONTHS = ["2026-08", "2026-09", "2026-10"]


def dataset(units=("I25", "RCH_A", "RCH_M"), months=MONTHS, value=lambda unit, month: 1.5, drop=()):
    cells = {(unit, "EA20", "TOTAL", month): value(unit, month) for unit in units for month in months if (unit, month) not in drop}
    return cube([("unit", list(units)), ("geo", ["EA20"]), ("coicop18", ["TOTAL"]), ("time", list(months))], cells)


class HicpMeasureLost(review.StoreCase):
    def hicp(self, data):
        self.source.on(r"ec\.europa\.eu/eurostat/api/dissemination/statistics/1\.0/data/prc_hicp_minr", review.reply(data))
        result = self.run_adapter(EurostatHicpEuroArea())
        self.clock.advance(12 * 3600)
        return result.status, json.loads(self.store.runs(SOURCE, 1)[0]["notes_json"] or "{}")

    def current(self, unit):
        return self.count("SELECT COUNT(*) FROM observations WHERE series_id=? AND is_current=1", "eurostat:prc_hicp_minr:EA20:TOTAL:" + unit)

    def test_an_index_rebased_under_a_new_code_is_not_an_ordinary_run(self) -> None:
        self.assertEqual(self.hicp(dataset())[0], "OK")
        status, notes = self.hicp(dataset(units=("I30", "RCH_A", "RCH_M")))
        self.assertEqual((status, notes.get("partial_reason"), notes.get("series_without_values")), ("PARTIAL", "SERIES_WITHOUT_VALUES", ["I25"]))
        self.assertEqual(next_action_of("PARTIAL", None, json.dumps(notes)), "REVIEW_PARSER")
        self.assertEqual(self.current("I25"), 3)                               # zapisane wartości zostają

    def test_a_dataset_of_nulls_is_not_an_ordinary_run(self) -> None:
        self.hicp(dataset())
        status, notes = self.hicp(dataset(value=lambda unit, month: None))
        self.assertEqual((status, sorted(notes.get("series_without_values") or [])), ("PARTIAL", ["I25", "RCH_A", "RCH_M"]))

    def test_the_full_answer_and_a_missing_month_are_ordinary_runs(self) -> None:
        self.hicp(dataset())
        self.assertIn(self.hicp(dataset())[0], ("OK", "OK_NO_CHANGE"))
        status, notes = self.hicp(dataset(drop=(("I25", "2026-10"),)))
        self.assertIn(status, ("OK", "OK_NO_CHANGE"))
        self.assertNotIn("series_without_values", notes)

    def test_a_first_run_without_history_is_no_alarm(self) -> None:
        status, notes = self.hicp(dataset(units=("I30", "RCH_A", "RCH_M")))
        self.assertEqual(status, "OK")
        self.assertNotIn("series_without_values", notes)


if __name__ == "__main__":
    unittest.main()
