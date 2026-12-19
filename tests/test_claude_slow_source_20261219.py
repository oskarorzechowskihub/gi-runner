"""Wolne źródło: cierpliwsze ponowienie po przekroczonym czasie i budżet czasu przebiegu — regresje 19 XII 2026.

Przyczyna powtarzalnych porażek cyklu (12 z 27 od 17 XII, wszystkie od 19 XII 01:07Z): TIMEOUT w API Sejmu. Każde
źródło padało po trzech próbach po 20 s (20,0–21,5 s każda). Pomiar z runnera GitHub 19 XII 10:32–11:02Z (39 zapytań
o te same ścieżki co adaptery, limit 120 s): jeden adres 194.41.12.231, połączenie ~140 ms, TLS ~430 ms — sieć zdrowa;
serwer odpowiadał 200 w 3–58 s (26% do 20 s, 41% do 40 s, 44% do 60 s), a jego bramka dawała 502 po ~60,6 s.
Odpowiedź wolniejsza niż 20 s nie jest więc brakiem odpowiedzi: trzy świeże próby po 20 s przerywały trzy zapytania,
nad którymi serwer dalej pracował, i nie czekały na żadne. Poprawka: po TIMEOUT następna próba czeka dłużej (20, 40,
60 s; sufit 65 s, tuż za bramką — jej 502 jest widoczne), po innej porażce przejściowej zwykły limit.

Dłuższe czekanie wymaga granicy przebiegu: wolne, ale udane odpowiedzi mogły rozciągnąć przebieg (60 zapytań) do
zabicia całego cyklu przy limicie 1500 s. Budżet czasu przebiegu (Limits.max_fetch_seconds = 240 s): potem przebieg
nie zaczyna nowego zapytania i kończy się PARTIAL (punkty kontrolne trzymają pozycję). Zapytanie już rozpoczęte
dostaje swoje ponowienia — termin nie zamienia ponawianego zapytania w porażkę.

Bez sieci: skryptowany nadawca, kontrolowany zegar; opóźnienia w teście Sejmu to zmierzone wartości z 19 XII.
"""
from __future__ import annotations

import json
import socket
import sys
import unittest
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

from gi_sources.adapter import Limits, Rights, RunContext, SchedulePolicy, SourceAdapter  # noqa: E402
from gi_sources.adapters.sejm import SejmVotings  # noqa: E402
from gi_sources.runner import run_source  # noqa: E402
from gi_sources.store import Record  # noqa: E402
from gi_sources.transport import HttpClient, RequestBudget, TransportError, WireResponse  # noqa: E402
from test_claude_review_sources_20261218 import SEJM, SejmCase, StoreCase, reply  # noqa: E402

RIGHTS = Rights(ref="test", attribution="test", terms_url="https://example.gov.pl/", public_projection="ALLOW")
HOST = "api.example.gov.pl"
OK = WireResponse(200, {"content-type": "application/json"}, b"{}")


class Slow:
    """Serwer z opóźnieniem na próbę: odpowiada, jeśli limit próby to wytrzyma, inaczej klient dostaje timeout po
    swoim limicie. Zapisuje limit każdej próby."""

    def __init__(self, latencies, answer=OK, clock=None) -> None:
        self.latencies, self.answer, self.clock, self.limits = list(latencies), answer, clock, []

    def __call__(self, url, headers, timeout_seconds, max_response_bytes) -> WireResponse:
        self.limits.append(timeout_seconds)
        latency = self.latencies.pop(0) if self.latencies else 0.1
        if latency > timeout_seconds:
            if self.clock:
                self.clock.advance(timeout_seconds)
            raise socket.timeout("timed out")
        if self.clock:
            self.clock.advance(latency)
        return self.answer(url) if callable(self.answer) else self.answer


def client(sender, timeout=20.0, attempts=3) -> HttpClient:
    return HttpClient(allowed_hosts=[HOST], sender=sender, sleeper=lambda _s: None, timeout_seconds=timeout,
                      max_attempts=attempts, minimum_interval_seconds=0.0)


