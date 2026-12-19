"""Diagnoza porażki źródła w podsumowaniu cyklu (runner/cycle.py: failed_detail). Bez sieci.
python -m unittest tests.test_claude_failure_detail_20261219 -v

Kod TIMEOUT nie mówi, czy serwer się zawiesza (awaria źródła), czy odpowiada wolniej niż limit (limit za ciasny) —
a od tego zależy, czy poprawka jest potrzebna. Podsumowanie cyklu (publiczny log) niesie teraz dla każdej porażki
ostatnie próby przebiegu i dobowy profil czasu odpowiedzi źródła, z prawdziwego dziennika pobrań (SourceStore.record_fetch):
- tylko liczby i kody, bez adresów;
- okno 24 h i tylko to źródło;
- źródło pominięte (SKIPPED_*) bez diagnozy, czysty cykl bez pola;
- błąd odczytu nie zmienia kodu wyjścia ani zapisu generacji.
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

from gi_sources.runner import RunResult  # noqa: E402
from gi_sources.store import SourceStore  # noqa: E402
from runner import cycle  # noqa: E402
import test_dbstore  # noqa: E402

NOW = datetime.now(timezone.utc).replace(microsecond=0)


def stamp(minutes_ago):
    return (NOW - timedelta(minutes=minutes_ago)).timestamp()


class FailureDetail(test_dbstore.Base):
    def fetches(self, rows):
        store = SourceStore(cycle.DB, data_nature='TEST_FIXTURE')
        try:
            for run_id, source_id, minutes_ago, attempt, status, outcome, ms in rows:
                store.record_fetch(run_id=run_id, source_id=source_id, url='https://api.example.test/x?y=1',
                                   requested_at=datetime.fromtimestamp(stamp(minutes_ago), timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
                                   attempt=attempt, status=status, outcome=outcome, byte_length=0 if status is None else 10,
                                   elapsed_ms=ms, response_sha256=None, etag=None, last_modified=None)
        finally:
            store.close()

    def run_cycle(self, results, rows, returncode=1):
        def fake(*args, timeout=0):
            self.fetches(rows)
            stdout = json.dumps([r.__dict__ for r in results], ensure_ascii=False, indent=1) + '\n'
            return subprocess.CompletedProcess(args, returncode, stdout=stdout, stderr='')
        with mock.patch.dict(os.environ, {'GI_DB_LAYOUT': 'xz-ab'}), mock.patch.object(cycle, 'gi', side_effect=fake), \
                mock.patch('builtins.print'):
            code = cycle.main()
        return code, json.loads(self.kv.get('gi/meta.json'))['summary']

    TIMEOUTS = [('r3', 'sejm-votings', 1, n, None, 'TIMEOUT', 20012 + n) for n in (1, 2, 3)]
    HISTORY = [('r0', 'sejm-votings', 300, 1, 200, 'HTTP_200', 400),
               ('r0', 'sejm-votings', 200, 1, 200, 'HTTP_200', 900),
               ('r1', 'sejm-votings', 100, 1, None, 'TIMEOUT', 20003),
               ('r1', 'sejm-votings', 100, 2, 502, 'HTTP_502', 1500),
               ('r1', 'sejm-votings', 99, 3, 200, 'HTTP_200', 19000),
               ('rX', 'sejm-votings', 26 * 60, 1, 200, 'HTTP_200', 99999),        # poza oknem 24 h
               ('rN', 'nbp-gold-price', 10, 1, 200, 'HTTP_200', 77777)]          # inne źródło

    def test_timeout_failure_carries_attempts_and_day_profile_without_urls(self):
        results = [RunResult('sejm-votings', 'FAILED_SOURCE_UNAVAILABLE', 'r3', 'TIMEOUT', None, 66000),
                   RunResult('nbp-gold-price', 'OK_NO_CHANGE', 'rN', None, None, 10),
                   RunResult('gus-dbw-indicators', 'SKIPPED_REQUEST_WINDOW')]
        code, summary = self.run_cycle(results, self.HISTORY + self.TIMEOUTS)
        self.assertEqual(code, 1)                                     # semantyka exit bez zmian
        self.assertEqual(summary['failed'], {'gus-dbw-indicators': 'SKIPPED_REQUEST_WINDOW', 'sejm-votings': 'TIMEOUT'})
        detail = summary['failed_detail']
        self.assertEqual(list(detail), ['sejm-votings'])              # bez pominiętych i bez udanych
        votings = detail['sejm-votings']
        self.assertEqual(votings['last_attempts'], [[1, 'TIMEOUT', None, 20013], [2, 'TIMEOUT', None, 20014],
                                                    [3, 'TIMEOUT', None, 20015]])
        # 24 h tego źródła: 8 prób, 4 TIMEOUT; odpowiedzi 400, 900, 1500, 19000 ms (bez 99999 sprzed doby i bez NBP)
        self.assertEqual(votings['day'], {'requests': 8, 'timeouts': 4, 'answered': 4,
                                          'ms_p50': 900, 'ms_p90': 19000, 'ms_max': 19000})
        text = json.dumps(summary)
        self.assertNotIn('http', text.lower().replace('http_', ''))
        self.assertNotIn('example', text)
        self.assertEqual(json.loads(self.kv.get('gi/meta.json'))['generation'], 1)   # zapis generacji bez zmian

    def test_only_the_last_attempts_of_the_failing_run(self):
        many = [('r3', 'sejm-votings', 2, 1, 200, 'HTTP_200', 300 + n) for n in range(5)] + self.TIMEOUTS
        _code, summary = self.run_cycle([RunResult('sejm-votings', 'FAILED_SOURCE_UNAVAILABLE', 'r3', 'TIMEOUT', None, 1)], many)
        attempts = summary['failed_detail']['sejm-votings']['last_attempts']
        self.assertEqual(len(attempts), 4)
        self.assertEqual(attempts[0], [1, 'HTTP_200', 200, 304])
        self.assertEqual(summary['failed_detail']['sejm-votings']['day']['answered'], 5)

    def test_a_clean_cycle_has_no_detail(self):
        code, summary = self.run_cycle([RunResult('sejm-votings', 'OK_NO_CHANGE', 'r3', None, None, 5)], self.HISTORY, 0)
        self.assertEqual(code, 0)
        self.assertNotIn('failed_detail', summary)
        self.assertNotIn('failed_detail_error', summary)

    def test_no_answer_in_24h_has_no_percentiles(self):
        _code, summary = self.run_cycle([RunResult('sejm-votings', 'FAILED_SOURCE_UNAVAILABLE', 'r3', 'TIMEOUT', None, 1)],
                                        self.TIMEOUTS)
        self.assertEqual(summary['failed_detail']['sejm-votings']['day'], {'requests': 3, 'timeouts': 3, 'answered': 0})

    def test_unreadable_log_never_changes_the_cycle(self):
        results = [RunResult('sejm-votings', 'FAILED_SOURCE_UNAVAILABLE', 'r3', 'TIMEOUT', None, 1)]
        with mock.patch.object(cycle, 'failure_detail', side_effect=sqlite3.DatabaseError('uszkodzony')):
            code, summary = self.run_cycle(results, self.TIMEOUTS)
        self.assertEqual(code, 1)
        self.assertEqual(summary['failed_detail_error'], 'DatabaseError')
        self.assertEqual(json.loads(self.kv.get('gi/meta.json'))['generation'], 1)

    def test_store_without_fetch_log(self):
        con = sqlite3.connect(Path(self.tmp.name) / 'pusta.sqlite3')
        con.execute('CREATE TABLE t (i INTEGER)'); con.commit(); con.close()
        self.assertEqual(cycle.failure_detail(Path(self.tmp.name) / 'pusta.sqlite3', [('sejm-votings', 'r3')]), {})

    def test_saved_generation_keeps_the_fetch_log_intact(self):
        results = [RunResult('sejm-votings', 'FAILED_SOURCE_UNAVAILABLE', 'r3', 'TIMEOUT', None, 1)]
        self.run_cycle(results, self.HISTORY + self.TIMEOUTS)
        _meta, raw = self.snapshot()
        path = Path(self.tmp.name) / 'zapisana.sqlite3'
        path.write_bytes(raw)
        con = sqlite3.connect(path)
        try:
            self.assertEqual(con.execute('SELECT COUNT(*) FROM fetch_receipts').fetchone()[0], len(self.HISTORY + self.TIMEOUTS))
            self.assertEqual(con.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
        finally:
            con.close()

if __name__ == '__main__':
    unittest.main()
