"""V51 R57: cykl ruszony zaraz po poprzednim widział jeszcze starą metę i nadpisał slot z nową bazą (24 XII 2026, 02:54 UTC).

Meta wskazywała potem bazę, której już nie było, więc każdy następny cykl stawał z kodem 3. Dwie części poprawki:
- baza i pakiet dnia nie są nadpisywane, zanim magazyn pokaże zapis poprzedniego cyklu (dbstore.KV_VISIBLE_AFTER);
- gdy bieżąca baza jest trwale uszkodzona, a poprzednia w drugim slocie cała, cykl pracuje dalej na poprzedniej
  (dbstore.fall_back), chyba że musi o tym zdecydować człowiek.
Prawdziwy cykl i klient KV na bramce w pamięci z testów R49; zegar i czekanie podstawione, bez sieci i prawdziwych danych.
python -m unittest tests.test_claude_r57_slot_bazy_20261224 -v"""
import contextlib, io, itertools, json, os, sqlite3, sys, time, unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

TESTY = Path(__file__).resolve().parent
sys.path[:0] = [str(TESTY.parent), str(TESTY)]
from runner import cycle, dbstore  # noqa: E402
from runner.kv import KVError  # noqa: E402
import test_claude_r49_generacje_20261223 as r49  # noqa: E402
from test_dbstore import load_tool  # noqa: E402

CZEKANIE, WIEK = dbstore.KV_VISIBLE_AFTER, dbstore.FALL_BACK_AFTER      # przed podstawieniem w testach

META = dbstore.META


