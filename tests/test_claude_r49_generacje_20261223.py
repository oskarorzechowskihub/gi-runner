"""V51 GI-015, GI-016, IND-009: układ xz-gen (runner.generations, GI_DB_LAYOUT=xz-gen) na osobnym, syntetycznym magazynie.

Prawdziwy cykl i prawdziwy klient KV łączą się przez pętlę zwrotną z bramką w pamięci, która po każdej zmianie pilnuje zasad:
nazwa generacji nigdy nie dostaje innych bajtów, nie znika nic, co wymienia obowiązująca meta, a meta wskazuje tylko całą bazę.
Próby: przerwanie po każdej zmianie w magazynie (także zabity proces), dwaj piszący, opóźniona widoczność, uszkodzone części,
doba 112 cykli z licznikiem operacji, przejście A/B → xz-gen → A/B ze starym czytelnikiem, odzyskanie trzeciej generacji, gdy
dwie nowsze są zepsute. Zegar podstawiony, bez sieci, produkcji i prawdziwych danych.
python -m unittest tests.test_claude_r49_generacje_20261223 -v"""
import contextlib, functools, hashlib, io, itertools, json, lzma, os, re, shlex, sqlite3, subprocess, sys, tempfile, threading, time
import unittest
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError

TESTY = Path(__file__).resolve().parent
sys.path[:0] = [str(TESTY.parent), str(TESTY)]
from runner import cycle, dbstore, generations, retention  # noqa: E402
from runner.kv import KV, Conflict, KVError  # noqa: E402
from gi_sources.store import SourceStore  # noqa: E402
from test_claude_r31_kv_transport import Server, _response  # noqa: E402
from test_dbstore import cli_run_output, load_tool  # noqa: E402

META, SPIS, NOTATKA, POLA = dbstore.META, dbstore.PENDING, dbstore.REFUSAL_KEY, tuple(dbstore.POINTED.values())
STAGE = dbstore.stage_xz


class Smierc(BaseException):
    """Proces znika w tym miejscu: nie zatrzyma tego `except KVError` ani `except Exception`."""


class Bramka(Server):
    """Magazyn w pamięci za umową pośrednika KV: GET, PUT i DELETE, a warunek If-Generation tylko na mecie (odczyt, porównanie,
    zapis — nieatomowo). Złamane zasady układu trafiają do `bledy`."""

    def __init__(self):
        self.zadania, self.zapisy, self.bledy, self.nazwy = [], [], [], {}
        self.odmawia = lambda metoda, klucz: None      # kod odpowiedzi zamiast wykonania
        self.zmienia = lambda klucz, dane: dane        # uszkodzenie wartości przy zapisie
        self.zrywa = lambda chwila, metoda, klucz: False    # koniec połączenia bez odpowiedzi, przed wykonaniem albo po nim
        self.widok = {}                                # klucz → kolejne odpowiedzi z nieświeżego odczytu, potem już prawda
        self.zgoda = False                             # warunek liczony z nieświeżego odczytu: przechodzi mimo nowszej mety
        super().__init__([self.obsluz])

    def obsluz(self, conn, line, headers, body, _store):
        metoda, sciezka = line.split(' ')[:2]
        klucz = sciezka.split('/v/', 1)[1]
        if self.zrywa('przed', metoda, klucz):
            return
        kod, dane = self.wykonaj(metoda, klucz, headers.get('if-generation'), body)
        self.zadania.append((metoda, klucz, kod))
        if not self.zrywa('po', metoda, klucz):
            conn.sendall(_response(kod, dane))

    def wykonaj(self, metoda, klucz, warunek, dane):
        if metoda == 'PUT':
            self.zapisy.append((klucz, warunek, dane))
        odmowa = self.odmawia(metoda, klucz)
        if odmowa:
            return odmowa, b''
        if metoda == 'GET':
            dane = next(self.widok.get(klucz, iter(())), self.store.get(klucz))
            return (404, b'') if dane is None else (200, dane)
        try:
            meta = json.loads(self.store.get(META, b'{}'))
        except ValueError:
            meta = None
        if metoda == 'DELETE':
            if klucz in wymieniane(meta) or not klucz.startswith('gi/db/g/'):
                self.bledy.append(f'usunięte z tego, co obowiązuje: {klucz}')
            self.store.pop(klucz, None)
            return 204, b''
        if warunek is not None and meta is None:            # warunku nie da się policzyć z nieczytelnej mety
            return 500, b''
        if warunek is not None and warunek != str(meta.get('generation', 0)) and not self.zgoda:
            return 409, b''
        meta = meta or {}
        if klucz in wymieniane(meta, ('store',)):
            self.bledy.append(f'nadpisana część bieżącej generacji: {klucz}')
        if klucz.startswith('gi/db/g/') and klucz != SPIS and self.nazwy.setdefault(klucz, dane) != dane:
            self.bledy.append(f'druga treść pod nazwą generacji: {klucz}')
        self.store[klucz] = self.zmienia(klucz, dane)
        if klucz == META:
            try:
                dbstore.read_db(self.store.get, json.loads(dane))
            except dbstore.Inconsistent as e:
                self.bledy.append(f'meta wskazuje niecałą bazę: {e}')
        return 204, b''


def wymieniane(meta, pola=POLA):
    """Klucze części generacji, które wymienia meta."""
    return {p['key'] for pole in pola for p in (meta.get(pole) or {}).get('parts', ())}


def przebiegi(raw):
    """Przebiegi zapisane w bazie: po nich widać, które cykle ją zbudowały."""
    with tempfile.TemporaryDirectory() as t:
        plik = Path(t) / 'baza.sqlite3'
        plik.write_bytes(raw)
        with contextlib.closing(sqlite3.connect(plik)) as con:
            return {x for x, in con.execute('SELECT run_id FROM runs')}


def dopisz_przebieg(numer, czas):
    """Zastępuje `python -m gi_sources run --due`: jeden przebieg źródła w bazie o prawdziwym schemacie."""
    if not cycle.DB.exists():
        SourceStore(cycle.DB).close()
    with contextlib.closing(sqlite3.connect(cycle.DB)) as con, con:
        con.execute('PRAGMA synchronous=OFF')       # próby nie czekają na dysk; trwałość lokalnego pliku nie jest tu badana
        con.execute("INSERT INTO runs (run_id, source_id, trigger, correlation_id, started_at, finished_at, status, app_version, "
                    "parser_version) VALUES (?, 'test-source', 'test', 'c', ?, ?, 'OK', 't', 't')", (numer, czas, czas))
    return subprocess.CompletedProcess([], 0, stdout=cli_run_output(1), stderr='')


