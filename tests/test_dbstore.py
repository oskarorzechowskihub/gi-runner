"""Izolowane testy formatu bazy GI w KV (DEC-17, kroki 0 i 1). KV = katalog tymczasowy (KV_MOCK_DIR); bez sieci i produkcji.
python -m unittest tests.test_dbstore -v"""
import functools, gzip, hashlib, importlib.util, json, os, sqlite3, subprocess, sys, tempfile, unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tools'))  # Build-CloudGiPackage po scaleniu z PR #5 importuje CloudGiWindow
from runner import cycle, dbstore  # noqa: E402
from runner.kv import KV  # noqa: E402
from gi_sources.runner import RunResult  # noqa: E402
from gi_sources.store import SourceStore  # noqa: E402


def cli_run_output(records_new):
    """Wyjście `gi_sources run --due` w rzeczywistym kształcie: lista RunResult.__dict__ (liczniki w `counters`)."""
    counters = {'records_seen': records_new, 'records_new': records_new, 'records_revised': 0, 'records_unchanged': 0,
                'observations_new': 0, 'observations_revised': 0, 'rejected': 0, 'requests': 1, 'bytes_fetched': 10}
    return json.dumps([RunResult('test-source', 'OK', 'run-1', None, counters, 5).__dict__], ensure_ascii=False, indent=1)

REAL_WRITERS_STOPPED = dbstore.writers_stopped


def load_tool(name):
    spec = importlib.util.spec_from_file_location(name.replace('-', '_'), ROOT / 'tools' / f'{name}.py')
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def legacy_reader(kv):
    """Czytelnik sprzed DEC-17 (jak dotychczasowe narzędzia i lustro PC): gzip z jednej wartości + suma z meta."""
    meta = json.loads(kv.get('gi/meta.json'))
    raw = gzip.decompress(kv.get('gi/db.sqlite3.gz'))
    return hashlib.sha256(raw).hexdigest() == meta['sha256'] and len(raw) == meta['bytes']


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        self.kvdir, self.data = t / 'kv', t / 'data'
        # GI_BOOTSTRAP=1: izolowany test zaczyna od pustego magazynu jawnie (GI-007); bez niego brak meta = HOLD
        self.env = mock.patch.dict(os.environ, {'KV_MOCK_DIR': str(self.kvdir), 'GI_BRIEF': '0', 'GI_CONSISTENCY_WAIT': '0',
                                                'GI_CYCLE_PAUSED': '1', 'GI_BOOTSTRAP': '1'})
        self.env.start()
        self.paths = mock.patch.multiple(cycle, DATA=self.data, DB=self.data / 'gi_sources.sqlite3')
        self.paths.start()
        self.gh = mock.patch.object(dbstore, 'writers_stopped', return_value=(True, {'state': 'disabled_manually'}))
        self.gh.start()                  # bez sieci: potwierdzenie z GitHub podstawione (osobny test sprawdza prawdziwą funkcję)
        self.kv = KV(mock=str(self.kvdir))
        self.rows = 0

    def tearDown(self):
        self.gh.stop(); self.paths.stop(); self.env.stop(); self.tmp.cleanup()

    def fake_gi(self, payload=2000):
        """Zastępuje `python -m gi_sources run --due`: dopisuje wiersze (część losowa = słabo kompresowalna) do bazy."""
        def run(*args, timeout=0):
            if not cycle.DB.exists():   # baza o prawdziwym schemacie gi_sources (przywracanie sprawdza schemat — GI-009)
                SourceStore(cycle.DB).close()
            con = sqlite3.connect(cycle.DB)
            con.execute('CREATE TABLE IF NOT EXISTS t (i INTEGER PRIMARY KEY, txt TEXT, blob BLOB)')
            for _ in range(20):
                self.rows += 1
                con.execute('INSERT INTO t (txt, blob) VALUES (?, ?)', ('rekord ' * 50, os.urandom(payload)))
            stamp = f'2026-12-05T10:{self.rows // 20 % 60:02d}:00Z'   # czas danych (jak gi_sources: MAX(runs.finished_at))
            con.execute("INSERT INTO runs (run_id, source_id, trigger, correlation_id, started_at, finished_at, status, app_version, "
                        "parser_version) VALUES (?, 'test-source', 'test', 'c', ?, ?, 'OK', 't', 't')", (str(self.rows), stamp, stamp))
            con.commit(); con.close()
            return subprocess.CompletedProcess(args, 0, stdout=cli_run_output(20), stderr='')
        return mock.patch.object(cycle, 'gi', side_effect=run)

    def cycle(self, layout='gzip-legacy', **kw):
        with mock.patch.dict(os.environ, {'GI_DB_LAYOUT': layout}), self.fake_gi(**kw):
            return cycle.main()

    def meta(self):
        return json.loads(self.kv.get('gi/meta.json') or b'{}')

    def snapshot(self):
        return dbstore.load_consistent(self.kv.get, tries=1, sleep=lambda s: None)