class RetryAfterTimeoutWaitsLonger(unittest.TestCase):
    def test_limits_grow_20_40_60_and_a_slow_answer_arrives(self) -> None:
        server = Slow([25.0, 45.0, 50.0])
        response = client(server).get("https://%s/x" % HOST)
        self.assertEqual(response.status, 200)
        self.assertEqual(response.attempts, 3)
        self.assertEqual(server.limits, [20.0, 40.0, 60.0])

    def test_a_server_that_never_answers_still_fails_with_timeout_after_three_attempts(self) -> None:
        server = Slow([999.0, 999.0, 999.0])
        with self.assertRaises(TransportError) as raised:
            client(server).get("https://%s/x" % HOST)
        self.assertEqual((raised.exception.code, raised.exception.attempts), ("TIMEOUT", 3))
        self.assertEqual(server.limits, [20.0, 40.0, 60.0])

    def test_after_a_quick_5xx_the_retry_keeps_the_usual_limit(self) -> None:
        answers = [WireResponse(502, {}, b"gateway"), OK]
        limits = []

        def sender(url, headers, timeout_seconds, max_response_bytes):
            limits.append(timeout_seconds)
            return answers.pop(0)

        self.assertEqual(client(sender).get("https://%s/x" % HOST).status, 200)
        self.assertEqual(limits, [20.0, 20.0])

    def test_ceiling_is_just_past_a_gateway_and_never_below_the_source_limit(self) -> None:
        for base, expected in ((20.0, [20.0, 40.0, 60.0]), (30.0, [30.0, 60.0, 65.0]), (75.0, [75.0, 75.0, 75.0])):
            with self.subTest(base=base):
                server = Slow([999.0] * 3)
                with self.assertRaises(TransportError):
                    client(server, timeout=base).get("https://%s/x" % HOST)
                self.assertEqual(server.limits, expected)


class SejmIndexMeasuredLatencies(SejmCase):
    """Indeks głosowań odpowiada z opóźnieniami zmierzonymi 19 XII (502 bramki po 60,6 s, potem 30,0 s i 38,6 s).
    Przed poprawką: trzy próby po 20 s, FAILED_SOURCE_UNAVAILABLE (exit 1 cyklu). Po poprawce druga próba (40 s)
    dostaje odpowiedź po 30 s."""

    def test_slow_votings_index_is_read_instead_of_failing_the_source(self) -> None:
        self.source.on(SEJM + r"/term10/votings$", reply([{"proceeding": 69, "date": "2026-11-21", "votingsNum": 3}]))
        self.store.set_checkpoint("sejm-votings", "day_counts", {"69|2026-11-21": 3}, self.now_text())
        latencies = {"index": [60.6, 29.97, 38.6]}

        def sender(url, headers, timeout_seconds, max_response_bytes):
            if url.endswith("/term10/votings") and latencies["index"]:
                latency = latencies["index"].pop(0)
                if latency > timeout_seconds:
                    self.clock.advance(timeout_seconds)
                    raise socket.timeout("timed out")
                self.clock.advance(latency)
            return self.source(url, headers, timeout_seconds, max_response_bytes)

        result = run_source(self.store, SejmVotings(), trigger="manual", sender=sender, now=self.clock.now,
                            sleeper=self.clock.sleep, monotonic=self.clock.monotonic)
        self.assertEqual(result.status, "OK_NO_CHANGE", result)
        attempts = self.store.db.execute("SELECT attempt, outcome FROM fetch_receipts WHERE url LIKE '%/term10/votings' "
                                         "ORDER BY fetch_id").fetchall()
        self.assertEqual([tuple(row) for row in attempts], [(1, "TIMEOUT"), (2, "HTTP_200")])


class Pages(SourceAdapter):
    """Lista stron jak listy Sejmu: przed każdym zapytaniem pyta can_fetch(), pozycja w punkcie kontrolnym."""
    source_id = "test-pages"
    title = "Test"
    allowed_hosts = (HOST,)
    rights = RIGHTS
    schedule = SchedulePolicy(interval_seconds=1800, freshness_seconds=86400, partial_retry_seconds=300)
    limits = Limits(minimum_interval_seconds=0.0, max_requests_per_run=60)
    pages = 10

    def run(self, ctx: RunContext) -> None:
        page = int(ctx.checkpoint("page") or 1)
        while page <= self.pages:
            if not ctx.can_fetch():
                ctx.mark_partial("REQUEST_BUDGET")
                return
            ctx.get_json("https://%s/list?page=%d" % (HOST, page))
            with ctx.unit():
                ctx.put_record(Record(
                    canonical_id="test:page:%d" % page, record_type="test_page", source_id=self.source_id,
                    source_record_id=str(page), payload={"page": page}, response_sha256="0" * 64,
                    title="Strona %d" % page, api_url="https://%s/list" % HOST, occurred_at="2026-11-25T08:00:00Z"))
                ctx.set_checkpoint("page", page + 1)
            page += 1


