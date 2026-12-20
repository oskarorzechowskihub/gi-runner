"""DEC-17 krok 2 (runner/retention.py): kompakcja i retencja danych operacyjnych — przygotowane, domyślnie wyłączone.
Bez sieci i produkcji: KV = katalog tymczasowy. python -m unittest tests.test_claude_retention_20261219 -v"""
from datetime import datetime, timedelta, timezone
import hashlib
import json
import lzma
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tools'))
from runner import cycle, dbstore, retention  # noqa: E402
from runner.kv import KV  # noqa: E402
from gi_sources.store import SourceStore  # noqa: E402
from tests.test_dbstore import Base, cli_run_output  # noqa: E402

NOW = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)


def at(days):
    return retention.iso(NOW - timedelta(days=days))


def make_db(path):
    SourceStore(path).close()
    con = sqlite3.connect(path)
    run = lambda rid, src, days, status='OK', finished=True: con.execute(  # noqa: E731
        'INSERT INTO runs(run_id, source_id, trigger, correlation_id, started_at, finished_at, status, app_version, parser_version) '
        "VALUES (?, ?, 'schedule', ?, ?, ?, ?, 't', 't')", (rid, src, rid, at(days), at(days - 0.01) if finished else None, status))
    receipt = lambda rid, src, days: con.execute(  # noqa: E731
        'INSERT INTO fetch_receipts(run_id, source_id, url, requested_at, attempt, status, outcome, byte_length, elapsed_ms, '
        "response_sha256) VALUES (?, ?, 'https://example.org/x', ?, 1, 200, 'OK', 10, 5, ?)", (rid, src, at(days), 'a' * 64))
    event = lambda eid, days, cls='operational': con.execute(  # noqa: E731
        "INSERT INTO event_log VALUES (?, ?, ?, 'runner', 'run', 'OK', ?, NULL, 1, NULL, 't', '{}')", (eid, at(days), cls, eid))
    # źródło A: stare udane, potem ostatni przebieg nieudany (40 dni temu) — chronione: ostatni i ostatni udany (50 dni)
    for rid, days, status in (('a60', 60, 'OK'), ('a50', 50, 'OK_NO_CHANGE'), ('a40', 40, 'FAILED_HTTP')):
        run(rid, 'src-a', days, status); receipt(rid, 'src-a', days)
    # źródło B: source_state.last_run_id wskazuje stary przebieg; świeży przebieg OK
    for rid, days in (('b45', 45), ('b44', 44), ('b5', 5)):
        run(rid, 'src-b', days); receipt(rid, 'src-b', days)
    con.execute("INSERT INTO source_state(source_id, enabled, interval_seconds, last_run_id) VALUES ('src-b', 1, 900, 'b45')")
    run('c70', 'src-c', 70, finished=False)                  # przebieg niezakończony: nigdy nie usuwany
    run('c69', 'src-c', 69, 'OK'); run('c1', 'src-c', 1, 'OK')
    for eid, days in (('e60', 60), ('e36', 36), ('e10', 10)):
        event(eid, days)
    event('audit60', 60, 'audit'); event('sec60', 60, 'security')
    for i in range(300):                                     # fragmentacja: wstawienia i usunięcia
        event(f'tmp{i}', 3)
    con.execute("DELETE FROM event_log WHERE event_id LIKE 'tmp%' AND CAST(substr(event_id, 4) AS INTEGER) % 2 = 0")
    con.commit(); con.close()


def rows(path, table):
    con = sqlite3.connect(path)
    try:
        return sorted(con.execute(f'SELECT * FROM {table}').fetchall(), key=repr)
    finally:
        con.close()


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / 'gi.sqlite3'
        make_db(self.db)
        self.kv = KV(mock=str(Path(self.tmp.name) / 'kv'))

    def tearDown(self):
        self.tmp.cleanup()

    def snapshot(self):
        return {t: rows(self.db, t) for t in ('runs', 'fetch_receipts', 'event_log')}