class LegacyAndSwitch(Base):
    def test_legacy_unchanged_default(self):
        self.assertEqual(self.cycle(), 0)
        self.assertEqual(self.cycle(), 0)
        m = self.meta()
        self.assertEqual(m['generation'], 2)
        self.assertNotIn('store', m)
        self.assertIsNotNone(self.kv.get('gi/db.prev.sqlite3.gz'))
        self.assertTrue(legacy_reader(self.kv))
        self.assertEqual(m['summary']['records_new'], 20)

    def test_switch_to_xz_ab_alternates_slots_and_keeps_prev(self):
        self.cycle(); self.cycle()
        self.assertEqual(self.cycle('xz-ab'), 0)
        m3 = self.meta()
        self.assertEqual(m3['store']['slot'], 'A')
        self.assertNotIn('prev_store', m3)
        self.assertFalse(legacy_reader(self.kv), 'stary czytelnik musi odmówić (fail-closed), a nie czytać nieaktualną bazę')
        meta, raw = self.snapshot()
        self.assertEqual(hashlib.sha256(raw).hexdigest(), m3['sha256'])
        self.assertEqual(self.cycle('xz-ab'), 0)
        m4 = self.meta()
        self.assertEqual(m4['store']['slot'], 'B')
        self.assertEqual(m4['prev_store']['slot'], 'A')
        self.assertEqual(m4['prev_store']['generation'], 3)
        a_part = m3['store']['parts'][0]
        self.assertEqual(hashlib.sha256(self.kv.get(a_part['key'])).hexdigest(), a_part['sha256'], 'slot A nienaruszony')
        self.assertEqual(json.loads(cycle.json.dumps(m4['summary']))['records_new'], 20)

    def test_rollback_to_legacy(self):
        self.cycle(); self.cycle('xz-ab'); self.cycle('xz-ab')
        before = self.meta()
        self.assertEqual(self.cycle('gzip-legacy'), 0)
        m = self.meta()
        self.assertNotIn('store', m); self.assertNotIn('prev_store', m)
        self.assertTrue(legacy_reader(self.kv), 'po powrocie stary czytelnik znów działa')
        prev = gzip.decompress(self.kv.get('gi/db.prev.sqlite3.gz'))
        self.assertEqual(hashlib.sha256(prev).hexdigest(), before['sha256'], 'prev = generacja sprzed powrotu')

    def test_kv_writes_budget_per_run(self):
        self.cycle()
        self.cycle()
        self.assertEqual(self.meta()['generation'], 2)
        with mock.patch('builtins.print') as p:
            self.cycle('xz-ab')
        out = json.loads(next(c.args[0] for c in p.call_args_list if c.args and str(c.args[0]).startswith('{')))
        self.assertEqual(out['kv_writes'], 2, 'xz-ab przy 1 części: część + meta (bez kopii prev) — o 1 zapis mniej niż dziś')