def czesci(ile):
    """stage_xz dający zawsze `ile` części — jak baza, która urosła ponad PART_BYTES."""
    def stage(raw, meta, **kw):
        razem = STAGE(raw, meta, **kw)[0]['stored_bytes']
        return STAGE(raw, meta, **kw, part_bytes=-(-razem // ile), max_parts=ile)
    return stage


def stary_czytelnik(get):
    """Zamrożony czytelnik sprzed tej zmiany (gi-db/2, sloty A i B): baza albo None, gdy odmawia."""
    meta = json.loads(get(META))
    store = meta['store']
    if store['format'] != 'gi-db/2' or store['encoding'] != 'xz' or store['slot'] not in ('A', 'B'):
        return None
    dane = [get(f"gi/db/{store['slot']}/{i}.xz") for i in range(len(store['parts']))]
    if [hashlib.sha256(x or b'').hexdigest() for x in dane] != [p['sha256'] for p in store['parts']]:
        return None
    raw = lzma.decompress(b''.join(dane))
    return raw if hashlib.sha256(raw).hexdigest() == meta['sha256'] else None


class Magazyn(unittest.TestCase):
    CZESCI, PRESET = 2, 0       # preset 0: ta sama baza, krótsze próby

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp, self.bramka = Path(tmp.name), Bramka()
        self.addCleanup(lambda: self.bramka.close())
        self.teraz, self.numer, self.ostatni, self.wtraca = datetime(2026, 12, 5, 10, 0, tzinfo=timezone.utc), 0, {}, None
        self.siec = urllib.request.build_opener(urllib.request.ProxyHandler({})).open
        gmtime, zegar, pakuj = time.gmtime, cycle.brief_clock, functools.lru_cache(4)(dbstore.compress)
        env = {'GI_BRIEF': '0', 'GI_CONSISTENCY_WAIT': '0', 'GI_BOOTSTRAP': '1', 'GI_CYCLE_LOCAL_WRITER': '1', 'GI_CYCLE_PAUSED': '1'}
        for p in (mock.patch.dict(os.environ, env),
                  mock.patch.object(KV, 'from_env', side_effect=self.polacz),
                  mock.patch.object(cycle, 'gi', side_effect=self.zbierz),
                  mock.patch.object(cycle, 'brief_clock', side_effect=lambda: zegar(self.teraz)),
                  mock.patch.object(time, 'gmtime', side_effect=lambda s=None: gmtime(self.teraz.timestamp() if s is None else s)),
                  mock.patch.object(generations, 'READBACK_WAITS', (0, 0, 0)),
                  mock.patch.object(dbstore, 'KV_VISIBLE_AFTER', 0),
                  mock.patch.object(dbstore, 'stage_xz', side_effect=czesci(self.CZESCI)),
                  mock.patch.object(dbstore, 'compress', side_effect=lambda raw, kodowanie, preset=6: pakuj(
                      raw, kodowanie, preset if self.PRESET is None else self.PRESET)),
                  mock.patch.object(dbstore, 'writers_stopped', return_value=(True, {'state': 'disabled_manually'}))):
            p.start()
            self.addCleanup(p.stop)
        for zmienna in ('KV_MOCK_DIR', 'GI_DB_COMPACT', 'GI_DB_RETENTION', 'GI_BRIEF_LAYOUT'):
            os.environ.pop(zmienna, None)

    def tearDown(self):
        self.assertEqual(self.bramka.bledy, [], 'zasady układu')

    def polacz(self, **kw):
        if os.environ.get('KV_MOCK_DIR'):
            return KV(mock=os.environ['KV_MOCK_DIR'], **kw)
        return KV(self.bramka.url, 'fixture', sleep=lambda _s: None, opener=self.wyslij, **kw)

    def wyslij(self, zadanie, timeout):
        """Jedyna droga cyklu do magazynu. `wtraca(chwila, metoda, klucz)` działa tuż przed żądaniem i zaraz po jego wykonaniu."""
        wtraca, opis = self.wtraca or (lambda *_: None), (zadanie.get_method(), zadanie.full_url.split('/v/', 1)[1])
        wtraca('przed', *opis)
        try:
            odpowiedz, blad = self.siec(zadanie, timeout=timeout), None
        except HTTPError as e:
            odpowiedz = blad = e
        try:
            wtraca('po', *opis)
        except BaseException:
            odpowiedz.close()
            raise
        if blad:
            raise blad
        return odpowiedz

    def zbierz(self, *args, timeout=0):
        if args[0] == 'brief':
            okno = {'since': args[args.index('--since') + 1], 'until': self.teraz.strftime('%Y-%m-%dT%H:%M:%SZ')}
            pliki = {'json': self.tmp / 'pakiet.json', 'markdown': self.tmp / 'pakiet.md'}
            pliki['json'].write_text(json.dumps({'window': okno}), encoding='utf-8')
            pliki['markdown'].write_text('# Pakiet próbny\n', encoding='utf-8')
            return subprocess.CompletedProcess(args, 0, stdout=json.dumps({k: str(v) for k, v in pliki.items()}), stderr='')
        self.numer += 1
        self.ostatni[cycle.DATA.name] = str(self.numer)
        return dopisz_przebieg(str(self.numer), self.teraz.strftime('%Y-%m-%dT%H:%M:%SZ'))

    def cykl(self, uklad='xz-gen', minuty=13, komputer='a', **env):
        """Jeden cykl o `minuty` później: (kod, ostatni wiersz JSON, całe wyjście)."""
        self.teraz += timedelta(minutes=minuty)
        katalog, wyjscie = self.tmp / komputer, io.StringIO()
        with mock.patch.multiple(cycle, DATA=katalog, DB=katalog / 'gi_sources.sqlite3'), \
                mock.patch.dict(os.environ, {'GI_DB_LAYOUT': uklad, **env}), contextlib.redirect_stdout(wyjscie):
            try:
                kod = cycle.main()
            except KVError as e:            # cycle.cli: komunikat i kod 1
                kod = f'magazyn KV: {e}'
        wiersze = [x for x in wyjscie.getvalue().splitlines() if x.startswith('{')]
        return kod, json.loads(wiersze[-1]) if wiersze else {}, wyjscie.getvalue()

    def dobre(self, ile, uklad='xz-gen', **kw):
        """`ile` kolejnych cykli, każdy udany; wynik ostatniego."""
        for _ in range(ile):
            kod, out, tekst = self.cykl(uklad, **kw)
            self.assertEqual(kod, 0, tekst)
        return out

    def przerwany(self, uklad='xz-gen', zmiana=2, **kw):
        """Cykl, który znika zaraz po swojej `zmiana`-tej zmianie w magazynie."""
        licznik = itertools.count(1)

        def wtraca(chwila, metoda, _klucz):
            if chwila == 'po' and metoda != 'GET' and next(licznik) == zmiana:
                raise Smierc
        self.wtraca = wtraca
        with self.assertRaises(Smierc):
            self.cykl(uklad, **kw)
        self.wtraca = None

    def meta(self):
        return json.loads(self.bramka.store[META])

    def baza(self, ktora='current'):
        """Baza wskazana przez metę, prosto z magazynu; Inconsistent, gdy nie ma jej w całości."""
        return dbstore.read_db(self.bramka.store.get, dbstore.pointed(self.meta(), ktora))

    def generacje(self):
        """Numery generacji wymienionych w mecie (bieżąca, poprzednia, trzecia), każda odczytana w całości."""
        return [dbstore.sha(self.baza(k)) and dbstore.pointed(self.meta(), k)['generation']
                for k, pole in dbstore.POINTED.items() if pole in self.meta()]

    def smieci(self):
        """Klucze g/ i wpisy spisu, których meta nie wymienia ani jako generacji, ani na liście do usunięcia."""
        meta = self.meta()
        znane = {dbstore.part_key(e['slot'], i) for e in meta.get('retired', ()) for i in range(e['parts'])} | wymieniane(meta) | {SPIS}
        spis = json.loads(self.bramka.store.get(SPIS, b'{"writes": []}'))['writes']
        klucze = {k for k in self.bramka.store if k.startswith('gi/db/g/')} | {dbstore.part_key(e['slot'], 0) for e in spis}
        return sorted(klucze - znane)

    def stan(self):
        return dict(self.bramka.store), dict(self.bramka.nazwy), self.teraz

    def wroc(self, stan):
        self.bramka.store, self.bramka.nazwy, self.teraz = dict(stan[0]), dict(stan[1]), stan[2]


class Przerwanie(Magazyn):
    """GI-015 „odzyskanie po przerwaniu”: proces znika zaraz po każdej kolejnej zmianie w magazynie, jaką robi cykl."""

    def po_kazdej_zmianie(self, uklad='xz-gen', dalej=1):
        """Najbliższy cykl przerwany po pierwszej, drugiej… ostatniej swojej zmianie. Za każdym razem to, co obowiązuje, jest całe,
        następny cykl idzie dalej, a po dwóch godzinach i `dalej` cyklach nie zostaje nic zbędnego. Kończy stanem po zwykłym cyklu."""
        start = self.stan()
        self.bramka.zadania.clear()
        self.dobre(1, uklad)
        zmiany, koniec = [(m, k) for m, k, _ in self.bramka.zadania if m != 'GET'], self.stan()
        for nr, zmiana in enumerate(zmiany, 1):
            with self.subTest(uklad=uklad, nr=nr, po=zmiana):
                self.wroc(start)
                przed = self.meta()
                self.przerwany(uklad, nr)
                self.assertEqual(self.meta() != przed, nr == len(zmiany), 'meta zmienia się ostatnia')
                for ktora, pole in dbstore.POINTED.items():
                    if pole in self.meta() and (uklad == 'xz-gen' or ktora == 'current' or self.meta()[pole]['slot'] not in 'AB'):
                        self.baza(ktora)
                zapisane = przebiegi(self.baza())
                self.dobre(1, uklad)
                self.assertLess(zapisane, przebiegi(self.baza()), 'następny cykl buduje na tym, co obowiązywało')
                self.dobre(1, uklad, minuty=120)
                self.dobre(dalej, uklad)
                self.assertEqual(self.smieci(), [])
        self.wroc(koniec)
        return zmiany

    def test_przy_wlaczaniu(self):
        self.dobre(3, 'xz-ab')
        zmiany = self.po_kazdej_zmianie()
        self.assertEqual([m for m, _ in zmiany], ['DELETE'] + ['PUT'] * 4, 'próba usuwania, spis, dwie części, meta')
        self.po_kazdej_zmianie()
        self.assertEqual({m['slot'] for m in (self.meta()['prev_store'], self.meta()['third_store'])} - {'A', 'B'},
                         {self.meta()['prev_store']['slot']}, 'trzecia: jeszcze generacja ze slotu A/B')

    def test_w_zwyklym_cyklu_i_przy_sprzataniu_sieroty(self):
        self.dobre(3, 'xz-ab'); self.dobre(4)
        self.przerwany()                                    # sierota: spis i pierwsza część
        self.teraz += timedelta(hours=2)
        zmiany = self.po_kazdej_zmianie()                   # sierota przechodzi na listę do usunięcia
        self.assertEqual([m for m, _ in zmiany], ['PUT'] * 3 + ['DELETE'] * 2 + ['PUT'])
        self.assertEqual(len(self.meta()['retired']), 2)
        zmiany = self.po_kazdej_zmianie()                   # i znika razem ze zwykłą zbędną generacją
        self.assertEqual([m for m, _ in zmiany], ['PUT'] * 3 + ['DELETE'] * 4 + ['PUT'])
        self.assertEqual(self.smieci(), [])

    def test_przy_wylaczaniu(self):
        self.dobre(3, 'xz-ab'); self.dobre(4)
        self.przerwany()
        for _ in range(4):
            self.teraz += timedelta(minutes=30)             # drugi cykl uznaje sierotę, trzeci ją usuwa, czwarty zostaje samo A/B
            self.po_kazdej_zmianie('xz-ab', dalej=4)
        self.assertNotIn('retired', self.meta())
        self.assertEqual([k for k in self.bramka.store if k.startswith('gi/db/g/')], [])

    def test_zabity_prawdziwy_proces(self):
        """Osobny proces z własnym KV.from_env, zabity przez system: po spisie, przed drugą częścią i po mecie."""
        self.dobre(3, 'xz-ab'); self.dobre(3)
        for chwila, koniec in (('po', SPIS), ('przed', '/1.xz'), ('po', META)):
            with self.subTest(chwila=chwila, zadanie=koniec):
                przed, numer, ruszyl = self.generacje(), self.meta()['generation'], threading.Event()
                self.teraz += timedelta(minutes=13)

                def zrywa(kiedy, metoda, klucz):
                    if (kiedy, metoda) != (chwila, 'PUT') or not klucz.endswith(koniec):
                        return False
                    ruszyl.wait(60)
                    proces.kill()
                    proces.wait()
                    return True
                self.bramka.zrywa = zrywa
                proces = subprocess.Popen(
                    [sys.executable, '-c', 'import test_claude_r49_generacje_20261223 as t; t.osobny_cykl()'], cwd=TESTY,
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding='utf-8', errors='replace',
                    env={**os.environ, 'GI_STORE_URL': self.bramka.url, 'GI_STORE_TOKEN': 'fixture', 'GI_DB_LAYOUT': 'xz-gen',
                         'GI_DATA_DIR': str(self.tmp / 'proces'), 'PROBA_TERAZ': str(self.teraz.timestamp()),
                         'NO_PROXY': '127.0.0.1', 'no_proxy': '127.0.0.1', 'PYTHONDONTWRITEBYTECODE': '1', 'PYTHONIOENCODING': 'utf-8'})
                ruszyl.set()
                wyjscie, _ = proces.communicate(timeout=120)
                self.assertNotEqual(proces.returncode, 0, wyjscie)
                self.bramka.zrywa = lambda *_: False
                self.assertEqual(self.meta()['generation'], numer + (koniec == META), wyjscie)
                self.assertEqual(self.generacje(), przed if koniec != META else [numer + 1, *przed[::2]])
                self.dobre(1)
        self.dobre(1, minuty=120); self.dobre(1)
        self.assertEqual(self.smieci(), [])

    def test_meta_zapisana_bez_odpowiedzi(self):
        """Odpowiedź na zapis mety ginie, a po odmowie ponowienia widać jeszcze starą metę. Cykl ogłasza konflikt, ale własnych
        części nie usuwa: wymienia je już obowiązująca meta."""
        self.dobre(3, 'xz-ab'); self.dobre(3)
        stara, razy = self.bramka.store[META], itertools.count()

        def zrywa(*zadanie):
            if zadanie != ('po', 'PUT', META) or next(razy):
                return False
            self.bramka.widok[META] = itertools.repeat(stara)
            return True
        self.bramka.zrywa = zrywa
        kod, out, tekst = self.cykl()
        self.assertEqual((kod, out['pending_listed']), (4, True), tekst)
        self.bramka.widok.clear()
        self.assertEqual(self.meta()['generation'], json.loads(stara)['generation'] + 1)
        self.generacje()
        self.dobre(1)
        self.assertIn(str(self.numer - 1), przebiegi(self.baza()), 'praca cyklu bez odpowiedzi nie przepadła')
        self.dobre(1, minuty=120); self.dobre(1)
        self.assertEqual(self.smieci(), [])


def osobny_cykl():
    """Cykl w osobnym procesie; podstawione tylko zegar, zbieranie źródeł i liczba części."""
    teraz, gmtime = float(os.environ['PROBA_TERAZ']), time.gmtime

    def zbierz(*_args, timeout=0):
        return dopisz_przebieg(f'proces-{os.getpid()}', time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()))
    with mock.patch.object(cycle, 'gi', side_effect=zbierz), mock.patch.object(dbstore, 'stage_xz', side_effect=czesci(2)), \
            mock.patch.object(dbstore, 'KV_VISIBLE_AFTER', 0), \
            mock.patch.object(time, 'gmtime', side_effect=lambda s=None: gmtime(teraz if s is None else s)):
        sys.exit(cycle.cli())


class DwajPiszacy(Magazyn):
    """GI-015 „jeden piszący”: drugi, pełny cykl z innego komputera wtrącony w każde miejsce pierwszego."""

    def obok(self, nr, uklad='xz-gen'):
        """Pierwszy cykl (komputer a), a tuż przed jego `nr`-tym żądaniem cały drugi (komputer b). Zwraca wyniki obu."""
        licznik, drugi = itertools.count(1), []

        def wtraca(chwila, _metoda, _klucz):
            if chwila == 'przed' and next(licznik) == nr:
                self.wtraca = None
                drugi.extend(self.cykl(uklad, minuty=0, komputer='b'))
        self.wtraca = wtraca
        return self.cykl(uklad), drugi

    def zadania(self, uklad='xz-gen'):
        """Stan wyjściowy i żądania, które robi z niego jeden cykl bez przeszkód."""
        start = self.stan()
        self.bramka.zadania.clear()
        self.dobre(1, uklad)
        zadania = [(m, k) for m, k, _ in self.bramka.zadania]
        self.wroc(start)
        return start, zadania

    def test_w_kazdym_miejscu_zostaja_cale_generacje(self):
        self.dobre(3, 'xz-ab'); self.dobre(4)
        start, zadania = self.zadania()
        kody = []
        for nr, zadanie in enumerate(zadania, 1):
            with self.subTest(nr=nr, przed=zadanie):
                self.wroc(start)
                pierwszy, drugi = self.obok(nr)
                kody.append(pierwszy[0])
                self.assertEqual(drugi[0], 0, drugi[2])
                self.assertIn(pierwszy[0], (0, 4), pierwszy[2])
                self.assertEqual(len(self.generacje()), 3)
                w_bazie = przebiegi(self.baza())
                self.assertEqual((self.ostatni['a'] in w_bazie, self.ostatni['b'] in w_bazie), (pierwszy[0] == 0, True),
                                 'kod 0 = dane cyklu w obowiązującej bazie')
                self.dobre(1, minuty=120); self.dobre(2)
                self.assertEqual(self.smieci(), [], 'po przegranym został wpis w spisie, więc nic nie leży na zawsze')
        self.assertEqual((kody[0], kody[-1], kody.count(4)), (0, 0, len(kody) - 5), kody)

    def test_drugi_ginie_w_trakcie_pierwszego(self):
        """Drugi znika po wpisie do spisu i pierwszej części. Pierwszy kończy dobrze, a resztki po drugim znikają później. Wyjątek:
        chwila między odczytem a zapisem spisu przez pierwszego. Tam wpis drugiego przepada i jego część zostaje w magazynie."""
        self.dobre(3, 'xz-ab'); self.dobre(4)
        start, zadania = self.zadania()
        for nr, zadanie in enumerate(zadania, 1):
            with self.subTest(nr=nr, przed=zadanie):
                self.wroc(start)
                licznik = itertools.count(1)

                def wtraca(chwila, _metoda, _klucz):
                    if chwila == 'przed' and next(licznik) == nr:
                        self.wtraca = None
                        self.przerwany(minuty=0, komputer='b')
                self.wtraca = wtraca
                self.dobre(1)
                self.assertEqual(len(self.generacje()), 3)
                self.dobre(1, minuty=120); self.dobre(2)
                self.assertEqual(len(self.smieci()), 1 if zadanie == ('PUT', SPIS) else 0)

    def test_przegrany_wraca_do_spisu(self):
        """Drugi odczytał spis przed wpisem pierwszego, a zapisał po nim, więc tego wpisu już nie ma. Przegrany dopisuje się z powrotem
        obok wpisu drugiego. Gdy spis jest akurat niedostępny, konflikt dalej jest zwykłym konfliktem."""
        self.dobre(3, 'xz-ab'); self.dobre(4)
        start = self.stan()
        for dostepny in (False, True):
            with self.subTest(spis_dostepny=dostepny):
                self.wroc(start)

                def wtraca(chwila, *zadanie):
                    if (chwila, *zadanie) == ('przed', 'PUT', META):
                        self.wtraca = None
                        del self.bramka.store[SPIS]         # spis taki, jaki widział drugi
                        self.dobre(1, minuty=0, komputer='b')
                        self.bramka.odmawia = lambda *z: 503 if z == ('GET', SPIS) and not dostepny else None
                self.wtraca = wtraca
                kod, out, tekst = self.cykl()
                self.bramka.odmawia = lambda *_: None
                self.assertEqual((kod, out.get('pending_listed')), (4, dostepny), tekst)
        self.assertEqual(len(json.loads(self.bramka.store[SPIS])['writes']), 2)
        self.dobre(1, minuty=120); self.dobre(2)
        self.assertEqual(self.smieci(), [])

    def test_powolny_piszacy_to_nie_sierota(self):
        """Pierwszy stoi tuż przed metą przez dwa pełne cykle drugiego, a potem i tak dostaje zgodę. Jego generacja musi być cała:
        cykl trwa najwyżej 28 minut, a za porzucony uznaje się dopiero zapis sprzed godziny. Także gdy jego zegar się spieszy."""
        self.dobre(3, 'xz-ab'); self.dobre(4)
        start = self.stan()
        for spieszy in (timedelta(0), timedelta(hours=2)):
            with self.subTest(zegar_pierwszego=spieszy):
                self.wroc(start)
                self.teraz += spieszy

                def wtraca(chwila, *zadanie, spieszy=spieszy):
                    if (chwila, *zadanie) == ('przed', 'PUT', META):
                        self.wtraca = None
                        self.teraz -= spieszy
                        for _ in range(2):
                            self.dobre(1, minuty=13, komputer='b')
                        self.bramka.zgoda = True
                self.wtraca = wtraca
                self.assertEqual(self.cykl()[0], 0)
                self.bramka.zgoda = False
                self.baza()

    def test_dzisiejszy_uklad_tej_samej_proby_nie_przechodzi(self):
        """Kontrola samej próby: w xz-ab drugi piszący wtrącony przed pierwszą częścią traci świeżo zatwierdzoną bazę."""
        self.dobre(3, 'xz-ab')
        _, zadania = self.zadania('xz-ab')
        pierwszy, drugi = self.obok(1 + [m for m, _ in zadania].index('PUT'), 'xz-ab')
        self.assertEqual((pierwszy[0], drugi[0]), (4, 0))
        with self.assertRaises(dbstore.Inconsistent):
            self.baza()
        self.assertEqual([x.split(':')[0] for x in self.bramka.bledy], ['nadpisana część bieżącej generacji'] * self.CZESCI)
        self.bramka.bledy.clear()

    def test_obaj_dostali_zgode(self):
        """Warunek bramki nie jest atomowy: przy nieświeżym odczycie przechodzą obaj. Obowiązuje późniejszy zapis, cały; zbiór
        wcześniejszego wraca z następnym zbieraniem ze źródeł, a jego części znikają jak każda sierota."""
        self.dobre(3, 'xz-ab'); self.dobre(4)
        _, zadania = self.zadania()
        self.bramka.zgoda = True
        pierwszy, drugi = self.obok(1 + zadania.index(('PUT', META)))
        self.bramka.zgoda = False
        self.assertEqual((pierwszy[0], drugi[0], len(self.generacje())), (0, 0, 3))
        w_bazie = przebiegi(self.baza())
        self.assertEqual((self.ostatni['a'] in w_bazie, self.ostatni['b'] in w_bazie), (True, False))
        self.dobre(1, minuty=120); self.dobre(2)
        self.assertEqual(self.smieci(), [])

    def test_przegrany_widzi_to_po_zapisie(self):
        """Meta drugiego dociera do magazynu tuż po mecie pierwszego: pierwszy kończy się kodem 4, nie udaje zapisu."""
        self.dobre(3, 'xz-ab'); self.dobre(4)
        drugi = []

        def wtraca(chwila, *zadanie):
            if zadanie == ('PUT', META) and chwila == 'przed':
                self.wtraca = None
                self.bramka.odmawia = lambda *z: 204 if z == zadanie else None      # przyjęta, ale jeszcze niewidoczna
                drugi.extend(self.cykl(minuty=0, komputer='b'))
                self.bramka.odmawia = lambda *_: None
            elif zadanie == ('PUT', META):
                self.bramka.store[META] = self.bramka.zapisy[-2][2]                 # [-1] to właśnie zapisana meta pierwszego
        self.wtraca = wtraca
        kod, out, tekst = self.cykl()
        self.assertEqual((kod, out['pending_listed']), (4, True), tekst)
        self.assertIn('drugi zapisujący', out['error'])
        self.assertEqual((drugi[0], drugi[1]['meta_visible']), (0, False), 'drugi nie widział jeszcze swojej mety')
        w_bazie = przebiegi(self.baza())
        self.assertEqual((self.ostatni['a'] in w_bazie, self.ostatni['b'] in w_bazie, len(self.generacje())), (False, True, 3))
        self.dobre(1, minuty=120); self.dobre(2)
        self.assertEqual(self.smieci(), [])


class Widocznosc(Magazyn):
    """KV pokazuje zmiany z opóźnieniem: stary wskaźnik, późna meta i późne części. Nic, co obowiązuje, nie znika."""

    def setUp(self):
        super().setUp()
        self.dobre(3, 'xz-ab'); self.dobre(4)

    def test_cykl_ze_starym_wskaznikiem_odpada_na_warunku(self):
        stara = self.bramka.store[META]
        self.dobre(1)
        przed = self.generacje()
        self.bramka.widok[META] = itertools.repeat(stara)
        kod, out, tekst = self.cykl()
        self.assertEqual((kod, out['pending_listed']), (4, True), tekst)
        self.assertEqual(self.generacje(), przed)
        self.bramka.widok.clear()
        self.dobre(1, minuty=120); self.dobre(2)
        self.assertEqual(self.smieci(), [])

    def test_cykl_ze_starym_wskaznikiem_ktorego_bramka_tez_nie_widzi(self):
        """Najgorszy przypadek opóźnienia: warunek przechodzi na nieświeżej mecie. Przepada praca jednego cyklu, nie baza."""
        stara = self.bramka.store[META]
        self.dobre(1)
        self.bramka.widok[META], self.bramka.zgoda = itertools.repeat(stara), True
        kod, out, tekst = self.cykl()
        self.assertEqual((kod, out['meta_visible']), (0, False), tekst)
        self.bramka.widok.clear()
        self.bramka.zgoda = False
        self.assertEqual(len(self.generacje()), 3)
        self.dobre(1, minuty=120); self.dobre(2)
        self.assertEqual(self.smieci(), [], 'zastąpiona generacja była w spisie')

    def test_inna_meta_o_tym_samym_numerze_to_konflikt(self):
        """Przywrócenie poprzedniej i cykl z tej samej podstawy dostały zgodę oba: dwie mety o tym samym numerze. Następny cykl
        wczytał jeszcze tę cyklu, która poprzednią miała już za zbędną. Bez porównania całej mety usunąłby bazę, która obowiązuje."""
        podstawa = self.meta()
        self.dobre(1)
        z_cyklu = self.bramka.store[META]
        przywrocona = dbstore.restore_prev_meta(podstawa, '2026-12-05T12:00:00Z')
        self.assertEqual(przywrocona['generation'], json.loads(z_cyklu)['generation'])
        self.assertIn(przywrocona['store']['slot'], [e['slot'] for e in json.loads(z_cyklu)['retired']])
        self.bramka.store[META] = json.dumps(przywrocona).encode()
        przed = self.generacje()
        self.bramka.widok[META] = iter([z_cyklu] * 3)       # dwa odczyty przy wczytywaniu i jeden tuż przed zapisem
        kod, out, tekst = self.cykl()
        self.assertEqual((kod, self.generacje()), (4, przed), tekst)
        self.dobre(1)
        self.assertNotIn(self.ostatni['a'], przebiegi(self.baza('prev')))

    def test_wlasna_meta_widoczna_po_czasie(self):
        """Zaraz po zapisie widać jeszcze starą metę albo odczyt się nie udaje. Meta jest już zapisana, więc cykl jest udany."""
        for awaria in (False, True):
            with self.subTest(awaria=awaria):
                stara = self.bramka.store[META]

                def wtraca(*zadanie):
                    if zadanie == ('po', 'PUT', META):
                        self.bramka.widok[META] = itertools.repeat(stara)
                        self.bramka.odmawia = lambda *z: 503 if awaria and z == ('GET', META) else None
                self.wtraca = wtraca
                kod, out, tekst = self.cykl()
                self.assertEqual((kod, out.get('meta_visible')), (0, False), tekst)
                self.wtraca, self.bramka.odmawia = None, lambda *_: None
                self.bramka.widok.clear()
                self.assertTrue(self.dobre(1)['meta_visible'])

    def test_czesci_widoczne_po_czasie(self):
        przed, odpowiedzi = self.generacje(), [None, None]

        def wtraca(chwila, metoda, klucz):
            if (chwila, metoda) == ('po', 'PUT') and klucz.endswith('/1.xz'):
                self.bramka.widok[klucz] = iter(odpowiedzi)
        self.wtraca = wtraca
        self.dobre(1)                                       # dwa razy jeszcze ich nie widać: odczyt zwrotny ponowiony
        self.assertEqual(self.generacje(), [przed[0] + 1, przed[0], przed[2]])
        przed, odpowiedzi = self.generacje(), [None] * 9
        kod, out, tekst = self.cykl()
        self.assertEqual(kod, 5, tekst)
        self.assertIn('nie potwierdzona odczytem zwrotnym', out['error'])
        self.assertEqual(self.generacje(), przed)
        self.wtraca = None
        self.dobre(1, minuty=120); self.dobre(2)
        self.assertEqual(self.smieci(), [])

    def test_czytelnik_ze_starym_wskaznikiem_ma_dwa_cykle(self):
        stara = json.loads(self.bramka.store[META])
        raw = self.baza()
        for _ in range(2):
            self.dobre(1)
            self.assertEqual(dbstore.read_db(self.bramka.store.get, stara), raw)
        self.dobre(1)
        with self.assertRaises(dbstore.Inconsistent):       # potem odmowa i ponowienie z nową metą, nigdy cudze bajty
            dbstore.read_db(self.bramka.store.get, stara)
        self.bramka.widok[META] = iter([json.dumps(stara).encode()])
        self.assertEqual(dbstore.load_consistent(self.polacz().get, sleep=lambda _s: None), (self.meta(), self.baza()))


class Uszkodzenia(Magazyn):
    def setUp(self):
        super().setUp()
        self.dobre(3, 'xz-ab'); self.dobre(4)

    def zepsuj(self, ktora, nr=0):
        klucz = self.meta()[dbstore.POINTED[ktora]]['parts'][nr]['key']
        self.bramka.store[klucz] = self.bramka.store[klucz][:-1] + bytes([self.bramka.store[klucz][-1] ^ 1])

    def test_czesc_uszkodzona_przy_zapisie_nie_staje_sie_biezaca(self):
        for nr in range(self.CZESCI):
            with self.subTest(czesc=nr):
                przed = self.generacje()
                self.bramka.zmienia = lambda klucz, dane, nr=nr: dane[:-1] + b'?' if klucz.endswith(f'/{nr}.xz') else dane
                kod, out, tekst = self.cykl()
                self.bramka.zmienia = lambda klucz, dane: dane
                self.assertEqual((kod, self.generacje()), (5, przed), tekst)
                self.assertIn('meta bez zmian', out['error'])
                self.dobre(1)
        self.dobre(1, minuty=120); self.dobre(2)
        self.assertEqual(self.smieci(), [])

    def test_uszkodzona_poprzednia_nie_zastepuje_trzeciej(self):
        """Pierwsza doba się kończy: poprzednia (jej ostatnia generacja) miałaby zostać trzecią, ale nie da się jej odczytać,
        w tej chwili albo w ogóle."""
        trzecia = self.meta()['third_store']
        self.teraz = self.teraz.replace(hour=23, minute=40)
        self.dobre(2)                                       # 23:53 i 00:06
        start, klucz = self.stan(), self.meta()['prev_store']['parts'][0]['key']
        for chwilowo in (True, False):
            with self.subTest(chwilowo=chwilowo):
                self.wroc(start)
                if chwilowo:
                    self.bramka.odmawia = lambda *z: 503 if z == ('GET', klucz) else None
                else:
                    self.zepsuj('prev')
                self.dobre(1)
                self.bramka.odmawia = lambda *_: None
                self.assertEqual(self.meta().get('third_store'), trzecia)
                self.baza('third')

    def test_zle_wpisy_na_liscie_do_usuniecia(self):
        """Ręcznie zepsuta meta: lista do usunięcia nie sięga slotów A/B ani tego, co meta wymienia, i nie zatrzymuje cyklu."""
        meta = self.meta()
        wskazana = dbstore.generation_refs(meta)[meta['prev_store']['slot']]
        zle = [{'slot': 'A', 'parts': 2, 'bytes': 9}, {'slot': 'g/1', 'parts': 2, 'bytes': 9}, 'g/1', None, {}]
        for lista in ([*zle, wskazana], 'A', 7, {'A': 1}):
            with self.subTest(lista=lista):
                self.bramka.store[META] = json.dumps({**self.meta(), 'retired': lista}).encode()
                self.dobre(1)
                self.assertEqual(len(self.generacje()), 3)
                self.assertLess({f'gi/db/{slot}/{i}.xz' for slot in 'AB' for i in range(2)}, set(self.bramka.store))

    def test_biezaca_uszkodzona_w_magazynie_zatrzymuje_cykl_bez_zmian(self):
        self.zepsuj('current', 1)
        przed = dict(self.bramka.store)
        kod, out, tekst = self.cykl()
        self.assertEqual((kod, self.bramka.store == przed), (3, True), tekst)


class Doba(Magazyn):
    """Budżet darmowego planu KV (konto, doba UTC): 1000 zapisów, 1000 usunięć, 100 000 odczytów, 1 GB."""
    CZESCI = 3

    def liczby(self):
        metody = [m for m, _, _ in self.bramka.zadania]
        self.bramka.zadania.clear()
        return tuple(metody.count(m) for m in ('PUT', 'DELETE', 'GET'))

    def test_koszt_cyklu(self):
        for ile in (1, 2, 3):
            dbstore.stage_xz.side_effect = czesci(ile)
            for uklad, koszt in (('xz-ab', (ile + 1, 0, ile + 5)), ('xz-gen', (ile + 2, ile, 2 * ile + 8))):
                with self.subTest(czesci=ile, uklad=uklad):
                    self.dobre(5, uklad)
                    self.liczby()
                    self.dobre(1, uklad)
                    self.assertEqual(self.liczby(), koszt)

    def test_doba_112_cykli_po_trzy_czesci(self):
        self.teraz = datetime(2026, 12, 4, 23, 0, tzinfo=timezone.utc)
        self.dobre(3, 'xz-ab'); self.dobre(5)               # pierwsza północ: trzecia jest już generacją pod własną nazwą
        self.teraz = datetime(2026, 12, 5, 23, 20, tzinfo=timezone.utc)
        self.dobre(2)
        ostatnia, trzecia_przed = self.meta()['generation'], self.generacje()[2]
        self.liczby()
        naraz, trzecie = [], []

        def wtraca(chwila, metoda, _klucz):
            if (chwila, metoda) == ('po', 'PUT'):
                naraz.append(len({k.split('/')[3] for k in self.bramka.store if k.startswith('gi/db/g/') and k != SPIS}))
        self.wtraca = wtraca
        for nr in range(112):                               # 00:00 … 23:47, jeden pakiet dnia po 20:45 czasu warszawskiego
            self.teraz = datetime(2026, 12, 6, tzinfo=timezone.utc) + timedelta(seconds=nr * 86400 // 112)
            self.dobre(1, minuty=0, GI_BRIEF='1', GI_BRIEF_SINCE='2026-12-05T19:45:00Z')
            trzecie.append(self.meta()['third_store']['generation'])
        zapisy, usuniecia, odczyty = self.liczby()
        self.assertEqual(list(self.meta()['brief_refs']), ['2026-12-06'])
        self.assertEqual((zapisy, usuniecia, odczyty), (112 * 5 + 2, 112 * 3, 112 * 14 + 2 + 3),
                         'poza cyklami: para pakietu z odczytem zwrotnym i jeden odczyt przy wyborze trzeciej')
        self.assertLess(zapisy + 96, 700, 'razem z biletami dostawy, które pisze sama bramka')
        self.assertEqual(max(naraz), 5, 'trzy wymienione, jedna do usunięcia i nowa')
        self.assertEqual(set(trzecie), {trzecia_przed, ostatnia})
        self.assertEqual(trzecie[1:], [ostatnia] * 111, 'przez całą dobę ostatnia generacja poprzedniej')
        self.wtraca = None
        koniec = self.meta()['generation']
        self.dobre(2)                                       # 00:00 i 00:13: trzecią zostaje ostatnia generacja minionej doby
        self.assertEqual(self.generacje(), [koniec + 2, koniec + 1, koniec])
        self.assertEqual(self.smieci(), [])


class Przejscie(Magazyn):
    """Włączenie na działającym magazynie A/B i wyłączenie, cały czas ze starym kodem, który czyta obok."""

    def test_tam_i_z_powrotem_ze_starym_czytelnikiem(self):
        self.dobre(3, 'xz-ab')
        czysty = set(self.meta()), {k for k in self.bramka.store if '/g/' not in k}

        def wtraca(chwila, *_):
            if chwila == 'po':                              # stary czytelnik czyta dokładnie to, co obowiązuje, albo odmawia
                biezaca = self.baza()
                self.assertEqual(stary_czytelnik(self.bramka.store.get), biezaca if self.meta()['store']['slot'] in 'AB' else None)
        self.wtraca = wtraca
        for _ in range(2):
            self.dobre(1)
            self.assertEqual((self.meta()['store']['format'], len(self.generacje())), ('gi-db/3', 3))
            self.dobre(3)
            self.dobre(1, 'xz-ab')
            self.assertEqual((self.meta()['store']['format'], self.meta()['prev_store']['format']), ('gi-db/2', 'gi-db/3'))
            for _ in range(2):
                self.assertIn('generations', self.dobre(1, 'xz-ab'))
            self.assertEqual((set(self.meta()), set(self.bramka.store)), czysty, 'trzeci cykl zostawia sam układ A/B')
            self.assertNotIn('generations', self.dobre(1, 'xz-ab'), 'znak, że kod i bramkę wolno cofnąć')
        self.wtraca = None
        self.assertEqual(przebiegi(self.baza()), {str(n) for n in range(1, self.numer + 1)}, 'żaden przebieg nie przepadł')

    def test_dawny_kod_wraca_za_wczesnie(self):
        """Już po pierwszym cyklu A/B: dawny kod wypycha z mety ostatnią generację xz-gen i nie wpisuje jej na listę do usunięcia.
        Został po niej wpis w spisie, więc nowy kod sprząta ją, gdy wróci."""
        self.dobre(3, 'xz-ab'); self.dobre(4); self.dobre(1, 'xz-ab')
        with mock.patch.object(generations, 'settle', return_value={}):     # dawny kod przepisuje pola mety, których nie zna
            self.dobre(2, 'xz-ab')
        self.dobre(1, 'xz-ab', minuty=120); self.dobre(3, 'xz-ab')
        self.assertEqual([k for k in self.bramka.store if '/g/' in k], [])
        self.assertFalse({'retired', 'third_store'} & set(self.meta()))

    def test_pole_generations_znika_dopiero_z_ostatnim_kluczem(self):
        """Na zniknięcie `generations` z podsumowania czeka właściciel, zanim cofnie kod albo bramkę. Dopóki coś zostało w g/, pole
        jest i sprzątanie trwa: po jednym cyklu xz-gen, przy sierocie (także z zegarem o 40 dni do przodu), przy kłopotach ze spisem."""
        self.dobre(4, 'xz-ab')
        start = self.stan()
        for opis, cykle, zegar, odmowa in (('jeden cykl xz-gen', 1, None, None), ('sierota', 4, 0, None), ('sierota z przyszłości', 4, 40, None),
                                           ('spis nie daje się usunąć', 1, None, ('DELETE', SPIS, 503)),
                                           ('spis nie daje się odczytać', 1, None, ('GET', SPIS, 403))):
            with self.subTest(opis):
                self.wroc(start)
                self.dobre(cykle)
                if zegar is not None:
                    self.teraz += timedelta(days=zegar)
                    self.przerwany()
                    self.teraz -= timedelta(days=zegar)
                self.bramka.odmawia = lambda *z: odmowa[2] if odmowa and z == odmowa[:2] else None
                for nr in range(9):
                    if nr == 5:
                        self.bramka.odmawia = lambda *_: None
                    out = self.dobre(1, 'xz-ab')
                    zostalo = [k for k in self.bramka.store if '/g/' in k]
                    self.assertGreaterEqual('retired' in self.meta(), bool(zostalo), f'cykl {nr + 1}: {zostalo}')
                self.assertEqual((zostalo, 'generations' in out, 'retired' in self.meta()), ([], False, False))

    def test_wylaczenie_wprost_do_gzip(self):
        self.dobre(3, 'xz-ab'); self.dobre(4)
        self.dobre(3, 'gzip-legacy')
        self.assertEqual([k for k in self.bramka.store if '/g/' in k] + [k for k in self.meta() if k in (*POLA, 'retired')], [])
        self.assertEqual(przebiegi(dbstore.read_db(self.bramka.store.get, self.meta())), {str(n) for n in range(1, self.numer + 1)})

    def test_magazyn_od_zera(self):
        self.dobre(1)
        self.assertEqual(self.generacje(), [1])
        self.dobre(3)
        self.assertEqual(self.generacje(), [4, 3, 1])
        self.assertEqual(self.smieci(), [])
        del self.bramka.store[META]
        przed = dict(self.bramka.store)
        kod, out, tekst = self.cykl()
        self.assertEqual((kod, self.bramka.store), (3, przed), tekst)
        self.assertIn('śladach istniejącej bazy', out['error'])

    def test_nieczytelny_spis_nie_zatrzymuje_zapisu(self):
        self.dobre(3, 'xz-ab'); self.dobre(2)
        bez_strefy = {'slot': 'g/9-' + '0' * 16, 'parts': 1, 'bytes': 9, 'run': 'x', 'at': '2026-12-05T10:00:00'}
        for spis in (b'{"schema": "gi-db-pending/1", "writes": [{"slot": "A"}]}', b'{"schema": "gi-db-pending/2", "writes": []}', b'[',
                     json.dumps({'schema': 'gi-db-pending/1', 'writes': [bez_strefy]}).encode()):
            with self.subTest(spis=spis):
                self.bramka.store[SPIS] = spis
                kod, _, tekst = self.cykl()
                self.assertEqual(kod, 0, tekst)
                self.assertIn('spis zapisów w toku nieczytelny', tekst)
        self.dobre(1)
        self.assertEqual(self.smieci(), [])

    def test_kompakcja_i_retencja_znaja_ten_uklad(self):
        self.dobre(3, 'xz-ab')
        self.assertTrue(self.dobre(1, GI_DB_COMPACT='1')['compacted'])
        self.assertEqual(self.generacje(), [4, 3, 2])
        with mock.patch.object(retention, 'apply', return_value={'status': 'NOTHING'}):
            wynik = retention.run(self.tmp / 'a' / 'gi_sources.sqlite3', 'apply', compact_enabled=True, layout='xz-gen',
                                  now=self.teraz, put=None, get=None, generation=5, last_date=None)
        self.assertEqual(wynik['status'], 'NOTHING')


class Wylaczony(Magazyn):
    """Bez przełącznika zapis i odczyt są co do bajta takie jak przed tą zmianą."""
    PRESET = None

    def test_te_same_zadania_i_bajty(self):
        """Wzorzec niżej to niezależny zapis układu xz-ab: kolejność żądań, bajty części i mety, także przy pustym starcie."""
        self.assertEqual(self.CZESCI, 2)
        for nr in range(1, 5):
            stara = json.loads(self.bramka.store.get(META, b'{}'))
            self.bramka.zadania.clear(); self.bramka.zapisy.clear()
            out = self.dobre(1, 'xz-ab')
            raw = (self.tmp / 'a' / 'gi_sources.sqlite3').read_bytes()
            slot = 'BA'[nr % 2]
            xz = lzma.compress(raw, format=lzma.FORMAT_XZ, check=lzma.CHECK_CRC64, preset=6)
            polowa = (len(xz) + 1) // 2
            zapis = {f'gi/db/{slot}/0.xz': xz[:polowa], f'gi/db/{slot}/1.xz': xz[polowa:]}
            meta = {**stara, 'generation': nr, 'sha256': hashlib.sha256(raw).hexdigest(), 'bytes': len(raw),
                    'at': self.teraz.strftime('%Y-%m-%dT%H:%M:%SZ'), 'run': os.environ.get('GITHUB_RUN_ID', 'local'),
                    'summary': {k: v for k, v in out.items() if k not in ('generation', 'db_bytes', 'layout', 'stored_bytes',
                                                                         'largest_value', 'kv_writes', 'size_state', 'size_used_pct', 'size_limit')}}
            meta['store'] = {'format': 'gi-db/2', 'encoding': 'xz', 'slot': slot, 'stored_bytes': len(xz),
                             'parts': [{'key': k, 'bytes': len(c), 'sha256': hashlib.sha256(c).hexdigest()} for k, c in zapis.items()]}
            if nr > 1:
                meta['prev_store'] = {**stara['store'], 'generation': nr - 1, 'sha256': stara['sha256'], 'bytes': stara['bytes'],
                                      'data_at': stara['at'], 'cursors': {}}
            meta['size_state'] = 'ok'
            self.assertEqual(self.bramka.zapisy, [*((k, None, c) for k, c in zapis.items()),
                                                  (META, str(nr - 1), json.dumps(meta).encode())])
            wczytanie = [META, META, 'gi/db.sqlite3.gz', 'gi/db.prev.sqlite3.gz', 'gi/db/A/0.xz', 'gi/db/B/0.xz', NOTATKA, 'gi/db.sqlite3.gz'] \
                if nr == 1 else [META, *(p['key'] for p in stara['store']['parts']), META, NOTATKA]
            self.assertEqual([(m, k) for m, k, _ in self.bramka.zadania],
                             [('GET', k) for k in (*wczytanie, META, META)] + [('PUT', k) for k in (*zapis, META)])
            self.assertEqual(out['layout'], 'xz-ab')


class Odmowa(Magazyn):
    """Bramka bez nowych nazw, bez usuwania albo za mało miejsca: cykl zapisuje w A/B jak dotąd i ostrzega."""

    def test_wlaczenie_przed_zmiana_bramki(self):
        """Każda odmowa: całej przestrzeni g/, samego odczytu, zapisu albo usuwania, także DELETE z powodzeniem innym niż 204."""
        self.dobre(3, 'xz-ab')
        czysty = set(self.meta()), set(self.bramka.store)
        for metody, kody in ((('GET', 'PUT', 'DELETE'), (404, 400, 401, 403, 405, 409, 410, 501)), (('GET',), (403,)),
                             (('PUT',), (401, 409, 413, 422)), (('DELETE',), (405, 200, 202))):
            for kod_bramki in kody:
                with self.subTest(metody=metody, kod=kod_bramki):
                    self.bramka.odmawia = lambda metoda, klucz: kod_bramki if metoda in metody and '/g/' in klucz else None
                    kod, out, tekst = self.cykl()
                    self.assertEqual((kod, out.get('layout')), (0, 'xz-ab'), tekst)
                    self.assertIn(f'HTTP {kod_bramki}', out['generations_hold'])
                    self.assertIn('::warning::Magazyn GI: niezmienne generacje niedostępne', tekst)
                    self.assertEqual(tekst.count('::warning::'), 1, 'jedna przyczyna, jedno ostrzeżenie')
                    self.assertEqual((set(self.meta()), set(self.bramka.store)), czysty, 'ani jednej nazwy g/')
        self.bramka.odmawia = lambda *_: None
        self.assertEqual(self.dobre(1)['layout'], 'xz-gen', 'po zmianie bramki przechodzi sam')

    def test_odmowa_samych_czesci(self):
        """Spis przyjęty, a części odrzucone przy zapisie albo zapisane, ale nieoddawane: porzucona próba zostaje w spisie."""
        for odmowa in (('PUT', 403), ('PUT', 409), ('GET', 404), ('GET', 405)):
            with self.subTest(odmowa):
                self.dobre(3, 'xz-ab')
                self.bramka.odmawia = lambda metoda, klucz: \
                    odmowa[1] if metoda == odmowa[0] and '/g/' in klucz and klucz != SPIS else None
                for nr in (1, 2):
                    out = self.dobre(1)
                    self.assertEqual((out['layout'], out['generations']['pending']), ('xz-ab', nr))
                self.assertEqual(len(self.generacje()), 2)
                self.bramka.odmawia = lambda *_: None
                self.dobre(1, minuty=120); self.dobre(2)
                self.assertEqual((self.meta()['store']['format'], self.smieci()), ('gi-db/3', []))

    def test_odmowa_w_dzialajacym_ukladzie(self):
        """Bramka przestaje przyjmować części, a potem oddawać spis. Zapisy zastępcze w A/B zostawiają całe wszystko, co wymienia meta,
        także gdy trzecia generacja leży jeszcze w slocie A/B."""
        self.dobre(4, 'xz-ab'); self.dobre(2)
        self.assertEqual(self.meta()['third_store']['format'], 'gi-db/2')
        for odmowa in (('PUT', '.xz'), ('GET', SPIS)):
            self.bramka.odmawia = lambda metoda, klucz: 403 if metoda == odmowa[0] and '/g/' in klucz and klucz.endswith(odmowa[1]) else None
            for _ in range(2):
                self.assertEqual(self.dobre(1)['layout'], 'xz-ab')
                self.generacje()
        self.bramka.odmawia = lambda *_: None
        self.assertEqual(self.dobre(1)['layout'], 'xz-gen')
        self.dobre(1, minuty=120); self.dobre(2)
        self.assertEqual(self.smieci(), [])

    def test_odmowa_po_wylaczeniu(self):
        """Bramkę cofnięto za wcześnie, gdy w g/ leżą jeszcze generacje. Cykle zapisują w A/B i tylko to zgłaszają, a gdy bramka znów
        usuwa, sprzątanie się kończy: 404 na DELETE nie jest potwierdzeniem."""
        self.dobre(3, 'xz-ab'); self.dobre(4); self.dobre(1, 'xz-ab')
        start = self.stan()
        for kod_bramki in (400, 401, 403, 405, 409, 410, 501, 404):
            with self.subTest(kod=kod_bramki):
                self.wroc(start)
                self.bramka.odmawia = lambda _m, klucz: kod_bramki if '/g/' in klucz else None
                for _ in range(2):
                    self.assertIn(f'HTTP {kod_bramki}', self.dobre(1, 'xz-ab')['generations'].get('clean_error', ''))
        self.bramka.odmawia = lambda *_: None
        self.assertNotIn('generations', self.dobre(3, 'xz-ab'))
        self.assertEqual([k for k in self.bramka.store if '/g/' in k], [])

    def test_awaria_to_nie_odmowa(self):
        """Błąd serwera, limit żądań i zerwane połączenie nie zmieniają układu: cykl kończy się błędem, wymienia zapisane klucze (GI-014),
        meta zostaje."""
        self.dobre(3, 'xz-ab'); self.dobre(4)
        for (opis, zapisane, trafia), (blad, kod_bramki) in itertools.product((
                ('druga część', 2, lambda metoda, klucz: metoda == 'PUT' and klucz.endswith('/1.xz')),
                ('odczyt zwrotny', 3, lambda metoda, klucz: (metoda, klucz) == ('GET', self.swieza())),
                ('meta przed zapisem', 3, lambda metoda, klucz: (metoda, klucz) == ('GET', META) and self.swieza())),
                (('HTTP 503', 503), ('HTTP 429', 429), ('błąd transportu', None))):
            with self.subTest(opis, blad=blad):
                przed = self.generacje()
                self.bramka.zapisy.clear()
                self.bramka.odmawia = lambda *zadanie: kod_bramki if trafia(*zadanie) else None
                self.bramka.zrywa = lambda _chwila, *zadanie: kod_bramki is None and trafia(*zadanie)
                kod, out, tekst = self.cykl()
                self.bramka.odmawia, self.bramka.zrywa = (lambda *_: None), (lambda *_: False)
                self.assertIn(blad, str(kod), tekst)
                self.assertIn(blad, out['error'])
                self.assertEqual((out['kv_written'], out['kv_written_keys'][0], self.generacje()), (zapisane, SPIS, przed), tekst)
                self.dobre(1)
        self.dobre(1, minuty=120); self.dobre(2)
        self.assertEqual(self.smieci(), [])

    def swieza(self):
        """Pierwsza część generacji, którą zapisuje właśnie ten cykl; None przed jej zapisem."""
        return next((k for k, _, _ in self.bramka.zapisy if k.endswith('/0.xz')), None)

    def test_sierota_liczy_sie_do_miejsca(self):
        self.dobre(3, 'xz-ab'); self.dobre(2)
        self.przerwany()                                    # w g/ leżą teraz dwie generacje i sierota; z nową byłyby cztery
        with mock.patch.object(generations, 'SPACE_LIMIT', self.meta()['store']['stored_bytes'] * 7 // 2):
            out = self.dobre(1)
        self.assertEqual(out['layout'], 'xz-ab')
        self.assertIn('generacje razem z nową zajęłyby', out['generations_hold'])

    def test_usuwanie_przestaje_dzialac(self):
        self.dobre(3, 'xz-ab'); self.dobre(4)
        limit = 8 * self.meta()['store']['stored_bytes'] + 1000
        self.bramka.odmawia = lambda metoda, _k: 405 if metoda == 'DELETE' else None
        with mock.patch.object(generations, 'SPACE_LIMIT', limit):
            uklady = []
            for _ in range(9):
                kod, out, tekst = self.cykl()
                self.assertEqual(kod, 0, tekst)
                self.assertIn('HTTP 405', out['generations']['clean_error'])
                self.assertIn('zbędnych generacji nie udało się usunąć', tekst)
                uklady.append(out['layout'])
                self.assertLessEqual(sum(len(v) for k, v in self.bramka.store.items() if '/g/' in k and k != SPIS), limit)
            self.assertEqual(uklady, ['xz-gen'] * 5 + ['xz-ab'] * 4)
            self.bramka.odmawia = lambda *_: None
            self.assertEqual([self.dobre(1)['layout'] for _ in range(3)], ['xz-ab', 'xz-gen', 'xz-gen'], 'sprząta i wraca')
        self.assertEqual(self.smieci(), [])


class ZaDuzaBaza(Magazyn):
    """Baza ponad limitem magazynu (kod 7, notatka gi/lease.json) i alarm miejsca (kod 6), gdy w g/ leżą generacje."""

    def test_odmowa_zapisu_nie_rusza_generacji_ani_mety(self):
        """Przy włączonym układzie i zaraz po wyłączeniu, gdy wypadłe generacje i sierota czekają jeszcze na usunięcie."""
        self.dobre(3, 'xz-ab'); self.dobre(4); self.przerwany()
        start, za_duza = self.stan(), lambda raw, meta, **kw: STAGE(raw, meta, **kw, part_bytes=100, max_parts=3)
        for uklad in ('xz-gen', 'xz-ab'):
            with self.subTest(uklad):
                self.wroc(start)
                przed, numery, zebrane = dict(self.bramka.store), self.generacje(), self.numer
                with mock.patch.object(dbstore, 'stage_xz', side_effect=za_duza):
                    for zapis, pytania in (([NOTATKA], 1), ([], 0)):        # następny cykl czeka: nie pyta źródeł i nic nie zapisuje
                        self.bramka.zapisy.clear(); self.bramka.zadania.clear()
                        kod, out, tekst = self.cykl(uklad)
                        self.assertEqual((kod, out['size_state'], out['kv_written_keys']), (7, 'refused', zapis), tekst)
                        self.assertEqual(([k for k, _, _ in self.bramka.zapisy], self.numer - zebrane), (zapis, pytania))
                        self.assertNotIn('DELETE', {m for m, _, _ in self.bramka.zadania})
                        zebrane = self.numer
                        self.assertEqual({k: v for k, v in self.bramka.store.items() if k != NOTATKA}, przed)
                self.assertEqual(self.generacje(), numery)
                self.assertEqual(self.dobre(1, uklad, minuty=120)['layout'], uklad)
                self.dobre(3, uklad)
                self.assertEqual((self.meta()['generation'], self.smieci()), (numery[0] + 4, []))
                self.assertEqual([k for k in self.bramka.store if '/g/' in k and uklad == 'xz-ab'], [])

    def test_alarm_miejsca(self):
        """Dane są zapisane w obu przypadkach: sam alarm to kod 6, a porażka źródła zostaje kodem 1. Komunikat podaje układ zapisu."""
        self.dobre(3, 'xz-ab')
        limit = self.meta()['bytes'] * 100 // 95
        for odmowa, wynik, kod, uklad in ((None, 0, 6, 'xz-gen'), (None, 1, 1, 'xz-gen'), (403, 0, 6, 'xz-ab')):
            with self.subTest(odmowa=odmowa, wynik=wynik), mock.patch.object(dbstore, 'RAW_READ_LIMIT', limit):
                self.bramka.odmawia = lambda metoda, klucz: odmowa if metoda == 'PUT' and '/g/' in klucz else None
                with mock.patch.object(cycle, 'gi', side_effect=lambda *a, **kw: subprocess.CompletedProcess(
                        a, wynik, stdout=self.zbierz(*a, **kw).stdout, stderr='')):
                    otrzymany, out, tekst = self.cykl()
                self.assertEqual((otrzymany, out['layout'], out['size_state'], out['size_limit'], out['size_used_pct'] >= 90),
                                 (kod, uklad, 'alarm', 'raw', True), tekst)
                self.assertIn(f'::error::Magazyn GI ({uklad}): zajęte', tekst)
                self.assertEqual(self.meta()['generation'], out['generation'])


class Odzyskanie(Magazyn):
    """GI-016: sumy bieżącej, poprzedniej i trzeciej, odtworzenie każdej poza magazynem, trzecia przy dwóch zepsutych."""

    def setUp(self):
        super().setUp()
        self.teraz = self.teraz.replace(hour=23, minute=0)
        self.dobre(3, 'xz-ab'); self.dobre(4)               # 23:52 to ostatnia generacja doby, potem 00:05, 00:18, 00:31
        self.assertEqual(self.generacje(), [7, 6, 4])

    def polecenie(self, *args, **env):
        """python -m runner.dbstore …: (wynik JSON, powód odmowy)."""
        wyjscie, odmowa = io.StringIO(), None
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(wyjscie):
            try:
                dbstore.main([str(a) for a in args])
            except (SystemExit, dbstore.Inconsistent) as e:
                odmowa = str(e)
        return json.loads(wyjscie.getvalue() or 'null'), odmowa

    def do_pustego(self, ktora, koncowka):
        """Generacja z magazynu do pliku, z pliku do pustego magazynu w katalogu; zwraca (KV_MOCK_DIR, odtworzona meta, baza)."""
        plik, cel = self.tmp / f'{ktora}{koncowka}', {'KV_MOCK_DIR': str(self.tmp / f'pusty-{ktora}')}
        opis = dbstore.pointed(self.meta(), ktora)
        wynik, odmowa = self.polecenie('export', ktora, plik)
        self.assertEqual((odmowa, wynik['generation'], wynik['sha256']), (None, opis['generation'], opis['sha256']))
        self.assertEqual(wynik['file_sha256'], hashlib.sha256(plik.read_bytes()).hexdigest())
        self.assertIn('już istnieje', self.polecenie('export', ktora, plik)[1])
        wynik, odmowa = self.polecenie('restore-file', plik, '--empty-store', **cel)
        self.assertEqual((odmowa, wynik['applied'], Path(cel['KV_MOCK_DIR']).exists()), (None, False, False), 'bez --apply sama próba')
        wynik, odmowa = self.polecenie('restore-file', plik, '--empty-store', '--apply', **cel)
        self.assertEqual((odmowa, wynik['applied']), (None, True))
        self.assertIn('nie jest pusty', self.polecenie('restore-file', plik, '--empty-store', '--apply', **cel)[1])
        raport, odmowa = self.polecenie('check-all', **cel)
        self.assertEqual((odmowa, raport['generations']['current']['ok']), (None, True))
        return cel, *dbstore.load_consistent(KV(mock=cel['KV_MOCK_DIR']).get, tries=1)

    def test_kazda_do_pliku_i_pustego_magazynu(self):
        self.bramka.zadania.clear()
        raport, odmowa = self.polecenie('check')
        self.assertEqual((odmowa, raport['layout'], raport['generation'], raport['consistent']), (None, 'xz-gen', 7, True))
        raport, odmowa = self.polecenie('check-all')
        self.assertIsNone(odmowa)
        self.assertEqual((raport['layout'], {k: (x['ok'], x['generation']) for k, x in raport['generations'].items()}),
                         ('xz-gen', {'current': (True, 7), 'prev': (True, 6), 'third': (True, 4)}))
        for ktora, koncowka in (('current', '.sqlite3'), ('prev', '.xz'), ('third', '.gz')):
            with self.subTest(ktora):
                _, meta, raw = self.do_pustego(ktora, koncowka)
                opis = dbstore.pointed(self.meta(), ktora)
                self.assertEqual(raw, self.baza(ktora))
                self.assertEqual((meta['generation'], meta['sha256'], meta['data_at']), (1, opis['sha256'], opis['data_at']))
        self.assertEqual({m for m, _, _ in self.bramka.zadania}, {'GET'}, 'magazyn źródłowy tylko do odczytu')

    def test_dzisiejszy_uklad_bez_przelacznika(self):
        """GI-016 od razu, w xz-ab: sumy bieżącej i poprzedniej oraz poprzednia odtworzona w pustym magazynie, źródło bez zmian."""
        self.dobre(3, 'xz-ab')
        przed = dict(self.bramka.store)
        raport, odmowa = self.polecenie('check-all')
        self.assertEqual((odmowa, raport['layout'], {k: x['ok'] for k, x in raport['generations'].items()}),
                         (None, 'xz-ab', {'current': True, 'prev': True}))
        cel, _, raw = self.do_pustego('prev', '.sqlite3')
        self.assertEqual((raw, self.bramka.store), (self.baza('prev'), przed))
        self.dobre(1, 'xz-ab', **cel)

    def test_trzecia_gdy_dwie_nowsze_sa_zepsute(self):
        trzecia, meta = self.baza('third'), self.meta()
        self.bramka.store[meta['store']['parts'][0]['key']] = b'uszkodzona'
        del self.bramka.store[meta['prev_store']['parts'][1]['key']]
        przed = dict(self.bramka.store)
        kod, _, tekst = self.cykl()
        self.assertEqual((kod, self.bramka.store == przed), (3, True), tekst)
        raport, odmowa = self.polecenie('check-all')
        self.assertEqual((odmowa, {k: x['ok'] for k, x in raport['generations'].items()}),
                         ('1', {'current': False, 'prev': False, 'third': True}))
        for ktora in ('current', 'prev'):
            self.assertIn('niezgodna z manifestem', self.polecenie('export', ktora, self.tmp / 'zla.sqlite3')[1])
            self.assertFalse((self.tmp / 'zla.sqlite3').exists())
        self.assertIn('niezgodna z manifestem', self.polecenie('restore-prev', '--apply', '--allow-older')[1])
        cel, _, raw = self.do_pustego('third', '.sqlite3')
        self.assertEqual(raw, trzecia)
        self.dobre(2, **cel)                                # odtworzony osobny magazyn pracuje dalej
        self.assertEqual(self.bramka.store, przed)
        _, odmowa = self.polecenie('restore-third', '--apply', '--not-before', '2026-12-06T00:00:00Z')
        self.assertIn('wcześniej niż próg ciągłości', odmowa)
        wynik, odmowa = self.polecenie('restore-third', '--apply', '--allow-older')
        self.assertEqual((odmowa, wynik['applied'], wynik['restored_generation'], self.baza()), (None, True, 4, trzecia))
        self.dobre(1)
        self.assertEqual(przebiegi(self.baza()), przebiegi(trzecia) | {self.ostatni['a']})
        self.dobre(3)
        self.assertEqual((len(self.generacje()), self.baza('third'), self.smieci()), (3, trzecia, []), 'zepsute znikły, dobra została')

    def test_przywrocona_trzecia_zostaje_trzecia(self):
        """Dwie nowsze dają się odczytać, ale mają błędne dane. Wycofana nie może po przywróceniu zająć miejsca trzeciej."""
        trzecia = self.baza('third')
        self.assertIsNone(self.polecenie('restore-third', '--apply', '--allow-older')[1])
        self.assertEqual((self.baza(), self.baza('third')), (trzecia, trzecia))
        self.dobre(1)
        self.assertEqual(self.baza('third'), trzecia)

    def test_baza_zla_mimo_dobrych_sum(self):
        """Wszystkie sumy się zgadzają, ale w bazie brakuje indeksu: check-all i export sprawdzają także schemat."""
        plik = self.tmp / 'zla.sqlite3'
        plik.write_bytes(self.baza())
        with contextlib.closing(sqlite3.connect(plik)) as con, con:
            indeks, = con.execute("SELECT name FROM sqlite_master WHERE type='index' AND sql IS NOT NULL").fetchone()
            con.execute(f'DROP INDEX {indeks}')
        zla = plik.read_bytes()
        store, czesci_zlej = dbstore.manifest('g/9-' + '0' * 16, [dbstore.compress(zla, 'xz')])
        self.bramka.store.update(czesci_zlej)
        self.bramka.store[META] = json.dumps({**self.meta(), 'store': store, 'sha256': dbstore.sha(zla), 'bytes': len(zla)}).encode()
        self.assertEqual(self.baza(), zla)
        raport, odmowa = self.polecenie('check-all')
        self.assertEqual((odmowa, {k: x['ok'] for k, x in raport['generations'].items()}), ('1', {'current': False, 'prev': True, 'third': True}))
        self.assertTrue(self.polecenie('export', 'current', self.tmp / 'x.sqlite3')[1])
        self.assertFalse((self.tmp / 'x.sqlite3').exists())

    def test_check_all_gdy_cykl_konczy_w_trakcie(self):
        """Pierwszy odczyt daje metę sprzed czterech cykli, której części już nie ma: sprawdzenie zaczyna się od nowa z obowiązującą."""
        dawna = self.bramka.store[META]
        self.dobre(4)
        self.bramka.widok[META] = iter([dawna])
        raport, odmowa = self.polecenie('check-all')
        self.assertEqual((odmowa, raport['generation']), (None, self.meta()['generation']))

    def test_po_utracie_samej_mety(self):
        """Nazwy trzech generacji zostają w wydruku ostatniego cyklu. Części czytane po kolei, aż zabraknie następnej, to plik .xz."""
        nazwy, bazy = self.dobre(1)['generations']['slots'], [self.baza(k) for k in dbstore.POINTED]
        del self.bramka.store[META]
        for nazwa, raw in zip(nazwy, bazy, strict=True):
            czesci_xz = itertools.takewhile(bool, (self.bramka.store.get(dbstore.part_key(nazwa, i)) for i in itertools.count()))
            plik = self.tmp / 'zlozony.xz'
            plik.write_bytes(b''.join(czesci_xz))
            self.assertEqual(lzma.decompress(plik.read_bytes()), raw)
        cel = {'KV_MOCK_DIR': str(self.tmp / 'pusty')}
        self.assertIsNone(self.polecenie('restore-file', plik, '--empty-store', '--apply', **cel)[1])
        self.assertEqual(dbstore.load_consistent(KV(mock=cel['KV_MOCK_DIR']).get, tries=1)[1], bazy[-1])

    def test_trzecia_po_utracie_calego_magazynu(self):
        """Ten sam plik do pustego magazynu za bramką: tu obowiązują wszystkie warunki --apply (wstrzymany cykl, próg ciągłości).
        Polecenie samo mówi, że pakiet dnia wymaga jednego cyklu z GI_BRIEF_SINCE, i to wystarcza."""
        trzecia, plik = self.baza('third'), self.tmp / 'trzecia.xz'
        self.assertIsNone(self.polecenie('export', 'third', plik)[1])
        self.wroc(({}, {}, self.teraz))
        self.assertIn('--not-before', self.polecenie('restore-file', plik, '--empty-store', '--apply')[1])
        self.assertEqual(self.bramka.store, {})
        wynik, odmowa = self.polecenie('restore-file', plik, '--empty-store', '--apply', '--allow-older')
        self.assertEqual((odmowa, self.meta()['generation'], self.baza()), (None, 1, trzecia))
        self.dobre(3)
        self.assertEqual((self.generacje(), self.smieci()), ([4, 3, 1], []))
        self.assertIn('nowa meta nie ma last_brief_until', wynik['brief'])
        for ile, env in ((0, {}), (1, {'GI_BRIEF_SINCE': '2026-12-05T19:45:00Z'}), (2, {})):
            self.dobre(1, minuty=1440, GI_BRIEF='1', GI_BRIEF_AFTER_LOCAL='00:00', **env)
            self.assertEqual(len(self.meta().get('brief_refs', ())), ile)

    def test_utrata_samej_mety(self):
        """Meta zginęła albo zepsuła się, a bazy leżą całe: restore-meta zapisuje samą metę i cykle idą dalej, z włączonym układem
        i zaraz po wyłączeniu. Wcześniej nie działało nic: restore-file wymaga mety, a --empty-store pustego magazynu."""
        nazwy, bazy, start = self.dobre(1)['generations']['slots'], [self.baza(k) for k in dbstore.POINTED], self.stan()
        for zepsuta, uklad, (nazwa, raw) in itertools.product((None, b'{"generation": 9, '), ('xz-gen', 'xz-ab'), zip(nazwy, bazy, strict=True)):
            with self.subTest(meta=zepsuta, uklad=uklad, nazwa=nazwa):
                self.wroc(start)
                del self.bramka.store[META]
                if zepsuta:
                    self.bramka.store[META] = zepsuta
                przed = dict(self.bramka.store)
                self.assertEqual(self.cykl(uklad)[0], 3)
                starsza = [] if nazwa == nazwy[0] else ['--take-older']      # najnowszą wymienia jeszcze spis zapisów w toku
                wynik, odmowa = self.polecenie('restore-meta', nazwa)
                self.assertEqual((odmowa, wynik['applied'], self.bramka.store, list(wynik['newer'])), (None, False, przed, nazwy[:len(starsza)]))
                self.assertIn('--not-before', self.polecenie('restore-meta', nazwa, '--apply', *starsza)[1])
                wynik, odmowa = self.polecenie('restore-meta', nazwa, '--not-before', '2026-12-05T19:45:00Z', '--apply', *starsza)
                self.assertEqual((odmowa, self.baza()), (None, raw))
                self.assertEqual((self.meta()['data_at'], self.meta()['size_state']), (dbstore.data_time(raw), 'ok'))
                self.assertIn('nowa meta nie ma last_brief_until', wynik['brief'])
                self.assertEqual({k: v for k, v in self.bramka.store.items() if k != META}, {k: v for k, v in przed.items() if k != META})
                self.assertIsNone(self.polecenie('check-all')[1])
                self.assertIn('daje się odczytać', self.polecenie('restore-meta', nazwa, '--apply', '--allow-older')[1])
                self.dobre(2, uklad); self.dobre(1, uklad, minuty=120); self.dobre(2, uklad)      # po godzinie znika też wpis nowszej generacji
                self.assertLess(przebiegi(raw), przebiegi(self.baza()))
                # README: niewybrana najnowsza znika sama jako sierota, starszych niewybranych nikt już nie usunie
                zostaly = {n for n in nazwy if dbstore.part_key(n, 0) in self.bramka.store}
                self.assertEqual(('retired' in self.meta(), zostaly),
                                 (uklad == 'xz-gen', {*nazwy[1:], nazwa} if uklad == 'xz-gen' else {*nazwy[1:]} - {nazwa}))

    def test_newer_nie_jest_puste_gdy_program_nie_zna_wszystkich_generacji(self):
        """Bez mety program zna tylko A, B i spis zapisów. Gdy ostatni zapis ze spisu nie jest cały, `{}` przy kilku generacjach naraz
        kazałoby wybrać dowolną z nich, także trzecią. Rozstrzyga wtedy `data_at`, tak jak każe README."""
        nazwy, start = self.dobre(1)['generations']['slots'], self.stan()

        def zepsuta():                                   # w spisie jest też cała, ale starsza sierota: o najnowszej nic nie mówi
            spis = json.loads(self.bramka.store[SPIS])
            spis['writes'].append({**spis['writes'][0], 'slot': nazwy[2]})
            self.bramka.store.update({SPIS: json.dumps(spis).encode(), dbstore.part_key(nazwy[0], 0): b'x'})

        def przerwany_zapis(): self.przerwany()          # następny cykl zastąpił spis swoim wpisem i zniknął w połowie części
        def bez_spisu(): del self.bramka.store[SPIS]
        def nieczytelny_spis(): self.bramka.store[SPIS] = b'{'
        for awaria in (zepsuta, przerwany_zapis, bez_spisu, nieczytelny_spis):
            with self.subTest(awaria.__name__):
                self.wroc(start)
                awaria()
                del self.bramka.store[META]
                przed = dict(self.bramka.store)
                wyniki = {nazwa: self.polecenie('restore-meta', nazwa)[0] for nazwa in nazwy[awaria is zepsuta:]}
                self.assertEqual([w['newer'] for w in wyniki.values()], [None] * len(wyniki))
                najnowsza = max(wyniki, key=lambda nazwa: wyniki[nazwa]['data_at'])
                self.assertEqual(najnowsza, nazwy[awaria is zepsuta])
                self.assertIn('nie zna nazw wszystkich generacji', self.polecenie('restore-meta', najnowsza, '--apply', '--allow-older')[1])
                self.assertEqual(self.bramka.store, przed)
                self.assertIsNone(self.polecenie('restore-meta', najnowsza, '--apply', '--allow-older', '--take-older')[1])
                self.assertEqual(self.meta()['store']['slot'], najnowsza)

    def test_newer_jest_null_takze_w_ab_po_przerwanej_pierwszej_probie_generacji(self):
        """Cykl, który zginął przed zapisem mety w `g/`, zostawia spis. Bez mety program nie wie, czy w `g/` nie ma nic nowszego, więc
        nawet przy nowszej z A i B jest null, a nie `{}`. Rozstrzyga `data_at`, tak jak każe README."""
        self.bramka.store.clear()
        self.dobre(2, 'xz-ab')
        self.przerwany()
        self.assertIn(SPIS, self.bramka.store)
        biezaca = self.meta()['store']['slot']
        del self.bramka.store[META]
        przed = dict(self.bramka.store)
        wyniki = {slot: self.polecenie('restore-meta', slot)[0] for slot in 'AB'}
        self.assertEqual({slot: w['newer'] for slot, w in wyniki.items()},
                         {biezaca: None, 'BA'[biezaca == 'B']: {biezaca: wyniki[biezaca]['data_at']}})
        self.assertEqual(max(wyniki, key=lambda slot: wyniki[slot]['data_at']), biezaca)
        self.assertIn('nie zna nazw wszystkich generacji', self.polecenie('restore-meta', biezaca, '--apply', '--allow-older')[1])
        self.assertEqual(self.bramka.store, przed)
        self.assertIsNone(self.polecenie('restore-meta', biezaca, '--apply', '--allow-older', '--take-older')[1])
        self.dobre(1, 'xz-ab')

    def test_utrata_mety_w_dzisiejszym_ukladzie(self):
        """W A/B dalszy klucz slotu może być resztką większej bazy. Slot zapisany do połowy, pusty i obcy nie dają mety."""
        self.bramka.store.clear()
        self.dobre(3, 'xz-ab')
        bazy = {self.meta()[pole]['slot']: self.baza(k) for k, pole in (('current', 'store'), ('prev', 'prev_store'))}
        del self.bramka.store[META]
        start = {**self.bramka.store, 'gi/db/A/2.xz': b'resztka'}
        for slot, raw in bazy.items():
            self.bramka.store = dict(start)
            self.assertIsNone(self.polecenie('restore-meta', slot, '--apply', '--allow-older', '--take-older')[1])
            self.assertEqual((self.baza(), self.meta()['store']['slot'], len(self.meta()['store']['parts'])), (raw, slot, 2))
            self.dobre(2, 'xz-ab')
        self.bramka.store = dict(start)
        punkt = (TESTY.parent / 'README.md').read_text(encoding='utf-8').split('\n7. Gdy zginęła')[1].split('\n#### ')[0]
        proba_a, proba_b, zapis = (shlex.split(w)[3:] for w in re.findall(r'^ +python -m runner.*$', punkt, re.M))
        self.assertEqual((self.polecenie(*zapis)[0], self.bramka.store), (None, start), 'przepisane bez wstawienia własnych wartości')
        nowsze = {p[1]: self.polecenie(*p)[0]['newer'] for p in (proba_a, proba_b)}
        (najnowsza,) = [slot for slot, x in nowsze.items() if not x]
        self.assertEqual((sorted(nowsze), bazy[najnowsza], self.bramka.store), (['A', 'B'], max(bazy.values(), key=dbstore.data_time), start))
        wartosci = {'MIEJSCE': najnowsza, 'KONIEC_OKNA': '2026-12-05T19:45:00Z', 'NUMER': '2234'}
        self.assertEqual({x for x in zapis if x.isupper()}, set(wartosci))
        self.assertIsNone(self.polecenie(*(wartosci.get(x, x) for x in zapis))[1])
        self.assertEqual((self.meta()['store']['slot'], self.meta()['generation']), (najnowsza, 2235))
        calosc = start['gi/db/A/0.xz'] + start['gi/db/A/1.xz']
        cwiartki = {f'gi/db/A/{i}.xz': calosc[i * len(calosc) // 4:(i + 1) * len(calosc) // 4] for i in range(4)}
        with contextlib.closing(sqlite3.connect(self.tmp / 'obca.sqlite3')) as con, con:
            con.execute('CREATE TABLE runs (run_id TEXT, finished_at TEXT)')
        obca = {'gi/db/A/0.xz': lzma.compress((self.tmp / 'obca.sqlite3').read_bytes())}
        polowa = {**start, 'gi/db/A/1.xz': start['gi/db/B/1.xz']}
        for magazyn, slot, powod in ((polowa, 'A', 'uszkodzony strumień'), ({}, 'A', 'niepełna'), ({'gi/db/A/0.xz': start['gi/db/A/0.xz']}, 'A', 'niepełna'),
                                     (start, 'C', 'nieznana nazwa'), (start, 'g/../../meta.json', 'nieznana nazwa'), (obca, 'A', 'schemat'),
                                     (cwiartki, 'A', 'niepełna (części: 3)'),
                                     ({**start, 'gi/db/A/1.xz': start['gi/db/A/1.xz'] + b'x'}, 'A', 'wielostrumieniowy')):
            with self.subTest(slot=slot, powod=powod):
                self.bramka.store = dict(magazyn)
                self.assertIn(powod, self.polecenie('restore-meta', slot, '--apply', '--allow-older')[1])
                self.assertEqual(self.bramka.store, magazyn)

    def bez_mety(self):
        """Magazyn A/B po utracie mety: (dobra meta, slot nowszej bazy, slot starszej)."""
        self.bramka.store.clear()
        self.dobre(3, 'xz-ab')
        nowsza, starsza = self.meta()['store']['slot'], self.meta()['prev_store']['slot']
        return self.bramka.store.pop(META), nowsza, starsza

    def test_restore_meta_nie_zastepuje_dobrej_mety(self):
        """Pierwszy odczyt mety bywa przekłamany, a zepsutą metę ktoś mógł naprawić w trakcie sprawdzania bazy: żadnego zapisu."""
        dobra, slot, _ = self.bez_mety()
        polecenie = 'restore-meta', slot, '--apply', '--allow-older'
        for opis, odczyt, lezy, naprawia in (('strona pośrednika', b'<html>przerwa</html>', dobra, False), ('urwana', dobra[:200], dobra, False),
                                             ('404', None, dobra, False), ('naprawiona', b'{"generation": 9, ', b'{"generation": 9, ', True)):
            with self.subTest(opis):
                self.bramka.store[META], self.bramka.widok = lezy, {META: iter([odczyt])}
                self.wtraca = lambda _chwila, _metoda, klucz: naprawia and '/db/' in klucz and self.bramka.store.update({META: dobra})
                self.bramka.zapisy.clear()
                self.assertIn('inna niż na początku', self.polecenie(*polecenie)[1])
                self.assertEqual((self.bramka.zapisy, self.bramka.store[META]), ([], dobra))
        del self.bramka.store[META]             # meta pojawia się dopiero tuż przed zapisem: zatrzymuje go warunek bramki
        self.wtraca = lambda chwila, metoda, _klucz: (chwila, metoda) == ('przed', 'PUT') and self.bramka.store.update({META: dobra})
        with self.assertRaises(Conflict):
            self.polecenie(*polecenie)
        self.assertEqual(self.bramka.store[META], dobra)

    def test_restore_meta_warunki_zapisu(self):
        """Pracujący cykl, dane starsze niż próg i starsza z dwóch baz: bez zgody nic się nie zapisuje."""
        dobra, nowsza, starsza = self.bez_mety()
        przed, czasy = dict(self.bramka.store), [json.loads(dobra)['at'], json.loads(dobra)['prev_store']['data_at']]
        with mock.patch.object(dbstore, 'writers_stopped', return_value=(False, {'state': 'active'})):
            self.assertIn('nie jest zatrzymany', self.polecenie('restore-meta', nowsza, '--apply', '--allow-older')[1])
        self.assertIn('próg ciągłości', self.polecenie('restore-meta', nowsza, '--apply', '--not-before', '2027-01-01T00:00:00Z')[1])
        self.assertEqual([self.polecenie('restore-meta', slot)[0]['newer'] for slot in (nowsza, starsza)], [{}, {nowsza: czasy[0]}])
        odmowa = self.polecenie('restore-meta', starsza, '--apply', '--allow-older')[1]
        for tekst in (f'w {starsza} dane sięgają {czasy[1]}', f'{nowsza} ({czasy[0]})', '--take-older'):
            self.assertIn(tekst, odmowa)
        self.assertEqual(self.bramka.store, przed)
        klucz = f'gi/db/{nowsza}/1.xz'          # nowsza uszkodzona: nie ma o co pytać
        self.bramka.store[klucz] = przed[klucz][:-1]
        self.assertIsNone(self.polecenie('restore-meta', starsza, '--apply', '--allow-older')[1])
        self.assertEqual(self.meta()['data_at'], czasy[1])

    def test_numer_generacji_po_utracie_mety(self):
        """Projekcja publiczna przyjmuje tylko rosnące numery, więc numeracja ma iść dalej, a nie od 1."""
        _, slot, _ = self.bez_mety()
        start, zgoda = dict(self.bramka.store), ('--apply', '--allow-older')
        for args in ((), ('0',), ('-5',), ('ostatni',)):
            self.assertIn('python -m runner.dbstore check', self.polecenie('restore-meta', slot, *zgoda, '--last-generation', *args)[1])
        self.assertIn('python -m runner.dbstore check', self.polecenie('restore-prev', *zgoda, '--last-generation', '5')[1])
        self.assertEqual(self.bramka.store, start)
        wynik = self.polecenie('restore-meta', slot, *zgoda)[0]
        self.assertEqual((wynik['new_generation'], self.meta()['generation']), (1, 1))
        self.assertIn('--last-generation', wynik['numbering'])
        self.bramka.store = dict(start)
        wynik = self.polecenie('restore-meta', slot, *zgoda, '--last-generation', '2234')[0]
        self.assertEqual((wynik['new_generation'], 'numbering' in wynik, self.dobre(1, 'xz-ab')['generation']), (2235, False, 2236))
        plik, cel = self.tmp / 'kopia.xz', {'KV_MOCK_DIR': str(self.tmp / 'pusty')}
        self.polecenie('export', 'current', plik)
        self.assertIn('numbering', self.polecenie('restore-file', plik, '--empty-store', **cel)[0])
        wynik = self.polecenie('restore-file', plik, '--empty-store', '--apply', '--last-generation', '41', **cel)[0]
        self.assertEqual((wynik['new_generation'], self.polecenie('check', **cel)[0]['generation']), (42, 42))

    def test_cykl_od_razu_a_pakiet_wieczorem(self):
        """README: po restore-meta cykl pracuje od razu, a pełne okno buduje jeden wieczorny cykl z GI_BRIEF_SINCE."""
        _, slot, _ = self.bez_mety()
        self.teraz, koniec = datetime(2026, 12, 6, 8, 0, tzinfo=timezone.utc), '2026-12-05T19:46:00Z'
        self.assertIsNone(self.polecenie('restore-meta', slot, '--apply', '--allow-older')[1])
        self.dobre(2, 'xz-ab', GI_BRIEF='1')
        self.teraz = self.teraz.replace(hour=19, minute=40)
        self.dobre(1, 'xz-ab', GI_BRIEF='1')
        self.assertEqual([k for k in self.bramka.store if 'brief' in k], [])
        self.dobre(1, 'xz-ab', GI_BRIEF='1', GI_BRIEF_SINCE=koniec)
        self.assertEqual(json.loads(self.bramka.store['gi/brief/2026-12-06.json'])['window'], {'since': koniec, 'until': '2026-12-06T20:06:00Z'})
        self.assertEqual(self.meta()['last_brief_until'], '2026-12-06T20:06:00Z')

    def test_polecenia_z_README_po_kolei(self):
        """Właściciel kopiuje polecenia z README. Tu idą w tej samej kolejności, razem z ustawianymi po drodze zmiennymi: sprawdzenie,
        eksport trzech generacji, próba w katalogu i odtworzenie trzeciej w magazynie."""
        trzecia, przed = self.baza('third'), dict(self.bramka.store)
        rozdzial = (TESTY.parent / 'README.md').read_text(encoding='utf-8').split('\n#### Baza z chmury', 1)[1].split('\n#### ', 1)[0]
        proba, wszystkie = rozdzial.split('\n4. ')[1].split('\n5. ')[0], []
        for tekst in (rozdzial.split('\n4. ')[0], proba, rozdzial.split('\n5. ')[1].split('\n6. ')[0]):
            if tekst is not proba and wszystkie:
                self.assertEqual(self.bramka.store, przed, 'do tej pory magazyn był tylko czytany')
            blok = [w.strip().replace('$HOME', self.tmp.as_posix()) for w in re.findall(r'^ +(?:python -m runner|\$env:).*$', tekst, re.M)]
            env = dict(re.findall(r'^\$env:(\w+) = "(.*)"$', '\n'.join(blok), re.M))
            for args in (shlex.split(w)[3:] for w in blok if w.startswith('python')):
                (self.tmp / 'gi-chmura').mkdir(exist_ok=True)
                wynik, odmowa = self.polecenie(*args, **env)
                self.assertEqual((odmowa, wynik is None), (None, False), args)
                wszystkie.append(args[0])
        self.assertEqual(wszystkie, ['check-all', 'export', 'export', 'export', 'restore-file', 'check-all', 'restore-third', 'restore-third', 'check-all'])
        self.assertEqual((self.baza(), self.meta()['run']), (trzecia, 'restore-third'))

    def test_przywrocenie_z_pliku_tuz_po_wlaczeniu(self):
        """Oba sloty A/B są jeszcze wskazane jako poprzednia i trzecia. Kopia z pliku zajmuje slot trzeciej, więc meta jej nie wymienia."""
        self.bramka.store.clear()
        self.dobre(3, 'xz-ab'); self.dobre(1)
        self.assertEqual([self.meta()[pole]['slot'] for pole in POLA[1:]], ['A', 'B'])
        plik, poprzednia = self.tmp / 'kopia.gz', self.baza('prev')
        plik.write_bytes(dbstore.compress(poprzednia, 'gzip'))
        self.assertIsNone(self.polecenie('restore-file', plik, '--apply', '--allow-older')[1])
        self.assertEqual((self.meta()['store']['slot'], self.baza(), self.generacje()), ('B', poprzednia, [5, 4]))

    def test_przywrocenie_poprzedniej_i_z_pliku_w_dzialajacym_magazynie(self):
        poprzednia, biezaca = self.baza('prev'), self.baza()
        self.assertIsNone(self.polecenie('restore-prev', '--apply', '--allow-older')[1])
        self.assertEqual((self.baza(), self.baza('prev'), self.generacje()), (poprzednia, biezaca, [8, 7, 4]))
        self.dobre(2)
        plik = self.tmp / 'kopia.sqlite3'
        plik.write_bytes(biezaca)
        self.assertIsNone(self.polecenie('restore-file', plik, '--apply', '--allow-older')[1])
        self.assertEqual((self.baza(), self.meta()['store']['format'], len(self.generacje())), (biezaca, 'gi-db/2', 3))
        self.assertEqual(self.dobre(1)['layout'], 'xz-gen')
        self.dobre(2)
        self.assertEqual(self.smieci(), [])

    def test_odmowy(self):
        pelny = dict(self.bramka.store)
        for magazyn in ({SPIS: pelny[SPIS]}, pelny):        # sam spis to też ślad bazy
            self.bramka.store = dict(magazyn)
            self.assertIn('nie jest pusty', self.polecenie('restore-file', __file__, '--empty-store', '--apply', '--allow-older')[1])
            self.assertEqual(self.bramka.store, magazyn)
        self.assertIn('--apply tylko przy wstrzymanym cyklu',
                      self.polecenie('restore-file', __file__, '--empty-store', '--apply', GI_CYCLE_PAUSED='0')[1])
        for args in (('export', 'czwarta', 'plik'), ('export', 'third'), ('restore-third', '--empty-store'), ('restore-meta',)):
            self.assertIn('python -m runner.dbstore check', self.polecenie(*args)[1])
        self.dobre(3, 'xz-ab')
        self.assertIn('nie wymienia trzeciej', self.polecenie('restore-third', '--apply', '--allow-older')[1])


class Czytelnicy(Magazyn):
    def test_narzedzia_czytaja_nowy_uklad(self):
        self.dobre(3, 'xz-ab'); self.dobre(2)
        pakiet = load_tool('Build-CloudGiPackage').load_consistent(self.polacz(), datetime(2026, 12, 5, tzinfo=timezone.utc))
        self.assertEqual(pakiet, (self.meta(), self.baza()))
        kontrola, wynik = load_tool('Check-GiRunner24h'), self.tmp / 'doba.json'
        (self.tmp / 'actions.json').write_text('{"runs": []}', encoding='utf-8')

        def request(url, _token=None):
            return self.bramka.store[url.split('/v/', 1)[1]] if url.split('/v/', 1)[1] in self.bramka.store else self.brak(url)
        with mock.patch.object(kontrola, 'request', request), mock.patch.dict(os.environ, {'GI_STORE_TOKEN': 'test'}), \
                mock.patch.object(kontrola, 'database_report', return_value={'integrity_ok': True, 'all_active_sources_ok': True}), \
                mock.patch.object(sys, 'argv', ['Check-GiRunner24h', '2026-12-03T00:00:00Z', '2026-12-04T00:00:00Z', '--actions-json',
                                                str(self.tmp / 'actions.json'), '--out', str(wynik)]), \
                contextlib.redirect_stdout(io.StringIO()):
            kontrola.main()
        raport = json.loads(wynik.read_text(encoding='utf-8'))
        self.assertNotIn('private_check_error', raport)
        self.assertEqual((raport['kv']['layout'], raport['kv']['compressed_bytes']), ('xz-gen', self.meta()['store']['stored_bytes']))

    def brak(self, url):
        raise HTTPError(url, 404, 'Not Found', {}, None)

    def test_wolny_slot(self):
        """Zapis w A/B nie rusza niczego, co wskazuje meta, a gdy oba sloty są zajęte, ustępuje najstarsza generacja."""
        for sloty, wolny in (((), 'A'), (('A',), 'B'), (('B', 'A'), 'A'), (('A', 'g/1', 'B'), 'B'), (('g/2',), 'A'), (('g/2', 'A'), 'B'),
                             (('g/2', 'B', 'A'), 'A'), (('g/2', 'A', 'B'), 'B'), (('g/3', 'g/2', 'A'), 'B'), (('g/3', 'g/2', 'g/1'), 'A')):
            with self.subTest(sloty):
                self.assertEqual(dbstore.free_slot({pole: {'slot': slot} for pole, slot in zip(POLA, sloty)}), wolny)

    def test_manifest_tylko_z_wlasna_para_formatu_i_nazwy(self):
        dobry, _ = dbstore.manifest('g/12-' + 'a' * 16, [b'x', b'y'])
        dbstore.check_store(dobry)
        self.assertEqual(dbstore.layout({'store': dobry}), 'xz-gen')
        for zmiana in ({'format': 'gi-db/2'}, {'format': 'gi-db/4'}, {'slot': 'A'}, {'slot': 'g/12-' + 'A' * 16}, {'slot': 'g/12'},
                       {'slot': 'g/0-' + 'a' * 16}, {'slot': 'g/12-' + 'a' * 16 + '/..'}, {'slot': None}, {'slot': ['A']}):
            zly = {**dobry, **zmiana}
            zly['parts'] = [{**p, 'key': dbstore.part_key(zly['slot'], i)} for i, p in enumerate(dobry['parts'])]
            with self.subTest(zmiana), self.assertRaises(dbstore.Inconsistent):
                dbstore.check_store(zly)


if __name__ == '__main__':
    unittest.main()