class StaraMeta(r49.Magazyn):
    """Magazyn pokazuje stan sprzed poprzedniego cyklu, dopóki nie minie czas potrzebny na jego zobaczenie."""

    def setUp(self):
        super().setUp()
        self.przerwy = []

    def nieswiezy(self, uklad, klucze, **env):
        """Cykl zaraz po poprzednim: `klucze` mają jeszcze dawną treść, prawdziwą pokazuje dopiero czekanie przed zapisem."""
        self.dobre(2, uklad, **env)
        dawne = {k: self.bramka.store.get(k) for k in klucze}
        self.dobre(1, uklad, **env)
        obowiazuje = dict(self.bramka.store)
        self.bramka.widok = {k: itertools.repeat(v) for k, v in dawne.items()}
        self.bramka.zapisy.clear()

        def czekaj(sekundy):
            self.przerwy.append(sekundy)
            self.bramka.widok = {}
        with mock.patch.object(dbstore, 'KV_VISIBLE_AFTER', 120), mock.patch.object(time, 'sleep', side_effect=czekaj):
            wynik = self.cykl(uklad, minuty=1, **env)
        return obowiazuje, wynik

    def test_nic_nie_nadpisuje(self):
        for uklad, klucze in (('xz-ab', (META,)), ('xz-gen', (META,)), ('gzip-legacy', (META, dbstore.LEGACY_DB))):
            with self.subTest(uklad=uklad):
                self.bramka.store.clear(); self.bramka.nazwy.clear(); self.przerwy.clear()
                obowiazuje, (kod, out, tekst) = self.nieswiezy(uklad, klucze)
                self.assertEqual((kod, out['kv_written'], self.bramka.zapisy), (4, 0, []), tekst)
                self.assertIn('nic nie zapisano', out['error'])
                self.assertEqual(self.bramka.store, obowiazuje)
                self.assertEqual(len(self.przerwy), 1)
                self.assertTrue(60 < self.przerwy[0] <= 120, 'liczy się czas od startu cyklu')
                self.dobre(1, uklad)

    def test_wydany_pakiet_dnia_zostaje(self):
        """Według starej mety pakietu dnia jeszcze nie ma: drugi, inny, trafiłby pod tę samą nazwę i nie zgadzał się z metą."""
        env = {'GI_BRIEF': '1', 'GI_BRIEF_SINCE': '2026-12-04T19:45:00Z'}
        self.teraz = self.teraz.replace(hour=19, minute=20)     # 20:46 w Warszawie wypada w trzecim cyklu
        obowiazuje, (kod, _out, tekst) = self.nieswiezy('xz-ab', (META,), **env)
        pakiet = [k for k in obowiazuje if k.startswith('gi/brief/')]
        self.assertEqual((kod, len(pakiet)), (4, 2), tekst)
        self.assertEqual({k: self.bramka.store[k] for k in pakiet}, {k: obowiazuje[k] for k in pakiet})

    def test_zapas_jest_dluzszy_niz_opoznienie_magazynu(self):
        """Cloudflare podaje 60 s lub więcej; pozostałe testy podstawiają tu własne wartości."""
        self.assertEqual((CZEKANIE, WIEK), (120, 600))

    def test_czas_cyklu_wlicza_sie_w_czekanie(self):
        self.dobre(2, 'xz-ab')
        zegar, zbierz, dodane = time.monotonic, self.zbierz, [0]

        def dlugo(*args, timeout=0):
            dodane[0] = 100
            return zbierz(*args, timeout=timeout)
        with mock.patch.object(dbstore, 'KV_VISIBLE_AFTER', 120), mock.patch.object(time, 'sleep', side_effect=self.przerwy.append), \
                mock.patch.object(time, 'monotonic', side_effect=lambda: zegar() + dodane[0]), \
                mock.patch.object(cycle, 'gi', side_effect=dlugo):
            self.dobre(1, 'xz-ab')
        self.assertEqual(len(self.przerwy), 1)
        self.assertTrue(0 < self.przerwy[0] <= 20, self.przerwy)

    def test_reczne_odtworzenie_z_pliku_tez_czeka(self):
        self.dobre(3, 'xz-ab')
        stara = self.bramka.store[META]
        self.dobre(1, 'xz-ab')
        plik, obowiazuje = self.tmp / 'kopia.sqlite3', dict(self.bramka.store)
        plik.write_bytes(self.baza('prev'))
        polecenie = ['restore-file', str(plik), '--apply', '--allow-older']
        self.bramka.widok = {META: itertools.repeat(stara)}

        def czekaj(sekundy):
            self.przerwy.append(sekundy)
            self.bramka.widok = {}
        with mock.patch.object(dbstore, 'KV_VISIBLE_AFTER', 120), mock.patch.object(time, 'sleep', side_effect=czekaj), \
                contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(SystemExit, 'nic nie zapisano'):
                dbstore.main(polecenie)
            self.assertEqual(self.bramka.store, obowiazuje)
            dbstore.main(polecenie)
        self.assertEqual([60 < x <= 120 for x in self.przerwy], [True, True])
        self.assertEqual(self.baza(), plik.read_bytes())

    def test_odtworzenie_w_pustym_magazynie_i_folderze_nie_czeka(self):
        """Nie ma tam poprzedniego cyklu ani opóźnień; próba bez --apply też nie czeka."""
        self.dobre(2, 'xz-ab')
        plik = self.tmp / 'kopia.sqlite3'
        plik.write_bytes(self.baza())
        folder = {'KV_MOCK_DIR': str(self.tmp / 'folder')}
        self.dobre(2, 'xz-ab', **folder)
        with mock.patch.object(dbstore, 'KV_VISIBLE_AFTER', 120), mock.patch.object(time, 'sleep', side_effect=self.przerwy.append), \
                contextlib.redirect_stdout(io.StringIO()):
            dbstore.main(['restore-file', str(plik)])
            with mock.patch.dict(os.environ, folder):
                dbstore.main(['restore-file', str(plik), '--apply', '--allow-older'])
            self.bramka.store.clear()
            dbstore.main(['restore-file', str(plik), '--empty-store', '--apply', '--allow-older'])
        self.assertEqual((self.przerwy, self.baza()), ([], plik.read_bytes()))

    def test_bez_zbednego_czekania(self):
        """Cykl, który trwał dłużej, i cykl na folderze (jeden komputer, bez opóźnień) nie czekają."""
        with mock.patch.object(time, 'sleep', side_effect=self.przerwy.append):
            self.dobre(2, 'xz-ab')
            with mock.patch.object(dbstore, 'KV_VISIBLE_AFTER', 120):
                self.dobre(2, 'xz-ab', KV_MOCK_DIR=str(self.tmp / 'folder'))
        self.assertEqual(self.przerwy, [])


