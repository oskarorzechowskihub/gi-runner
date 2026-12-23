"""V51 GI-012…GI-019: ścieżka zapisu cyklu (pakiet dnia po kontrolach i wskazany przez meta, ślad faktycznych zapisów,
dwóch zapisujących i slot prev, pełny checkpoint WAL, foreign_key_check i schemat obrazu, budżet czasu `run --due`).
Atrapa KV w katalogu tymczasowym (KV_MOCK_DIR), bez sieci i produkcji.
python -m unittest tests.test_claude_v51_cykl_20261220 -v"""
import contextlib, hashlib, importlib.util, io, json, os, sqlite3, subprocess, sys, unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from runner import cycle, dbstore, retention  # noqa: E402
from runner.kv import KV, Conflict  # noqa: E402
from gi_sources.store import SourceStore  # noqa: E402
from test_dbstore import Base, cli_run_output  # noqa: E402


def load_tool(name):
    spec = importlib.util.spec_from_file_location(name.replace('-', '_'), ROOT / 'tools' / f'{name}.py')
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


CHECK24 = load_tool('Check-GiRunner24h')


def run_main():
    """cycle.main() z przechwyconym wyjściem: (kod, ostatni wiersz JSON, całe wyjście)."""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        try:
            code = cycle.main()
        except SystemExit as e:          # runner.kv: błąd zapisu = SystemExit
            code = ('SystemExit', str(e))
    lines = [x for x in buf.getvalue().splitlines() if x.startswith('{')]
    return code, (json.loads(lines[-1]) if lines else {}), buf.getvalue()


class CycleBase(Base):
    def setUp(self):
        super().setUp()
        clock, now = cycle.brief_clock, datetime.now(timezone.utc)
        frozen = mock.patch.object(cycle, 'brief_clock', lambda moment=None: clock(moment or now))   # północ może wypaść w trakcie testu
        frozen.start()
        self.addCleanup(frozen.stop)
        self.today = cycle.brief_clock(now.replace(hour=21))[0]
        self.brief_n = 0

    def brief_env(self, **extra):
        return {'GI_DB_LAYOUT': 'xz-ab', 'GI_BRIEF': '1', 'GI_BRIEF_AFTER_UTC': '00:00',
                'GI_BRIEF_SINCE': '2026-12-01T19:45:00Z', **extra}

    def gi_fake(self, on_run=None, brief=True):
        """`run` dopisuje wiersze do bazy o prawdziwym schemacie gi_sources; `brief` buduje parę JSON/MD jak gi_sources."""
        calls = []
        out = Path(self.tmp.name) / 'brief-out'

        def fake(*args, timeout=0):
            calls.append((args[0], timeout))
            if args[0] == 'run':
                if not cycle.DB.exists():
                    SourceStore(cycle.DB).close()
                con = sqlite3.connect(cycle.DB)
                con.execute('CREATE TABLE IF NOT EXISTS t (i INTEGER PRIMARY KEY, txt TEXT)')
                con.execute('INSERT INTO t (txt) VALUES (?)', ('jednostka',))
                con.commit(); con.close()
                if on_run:
                    on_run()
                return subprocess.CompletedProcess(args, 0, stdout=cli_run_output(1), stderr='')
            self.brief_n += 1
            since = args[args.index('--since') + 1]
            evening = datetime.fromisoformat(f'{cycle.brief_clock()[0]}T20:50:{self.brief_n:02d}').replace(tzinfo=cycle.WARSAW)
            until = evening.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
            out.mkdir(exist_ok=True)
            body = {'contract': 'gi-editorial-brief/1', 'publishes_nothing': True, 'counts': {'n': self.brief_n},
                    'sources': [{'source_id': 'test-source'}], 'window': {'since': since, 'until': until}, 'generated_at': until}
            (out / 'b.json').write_text(json.dumps(body), encoding='utf-8')
            (out / 'b.md').write_text(f'# Pakiet {self.brief_n}\n', encoding='utf-8')
            return subprocess.CompletedProcess(args, 0, stdout=json.dumps({'json': str(out / 'b.json'), 'markdown': str(out / 'b.md'),
                                                                            'counts': body['counts']}), stderr='')
        return calls, mock.patch.object(cycle, 'gi', side_effect=fake)

    def kv_files(self):
        return {p.name.replace('__', '/'): p.read_bytes() for p in self.kvdir.iterdir()} if self.kvdir.exists() else {}

    def brief_keys(self):
        return sorted(k for k in self.kv_files() if k.startswith('gi/brief/'))

    def first_brief(self):
        """Generacja 1 z pakietem dnia (aktywny pakiet, który odrzucony cykl nie może podmienić)."""
        calls, patch = self.gi_fake()
        with mock.patch.dict(os.environ, self.brief_env()), patch:
            code, out, _ = run_main()
        self.assertEqual(code, 0, out)
        return self.meta()

    def next_day(self, meta):
        """Ta sama generacja, ale pakiet jutrzejszej daty należny: last_brief_date przesunięta wstecz w meta."""
        m = {**meta, 'last_brief_date': '2000-01-01'}
        self.kv.put('gi/meta.json', json.dumps(m).encode())
        return m


