"""GI-I43: ostatni sukces z przyszłości nie jest świeżością — to niespójny zegar.

Przyczyna (audyt Codexa A–D, 21 XII 2026; pokrewne GI-I14, GI-068, SER-I07, R10-R4-01, OPS-D01): runner.freshness liczy
wiek jako `now - last_success_at`; dla znacznika z przyszłości wiek jest ujemny, więc zawsze mniejszy od progu i źródło
dostaje FRESH (np. sukces „za 48 h”). FRESH steruje brakami w pakiecie (briefing), `source_fresh` w newsroomie, statusem
modułu (CONNECTED) i eksportem do portalu.

Oczekiwanie (zapisane przed poprawką; dane fikcyjne, kontrolowany zegar):
- jawna tolerancja rozjazdu zegarów FUTURE_TOLERANCE_SECONDS = 60 (ta sama co w Sergio, SER-I07); sukces do 60 s
  „w przyszłości” jest bieżący (FRESH), powyżej — FUTURE;
- sukces za 48 h → FUTURE, nie FRESH; bieżący → FRESH; stary → STALE; porażka → UNAVAILABLE; brak → NEVER_FETCHED
  (kolejność rozstrzygnięć poza nowym stanem bez zmian);
- status modułu dla FUTURE: UNKNOWN (wartość kontraktu module-status/1) z blokadą CLOCK_INCONSISTENT i działaniem
  CHECK_CLOCK — nie CONNECTED i nie KeyError;
- briefing i newsroom porównują stan z FRESH, więc FUTURE liczy się tam jako brak świeżych danych bez zmian w ich kodzie.
"""
from __future__ import annotations

import sys
import unittest
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import test_claude_review_sources_20261218 as review  # noqa: E402
from gi_sources import audit_export, runner  # noqa: E402
from gi_sources.store import utc_text  # noqa: E402
from test_claude_backoff_host_20261219 import feed  # noqa: E402

SOURCE = "fikcyjna-lista"


class FutureSuccess(unittest.TestCase):
    def setUp(self) -> None:
        self.adapter = feed(SOURCE)      # freshness_seconds = 86400
        self.now = review.START

    def at(self, seconds: float, status: str = "OK") -> dict:
        return {"source_id": SOURCE, "last_status": status, "last_success_at": utc_text(self.now + timedelta(seconds=seconds))}

    def test_a_success_48_hours_ahead_is_not_fresh(self) -> None:
        self.assertEqual(runner.freshness(self.at(48 * 3600), self.adapter, self.now), "FUTURE")

    def test_the_tolerance_is_named_and_inclusive(self) -> None:
        self.assertEqual(runner.FUTURE_TOLERANCE_SECONDS, 60)
        self.assertEqual(runner.freshness(self.at(60), self.adapter, self.now), "FRESH")
        self.assertEqual(runner.freshness(self.at(61), self.adapter, self.now), "FUTURE")

    def test_ordinary_states_are_unchanged(self) -> None:
        self.assertEqual(runner.freshness(self.at(0), self.adapter, self.now), "FRESH")
        self.assertEqual(runner.freshness(self.at(-3600), self.adapter, self.now), "FRESH")
        self.assertEqual(runner.freshness(self.at(-86401), self.adapter, self.now), "STALE")
        self.assertEqual(runner.freshness(self.at(-60, "FAILED_SOURCE_UNAVAILABLE"), self.adapter, self.now), "UNAVAILABLE")
        self.assertEqual(runner.freshness({"last_status": "FAILED_SOURCE_FORMAT"}, self.adapter, self.now), "UNAVAILABLE")
        self.assertEqual(runner.freshness(None, self.adapter, self.now), "NEVER_FETCHED")

    def test_future_outranks_a_failed_status(self) -> None:
        # r43, jeden kontrakt zegara (gi-runner #103, aplikacja GI #36, integracja 0b2c95d): znacznik sukcesu z przyszłości
        # rozstrzyga przed porażką — przy niespójnym zegarze nie wiadomo, czy porażka jest nowsza od sukcesu.
        self.assertEqual(runner.freshness(self.at(300, "FAILED_SOURCE_UNAVAILABLE"), self.adapter, self.now), "FUTURE")
        self.assertEqual(runner.freshness(self.at(60, "FAILED_SOURCE_UNAVAILABLE"), self.adapter, self.now), "UNAVAILABLE")


class FutureSuccessDownstream(review.StoreCase):
    def setUp(self) -> None:
        super().setUp()
        self.adapter = feed(SOURCE)
        self.source.on(r"/" + SOURCE + "$", review.reply({"items": [1]}))
        self.assertEqual(self.run_adapter(self.adapter).status, "OK")
        ahead = utc_text(self.clock.now() + timedelta(hours=48))
        self.store.db.execute("UPDATE source_state SET last_success_at=? WHERE source_id=?", (ahead, SOURCE))
        self.store.db.commit()

    def test_module_status_names_the_clock(self) -> None:
        state = runner.freshness(self.store.source_state(SOURCE), self.adapter, self.clock.now())
        self.assertEqual(state, "FUTURE")
        status = audit_export.module_status(self.store, self.adapter, state)
        self.assertEqual(status["status"], "UNKNOWN")
        self.assertEqual(status["blocker"], "CLOCK_INCONSISTENT")
        self.assertEqual(status["next_action"], "CHECK_CLOCK")


if __name__ == "__main__":
    unittest.main()
