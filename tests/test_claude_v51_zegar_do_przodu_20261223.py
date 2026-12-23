"""Zegar, który się spieszył: zapytania zapisane z datą z przyszłości nie zajmują limitu źródła — regresja 23 XII 2026.

Okno limitu dostawcy nie miało górnej granicy, więc po poprawieniu zegara dziennik pobrań z datą np. o 30 dni późniejszą
wypełniał każde kolejne okno i źródło było pomijane (SKIPPED_REQUEST_WINDOW) aż do tamtej daty. Granica jest wspólną regułą
zegara GI-I43: teraz + FUTURE_TOLERANCE_SECONDS. Źródło fikcyjne, kontrolowany zegar, bez sieci."""
from __future__ import annotations

import sys
import unittest
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import test_claude_review_sources_20261218 as review  # noqa: E402
from gi_sources.adapter import Limits  # noqa: E402
from gi_sources.store import utc_text  # noqa: E402
from test_claude_backoff_host_20261219 import feed  # noqa: E402

SOURCE = "fikcyjna-lista"
WINDOW = 3600


class RequestWindow(review.StoreCase):
    def setUp(self) -> None:
        super().setUp()
        self.adapter = feed(SOURCE)
        self.adapter.limits = Limits(minimum_interval_seconds=0.0, max_requests_per_run=1, window_seconds=WINDOW, window_max_requests=2)
        self.source.on(r"/" + SOURCE + "$", review.reply({"items": [1]}))
        self.today = self.clock.moment

    def statuses(self, count: int) -> list[str]:
        return [self.run_adapter(self.adapter).status for _ in range(count)]

    def test_requests_from_a_clock_that_ran_ahead_do_not_block_the_source(self) -> None:
        self.clock.moment = self.today + timedelta(days=30)
        self.assertEqual(self.statuses(3), ["OK", "OK_NO_CHANGE", "SKIPPED_REQUEST_WINDOW"])
        self.clock.moment = self.today                                  # zegar poprawiony; przed poprawką trzy razy SKIPPED…
        self.assertEqual(self.statuses(3), ["OK_NO_CHANGE", "OK_NO_CHANGE", "SKIPPED_REQUEST_WINDOW"])      # limit działa dalej

    def test_both_ends_of_the_window(self) -> None:
        for seconds, counted in ((-WINDOW - 1, False), (-WINDOW, True), (60, True), (61, False)):
            with self.subTest(seconds=seconds):
                self.store.db.execute("DELETE FROM fetch_receipts")
                self.store.db.commit()
                self.clock.moment = self.today
                for attempt in (1, 2):
                    self.store.record_fetch(run_id="fixture", source_id=SOURCE, url="https://api.example.gov.pl/", attempt=attempt, status=200,
                                            requested_at=utc_text(self.today + timedelta(seconds=seconds)), outcome="HTTP_200", byte_length=1,
                                            elapsed_ms=1, response_sha256=None, etag=None, last_modified=None)
                self.assertEqual(self.statuses(1) == ["SKIPPED_REQUEST_WINDOW"], counted)


if __name__ == "__main__":
    unittest.main()
