"""Audyt V51 G4: retencja DEC-17 krok 2 (runner/retention.py) — GI-023, GI-024, GI-025, GI-026, GI-027, GI-055.
Bez sieci i produkcji: KV = katalog tymczasowy albo atrapa. python -m unittest tests.test_claude_v51_retencja_20261220 -v"""
from datetime import timedelta
import hashlib
import json
import lzma
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tools'))
from runner import cycle, retention  # noqa: E402
from runner import kv as kvmod  # noqa: E402
from runner.kv import KV  # noqa: E402
from tests.test_claude_retention_20261219 import NOW, Cycle as RetentionCycle, at, make_db, rows  # noqa: E402
from tests.test_dbstore import Base  # noqa: E402

TRICKY = 'a\u0085b\u2028c\u2029d\te\r\nf zażółć gęślą jaźń \u000b\u000c\u001c\u001d\u001e'


def legacy_archive(header, items):
    """Archiwum w formacie sprzed GI-023/027 (nagłówek z created_at, ensure_ascii=False, LF) — bajty jak dawny zapis."""
    lines = [json.dumps(header, ensure_ascii=False, sort_keys=True)]
    lines += [json.dumps(item, ensure_ascii=False, sort_keys=True) for item in items]
    return lzma.compress(('\n'.join(lines) + '\n').encode('utf-8'), format=lzma.FORMAT_XZ, check=lzma.CHECK_CRC64)


def archive_of(items):
    found = {name: 0 for name, *_ in retention.TABLES}
    for item in items:
        found[item['table']] += 1
    header = {'schema': retention.ARCHIVE_SCHEMA, 'cutoff': at(35), 'keep_days': 35, 'generation': 7,
              'created_at': retention.iso(NOW), 'rows': found}
    return legacy_archive(header, items)


def event_row(event_id, days, *, log_class='operational', subject=None, detail='{}'):
    return {'table': 'event_log', 'row': {
        'event_id': event_id, 'occurred_at': at(days), 'log_class': log_class, 'component': 'runner', 'action': 'run',
        'status': 'OK', 'correlation_id': event_id, 'subject': subject, 'duration_ms': 1, 'error_code': None,
        'app_version': 't', 'detail_json': detail}}


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = self.root / 'gi.sqlite3'
        make_db(self.db)
        self.kv = KV(mock=str(self.root / 'kv'))

    def tearDown(self):
        self.tmp.cleanup()

    def table(self, name, db=None):
        return rows(db or self.db, name)

    def snapshot(self, db=None):
        return {t: self.table(t, db) for t in ('runs', 'fetch_receipts', 'event_log')}

    def execute(self, sql, params=(), db=None):
        con = sqlite3.connect(db or self.db)
        try:
            con.execute(sql, params)
            con.commit()
        finally:
            con.close()