class BriefAfterChecks(CycleBase):
    """GI-012: pakiet do KV dopiero po kontrolach bazy, wskazany przez meta tej samej generacji."""

    def test_success_meta_json_md_point_at_the_same_generation_and_cutoff(self):
        m = self.first_brief()
        ref = m['brief_refs'][self.today]
        files = self.kv_files()
        self.assertEqual(ref['generation'], m['generation'])
        self.assertEqual(ref['until'], m['last_brief_until'])
        self.assertEqual(json.loads(files[ref['json']['key']])['window']['until'], m['last_brief_until'])
        for kind in ('json', 'md'):
            data = files[ref[kind]['key']]
            self.assertEqual((hashlib.sha256(data).hexdigest(), len(data)), (ref[kind]['sha256'], ref[kind]['bytes']))
        self.assertEqual(m['summary']['brief'], {'n': 1})

    def test_integrity_failure_after_brief_build_publishes_nothing(self):
        m = self.first_brief()
        before = {k: v for k, v in self.kv_files().items() if k.startswith('gi/brief/')}
        self.next_day(m)

        def corrupt():          # strony indeksu bez wpisu w schemacie: integrity_check „Page N is never used”
            con = sqlite3.connect(cycle.DB)
            con.execute('CREATE TABLE IF NOT EXISTS z (a TEXT)')
            con.executemany('INSERT INTO z VALUES (?)', [('x' * 200,)] * 200)
            con.execute('CREATE INDEX IF NOT EXISTS zi ON z(a)')
            con.commit()
            con.execute('PRAGMA writable_schema=ON')
            con.execute("DELETE FROM sqlite_master WHERE name='zi'")
            con.commit(); con.close()
        calls, patch = self.gi_fake(on_run=corrupt)
        with mock.patch.dict(os.environ, self.brief_env()), patch:
            code, out, _ = run_main()
        self.assertEqual(code, 5)
        self.assertIn('integrity_check', out['error'])
        self.assertIn('brief', [c for c, _ in calls], 'pakiet zbudowany lokalnie przed kontrolą')
        self.assertEqual({k: v for k, v in self.kv_files().items() if k.startswith('gi/brief/')}, before)
        self.assertEqual((self.meta()['generation'], self.meta()['brief_refs']), (m['generation'], m['brief_refs']))
        self.assertEqual(out['kv_written'], 0)

    def test_current_conflict_after_brief_build_publishes_nothing(self):
        m = self.first_brief()
        before = self.brief_keys()
        self.next_day(m)

        def other_writer():     # inny zapisujący zatwierdził generację w trakcie tego cyklu
            cur = json.loads(self.kv.get('gi/meta.json'))
            self.kv.put('gi/meta.json', json.dumps({**cur, 'generation': cur['generation'] + 1}).encode())
        calls, patch = self.gi_fake(on_run=other_writer)
        with mock.patch.dict(os.environ, self.brief_env()), patch:
            code, out, _ = run_main()
        self.assertEqual(code, 4)
        self.assertEqual(self.brief_keys(), before)
        self.assertIn('nic nie zapisano', out['error'])
        self.assertEqual(self.meta()['brief_refs'], m['brief_refs'])


