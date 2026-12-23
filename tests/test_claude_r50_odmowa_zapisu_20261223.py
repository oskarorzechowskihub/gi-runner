"""R50 (23 XII 2026): co robi GI Runner, gdy baza nie mieści się w magazynie albo jest blisko pułapu.

1. Po odmowie zapisu (kod 7) nic nie zostawało w magazynie, więc każdy następny cykl, co 15 min, pytał od nowa te same źródła
   i wyrzucał odpowiedzi: ok. 8,2 tys. żądań na dobę zamiast 520, GUS DBW ponad własny limit. Teraz odmowa zostawia w meta
   notatkę, a cykle czekają: próba po 30 min, potem coraz rzadziej, najrzadziej co 6 h, i od razu po zmianie kodu, limitu
   lub przełącznika magazynu.
2. Od 90 % pułapu cykl zapisuje dane i kończy się kodem 6. Przebieg był nieudany, a wieczorna dostawa rusza tylko po udanym.
3. `restore-file` ponad limit pokazywał ślad Pythona zamiast jednego zdania; brakowało testu dokładnie na granicy limitów.
Atrapa KV w katalogu tymczasowym, bez sieci i produkcji.
python -m unittest tests.test_claude_r50_odmowa_zapisu_20261223 -v"""
import io, json, os, shutil, subprocess, sys, tempfile, unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(ROOT / 'tools'))
import gi_dispatcher_watch as watch  # noqa: E402
from runner import cycle, dbstore  # noqa: E402
from runner.kv import KV, Conflict, KVError  # noqa: E402
from test_dbstore import Base, load_tool  # noqa: E402


def utc(text):
    return datetime.fromisoformat(text.replace('Z', '+00:00'))


class Magazyn(Base):
    """Dwie dobre generacje xz-ab; `cykl` zwraca (kod, wydruk, polecenia gi_sources)."""

    def setUp(self):
        super().setUp()
        self.assertEqual((self.cycle('xz-ab'), self.cycle('xz-ab')), (0, 0))

    def cykl(self, layout='xz-ab', env=None, payload=2000, **limits):
        with mock.patch.dict(os.environ, {'GI_DB_LAYOUT': layout, **(env or {})}), self.fake_gi(payload=payload) as gi, \
                mock.patch.multiple(dbstore, **{'RAW_READ_LIMIT': dbstore.RAW_READ_LIMIT, **limits}), \
                mock.patch('builtins.print') as p:
            code = cycle.main()
        return code, [str(c.args[0]) for c in p.call_args_list if c.args], [c.args[0] for c in gi.call_args_list]

    def pliki(self):
        return {p.name: p.read_bytes() for p in self.kvdir.iterdir()}

    def dane(self):
        """Wszystko poza notatką o odmowie: części bazy i meta bez niej."""
        return {**{k: v for k, v in self.pliki().items() if k != 'gi__meta.json'},
                'meta': {k: v for k, v in self.meta().items() if k != 'save_refused'}}

    def postarz(self, godziny):
        """Ostatnia próba zapisu przesunięta wstecz: następny cykl odbywa się `godziny` po niej."""
        meta = self.meta()
        chwila = utc(meta['save_refused']['at']) - timedelta(hours=godziny)
        meta['save_refused']['at'] = chwila.strftime('%Y-%m-%dT%H:%M:%SZ')
        (self.kvdir / 'gi__meta.json').write_text(json.dumps(meta), encoding='utf-8')

    def za_maly(self):
        """Limit, w którym mieści się bieżąca generacja, a następna już nie."""
        return self.meta()['bytes'] + 1000

    def limit_dla(self, udzial):
        """Limit, z którego najbliższy cykl (20 wierszy po jednej stronie SQLite) zajmie `udzial`."""
        return int((self.meta()['bytes'] + 20 * 4096) / udzial)