class UnicodeSeparators(Fixture):
    """GI-023: rekordy rozdziela tylko LF; U+0085/U+2028/U+2029 i inne znaki z str.splitlines to treść wartości."""

    def setUp(self):
        super().setUp()
        self.execute("INSERT INTO event_log VALUES ('uni', ?, 'operational', 'runner', 'run', 'OK', 'uni', ?, NULL, NULL, "
                     "'t', ?)", (at(40), TRICKY, json.dumps({'tekst': TRICKY}, ensure_ascii=False)))

    def test_round_trip_keeps_every_record_and_value(self):
        before = self.snapshot()
        result = retention.apply(self.db, NOW, put=self.kv.put, get=self.kv.get, generation=7)
        self.assertEqual(result['status'], 'ARCHIVED')
        blob = self.kv.get(result['archive'])
        text = lzma.decompress(blob).decode('utf-8')
        self.assertIn('\u2028', text)                       # wartości bez zmian: znak zostaje w treści, nie jako ucieczka
        self.assertTrue(text.endswith('\n'))                 # fizyczna końcowa linia
        header, archived = retention.read_archive(blob)
        self.assertEqual(len(archived), sum(header['rows'].values()))
        uni = [i['row'] for i in archived if i['row'].get('event_id') == 'uni']
        self.assertEqual(uni[0]['subject'], TRICKY)
        self.assertEqual(json.loads(uni[0]['detail_json']), {'tekst': TRICKY})
        report = retention.restore(self.db, blob)
        self.assertEqual((report['status'], report['inserted'], report['conflict']), ('RESTORED', len(archived), 0))
        self.assertEqual(self.snapshot(), before)

    def test_legacy_archive_reads_unchanged(self):
        items = [event_row('old1', 40, subject=TRICKY), event_row('old2', 41, detail=json.dumps({'x': '\u2029'}))]
        blob = archive_of(items)
        digest = hashlib.sha256(blob).hexdigest()
        header, archived = retention.read_archive(blob)
        self.assertEqual([i['row']['event_id'] for i in archived], ['old1', 'old2'])
        self.assertEqual(archived[0]['row']['subject'], TRICKY)
        self.assertEqual(hashlib.sha256(blob).hexdigest(), digest)

    def test_damaged_archives_are_refused(self):
        good = [json.dumps({'schema': retention.ARCHIVE_SCHEMA, 'rows': {'runs': 0, 'fetch_receipts': 0, 'event_log': 1}}),
                json.dumps(event_row('e', 40))]
        cases = {
            'ucięty JSON': '\n'.join(good)[:-5] + '\n',
            'pusta linia w środku': good[0] + '\n\n' + good[1] + '\n',
            'dwie puste linie na końcu': '\n'.join(good) + '\n\n',
            'nieznana tabela': good[0] + '\n' + json.dumps({'table': 'records', 'row': {}}) + '\n',
            'wiersz nie-obiekt': good[0] + '\n[1, 2]\n',
            'brak rows w nagłówku': json.dumps({'schema': retention.ARCHIVE_SCHEMA}) + '\n' + good[1] + '\n',
            'pusty': '',
        }
        for name, text in cases.items():
            with self.subTest(name):
                with self.assertRaises(ValueError):
                    retention.read_archive(lzma.compress(text.encode('utf-8'), format=lzma.FORMAT_XZ))


class RestoreAccounting(Fixture):
    """GI-024: restore rozlicza inserted / identical / conflict; błąd ograniczenia = ROLLBACK całości."""

    def test_new_identical_and_conflicting_rows(self):
        existing = self.table('event_log')
        identical = [r for r in existing if r[0] == 'e10'][0]
        cols = ['event_id', 'occurred_at', 'log_class', 'component', 'action', 'status', 'correlation_id', 'subject',
                'duration_ms', 'error_code', 'app_version', 'detail_json']
        same = {'table': 'event_log', 'row': dict(zip(cols, identical))}
        changed = {'table': 'event_log', 'row': {**dict(zip(cols, [r for r in existing if r[0] == 'e36'][0])),
                                                  'detail_json': '{"inna": "treść"}'}}
        blob = archive_of([event_row('nowy', 50), same, changed])
        report = retention.restore(self.db, blob)
        self.assertEqual({k: report[k] for k in ('rows', 'inserted', 'identical', 'conflict')},
                         {'rows': 3, 'inserted': 1, 'identical': 1, 'conflict': 1})
        self.assertEqual(report['status'], 'HOLD_RESTORE_CONFLICT')
        self.assertEqual(report['conflicts'], [{'table': 'event_log', 'key': 'e36'}])
        after = {r[0]: r for r in self.table('event_log')}
        self.assertEqual(after['e36'], [r for r in existing if r[0] == 'e36'][0])      # istniejący wiersz nietknięty
        self.assertEqual(after['nowy'][11], '{}')                                      # odczyt zwrotny wstawionego

    def test_constraint_violation_rolls_back_everything(self):
        before = self.snapshot()
        cases = {
            'CHECK log_class': [event_row('ok1', 50), event_row('zly', 50, log_class='debug')],
            'NOT NULL': [event_row('ok2', 50), {'table': 'runs', 'row': {'run_id': 'r-null', 'source_id': 's'}}],
            'kolumna spoza bazy': [event_row('ok3', 50), {'table': 'event_log', 'row': {'event_id': 'x', 'obca': 1}}],
            'wiersz bez klucza': [event_row('ok4', 50), {'table': 'runs', 'row': {'source_id': 's'}}],
        }
        for name, items in cases.items():
            with self.subTest(name):
                with self.assertRaises(retention.RestoreFailed):
                    retention.restore(self.db, archive_of(items))
                self.assertEqual(self.snapshot(), before)          # także pierwszy, poprawny wiersz cofnięty

    def test_foreign_keys_are_enforced_during_restore(self):
        con = sqlite3.connect(self.db)
        con.execute('CREATE TABLE parents(id TEXT PRIMARY KEY)')
        con.commit(); con.close()
        with mock.patch.object(retention, 'TABLES', retention.TABLES + (('event_children', 'at', 'id', '1'),)):
            con = sqlite3.connect(self.db)
            con.execute('CREATE TABLE event_children(id TEXT PRIMARY KEY, at TEXT, parent TEXT REFERENCES parents(id))')
            con.commit(); con.close()
            blob = legacy_archive({'schema': retention.ARCHIVE_SCHEMA, 'rows': {'runs': 0, 'fetch_receipts': 0,
                                                                                'event_log': 1, 'event_children': 1}},
                                  [event_row('ok5', 50), {'table': 'event_children', 'row': {'id': 'c', 'at': at(50),
                                                                                             'parent': 'brak'}}])
            with self.assertRaises(retention.RestoreFailed):
                retention.restore(self.db, blob)
        self.assertNotIn('ok5', [r[0] for r in self.table('event_log')])

    def test_full_cycle_archive_then_restore_reports_inserted(self):
        before = self.snapshot()
        result = retention.apply(self.db, NOW, put=self.kv.put, get=self.kv.get, generation=7)
        blob = self.kv.get(result['archive'])
        report = retention.restore(self.db, blob)
        self.assertEqual((report['status'], report['inserted'], report['identical']), ('RESTORED', 6, 0))
        self.assertEqual(self.snapshot(), before)
        again = retention.restore(self.db, blob)                  # powtórzone przywrócenie: same identyczne
        self.assertEqual((again['status'], again['inserted'], again['identical']), ('RESTORED', 0, 6))