class BriefPairPublication(CycleBase):
    """GI-013: para JSON/MD potwierdzona odczytem zwrotnym; meta wskazuje tylko kompletną parę."""

    def failing_put(self, key_part):
        real = KV.put

        def put(kv, key, data, if_generation=None):
            if key_part in key:
                raise SystemExit(f'zapis {key}: HTTP 500')
            return real(kv, key, data, if_generation=if_generation)
        return mock.patch.object(KV, 'put', put)

    def test_second_file_put_failure_keeps_the_old_pair_active(self):
        m = self.first_brief()
        old_files = self.kv_files()
        self.next_day(m)
        calls, patch = self.gi_fake()
        with mock.patch.dict(os.environ, self.brief_env()), patch, self.failing_put('.md'):
            code, out, text = run_main()
        self.assertEqual(code[0], 'SystemExit')
        self.assertIn('kv_written_keys', text)                       # ślad zapisów przed wyjściem (GI-014)
        meta = self.meta()
        self.assertEqual((meta['generation'], meta['brief_refs']), (m['generation'], m['brief_refs']))
        ref = meta['brief_refs'][self.today]
        self.assertEqual(hashlib.sha256(old_files[ref['md']['key']]).hexdigest(), ref['md']['sha256'])

    def test_readback_mismatch_commits_the_db_but_not_the_brief(self):
        m = self.first_brief()
        self.next_day(m)
        real_get = KV.get

        def get(kv, key):
            data = real_get(kv, key)
            return data + b' ' if key.endswith('.json') and key.startswith('gi/brief/') else data
        calls, patch = self.gi_fake()
        with mock.patch.dict(os.environ, self.brief_env()), patch, mock.patch.object(KV, 'get', get), \
                mock.patch.object(cycle, 'BRIEF_READBACK_WAIT', 0):
            code, out, _ = run_main()
        self.assertEqual(code, 0)
        meta = self.meta()
        self.assertEqual(meta['generation'], m['generation'] + 1)          # baza zatwierdzona
        self.assertEqual(meta['brief_refs'], m['brief_refs'])               # pakiet nie wskazany
        self.assertEqual(meta['last_brief_date'], '2000-01-01')             # kursor stoi: następny cykl buduje od nowa
        self.assertIn('niezgodny', meta['summary']['brief_error'])
        self.assertNotIn('brief', meta['summary'])

    def test_readback_error_is_not_a_published_pair(self):
        m = self.first_brief()
        self.next_day(m)
        real_get = KV.get

        def get(kv, key):
            if key.endswith('.md') and key.startswith('gi/brief/'):
                raise SystemExit(f'odczyt {key}: HTTP 504')
            return real_get(kv, key)
        calls, patch = self.gi_fake()
        with mock.patch.dict(os.environ, self.brief_env()), patch, mock.patch.object(KV, 'get', get):
            code, out, _ = run_main()
        self.assertEqual(code, 0)
        self.assertEqual(self.meta()['brief_refs'], m['brief_refs'])
        self.assertIn('504', self.meta()['summary']['brief_error'])

    def test_publish_brief_retries_readback_then_confirms(self):
        store, seen = {}, []

        def get(key):
            seen.append(key)
            return None if len(seen) == 1 else store.get(key)        # spójność ostateczna: pierwszy odczyt jeszcze pusty
        ref = cycle.publish_brief(store.__setitem__, get, '2026-12-20', 7,
                                  {'json': b'{"a":1}', 'md': b'# a\n', 'since': 's', 'until': 'u'}, sleep=lambda s: None)
        self.assertEqual(ref['generation'], 7)
        self.assertEqual(ref['json']['key'], 'gi/brief/2026-12-20.json')
        with self.assertRaises(cycle.BriefNotPublished):
            cycle.publish_brief(lambda k, v: None, lambda k: None, 'd', 1, {'json': b'1', 'md': b'2', 'since': 's', 'until': 'u'},
                                sleep=lambda s: None)

    def test_generation_layout_keeps_the_active_pair_under_conflict(self):
        """GI_BRIEF_LAYOUT=generation (kandydat): niezmienne klucze generacji; konflikt meta nie dotyka pary pod kluczem daty."""
        m = self.first_brief()
        active = {k: v for k, v in self.kv_files().items() if k.startswith('gi/brief/')}
        self.next_day(m)
        real = KV.put

        def put(kv, key, data, if_generation=None):
            if key == 'gi/meta.json' and if_generation is not None:
                raise Conflict(key)
            return real(kv, key, data, if_generation=if_generation)
        calls, patch = self.gi_fake()
        with mock.patch.dict(os.environ, self.brief_env(GI_BRIEF_LAYOUT='generation')), patch, \
                mock.patch.object(KV, 'put', put):
            code, out, _ = run_main()
        self.assertEqual(code, 4)
        files = self.kv_files()
        self.assertEqual({k: files[k] for k in active}, active)               # aktywna para nienaruszona
        orphan = sorted(k for k in out['kv_written_keys'] if k.startswith('gi/brief/'))
        self.assertEqual(orphan, [f'gi/brief/{self.today}/g{m["generation"] + 1}.json',
                                  f'gi/brief/{self.today}/g{m["generation"] + 1}.md'])

    def test_generation_layout_success_and_compat_copy(self):
        m = self.first_brief()
        self.next_day(m)
        calls, patch = self.gi_fake()
        with mock.patch.dict(os.environ, self.brief_env(GI_BRIEF_LAYOUT='generation')), patch:
            code, out, _ = run_main()
        self.assertEqual(code, 0)
        meta, files = self.meta(), self.kv_files()
        ref = meta['brief_refs'][self.today]
        self.assertEqual(ref['json']['key'], f'gi/brief/{self.today}/g{meta["generation"]}.json')
        self.assertEqual(files[f'gi/brief/{self.today}.json'], files[ref['json']['key']])   # kopia zgodności po meta

    def test_unknown_brief_layout_stops_before_any_write(self):
        self.assertEqual(self.cycle('xz-ab'), 0)
        before = self.kv_files()
        calls, patch = self.gi_fake()
        with mock.patch.dict(os.environ, self.brief_env(GI_BRIEF_LAYOUT='x')), patch:
            code, out, _ = run_main()
        self.assertEqual(code, 2)
        self.assertEqual(self.kv_files(), before)


