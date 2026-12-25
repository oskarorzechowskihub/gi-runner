"""Audyt V51 (20 XII 2026), GI-001…GI-011: walidacja manifestu bazy GI w KV, pusty start i przywracanie (runner.dbstore).
Izolowane: KV = katalog tymczasowy, bazy syntetyczne; bez sieci i produkcji. Każdy test opisuje identyfikator pozycji.
python -m unittest tests.test_claude_v51_dbstore_20261220 -v"""
import gzip, hashlib, json, os, sqlite3, sys, unittest, zlib
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))
from runner import cycle, dbstore  # noqa: E402
from runner.kv import KV  # noqa: E402
from gi_sources.store import SourceStore  # noqa: E402
from test_dbstore import Base, load_tool  # noqa: E402


def sha(data):
    return hashlib.sha256(data).hexdigest()


class Recorder:
    """get() nad katalogiem KV z listą odczytanych kluczy i opcjonalnymi podmianami wartości."""
    def __init__(self, kv, override=None):
        self.kv, self.override, self.keys = kv, dict(override or {}), []

    def __call__(self, key):
        self.keys.append(key)
        if key in self.override:
            value = self.override[key]
            return value(self) if callable(value) else value
        return self.kv.get(key)


def no_sleep(_s):
    return None


class Manifest(Base):
    """GI-001…GI-005: każda wada manifestu = Inconsistent przed zwróceniem bajtów; cykl nic nie zapisuje (kod 3)."""

    def files(self):
        return {p.name: p.read_bytes() for p in self.kvdir.iterdir()}

    def assert_refused(self, meta, label):
        get = Recorder(self.kv, {'gi/meta.json': json.dumps(meta).encode()})
        with self.assertRaises(dbstore.Inconsistent, msg=label):
            dbstore.load_consistent(get, tries=2, wait=0, sleep=no_sleep)
        return get

    def assert_cycle_holds(self, meta, label):
        self.kv.put('gi/meta.json', json.dumps(meta).encode())
        before = self.files()
        if cycle.DB.exists():
            cycle.DB.unlink()
        self.assertEqual(self.cycle('xz-ab'), 3, label)
        self.assertEqual(self.files(), before, f'{label}: nic nie zapisano')
        self.assertFalse(cycle.DB.exists(), f'{label}: niezweryfikowane bajty nie trafiają do pliku bazy')

    def test_gi001_sha256_required_and_exact(self):
        for layout in ('gzip-legacy', 'xz-ab'):
            self.cycle(layout); self.cycle(layout)
            good = self.meta()
            meta, raw = self.snapshot()                       # poprawny odczyt i round-trip
            self.assertEqual((sha(raw), len(raw)), (good['sha256'], good['bytes']))
            no_sha = {k: v for k, v in good.items() if k != 'sha256'}
            for label, bad in (('brak sha256', no_sha), ('pusty', {**good, 'sha256': ''}),
                               ('63 znaki', {**good, 'sha256': good['sha256'][:63]}),
                               ('65 znaków', {**good, 'sha256': good['sha256'] + '0'}),
                               ('z końcem wiersza', {**good, 'sha256': good['sha256'] + '\n'}),
                               ('znak spoza hex', {**good, 'sha256': 'g' + good['sha256'][1:]}),
                               ('wielkie litery', {**good, 'sha256': good['sha256'].upper()}),
                               ('poprawny, ale niezgodny', {**good, 'sha256': '0' * 64}),
                               ('liczba', {**good, 'sha256': 1})):
                get = self.assert_refused(bad, f'{layout}: {label}')
                if label != 'poprawny, ale niezgodny':        # zły zapis sumy: odmowa, zanim pobrano cokolwiek z bazy
                    self.assertEqual(set(get.keys), {'gi/meta.json'}, f'{layout}: {label}')
            self.assert_cycle_holds(no_sha, f'{layout}: cykl przy meta bez sha256')
            self.kv.put('gi/meta.json', json.dumps(good).encode())

    def test_gi002_bytes_explicit_positive_int_equal_to_raw(self):
        self.cycle('xz-ab'); self.cycle('xz-ab')
        good = self.meta()
        n = good['bytes']
        no_bytes = {k: v for k, v in good.items() if k != 'bytes'}
        for label, value in (('zero', 0), ('ujemna', -n), ('True', True), ('tekst', str(n)), ('ułamek', float(n)),
                             ('+1', n + 1), ('-1', n - 1), ('null', None)):
            self.assert_refused({**good, 'bytes': value}, label)
        self.assert_refused(no_bytes, 'brak bytes')
        self.assert_cycle_holds({**good, 'bytes': n + 1}, 'cykl przy rozmiarze +1')
        self.kv.put('gi/meta.json', json.dumps(good).encode())
        self.assertEqual(len(self.snapshot()[1]), n)

    def test_gi003_store_shape_no_silent_legacy(self):
        self.cycle('gzip-legacy'); self.cycle('gzip-legacy')
        legacy = self.meta()
        self.assertNotIn('store', legacy)
        self.assertEqual(dbstore.layout(legacy), 'gzip-legacy')
        self.assertEqual(self.snapshot()[0], legacy, 'prawdziwy legacy (brak pola store) działa jak dotąd')
        store = {'format': 'gi-db/2', 'encoding': 'xz', 'slot': 'A', 'stored_bytes': 1,
                 'parts': [{'key': 'gi/db/A/0.xz', 'bytes': 1, 'sha256': '0' * 64}]}
        for label, value in (('null', None), ('lista', []), ('tekst', 'xz'), ('pusty obiekt', {}),
                             ('nieznana wersja', {**store, 'format': 'gi-db/3'}), ('kodowanie', {**store, 'encoding': 'zstd'}),
                             ('slot C', {**store, 'slot': 'C'}), ('bez części', {k: v for k, v in store.items() if k != 'parts'})):
            with self.assertRaises(dbstore.Inconsistent, msg=label):
                dbstore.layout({**legacy, 'store': value})
            get = self.assert_refused({**legacy, 'store': value}, label)
            self.assertNotIn('gi/db.sqlite3.gz', get.keys, f'{label}: bez cichego powrotu do odczytu legacy')
        self.assert_cycle_holds({**legacy, 'store': None}, 'cykl przy store=null')

    def test_gi004_parts_order_slot_and_count(self):
        real_stage = dbstore.stage_xz
        small = mock.patch.object(cycle.dbstore, 'stage_xz',
                                  lambda raw, meta, **kw: real_stage(raw, meta, **{**kw, 'part_bytes': 16 * 1024, 'max_parts': 64}))
        with small:
            self.cycle('xz-ab', payload=8000); self.cycle('xz-ab', payload=8000)
        good = self.meta()
        parts = good['store']['parts']
        self.assertGreaterEqual(len(parts), 3)
        self.assertEqual(len(self.snapshot()[1]), good['bytes'], 'poprawny obraz wieloczęściowy')
        other = good['prev_store']['parts'][0]                 # poprawnie zahashowane bajty z drugiego slotu
        cases = {
            'zamieniona kolejność': [parts[1], parts[0], *parts[2:]],
            'zduplikowana część': [parts[0], parts[0], *parts[1:]],
            'usunięta środkowa': [parts[0], *parts[2:]],
            'część z innego slotu': [other, *parts[1:]],
            'klucz spoza magazynu': [{**parts[0], 'key': 'gi/brief/2026-12-20.json'}, *parts[1:]],
            'zły typ części': ['gi/db/B/0.xz', *parts[1:]],
        }
        for label, value in cases.items():
            store = {**good['store'], 'parts': value,
                     'stored_bytes': sum(p['bytes'] for p in value if isinstance(p, dict))}
            get = self.assert_refused({**good, 'store': store}, label)
            self.assertFalse([k for k in get.keys if k.startswith('gi/db/') or k.startswith('gi/brief/')],
                             f'{label}: odmowa przed pobraniem danych')
        dropped_last = {**good['store'], 'parts': parts[:-1], 'stored_bytes': sum(p['bytes'] for p in parts[:-1])}
        self.assert_refused({**good, 'store': dropped_last}, 'zadeklarowana zła liczba części (bez ostatniej)')

    def test_gi005_stored_bytes_equals_sum_of_parts(self):
        self.cycle('xz-ab'); self.cycle('xz-ab')
        good = self.meta()
        total = sum(p['bytes'] for p in good['store']['parts'])
        self.assertEqual(good['store']['stored_bytes'], total)
        for label, value in (('1', 1), ('0', 0), ('tekst', str(total)), ('True', True), ('ujemna', -total), ('+1', total + 1)):
            self.assert_refused({**good, 'store': {**good['store'], 'stored_bytes': value}}, label)
        with mock.patch('builtins.print') as p:
            dbstore.main(['check'])
        self.assertEqual(json.loads(p.call_args.args[0])['stored_bytes'], total, 'telemetria = sprawdzona suma części')