class Compact(Fixture):
    def test_same_data_fewer_bytes_source_untouched(self):
        before = hashlib.sha256(self.db.read_bytes()).hexdigest()
        raw = retention.compact(self.db)
        self.assertEqual(hashlib.sha256(self.db.read_bytes()).hexdigest(), before)
        copy = Path(self.tmp.name) / 'copy.sqlite3'
        copy.write_bytes(raw)
        self.assertLess(len(raw), self.db.stat().st_size)
        con = sqlite3.connect(copy)
        self.assertEqual(con.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
        con.close()
        for table in ('runs', 'fetch_receipts', 'event_log', 'source_state', 'records'):
            self.assertEqual(rows(copy, table), rows(self.db, table))
        SourceStore(copy, readonly=True).close()             # czytelnik pakietu otwiera kopię jak dotąd

    def test_preset_nine_reads_back_with_the_unchanged_reader(self):
        raw = retention.compact(self.db)
        store, parts = dbstore.stage_xz(raw, {}, preset=retention.COMPACT_PRESET)
        blobs = dict(parts)
        meta = {'generation': 1, 'sha256': hashlib.sha256(raw).hexdigest(), 'bytes': len(raw), 'store': store}
        self.assertEqual(dbstore.read_db(blobs.get, meta), raw)


class Plan(Fixture):
    def test_protects_what_readers_need_and_changes_nothing(self):
        before = self.snapshot()
        con = sqlite3.connect(self.db, isolation_level=None)
        result = retention.plan(con, NOW)
        con.close()
        self.assertEqual(self.snapshot(), before)
        # runs: a60 (A, starszy niż chroniony ostatni udany a50) i b44 (B) — nie: a50, a40 (ostatni A), b45 (last_run_id),
        # c70 (niezakończony), c69 (ostatni udany C sprzed 2 dni; c1 jest świeższy), świeże; zdarzenia: e60, e36 (> 35 dni)
        self.assertEqual(result['rows'], {'runs': 2, 'fetch_receipts': 2, 'event_log': 2})
        self.assertEqual(result['cutoff'], at(35)[:10] + 'T00:00:00Z')     # GI-027: granica = początek doby UTC

    def test_build_package_clock_sees_the_same_last_success_after_retention(self):
        query = ("SELECT source_id, MAX(finished_at) FROM runs WHERE status IN ('OK','OK_NO_CHANGE') AND finished_at <= ? "
                 'GROUP BY source_id ORDER BY 1')
        # gwarancja dla granic nie starszych niż PROTECT_SUCCESS_BEFORE (pakiet: cutoff wydania; Check-GiRunner24h: 24 h)
        cutoffs = [at(0.5), at(1), at(1.99)]
        con = sqlite3.connect(self.db)
        before = [con.execute(query, (c,)).fetchall() for c in cutoffs]
        con.close()
        retention.apply(self.db, NOW, put=self.kv.put, get=self.kv.get, generation=7)
        con = sqlite3.connect(self.db)
        after = [con.execute(query, (c,)).fetchall() for c in cutoffs]
        latest = con.execute('SELECT source_id, MAX(started_at) FROM runs GROUP BY 1 ORDER BY 1').fetchall()
        con.close()
        self.assertEqual(after, before)
        self.assertEqual([s for s, _ in latest], ['src-a', 'src-b', 'src-c'])


class Apply(Fixture):
    def test_archive_first_then_delete_and_restore_gives_back_everything(self):
        before = self.snapshot()
        result = retention.apply(self.db, NOW, put=self.kv.put, get=self.kv.get, generation=7)
        self.assertEqual(result['status'], 'ARCHIVED')
        blob = self.kv.get(result['archive'])
        # GI-027: adres z sumą treści
        self.assertEqual(result['archive'], f'gi/archive/ops/{at(35)[:10]}-g7-{hashlib.sha256(blob).hexdigest()}.jsonl.xz')
        self.assertEqual(hashlib.sha256(blob).hexdigest(), result['archive_sha256'])
        header, archived = retention.read_archive(blob)
        self.assertEqual(header['rows'], {'runs': 2, 'fetch_receipts': 2, 'event_log': 2})
        self.assertEqual(sorted(i['row'].get('run_id') or i['row'].get('event_id') for i in archived),
                         ['a60', 'a60', 'b44', 'b44', 'e36', 'e60'])
        after = self.snapshot()
        self.assertEqual(sum(len(v) for v in before.values()) - sum(len(v) for v in after.values()), 6)
        self.assertIn('audit60', [r[0] for r in after['event_log']])
        self.assertIn('sec60', [r[0] for r in after['event_log']])
        retention.restore(self.db, blob)
        self.assertEqual(self.snapshot(), before)

    def test_nothing_is_deleted_when_the_archive_is_not_verified(self):
        before = self.snapshot()
        waits = []

        def boom(*_):
            raise OSError('KV niedostępne')
        cases = {
            'zapis': dict(put=boom, get=self.kv.get),
            'odczyt zwrotny': dict(put=self.kv.put, get=self.absent_then(b'inne')),
            'brak po zapisie': dict(put=lambda *_: None, get=lambda key: None),
        }
        for name, io in cases.items():
            with self.subTest(name):
                with self.assertRaises((OSError, retention.ArchiveNotVerified)):
                    retention.apply(self.db, NOW, generation=7, sleep=waits.append, **io)
                self.assertEqual(self.snapshot(), before)
        self.assertEqual(waits, [10.0, 10.0] * 2)            # odczyt zwrotny ponawiany jak load_consistent

    @staticmethod
    def absent_then(value):
        """Klucza nie ma przed zapisem (kontrola istnienia, GI-027); każdy odczyt po nim zwraca `value`."""
        calls = []

        def get(key):
            calls.append(key)
            return None if len(calls) == 1 else value
        return get

    def test_eventual_consistency_second_read_succeeds(self):
        reads = []

        def lagging(key):
            reads.append(key)
            return None if len(reads) <= 2 else self.kv.get(key)      # 1: kontrola istnienia (GI-027), 2: pierwszy odczyt zwrotny
        result = retention.apply(self.db, NOW, put=self.kv.put, get=lagging, generation=7, sleep=lambda s: None)
        self.assertEqual(result['status'], 'ARCHIVED')

    def test_nothing_old_means_no_write(self):
        puts = []
        result = retention.apply(self.db, NOW - timedelta(days=200), put=lambda *a: puts.append(a), get=self.kv.get,
                                 generation=7)
        self.assertEqual(result['status'], 'NOTHING_TO_ARCHIVE')
        self.assertEqual(puts, [])


class Modes(Fixture):
    def call(self, mode, **kw):
        args = dict(compact_enabled=True, layout='xz-ab', now=NOW, put=self.kv.put, get=self.kv.get, generation=7,
                    last_date=None, sleep=lambda s: None)
        args.update(kw)
        return retention.run(self.db, mode, **args)

    def test_default_off_and_guards(self):
        before = self.snapshot()
        self.assertIsNone(self.call('off'))
        self.assertEqual(self.call('plan')['status'], 'PLAN_ONLY')
        self.assertEqual(self.call('apply', compact_enabled=False)['status'], 'HOLD_REQUIRES_COMPACT')
        self.assertEqual(self.call('apply', layout='gzip-legacy')['status'], 'HOLD_REQUIRES_COMPACT')
        self.assertEqual(self.call('usun')['status'], 'HOLD_UNKNOWN_MODE')
        self.assertIsNone(self.call('apply', last_date='2026-12-19'))
        self.assertEqual(self.snapshot(), before)

    def test_failed_attempt_counts_as_the_daily_attempt(self):
        def boom(*_):
            raise OSError('403')
        result = self.call('apply', put=boom)
        self.assertEqual((result['status'], result['date']), ('HOLD_ARCHIVE_FAILED', '2026-12-19'))


class Cycle(Base):
    """Krok w prawdziwym cyklu (runner.cycle.main) z atrapą KV."""
    def real_gi(self, exit_code=0, change=True):
        def run(*args, timeout=0):
            if not cycle.DB.exists() or cycle.DB.stat().st_size == 0:
                make_db(cycle.DB)
            if change:
                con = sqlite3.connect(cycle.DB)
                self.rows += 1
                con.execute('INSERT INTO runs(run_id, source_id, trigger, correlation_id, started_at, finished_at, status, '
                            "app_version, parser_version) VALUES (?, 'src-d', 's', 'c', ?, ?, 'OK', 't', 't')",
                            (f'd{self.rows}', at(0), at(0)))
                con.commit(); con.close()
            return subprocess.CompletedProcess(args, exit_code, stdout=cli_run_output(1), stderr='')
        return mock.patch.object(cycle, 'gi', side_effect=run)

    def go(self, env, **kw):
        with mock.patch.dict(os.environ, {'GI_DB_LAYOUT': 'xz-ab', **env}), self.real_gi(**kw), \
                mock.patch.object(retention, 'now_utc', return_value=NOW), mock.patch('builtins.print') as out:
            code = cycle.main()
        return code, [c.args[0] for c in out.call_args_list if c.args]

    def test_default_is_unchanged(self):
        self.assertEqual(self.go({})[0], 0)
        meta, raw = self.snapshot()
        self.assertNotIn('retention', meta['summary'])
        self.assertNotIn('compacted', meta['summary'])
        self.assertNotIn('last_retention_date', meta)

    def test_compact_and_apply_end_to_end(self):
        code, _ = self.go({'GI_DB_COMPACT': '1', 'GI_DB_RETENTION': 'apply'})
        self.assertEqual(code, 0)
        meta, raw = self.snapshot()
        self.assertTrue(meta['summary']['compacted'])
        self.assertEqual(meta['summary']['retention']['status'], 'ARCHIVED')
        self.assertEqual(meta['last_retention_date'], '2026-12-19')
        self.assertTrue(self.kv.get(meta['summary']['retention']['archive']))
        stored = Path(self.tmp.name) / 'stored.sqlite3'
        stored.write_bytes(raw)
        self.assertEqual(rows(stored, 'runs'), rows(cycle.DB, 'runs'))
        self.assertNotIn('a60', [r[0] for r in rows(stored, 'runs')])
        code, _ = self.go({'GI_DB_COMPACT': '1', 'GI_DB_RETENTION': 'apply'})       # ta sama doba: bez drugiej próby
        self.assertEqual(code, 0)
        self.assertNotIn('retention', self.snapshot()[0]['summary'])

    def test_compaction_keeps_the_no_change_check(self):
        self.go({'GI_DB_COMPACT': '1'})
        generation = self.meta()['generation']
        code, out = self.go({'GI_DB_COMPACT': '1'}, exit_code=1, change=False)
        self.assertEqual(code, 1)
        self.assertIn('bez zmian', out[-1])
        self.assertEqual(self.meta()['generation'], generation)

    def test_retention_failure_never_stops_the_cycle(self):
        with mock.patch.object(KV, 'put', autospec=True, side_effect=self.failing_archive_put()):
            code, out = self.go({'GI_DB_COMPACT': '1', 'GI_DB_RETENTION': 'apply'})
        self.assertEqual(code, 0)
        meta, raw = self.snapshot()
        self.assertEqual(meta['summary']['retention']['status'], 'HOLD_ARCHIVE_FAILED')
        stored = Path(self.tmp.name) / 'stored.sqlite3'
        stored.write_bytes(raw)
        self.assertIn('a60', [r[0] for r in rows(stored, 'runs')])
        self.assertTrue(any('::warning::Retencja' in line for line in out))

    def failing_archive_put(self):
        real = KV.put

        def put(kv, key, data, *a, **k):
            if key.startswith(retention.ARCHIVE_PREFIX):
                raise OSError('pośrednik odmówił')
            return real(kv, key, data, *a, **k)
        return put


class Workflow(unittest.TestCase):
    def test_off_unless_the_owner_sets_repository_variables(self):
        import yaml
        flow = yaml.safe_load((ROOT / '.github/workflows/gi.yml').read_text(encoding='utf-8'))
        env = next(step['env'] for step in flow['jobs']['cycle']['steps'] if 'GI_DB_LAYOUT' in step.get('env', {}))
        self.assertEqual(env['GI_DB_COMPACT'], "${{ vars.GI_DB_COMPACT || '0' }}")
        self.assertEqual(env['GI_DB_RETENTION'], "${{ vars.GI_DB_RETENTION || 'off' }}")


if __name__ == '__main__':
    unittest.main()