class BriefReader(CycleBase):
    """GI-012/013 po stronie czytelnika (tools/Check-GiRunner24h.py): para wskazana przez meta, pojedynczy plik ≠ para."""

    def window(self):
        day = datetime.fromisoformat(self.today).replace(tzinfo=timezone.utc)
        return day.replace(hour=0), day.replace(hour=23)

    def check(self, refs):
        files = self.kv_files()

        def get(key):
            if key not in files:
                raise OSError(f'404 {key}')
            return files[key]
        return CHECK24.check_briefs(get, *self.window(), refs)[self.today]

    def test_bound_pair_passes_and_tampering_fails(self):
        m = self.first_brief()
        self.assertTrue(self.check(m['brief_refs'])['ok'])
        self.assertEqual(self.check(m['brief_refs'])['generation'], m['generation'])
        ref = m['brief_refs'][self.today]
        self.kv.put(ref['md']['key'], b'# inna tre\xc5\x9b\xc4\x87\n')
        result = self.check(m['brief_refs'])
        self.assertEqual((result['ok'], result['reason']), (False, 'BRIEF_PAIR_MISMATCH'))

    def test_evening_brief_passes_in_winter_and_in_summer(self):
        """20:45 w Warszawie to zimą 19:45, a latem 18:45 UTC; dzisiejsza data sprawdza tylko jedną z tych pór roku."""
        for self.today in ('2027-01-15', '2027-07-15'):
            with self.subTest(day=self.today), mock.patch.object(cycle, 'brief_clock', return_value=(self.today, True)):
                self.assertTrue(self.check(self.first_brief()['brief_refs'])['ok'])

    def test_missing_half_of_the_pair_is_not_a_pair(self):
        m = self.first_brief()
        (self.kvdir / m['brief_refs'][self.today]['md']['key'].replace('/', '__')).unlink()
        self.assertFalse(self.check(m['brief_refs'])['ok'])

    def test_uncommitted_day_after_refs_is_reported(self):
        m = self.first_brief()
        refs = {'2000-01-01': m['brief_refs'][self.today]}
        self.assertEqual(self.check(refs), {'ok': False, 'reason': 'BRIEF_NOT_COMMITTED'})

    def test_pair_resolves_regardless_of_write_order(self):
        m = self.first_brief()
        ref = m['brief_refs'][self.today]
        files = self.kv_files()
        for p in self.kvdir.iterdir():
            if p.name.startswith('gi__brief__'):
                p.unlink()
        for key in (ref['md']['key'], ref['json']['key']):              # odwrotna kolejność zapisu
            self.kv.put(key, files[key])
        self.assertTrue(self.check(m['brief_refs'])['ok'])

    def test_without_refs_the_old_date_keys_are_checked(self):
        self.first_brief()
        self.assertTrue(self.check(None)['ok'])
        self.assertFalse(self.check(None)['bound_to_meta'])


