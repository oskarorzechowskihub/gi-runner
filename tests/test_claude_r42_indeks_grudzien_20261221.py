"""GI-I41: indeks „grudzień roku poprzedniego = 100” — reguła, nazwa bazy i jednostka jak dla innych indeksów o bazie 100.

Oczekiwanie (zapisane przed poprawką):
- reguła INDEX_BASE100_POINTS, jednostka zmiany „pkt”, opis bazy „grudzień roku poprzedniego = 100” (nie „stała baza”);
- 105 → 110 w tym samym roku: +5 pkt, bez „4,762 %”;
- grudzień → styczeń: baza się zmienia, więc brak zwykłej dynamiki (None) i jawny powód BASE_CHANGED;
- RATIO z jednostką „w %” → punkty procentowe (regresja rozbieżnego rozpoznania);
- indeks o stałej bazie (2015=100) bez zmian: punkty i %.
"""
from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from gi_sources import comparison
from gi_sources.api import Api
from gi_sources.store import Observation, Series, SourceStore

DEC = "INDEX_DECEMBER_PREVIOUS_YEAR_100"


class DecemberBaseIndex(unittest.TestCase):
    def test_rule_names_the_base_and_uses_points(self):
        rule = comparison.rule(DEC, "")
        self.assertEqual(rule["rule"], "INDEX_BASE100_POINTS")
        self.assertEqual(rule["change_unit"], "pkt")
        self.assertIn("grudzień roku poprzedniego = 100", rule["reading"])
        self.assertNotIn("stałej bazie", rule["reading"])

    def test_same_year_change_in_points_only(self):
        change = comparison.change(comparison.rule(DEC, ""), 110.0, 105.0, "2026-03", "2026-02")
        self.assertEqual(change, {"absolute": 5.0, "absolute_unit": "pkt", "percent": None})

    def test_december_to_january_is_not_a_comparable_step(self):
        rule = comparison.rule(DEC, "")
        self.assertIsNone(comparison.change(rule, 100.5, 104.0, "2026-01", "2025-12"))
        self.assertEqual(comparison.not_comparable(rule, "2026-01", "2025-12"), "BASE_CHANGED")
        self.assertIsNone(comparison.not_comparable(rule, "2026-03", "2026-02"))
        self.assertIsNone(comparison.change(rule, 100.5, 104.0))          # bez okresów nie da się potwierdzić wspólnej bazy

    def test_ratio_in_percent_and_fixed_base_unchanged(self):
        self.assertEqual(comparison.rule("RATIO", "w %")["rule"], "PERCENTAGE_POINTS")
        self.assertEqual(comparison.rule("RATIO", "%")["rule"], "PERCENTAGE_POINTS")
        fixed = comparison.rule("INDEX_FIXED_BASE", "2015=100")
        self.assertEqual(fixed["rule"], "INDEX_LEVEL")
        self.assertEqual(comparison.change(fixed, 110.0, 105.0)["percent"], 4.762)

    def test_economy_card_reports_base_change(self):
        with TemporaryDirectory() as temp:
            store = SourceStore(Path(temp) / "gi.sqlite")
            try:
                sid = "gus:dbw:cpi-dec"
                store.put_series(Series(sid, "gus-dbw", "cpi/dec", "CPI, grudzień poprz. roku = 100", "", "M", "PL", DEC,
                                        "https://example.test/cpi", metadata={"dashboard": 1}),
                                 now="2026-02-01T10:00:00Z", parser_version="1", rights_ref="fixture")
                for period, start, end, value in (("2025-12", "2025-12-01", "2025-12-31", "104.0"),
                                                  ("2026-01", "2026-01-01", "2026-01-31", "100.5")):
                    store.put_observation(Observation(sid, period, start, end, value, "c" * 64), run_id="r", now="2026-02-01T10:00:00Z")
                card = Api(Path(temp) / "gi.sqlite", {}).economy_poland(store, {})[0]["cards"][0]
            finally:
                store.close()
        self.assertIsNone(card["change_from_previous"])
        self.assertEqual(card["change_unavailable_reason"], "BASE_CHANGED")


if __name__ == "__main__":
    unittest.main()
