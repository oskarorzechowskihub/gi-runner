"""Świeżość mówi o ostatnim udanym sprawdzeniu, nie o wieku danych — regresja 22 XII 2026.

Próg świeżości porównuje się z czasem od ostatniego udanego sprawdzenia, a GUS BDL (500 dni), WDI (400), Eurostat (120)
i HICP strefy euro (40) miały go ustawiony według tego, jak rzadko wychodzą dane. Gdy nikt źródła nie sprawdzał
(komputer albo harmonogram wyłączony, przebiegi przerywane), przez miesiące było „Aktualne”.
Testy padają na 657c90d poza `test_the_default_interval_leaves_the_threshold_of_the_source`, który pilnuje progów źródeł."""
from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from gi_sources.registry import build_adapters
from gi_sources.runner import MAX_FAILURE_BACKOFF_SECONDS, freshness
from gi_sources.store import utc_text

NOW = datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)
ADAPTERS = build_adapters()
SLOW_DATA = ("gus-bdl-statistics", "worldbank-wdi-core", "eurostat-eu-core", "eurostat-hicp-euro-area")


def state(adapter, age: timedelta, status: str = "OK_NO_CHANGE", interval: int | None = None) -> dict:
    return {"last_success_at": utc_text(NOW - age), "last_status": status,
            "interval_seconds": interval or adapter.schedule.interval_seconds}


class ThresholdsFollowTheCadence(unittest.TestCase):
    def test_every_threshold_is_a_few_planned_checks(self) -> None:
        for source_id, adapter in ADAPTERS.items():
            with self.subTest(source=source_id):
                plan = adapter.schedule
                self.assertGreater(plan.freshness_seconds, max(plan.interval_seconds, plan.quiet_interval_seconds))
                self.assertLessEqual(plan.freshness_seconds, max(14 * 86400, 5 * plan.interval_seconds))

    def test_sources_of_rare_data(self) -> None:
        for source_id in SLOW_DATA:
            adapter = ADAPTERS[source_id]
            with self.subTest(source=source_id):
                # Dane roczne bez zmian, ale sprawdzone wczoraj: w porządku.
                self.assertEqual(freshness(state(adapter, timedelta(days=1)), adapter, NOW), "FRESH")
                # Jedno nieudane sprawdzenie i ponowienie po najdłuższej przerwie to jeszcze nie „dawno”.
                self.assertGreater(adapter.schedule.freshness_seconds, 2 * adapter.schedule.interval_seconds + MAX_FAILURE_BACKOFF_SECONDS)
                for status in ("OK", "OK_NO_CHANGE", "PARTIAL", "INTERRUPTED"):
                    self.assertEqual(freshness(state(adapter, timedelta(days=60), status), adapter, NOW), "STALE", status)
                self.assertEqual(freshness(state(adapter, timedelta(days=60), "FAILED_SOURCE_UNAVAILABLE"), adapter, NOW), "UNAVAILABLE")

    def test_a_longer_interval_set_by_the_owner_is_not_late(self) -> None:
        # Ustawienie źródła pozwala na odstęp do 7 dni; próg liczony z odstępu domyślnego zgłaszałby zaległość przed terminem.
        adapter, week = ADAPTERS["eurostat-eu-core"], 7 * 86400
        self.assertEqual(freshness(state(adapter, timedelta(seconds=week), interval=week), adapter, NOW), "FRESH")
        self.assertEqual(freshness(state(adapter, timedelta(seconds=week + MAX_FAILURE_BACKOFF_SECONDS), interval=week), adapter, NOW), "FRESH")
        self.assertEqual(freshness(state(adapter, timedelta(seconds=week + MAX_FAILURE_BACKOFF_SECONDS + 1), interval=week), adapter, NOW), "STALE")
        # Krótszy odstęp nie skraca progu: to próg źródła, nie częstotliwość wybrana w ustawieniach. Wydłużony, ale z zapasem
        # w progu (doba przy progu 5 dni), też go nie skraca.
        for interval in (900, 86400):
            self.assertEqual(freshness(state(adapter, timedelta(days=4), interval=interval), adapter, NOW), "FRESH", interval)

    def test_the_default_interval_leaves_the_threshold_of_the_source(self) -> None:
        for source_id, adapter in ADAPTERS.items():
            limit = adapter.schedule.freshness_seconds
            with self.subTest(source=source_id):
                self.assertEqual([freshness(state(adapter, timedelta(seconds=age)), adapter, NOW) for age in (limit, limit + 1)],
                                 ["FRESH", "STALE"])


if __name__ == "__main__":
    unittest.main()
