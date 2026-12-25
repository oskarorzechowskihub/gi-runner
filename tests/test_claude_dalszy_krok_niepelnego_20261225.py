"""K-1 (uzgodnione z portalem i Sergio): przebieg niepełny mówi, co dalej. „Następny przebieg dokończy” tylko tam, gdzie to prawda;
same odrzucone pozycje wymagają sprawdzenia czytnika, a luka kanału i niezgodna liczba wierszy: sprawdzenia dostawcy.
Zdarzenie audytu i stan kanału podają ten sam krok. Dane TEST_FIXTURE, bez sieci."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

import jsonschema

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from gi_sources import audit_export  # noqa: E402
from gi_sources.adapters.governments import FederalRegisterDocuments  # noqa: E402
from gi_sources.runner import freshness  # noqa: E402
from gi_sources.transport import WireResponse  # noqa: E402
from tests.test_claude_review_sources_20261218 import StoreCase, reply  # noqa: E402

SOURCE = FederalRegisterDocuments.source_id
STEPS = {"ALL_ROWS_REJECTED": "REVIEW_PARSER", "FEED_WINDOW_GAP": "CHECK_PROVIDER", "INCONSISTENT_TOTAL": "CHECK_PROVIDER",
         "REQUEST_BUDGET": "CONTINUE_NEXT_RUN", "MORE_PAGES": "CONTINUE_NEXT_RUN", "NEW_REASON": "CONTINUE_NEXT_RUN"}


class Partial(FederalRegisterDocuments):
    reason: str | None = None

    def run(self, ctx) -> None:
        if self.reason:
            ctx.mark_partial(self.reason)


class NextStepOfAPartialRun(StoreCase):
    def go(self, reason: str | None, expected: str = "PARTIAL"):
        adapter = Partial()
        adapter.reason = reason
        self.assertEqual(self.run_adapter(adapter).status, expected)
        return self.seen()

    def seen(self):
        adapter = FederalRegisterDocuments()
        status = audit_export.module_status(self.store, adapter, freshness(self.store.source_state(SOURCE), adapter, self.clock.now()))
        jsonschema.validate(status, audit_export.load_schema("module-status.v1.json"))
        events = [audit_export.audit_page(self.store, limit=50, schema=name)["events"][-1]
                  for name in (audit_export.AUDIT_CONTRACT, audit_export.AUDIT_CONTRACT_V2)]
        for name, event in zip(("audit-event.v1.json", "audit-event.v2.json"), events):
            jsonschema.validate(event, audit_export.load_schema(name))
        self.assertEqual(events[0].get("next_action"), events[1].get("next_action"))
        self.clock.advance(600)
        return status, events[0]

    def test_the_step_follows_the_reason_in_the_event_and_in_the_channel(self) -> None:
        for reason, step in STEPS.items():
            with self.subTest(reason):
                status, event = self.go(reason)
                self.assertEqual((status["status"], status["next_action"]), ("CONNECTED", step))
                self.assertEqual((event["status"], event["severity"], event["next_action"]), ("PASS", "WARN", step))
                self.assertNotIn("blocker", status)

    def test_a_full_run_ends_the_step(self) -> None:
        self.go("ALL_ROWS_REJECTED")
        status, event = self.go(None, "OK_NO_CHANGE")
        self.assertNotIn("next_action", status)
        self.assertEqual((event["status"], event.get("next_action")), ("PASS", None))

    def test_a_later_failure_shows_its_own_step(self) -> None:
        self.go("ALL_ROWS_REJECTED")
        self.source.on(r"documents\.json", WireResponse(503, {}, b"unavailable"))
        self.run_adapter(FederalRegisterDocuments())
        status, event = self.seen()
        self.assertEqual((status["status"], status["next_action"], event["next_action"]), ("OFFLINE", "CHECK_PROVIDER", "CHECK_PROVIDER"))

    def test_a_clock_set_back_does_not_bring_back_an_older_reason(self) -> None:
        self.go("FEED_WINDOW_GAP")
        self.clock.advance(-36000)
        status, event = self.go("ALL_ROWS_REJECTED")
        self.assertEqual(status["next_action"], "REVIEW_PARSER")

    def test_the_reason_comes_from_the_run_behind_the_last_success(self) -> None:
        """Not from another source, a failure of the same second or an older run written again (a restored archive)."""
        self.go("ALL_ROWS_REJECTED")
        at = self.store.source_state(SOURCE)["last_success_at"]
        for run_id, source, status, finished in (("inne", "sejm-votings", "PARTIAL", at), ("porazka", SOURCE, "FAILED_INTERNAL", at),
                                                 ("dawny", SOURCE, "PARTIAL", "2026-01-01T00:00:00Z")):
            with self.subTest(run_id):
                self.store.db.execute("INSERT INTO runs(run_id,source_id,trigger,correlation_id,started_at,finished_at,status,notes_json,"
                                      "app_version,parser_version) VALUES(?,?,'schedule','c',?,?,?,?,'1','1')",
                                      (run_id, source, finished, finished, status, '{"partial_reason": "REQUEST_BUDGET"}'))
                status = audit_export.module_status(self.store, FederalRegisterDocuments(), "FRESH")
                self.assertEqual(status["next_action"], "REVIEW_PARSER")

    def test_a_run_without_a_readable_reason_keeps_the_general_step(self) -> None:
        self.go("ALL_ROWS_REJECTED")
        for notes in ("", "nie json", "[]", "{}", "[" * 200_000, '{"partial_reason": ["ALL_ROWS_REJECTED"]}'):
            with self.subTest(notes[:40]):
                self.store.db.execute("UPDATE runs SET notes_json=?", (notes,))
                status, event = self.seen()
                self.assertEqual((status["next_action"], event["next_action"]), ("CONTINUE_NEXT_RUN", "CONTINUE_NEXT_RUN"))


if __name__ == "__main__":
    unittest.main()
