"""Odbiór R22: niepełny przebieg nie znika także ze stanu modułu, po cofnięciu zegara i po przerwaniu.

Sama łatka R22 poprawiała pole coverage przy remisie sekund. Zostawały dwa miejsca z tą samą usterką: stan modułu dla
portalu i Sergio (bez next_action) oraz pełny przebieg z datą późniejszą niż następny niepełny (zegar cofnięty między
przebiegami). O tym, który przebieg był ostatni, decyduje kolejność zapisu, a nie data startu. Do tego wskaźnik bez
wartości (SERIES_WITHOUT_VALUES) w tej samej sekundzie co pełny odczyt: dawne wartości i data ostatniego pełnego odczytu
zostają. Dane TEST_FIXTURE, bez sieci.
"""
from __future__ import annotations

import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_claude_ciche_braki_20261225 as lost  # noqa: E402
import test_claude_r42_strony_wdi_20261221 as wdi  # noqa: E402
from gi_sources import audit_export  # noqa: E402
from gi_sources.api import last_success_rejected  # noqa: E402
from gi_sources.portal_export import build_export  # noqa: E402
from gi_sources.runner import coverage, freshness, run_source  # noqa: E402
from gi_sources.store import SourceStore  # noqa: E402

SOURCE = lost.WorldBank.adapter.source_id


class SameSecond(lost.base.review.StoreCase):
    adapter, code = lost.WorldBank.adapter, lost.WorldBank.code
    serve, values = lost.WorldBank.serve, lost.Case.values

    def setUp(self) -> None:
        super().setUp()
        self.at = datetime(2026, 12, 25, 12, tzinfo=timezone.utc)

    def run_now(self, earlier: int = 0) -> str:
        """Cały przebieg w jednej sekundzie (remis dat jest zamierzony) albo ze startem `earlier` sekund przed nią."""
        end, self.at = self.at, self.at - timedelta(seconds=earlier)

        def sender(*args, **kwargs):
            self.at = end
            return self.source(*args, **kwargs)

        return run_source(self.store, self.adapter, trigger="manual", sender=sender, now=lambda: self.at,
                          sleeper=self.clock.sleep, monotonic=self.clock.monotonic).status

    def lose_one(self) -> None:
        self.serve({self.code: wdi.page(self.code, [dict(wdi.row(self.code), value="1.0")])})

    def seen(self, store: SourceStore | None = None) -> tuple:
        store = store or self.store
        state = store.source_state(SOURCE)
        module = audit_export.module_status(store, self.adapter, freshness(state, self.adapter, self.at))
        exported = build_export(store, {SOURCE: self.adapter}, now=self.at, permitted={SOURCE})["sources"][SOURCE]
        self.assertEqual(exported["coverage"], coverage(state))
        return coverage(state), module.get("next_action"), state["last_full_success_at"] == state["last_success_at"]

    def test_lost_indicator_in_the_second_of_a_full_run(self) -> None:
        self.serve()
        self.assertEqual(self.run_now(), "OK")
        self.assertEqual(self.seen(), ("FULL", None, True))
        before = self.values()
        self.lose_one()
        self.assertEqual(self.run_now(), "PARTIAL")
        self.assertEqual(self.seen(), ("PARTIAL", "REVIEW_PARSER", True))
        self.assertEqual(self.values(), before)
        with SourceStore(self.store.path, readonly=True) as reopened:
            self.assertEqual(self.seen(reopened), ("PARTIAL", "REVIEW_PARSER", True))
        self.serve()
        self.assertEqual(self.run_now(), "OK_NO_CHANGE")
        self.assertEqual(self.seen(), ("FULL", None, True))

    def test_clock_set_back_between_the_runs(self) -> None:
        self.serve()
        self.run_now()
        self.at -= timedelta(seconds=90)
        self.lose_one()
        self.assertEqual(self.run_now(), "PARTIAL")
        self.assertEqual(self.seen(), ("PARTIAL", "REVIEW_PARSER", False))
        self.serve()
        self.run_now()
        self.assertEqual(self.seen()[:2], ("FULL", None))

    def test_later_run_with_an_earlier_start_and_the_same_end(self) -> None:
        for earlier in (0, 2):                         # 2: zegar cofnięty między przebiegami, koniec w tej samej sekundzie
            with self.subTest(earlier):
                self.serve()
                self.run_now()
                self.lose_one()
                self.assertEqual(self.run_now(earlier), "PARTIAL")
                self.assertEqual(self.seen(), ("PARTIAL", "REVIEW_PARSER", True))
                self.assertEqual(last_success_rejected(self.store.db, self.store.source_state(SOURCE)), 1)    # pełny: 0
                self.serve()
                self.run_now(earlier)
                self.assertEqual(self.seen(), ("FULL", None, True))

    def test_failure_in_the_same_second_changes_nothing(self) -> None:
        self.serve()
        self.run_now()
        self.lose_one()
        self.run_now()
        self.adapter.run = lambda _ctx: (_ for _ in ()).throw(TimeoutError("fixture"))
        try:
            self.assertTrue(self.run_now().startswith("FAILED"))
        finally:
            del self.adapter.run
        self.assertEqual(self.seen()[::2], ("PARTIAL", True))

    def test_interrupted_retry_keeps_the_last_finished_result(self) -> None:
        def killed(_ctx):
            raise KeyboardInterrupt

        for prepare, expected in ((self.serve, ("FULL", None, True)), (self.lose_one, ("PARTIAL", "REVIEW_PARSER", True))):
            with self.subTest(expected[0]):
                prepare()
                self.run_now()
                self.adapter.run = killed
                try:
                    with self.assertRaises(KeyboardInterrupt):
                        self.run_now()
                finally:
                    del self.adapter.run
                self.assertEqual(self.seen(), expected)

    def test_history_without_the_run_falls_back_to_the_dates(self) -> None:
        for full, expected in (("2026-12-25T00:00:00Z", "FULL"), ("2026-12-24T00:00:00Z", "PARTIAL"), (None, "PARTIAL")):
            state = {"last_success_at": "2026-12-25T00:00:00Z", "last_full_success_at": full, "last_success_status": None}
            self.assertEqual(coverage(state), expected)


if __name__ == "__main__":
    unittest.main()