class Powrot(r49.Magazyn):
    """Meta wskazuje bazę, której już nie ma w całości."""

    def uszkodz(self, co='cudza', cykle=3):
        """Magazyn po `cykle` cyklach, w którym slot bieżącej bazy nadpisał ktoś inny: (dobra poprzednia, uszkodzona bieżąca)."""
        self.dobre(cykle, 'xz-ab')
        dobra, biezaca, slot = self.baza('prev'), self.baza(), self.meta()['store']['slot']
        klucz = dbstore.part_key(slot, 0)
        if co == 'cudza':
            for nazwa, dane in dbstore.stage_xz(dobra, {'store': {'slot': 'B' if slot == 'A' else 'A'}})[1]:
                self.bramka.store[nazwa] = dane
        elif co == 'brak':
            del self.bramka.store[klucz]
        else:
            self.bramka.store[klucz] = self.bramka.store[klucz][:-1]
        with self.assertRaises(dbstore.Inconsistent):
            self.baza()
        return dobra, biezaca

    def zmien_mete(self, **pola):
        meta = {**self.meta(), **pola}
        self.bramka.store[META] = json.dumps({k: v for k, v in meta.items() if v is not None}).encode()

    def nadpisana(self):
        """Bramka testowa zgłasza zapis do slotu bieżącej mety. Tu jest zamierzony: leży w nim uszkodzona baza."""
        self.assertEqual({x.split(':')[0] for x in self.bramka.bledy}, {'nadpisana część bieżącej generacji'})
        self.bramka.bledy.clear()

    def test_cykl_idzie_dalej_na_poprzedniej(self):
        for co in ('cudza', 'brak', 'ucieta'):
            with self.subTest(co=co):
                self.bramka.store.clear()
                dobra, biezaca = self.uszkodz(co)
                numer = self.meta()['generation']
                kod, out, tekst = self.cykl('xz-ab')
                self.assertEqual((kod, out['fell_back'], out['generation']), (0, {'damaged': numer, 'to': numer - 1}, numer + 1), tekst)
                self.assertEqual(tekst.count('::warning::'), 1, tekst)
                self.nadpisana()
                nowe = r49.przebiegi(self.baza()) - r49.przebiegi(dobra)
                self.assertEqual(nowe, {str(self.numer)}, 'dane poprzedniej i jeden nowy przebieg')
                self.assertFalse(r49.przebiegi(biezaca) <= r49.przebiegi(self.baza()))
                self.assertEqual((self.baza('prev'), self.generacje()), (dobra, [numer + 1, numer - 1]))
                self.assertEqual({'restored_generation', 'restored_from', 'restored_replaced_summary', 'data_at'} & self.meta().keys(), set())
                self.assertNotIn('fell_back', self.dobre(1, 'xz-ab'))
                self.assertEqual(self.generacje(), [numer + 2, numer + 1])

    def test_kursory_naleza_do_poprzedniej(self):
        self.uszkodz()
        przed = self.meta()
        self.zmien_mete(last_retention_date='2026-12-05', last_brief_date='2026-12-04', last_brief_until='2026-12-04T19:45:00Z',
                        prev_store={**przed['prev_store'], 'cursors': {'last_retention_date': '2026-12-03'}})
        self.dobre(1, 'xz-ab')
        self.nadpisana()
        po = self.meta()
        self.assertEqual((po['last_retention_date'], po['last_brief_date'], po['last_brief_until']),
                         ('2026-12-03', '2026-12-04', '2026-12-04T19:45:00Z'))
        self.assertEqual(po['prev_store']['cursors']['last_retention_date'], '2026-12-03')
        self.assertEqual(po['prev_store']['data_at'], przed['prev_store']['data_at'])

    def staje(self, powod, uklad='xz-ab', minuty=13):
        przed = dict(self.bramka.store)
        self.bramka.zapisy.clear()
        zebrane = self.numer
        kod, out, tekst = self.cykl(uklad, minuty=minuty)
        self.assertEqual((kod, self.bramka.zapisy, self.numer), (3, [], zebrane), tekst)
        self.assertIn('nic nie zapisuję', out['error'])
        self.assertIn(powod, out['error'])
        self.assertEqual(self.bramka.store, przed)

    def test_opoznienie_magazynu_to_nie_uszkodzenie(self):
        """Meta sprzed chwili, a część jeszcze dawna: to samo po chwili jest całe, więc niczego nie wolno porzucić."""
        self.uszkodz()
        self.staje('z opóźnieniem', minuty=9)
        kod, out, tekst = self.cykl('xz-ab', minuty=1)          # 600 s po zapisie mety
        self.assertEqual((kod, 'fell_back' in out), (0, True), tekst)
        self.nadpisana()

    def test_cala_po_czekaniu_zostaje(self):
        """Długa wysyłka: meta ma już ponad 10 minut, a magazyn pokazuje jeszcze dawną część. Po czekaniu widać, że bieżąca jest cała."""
        self.dobre(3, 'xz-ab')
        czesc = dbstore.part_key('B' if self.meta()['store']['slot'] == 'A' else 'A', 0)
        dawna = self.bramka.store[czesc]

        def wolno(chwila, metoda, klucz):
            if (chwila, metoda, klucz) == ('przed', 'PUT', czesc):
                self.teraz += timedelta(minutes=11)
        self.wtraca = wolno
        self.dobre(1, 'xz-ab')
        self.wtraca, obowiazuje = None, dict(self.bramka.store)
        self.bramka.widok = {czesc: itertools.repeat(dawna)}
        self.bramka.zapisy.clear()
        with mock.patch.object(dbstore, 'KV_VISIBLE_AFTER', 120), \
                mock.patch.object(time, 'sleep', side_effect=lambda _s: self.bramka.widok.clear()):
            kod, out, tekst = self.cykl('xz-ab', minuty=0)
        self.assertEqual((kod, self.bramka.zapisy, self.bramka.store), (4, [], obowiazuje), tekst)
        self.assertIn('widoczna w całości', out['error'])
        self.assertNotIn('fell_back', self.dobre(1, 'xz-ab'))

    def test_brak_czasu_poprzedniej_liczy_sie_z_bazy(self):
        self.uszkodz()
        poprzednia = self.meta()['prev_store']
        czas = poprzednia.pop('data_at')
        self.zmien_mete(prev_store=poprzednia)
        self.dobre(1, 'xz-ab')
        self.nadpisana()
        self.assertEqual(self.meta()['prev_store']['data_at'], czas)
        self.bramka.store.clear()
        self.uszkodz()
        self.zmien_mete(prev_store={k: v for k, v in self.meta()['prev_store'].items() if k != 'data_at'}, last_brief_until=self.meta()['at'])
        self.staje('decyzja właściciela')

    def test_produkcja_nie_przyjmuje_danych_probnych(self):
        """Baza testowa w miejscu poprzedniej: na magazynie w sieci odmowa jak przy zwykłym zapisie."""
        self.uszkodz()
        plik = self.tmp / 'probna.sqlite3'
        plik.write_bytes(self.baza('prev'))
        with contextlib.closing(sqlite3.connect(plik)) as con, con:
            con.execute("UPDATE meta SET value='TEST_FIXTURE' WHERE key='data_nature'")
        self.podstaw_poprzednia(plik.read_bytes())
        self.staje('TEST_FIXTURE')

    def podstaw_poprzednia(self, raw):
        store, parts = dbstore.manifest(self.meta()['prev_store']['slot'], [dbstore.compress(raw, 'xz')])
        self.bramka.store.update(parts)
        self.zmien_mete(prev_store={**self.meta()['prev_store'], **store, 'sha256': dbstore.sha(raw), 'bytes': len(raw)})

    def test_decyduje_czlowiek(self):
        def wydanie():
            self.zmien_mete(last_brief_until=self.meta()['at'])

        def bez_poprzedniej():
            self.zmien_mete(prev_store=None)

        def poprzednia_tez():
            self.bramka.store[dbstore.part_key(self.meta()['prev_store']['slot'], 0)] = b'x'

        def ten_sam_slot():
            self.zmien_mete(prev_store={**self.meta()['store'], 'generation': 1, 'sha256': 'a' * 64, 'bytes': 1, 'data_at': None})

        def obca_baza():
            self.podstaw_poprzednia(self.baza('prev').replace(b'REAL_PUBLIC_SOURCES', b'CUDZE_PUBLIC_SOURCE'))
        for nazwa, zmien, powod in (
                ('wydanie obejmuje nowsze dane', wydanie, 'decyzja właściciela'), ('brak poprzedniej', bez_poprzedniej, 'brak poprzedniej'),
                ('poprzednia też uszkodzona', poprzednia_tez, 'niezgodna z manifestem'), ('jeden slot', ten_sam_slot, 'slotach A i B'),
                ('to nie baza GI', obca_baza, 'charakter danych'), ('czas zapisu nieczytelny', lambda: self.zmien_mete(at='wczoraj'), 'czas'),
                ('czas zapisu bez strefy', lambda: self.zmien_mete(at='2026-12-05T10:00:00'), 'czas'),
                ('czasu zapisu brak', lambda: self.zmien_mete(at=None), 'czas'),
                ('czas zapisu to liczba', lambda: self.zmien_mete(at=5), 'czas'),
                ('meta z przyszłości', lambda: self.zmien_mete(at='2027-01-01T00:00:00Z'), 'z opóźnieniem'),
                ('czas wydania nieczytelny', lambda: self.zmien_mete(last_brief_until='wczoraj'), 'czas'),
                ('zostały generacje xz-gen', lambda: self.zmien_mete(retired=[]), 'xz-gen'),
                ('trzecia generacja', lambda: self.zmien_mete(third_store={}), 'xz-gen'),
                ('odtworzona przez człowieka', lambda: self.zmien_mete(restored_generation=1), 'odtworzył człowiek'),
                ('odtworzona z pliku', lambda: self.zmien_mete(restored_from='file'), 'odtworzył człowiek')):
            with self.subTest(nazwa):
                self.bramka.store.clear()
                self.uszkodz()
                zmien()
                self.staje(powod)
        for uklad in ('xz-gen', 'gzip-legacy'):
            with self.subTest(uklad=uklad):
                self.bramka.store.clear()
                self.uszkodz()
                self.staje(uklad, uklad)

    def test_meta_zmieniona_w_trakcie(self):
        self.uszkodz()
        meta = self.bramka.store[META]
        self.bramka.widok[META] = itertools.chain([meta] * 5, itertools.repeat(meta + b' '))     # 4 próby odczytu, potem powrót
        self.staje('meta zmieniła się')

    def test_nieudany_przebieg_niczego_nie_przesadza(self):
        """Bez nowych danych nie ma zapisu: następny cykl sprawdza i wraca tak samo."""
        self.uszkodz()
        przed = dict(self.bramka.store)
        with mock.patch.object(cycle, 'gi', return_value=mock.Mock(returncode=1, stdout='[]', stderr='')):
            kod, out, tekst = self.cykl('xz-ab')
        self.assertEqual((kod, out['kv_written'], self.bramka.store), (1, 0, przed), tekst)
        self.assertIn('fell_back', self.dobre(1, 'xz-ab'))
        self.nadpisana()

    def test_odmowa_miejsca_nie_nazywa_danych_calymi(self):
        """Ani cykl, ani publiczne zgłoszenie alarmu magazynu, które powstaje z jego podsumowania."""
        self.uszkodz()
        numer, zapisana, watch = self.meta()['generation'], self.meta()['at'], load_tool('gi_dispatcher_watch')
        with mock.patch.object(dbstore, 'stage_xz', side_effect=dbstore.TooLarge('próba')):
            for _ in range(2):          # sama odmowa i cykl, który przy niej czeka
                kod, _out, tekst = self.cykl('xz-ab')
                self.assertEqual(kod, 7, tekst)
                self.assertNotIn('dane są całe', tekst)
                self.assertIn(f'generacja {numer} z {zapisana}. Jest uszkodzona, cała jest poprzednia ({numer - 1})', tekst)
                github = mock.Mock()
                github.jobs.return_value = [{'name': 'cycle', 'id': 1}]
                github.job_log.return_value = '\n'.join(f'2026-12-24T03:00:00.0000000Z {x}' for x in tekst.splitlines())
                przebieg = {'id': 7, 'status': 'completed', 'conclusion': 'failure', 'created_at': '2026-12-24T03:00:00Z'}
                alarm, = watch.evaluate_storage(github, [przebieg], datetime.fromisoformat('2026-12-24T04:00:00+00:00'))['alarms']
                self.assertIn(f'generacja {numer} jest uszkodzona, cała jest poprzednia ({numer - 1})', alarm['detail'])