class PlanNeverStops(Fixture):
    """GI-025: tryb plan zgłasza HOLD zamiast wyjątku SQLite; poprawny plan daje liczby i nic nie zmienia."""

    def call(self, mode='plan', db=None, **kw):
        args = dict(compact_enabled=True, layout='xz-ab', now=NOW, put=self.kv.put, get=self.kv.get, generation=7,
                    last_date=None, sleep=lambda s: None)
        args.update(kw)
        return retention.run(db or self.db, mode, **args)

    def test_missing_table(self):
        self.execute('DROP TABLE event_log')
        before = {t: self.table(t) for t in ('runs', 'fetch_receipts')}
        for mode in ('plan', 'apply'):
            with self.subTest(mode):
                result = self.call(mode)
                self.assertEqual(result['status'], 'HOLD_PLAN_FAILED' if mode == 'plan' else 'HOLD_ARCHIVE_FAILED')
                self.assertEqual(result['reason'], 'OperationalError')
                self.assertEqual(result['date'], '2026-12-19')
                self.assertEqual({t: self.table(t) for t in ('runs', 'fetch_receipts')}, before)

    def test_execute_error_and_locked_database(self):
        class Broken:
            def __init__(self, real):
                self.real = real

            def execute(self, sql, *a):
                if 'COUNT' in sql:
                    raise sqlite3.OperationalError('disk I/O error')
                return self.real.execute(sql, *a)

            def __getattr__(self, name):
                return getattr(self.real, name)
        real_connect = sqlite3.connect
        with mock.patch.object(retention.sqlite3, 'connect', side_effect=lambda *a, **k: Broken(real_connect(*a, **k))):
            self.assertEqual(self.call()['status'], 'HOLD_PLAN_FAILED')
        with mock.patch.object(retention.sqlite3, 'connect', side_effect=sqlite3.OperationalError('database is locked')):
            result = self.call()
        self.assertEqual((result['status'], result['reason']), ('HOLD_PLAN_FAILED', 'OperationalError'))
        with mock.patch.object(retention.sqlite3, 'connect', side_effect=sqlite3.DatabaseError('file is not a database')):
            self.assertEqual(self.call()['reason'], 'DatabaseError')

    def test_valid_plan_reports_counts(self):
        before = self.snapshot()
        result = self.call()
        self.assertEqual(result['status'], 'PLAN_ONLY')
        self.assertEqual(result['rows'], {'runs': 2, 'fetch_receipts': 2, 'event_log': 2})
        self.assertEqual(self.snapshot(), before)


