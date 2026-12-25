"""K-1 (uzgodnione z portalem i Sergio): przebieg niepełny mówi, co dalej. „Następny przebieg dokończy” tylko tam, gdzie to prawda;
same odrzucone pozycje wymagają sprawdzenia czytnika, a luka kanału i niezgodna liczba wierszy: sprawdzenia dostawcy.
Zdarzenie audytu i stan kanału podają ten sam krok. Dane TEST_FIXTURE, bez sieci."""
from __future__ import annotations

import sys
import unittest
from datetime import timedelta
from pathlib import Path

import jsonschema

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from gi_sources import audit_export  # noqa: E402
from gi_sources.adapters.governments import FederalRegisterDocuments  # noqa: E402
from gi_sources.adapters.press import EcPressCorner  # noqa: E402
from gi_sources.runner import freshness  # noqa: E402
from gi_sources.transport import WireResponse  # noqa: E402
from tests.test_claude_review_sources_20261218 import StoreCase, reply  # noqa: E402
from tests.test_v51_r39_02_luka_okna_kanalu_20261225 import ROUTES, feed  # noqa: E402

SOURCE = FederalRegisterDocuments.source_id
STEPS = {"ALL_ROWS_REJECTED": "REVIEW_PARSER", "SERIES_WITHOUT_VALUES": "REVIEW_PARSER", "FEED_WINDOW_GAP": "CHECK_PROVIDER", "INCONSISTENT_TOTAL": "CHECK_PROVIDER",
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


class RealFeed(StoreCase):
    """Z sesji API R41 (R41-K1), z krokami uzgodnionymi z portalem: powód nadaje prawdziwy adapter, nie test."""

    def read(self, answer) -> str | None:
        self.source.on(ROUTES[EcPressCorner], answer)
        self.assertEqual(self.run_adapter(EcPressCorner()).status, "PARTIAL")
        state = self.store.source_state(EcPressCorner.source_id)
        status = audit_export.module_status(self.store, EcPressCorner(), freshness(state, EcPressCorner(), self.clock.now()))
        event = audit_export.audit_page(self.store, limit=50)["events"][-1]
        self.assertEqual((status["status"], event["status"]), ("CONNECTED", "PASS"))
        self.assertEqual(status["next_action"], event["next_action"])
        return event["next_action"]

    def setUp(self) -> None:
        super().setUp()
        self.source.on(ROUTES[EcPressCorner], feed(EcPressCorner, [self.clock.now() - timedelta(hours=h) for h in range(1, 11)]))
        self.assertEqual(self.run_adapter(EcPressCorner()).status, "OK")

    def test_a_lost_window(self) -> None:
        self.clock.advance(72 * 3600)
        self.assertEqual(self.read(feed(EcPressCorner, [self.clock.now() - timedelta(hours=0.5 * k) for k in range(1, 11)])), "CHECK_PROVIDER")

    def test_a_changed_date_format(self) -> None:
        self.clock.advance(900)
        items = "".join("<item><title>P %d</title><link>https://ec.europa.eu/commission/presscorner/detail/en/ip_26_9%d</link>"
                        "<pubDate>25/11/2026</pubDate></item>" % (i, i) for i in range(10))
        body = '<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>%s</channel></rss>' % items
        self.assertEqual(self.read(WireResponse(200, {"content-type": "application/rss+xml"}, body.encode())), "REVIEW_PARSER")


if __name__ == "__main__":
    unittest.main()