class WriteEffects(CycleBase):
    """GI-014: komunikat o skutkach z listy faktycznie zapisanych kluczy (bez wartości i sekretów)."""

    def test_conflict_after_brief_and_archive_lists_the_written_keys(self):
        m = self.first_brief()
        self.next_day(m)
        before = self.kv_files()

        def fake_retention(db, mode, put, **kw):
            put('gi/archive/test-retencja.json.xz', b'archiwum')
            return {'date': '2026-12-20', 'status': 'APPLIED', 'archive': 'gi/archive/test-retencja.json.xz'}
        real = KV.put

        def put(kv, key, data, if_generation=None):
            if key == 'gi/meta.json' and if_generation is not None:
                raise Conflict(key)
            return real(kv, key, data, if_generation=if_generation)
        calls, patch = self.gi_fake()
        with mock.patch.dict(os.environ, {**self.brief_env(), 'GI_STORE_TOKEN': 'sekret-testowy'}), patch, \
                mock.patch.object(retention, 'run', side_effect=fake_retention), mock.patch.object(KV, 'put', put):
            code, out, text = run_main()
        self.assertEqual(code, 4)
        changed = sorted(k for k, v in self.kv_files().items() if before.get(k) != v)
        self.assertEqual(sorted(out['kv_written_keys']), changed)
        self.assertEqual(out['kv_written'], len(out['kv_written_keys']))
        self.assertIn('gi/archive/test-retencja.json.xz', changed)
        self.assertTrue(any(k.startswith('gi/brief/') for k in changed))
        self.assertNotIn('sekret-testowy', text)
        self.assertNotIn('archiwum', text)                                  # wartości nie trafiają do logu

    def test_zero_puts_say_nothing_was_written(self):
        self.assertEqual(self.cycle('xz-ab'), 0)

        def other_writer():
            cur = json.loads(self.kv.get('gi/meta.json'))
            self.kv.put('gi/meta.json', json.dumps({**cur, 'generation': cur['generation'] + 1}).encode())
        calls, patch = self.gi_fake(on_run=other_writer)
        with mock.patch.dict(os.environ, {'GI_DB_LAYOUT': 'xz-ab'}), patch:
            code, out, _ = run_main()
        self.assertEqual((code, out['kv_written'], out['kv_written_keys']), (4, 0, []))
        self.assertIn('nic nie zapisano', out['error'])

    def test_archive_before_a_refused_image_is_not_called_nothing(self):
        self.assertEqual(self.cycle('xz-ab'), 0)

        def fake_retention(db, mode, put, **kw):
            put('gi/archive/x.json.xz', b'a')
            return {'date': '2026-12-20', 'status': 'APPLIED', 'archive': 'gi/archive/x.json.xz'}
        calls, patch = self.gi_fake()
        with mock.patch.dict(os.environ, {'GI_DB_LAYOUT': 'xz-ab'}), patch, \
                mock.patch.object(retention, 'run', side_effect=fake_retention), \
                mock.patch.object(dbstore, 'check_gi_db', side_effect=dbstore.Inconsistent('test')):
            code, out, _ = run_main()
        self.assertEqual(code, 5)
        self.assertNotIn('nic nie zapisano', out['error'])
        self.assertEqual(out['kv_written_keys'], ['gi/archive/x.json.xz'])

    def test_success_counts_actual_writes(self):
        self.first_brief()
        out = json.loads(self.kv.get('gi/meta.json'))
        self.assertNotIn('kv_written_keys', out['summary'])


class TwoWritersHold(Base):
    """GI-015 (R, HOLD): dwóch zapisujących przy tym samym current. Obecny magazyn (KV + CAS tylko na meta) nie daje
    wyłączności slotu: test pokazuje, że nadpisanie zostaje WYKRYTE (odczyt odmawia, poprzednia generacja odzyskiwalna),
    a nie zapobieżone — zamknięcie wymaga zatwierdzonego mechanizmu (lease/fencing w gi-store albo klucze niezmienne)."""

    def test_interleaved_writers_are_detected_not_prevented(self):
        self.assertEqual(self.cycle('xz-ab'), 0)
        self.assertEqual(self.cycle('xz-ab'), 0)                   # generacja 2: current w B, prev (gen 1) w A
        meta = self.meta()
        raw_a = b'SQLite format 3\x00' + os.urandom(3000)
        raw_b = b'SQLite format 3\x00' + os.urandom(3000)
        store_a, parts_a = dbstore.stage_xz(raw_a, meta)
        store_b, parts_b = dbstore.stage_xz(raw_b, meta)
        self.assertEqual(store_a['slot'], store_b['slot'])          # obaj piszą do tego samego nieaktywnego slotu
        for k, v in parts_a:
            self.kv.put(k, v)
        for k, v in parts_b:                                        # B nadpisuje części A przed CAS meta A
            self.kv.put(k, v)
        new_a = {**meta, 'generation': meta['generation'] + 1, 'sha256': hashlib.sha256(raw_a).hexdigest(),
                 'bytes': len(raw_a), 'store': store_a, 'prev_store': {**meta['store'], 'generation': meta['generation'],
                                                                         'sha256': meta['sha256'], 'bytes': meta['bytes']}}
        self.kv.put('gi/meta.json', json.dumps(new_a).encode(), if_generation=meta['generation'])
        with self.assertRaises(Conflict):                           # tylko jeden promuje
            self.kv.put('gi/meta.json', json.dumps(new_a).encode(), if_generation=meta['generation'])
        with self.assertRaises(dbstore.Inconsistent):              # manifest A wskazuje bajty B: odczyt odmawia
            dbstore.load_consistent(self.kv.get, tries=1, wait=0)
        restored = dbstore.restore_prev_meta(json.loads(self.kv.get('gi/meta.json')), 'teraz')
        self.assertEqual(dbstore.read_db(self.kv.get, restored), self.kv_raw_gen2)

    def setUp(self):
        super().setUp()
        self.kv_raw_gen2 = None
        real = dbstore.stage_xz

        def remember(raw, meta, **kw):
            if meta.get('generation') == 1:
                self.kv_raw_gen2 = raw
            return real(raw, meta, **kw)
        p = mock.patch.object(dbstore, 'stage_xz', side_effect=remember)
        p.start()
        self.addCleanup(p.stop)