class MetaJsonAndBootstrap(Base):
    """GI-006, GI-007, GI-008."""

    def test_gi006_broken_meta_json_is_inconsistent_with_bounded_retry(self):
        self.cycle('xz-ab'); self.cycle('xz-ab')
        good = self.kv.get('gi/meta.json')
        reads = {'n': 0}

        def flaky(rec):
            reads['n'] += 1
            return good[:len(good) // 2] if reads['n'] == 1 else good
        meta, raw = dbstore.load_consistent(Recorder(self.kv, {'gi/meta.json': flaky}), tries=3, wait=0, sleep=no_sleep)
        self.assertEqual(meta, json.loads(good), 'urwany JSON, potem poprawny: odzysk')
        slept = []
        for label, blob in (('urwany', good[:-3]), ('lista', b'[1, 2]'), ('liczba', b'7'), ('nie UTF-8', b'\xff\xfe{'),
                            ('bez generacji', b'{"sha256": "x"}'), ('generacja tekstem', b'{"generation": "5"}'),
                            ('generacja bool', b'{"generation": true}')):
            slept.clear()
            with self.assertRaises(dbstore.Inconsistent, msg=label):
                dbstore.load_consistent(Recorder(self.kv, {'gi/meta.json': blob}), tries=3, wait=2, sleep=slept.append)
            self.assertEqual(slept, [2, 2], f'{label}: ograniczona liczba prób z odstępem')
        tool = load_tool('Build-CloudGiPackage')       # ten sam odczyt w narzędziu pakietu: ponowienie, potem kontrolowany błąd
        cutoff = datetime(2000, 1, 1, tzinfo=timezone.utc)
        calls = {'n': 0}

        class Flaky:
            def get(inner, key):
                if key == 'gi/meta.json':
                    calls['n'] += 1
                    return good[:-3] if calls['n'] == 1 else good
                return self.kv.get(key)
        with mock.patch.object(tool, 'sleep'):
            self.assertEqual(tool.load_consistent(Flaky(), cutoff)[0], json.loads(good))
            with self.assertRaisesRegex(ValueError, 'nieczytelne'):
                tool.load_consistent(type('Broken', (), {'get': lambda inner, key: b'[1]' if key == 'gi/meta.json'
                                                         else self.kv.get(key)})(), cutoff)
        for blob in (b'[1, 2]', good[:-3]):
            self.kv.put('gi/meta.json', blob)
            files = {p.name: p.read_bytes() for p in self.kvdir.iterdir()}
            self.assertEqual(self.cycle('xz-ab'), 3, 'zły korzeń / urwana meta: HOLD, nie bootstrap')
            self.assertEqual({p.name: p.read_bytes() for p in self.kvdir.iterdir()}, files, 'brak zapisu')

    def test_gi007_missing_meta_is_not_an_empty_store(self):
        self.cycle('xz-ab'); self.cycle('xz-ab')
        good = self.kv.get('gi/meta.json')
        reads = {'n': 0}

        def transient(rec):
            reads['n'] += 1
            return None if reads['n'] == 1 else good
        meta, raw = dbstore.load_consistent(Recorder(self.kv, {'gi/meta.json': transient}), tries=3, wait=0, sleep=no_sleep)
        self.assertEqual(meta['generation'], json.loads(good)['generation'], 'chwilowy brak meta: istniejący stan wczytany')
        for flag in (False, True):   # trwały brak meta przy śladach historii: HOLD także z jawnym bootstrap
            with self.assertRaises(dbstore.Inconsistent):
                dbstore.load_consistent(Recorder(self.kv, {'gi/meta.json': None}), tries=2, wait=0, sleep=no_sleep,
                                        bootstrap=flag)
        (self.kvdir / 'gi__meta.json').unlink()
        files = {p.name: p.read_bytes() for p in self.kvdir.iterdir()}
        self.assertEqual(self.cycle('xz-ab'), 3, 'cykl: brak meta przy istniejących częściach = HOLD')
        self.assertEqual({p.name: p.read_bytes() for p in self.kvdir.iterdir()}, files, 'bez żadnego PUT')
        with mock.patch.dict(os.environ, {'GI_BOOTSTRAP': '1'}):
            self.assertEqual(self.cycle('xz-ab'), 3, 'jawny bootstrap nie nadpisuje istniejącej historii')

    def test_gi007_bootstrap_only_when_explicit_and_empty(self):
        empty = Path(self.tmp.name) / 'pusty'
        with mock.patch.dict(os.environ, {'KV_MOCK_DIR': str(empty), 'GI_BOOTSTRAP': ''}):
            self.assertEqual(self.cycle('xz-ab'), 3, 'pusty magazyn bez jawnej zgody: HOLD')
            self.assertFalse(empty.exists() and any(empty.iterdir()))
        with mock.patch.dict(os.environ, {'KV_MOCK_DIR': str(empty), 'GI_BOOTSTRAP': '1'}):
            self.assertEqual(self.cycle('xz-ab'), 0, 'jawny izolowany bootstrap na pustym magazynie')
        self.assertEqual(json.loads((empty / 'gi__meta.json').read_bytes())['generation'], 1)

    def test_gi008_gzip_errors_normalized(self):
        self.cycle('gzip-legacy'); self.cycle('gzip-legacy')
        good_meta = self.meta()
        blob = self.kv.get('gi/db.sqlite3.gz')
        raw = gzip.decompress(blob)
        body = bytearray(blob)
        body[30] ^= 0xFF                                         # uszkodzony deflate
        crc = bytearray(blob); crc[-8] ^= 0xFF                   # zły CRC32
        length = bytearray(blob); length[-1] ^= 0xFF             # zła długość w trailerze
        cases = {'deflate': bytes(body), 'ucięty nagłówek': blob[:6], 'CRC': bytes(crc), 'trailer': bytes(length),
                 'bez trailera': blob[:-8], 'nie gzip': b'xyz' * 10}
        for label, value in cases.items():
            get = Recorder(self.kv, {'gi/db.sqlite3.gz': value})
            with self.assertRaises(dbstore.Inconsistent, msg=label):
                dbstore.read_db(get, good_meta)
        # Surowy wyjątek biblioteki — dlatego normalizacja. Który z nich, zależy od treści strumienia (UUID i czasy w bazie):
        # odwrócony bajt daje niepoprawny kod deflate (zlib.error) albo poprawny strumień o złej sumie CRC (BadGzipFile).
        # Dotąd tylko zlib.error był przyjmowany, a brak wyjątku przechodził po cichu.
        with self.assertRaises((zlib.error, gzip.BadGzipFile, EOFError), msg='surowy błąd gzip'):
            gzip.decompress(bytes(body))
        self.assertEqual(dbstore.read_db(self.kv.get, good_meta), raw, 'poprawny gzip')
        trunc = self.kv.get(self.meta()['store']['parts'][0]['key']) if self.meta().get('store') else None
        self.assertIsNone(trunc)


def gi_db(path, nature='REAL_PUBLIC_SOURCES', finished='2026-12-05T10:00:00Z'):
    SourceStore(path, data_nature=nature).close()
    con = sqlite3.connect(path)
    con.execute("INSERT INTO runs (run_id, source_id, trigger, correlation_id, started_at, finished_at, status, app_version, "
                "parser_version) VALUES ('r1', 's', 't', 'c', ?, ?, 'OK', 'a', 'p')", (finished, finished))
    con.execute("INSERT INTO series VALUES ('s1','s','k','n',NULL,'u','M','PL','NSA','LEVEL','NOMINAL','https://x','r','{}','p',"
                "'2026-12-01T00:00:00Z','2026-12-01T00:00:00Z')")
    con.commit(); con.close()
    return Path(path).read_bytes()


class Restore(Base):
    """GI-009, GI-010, GI-011."""

    def restore_file(self, raw, *extra, name='kopia.sqlite3'):
        path = Path(self.tmp.name) / name
        path.write_bytes(raw)
        with mock.patch('builtins.print') as p:
            dbstore.main(['restore-file', str(path), *extra])
        return json.loads(p.call_args.args[0])

    def test_gi009_restore_file_requires_gi_schema(self):
        self.cycle('xz-ab'); self.cycle('xz-ab')
        before = self.meta()
        t = Path(self.tmp.name)
        foreign = t / 'obca.sqlite3'
        con = sqlite3.connect(foreign); con.execute('CREATE TABLE notes(x)'); con.execute("INSERT INTO notes VALUES ('a')")
        con.commit(); con.close()
        good = gi_db(t / 'gi.sqlite3')
        missing = t / 'brak.sqlite3'; missing.write_bytes(good)
        con = sqlite3.connect(missing); con.execute('DROP TABLE voting_votes'); con.commit(); con.close()
        newer = t / 'wersja.sqlite3'; newer.write_bytes(good)
        con = sqlite3.connect(newer); con.execute('PRAGMA user_version=2'); con.commit(); con.close()
        column = t / 'kolumna.sqlite3'; column.write_bytes(good)
        con = sqlite3.connect(column); con.execute('ALTER TABLE runs DROP COLUMN notes_json'); con.commit(); con.close()
        fk = t / 'fk.sqlite3'; fk.write_bytes(good)
        con = sqlite3.connect(fk)
        con.execute("INSERT INTO observations VALUES ('brak-serii','2026-11',1,'2026-11-01','2026-11-30',1.0,'1',NULL,NULL,NULL,"
                    "'h','2026-12-01T00:00:00Z','r',1)")                      # foreign_keys domyślnie wyłączone
        con.commit(); con.close()
        fixture = gi_db(t / 'fixture.sqlite3', nature='TEST_FIXTURE')
        for label, raw in (('obca SQLite', foreign.read_bytes()), ('bez tabeli', missing.read_bytes()),
                           ('niewspierana wersja', newer.read_bytes()), ('bez kolumny', column.read_bytes()),
                           ('naruszenie FK', fk.read_bytes()), ('dane testowe', fixture)):
            with self.assertRaises(dbstore.Inconsistent, msg=label):
                self.restore_file(raw)
        self.assertEqual(self.meta(), before, 'żadna wadliwa kopia nic nie zmieniła')
        plan = self.restore_file(good)                                   # dry-run zgodnej bazy GI
        self.assertFalse(plan['applied'])
        self.assertEqual(plan['schema']['tables']['runs'], 1)
        self.assertEqual(plan['schema']['tables']['series'], 1)
        self.restore_file(good, '--apply', '--not-before', '2026-12-05T10:00:00Z')
        meta, raw = self.snapshot()
        self.assertEqual((raw, meta['sha256'], meta['bytes']), (good, sha(good), len(good)), 'izolowane odtworzenie: te same bajty')

    def test_gi010_restore_prev_uses_its_own_cursors_and_brief_floor(self):
        self.cycle('xz-ab')
        m1 = {**self.meta(), 'last_retention_date': '2026-12-04', 'last_brief_date': '2026-12-04',
              'last_brief_until': '2026-12-05T09:00:00Z'}
        self.kv.put('gi/meta.json', json.dumps(m1).encode())
        self.cycle('xz-ab')
        data_1 = self.meta()['prev_store']['data_at']              # czas danych generacji 1 (zwykła generacja: chwila zapisu)
        stamp = lambda seconds: dbstore._when(data_1).timestamp() + seconds   # noqa: E731
        iso = lambda seconds: __import__('time').strftime('%Y-%m-%dT%H:%M:%SZ', __import__('time').gmtime(stamp(seconds)))  # noqa: E731
        m2 = {**self.meta(), 'last_retention_date': '2026-12-05', 'last_brief_date': '2026-12-05',
              'last_brief_until': iso(30)}                         # dziennik opublikowany po danych generacji 1
        self.kv.put('gi/meta.json', json.dumps(m2).encode())
        self.assertEqual(m2['prev_store']['cursors']['last_retention_date'], '2026-12-04', 'prev_store niesie kursory generacji')
        with mock.patch('builtins.print'), self.assertRaises(SystemExit):   # dane gen. 1 starsze niż koniec okna dziennika
            dbstore.main(['restore-prev', '--apply', '--not-before', '2026-12-05T09:00:00Z'])
        self.assertEqual(self.meta(), m2, 'próg ciągłości z kursora dziennika: nic nie zapisano')
        with mock.patch('builtins.print') as p:
            dbstore.main(['restore-prev'])
        report = json.loads(p.call_args.args[0])
        self.assertEqual((report['continuity_floor'], report['older_than_not_before']), (iso(30), True))
        m2b = {**m2, 'last_brief_until': iso(-30)}
        self.kv.put('gi/meta.json', json.dumps(m2b).encode())
        with mock.patch('builtins.print'):
            dbstore.main(['restore-prev', '--apply', '--not-before', '2026-12-05T09:00:00Z'])
        r = self.meta()
        self.assertEqual(r['last_retention_date'], '2026-12-04', 'kursor retencji generacji danych, nie przyszłej')
        self.assertEqual((r['last_brief_date'], r['last_brief_until']), ('2026-12-05', iso(-30)),
                         'kursor dziennika zostaje: następne okno zaczyna się tam, gdzie skończyło się opublikowane')
        self.assertGreaterEqual(r['data_at'], r['last_brief_until'], 'dane przywrócone pokrywają całe opublikowane okno')
        self.assertEqual(r['prev_store']['cursors']['last_retention_date'], '2026-12-05', 'przywrócenie da się cofnąć z kursorami')

    def test_gi010_interrupted_restore_file_keeps_current_readable(self):
        self.cycle('xz-ab'); self.cycle('xz-ab')
        before = self.meta()
        good = gi_db(Path(self.tmp.name) / 'gi.sqlite3', finished='2026-12-05T11:00:00Z')
        real_put = KV.put
        for boundary in ('gi/db/', 'gi/meta.json'):
            def crash(kv, key, data, if_generation=None, boundary=boundary):
                if key.startswith(boundary):
                    raise RuntimeError('przerwane przywracanie')
                return real_put(kv, key, data, if_generation)
            with mock.patch.object(KV, 'put', crash), self.assertRaises(RuntimeError):
                self.restore_file(good, '--apply', '--not-before', '2026-12-05T10:00:00Z')
            meta, raw = self.snapshot()
            self.assertEqual(meta, before, f'przerwanie na {boundary}: bieżąca generacja nienaruszona i czytelna')
        self.restore_file(good, '--apply', '--not-before', '2026-12-05T10:00:00Z')
        self.assertEqual(self.snapshot()[1], good, 'ponowione przywrócenie kończy się sukcesem')

    def test_gi011_restore_recomputes_metrics(self):
        self.cycle('xz-ab'); self.cycle('xz-ab', payload=8000); self.cycle('xz-ab', payload=8000)
        m = self.meta()
        with mock.patch('builtins.print'):
            dbstore.main(['restore-prev', '--apply', '--allow-older'])
        r = self.meta()
        meta, raw = self.snapshot()
        self.assertNotEqual(r['summary'], m['summary'], 'bez odziedziczonego podsumowania wycofanej generacji')
        self.assertEqual(r['restored_replaced_summary'], m['summary'], 'metryki poprzedniego stanu tylko jako historia')
        self.assertEqual(r['summary']['db_bytes'], len(raw))
        self.assertEqual(r['summary']['stored_bytes'], sum(p['bytes'] for p in r['store']['parts']))
        con_path = Path(self.tmp.name) / 'kontrola.sqlite3'
        con_path.write_bytes(raw)
        con = sqlite3.connect(con_path)
        self.assertEqual(r['summary']['tables']['runs'], con.execute('SELECT COUNT(*) FROM runs').fetchone()[0])
        con.close()
        self.assertEqual(r['size_state'], dbstore.size_alarm(0, r['store']['stored_bytes'], 'xz-ab'))
        self.assertEqual((r['summary']['restored_at'], r['summary']['data_at']), (r['at'], m['prev_store']['data_at']),
                         'czas odzyskania i czas danych osobno')
        self.assertEqual(self.cycle('xz-ab'), 0)
        self.assertNotIn('restored_replaced_summary', self.meta(), 'zwykły cykl ma własne metryki')

    def test_gi011_restore_file_recomputes_metrics(self):
        self.cycle('xz-ab'); self.cycle('xz-ab', payload=8000)
        m = self.meta()
        good = gi_db(Path(self.tmp.name) / 'gi.sqlite3')
        self.restore_file(good, '--apply', '--not-before', '2026-12-05T10:00:00Z')
        r = self.meta()
        self.assertEqual(r['restored_replaced_summary'], m['summary'], 'metryki poprzedniego stanu tylko jako historia')
        self.assertEqual({k: v for k, v in r['summary'].items() if k != 'tables'},
                         {'restore': 'restore-file', 'restored_at': r['at'], 'data_at': '2026-12-05T10:00:00Z', 'db_bytes': len(good),
                          'stored_bytes': sum(p['bytes'] for p in r['store']['parts']), 'parts': len(r['store']['parts']),
                          'extra_tables': ['link_periods']}, 'liczby odtworzonej kopii, nie zastąpionej generacji')   # GI-I38
        self.assertEqual((r['summary']['tables']['runs'], r['summary']['tables']['series']), (1, 1))
        self.assertEqual(r['size_state'], dbstore.size_alarm(0, r['store']['stored_bytes'], 'xz-ab'))


if __name__ == '__main__':
    unittest.main()
