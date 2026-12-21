"""GI-I42: zdanie redakcyjne i oznaczenie flagi z jednej klasyfikacji.

Oczekiwanie (zapisane przed poprawką): flagi p, P, provisional, A:PROV dają w zdaniu „— dane wstępne”,
tak samo jak flag_label = „wstępna”; kontrolne „A”, brak flagi i „e” (szacunkowa) — bez dopisku o danych wstępnych.
"""
from __future__ import annotations

import unittest

from gi_sources import comparison, newsroom

ITEM = {"name": "Inflacja CPI", "value": 4.1, "unit": "%", "period": "2026-11", "previous_value": None, "previous_period": None}


class ProvisionalFlagSentence(unittest.TestCase):
    def sentence(self, flag):
        return newsroom._stat_sentence(dict(ITEM, status_flag=flag))

    def test_equivalent_provisional_flags_give_the_same_sentence(self):
        sentences = {flag: self.sentence(flag) for flag in ("p", "P", "provisional", "A:PROV")}
        for flag, text in sentences.items():
            with self.subTest(flag=flag):
                self.assertEqual(comparison.flag_label(flag), "wstępna")
                self.assertTrue(text.endswith(" — dane wstępne."), text)
        self.assertEqual(len(set(sentences.values())), 1)

    def test_control_flags_without_qualification(self):
        for flag in ("A", None, "", "e"):
            with self.subTest(flag=flag):
                self.assertNotIn("wstępne", self.sentence(flag))
        self.assertFalse(comparison.is_provisional("A"))
        self.assertTrue(comparison.is_provisional(" prov "))


if __name__ == '__main__':
    unittest.main()