class PoOdmowie(Magazyn):
    def test_nastepne_cykle_nie_pytaja_zrodel(self):
        przed, limit = self.dane(), self.za_maly()
        kod, wydruk, polecenia = self.cykl(RAW_READ_LIMIT=limit)
        self.assertEqual((kod, polecenia), (7, ['run']), 'pierwsza odmowa: o niej wiadomo dopiero po zebraniu danych')
        notatka = self.meta()['save_refused']
        self.assertIn(str(limit), notatka['reason'])
        self.assertEqual((notatka['since'], notatka['tries']), (notatka['at'], 1))
        for _ in range(3):
            kod, wydruk, polecenia = self.cykl(RAW_READ_LIMIT=limit)
            self.assertEqual((kod, polecenia), (7, []), 'kod bez zmian, żadnego zapytania do źródeł')
            self.assertEqual(self.meta()['save_refused'], notatka, 'czekający cykl niczego nie zapisuje')
        self.assertEqual(self.dane(), przed, 'baza i opis ostatniej generacji bajt w bajt bez zmian')
        self.assertEqual(dbstore.load_consistent(self.kv.get, wait=0)[0]['generation'], 2, 'ostatnia generacja nadal czytelna')

    def test_komunikat_mowi_od_kiedy_dlaczego_i_kiedy_nastepna_proba(self):
        limit = self.za_maly()
        self.cykl(RAW_READ_LIMIT=limit)
        self.postarz(0.2)
        notatka = self.meta()['save_refused']
        _, wydruk, _ = self.cykl(RAW_READ_LIMIT=limit)
        blad = next(x for x in wydruk if x.startswith('::error::'))
        nastepna = (utc(notatka['at']) + timedelta(minutes=30)).strftime('%Y-%m-%dT%H:%M:%SZ')
        for fragment in (notatka['since'], str(limit), 'generacja 2', self.meta()['at'], f'Do {nastepna} cykle nie pytają', 'GI_DB_COMPACT'):
            self.assertIn(fragment, blad)
        wiersz = json.loads(wydruk[-1])
        self.assertEqual((wiersz['size_state'], wiersz['generation'], wiersz['kv_written']), ('refused', 2, 0))
        self.assertEqual(wiersz['save_refused'], {**notatka, 'next_try': nastepna})
        self.assertEqual(wiersz['run_skipped']['reason'], 'STORE_REFUSED')

    def test_kolejne_proby_coraz_rzadziej_najrzadziej_co_szesc_godzin(self):
        limit = self.za_maly()
        self.cykl(RAW_READ_LIMIT=limit)
        poczatek = self.meta()['save_refused']['since']
        for proba, przerwa in enumerate((0.5, 1, 2, 4, 6, 6, 6), 1):
            with self.subTest(proba):
                self.postarz(przerwa - 0.1)
                self.assertEqual(self.cykl(RAW_READ_LIMIT=limit)[2], [], 'za wcześnie; przerwa liczona od ostatniej próby')
                self.postarz(0.2)
                kod, _, polecenia = self.cykl(RAW_READ_LIMIT=limit)
                self.assertEqual((kod, polecenia), (7, ['run']))
                notatka = self.meta()['save_refused']
                self.assertEqual((notatka['since'], notatka['tries']), (poczatek, proba + 1), 'początek odmowy zostaje')
                self.assertGreaterEqual(notatka['at'], poczatek)

    def test_jednorazowy_nadmiar_mija_sam(self):
        """Źródło raz oddało za dużo: po pół godziny zwykła próba, zapis, notatka znika."""
        limit = self.za_maly() + 200_000
        self.assertEqual(self.cykl(RAW_READ_LIMIT=limit, payload=20_000)[0], 7)
        self.postarz(0.5)
        kod, _, polecenia = self.cykl(RAW_READ_LIMIT=limit)
        self.assertEqual((kod in (0, 6), polecenia), (True, ['run']))
        self.assertEqual(self.meta()['generation'], 3)
        self.assertNotIn('save_refused', self.meta())

    def test_zmiana_kodu_limitu_albo_przelacznika_to_proba_od_razu(self):
        limit = self.za_maly()
        for zmiana in ({'RAW_READ_LIMIT': limit + 1}, {'MAX_PARTS': 4}, {'PART_BYTES': dbstore.PART_BYTES + 1},
                       {'KV_VALUE_LIMIT': dbstore.KV_VALUE_LIMIT - 1}, {'env': {'GITHUB_SHA': 'b' * 40}},
                       {'env': {'GI_DB_COMPACT': '1'}}, {'env': {'GI_DB_RETENTION': 'plan'}}, {'layout': 'gzip-legacy'}):
            with self.subTest(zmiana):
                self.cykl(RAW_READ_LIMIT=limit)
                self.assertEqual(self.cykl(RAW_READ_LIMIT=limit)[2], [], 'bez zmian: czekanie')
                self.assertEqual(self.cykl(**{'RAW_READ_LIMIT': limit, **zmiana})[2], ['run'])

    def test_pusty_przelacznik_znaczy_to_samo_co_domyslny(self):
        limit = self.za_maly()
        self.cykl(RAW_READ_LIMIT=limit)
        self.assertEqual(self.cykl(RAW_READ_LIMIT=limit, env={'GI_DB_COMPACT': '0', 'GI_DB_RETENTION': 'off'})[2], [])
        self.assertEqual(self.cykl(RAW_READ_LIMIT=limit, env={'GI_DB_COMPACT': '', 'GI_DB_RETENTION': ''})[2], [])

    def test_wiekszy_limit_i_zapis_znowu_idzie(self):
        self.cykl(RAW_READ_LIMIT=self.za_maly())
        kod, _, polecenia = self.cykl()
        self.assertEqual((kod, polecenia), (0, ['run']))
        meta = self.meta()
        self.assertEqual((meta['generation'], meta['prev_store']['generation']), (3, 2))
        self.assertNotIn('save_refused', meta)
        self.assertEqual(self.cykl()[2], ['run'])

    def test_za_duzo_czesci_i_starszy_uklad_tak_samo(self):
        for nazwa, layout, limity in (('części', 'xz-ab', {'PART_BYTES': 100, 'MAX_PARTS': 3}),
                                      ('gzip', 'gzip-legacy', {'KV_VALUE_LIMIT': 100}),
                                      ('gzip, rozpakowana', 'gzip-legacy', {'RAW_READ_LIMIT': self.za_maly()})):
            with self.subTest(nazwa), mock.patch.object(dbstore.stage_xz, '__defaults__',
                                                        (limity.get('PART_BYTES', dbstore.PART_BYTES), limity.get('MAX_PARTS', 3), 6)):
                przed = self.dane()
                kod, wydruk, polecenia = self.cykl(layout, **limity)
                self.assertEqual((kod, polecenia), (7, ['run']), wydruk)
                kod, wydruk, polecenia = self.cykl(layout, **limity)
                self.assertEqual((kod, polecenia), (7, []), wydruk)
                self.assertEqual(self.dane(), przed)

    def test_starszy_uklad_jako_baza(self):
        with tempfile.TemporaryDirectory() as t, mock.patch.dict(os.environ, {'KV_MOCK_DIR': t}):
            self.kvdir, self.kv = Path(t), KV(mock=t)
            self.assertEqual((self.cycle(), self.cycle()), (0, 0))
            limit = self.za_maly()
            self.assertEqual([self.cykl('gzip-legacy', RAW_READ_LIMIT=limit)[2] for _ in range(2)], [['run'], []])
            self.assertNotIn('store', self.meta())
            self.assertEqual(self.cykl('gzip-legacy')[0], 0)
            self.assertNotIn('save_refused', self.meta())

    def test_nieudana_notatka_nie_zaslania_odmowy(self):
        limit = self.za_maly()
        przed = self.pliki()
        with mock.patch.object(KV, 'put', side_effect=KVError('zapis gi/meta.json: HTTP 503', 503)):
            kod, wydruk, _ = self.cykl(RAW_READ_LIMIT=limit)
        self.assertEqual(kod, 7)
        self.assertTrue(any(x.startswith('::error::') and str(limit) in x for x in wydruk), wydruk)
        wiersz = json.loads(wydruk[-1])
        self.assertEqual((wiersz['size_state'], wiersz['refusal_note_error'], wiersz['kv_written']), ('refused', 'KVError', 0))
        self.assertIsNone(wiersz['save_refused']['next_try'])
        self.assertIn('następny cykl zapyta źródła', wydruk[0])
        self.assertEqual(self.pliki(), przed)
        self.assertEqual(self.cykl(RAW_READ_LIMIT=limit)[2], ['run'], 'bez notatki następny cykl próbuje jak dotąd')

    def test_notatka_nie_nadpisuje_nowszego_zapisu_innego_cyklu(self):
        pakowanie = dbstore.stage_xz

        def inny_cykl_zapisal(*args, **kw):       # już po sprawdzeniu, czy nikt nie zapisał bazy w trakcie cyklu
            (self.kvdir / 'gi__meta.json').write_text(json.dumps({**self.meta(), 'generation': 3}), encoding='utf-8')
            return pakowanie(*args, **kw)
        with mock.patch.object(dbstore, 'stage_xz', inny_cykl_zapisal):
            kod, wydruk, _ = self.cykl(RAW_READ_LIMIT=self.za_maly())
        wiersz = json.loads(wydruk[-1])
        self.assertEqual((kod, wiersz['refusal_note_error'], wiersz['save_refused']['next_try']), (7, 'Conflict', None))
        self.assertEqual((self.meta()['generation'], 'save_refused' in self.meta()), (3, False))

    def test_uszkodzona_notatka_i_zegar_wstecz_nie_zatrzymuja_zbierania(self):
        limit = self.za_maly()
        self.cykl(RAW_READ_LIMIT=limit)
        dobra = self.meta()['save_refused']
        for psuj in ({'at': None}, {'at': 'wczoraj'}, {'at': 5}, {'conditions': None}, None, [], 'tak',
                     {'tries': 0}, {'tries': -3}, {'tries': '2'}, {'tries': None}, {'since': None},
                     {'at': '2099-01-01T00:00:00Z'}, {'at': '2099-01-01T00:00:00Z', 'since': '2099-01-01T00:00:00Z'},
                     {'at': dobra['at'].rstrip('Z')}):
            with self.subTest(psuj):
                meta = self.meta()
                meta['save_refused'] = {**dobra, **psuj} if isinstance(psuj, dict) else psuj
                (self.kvdir / 'gi__meta.json').write_text(json.dumps(meta), encoding='utf-8')
                kod, _, polecenia = self.cykl(RAW_READ_LIMIT=limit)
                self.assertEqual((kod, polecenia), (7, ['run']))
                notatka = self.meta()['save_refused']
                self.assertLessEqual(abs((datetime.now(timezone.utc) - utc(notatka['at'])).total_seconds()), 60)
                self.assertLessEqual(utc(notatka['since']), utc(notatka['at']))

    def test_retencja_odrzuconego_zapisu_zostaje_do_powtorzenia(self):
        """Data retencji z odrzuconej próby nie trafia do meta: inaczej następna próba tej doby pominęłaby zwolnienie miejsca."""
        with mock.patch.object(cycle.retention, 'run', return_value={'status': 'APPLIED', 'date': '2026-12-23'}):
            self.assertEqual(self.cykl(RAW_READ_LIMIT=self.za_maly())[0], 7)
        self.assertIn('save_refused', self.meta())
        self.assertNotIn('last_retention_date', self.meta())

    def test_dziennik_dnia_czeka_na_zapis(self):
        """Czekający cykl nie robi pakietu dnia, a pierwszy zapisany obejmuje całą przerwę (okno od poprzedniego końca)."""
        meta = self.meta()
        meta['last_brief_until'] = '2026-12-20T19:45:00Z'
        (self.kvdir / 'gi__meta.json').write_text(json.dumps(meta), encoding='utf-8')
        wieczor = {'GI_BRIEF': '1', 'GI_BRIEF_AFTER_LOCAL': '00:00'}
        limit = self.za_maly()
        self.assertEqual(self.cykl(RAW_READ_LIMIT=limit, env=wieczor)[2][0], 'run')
        self.assertEqual(self.cykl(RAW_READ_LIMIT=limit, env=wieczor)[2], [])
        self.assertEqual(self.meta()['last_brief_until'], '2026-12-20T19:45:00Z')
        self.assertFalse(any('brief' in x for x in self.pliki()))
        self.assertEqual(self.cykl(env=wieczor)[2], ['run', 'brief'])

    def test_pusty_magazyn_nie_dostaje_samej_notatki(self):
        """Pierwszy zapis w ogóle: meta bez bazy byłaby śladem historii, której nie ma."""
        with tempfile.TemporaryDirectory() as t, mock.patch.dict(os.environ, {'KV_MOCK_DIR': t}):
            shutil.rmtree(self.data)
            kod, wydruk, _ = self.cykl(RAW_READ_LIMIT=1000)
            self.assertEqual((kod, list(Path(t).iterdir())), (7, []), wydruk)

    def test_przywrocenie_usuwa_notatke(self):
        self.cykl(RAW_READ_LIMIT=self.za_maly())
        kopia = Path(self.tmp.name) / 'kopia.sqlite3'
        kopia.write_bytes(dbstore.load_consistent(self.kv.get, wait=0)[1])
        stan = self.pliki()
        for polecenie in (['restore-prev'], ['restore-file', str(kopia)]):
            with self.subTest(polecenie[0]), mock.patch('builtins.print'):
                for nazwa, tresc in stan.items():
                    (self.kvdir / nazwa).write_bytes(tresc)
                self.assertIn('save_refused', self.meta())
                dbstore.main([*polecenie, '--apply', '--allow-older'])
                self.assertNotIn('save_refused', self.meta())