class MultiPart(Base):
    def test_parts_written_before_manifest_and_read_back(self):
        small = functools.partial(dbstore.stage_xz, part_bytes=16 * 1024, max_parts=64)
        with mock.patch.object(cycle.dbstore, 'stage_xz', small):
            self.cycle(payload=8000); self.cycle('xz-ab', payload=8000)
        m = self.meta()
        self.assertGreater(len(m['store']['parts']), 2)
        order = []
        real_put = KV.put
        def spy(kv, key, data, if_generation=None):
            order.append(key); return real_put(kv, key, data, if_generation)
        with mock.patch.object(cycle.dbstore, 'stage_xz', small), mock.patch.object(KV, 'put', spy):
            self.assertEqual(self.cycle('xz-ab', payload=8000), 0)
        self.assertEqual(order[-1], 'gi/meta.json', 'manifest (meta) zapisywany jako ostatni')
        self.assertTrue(all(k.startswith('gi/db/B/') for k in order[:-1]))
        meta, raw = self.snapshot()
        self.assertEqual(len(raw), meta['bytes'])

    def test_too_large_writes_no_database(self):
        self.cycle()
        before = self.meta()
        tiny = functools.partial(dbstore.stage_xz, part_bytes=1024, max_parts=2)
        with mock.patch.object(cycle.dbstore, 'stage_xz', tiny):
            self.assertEqual(self.cycle('xz-ab', payload=8000), 7)
        after = self.meta()
        self.assertTrue(after.pop(dbstore.REFUSAL), 'jedyny zapis: notatka o odmowie (R50)')
        self.assertEqual(after, before)
        self.assertFalse(any(p.name.startswith('gi__db__') for p in self.kvdir.iterdir()))

    def test_full_parts_are_not_an_alarm(self):
        """Przy ≥ 2 częściach największa część = PART_BYTES; w skali testu PART_BYTES = ALARM_BYTES (jak 20 MiB w produkcji)."""
        K = 16 * 1024
        small = functools.partial(dbstore.stage_xz, part_bytes=K, max_parts=64)
        with mock.patch.multiple(dbstore, PART_BYTES=K, MAX_PARTS=64, WARN_BYTES=12 * 1024, ALARM_BYTES=K), \
                mock.patch.object(cycle.dbstore, 'stage_xz', small):
            self.cycle('xz-ab', payload=8000)
            with mock.patch('builtins.print') as p:
                self.assertEqual(self.cycle('xz-ab', payload=8000), 0, 'pełne części to stan normalny — bez czerwonego przebiegu')
        m = self.meta()
        self.assertGreaterEqual(len(m['store']['parts']), 2)
        self.assertEqual(max(x['bytes'] for x in m['store']['parts']), K)
        self.assertEqual(m['size_state'], 'ok')
        self.assertFalse(any('::error::' in str(c.args[0]) for c in p.call_args_list))


