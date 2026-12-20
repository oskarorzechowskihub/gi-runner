"""Kilka wolnych źródeł w jednym cyklu: `run --due` kończy się sam przed limitem cyklu — regresje 19 XII 2026.

Ryzyko po #41 (cierpliwsze ponowienia, budżet czasu 240 s na źródło): źródła idą po kolei, a każde wolne może zająć
~240 s budżetu plus ponowienia zapytania rozpoczętego tuż przed jego końcem (do 20 + 40 + 60 s i przerw). W cyklu z
pakietem dziennym `run --due` ma ~640 s (1500 − zapis 240 − brief 600); przy odpowiedziach Sejmu po 3–58 s (pomiar
19 XII) trzy wolne źródła to ~750 s. Limit procesu w runner/cycle.py zabija wtedy `run --due`: wyniki źródeł giną
(drukowane dopiero na końcu), cykl jest czerwony bez wskazania źródła (exit 124), a źródła dalej w kolejce nie ruszają.

Poprawka: cykl przekazuje `--deadline-seconds` (limit procesu − 30 s), a Scheduler.run_due nie zaczyna źródła, którego
najgorszy przypadek (worst_run_seconds) skończyłby się po terminie — dostaje DEFERRED_CYCLE_TIME, jego stan się nie
zmienia, więc zostaje należne i jako najbardziej zaległe idzie pierwsze w następnym cyklu. To nie porażka źródła (exit
cyklu bez zmian dla porażek), ale jest widoczne: summary.deferred i ostrzeżenie w logu.

Bez sieci: skryptowany nadawca z opóźnieniem, kontrolowany zegar.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tools'))
sys.path.insert(0, str(ROOT / 'tests'))

from gi_sources import __main__ as cli  # noqa: E402
from gi_sources.adapter import Limits, Rights, RunContext, SchedulePolicy, SourceAdapter  # noqa: E402
from gi_sources.runner import DEFERRED_STATUS, RunResult, Scheduler, worst_run_seconds  # noqa: E402
from gi_sources.store import Record  # noqa: E402
from gi_sources.transport import WireResponse  # noqa: E402
from runner import cycle  # noqa: E402
import test_claude_retry_allowance_20261218 as allowance  # noqa: E402
from test_dbstore import Base  # noqa: E402
from test_claude_review_sources_20261218 import StoreCase  # noqa: E402

RIGHTS = Rights(ref="test", attribution="test", terms_url="https://example.gov.pl/", public_projection="ALLOW")
HOST = "api.example.gov.pl"
OK = WireResponse(200, {"content-type": "application/json"}, b"{}")
BRIEF_CYCLE_RUN_TIMEOUT = 640          # 1500 − 240 − 600 − ~20 s na wczytanie bazy


def slow_source(name: str) -> SourceAdapter:
    class Slow(SourceAdapter):
        """Lista stron jak listy Sejmu: przed każdym zapytaniem pyta can_fetch(), pozycja w punkcie kontrolnym."""
        source_id = name
        title = name
        allowed_hosts = (HOST,)
        rights = RIGHTS
        schedule = SchedulePolicy(interval_seconds=1800, freshness_seconds=86400, partial_retry_seconds=300)
        limits = Limits(minimum_interval_seconds=0.0, max_requests_per_run=60)

        def run(self, ctx: RunContext) -> None:
            page = int(ctx.checkpoint("page") or 1)
            while page <= 20:
                if not ctx.can_fetch():
                    ctx.mark_partial("REQUEST_BUDGET")
                    return
                ctx.get_json("https://%s/%s?page=%d" % (HOST, name, page))
                with ctx.unit():
                    ctx.put_record(Record(
                        canonical_id="test:%s:%d" % (name, page), record_type="test_page", source_id=name,
                        source_record_id=str(page), payload={"page": page}, response_sha256="0" * 64,
                        title="Strona %d" % page, api_url="https://%s/%s" % (HOST, name), occurred_at="2026-11-25T08:00:00Z"))
                    ctx.set_checkpoint("page", page + 1)
                page += 1
    return Slow()


class WorstCase(unittest.TestCase):
    def test_default_limits(self) -> None:
        # 240 s budżetu + próby 20/40/60 s + dwie przerwy do 30 s + odstęp 1 s przed każdą próbą (GI-034)
        self.assertEqual(worst_run_seconds(Limits()), 420 + 3)

    def test_a_source_with_a_longer_own_limit_keeps_it(self) -> None:
        self.assertEqual(worst_run_seconds(Limits(timeout_seconds=60.0)), 240 + 60 + 65 + 65 + 60 + 3)
        self.assertEqual(worst_run_seconds(Limits(timeout_seconds=75.0, max_attempts=2)), 240 + 75 + 75 + 30 + 2)


class SlowSourcesInOneCycle(StoreCase):
    def setUp(self) -> None:
        super().setUp()
        self.adapters = {name: slow_source(name) for name in ("slow-a", "slow-b", "slow-c")}

    def sender(self, url, headers, timeout_seconds, max_response_bytes, **_ignored):
        self.source.calls.append(url)
        self.clock.advance(50.0)                  # odpowiedź po 50 s: wolna, ale udana (pomiar Sejmu 19 XII: 3–58 s)
        return OK

    def scheduler(self) -> Scheduler:
        scheduler = Scheduler(self.path, self.adapters, sender=self.sender, now=self.clock.now, sleeper=self.clock.sleep,
                              monotonic=self.clock.monotonic)
        scheduler.register(self.store)
        return scheduler

    def test_without_a_deadline_three_slow_sources_outlast_the_brief_cycle_limit(self) -> None:
        started = self.clock.monotonic()
        results = self.scheduler().run_due(self.store)
        # odtworzenie ryzyka: każde źródło ~250 s (zapytania zaczęte do 240 s, każde 50 s), razem > limit procesu
        self.assertEqual([result.status for result in results], ["PARTIAL"] * 3)
        self.assertGreater(self.clock.monotonic() - started, BRIEF_CYCLE_RUN_TIMEOUT)

    def test_with_the_deadline_the_invocation_ends_in_time_and_the_rest_waits_its_turn(self) -> None:
        deadline = BRIEF_CYCLE_RUN_TIMEOUT - cycle.RUN_MARGIN
        started = self.clock.monotonic()
        results = self.scheduler().run_due(self.store, deadline_seconds=deadline)
        self.assertLessEqual(self.clock.monotonic() - started, deadline)
        self.assertEqual([(result.source_id, result.status) for result in results],
                         [("slow-a", "PARTIAL"), ("slow-b", DEFERRED_STATUS), ("slow-c", DEFERRED_STATUS)])
        # przesunięte źródło nie ma przebiegu ani zmiany stanu — zostaje należne
        state = self.store.source_state("slow-b")
        self.assertIsNone(state["last_status"])
        self.assertEqual(self.store.runs("slow-b"), [])
        # następne wywołanie (cykl 15 min później): najpierw zaległe, nie to, które właśnie przeszło
        self.clock.advance(900)
        results = self.scheduler().run_due(self.store, deadline_seconds=deadline)
        self.assertEqual(results[0].source_id, "slow-b")
        self.assertEqual(results[0].status, "PARTIAL")

    def test_fast_sources_are_not_held_back(self) -> None:
        def fast(url, headers, timeout_seconds, max_response_bytes, **_ignored):
            self.clock.advance(0.5)
            return OK
        scheduler = Scheduler(self.path, self.adapters, sender=fast, now=self.clock.now, sleeper=self.clock.sleep,
                              monotonic=self.clock.monotonic)
        scheduler.register(self.store)
        results = scheduler.run_due(self.store, deadline_seconds=BRIEF_CYCLE_RUN_TIMEOUT - cycle.RUN_MARGIN)
        self.assertEqual([result.status for result in results], ["OK"] * 3)


class CommandLine(unittest.TestCase):
    def test_deferred_sources_do_not_fail_the_invocation_and_nothing_is_fetched(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            out = io.StringIO()
            with contextlib.redirect_stdout(out), \
                    mock.patch("gi_sources.transport.https_sender", side_effect=AssertionError("network")):
                code = cli.main(["--data-dir", directory, "run", "--due", "--deadline-seconds", "60"])
        results = json.loads(out.getvalue())
        self.assertEqual(code, 0)
        self.assertTrue(results)
        self.assertEqual({item["status"] for item in results}, {DEFERRED_STATUS})


class CycleReportsDeferred(Base):
    run_cycle = allowance.CycleSummary.run_cycle          # ten sam cykl z prawdziwym wyjściem `run --due`
    counters = staticmethod(allowance.CycleSummary.counters)

    def test_the_cycle_passes_its_deadline_to_run_due(self) -> None:
        seen = {}

        def fake(*args, timeout=0):
            seen["args"], seen["timeout"] = args, timeout
            raise RuntimeError("stop")
        with mock.patch.dict(os.environ, {'GI_DB_LAYOUT': 'xz-ab'}), mock.patch.object(cycle, 'gi', side_effect=fake):
            with self.assertRaises(RuntimeError):
                cycle.main()
        args = list(seen["args"])
        self.assertEqual(args[:2], ["run", "--due"])
        deadline = float(args[args.index("--deadline-seconds") + 1])
        self.assertEqual(deadline, max(0, int(seen["timeout"]) - cycle.RUN_MARGIN))

    def test_deferred_is_reported_but_not_a_failure(self) -> None:
        results = [RunResult('sejm-votings', 'PARTIAL', 'r1', 'TIME_BUDGET_EXHAUSTED', self.counters(records_new=2), 250000),
                   RunResult('sejm-legislative-processes', DEFERRED_STATUS),
                   RunResult('sejm-proceedings', DEFERRED_STATUS)]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code, summary = self.run_cycle(results, 0)
        self.assertEqual(code, 0)
        self.assertNotIn('failed', summary)
        self.assertEqual(summary['deferred'], ['sejm-legislative-processes', 'sejm-proceedings'])
        self.assertIn('::warning::Cykl GI: źródła przesunięte do następnego cyklu (brak czasu w tym) — 2: ', out.getvalue())

    def test_a_real_failure_still_fails_the_cycle_next_to_deferred_ones(self) -> None:
        results = [RunResult('sejm-votings', 'FAILED_SOURCE_UNAVAILABLE', 'r1', 'TIMEOUT', self.counters(), 130000),
                   RunResult('sejm-proceedings', DEFERRED_STATUS)]
        with contextlib.redirect_stdout(io.StringIO()):
            code, summary = self.run_cycle(results, 1)
        self.assertEqual(code, 1)
        self.assertEqual(summary['failed'], {'sejm-votings': 'TIMEOUT'})
        self.assertEqual(summary['deferred'], ['sejm-proceedings'])


if __name__ == "__main__":
    unittest.main()
