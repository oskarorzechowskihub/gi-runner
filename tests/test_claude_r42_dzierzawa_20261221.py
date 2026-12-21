"""GI-I08: dzierżawa źródła zwalniana także po awarii przygotowania przebiegu.

Przyczyna (audyt Codexa A–D, runda 1, 21 XII 2026): run_source bierze dzierżawę `source:<id>` i dopiero kilkanaście linii
dalej wchodzi w blok try/finally, który ją zwalnia. Wyjątek w tym odcinku — odczyt limitu kroczącego
(`store.requests_since`, np. „database is locked”), budowa klienta HTTP (`HttpClient`) albo kontekstu przebiegu
(`_RunContext`) — wychodzi z funkcji z dzierżawą zapisaną w bazie. Następny przebieg tego źródła dostaje
SKIPPED_ALREADY_RUNNING aż do wygaśnięcia dzierżawy (limits.max_run_seconds).

Oczekiwanie (zapisane przed poprawką; dane fikcyjne, kontrolowany zegar, bez sieci):
- wyjątek przygotowania nadal wychodzi do wywołującego (awaria nie jest maskowana ani zamieniana na status);
- dzierżawa `source:<id>` nie istnieje po wyjątku;
- natychmiastowy kolejny przebieg startuje (nie SKIPPED_ALREADY_RUNNING) i kończy się normalnie;
- dzierżawa innego posiadacza nie jest zwalniana (zwolnienie dotyczy tylko własnej);
- ścieżka SKIPPED_REQUEST_WINDOW bez zmian.
"""
from __future__ import annotations

import sqlite3
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import test_claude_review_sources_20261218 as review  # noqa: E402
from gi_sources import runner  # noqa: E402
from gi_sources.adapter import Limits  # noqa: E402
from test_claude_backoff_host_20261219 import SEJM, feed  # noqa: E402

SOURCE = "fikcyjna-lista"
LEASE = "source:" + SOURCE


def windowed():
    adapter = feed(SOURCE)
    adapter.limits = Limits(minimum_interval_seconds=0.0, max_requests_per_run=1, window_seconds=3600, window_max_requests=50)
    return adapter


class LeaseAfterSetupFailure(review.StoreCase):
    def setUp(self) -> None:
        super().setUp()
        self.adapter = windowed()
        self.source.on(r"/" + SOURCE + "$", review.reply({"items": [1, 2]}))

    def lease(self):
        return self.store.lease(LEASE)

    def assert_next_run_starts(self) -> None:
        self.assertIsNone(self.lease(), "dzierżawa została po wyjątku przygotowania przebiegu")
        result = self.run_adapter(self.adapter)
        self.assertEqual(result.status, "OK")
        self.assertIsNone(self.lease())

    def test_quota_read_failure_releases_the_lease(self) -> None:
        with mock.patch.object(self.store, "requests_since", side_effect=sqlite3.OperationalError("database is locked")):
            with self.assertRaises(sqlite3.OperationalError):
                self.run_adapter(self.adapter)
        self.assert_next_run_starts()

    def test_client_construction_failure_releases_the_lease(self) -> None:
        with mock.patch.object(runner, "HttpClient", side_effect=ValueError("niepoprawne limity")):
            with self.assertRaises(ValueError):
                self.run_adapter(self.adapter)
        self.assert_next_run_starts()

    def test_context_construction_failure_releases_the_lease(self) -> None:
        with mock.patch.object(runner, "_RunContext", side_effect=RuntimeError("kontekst")):
            with self.assertRaises(RuntimeError):
                self.run_adapter(self.adapter)
        self.assert_next_run_starts()

    def test_a_lease_held_by_another_holder_is_left_alone(self) -> None:
        self.assertTrue(self.store.acquire_lease(LEASE, "inny-proces", self.clock.now(), 600))
        result = self.run_adapter(self.adapter)
        self.assertEqual(result.status, "SKIPPED_ALREADY_RUNNING")
        self.assertEqual(self.lease()["holder"], "inny-proces")

    def test_full_rolling_window_still_skips_and_releases(self) -> None:
        self.adapter.limits = Limits(minimum_interval_seconds=0.0, max_requests_per_run=1, window_seconds=3600, window_max_requests=1)
        self.assertEqual(self.run_adapter(self.adapter).status, "OK")
        self.assertEqual(self.run_adapter(self.adapter).status, "SKIPPED_REQUEST_WINDOW")
        self.assertIsNone(self.lease())


if __name__ == "__main__":
    unittest.main()
