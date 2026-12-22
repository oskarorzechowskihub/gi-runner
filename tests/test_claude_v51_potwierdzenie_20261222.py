"""Audyt V51, GI-062: drugie źródło potwierdza wydarzenie tylko z paragonem pobrania zapisanym przed zamknięciem wydania.

Pozostałe warunki (stan rekordu, świeżość, inne hosty) sprawdza IndependentConfirmation w test_claude_v51_newsroom_20261220.
Tam drugi rekord zawsze ma paragon, więc usunięcie tego jednego warunku z newsroom.confirmation nie psuło żadnego testu.
Bez sieci: magazyn tymczasowy (TEST_FIXTURE), kontrolowany zegar.
python -m unittest tests.test_claude_v51_potwierdzenie_20261222 -v"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from gi_sources.store import Link  # noqa: E402
from test_claude_v51_newsroom_20261220 import GOOD, Base  # noqa: E402

OTHER = "b" * 64


class ConfirmationNeedsItsReceipt(Base):
    SOURCES = ("src-a", "src-g")

    def confirmed(self, sha: str) -> tuple[str, int]:
        """Wydarzenie src-a i ten sam fakt w niezależnym src-g (świeżym, zwalidowanym) z odpowiedzi o skrócie `sha`."""
        self.put(self.press("p:src-a:1"))
        self.put(self.press("p:src-g:1", source_id="src-g", sha=sha), at="2026-12-16T10:00:00Z")
        self.store.put_link(Link("p:src-a:1", "SAME_EVENT_AS", "p:src-g:1", {"rule": "fixture"}, status="CANDIDATE_BY_PROXIMITY"),
                            source_id="fixture", now="2026-12-17T10:30:00Z")
        verification = self.event(self.feed(), "p:src-a:1")["verification"]
        return verification["status"], verification["confirmations"]

    def test_with_its_receipt_the_other_source_confirms(self) -> None:
        self.assertEqual(self.confirmed(GOOD), ("VERIFIED_CROSS_SOURCE", 1))

    def test_without_a_receipt_nothing_is_confirmed(self) -> None:
        self.assertEqual(self.confirmed(OTHER), ("VERIFIED_OFFICIAL_SOURCE", 0))

    def test_a_receipt_of_another_source_does_not_count(self) -> None:
        self.receipt("src-a", OTHER)
        self.assertEqual(self.confirmed(OTHER), ("VERIFIED_OFFICIAL_SOURCE", 0))

    def test_a_receipt_from_after_the_cutoff_does_not_count(self) -> None:
        self.receipt("src-g", OTHER, at="2026-12-17T19:45:01Z")
        self.assertEqual(self.confirmed(OTHER), ("VERIFIED_OFFICIAL_SOURCE", 0))


if __name__ == "__main__":
    unittest.main()