class Failures(Base):
    def test_interrupted_write_keeps_previous_generation_readable(self):
        self.cycle('xz-ab'); self.cycle('xz-ab')
        before = self.meta()
        real_put = KV.put
        def crash(kv, key, data, if_generation=None):
            if key == 'gi/meta.json':
                raise RuntimeError('przerwany przebieg (np. anulowanie zadania)')
            return real_put(kv, key, data, if_generation)
        with mock.patch.object(KV, 'put', crash), self.assertRaises(RuntimeError):
            self.cycle('xz-ab')
        meta, raw = self.snapshot()
        self.assertEqual(meta, before)
        self.assertEqual(hashlib.sha256(raw).hexdigest(), before['sha256'])
        self.assertEqual(self.cycle('xz-ab'), 0, 'następny cykl kontynuuje od nienaruszonej generacji')

    def test_legacy_interrupted_write_is_detected(self):
        self.cycle(); self.cycle()
        real_put = KV.put
        def crash(kv, key, data, if_generation=None):
            if key == 'gi/meta.json':
                raise RuntimeError('przerwany przebieg')
            return real_put(kv, key, data, if_generation)
        with mock.patch.object(KV, 'put', crash), self.assertRaises(RuntimeError):
            self.cycle()
        with self.assertRaises(dbstore.Inconsistent):
            self.snapshot()  # w starym układzie przerwany zapis zostawia niespójność — powód zapisu A/B z manifestem na końcu

    def test_inconsistent_manifest_and_corrupted_part(self):
        self.cycle('xz-ab')
        m = self.meta()
        key = m['store']['parts'][0]['key']
        p = self.kvdir / key.replace('/', '__')
        p.write_bytes(p.read_bytes()[:-1] + b'\x00')
        slept = []
        with self.assertRaises(dbstore.Inconsistent):
            dbstore.load_consistent(self.kv.get, tries=3, wait=1, sleep=slept.append)
        self.assertEqual(slept, [1, 1], 'ponowienia z odstępem, potem odmowa — bez częściowych danych')
        bad = {**m, 'sha256': '0' * 64}
        self.kv.put('gi/meta.json', json.dumps(bad).encode())
        with self.assertRaises(dbstore.Inconsistent):
            self.snapshot()
        self.assertEqual(self.cycle('xz-ab'), 3, 'runner nic nie zapisuje przy niespójnej bazie')

    def test_eventual_consistency_retry_succeeds(self):
        self.cycle('xz-ab'); self.cycle('xz-ab')
        m = self.meta()
        key = m['store']['parts'][0]['key']
        stale = {'n': 1}
        def get(k):
            if k == key and stale['n']:
                stale['n'] -= 1
                return b'stara-wartosc'
            return self.kv.get(k)
        meta, raw = dbstore.load_consistent(get, tries=3, wait=0, sleep=lambda s: None)
        self.assertEqual(meta['generation'], m['generation'])

    def test_cas_conflict_leaves_foreign_generation(self):
        self.cycle('xz-ab')
        real_put = KV.put
        def racer(kv, key, data, if_generation=None):
            if key.startswith('gi/db/'):
                foreign = {**json.loads(kv.get('gi/meta.json')), 'generation': 99}
                real_put(kv, 'gi/meta.json', json.dumps(foreign).encode())
            return real_put(kv, key, data, if_generation)
        with mock.patch.object(KV, 'put', racer):
            self.assertEqual(self.cycle('xz-ab'), 4)
        self.assertEqual(self.meta()['generation'], 99)

    def test_restore_prev(self):
        self.cycle('xz-ab'); self.cycle('xz-ab'); self.cycle('xz-ab')
        m = self.meta()
        new = dbstore.restore_prev_meta(m, '2026-12-04T00:00:00Z')
        raw = dbstore.read_db(self.kv.get, new)
        self.assertEqual(hashlib.sha256(raw).hexdigest(), m['prev_store']['sha256'])
        self.assertEqual(new['generation'], m['generation'] + 1)
        self.assertEqual(new['prev_store']['sha256'], m['sha256'], 'przywrócenie da się cofnąć')
        self.kv.put('gi/meta.json', json.dumps(new).encode(), if_generation=m['generation'])
        self.assertEqual(self.cycle('xz-ab'), 0)
        self.assertEqual(self.meta()['store']['slot'], 'B' if new['store']['slot'] == 'A' else 'A')
        with self.assertRaises(dbstore.Inconsistent):
            dbstore.restore_prev_meta({'generation': 3}, 'x')

    def test_restore_from_independent_backup_file(self):
        self.cycle('xz-ab'); self.cycle('xz-ab')
        backup = Path(self.tmp.name) / 'GI_BAZA_kopia.sqlite3.xz'
        meta, raw = self.snapshot()
        backup.write_bytes(dbstore.compress(raw, 'xz'))              # kopia dobowa poza KV (np. Drive)
        self.cycle('xz-ab')                                          # baza poszła dalej
        bad = self.kvdir / self.meta()['store']['parts'][0]['key'].replace('/', '__')
        bad.write_bytes(b'uszkodzenie')                              # bieżąca generacja zniszczona
        with self.assertRaises(dbstore.Inconsistent):
            self.snapshot()
        with mock.patch('builtins.print') as p:
            dbstore.main(['restore-file', str(backup)])              # bez --apply: tylko sprawdzenie
        self.assertIn('"applied": false', p.call_args.args[0])
        with self.assertRaises(dbstore.Inconsistent):
            self.snapshot()
        with self.assertRaises(SystemExit):                            # --apply bez progu ciągłości (--not-before) albo --allow-older
            dbstore.main(['restore-file', str(backup), '--apply'])
        with mock.patch('builtins.print'), self.assertRaises(SystemExit):  # dane kopii (10:02) starsze niż cutoff wydania
            dbstore.main(['restore-file', str(backup), '--apply', '--not-before', '2026-12-05T10:30:00Z'])
        with self.assertRaises(dbstore.Inconsistent):
            self.snapshot()                                          # nic nie zapisano
        with mock.patch('builtins.print'):
            dbstore.main(['restore-file', str(backup), '--apply', '--not-before', '2026-12-05T10:00:00Z'])
        m2, raw2 = self.snapshot()
        self.assertEqual(raw2, raw)
        self.assertEqual(m2['restored_from'], 'file')
        self.assertEqual(m2['data_at'], '2026-12-05T10:02:00Z', 'meta: czas danych kopii, nie czas przywrócenia')
        tool = load_tool('Build-CloudGiPackage')
        with mock.patch.object(tool, 'sleep'), self.assertRaises(ValueError):  # dane sprzed cutoffu ≠ wydanie po cutoffie
            tool.load_consistent(self.kv, datetime(2026, 12, 5, 10, 30, tzinfo=timezone.utc))
        self.assertEqual(tool.load_consistent(self.kv, datetime(2026, 12, 5, 10, 0, tzinfo=timezone.utc))[1], raw)
        self.assertEqual(self.cycle('xz-ab'), 0, 'cykl wraca do pracy na odtworzonej bazie')
        broken = Path(self.tmp.name) / 'zla.sqlite3'
        broken.write_bytes(b'SQLite format 3\x00' + b'\x00' * 4096)
        with self.assertRaises(Exception):
            dbstore.restore_file_plan(broken.read_bytes(), self.meta(), 'x')

    def test_restore_prev_cli_when_current_is_corrupt(self):
        self.cycle('xz-ab'); self.cycle('xz-ab')
        m = self.meta()
        (self.kvdir / m['store']['parts'][0]['key'].replace('/', '__')).write_bytes(b'uszkodzenie')
        with mock.patch('builtins.print'):
            dbstore.main(['restore-prev', '--apply', '--not-before', m['prev_store']['data_at']])
        meta, raw = self.snapshot()
        self.assertEqual(meta['sha256'], m['prev_store']['sha256'])
        self.assertEqual(meta['data_at'], m['prev_store']['data_at'])
        with mock.patch('builtins.print') as p:
            dbstore.main(['check'])
        self.assertIn('"consistent": true', p.call_args.args[0])
        self.assertIn('"legacy_rollback": "ok"', p.call_args.args[0], 'check mówi, czy powrót do gzip mieści się w limicie KV')

    def test_restore_apply_requires_paused_cycle(self):
        self.cycle('xz-ab'); self.cycle('xz-ab')
        before = self.meta()
        with mock.patch.dict(os.environ, {'GI_CYCLE_PAUSED': ''}), self.assertRaises(SystemExit):
            dbstore.main(['restore-prev', '--apply'])
        self.assertEqual(self.meta(), before, 'bez wstrzymanego cyklu nic nie zapisano')
        with mock.patch.dict(os.environ, {'GI_CYCLE_PAUSED': ''}), mock.patch('builtins.print') as p:
            dbstore.main(['restore-prev'])                           # samo sprawdzenie działa zawsze
        self.assertIn('"applied": false', p.call_args.args[0])
        with mock.patch.dict(os.environ, {'GI_DB_LAYOUT': ''}), self.fake_gi():
            self.assertEqual(cycle.main(), 0, 'pusta zmienna GI_DB_LAYOUT (brak zmiennej repozytorium) = domyślny układ')
        self.assertNotIn('store', self.meta())

    def test_regular_cycle_clears_restore_fields(self):
        self.cycle('xz-ab'); self.cycle('xz-ab'); self.cycle('xz-ab')
        m = self.meta()
        self.assertTrue(m['prev_store']['data_at'], 'prev_store niesie czas danych swojej generacji')
        with mock.patch('builtins.print'):
            dbstore.main(['restore-prev', '--apply', '--allow-older'])
        r = self.meta()
        self.assertEqual((r['restored_generation'], r['data_at']), (m['generation'] - 1, m['prev_store']['data_at']))
        self.assertEqual(self.cycle('xz-ab'), 0)
        n = self.meta()
        self.assertEqual(n['generation'], r['generation'] + 1)
        for k in ('restored_generation', 'restored_from', 'data_at'):
            self.assertNotIn(k, n, 'zwykła generacja nie udaje przywróconej')
        self.assertEqual(n['prev_store']['data_at'], r['data_at'], 'czas danych przywróconej generacji zachowany w prev_store')

    def test_legacy_rollback_refused_above_kv_limit(self):
        self.cycle('xz-ab'); self.cycle('xz-ab')
        before, files = self.meta(), sorted(p.name for p in self.kvdir.iterdir())
        with mock.patch.object(dbstore, 'KV_VALUE_LIMIT', 1000), mock.patch('builtins.print') as p:
            self.assertEqual(self.cycle('gzip-legacy'), 7)
        self.assertTrue(any('::error::' in str(c.args[0]) for c in p.call_args_list))
        after = self.meta()
        self.assertTrue(after.pop(dbstore.REFUSAL), 'jedyny zapis: notatka o odmowie (R50)')
        self.assertEqual(after, before, 'meta zostaje na xz-ab')
        self.assertEqual(sorted(p.name for p in self.kvdir.iterdir()), files, 'odmowa przed pierwszym zapisem')
        self.assertEqual(self.cycle('gzip-legacy'), 0, 'w limicie powrót działa')

    def test_apply_requires_github_confirmation(self):
        def gh(state, in_progress=0):
            def run(cmd, **kw):
                path = cmd[2]
                out = ({'total_count': in_progress if 'status=in_progress' in path else 0} if '/runs?' in path else {'state': state})
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(out), stderr='')
            return run
        self.assertFalse(REAL_WRITERS_STOPPED(run=gh('active'))[0])
        self.assertFalse(REAL_WRITERS_STOPPED(run=gh('disabled_manually', in_progress=1))[0])
        self.assertTrue(REAL_WRITERS_STOPPED(run=gh('disabled_manually'))[0])
        with self.assertRaises(SystemExit):
            REAL_WRITERS_STOPPED(run=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, stdout='', stderr='brak gh'))
        self.cycle('xz-ab'); self.cycle('xz-ab')
        before = self.meta()
        with mock.patch.object(dbstore, 'writers_stopped', return_value=(False, {'state': 'active'})), self.assertRaises(SystemExit):
            dbstore.main(['restore-prev', '--apply', '--allow-older'])  # GI_CYCLE_PAUSED=1 nie wystarcza
        self.assertEqual(self.meta(), before)

    def test_size_alarm_in_cloud(self):
        M = dbstore.MIB
        self.assertEqual(dbstore.size_alarm(14 * M, 14 * M), 'ok')
        self.assertEqual(dbstore.size_alarm(15 * M, 15 * M), 'warn')
        self.assertEqual(dbstore.size_alarm(20 * M, 20 * M), 'alarm')
        # xz-ab z prawdziwymi stałymi (3 × 20 MiB): pełna część 20 MiB przy 2 częściach to stan normalny, nie alarm
        self.assertEqual(dbstore.size_alarm(20 * M, 25 * M, 'xz-ab'), 'ok')
        self.assertEqual(dbstore.size_alarm(20 * M, 40 * M, 'xz-ab'), 'ok')
        self.assertEqual(dbstore.size_alarm(20 * M, 45 * M, 'xz-ab'), 'warn')
        self.assertEqual(dbstore.size_alarm(20 * M, 54 * M, 'xz-ab'), 'alarm')
        self.assertEqual(dbstore.size_alarm(5 * M, 5 * M, 'xz-ab'), 'ok')
        with mock.patch.multiple(dbstore, WARN_BYTES=1, ALARM_BYTES=10 ** 12):
            with mock.patch('builtins.print') as p:
                self.assertEqual(self.cycle(), 0)
            self.assertTrue(any('::warning::' in str(c.args[0]) for c in p.call_args_list))
        with mock.patch.multiple(dbstore, CAP_WARN=0, CAP_ALARM=0):
            with mock.patch('builtins.print') as p:
                self.assertEqual(self.cycle('xz-ab'), 6, 'alarm = kod 6 po udanym zapisie (gi.yml: przebieg udany, zgłoszenie STORAGE_SIZE)')
            self.assertTrue(any('::error::' in str(c.args[0]) for c in p.call_args_list))
        self.assertEqual(self.meta()['size_state'], 'alarm')
        self.assertEqual(self.meta()['generation'], 2)