class BliskoPulapu(Magazyn):
    def test_alarm_nie_zaslania_porazki_zrodla(self):
        with mock.patch.dict(os.environ, {'GI_DB_LAYOUT': 'xz-ab'}), mock.patch.multiple(dbstore, CAP_WARN=0, CAP_ALARM=0), \
                self.fake_gi() as gi, mock.patch('builtins.print') as p:
            dobry = gi.side_effect

            def z_porazka(*args, **kw):
                r = dobry(*args, **kw)
                r.returncode = 1
                return r
            self.assertEqual(cycle.main(), 6)
            gi.side_effect = z_porazka
            self.assertEqual(cycle.main(), 1, 'porażka źródła zostaje porażką przebiegu także przy alarmie')
        self.assertEqual(self.meta()['generation'], 4)
        self.assertEqual(sum(str(c.args[0]).startswith('::error::') for c in p.call_args_list if c.args), 2, 'alarm w obu')

    def test_krok_workflow_przepuszcza_tylko_kod_6(self):
        """Prawdziwe polecenie z gi.yml w powłoce GitHuba (bash -e) z podstawionym `python`."""
        flow = yaml.safe_load((ROOT / '.github' / 'workflows' / 'gi.yml').read_text(encoding='utf-8'))
        krok = flow['jobs']['cycle']['steps'][-1]['run']
        with tempfile.TemporaryDirectory() as t:
            falszywy = Path(t) / 'python'
            for kod in (0, 1, 2, 3, 4, 5, 6, 7, 124, 137):
                falszywy.write_text(f'#!/bin/sh\n[ "$*" = "-m runner.cycle" ] || exit 99\nexit {kod}\n', encoding='utf-8')
                falszywy.chmod(0o755)
                r = subprocess.run(['bash', '-e', '-c', krok], env={**os.environ, 'PATH': f'{t}:{os.environ["PATH"]}'},
                                   capture_output=True, text=True, timeout=30)
                self.assertEqual(r.returncode, 0 if kod == 6 else kod, r.stderr)

    def test_podsumowanie_mowi_ktory_limit_i_ile_zajete(self):
        limit = self.limit_dla(0.8)
        _, wydruk, _ = self.cykl(RAW_READ_LIMIT=limit)
        wiersz = json.loads(next(x for x in wydruk if x.startswith('{')))
        self.assertEqual((wiersz['size_state'], wiersz['size_limit']), ('warn', 'raw'))
        self.assertEqual(wiersz['size_used_pct'], int(100 * self.meta()['bytes'] / limit))
        self.assertIn(f"{wiersz['size_used_pct']} %", next(x for x in wydruk if x.startswith('::warning::')))
        self.assertEqual(dbstore.size_used(0, 45 * dbstore.MIB, 'xz-ab', raw_bytes=dbstore.MIB), (0.75, 'parts'))
        self.assertEqual(dbstore.size_used(20 * dbstore.MIB, 20 * dbstore.MIB, 'gzip-legacy', raw_bytes=dbstore.MIB), (0.8, 'value'))

    def test_dokladnie_na_granicy(self):
        raw = os.urandom(3000)
        with mock.patch.object(dbstore, 'RAW_READ_LIMIT', 3000):
            store, parts = dbstore.stage_xz(raw, {})
            with self.assertRaisesRegex(dbstore.TooLarge, '3001 B rozpakowanej bazy > 3000 B'):
                dbstore.stage_xz(raw + b'x', {})
        rozmiar = store['stored_bytes']
        self.assertEqual(len(dbstore.stage_xz(raw, {}, part_bytes=rozmiar // 3 + 1, max_parts=3)[1]), 3)
        with self.assertRaisesRegex(dbstore.TooLarge, '4 części > 3'):
            dbstore.stage_xz(raw, {}, part_bytes=(rozmiar - 1) // 3, max_parts=3)
        for bajty, stan in ((0.75, 'warn'), (0.75 - 1e-6, 'ok'), (0.9, 'alarm'), (0.9 - 1e-6, 'warn')):
            for kind in ('xz-ab', 'gzip-legacy'):
                self.assertEqual(dbstore.size_alarm(1, 1, kind, raw_bytes=bajty * dbstore.RAW_READ_LIMIT), stan, (bajty, kind))


class CoWidziWlasciciel(Magazyn):
    def log(self, wydruk):
        return '\n'.join('2027-07-15T06:08:56.7Z ' + x for x in wydruk)

    def stan(self, wydruk):
        github = mock.Mock()
        github.jobs.return_value = [{'name': 'cycle', 'id': 1}]
        github.job_log.return_value = self.log(wydruk)
        return watch.evaluate_storage(github, [{'id': 7, 'status': 'completed', 'conclusion': 'failure',
                                                'created_at': '2027-07-15T06:05:00Z'}], datetime(2027, 7, 15, 7, tzinfo=timezone.utc))

    def test_zgloszenie_przy_odmowie_i_podczas_czekania(self):
        limit = self.za_maly()
        for etap in ('pierwsza odmowa', 'czekanie'):
            _, wydruk, _ = self.cykl(RAW_READ_LIMIT=limit)
            stan = self.stan(wydruk)
            self.assertEqual((stan['checked'], stan['size_state'], [a['code'] for a in stan['alarms']]),
                             (True, 'refused', ['STORAGE_SIZE']), etap)
            tresc = watch.storage_issue_body(stan)
            for fragment in (self.meta()['save_refused']['since'], str(limit), 'generacja 2', 'nie pytają źródeł do 20', 'GI_DB_COMPACT=1'):
                self.assertIn(fragment, tresc, etap)
            for zakazane in ('http', 'workers.dev', '@', 'token:'):
                self.assertNotIn(zakazane, tresc.lower())

    def test_zgloszenie_bez_notatki_nie_obiecuje_przerwy(self):
        with mock.patch.object(KV, 'put', side_effect=KVError('zapis gi/meta.json: HTTP 503', 503)):
            _, wydruk, _ = self.cykl(RAW_READ_LIMIT=self.za_maly())
        tresc = watch.storage_issue_body(self.stan(wydruk))
        self.assertIn('pytają źródła na darmo', tresc)
        self.assertNotIn('nie pytają', tresc)

    def test_sprawdzenie_magazynu_pokazuje_odmowe(self):
        for odmowa in (False, True):
            if odmowa:
                self.cykl(RAW_READ_LIMIT=self.za_maly())
            with mock.patch('builtins.print') as p:
                dbstore.main(['check'])
            raport = json.loads(p.call_args.args[0])
            self.assertEqual(raport.get('save_refused'), self.meta().get('save_refused'))
            self.assertEqual('save_refused' in raport, odmowa)

    def test_kontrola_dobowa_pokazuje_odmowe(self):
        tool, tmp = load_tool('Check-GiRunner24h'), Path(self.tmp.name)
        (tmp / 'actions.json').write_text('{"runs": []}', encoding='utf-8')
        argv = ['Check-GiRunner24h', '2026-12-03T00:00:00Z', '2026-12-04T00:00:00Z',
                '--actions-json', str(tmp / 'actions.json'), '--out', str(tmp / 'raport.json')]
        for odmowa in (False, True):
            if odmowa:
                self.cykl(RAW_READ_LIMIT=self.za_maly())
            with mock.patch.object(tool, 'request', lambda url, token=None: self.kv.get(url.split('/v/', 1)[1])), \
                    mock.patch.object(tool, 'database_report', return_value={'integrity_ok': True, 'all_active_sources_ok': True}), \
                    mock.patch.object(tool, 'check_briefs', return_value={}), mock.patch.object(sys, 'argv', argv), \
                    mock.patch.dict(os.environ, {'GI_STORE_TOKEN': 'test'}), mock.patch('builtins.print'):
                tool.main()
            kv = json.loads((tmp / 'raport.json').read_text(encoding='utf-8'))['kv']
            self.assertEqual((kv['ok'], kv.get('save_refused'), 'save_refused' in kv),
                             (True, self.meta().get('save_refused'), odmowa))

    def test_zgloszenie_zamyka_pierwszy_dobry_zapis(self):
        self.cykl(RAW_READ_LIMIT=self.za_maly())
        _, wydruk, _ = self.cykl()
        stan = self.stan(wydruk)
        self.assertEqual((stan['size_state'], stan['alarms']), ('ok', []))
        self.assertIn('size_state ok', watch.resolved_text(watch.STORAGE_TITLE, stan))

    def test_ostrzezenie_podaje_ktory_limit(self):
        _, wydruk, _ = self.cykl(RAW_READ_LIMIT=self.limit_dla(0.8))
        stan = self.stan(wydruk)
        self.assertEqual(stan['size_state'], 'warn')
        self.assertRegex(stan['alarms'][0]['detail'], r'zajęte (79|80) % limitu odczytu rozpakowanej bazy')

    def test_dostawa_mowi_dlaczego_nie_ma_nowych_danych(self):
        build = load_tool('Build-CloudGiPackage')
        self.cykl(RAW_READ_LIMIT=self.za_maly())
        cutoff = datetime.now(timezone.utc) + timedelta(hours=1)
        with mock.patch.object(build, 'sleep'), self.assertRaises(ValueError) as e:
            build.load_consistent(self.kv, cutoff)
        self.assertRegex(str(e.exception), r'^Ostatnia widoczna generacja GI poprzedza cutoff: zapis bazy niemożliwy od '
                         + self.meta()['save_refused']['since'] + r' \(\d+ B rozpakowanej bazy > .*; ostatnia zapisana generacja 2 z .*\.$')
        meta = self.meta()
        del meta['save_refused']
        (self.kvdir / 'gi__meta.json').write_text(json.dumps(meta), encoding='utf-8')
        with mock.patch.object(build, 'sleep'), self.assertRaises(ValueError) as e:
            build.load_consistent(self.kv, cutoff)
        self.assertEqual(str(e.exception), 'Ostatnia widoczna generacja GI poprzedza cutoff.')

    def test_polecenia_magazynu_mowia_jednym_zdaniem(self):
        kopia = Path(self.tmp.name) / 'kopia.sqlite3'
        kopia.write_bytes(dbstore.load_consistent(self.kv.get, wait=0)[1])
        obcy = Path(self.tmp.name) / 'obcy.sqlite3'
        obcy.write_bytes(b'to nie jest baza')
        przed = self.pliki()
        for plik, limit, zdanie in ((kopia, kopia.stat().st_size - 1, 'limitu odczytu'), (obcy, dbstore.RAW_READ_LIMIT, 'kopi')):
            for apply in ([], ['--apply', '--allow-older']):
                with self.subTest(plik.name, apply=apply), mock.patch.object(dbstore, 'RAW_READ_LIMIT', limit), \
                        mock.patch.object(sys, 'argv', ['dbstore', 'restore-file', str(plik), *apply]), \
                        self.assertRaises(SystemExit) as e:
                    dbstore.cli()
                self.assertIn(zdanie, str(e.exception.code))
                self.assertIn('nic nie zapisano', str(e.exception.code))
        self.assertEqual(self.pliki(), przed)

    def test_cudzy_zapis_w_trakcie_przywracania(self):
        zapis, meta = KV.put, self.meta()

        def put(kv, key, *args, **kw):
            if key == 'gi/meta.json':
                raise Conflict('meta.generation != 2')
            return zapis(kv, key, *args, **kw)
        with mock.patch.object(KV, 'put', put), self.assertRaises(SystemExit) as e, mock.patch('builtins.print'), \
                mock.patch.object(sys, 'argv', ['dbstore', 'restore-prev', '--apply', '--allow-older']):
            dbstore.cli()
        self.assertIn('przywrócenie nie obowiązuje', str(e.exception.code))
        self.assertEqual(self.meta(), meta)

    def test_polecenie_uruchomione_naprawde(self):
        """Prawdziwy proces: jedno zdanie i kod 1, bez śladu Pythona."""
        obcy = Path(self.tmp.name) / 'obcy.sqlite3'
        obcy.write_bytes(b'to nie jest baza')
        r = subprocess.run([sys.executable, '-m', 'runner.dbstore', 'restore-file', str(obcy)], cwd=ROOT, capture_output=True,
                           text=True, encoding='utf-8', env={**os.environ, 'PYTHONUTF8': '1'}, timeout=60)
        self.assertEqual((r.returncode, r.stdout), (1, ''))
        self.assertIn('nic nie zapisano', r.stderr)
        self.assertNotIn('Traceback', r.stderr)
        self.assertEqual(len(r.stderr.strip().splitlines()), 1, r.stderr)


if __name__ == '__main__':
    unittest.main()
