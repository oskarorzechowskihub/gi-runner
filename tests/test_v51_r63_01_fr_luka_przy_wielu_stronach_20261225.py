"""V51 R63-01: luka okna Federal Register nie znika, gdy nadrabianie 14 dni nie mieści się w jednym przebiegu.

R61-01 (łatka 0004) zgłasza przerwę aplikacji dłuższą niż 14 dni jako PARTIAL FEED_WINDOW_GAP. Przy realnym wolumenie
(~100 dokumentów na dzień roboczy, 14 dni = ~1000 > 5 stron × 100 na przebieg) ten sam przebieg kończy się też
mark_partial("MORE_PAGES"), które nadpisywało powód: zdarzenie audytu i status modułu mówiły CONTINUE_NEXT_RUN, a luka
zostawała tylko w notatce. Oczekiwanie: powód FEED_WINDOW_GAP (next_action CHECK_PROVIDER) zostaje, ponowienie
dalszych stron nadal po partial_retry_seconds, a resztę 14 dni czytają kolejne przebiegi. Dane TEST_FIXTURE, bez sieci.
"""
from __future__ import annotations

import json
import sys
import unittest
from unittest.mock import patch
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from gi_sources.audit_export import audit_events, module_status  # noqa: E402
from gi_sources.adapters.governments import FederalRegisterDocuments  # noqa: E402
from gi_sources.transport import TransportError  # noqa: E402
import test_v51_r61_01_federal_register_po_przerwie_20261225 as r61  # noqa: E402

SOURCE = r61.SOURCE


