"""V51 R38: stan kanału (sd-module-status/1) podaje przyczynę ostatniej porażki, a nie zawsze „dostawca niedostępny”.

module_status (GET /ecosystem/module-status, czytane przez Sergio i portal) przy każdej porażce ostatniego przebiegu
(freshness UNAVAILABLE) podawało blocker PROVIDER_UNAVAILABLE i next_action CHECK_PROVIDER. Eksport diagnostyczny tego
samego przebiegu (audit_export, sd-audit) rozróżnia przyczyny: REVIEW_PARSER (FAILED_SOURCE_FORMAT), REVIEW_SOURCE_POLICY
(FAILED_BLOCKED_BY_POLICY), REVIEW_APPLICATION_ERROR (FAILED_INTERNAL), WAIT_PROVIDER_BACKOFF (FAILED_RATE_LIMITED). Błąd GI
(np. zapis do bazy) albo zmiana formatu odpowiedzi wyglądały więc w stanie kanału jak awaria źródła. Na cc2fa6e: stan kanału
i zdarzenie audytu tego samego przebiegu mówią co innego (test pada). Oczekiwanie: next_action jak w zdarzeniu audytu;
blocker PROVIDER_UNAVAILABLE tylko przy porażce po stronie dostawcy (FAILED_SOURCE_UNAVAILABLE, FAILED_RATE_LIMITED), przy
pozostałych — status przebiegu. Status kanału (OFFLINE) i świeżość bez zmian. Dane TEST_FIXTURE, bez sieci.
"""
from __future__ import annotations

import jsonschema

from gi_sources import audit_export
from gi_sources.adapters.governments import FederalRegisterDocuments
from gi_sources.runner import freshness
from gi_sources.store import StoreError
from gi_sources.transport import TransportError, WireResponse
from tests.test_claude_review_sources_20261218 import StoreCase, reply

SOURCE = "us-federal-register"
PATTERN = r"federalregister\.gov/api/v1/documents"


class Broken(FederalRegisterDocuments):
    def run(self, ctx):
        raise RuntimeError("defect in GI, not at the source")


class OffPolicy(FederalRegisterDocuments):
    def run(self, ctx):
        ctx.get_json("https://evil.example/api/v1/documents.json")


class OwnLimit(FederalRegisterDocuments):
    def run(self, ctx):
        raise TransportError("BYTE_BUDGET_EXHAUSTED")     # our own limit, before the first record


class DamagedStore(FederalRegisterDocuments):
    def run(self, ctx):
        raise StoreError("STORE_INTEGRITY_FAILED")