class RunTimeBudget(StoreCase):
    def slow_pages(self, seconds: float):
        def sender(url, headers, timeout_seconds, max_response_bytes):
            self.source.calls.append(url)
            self.clock.advance(seconds)
            return OK
        return sender

    def run_pages(self, adapter, sender):
        return run_source(self.store, adapter, trigger="manual", sender=sender, now=self.clock.now,
                          sleeper=self.clock.sleep, monotonic=self.clock.monotonic)

    def test_slow_but_successful_pages_stop_at_the_budget_and_resume(self) -> None:
        result = self.run_pages(Pages(), self.slow_pages(100.0))
        # strony 1–3 zaczęły się przed 240 s (0, 100, 200); czwarta już nie
        self.assertEqual(result.status, "PARTIAL")
        self.assertEqual(len(self.source.calls), 3)
        notes = json.loads(self.store.runs("test-pages", 1)[0]["notes_json"])
        self.assertEqual((notes["partial_reason"], notes["time_budget_seconds"]), ("TIME_BUDGET", 240))
        self.assertEqual(self.store.checkpoint("test-pages", "page"), 4)
        # następny przebieg ciągnie od strony 4 — nic nie ginie
        self.source.calls.clear()
        self.run_pages(Pages(), self.slow_pages(1.0))
        self.assertEqual(self.source.calls[0], "https://%s/list?page=4" % HOST)
        self.assertEqual(self.count("SELECT COUNT(*) FROM records WHERE record_type='test_page'"), 10)

    def test_a_request_started_before_the_deadline_keeps_its_retries(self) -> None:
        # 12 stron po 19 s (228 s); strona 13 zaczyna się przed terminem, pierwsza próba przekracza 20 s (już po
        # terminie), druga (40 s) ma odpowiedź po 25 s — ponowienie nie jest odcinane; strony 14 przebieg już nie zaczyna
        class Twenty(Pages):
            pages = 20
        server = Slow([19.0] * 12 + [25.0, 25.0], clock=self.clock)
        result = self.run_pages(Twenty(), server)
        self.assertEqual(result.status, "PARTIAL")
        self.assertEqual(server.limits, [20.0] * 13 + [40.0])
        self.assertEqual(self.count("SELECT COUNT(*) FROM records WHERE record_type='test_page'"), 13)
        self.assertEqual(self.store.checkpoint("test-pages", "page"), 14)

    def test_an_adapter_that_does_not_ask_gets_time_budget_exhausted(self) -> None:
        class Blind(Pages):
            source_id = "test-blind"

            def run(self, ctx: RunContext) -> None:
                for page in range(1, 4):
                    ctx.get_json("https://%s/list?page=%d" % (HOST, page))
        result = self.run_pages(Blind(), self.slow_pages(130.0))
        # nic nie zapisano: to nie jest częściowy sukces, tylko źródło za wolne na ten przebieg
        self.assertEqual((result.status, result.error_code), ("FAILED_SOURCE_UNAVAILABLE", "TIME_BUDGET_EXHAUSTED"))

    def test_budget_is_per_source_and_can_be_raised(self) -> None:
        class Patient(Pages):
            limits = replace(Pages.limits, max_fetch_seconds=3600)
        self.assertEqual(self.run_pages(Patient(), self.slow_pages(100.0)).status, "OK")
        self.assertEqual(len(self.source.calls), 10)


class BudgetUnit(unittest.TestCase):
    def test_deadline_blocks_new_requests_not_retries(self) -> None:
        now = [0.0]
        budget = RequestBudget(10, 10_000, max_retries=2, deadline=5.0, monotonic=lambda: now[0])
        budget.take()
        now[0] = 6.0
        self.assertTrue(budget.expired)
        self.assertEqual(budget.remaining, 0)
        self.assertTrue(budget.can_retry)
        budget.take(retry=True)
        with self.assertRaises(TransportError) as raised:
            budget.take()
        self.assertEqual(raised.exception.code, "TIME_BUDGET_EXHAUSTED")

    def test_no_deadline_behaves_as_before(self) -> None:
        budget = RequestBudget(1, 10_000)
        budget.take()
        self.assertFalse(budget.expired)
        self.assertEqual(budget.remaining, 0)
        with self.assertRaises(TransportError) as raised:
            budget.take()
        self.assertEqual(raised.exception.code, "REQUEST_BUDGET_EXHAUSTED")


if __name__ == "__main__":
    unittest.main()