class TypedStorageErrors(Fixture):
    """GI-026: błąd KV w archiwizacji = typowany KVError obsłużony w retencji; granice CLI dają kod 1 z komunikatem."""

    def call(self, **kw):
        args = dict(compact_enabled=True, layout='xz-ab', now=NOW, put=self.kv.put, get=self.kv.get, generation=7,
                    last_date=None, sleep=lambda s: None)
        args.update(kw)
        return retention.run(self.db, 'apply', **args)

    def test_failed_put_and_get_delete_nothing(self):
        before = self.snapshot()

        def put_500(key, data):
            raise kvmod.KVError(f'zapis {key}: HTTP 500', 500)

        def get_503(key):
            raise kvmod.KVError(f'odczyt {key}: HTTP 503', 503)
        cases = {'PUT': dict(put=put_500), 'GET': dict(get=get_503),
                 'termin': dict(put=lambda k, d: (_ for _ in ()).throw(kvmod.KVTimeout('termin')))}
        for name, io in cases.items():
            with self.subTest(name):
                result = self.call(**io)
                self.assertEqual(result['status'], 'HOLD_ARCHIVE_FAILED')
                self.assertIn(result['reason'], ('KVError', 'KVTimeout'))
                self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.call(put=put_500)['http_status'], 500)

    def test_library_error_is_not_systemexit(self):
        self.assertFalse(issubclass(kvmod.KVError, SystemExit))
        with mock.patch.dict(os.environ, {}, clear=True), self.assertRaises(kvmod.KVError):
            KV.from_env()

    def test_cycle_cli_boundary_keeps_exit_code_one(self):
        with mock.patch.object(cycle, 'main', side_effect=kvmod.KVError('odczyt gi/meta.json: HTTP 500', 500)):
            with self.assertRaises(SystemExit) as stop:
                cycle.cli()
        self.assertEqual(stop.exception.code, 'magazyn KV: odczyt gi/meta.json: HTTP 500')   # str = kod wyjścia 1
        with mock.patch.object(cycle, 'main', return_value=4):
            self.assertEqual(cycle.cli(), 4)

    def test_dbstore_cli_boundary(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith(('GI_STORE', 'KV_MOCK'))}
        done = subprocess.run([sys.executable, '-B', '-m', 'runner.dbstore', 'check'], cwd=ROOT, env=env,
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 1)
        self.assertIn('magazyn KV: brak zmiennych GI_STORE_URL / GI_STORE_TOKEN', done.stderr)
        self.assertNotIn('Traceback', done.stderr)


class TypedErrorsInCycle(Base):
    """GI-026 w prawdziwym cyklu: nieudany zapis archiwum nie ogłasza nieudanego cyklu ani nie przerywa zapisu bazy."""
    real_gi = RetentionCycle.real_gi
    go = RetentionCycle.go

    def test_archive_put_failure_is_a_retention_hold_only(self):
        real = KV.put

        def put(kv, key, data, *a, **k):
            if key.startswith(retention.ARCHIVE_PREFIX):
                raise kvmod.KVError(f'zapis {key}: HTTP 500', 500)
            return real(kv, key, data, *a, **k)
        with mock.patch.object(KV, 'put', autospec=True, side_effect=put):
            code, out = self.go({'GI_DB_COMPACT': '1', 'GI_DB_RETENTION': 'apply'})
        self.assertEqual(code, 0)
        meta, raw = self.snapshot()
        self.assertEqual(meta['summary']['retention']['status'], 'HOLD_ARCHIVE_FAILED')
        self.assertEqual(meta['summary']['retention']['http_status'], 500)
        self.assertFalse([line for line in out if isinstance(line, str) and '"error"' in line])
        stored = Path(self.tmp.name) / 'stored.sqlite3'
        stored.write_bytes(raw)
        self.assertIn('a60', [r[0] for r in rows(stored, 'runs')])