class Readers(Base):
    def test_build_cloud_package_reader_both_layouts(self):
        tool = load_tool('Build-CloudGiPackage')
        cutoff = datetime(2000, 1, 1, tzinfo=timezone.utc)
        self.cycle()
        m, raw = tool.load_consistent(self.kv, cutoff)
        self.assertEqual(hashlib.sha256(raw).hexdigest(), m['sha256'])
        self.cycle('xz-ab')
        m, raw = tool.load_consistent(self.kv, cutoff)
        self.assertEqual(hashlib.sha256(raw).hexdigest(), m['sha256'])
        self.assertEqual(m['store']['encoding'], 'xz')
        with self.assertRaises(ValueError), mock.patch.object(tool, 'sleep'):
            tool.load_consistent(self.kv, datetime(2999, 1, 1, tzinfo=timezone.utc))

    def test_check_tool_imports_reader(self):
        tool = load_tool('Check-GiRunner24h')
        self.assertTrue(callable(tool.main))

    def test_check_tool_404_brief_reported_part_retried(self):
        """Brak briefu (404) = wpis ok: false 'HTTP 404', bez awarii narzędzia; chwilowy 404 części bazy = ponowienie odczytu."""
        from urllib.error import HTTPError
        self.cycle('xz-ab'); self.cycle('xz-ab')
        tool = load_tool('Check-GiRunner24h')
        part = self.meta()['store']['parts'][0]['key']
        calls = []

        def request(url, token=None):
            key = url.split('/v/', 1)[1]
            calls.append(key)
            data = self.kv.get(key)
            if data is None or (key == part and calls.count(part) == 1):
                raise HTTPError(url, 404, 'Not Found', {}, None)
            return data
        tmp = Path(self.tmp.name)
        (tmp / 'actions.json').write_text('{"runs": []}', encoding='utf-8')
        out = tmp / 'doba.json'
        argv = ['Check-GiRunner24h', '2026-12-03T00:00:00Z', '2026-12-04T00:00:00Z',
                '--actions-json', str(tmp / 'actions.json'), '--out', str(out)]
        fast = functools.partial(dbstore.load_consistent, sleep=lambda s: None)
        with mock.patch.object(tool, 'request', request), mock.patch.object(dbstore, 'load_consistent', fast), \
                mock.patch.object(tool, 'database_report', return_value={'integrity_ok': True, 'all_active_sources_ok': True}), \
                mock.patch.object(sys, 'argv', argv), mock.patch.dict(os.environ, {'GI_STORE_TOKEN': 'test'}), \
                mock.patch('builtins.print'):
            tool.main()
        report = json.loads(out.read_text(encoding='utf-8'))
        self.assertTrue(report['kv']['ok'])
        self.assertEqual(report['kv']['layout'], 'xz-ab')
        self.assertEqual(calls.count(part), 2, 'chwilowy 404 części → ponowienie')
        self.assertEqual(report['evening_briefs'], {'2026-12-03': {'ok': False, 'reason': 'HTTP 404'}})
        self.assertNotIn('private_check_error', report)


if __name__ == '__main__':
    unittest.main()