class ChannelNamesTheCause(StoreCase):
    def setUp(self) -> None:
        super().setUp()
        self.source.on(PATTERN, reply({"results": [], "next_page_url": None}))
        self.assertEqual(self.run_adapter(FederalRegisterDocuments()).status, "OK_NO_CHANGE")   # kanał działał
        self.clock.advance(600)

    def channel(self):
        adapter = FederalRegisterDocuments()
        state = self.store.source_state(SOURCE)
        status = audit_export.module_status(self.store, adapter, freshness(state, adapter, self.clock.now()))
        jsonschema.validate(status, audit_export.load_schema("module-status.v1.json"))
        event = audit_export.audit_page(self.store, limit=50)["events"][-1]
        return status, event

    def failed(self, adapter, expected):
        result = self.run_adapter(adapter)
        self.assertEqual(result.status, expected)
        return self.channel()

    def test_a_defect_in_gi_is_not_shown_as_the_provider_being_down(self) -> None:
        status, event = self.failed(Broken(), "FAILED_INTERNAL")
        self.assertEqual(status["status"], "OFFLINE")
        self.assertEqual(status["next_action"], event["next_action"])
        self.assertEqual((status["blocker"], status["next_action"]), ("FAILED_INTERNAL", "REVIEW_APPLICATION_ERROR"))

    def test_a_changed_answer_format_points_to_the_parser(self) -> None:
        self.source.on(PATTERN, reply({"results": "not a list"}))
        status, event = self.failed(FederalRegisterDocuments(), "FAILED_SOURCE_FORMAT")
        self.assertEqual(status["next_action"], event["next_action"])
        self.assertEqual((status["blocker"], status["next_action"]), ("FAILED_SOURCE_FORMAT", "REVIEW_PARSER"))

    def test_an_address_outside_the_policy_points_to_the_policy(self) -> None:
        status, event = self.failed(OffPolicy(), "FAILED_BLOCKED_BY_POLICY")
        self.assertEqual(status["next_action"], event["next_action"])
        self.assertEqual(status["blocker"], "FAILED_BLOCKED_BY_POLICY")

    def test_provider_failures_keep_the_provider_blocker(self) -> None:
        self.source.on(PATTERN, WireResponse(503, {}, b"unavailable"))
        status, event = self.failed(FederalRegisterDocuments(), "FAILED_SOURCE_UNAVAILABLE")
        self.assertEqual((status["status"], status["blocker"], status["next_action"]), ("OFFLINE", "PROVIDER_UNAVAILABLE", "CHECK_PROVIDER"))
        self.assertEqual(event["next_action"], "CHECK_PROVIDER")
        self.clock.advance(7 * 86400)
        self.source.on(PATTERN, WireResponse(429, {"retry-after": "60"}, b"slow down"))
        status, event = self.failed(FederalRegisterDocuments(), "FAILED_RATE_LIMITED")
        self.assertEqual((status["blocker"], status["next_action"]), ("PROVIDER_UNAVAILABLE", event["next_action"]))

    def test_a_damaged_store_points_to_this_program(self) -> None:
        status, event = self.failed(DamagedStore(), "FAILED_INTERNAL")
        self.assertEqual((status["blocker"], status["next_action"]), ("FAILED_INTERNAL", "REVIEW_APPLICATION_ERROR"))
        self.assertEqual((event["error_code"], event["next_action"]), ("STORE_INTEGRITY_FAILED", status["next_action"]))

    def test_our_own_limit_is_not_the_providers_fault(self) -> None:
        status, event = self.failed(OwnLimit(), "FAILED_SOURCE_UNAVAILABLE")
        self.assertEqual((status["blocker"], status["next_action"]), ("BYTE_BUDGET_EXHAUSTED", "CONTINUE_NEXT_RUN"))
        self.assertEqual((event["error_code"], event["next_action"]), ("BYTE_BUDGET_EXHAUSTED", "CONTINUE_NEXT_RUN"))

    def test_the_cause_comes_from_the_last_run_of_this_source(self) -> None:
        def run(run_id, source, status, code, started):
            self.store.db.execute("INSERT INTO runs(run_id,source_id,trigger,correlation_id,started_at,finished_at,status,error_code,"
                                  "app_version,parser_version) VALUES(?,?,'schedule','c',?,?,?,?,'1','1')",
                                  (run_id, source, started, started, status, code))
        self.source.on(PATTERN, WireResponse(503, {}, b"unavailable"))
        self.failed(FederalRegisterDocuments(), "FAILED_SOURCE_UNAVAILABLE")
        run("own", SOURCE, "FAILED_SOURCE_UNAVAILABLE", "BYTE_BUDGET_EXHAUSTED", "2020-01-01T00:00:00Z")      # zegar cofnięty
        run("other-status", SOURCE, "INTERRUPTED", "LEASE_EXPIRED", "2099-01-01T00:00:00Z")
        run("other-source", "sejm-votings", "FAILED_SOURCE_UNAVAILABLE", "TIMEOUT", "2099-01-01T00:00:00Z")
        status, _event = self.channel()
        self.assertEqual((status["blocker"], status["next_action"]), ("BYTE_BUDGET_EXHAUSTED", "CONTINUE_NEXT_RUN"))

    def test_a_working_channel_is_unchanged(self) -> None:
        status, _event = self.channel()
        self.assertEqual(status["status"], "CONNECTED")
        self.assertNotIn("blocker", status)
        self.assertNotIn("next_action", status)


if __name__ == "__main__":
    import unittest
    unittest.main()
