"""V51 R39-08: wartość w % bez rozpoznanej miary zmienia się w punktach procentowych, nie w procentach procentu.

Kontrakt gi-series-comparison/1 (comparison.py): szeregi procentowe różnią się w p.p., nigdy w procentach procentu. rule()
rozpoznawało to tylko dla miar z listy, RATIO i LEVEL. GUS DBW klasyfikuje miarę po pierwszym członie nazwy sposobu
prezentacji (presentation_facts): inny człon niż „wartość”, „relacja” albo baza =100 daje OTHER — i szereg w „%” dostawał
regułę ABSOLUTE_AND_RELATIVE: wzrost stopy z 5,0 do 5,25 % pokazywany w eksporcie i API jako „+5 %”. Na 8ecb2a5 test pada.
Wystąpienie takiej prezentacji w obecnym słowniku DBW nie jest potwierdzone (HIPOTEZA) — błąd reguły względem kontraktu jest.
Oczekiwanie: jednostka zaczynająca się od „%” = PERCENTAGE_POINTS dla każdej miary poza indeksami; pozostałe reguły bez zmian.
"""
from __future__ import annotations

import unittest

from gi_sources import comparison
from gi_sources.adapters.gus_dbw import presentation_facts


class PercentWithoutKnownMeasure(unittest.TestCase):
    def test_a_dbw_share_in_percent_changes_in_points(self) -> None:
        facts = presentation_facts({"nazwa-sposob-prezentacji": "udział; szereg niewyrównany; nie dotyczy", "oznaczenie-jednostki": "%"})
        self.assertEqual((facts["measure"], facts["unit"]), ("OTHER", "%"))
        rule = comparison.rule(facts["measure"], facts["unit"])
        self.assertEqual(rule["rule"], "PERCENTAGE_POINTS")
        self.assertEqual(comparison.change(rule, "5.25", "5.00"), {"absolute": 0.25, "absolute_unit": "p.p.", "percent": None})

    def test_other_rules_are_unchanged(self) -> None:
        for measure, unit, expected in (("OTHER", "zł", "ABSOLUTE_AND_RELATIVE"), ("LEVEL", "% rocznie", "PERCENTAGE_POINTS"),
                                        ("RATIO", "%", "PERCENTAGE_POINTS"), ("LEVEL", "osoby", "ABSOLUTE_AND_RELATIVE"),
                                        ("INDEX_PREVIOUS_PERIOD_100", "%", "INDEX_BASE100_POINTS"), ("INDEX_FIXED_BASE", "2015=100", "INDEX_LEVEL"),
                                        (None, None, "ABSOLUTE_AND_RELATIVE")):
            with self.subTest(measure=measure, unit=unit):
                self.assertEqual(comparison.rule(measure, unit)["rule"], expected)


if __name__ == "__main__":
    unittest.main()
