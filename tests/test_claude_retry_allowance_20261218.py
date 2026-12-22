"""Ponowienia po przejściowych błędach źródła i podsumowanie cyklu — regresje przeglądu niezawodności 18 XII 2026.

Przyczyna źródłowa: budżet zapytań przebiegu (max_requests_per_run) liczył także ponowienia, a 17 adapterów ma budżet
równy dokładnie liczbie zapytań, których potrzebuje (jeden kanał; lista + N wskaźników). Transport pozwala na 3 próby,
ale ponowienia nie było czym opłacić: pojedynczy 502 albo przekroczony czas kończył przebieg porażką źródła
(exit 1 cyklu, odroczenie o interwał), a w Banku Światowym 502 na ostatnim wskaźniku przekreślał 7 zapisanych.
Poprawka: osobny, mały zapas na ponowienia (Limits.max_retries_per_run = 2), nigdy ponad kroczące okno dostawcy.

Drugi błąd: podsumowanie cyklu (log + meta w KV) czytało `records_new` z najwyższego poziomu wyniku, a `gi_sources run
--due` drukuje listę RunResult.__dict__ z licznikami w `counters` — 362 z 362 podsumowań 15–18 XII miało records_new = 0,
a porażki cyklu nie dało się przypisać źródłu. Testy cyklu podstawiały wymyślony kształt {'runs': [{'records_new': …}]}.

Trzeci błąd: przy limicie czasu `run --due` jest zabijany (SIGKILL), więc jego blokady (harmonogram 30 min, źródło
15 min) zostają w bazie i trafiają do KV. Następny cykl startuje po ~26 min i dostaje SCHEDULER_ALREADY_RUNNING (exit 1,
nic nie pobrane). Właściciel blokad nie żyje, a cykl jest jedynym zapisującym swojej kopii (CAS generacji): cykl je czyści.

Bez sieci: skryptowany nadawca, kontrolowany zegar, syntetyczne odpowiedzi (kształty jak w adapterach, liczby umowne).
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tools'))
sys.path.insert(0, str(ROOT / 'tests'))

from gi_sources.adapter import Limits, Rights, RunContext, SchedulePolicy, SourceAdapter  # noqa: E402
from gi_sources.adapters.worldbank import WorldBankCoreIndicators  # noqa: E402
from gi_sources.runner import RunResult, Scheduler  # noqa: E402
from gi_sources.store import Record, SourceStore  # noqa: E402
from gi_sources.transport import HttpClient, RequestBudget, TransportError, WireResponse  # noqa: E402
from runner import cycle  # noqa: E402
from test_claude_review_sources_20261218 import StoreCase, reply  # noqa: E402
from test_dbstore import Base  # noqa: E402

RIGHTS = Rights(ref="test", attribution="test", terms_url="https://example.gov.pl/", public_projection="ALLOW")
FEED = "https://api.example.gov.pl/feed"


class OneFeed(SourceAdapter):
    """Jak większość kanałów prasowych: jedno zapytanie na przebieg, budżet = 1."""
    source_id = "test-one-feed"
    title = "Test"
    allowed_hosts = ("api.example.gov.pl",)
    rights = RIGHTS
    schedule = SchedulePolicy(interval_seconds=1800, freshness_seconds=86400)
    limits = Limits(minimum_interval_seconds=0.0, max_requests_per_run=1)

    def run(self, ctx: RunContext) -> None:
        data, response = ctx.get_json(FEED)
        with ctx.unit():
            for item in data["items"]:
                ctx.put_record(Record(canonical_id="test:feed:%s" % item, record_type="test_item", source_id=self.source_id,
                                      source_record_id=str(item), payload={"id": item}, response_sha256=response.sha256,
                                      title="Item %s" % item))


class TwoItems(OneFeed):
    source_id = "test-two-items"
    limits = Limits(minimum_interval_seconds=0.0, max_requests_per_run=2)

    def run(self, ctx: RunContext) -> None:
        for name in ("a", "b"):
            data, response = ctx.get_json("https://api.example.gov.pl/item/" + name)
            with ctx.unit():
                ctx.put_record(Record(canonical_id="test:item:" + name, record_type="test_item", source_id=self.source_id,
                                      source_record_id=name, payload=data, response_sha256=response.sha256, title=name))


def unavailable(status=502):
    return WireResponse(status, {"content-type": "text/html"}, b"<html>Bad Gateway</html>")


class SingleRequestSource(StoreCase):
    def test_one_transient_502_is_retried_and_the_run_succeeds(self):
        self.source.on(r"/feed$", unavailable(), reply({"items": [1, 2]}))
        result = self.run_adapter(OneFeed())
        # przed poprawką: FAILED_SOURCE_UNAVAILABLE po jednym zapytaniu (ponowienia nie było czym opłacić)
        self.assertEqual((result.status, result.counters["records_new"], result.counters["requests"]), ("OK", 2, 2))
        state = self.store.source_state("test-one-feed")
        self.assertEqual((state["consecutive_failures"], state["backoff_until"]), (0, None))
        receipts = [row[0] for row in self.store.db.execute("SELECT status FROM fetch_receipts ORDER BY fetch_id")]
        self.assertEqual(receipts, [502, 200])                          # każda próba ma pokwitowanie (okna dostawców liczą je)

    def test_a_timeout_is_retried_too(self):
        def timed_out(_url, _match):
            raise TimeoutError("read timed out")
        self.source.on(r"/feed$", timed_out, reply({"items": [7]}))
        result = self.run_adapter(OneFeed())
        self.assertEqual((result.status, result.counters["requests"]), ("OK", 2))

    def test_a_persistent_outage_still_fails_after_max_attempts(self):
        self.source.on(r"/feed$", unavailable(503))
        result = self.run_adapter(OneFeed())
        self.assertEqual((result.status, result.error_code), ("FAILED_SOURCE_UNAVAILABLE", "UPSTREAM_UNAVAILABLE"))
        self.assertEqual(len(self.source.urls(r"/feed$")), 3)           # max_attempts = 3, nie więcej
        self.assertIsNotNone(self.store.source_state("test-one-feed")["backoff_until"])

    def test_the_allowance_is_per_run_not_per_request(self):
        # a: 2 porażki + sukces (zapas 2 zużyty), b: porażka — brak zapasu i budżetu → porażka źródła, bez czwartej próby
        self.source.on(r"/item/a$", unavailable(), unavailable(), reply({"v": 1}))
        self.source.on(r"/item/b$", unavailable(), reply({"v": 2}))
        result = self.run_adapter(TwoItems())
        self.assertEqual((result.status, result.counters["requests"]), ("FAILED_SOURCE_UNAVAILABLE", 4))
        self.assertEqual(len(self.source.urls(r"/item/b$")), 1)

    def test_retries_never_exceed_a_providers_rolling_window(self):
        adapter = OneFeed()
        adapter.limits = Limits(minimum_interval_seconds=0.0, max_requests_per_run=1, window_seconds=900, window_max_requests=2)
        self.source.on(r"/feed$", unavailable(), unavailable(), reply({"items": [1]}))
        result = self.run_adapter(adapter)
        # okno 2/15 min: 1 zapytanie + najwyżej 1 ponowienie, choć zapas domyślny to 2
        self.assertEqual((result.status, result.counters["requests"]), ("FAILED_SOURCE_UNAVAILABLE", 2))
        self.clock.advance(901)
        self.store.db.execute("UPDATE source_state SET backoff_until=NULL WHERE source_id=?", ("test-one-feed",))
        self.store.db.commit()
        self.assertEqual(self.run_adapter(adapter).status, "OK")

    def test_a_redirect_hop_is_still_a_request_not_a_retry(self):
        # pierwsza próba z przekierowaniem potrzebuje drugiego zapytania z budżetu (1) — zapas na ponowienia go nie opłaca
        self.source.on(r"/feed$", WireResponse(301, {"location": "https://api.example.gov.pl/moved"}, b""))
        result = self.run_adapter(OneFeed())
        self.assertEqual((result.status, result.error_code), ("FAILED_SOURCE_UNAVAILABLE", "REQUEST_BUDGET_EXHAUSTED"))
        self.assertEqual(self.source.urls(r"/moved"), [])


class TransportContract(unittest.TestCase):
    def client(self, source, budget):
        return HttpClient(allowed_hosts=("api.example.gov.pl",), sender=source, sleeper=lambda s: None,
                          minimum_interval_seconds=0.0, max_attempts=3, budget=budget)

    def test_without_an_allowance_a_retry_the_budget_cannot_pay_for_is_not_attempted(self):
        calls = []

        def source(url, headers, timeout, limit, **_):
            calls.append(url)
            return unavailable(503) if len(calls) == 1 else reply({"ok": True})
        with self.assertRaises(TransportError) as caught:
            self.client(source, RequestBudget(1, 1_000_000)).get(FEED)
        self.assertEqual((caught.exception.code, len(calls)), ("UPSTREAM_UNAVAILABLE", 1))
        calls.clear()
        budget = RequestBudget(1, 1_000_000, max_retries=2)
        self.assertEqual(self.client(source, budget).get(FEED).status, 200)
        self.assertEqual((budget.requests, budget.charged, budget.retries, budget.remaining), (2, 1, 1, 0))


ECONOMIES = [{"page": 1, "pages": 1, "per_page": "400", "total": 161}, [
    {"id": "POL", "iso2Code": "PL", "name": "Poland", "region": {"id": "ECS", "value": "Europe & Central Asia"},
     "incomeLevel": {"value": "High income"}}] + [
    {"id": "Q%s%s" % (chr(65 + i // 26), chr(65 + i % 26)), "iso2Code": "Q%s" % chr(65 + i % 26), "name": "E%d" % i,
     "region": {"id": "ECS", "value": "r"}, "incomeLevel": {"value": "x"}} for i in range(160)]]


def wb_indicator(code, value):
    return reply([{"page": 1, "pages": 1, "per_page": 20000, "total": 1, "lastupdated": "2026-12-16"},
                  [{"indicator": {"id": code}, "country": {"id": "PL"}, "countryiso3code": "POL", "date": "2024", "value": value,
                    "unit": "", "obs_status": "", "decimal": 0}]])


class WorldBankRun(StoreCase):
    CODES = list(WorldBankCoreIndicators.INDICATORS)

    def script(self, failing_code):
        self.source.on(r"/v2/country\?format=json", reply(ECONOMIES))
        for index, code in enumerate(self.CODES):
            ok = wb_indicator(code, 10 + index)          # GI-I39: liczby dopuszczalne dla każdego wskaźnika (udziały ≤ 100)
            answers = (unavailable(), ok) if code == failing_code else (ok,)
            self.source.on(r"/indicator/" + code.replace(".", r"\.") + r"\?", *answers)

    def stored(self):
        return self.count("SELECT COUNT(*) FROM observations WHERE series_id LIKE 'worldbank:%:POL'")

    def test_502_on_the_last_indicator_no_longer_fails_the_source(self):
        self.script(self.CODES[-1])
        result = self.run_adapter(WorldBankCoreIndicators())
        # przed poprawką: FAILED_SOURCE_UNAVAILABLE (7 z 8 wskaźników zapisanych, źródło odroczone o 6 h, cykl exit 1)
        self.assertEqual((result.status, result.counters["requests"]), ("OK", 10))
        self.assertEqual(self.stored(), len(self.CODES))

    def test_502_on_the_first_indicator_no_longer_leaves_the_last_unread(self):
        self.script(self.CODES[0])
        result = self.run_adapter(WorldBankCoreIndicators())
        # przed poprawką: PARTIAL / REQUEST_BUDGET_EXHAUSTED — ostatni wskaźnik nigdy nie pobrany w tym przebiegu
        self.assertEqual(result.status, "OK")
        self.assertEqual(self.stored(), len(self.CODES))
        self.assertEqual(len(self.source.urls(r"/indicator/" + self.CODES[-1].replace(".", r"\."))), 1)


class CycleSummary(Base):
    """Podsumowanie cyklu z rzeczywistego wyjścia `gi_sources run --due` (lista RunResult.__dict__, jak drukuje _print)."""

    def run_cycle(self, results, returncode):
        def fake(*args, timeout=0):
            if not cycle.DB.exists():   # prawdziwy schemat gi_sources (cykl sprawdza obraz bazy przed zapisem — GI-018)
                SourceStore(cycle.DB).close()
            con = sqlite3.connect(cycle.DB)
            con.execute('CREATE TABLE IF NOT EXISTS t (i INTEGER PRIMARY KEY, txt TEXT)')
            con.execute('INSERT INTO t (txt) VALUES (?)', ('zmiana',))
            con.commit(); con.close()
            stdout = json.dumps([r.__dict__ for r in results], ensure_ascii=False, indent=1) + "\n"
            return subprocess.CompletedProcess(args, returncode, stdout=stdout, stderr='')
        with mock.patch.dict(os.environ, {'GI_DB_LAYOUT': 'xz-ab'}), mock.patch.object(cycle, 'gi', side_effect=fake):
            code = cycle.main()
        return code, json.loads(self.kv.get('gi/meta.json'))['summary']

    @staticmethod
    def counters(records_new=0, observations_new=0, records_revised=0, observations_revised=0):
        return {'records_seen': records_new, 'records_new': records_new, 'records_revised': records_revised,
                'records_unchanged': 0, 'observations_new': observations_new, 'observations_revised': observations_revised,
                'rejected': 0, 'requests': 1, 'bytes_fetched': 100}

    def test_counts_come_from_counters_and_failures_name_the_source(self):
        results = [RunResult('sejm-votings', 'OK', 'r1', None, self.counters(records_new=3, records_revised=1), 10),
                   RunResult('nbp-exchange-rates', 'OK', 'r2', None, self.counters(observations_new=7, observations_revised=2), 10),
                   RunResult('worldbank-wdi-core', 'FAILED_SOURCE_UNAVAILABLE', 'r3', 'UPSTREAM_UNAVAILABLE', self.counters(), 10),
                   RunResult('gus-dbw-indicators', 'SKIPPED_REQUEST_WINDOW')]
        code, summary = self.run_cycle(results, 1)
        self.assertEqual(code, 1)                                       # semantyka exit (decyzja właściciela) bez zmian
        self.assertEqual((summary['records_new'], summary['records_revised']), (3, 1))   # przed poprawką: 0 zawsze
        self.assertEqual((summary['observations_new'], summary['observations_revised']), (7, 2))
        self.assertEqual(summary['failed'], {'gus-dbw-indicators': 'SKIPPED_REQUEST_WINDOW',
                                             'worldbank-wdi-core': 'UPSTREAM_UNAVAILABLE'})
        self.assertEqual(summary['statuses'], {'OK': 2, 'FAILED_SOURCE_UNAVAILABLE': 1, 'SKIPPED_REQUEST_WINDOW': 1})

    def test_a_clean_cycle_has_no_failed_key(self):
        code, summary = self.run_cycle([RunResult('sejm-votings', 'OK_NO_CHANGE', 'r1', None, self.counters(), 5),
                                        RunResult('nbp-gold-price', 'PARTIAL', 'r2', 'REQUEST_BUDGET_EXHAUSTED', self.counters(1), 5)], 0)
        self.assertEqual((code, summary['records_new']), (0, 1))
        self.assertNotIn('failed', summary)


class DeadLeasesAfterTimeout(Base):
    """Prawdziwy schemat SourceStore i prawdziwy Scheduler na bazie zapisanej przez cykl po przekroczonym limicie."""

    def killed_run(self, args, timeout=0):
        store = SourceStore(cycle.DB, data_nature="TEST_FIXTURE")
        try:
            now = datetime.now(timezone.utc)
            self.assertTrue(store.acquire_lease("scheduler", "dead-cycle", now, 1800))
            self.assertTrue(store.acquire_lease("source:worldbank-wdi-core", "dead-cycle", now, 900))
        finally:
            store.close()
        raise subprocess.TimeoutExpired(['python', '-m', 'gi_sources', *args], timeout)

    def saved_store(self):
        _meta, raw = self.snapshot()
        path = Path(self.tmp.name) / 'saved.sqlite3'
        path.write_bytes(raw)
        return path

    def test_the_next_cycle_is_not_blocked_by_the_killed_runs_leases(self):
        with mock.patch.dict(os.environ, {'GI_DB_LAYOUT': 'xz-ab'}), \
                mock.patch.object(cycle, 'gi', side_effect=lambda *a, timeout=0: self.killed_run(a, timeout)):
            self.assertEqual(cycle.main(), 1)                       # czerwony przebieg (limit), postęp zapisany
        path = self.saved_store()
        store = SourceStore(path, data_nature="TEST_FIXTURE")
        try:
            # przed poprawką: obie blokady w zapisanej bazie, a Scheduler następnego cyklu dostaje False przez 30 min
            self.assertTrue(Scheduler(path, {}).acquire(store))
            self.assertEqual(store.db.execute("SELECT COUNT(*) FROM leases WHERE name != 'scheduler'").fetchone()[0], 0)
        finally:
            store.close()
        summary = json.loads(self.kv.get('gi/meta.json'))['summary']
        self.assertEqual((summary['exit'], summary['dead_leases_cleared']), (124, 2))

    def test_a_normal_cycle_does_not_touch_leases(self):
        self.assertEqual(self.cycle('xz-ab'), 0)
        self.assertNotIn('dead_leases_cleared', json.loads(self.kv.get('gi/meta.json'))['summary'])

    def crashed_run(self, code, lease=True):
        """Proces `run --due` kończy się kodem `code` bez zwolnienia blokady (zabity z braku pamięci, pełny dysk)."""
        def run(*args, timeout=0):
            if lease:
                store = SourceStore(cycle.DB, data_nature="TEST_FIXTURE")
                try:
                    self.assertTrue(store.acquire_lease("source:worldbank-wdi-core", "dead-cycle", datetime.now(timezone.utc), 900))
                    store.log_event(now="2026-12-22T00:00:00Z", log_class="operational", component="test", action="test.crash",
                                    status=str(code), correlation_id="c", app_version="t")   # praca zatwierdzona przed awarią
                finally:
                    store.close()
            return subprocess.CompletedProcess(args, code, stdout='', stderr='sqlite3.OperationalError: database or disk is full')
        return mock.patch.dict(os.environ, {'GI_DB_LAYOUT': 'xz-ab'}), mock.patch.object(cycle, 'gi', side_effect=run)

    def test_a_lease_left_by_any_crash_does_not_block_the_next_cycle(self):
        for code in (1, -9):
            with self.subTest(code=code):
                env, run = self.crashed_run(code)
                with env, run:
                    self.assertEqual(cycle.main(), 1)
                con = sqlite3.connect(self.saved_store())
                try:     # przed poprawką: blokada zapisana w KV, źródło pomijane (SKIPPED_ALREADY_RUNNING) do jej wygaśnięcia
                    self.assertEqual(con.execute("SELECT COUNT(*) FROM leases").fetchone()[0], 0)
                finally:
                    con.close()
                summary = json.loads(self.kv.get('gi/meta.json'))['summary']
                self.assertEqual((summary['exit'], summary['dead_leases_cleared']), (code, 1))

    def test_a_failed_cycle_without_leases_leaves_the_store_untouched(self):
        self.assertEqual(self.cycle('xz-ab'), 0)
        before = self.snapshot()
        env, run = self.crashed_run(1, lease=False)
        with env, run:
            self.assertEqual(cycle.main(), 1)
        self.assertEqual(self.snapshot(), before)           # ta sama generacja: samo DELETE zmieniłoby bajty bazy

    def test_a_lease_that_cannot_be_released_is_never_saved(self):
        self.assertEqual(self.cycle('xz-ab'), 0)
        before = self.snapshot()
        env, run = self.crashed_run(1)
        with env, run, mock.patch.object(cycle, 'clear_dead_leases', side_effect=sqlite3.OperationalError('database or disk is full')), \
                mock.patch('builtins.print') as said:
            self.assertEqual(cycle.main(), 5)
        self.assertIn('nic nie zapisano', json.loads(said.call_args.args[0])['error'])
        self.assertEqual(self.snapshot(), before)


if __name__ == "__main__":
    unittest.main()