class ArchiveKeys(Fixture):
    """GI-027: adres archiwum z sumą treści; różne archiwa tej samej doby i generacji nie nadpisują się."""

    def copy(self, name):
        path = self.root / name
        shutil.copyfile(self.db, path)
        return path

    def test_two_different_archives_same_day_and_generation(self):
        other = self.copy('other.sqlite3')
        self.execute("INSERT INTO event_log VALUES ('tylko-w-drugiej', ?, 'operational', 'runner', 'run', 'OK', 'x', NULL, "
                     "NULL, NULL, 't', '{}')", (at(50),), db=other)
        first = retention.apply(self.db, NOW, put=self.kv.put, get=self.kv.get, generation=7)
        second = retention.apply(other, NOW, put=self.kv.put, get=self.kv.get, generation=7)
        self.assertNotEqual(first['archive'], second['archive'])
        for result in (first, second):
            blob = self.kv.get(result['archive'])
            self.assertEqual(hashlib.sha256(blob).hexdigest(), result['archive_sha256'])
            self.assertIn(result['archive_sha256'], result['archive'])
        self.assertEqual(retention.read_archive(self.kv.get(first['archive']))[0]['rows']['event_log'], 2)
        self.assertEqual(retention.read_archive(self.kv.get(second['archive']))[0]['rows']['event_log'], 3)

    def test_identical_retry_is_idempotent(self):
        retry = self.copy('retry.sqlite3')            # ta sama baza po odrzuconym zatwierdzeniu (meta nie przesunięta)
        puts = []

        def put(key, data):
            puts.append(key)
            self.kv.put(key, data)
        first = retention.apply(self.db, NOW, put=put, get=self.kv.get, generation=7)
        later = retention.apply(retry, NOW + timedelta(hours=3), put=put, get=self.kv.get, generation=7)
        self.assertEqual(later['status'], 'ARCHIVED')
        self.assertEqual(later['archive'], first['archive'])
        self.assertEqual(puts, [first['archive']])     # drugi zapis niepotrzebny: te same bajty pod tym samym kluczem
        self.assertEqual(self.snapshot(retry), self.snapshot())

    def test_foreign_bytes_at_the_key_are_never_overwritten(self):
        side = {}                                       # ta sama treść w osobnym magazynie wyznacza adres archiwum
        key = retention.apply(self.copy('probe.sqlite3'), NOW, put=side.__setitem__, get=side.get, generation=7)['archive']
        self.kv.put(key, b'cudza tresc')
        before, waits = self.snapshot(), []
        with self.assertRaisesRegex(retention.ArchiveNotVerified, 'leży inna treść'):
            retention.apply(self.db, NOW, put=self.kv.put, get=self.kv.get, generation=7, sleep=waits.append)
        self.assertEqual(waits, [])                     # odmowa od razu i z tą przyczyną, a nie po próbach odczytu zwrotnego
        self.assertEqual(self.kv.get(key), b'cudza tresc')
        self.assertEqual(self.snapshot(), before)

    def test_legacy_key_and_header_restore(self):
        items = [event_row('legacy-1', 60)]
        blob = archive_of(items)
        self.kv.put('gi/archive/ops/2026-11-14-g7.jsonl.xz', blob)
        report = retention.restore(self.db, self.kv.get('gi/archive/ops/2026-11-14-g7.jsonl.xz'))
        self.assertEqual((report['status'], report['inserted']), ('RESTORED', 1))