class DwajPiszacy(r49.Magazyn):
    """Drugi zapisuje już po ostatnim sprawdzeniu mety. Sloty A/B tego nie wykluczą, ale strata ma być nazwana i naprawiona."""

    def test_nadpisana_baza_jest_zgloszona_a_nastepny_cykl_wraca(self):
        self.dobre(3, 'xz-ab')
        numer, dobra = self.meta()['generation'], self.baza()
        slot = 'B' if self.meta()['store']['slot'] == 'A' else 'A'

        def drugi(chwila, metoda, klucz):
            if (chwila, metoda, klucz) == ('przed', 'PUT', dbstore.part_key(slot, 0)):
                self.wtraca = None
                self.dobre(1, 'xz-ab', minuty=0, komputer='b')
        self.wtraca = drugi
        kod, out, tekst = self.cykl('xz-ab')
        self.assertEqual((kod, self.meta()['generation']), (4, numer + 1), tekst)
        self.assertIn('nadpisana', out['error'])
        self.assertNotIn('nienaruszona', out['error'])
        self.bramka.bledy.clear()
        self.zepsuta()
        out = self.dobre(1, 'xz-ab')
        self.assertEqual((out['fell_back'], self.generacje(), self.baza('prev')),
                         ({'damaged': numer + 1, 'to': numer}, [numer + 2, numer], dobra))
        self.bramka.bledy.clear()

    def zepsuta(self):
        with self.assertRaises(dbstore.Inconsistent):
            self.baza()

    def test_gzip_nadpisana_cudza_baza(self):
        self.dobre(3, 'gzip-legacy')

        def drugi(chwila, metoda, klucz):
            if (chwila, metoda, klucz) == ('przed', 'PUT', dbstore.LEGACY_DB):
                self.wtraca = None
                self.dobre(1, 'gzip-legacy', minuty=0, komputer='b')
        self.wtraca = drugi
        kod, out, tekst = self.cykl('gzip-legacy')
        self.assertEqual(kod, 4, tekst)
        self.zepsuta()
        self.assertIn('nadpisana', out['error'])

    def test_gzip_stara_meta_po_odmowie(self):
        """Według starej mety cykl przywraca swoją bazę startową, a obowiązuje już inna: tego komunikat nie może nazwać całością."""
        self.dobre(3, 'gzip-legacy')
        stara = {k: self.bramka.store[k] for k in (META, dbstore.LEGACY_DB)}
        self.dobre(1, 'gzip-legacy')
        self.bramka.widok = {k: itertools.repeat(v) for k, v in stara.items()}
        kod, out, tekst = self.cykl('gzip-legacy', minuty=1)
        self.bramka.widok = {}
        self.assertEqual(kod, 4, tekst)
        self.zepsuta()
        self.assertIn('nie wiadomo', out['error'])

    def test_drugi_zapisal_po_naszych_czesciach(self):
        """Nadpisał je z powrotem swoimi, więc jego baza jest cała i komunikat tak mówi."""
        for uklad in ('xz-ab', 'gzip-legacy'):
            with self.subTest(uklad=uklad):
                self.bramka.store.clear()
                self.dobre(3, uklad)
                przed = dict(self.bramka.store)
                self.dobre(1, uklad, komputer='b')
                po_drugim = dict(self.bramka.store)
                self.bramka.store.clear()
                self.bramka.store.update(przed)

                def drugi(chwila, metoda, klucz):
                    if (chwila, metoda, klucz) == ('przed', 'PUT', META):
                        self.wtraca = None
                        self.bramka.store.update(po_drugim)
                self.wtraca = drugi
                kod, out, tekst = self.cykl(uklad)
                self.assertEqual(kod, 4, tekst)
                self.baza()
                self.assertIn('nienaruszona', out['error'])

    def test_odczyt_po_konflikcie_zawodzi(self):
        self.dobre(3, 'xz-ab')
        current, get = self.meta(), mock.Mock(side_effect=KVError('odczyt'))
        klucz = current['store']['parts'][0]['key']
        nowa = {'sha256': 'n', 'generation': current['generation'] - 1}
        self.assertIn('nie wiadomo', cycle.conflict_effect(get, current, current['generation'] - 2, nowa, [klucz]))
        self.assertIn('nienaruszona', cycle.conflict_effect(get, current, current['generation'] - 2, nowa, ['gi/db/inny/0.xz']))

    def test_komunikat_sprawdza_te_baze_o_ktorej_mowi(self):
        """Magazyn po odmowie pokazał nową metę, a zaraz potem znów dawną, z jej całą bazą w drugim slocie."""
        self.dobre(2, 'xz-ab')
        dawna = self.bramka.store[META]
        self.dobre(1, 'xz-ab')
        current, magazyn = self.meta(), {**self.bramka.store, META: dawna}
        klucz = current['store']['parts'][0]['key']
        nowa = {'sha256': 'n', 'generation': current['generation'] - 1}
        magazyn[klucz] = b'nadpisane'
        self.assertIn('nadpisana', cycle.conflict_effect(magazyn.get, current, current['generation'] - 2, nowa, [klucz]))

    def test_gzip_zmiana_samej_mety(self):
        """Obca meta opisuje nadal bazę startową: cykl ją przywraca, więc nic nie zginęło."""
        self.dobre(3, 'gzip-legacy')

        def drugi(chwila, metoda, klucz):
            if (chwila, metoda, klucz) == ('przed', 'PUT', META):
                self.wtraca = None
                self.bramka.store[META] = json.dumps({**self.meta(), 'generation': 9}).encode()
        self.wtraca = drugi
        kod, out, tekst = self.cykl('gzip-legacy')
        self.assertEqual(kod, 4, tekst)
        self.baza()
        self.assertIn('nienaruszona', out['error'])

    def test_stara_meta_po_odmowie(self):
        """24 XII: warunek zapisu widział nową metę, a odczyt po odmowie jeszcze starą. Baza była nadpisana."""
        self.dobre(3, 'xz-ab')
        stara = self.bramka.store[META]
        self.dobre(1, 'xz-ab')
        self.bramka.widok = {META: itertools.repeat(stara)}         # czekanie za krótkie: magazyn wciąż pokazuje dawny stan
        kod, out, tekst = self.cykl('xz-ab', minuty=1)
        self.bramka.widok = {}
        self.assertEqual(kod, 4, tekst)
        self.zepsuta()
        self.assertIn('nie wiadomo', out['error'])
        self.bramka.bledy.clear()

    def test_nieczytelna_meta_po_odmowie(self):
        nowa = {'generation': 5, 'sha256': 'a' * 64}
        for current in (None, {'generation': 9, 'sha256': 'b' * 64, 'store': {}}):
            with self.subTest(current=current):
                self.assertIn('nie wiadomo', cycle.conflict_effect({}.get, current, 4, nowa, ['gi/db/A/0.xz']))

    def test_wlasna_meta_po_zgubionym_potwierdzeniu(self):
        """Odpowiedź na zapis mety ginie, ponowienie dostaje odmowę, a odczyt zwrotny pokazuje raz jeszcze starą. Zapis się udał."""
        self.dobre(3, 'xz-ab')
        stara, razy = self.bramka.store[META], itertools.count()

        def zrywa(*zadanie):
            if zadanie != ('po', 'PUT', META) or next(razy):
                return False
            self.bramka.widok[META] = iter([stara])
            return True
        self.bramka.zrywa = zrywa
        kod, out, tekst = self.cykl('xz-ab')
        self.assertEqual(kod, 4, tekst)
        self.assertIn(str(self.numer), r49.przebiegi(self.baza()))
        self.assertIn('zapis się udał', out['error'])

    def test_zwykly_konflikt_nie_rusza_bazy(self):
        """Ktoś zmienił samą metę albo wrócił do poprzedniej: jego baza leży w innym slocie niż części tego cyklu."""
        self.dobre(3, 'xz-ab')

        def drugi(chwila, metoda, klucz):
            if (chwila, metoda, klucz) == ('przed', 'PUT', META):
                self.wtraca = None
                self.bramka.store[META] = json.dumps({**self.meta(), 'generation': 9}).encode()
        self.wtraca = drugi
        kod, out, tekst = self.cykl('xz-ab')
        self.assertEqual(kod, 4, tekst)
        self.assertIn('nienaruszona', out['error'])
        self.baza()


if __name__ == '__main__':
    unittest.main()
