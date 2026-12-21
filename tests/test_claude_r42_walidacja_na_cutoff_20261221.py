"""GI-I12 (audyt A–D): pełna historyczna wersja statusu walidacji rekordu, bez domieszki stanu z przyszłości.

SourceStore.record_at(id, until) składał wersję rekordu z chwili `until` z historii rewizji, ale record_revisions nie ma
kolumny validation_status, więc wynik dostawał BIEŻĄCY status walidacji. Zmiana walidacji po cutoffie przestawiała więc
ocenę zamkniętego wydania w obu kierunkach (PARTIAL→VALID weryfikował rekord niepełny w chwili zamknięcia, VALID→PARTIAL
odbierał weryfikację), także w potwierdzeniach niezależnych i w dzienniku (briefing, GI-I25). Status walidacji jest
w treści rekordu (content_sha256), więc każda jego zmiana tworzy rewizję i jest w jej changed_fields.

Bez sieci: magazyn TEST_FIXTURE, źródła-fixture, kontrolowany zegar, fikcyjne rekordy.
python -m unittest discover -s tests -p test_claude_r42_walidacja_na_cutoff_20261221.py -v"""
from __future__ import annotations

import sys
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))

from gi_sources.store import Link  # noqa: E402
from test_claude_v51_newsroom_20261220 import UNTIL, Base  # noqa: E402

BEFORE, AFTER = "2026-12-17T10:00:00Z", "2026-12-17T20:00:00Z"     # w oknie wydania 17 XII i po jego cutoffie (19:45Z)


class Validation(Base):
    def record(self, canonical_id: str, statuses: list[tuple[str, str]], source_id: str = "src-a") -> None:
        """Kolejne wersje tego samego rekordu: (chwila zapisu, status walidacji); treść poza walidacją bez zmian."""
        base = self.press(canonical_id, source_id=source_id)
        for at, status in statuses:
            self.put(replace(base, validation_status=status), at=at)


class RecordAtTheMoment(Validation):
    def test_partial_then_valid_after_the_moment(self) -> None:
        self.record("p:src-a:1", [(BEFORE, "PARTIAL"), (AFTER, "VALID")])
        then = self.store.record_at("p:src-a:1", UNTIL)
        self.assertEqual((then["validation_status"], then["revision"], then["last_changed_at"]), ("PARTIAL", 1, BEFORE))
        self.assertEqual(self.store.record("p:src-a:1")["validation_status"], "VALID")          # stan bieżący bez zmian

    def test_valid_then_partial_after_the_moment(self) -> None:
        self.record("p:src-a:1", [(BEFORE, "VALID"), (AFTER, "PARTIAL")])
        self.assertEqual(self.store.record_at("p:src-a:1", UNTIL)["validation_status"], "VALID")

    def test_middle_revision_of_three(self) -> None:
        self.record("p:src-a:1", [("2026-12-17T08:00:00Z", "VALID"), (BEFORE, "PARTIAL"), (AFTER, "VALID"),
                                  ("2026-12-17T21:00:00Z", "UNKNOWN")])
        then = self.store.record_at("p:src-a:1", UNTIL)
        self.assertEqual((then["validation_status"], then["revision"]), ("PARTIAL", 2))
        self.assertEqual(self.store.record_at("p:src-a:1", "2026-12-17T09:00:00Z")["validation_status"], "VALID")

    def test_record_unchanged_since_the_moment_is_the_current_one(self) -> None:
        self.record("p:src-a:1", [(BEFORE, "PARTIAL")])
        self.assertEqual(self.store.record_at("p:src-a:1", UNTIL), self.store.record("p:src-a:1"))


class EditionUsesTheValidationAtCutoff(Validation):
    def test_validated_only_after_cutoff_is_not_verified(self) -> None:
        self.record("p:src-a:1", [(BEFORE, "PARTIAL"), (AFTER, "VALID")])
        verification = self.event(self.feed(), "p:src-a:1")["verification"]
        self.assertEqual((verification["status"], verification["missing"]), ("NEEDS_CHECK", ["validation_valid"]))

    def test_invalidated_only_after_cutoff_stays_verified(self) -> None:
        self.record("p:src-a:1", [(BEFORE, "VALID"), (AFTER, "PARTIAL")])
        self.assertEqual(self.event(self.feed(), "p:src-a:1")["verification"]["status"], "VERIFIED_OFFICIAL_SOURCE")


class ConfirmationUsesTheValidationAtCutoff(Validation):
    SOURCES = ("src-a", "src-g")

    def setUp(self) -> None:
        super().setUp()
        self.put(self.press("p:src-a:1"))
        self.store.put_link(Link("p:src-a:1", "SAME_EVENT_AS", "p:src-g:2", {"rule": "fixture"}, status="CANDIDATE_BY_PROXIMITY"),
                            source_id="fixture", now="2026-12-17T10:30:00Z")

    def verification(self) -> tuple:
        found = self.event(self.feed(), "p:src-a:1")["verification"]
        return found["status"], found["confirmations"]

    def test_confirming_record_invalidated_after_cutoff_still_confirms(self) -> None:
        self.record("p:src-g:2", [("2026-12-16T10:00:00Z", "VALID"), (AFTER, "PARTIAL")], source_id="src-g")
        self.assertEqual(self.verification(), ("VERIFIED_CROSS_SOURCE", 1))

    def test_confirming_record_validated_after_cutoff_does_not_confirm(self) -> None:
        self.record("p:src-g:2", [("2026-12-16T10:00:00Z", "PARTIAL"), (AFTER, "VALID")], source_id="src-g")
        self.assertEqual(self.verification(), ("VERIFIED_OFFICIAL_SOURCE", 0))


if __name__ == "__main__":
    import unittest
    unittest.main()