class UnfinishedRunsKeepReceipts(Fixture):
    """GI-055: potwierdzenia pobrań każdego niezakończonego przebiegu są chronione, nie tylko najnowszego w źródle."""

    def setUp(self):
        super().setUp()
        con = sqlite3.connect(self.db)
        for rid, days, finished in (('u-old', 50, False), ('u-new', 45, False), ('f-done', 48, True)):
            con.execute('INSERT INTO runs(run_id, source_id, trigger, correlation_id, started_at, finished_at, status, '
                        "app_version, parser_version) VALUES (?, 'src-u', 'schedule', ?, ?, ?, ?, 't', 't')",
                        (rid, rid, at(days), at(days - 0.01) if finished else None, 'OK' if finished else 'RUNNING'))
            con.execute('INSERT INTO fetch_receipts(run_id, source_id, url, requested_at, attempt, status, outcome, '
                        "byte_length, elapsed_ms, response_sha256) VALUES (?, 'src-u', 'https://example.org/u', ?, 1, 200, "
                        "'OK', 10, 5, ?)", (rid, at(days), 'b' * 64))
        con.execute("INSERT INTO runs(run_id, source_id, trigger, correlation_id, started_at, finished_at, status, "
                    "app_version, parser_version) VALUES ('f-new', 'src-u', 'schedule', 'f', ?, ?, 'OK', 't', 't')",
                    (at(3), at(2.99)))     # ostatni udany sprzed PROTECT_SUCCESS_BEFORE — chroniony zamiast f-done
        con.commit(); con.close()

    def receipts_of(self, db=None):
        return sorted(r[1] for r in self.table('fetch_receipts', db))

    def test_plan_and_apply(self):
        con = sqlite3.connect(self.db, isolation_level=None)
        planned = retention.plan(con, NOW)
        con.close()
        # dotychczasowe: a60, b44; z nowych tylko f-done (zakończony, nie ostatni udany src-u — ten jest f-new)
        self.assertEqual(planned['rows']['fetch_receipts'], 3)
        result = retention.apply(self.db, NOW, put=self.kv.put, get=self.kv.get, generation=7)
        _, archived = retention.read_archive(self.kv.get(result['archive']))
        archived_runs = sorted(i['row']['run_id'] for i in archived if i['table'] == 'fetch_receipts')
        self.assertEqual(archived_runs, ['a60', 'b44', 'f-done'])
        self.assertIn('u-old', self.receipts_of())
        self.assertIn('u-new', self.receipts_of())
        self.assertNotIn('f-done', self.receipts_of())
        self.assertIn('u-old', [r[0] for r in self.table('runs')])

    def test_new_run_starting_during_apply_waits_and_keeps_its_audit(self):
        attempts = []

        def put(key, data):
            con = sqlite3.connect(self.db, timeout=0)      # inny proces próbuje zacząć przebieg w trakcie retencji
            try:
                con.execute('INSERT INTO runs(run_id, source_id, trigger, correlation_id, started_at, status, app_version, '
                            "parser_version) VALUES ('w-trakcie', 'src-u', 'schedule', 'w', ?, 'RUNNING', 't', 't')",
                            (at(60),))
                con.commit()
                attempts.append('zapisany')
            except sqlite3.OperationalError:
                attempts.append('zablokowany')
            finally:
                con.close()
            self.kv.put(key, data)
        result = retention.apply(self.db, NOW, put=put, get=self.kv.get, generation=7)
        self.assertEqual(result['status'], 'ARCHIVED')
        self.assertEqual(attempts, ['zablokowany'])        # BEGIN IMMEDIATE: spójny obraz, nikt nie pisze w trakcie
        self.execute("INSERT INTO runs(run_id, source_id, trigger, correlation_id, started_at, status, app_version, "
                     "parser_version) VALUES ('w-trakcie', 'src-u', 'schedule', 'w', ?, 'RUNNING', 't', 't')", (at(60),))
        self.execute("INSERT INTO fetch_receipts(run_id, source_id, url, requested_at, attempt, status, outcome, byte_length, "
                     "elapsed_ms) VALUES ('w-trakcie', 'src-u', 'https://example.org/w', ?, 1, 200, 'OK', 1, 1)", (at(60),))
        con = sqlite3.connect(self.db, isolation_level=None)
        planned = retention.plan(con, NOW + timedelta(days=1))
        keep = [r[0] for r in con.execute('SELECT run_id FROM runs WHERE finished_at IS NULL')]
        con.close()
        self.assertEqual(planned['rows']['fetch_receipts'], 0)
        self.assertIn('w-trakcie', keep)


if __name__ == '__main__':
    unittest.main()