class PrevSlotCrashHold(Base):
    """GI-016 (R, HOLD): prev = slot zapisu następnej generacji. Awaria na pierwszej, środkowej i ostatniej części: current
    zawsze czytelny; prev czytelny tylko, gdy awaria nastąpiła przed pierwszą częścią — potem jest nieczytelny, ale WYKRYTY
    (sumy z meta), nie przywracany po cichu. Niezależna prev (trzeci slot / klucze niezmienne) = zmiana formatu i miejsca
    w KV → decyzja właściciela."""

    def small_parts(self):
        real = dbstore.stage_xz

        def stage(raw, meta, **kw):
            store, parts = real(raw, meta, **{**kw, 'part_bytes': 4096, 'max_parts': 1000})
            self.staged = len(parts)
            return store, parts
        return mock.patch.object(dbstore, 'stage_xz', side_effect=stage)

    def crash_case(self, where):
        with self.small_parts():
            self.assertEqual(self.cycle('xz-ab', payload=3000), 0)
            self.assertEqual(self.cycle('xz-ab', payload=3000), 0)
        meta = self.meta()
        self.assertGreaterEqual(len(meta['store']['parts']), 3)
        current = dbstore.read_db(self.kv.get, meta)
        prev_before = dbstore.read_db(self.kv.get, dbstore.restore_prev_meta(meta, 'teraz'))
        real, n = KV.put, [0]

        def put(kv, key, data, if_generation=None):
            if key.startswith('gi/db/'):
                if n[0] == {'first': 0, 'middle': self.staged // 2, 'last': self.staged - 1}[where]:
                    raise SystemExit(f'zapis {key}: przerwany')
                n[0] += 1
            return real(kv, key, data, if_generation=if_generation)
        with self.small_parts(), mock.patch.object(KV, 'put', put), contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(SystemExit):
                self.cycle('xz-ab', payload=3000)
        self.assertEqual(self.meta(), meta)                                        # meta nie przesunięta
        self.assertEqual(dbstore.load_consistent(self.kv.get, tries=1, wait=0)[1], current)   # current czytelny
        prev_meta = dbstore.restore_prev_meta(meta, 'teraz')
        if where == 'first':
            self.assertEqual(dbstore.read_db(self.kv.get, prev_meta), prev_before)
        else:
            with self.assertRaises(dbstore.Inconsistent):                          # prev zniszczona, ale wykryta
                dbstore.read_db(self.kv.get, prev_meta)

    def test_crash_on_first_part(self):
        self.crash_case('first')

    def test_crash_on_middle_part(self):
        self.crash_case('middle')

    def test_crash_on_last_part(self):
        self.crash_case('last')


class WalCheckpoint(CycleBase):
    """GI-017: obraz do zapisu tylko po pełnym checkpoincie WAL; inaczej odmowa bez awansu."""

    def test_busy_checkpoint_refuses_then_clean_checkpoint_passes(self):
        self.assertEqual(self.cycle('xz-ab'), 0)
        gen = self.meta()['generation']
        readers = []

        def reader_then_commit():
            r = sqlite3.connect(cycle.DB)
            r.execute('BEGIN')
            r.execute('SELECT COUNT(*) FROM t').fetchone()            # aktywny czytelnik trzyma migawkę
            readers.append(r)
            w = sqlite3.connect(cycle.DB)
            w.execute("INSERT INTO t (txt) VALUES ('zatwierdzony po migawce czytelnika')")
            w.commit(); w.close()
        calls, patch = self.gi_fake(on_run=reader_then_commit)
        with mock.patch.dict(os.environ, {'GI_DB_LAYOUT': 'xz-ab'}), patch:
            code, out, _ = run_main()
        self.assertEqual(code, 5)
        self.assertIn('wal_checkpoint', out['error'])
        self.assertEqual((self.meta()['generation'], out['kv_written']), (gen, 0))
        readers[0].close()

        def fresh_row():
            con = sqlite3.connect(cycle.DB)
            con.execute("INSERT INTO t (txt) VALUES ('wiersz zapisany po pełnym checkpoincie')")
            con.commit(); con.close()
        calls, patch = self.gi_fake(on_run=fresh_row)
        with mock.patch.dict(os.environ, {'GI_DB_LAYOUT': 'xz-ab'}), patch:
            code, out, _ = run_main()
        self.assertEqual(code, 0)
        meta, raw = dbstore.load_consistent(self.kv.get, tries=1, wait=0)
        self.assertEqual(meta['generation'], gen + 1)
        dbstore.check_gi_db(raw, (dbstore.GI_NATURE, 'TEST_FIXTURE'))              # czytelny po ponownym otwarciu
        path = Path(self.tmp.name) / 'readback.sqlite3'
        path.write_bytes(raw)
        con = sqlite3.connect(path)
        try:
            count = lambda txt: con.execute('SELECT COUNT(*) FROM t WHERE txt=?', (txt,)).fetchone()[0]  # noqa: E731
            self.assertEqual(count('wiersz zapisany po pełnym checkpoincie'), 1)
            # stan odrzuconego przebiegu (WAL po migawce czytelnika) nie przenika do następnej generacji
            self.assertEqual(count('zatwierdzony po migawce czytelnika'), 0)
        finally:
            con.close()

    def test_stale_sidecar_files_are_not_replayed_onto_the_downloaded_generation(self):
        self.assertEqual(self.cycle('xz-ab'), 0)
        other = Path(self.tmp.name) / 'inny' / 'gi_sources.sqlite3'       # poprawny WAL innego, niezweryfikowanego stanu
        other.parent.mkdir()
        other.write_bytes(dbstore.load_consistent(self.kv.get, tries=1, wait=0)[1])
        con = sqlite3.connect(other)
        con.execute('PRAGMA journal_mode=WAL'); con.execute('PRAGMA wal_autocheckpoint=0')
        con.execute("INSERT INTO t (txt) VALUES ('stan spoza KV')"); con.commit()
        stale = Path(f'{other}-wal').read_bytes()
        con.close()
        self.assertTrue(stale)
        Path(f'{cycle.DB}-wal').write_bytes(stale)
        self.assertEqual(self.cycle('xz-ab'), 0)
        path = Path(self.tmp.name) / 'po.sqlite3'
        path.write_bytes(dbstore.load_consistent(self.kv.get, tries=1, wait=0)[1])
        con = sqlite3.connect(path)
        try:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM t WHERE txt='stan spoza KV'").fetchone()[0], 0)
        finally:
            con.close()


class ForeignKeys(CycleBase):
    """GI-018: integrity_check OK, foreign_key_check nie — publikacja i przywrócenie odmawiają; sieroty nie są usuwane."""

    @staticmethod
    def orphan(path):
        con = sqlite3.connect(path)
        con.execute('PRAGMA foreign_keys=OFF')
        cols = [(r[1], r[2]) for r in con.execute('PRAGMA table_info(observations)')]
        values = {'series_id': 'seria-ktorej-nie-ma', 'revision': 1, 'is_current': 1, 'value': 1.0}
        row = [values.get(n, 1 if t == 'INTEGER' else 1.0 if t == 'REAL' else 'x') for n, t in cols]
        con.execute(f'INSERT INTO observations VALUES ({",".join("?" * len(row))})', row)
        con.commit()
        assert con.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
        assert con.execute('PRAGMA foreign_key_check').fetchall()
        con.close()

    def test_orphan_blocks_publication_and_stays(self):
        self.assertEqual(self.cycle('xz-ab'), 0)
        gen = self.meta()['generation']
        calls, patch = self.gi_fake(on_run=lambda: self.orphan(cycle.DB))
        with mock.patch.dict(os.environ, {'GI_DB_LAYOUT': 'xz-ab'}), patch:
            code, out, _ = run_main()
        self.assertEqual(code, 5)
        self.assertIn('foreign_key_check', out['error'])
        self.assertEqual((self.meta()['generation'], out['kv_written']), (gen, 0))
        con = sqlite3.connect(cycle.DB)                                 # sierota nie usunięta automatycznie
        self.assertEqual(con.execute("SELECT COUNT(*) FROM observations WHERE series_id='seria-ktorej-nie-ma'").fetchone()[0], 1)
        con.close()

    def test_orphan_blocks_restore_file(self):
        self.assertEqual(self.cycle('xz-ab'), 0)
        path = Path(self.tmp.name) / 'restore.sqlite3'
        SourceStore(path).close()
        self.orphan(path)
        with self.assertRaises(dbstore.Inconsistent):
            dbstore.restore_file_plan(path.read_bytes(), self.meta(), 'teraz')

    def test_clean_database_passes_both_checks(self):
        self.assertEqual(self.cycle('xz-ab'), 0)
        dbstore.check_gi_db(dbstore.load_consistent(self.kv.get, tries=1, wait=0)[1])


class RunBudget(CycleBase):
    """GI-019: kontrolowany zegar — limit `run --due` nigdy nie wychodzi poza budżet minus rezerwa; poniżej RUN_MIN bez
    zapytań do źródeł (zostają należne), uczciwy kod 1 i bez zapisu."""

    def cycle_with_left(self, seconds_for_run, brief=False):
        reserve = cycle.SAVE_RESERVE + (cycle.BRIEF_TIMEOUT if brief else 0)
        env = {'GI_DB_LAYOUT': 'xz-ab', 'GI_CYCLE_BUDGET_SECONDS': str(reserve + seconds_for_run)}
        if brief:
            env = {**self.brief_env(), **env}
        calls, patch = self.gi_fake()
        with mock.patch.dict(os.environ, env), patch, mock.patch.object(cycle.time, 'monotonic', return_value=500.0):
            code, out, text = run_main()
        return code, out, text, calls

    def test_controlled_clock_0_1_59_60(self):
        self.assertEqual(self.cycle('xz-ab'), 0)
        for left in (0, 1, 59):
            with self.subTest(left=left):
                gen = self.meta()['generation']
                code, out, text, calls = self.cycle_with_left(left)
                self.assertEqual(calls, [], 'żadnego wywołania gi_sources przy zbyt małym budżecie')
                self.assertEqual(code, 1)
                self.assertEqual(out['run_skipped'], {'reason': 'TIME_BUDGET', 'run_seconds_left': left, 'min_seconds': 60})
                self.assertEqual((self.meta()['generation'], out['kv_written']), (gen, 0))
                self.assertIn('::warning::', text)
        code, out, text, calls = self.cycle_with_left(60)
        self.assertEqual(code, 0)
        self.assertEqual(calls, [('run', 60.0)])
        self.assertNotIn('run_skipped', self.meta()['summary'])

    def test_deadline_argument_never_exceeds_the_run_limit(self):
        self.assertEqual(self.cycle('xz-ab'), 0)
        seen = []
        real = cycle.gi

        def spy(*args, timeout=0):
            seen.append((list(args), timeout))
            return real(*args, timeout=timeout)
        calls, patch = self.gi_fake()
        with mock.patch.dict(os.environ, {'GI_DB_LAYOUT': 'xz-ab', 'GI_CYCLE_BUDGET_SECONDS': str(cycle.SAVE_RESERVE + 75)}), \
                patch, mock.patch.object(cycle.time, 'monotonic', return_value=500.0):
            cycle_gi = cycle.gi
            with mock.patch.object(cycle, 'gi', side_effect=lambda *a, timeout=0: (seen.append((list(a), timeout)),
                                                                                   cycle_gi(*a, timeout=timeout))[1]):
                code, out, _ = run_main()
        self.assertEqual(code, 0)
        args, timeout = seen[0]
        self.assertEqual(timeout, 75.0)
        self.assertEqual(int(args[args.index('--deadline-seconds') + 1]), 75 - cycle.RUN_MARGIN)

    def test_brief_reserve_is_part_of_the_budget(self):
        self.assertEqual(self.cycle('xz-ab'), 0)
        code, out, text, calls = self.cycle_with_left(59, brief=True)
        self.assertNotIn('run', [c for c, _ in calls])
        self.assertEqual(out['run_skipped']['run_seconds_left'], 59)
        self.assertLessEqual(sum(t for _, t in calls) + cycle.SAVE_RESERVE,
                             cycle.SAVE_RESERVE + cycle.BRIEF_TIMEOUT + 59)

    def test_store_operations_share_the_deadline_of_the_cycle(self):
        """GI-020: termin magazynu = koniec budżetu cyklu + KV_GRACE. Bez niego zapis czekałby, aż zadanie ubije GitHub."""
        self.assertEqual(self.cycle('xz-ab'), 0)
        made, real = [], KV.from_env

        def from_env(**kw):
            made.append(real(**kw))
            return made[-1]
        with mock.patch.object(cycle.KV, 'from_env', side_effect=from_env):
            code, out, _, _ = self.cycle_with_left(75)
        self.assertEqual(code, 0, out)
        self.assertEqual([kv.deadline for kv in made], [500.0 + cycle.SAVE_RESERVE + 75 + cycle.KV_GRACE])


if __name__ == '__main__':
    unittest.main()