class GapWithMorePages(r61.FederalRegisterBreak):
    def failed_legacy_resume(self, days_to_failure, days_after, expect_gap):
        # A first pass with 510 documents, then a failed fetch that consumed
        # the URL. Old clients left a null cursor and no other pass markers.
        original = self.clock.now().date() - timedelta(days=2)
        self.per_day = 170
        self.assertEqual(self.run_once()[0], "PARTIAL")
        self.assertEqual(len(self.stored_days()), 3)
        self.assertEqual(self.count("SELECT COUNT(*) FROM records WHERE source_id=?", SOURCE), 500)
        self.clock.advance(days_to_failure * 86400 + 7200)
        route = r"federalregister\.gov/api/v1/documents"
        self.source.on(route, r61.reply({}, status=503))
        self.assertTrue(self.run_once()[0].startswith("FAILED"))
        self.assertIsNone(self.store.checkpoint(SOURCE, "next_page_url"))
        with self.store.unit():
            self.store.db.execute("DELETE FROM checkpoints WHERE source_id=? AND name<>'next_page_url'", (SOURCE,))
        self.clock.advance(days_after * 86400)
        self.source.on(route, self.page)
        floor = self.clock.now().date() - timedelta(days=14)
        status, notes = self.run_once()
        self.assertEqual(self.asked_from(), floor.isoformat())
        self.assertEqual(notes.get("partial_reason"), "FEED_WINDOW_GAP" if expect_gap else "MORE_PAGES")
        if expect_gap:
            self.assertEqual(notes["legacy_window_gap"]["unverified_from"], original.isoformat())
            self.assertEqual(audit_events(self.store)[-1].get("next_action"), "CHECK_PROVIDER")
        for _ in range(6):
            self.clock.advance(300)
            status, notes = self.run_once()
            self.assertNotIn("legacy_window_gap", notes)
            if status in ("OK", "OK_NO_CHANGE"):
                break
        self.assertIn(status, ("OK", "OK_NO_CHANGE"))
        stored = {r[0] for r in self.store.db.execute("SELECT source_record_id FROM records WHERE source_id=?", (SOURCE,))}
        expected = {d["document_number"] for d in self.issues() if d["publication_date"] >= floor.isoformat()}
        self.assertFalse(expected - stored)

    def test_consumed_legacy_cursor_on_the_same_day(self):
        self.failed_legacy_resume(0, 13, True)

    def test_consumed_legacy_cursor_days_after_the_incomplete_pass(self):
        self.failed_legacy_resume(6, 8, True)

    def test_no_alarm_when_first_incomplete_window_is_still_available(self):
        self.failed_legacy_resume(0, 12, False)

    def test_pre_r61_null_older_than_window_warns_once_despite_failure_and_rollback(self):
        stamp = self.now_text()
        self.store.set_checkpoint(SOURCE, "next_page_url", None, stamp)
        self.clock.advance(20 * 86400)
        floor = (self.clock.now().date() - timedelta(days=14)).isoformat()
        route = r"federalregister\.gov/api/v1/documents"
        self.source.on(route, r61.reply({}, status=503))
        self.assertTrue(self.run_once()[0].startswith("FAILED"))
        self.clock.advance(7200)
        self.source.on(route, self.page)
        with patch.object(self.store, "update_state_after_run", side_effect=SystemExit(1)):
            with self.assertRaises(SystemExit):
                self.run_once()
        self.clock.advance(7200)
        status, notes = self.run_once()
        self.assertEqual((status, notes.get("partial_reason")), ("PARTIAL", "FEED_WINDOW_GAP"))
        self.assertEqual(notes["legacy_window_gap"], {"cursor_updated_at": stamp, "restarted_from": floor})
        self.assertNotIn("read_through", notes["legacy_window_gap"])
        self.assertEqual(audit_events(self.store)[-1].get("next_action"), "CHECK_PROVIDER")
        self.clock.advance(7200)
        self.assertNotIn("legacy_window_gap", self.run_once()[1])

    def test_pre_r61_null_on_lower_bound_uses_warsaw_day(self):
        self.store.set_checkpoint(SOURCE, "next_page_url", None, "2026-11-24T23:30:00Z")
        self.clock.advance(14 * 86400)
        status, notes = self.run_once()
        self.assertIn(status, ("OK", "OK_NO_CHANGE"))
        self.assertNotIn("legacy_window_gap", notes)
        self.assertEqual(self.asked_from(), "2026-11-25")

    def test_null_with_bad_timestamp_cannot_prove_the_previous_window(self):
        self.store.set_checkpoint(SOURCE, "next_page_url", None, "not-a-date")
        status, notes = self.run_once()
        self.assertEqual((status, notes.get("partial_reason")), ("PARTIAL", "FEED_WINDOW_GAP"))
        self.assertIsNone(notes["legacy_window_gap"]["cursor_updated_at"])
        self.assertEqual(notes["legacy_window_gap"]["restarted_from"], self.asked_from())

    def test_completed_pre_r61_cursor_without_dates_recovers_after_ten_days(self):
        # Pre-R61 stored a JSON null after the final page. No run history,
        # pass dates or record date is needed to distinguish this from a new install.
        self.store.set_checkpoint(SOURCE, "next_page_url", None, self.now_text())
        self.clock.advance(10 * 86400)
        today = self.clock.now().date()
        floor = today - timedelta(days=14)
        status, notes = self.run_once()
        self.assertIn(status, ("OK", "OK_NO_CHANGE"))
        self.assertEqual(self.asked_from(), floor.isoformat())
        self.assertEqual(notes["legacy_window_recovery_from"], floor.isoformat())
        self.assertLessEqual(self.weekdays(today - timedelta(days=10), today), self.stored_days())
        self.clock.advance(7200)
        self.assertNotIn("legacy_window_recovery_from", self.run_once()[1])
        self.assertEqual(self.asked_from(), (today - timedelta(days=2)).isoformat())

    def test_legacy_recovery_survives_failure_on_first_page(self):
        self.store.set_checkpoint(SOURCE, "next_page_url", None, self.now_text())
        self.clock.advance(10 * 86400)
        floor = self.clock.now().date() - timedelta(days=14)
        route = r"federalregister\.gov/api/v1/documents"
        self.source.on(route, r61.reply({}, status=503))
        self.assertTrue(self.run_once()[0].startswith("FAILED"))
        self.assertEqual(self.store.checkpoint(SOURCE, "pending_from"), floor.isoformat())
        self.clock.advance(7200)
        self.source.on(route, self.page)
        self.assertIn(self.run_once()[0], ("OK", "OK_NO_CHANGE"))
        self.assertEqual(self.asked_from(), floor.isoformat())

    def test_open_gap_bounds_preserve_a_recovered_day_and_retries_are_idempotent(self):
        first = {"read_through": "2026-11-01", "restarted_from": "2026-11-05"}
        next_gap = {"read_through": "2026-11-05", "restarted_from": "2026-11-09"}
        combine = FederalRegisterDocuments._pending_gaps
        both = dict(next_gap, earlier=[first])
        self.assertEqual(combine(first, next_gap), both)
        self.assertEqual(combine(both, next_gap), both)
        self.assertEqual(combine(both, first), both)
        self.assertEqual(combine(both, {"read_through": "2026-11-04", "restarted_from": "2026-11-07"}),
                         {"read_through": "2026-11-01", "restarted_from": "2026-11-09"})

    def test_two_interrupted_run_ends_then_another_long_break_preserve_each_gap_once(self):
        self.run_once()
        expected = []
        for i in range(3):
            start = self.clock.now().date()
            self.clock.advance(20 * 86400)
            expected.append({"read_through": start.isoformat(),
                             "restarted_from": (start + timedelta(days=6)).isoformat()})
            if i < 2:
                with patch.object(self.store, "update_state_after_run", side_effect=SystemExit(1)):
                    with self.assertRaises(SystemExit):
                        self.run_once()
                self.assertEqual(self.store.checkpoint(SOURCE, "read_through"), self.clock.now().date().isoformat())
        status, notes = self.run_once()
        self.assertEqual((status, notes.get("partial_reason")), ("PARTIAL", "FEED_WINDOW_GAP"))
        self.assertEqual(notes["feed_window_gap"], dict(expected[-1], earlier=expected[:-1]))
        self.assertIsNone(self.store.checkpoint(SOURCE, "notice:feed_window_gap"))
        self.clock.advance(7200)
        self.assertNotIn("feed_window_gap", self.run_once()[1])

    def test_budget_cut_then_expired_cursor_extends_the_same_gap(self):
        self.run_once()
        start = self.clock.now().date()
        self.clock.advance(20 * 86400)

        def stop(url, match):
            raise TransportError("TIME_BUDGET_EXHAUSTED")

        route = r"federalregister\.gov/api/v1/documents"
        self.source.on(route, self.page, stop)
        status, notes = self.run_once()
        self.assertEqual((status, notes.get("partial_reason")), ("PARTIAL", "TIME_BUDGET_EXHAUSTED"))
        self.assertEqual(self.store.checkpoint(SOURCE, "notice:feed_window_gap"), notes["feed_window_gap"])
        self.clock.advance(2 * 86400)
        self.source.on(route, self.page)
        status, notes = self.run_once()
        self.assertEqual((status, notes.get("partial_reason")), ("PARTIAL", "FEED_WINDOW_GAP"))
        self.assertEqual(notes["feed_window_gap"], {"read_through": start.isoformat(),
                                                   "restarted_from": (start + timedelta(days=8)).isoformat()})

    def test_interruption_after_page_one_reports_the_gap_once_on_resume(self):
        self.per_day = 100
        self.run_once()
        start = self.clock.now().date()
        self.clock.advance(20 * 86400)
        floor = self.clock.now().date() - timedelta(days=14)

        def stop(url, match):
            raise SystemExit(1)   # no finish_run, as after a process interruption

        self.source.on(r"federalregister\.gov/api/v1/documents", self.page, stop, self.page)
        with self.assertRaises(SystemExit):
            self.run_once()
        self.assertTrue(self.store.checkpoint(SOURCE, "next_page_url").endswith("page=2"))
        self.clock.advance(300)
        status, notes = self.run_once()
        self.assertTrue(notes.get("resumed"))
        self.assertEqual((status, notes.get("partial_reason")), ("PARTIAL", "FEED_WINDOW_GAP"))
        self.assertEqual(notes["feed_window_gap"], {"read_through": start.isoformat(), "restarted_from": floor.isoformat()})
        self.assertEqual(audit_events(self.store)[-1].get("next_action"), "CHECK_PROVIDER")
        for _ in range(4):
            self.clock.advance(300)
            status, notes = self.run_once()
            self.assertNotIn("feed_window_gap", notes)
            if status in ("OK", "OK_NO_CHANGE"):
                break
        self.assertIn(status, ("OK", "OK_NO_CHANGE"))
        self.assertLessEqual(self.weekdays(floor, self.clock.now().date()), self.stored_days())

    def test_transport_failure_does_not_consume_a_pending_warning(self):
        self.per_day = 100
        self.run_once()
        self.clock.advance(20 * 86400)
        route = r"federalregister\.gov/api/v1/documents"
        self.source.on(route, self.page, r61.reply({}, status=503))
        self.assertTrue(self.run_once()[0].startswith("FAILED"))
        self.clock.advance(7200)
        self.source.on(route, self.page)
        status, notes = self.run_once()
        self.assertTrue(notes.get("resumed"))
        self.assertEqual((status, notes.get("partial_reason")), ("PARTIAL", "FEED_WINDOW_GAP"))
        self.clock.advance(300)
        self.assertNotIn("feed_window_gap", self.run_once()[1])

    def test_rollback_of_run_end_cannot_acknowledge_the_gap(self):
        self.run_once()
        self.clock.advance(20 * 86400)
        # All pages fit. The cursor is gone and read_through has advanced,
        # but the final transaction fails after writing the run result.
        with patch.object(self.store, "update_state_after_run", side_effect=SystemExit(1)):
            with self.assertRaises(SystemExit):
                self.run_once()
        self.assertIsNone(self.store.checkpoint(SOURCE, "next_page_url"))
        self.assertEqual(self.store.checkpoint(SOURCE, "read_through"), self.clock.now().date().isoformat())
        self.clock.advance(7200)
        self.assertEqual(self.run_once()[1].get("partial_reason"), "FEED_WINDOW_GAP")
        self.clock.advance(7200)
        self.assertNotIn("feed_window_gap", self.run_once()[1])

    def first_run_after_a_long_break(self):
        self.per_day = 100                                                    # 10 weekdays x 100 = 1000 > 500 per run
        self.run_once()
        self.clock.advance(20 * 86400)
        calls = len(self.source.calls)
        status, notes = self.run_once()
        return status, notes, len(self.source.calls) - calls

    def test_the_gap_stays_the_reason_when_pages_remain(self) -> None:
        status, notes, requests = self.first_run_after_a_long_break()
        self.assertEqual((status, notes.get("partial_reason")), ("PARTIAL", "FEED_WINDOW_GAP"), notes)
        self.assertIn("feed_window_gap", notes)
        self.assertLessEqual(requests, FederalRegisterDocuments.limits.max_requests_per_run)

    def test_the_audit_event_and_the_channel_say_check_provider(self) -> None:
        self.first_run_after_a_long_break()
        event = audit_events(self.store)[-1]
        self.assertEqual((event["severity"], event.get("next_action")), ("WARN", "CHECK_PROVIDER"), event)
        self.assertEqual(module_status(self.store, FederalRegisterDocuments(), "FRESH").get("next_action"), "CHECK_PROVIDER")

    def test_remaining_pages_are_still_retried_early_and_finish_the_14_days(self) -> None:
        self.first_run_after_a_long_break()
        state = self.store.source_state(SOURCE)
        due = datetime.fromisoformat(state["next_due_at"].replace("Z", "+00:00"))
        self.assertLessEqual(due - self.clock.now(), timedelta(seconds=FederalRegisterDocuments.schedule.partial_retry_seconds + 1))
        reasons = []
        for _ in range(4):
            self.clock.advance(300)
            status, notes = self.run_once()
            reasons.append(notes.get("partial_reason"))
            if status in ("OK", "OK_NO_CHANGE"):
                break
        self.assertIn(status, ("OK", "OK_NO_CHANGE"), reasons)
        self.assertNotIn("FEED_WINDOW_GAP", reasons)                         # reported once
        today = self.clock.now().date()
        self.assertLessEqual(self.weekdays(today - timedelta(days=14), today), self.stored_days())

    def test_without_a_gap_more_pages_keep_their_own_reason(self) -> None:
        self.per_day = 100
        self.run_once()
        self.clock.advance(9 * 86400)                                         # 7 weekdays x 100 = 700 > 500, no gap
        status, notes = self.run_once()
        self.assertEqual((status, notes.get("partial_reason")), ("PARTIAL", "MORE_PAGES"))
        self.assertNotIn("feed_window_gap", notes)


for _name in [n for n in vars(r61.FederalRegisterBreak) if n.startswith("test")]:
    setattr(GapWithMorePages, _name, None)                                    # R61-01 cases run in their own module


if __name__ == "__main__":
    unittest.main()
