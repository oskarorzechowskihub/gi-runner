"""Odbiór V51 R40-02: „ten sam identyfikator dwa razy” jest sprzecznością tylko w jednej odpowiedzi.

Łatka R40-02 porównywała rekordy całego przebiegu. Źródła czytane stronami mogą podać ten sam rekord dwa razy w dwóch
odpowiedziach, bo zmienił się między nimi: druga treść jest wtedy nowsza. Odrzucona przepadała, bo kursor interpelacji (i zmian
aktów) szedł za nią dalej. Tak samo w jednej odpowiedzi, gdy źródło samo podaje późniejszą chwilę zmiany drugiej wersji.
Dane TEST_FIXTURE, bez sieci.
"""
from __future__ import annotations

import unittest

from gi_sources import coverage
from gi_sources.adapters.sejm import SejmInterpellations
from tests.test_claude_review_sources_20261218 import SEJM, SejmCase, interpellation, reply


class OneNumberInTwoAnswers(SejmCase):
    source_id = "sejm-interpellations"

    def serve(self, *pages: list) -> None:
        self.source.on(SEJM + r"/term10/interpellations\?", *[reply(page) for page in pages])

    def item(self, number: int, modified: str, title: str) -> dict:
        return dict(interpellation(number, modified), title=title)

    def first_page(self) -> list:
        return [self.item(n, "2026-11-23T10:00:%02d" % n, "Interpelacja %d" % n) for n in range(1, 51)]

    def test_an_item_changed_between_two_pages_keeps_the_newer_content(self) -> None:
        self.serve(self.first_page(), [self.item(7, "2026-11-23T11:00:00", "Interpelacja 7 po zmianie"),
                                       self.item(51, "2026-11-23T11:30:00", "Interpelacja 51")])
        result = self.run_adapter(SejmInterpellations())
        self.assertEqual(result.counters["rejected"], 0, self.notes(self.source_id))
        self.assertEqual(self.store.record("sejm:10:interpellation:7")["title"], "Interpelacja 7 po zmianie")
        self.assertEqual(self.store.checkpoint(self.source_id, "modified_since"), "2026-11-23T11:30:00")   # nie wróci do nr 7

    def test_a_later_stated_change_in_the_same_answer_is_the_newer_version(self) -> None:
        self.serve([self.item(7, "2026-11-23T10:00:00", "Interpelacja 7"),
                    self.item(7, "2026-11-23T11:00:00", "Interpelacja 7 po zmianie"),
                    self.item(8, "2026-11-23T11:30:00", "Interpelacja 8")])
        for _ in range(3):
            result = self.run_adapter(SejmInterpellations())
            self.assertEqual(result.counters["rejected"], 0, self.notes(self.source_id))
            self.assertEqual(self.store.record("sejm:10:interpellation:7")["title"], "Interpelacja 7 po zmianie")
            self.clock.advance(6 * 3600)
        self.assertEqual(self.count("SELECT COUNT(*) FROM record_revisions WHERE canonical_id='sejm:10:interpellation:7'"), 2)

    def test_the_same_stated_change_with_other_content_is_a_conflict(self) -> None:
        self.serve([self.item(7, "2026-11-23T10:00:00", "Wersja A"), self.item(7, "2026-11-23T10:00:00", "Wersja B")])
        for _ in range(3):
            result = self.run_adapter(SejmInterpellations())
            self.assertEqual(result.counters["rejected"], 1)
            self.assertIn("CONFLICTING_DUPLICATE", self.notes(self.source_id))
            self.clock.advance(6 * 3600)
        self.assertEqual(self.store.record("sejm:10:interpellation:7")["title"], "Wersja A")
        self.assertEqual(self.count("SELECT COUNT(*) FROM record_revisions"), 1)


class ChannelIslands(unittest.TestCase):
    def test_the_world_bank_code_of_the_channel_islands_is_not_a_state(self) -> None:
        """H-R40-c: Bank Światowy podaje Wyspy Normandzkie kodem JG spoza ISO (5 szeregów w bazie): to terytorium, nie państwo."""
        self.assertIn("JG", coverage.TERRITORIES)


if __name__ == "__main__":
    unittest.main()
