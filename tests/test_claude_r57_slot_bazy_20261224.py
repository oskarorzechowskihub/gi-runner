"""V51 R57: cykl ruszony zaraz po poprzednim widział jeszcze starą metę i nadpisał slot z nową bazą (24 XII 2026, 02:54 UTC).

Meta wskazywała potem bazę, której już nie było, więc każdy następny cykl stawał z kodem 3. Dwie części poprawki:
- nic nie jest nadpisywane, zanim magazyn na pewno pokaże zapis poprzedniego cyklu (cycle.KV_VISIBLE_AFTER);
- gdy bieżąca baza jest trwale uszkodzona, a poprzednia w drugim slocie cała, cykl pracuje dalej na poprzedniej
  (dbstore.fall_back) na tych samych warunkach co ręczne restore-prev.
Prawdziwy cykl i klient KV na bramce w pamięci z testów R49; zegar i czekanie podstawione, bez sieci i prawdziwych danych.
python -m unittest tests.test_claude_r57_slot_bazy_20261224 -v"""
import itertools, json, sys, time, unittest
from pathlib import Path
from unittest import mock

TESTY = Path(__file__).resolve().parent
sys.path[:0] = [str(TESTY.parent), str(TESTY)]
from runner import cycle, dbstore  # noqa: E402
import test_claude_r49_generacje_20261223 as r49  # noqa: E402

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
        with mock.patch.object(cycle, 'KV_VISIBLE_AFTER', 120), mock.patch.object(time, 'sleep', side_effect=czekaj):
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

    def test_bez_zbednego_czekania(self):
        """Cykl, który trwał dłużej, i cykl na folderze (jeden komputer, bez opóźnień) nie czekają."""
        with mock.patch.object(time, 'sleep', side_effect=self.przerwy.append):
            self.dobre(2, 'xz-ab')
            with mock.patch.object(cycle, 'KV_VISIBLE_AFTER', 120):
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
            raw = self.baza('prev').replace(b'REAL_PUBLIC_SOURCES', b'CUDZE_PUBLIC_SOURCE')
            store, parts = dbstore.manifest(self.meta()['prev_store']['slot'], [dbstore.compress(raw, 'xz')])
            self.bramka.store.update(parts)
            self.zmien_mete(prev_store={**self.meta()['prev_store'], **store, 'sha256': dbstore.sha(raw), 'bytes': len(raw)})
        for nazwa, zmien, powod in (
                ('wydanie obejmuje nowsze dane', wydanie, 'decyzja właściciela'), ('brak poprzedniej', bez_poprzedniej, 'brak poprzedniej'),
                ('poprzednia też uszkodzona', poprzednia_tez, 'niezgodna z manifestem'), ('jeden slot', ten_sam_slot, 'slotach A i B'),
                ('to nie baza GI', obca_baza, 'charakter danych'), ('czas zapisu nieczytelny', lambda: self.zmien_mete(at='wczoraj'), 'czas'),
                ('zostały generacje xz-gen', lambda: self.zmien_mete(retired=[]), 'xz-gen')):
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
        self.uszkodz()
        with mock.patch.object(dbstore, 'stage_xz', side_effect=dbstore.TooLarge('próba')):
            for _ in range(2):          # sama odmowa i cykl, który przy niej czeka
                kod, _out, tekst = self.cykl('xz-ab')
                self.assertEqual(kod, 7, tekst)
                self.assertNotIn('dane są całe', tekst)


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
        with self.assertRaises(dbstore.Inconsistent):
            self.baza()
        out = self.dobre(1, 'xz-ab')
        self.assertEqual((out['fell_back'], self.generacje(), self.baza('prev')),
                         ({'damaged': numer + 1, 'to': numer}, [numer + 2, numer], dobra))
        self.bramka.bledy.clear()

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
