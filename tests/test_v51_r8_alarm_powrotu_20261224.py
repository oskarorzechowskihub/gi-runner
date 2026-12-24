"""V51 R8/R9 (audytor): powrót cyklu do poprzedniej generacji (dbstore.fall_back) zostawia ślad w dzienniku mety i zgłoszenie
magazynu przez 3 doby.

Bez tego cały incydent z 24 XII 2026 (nadpisany slot, kod 3, powrót) kończy się bez zgłoszenia: cykl powrotu ma kod 0 i tylko
::warning:: w logu, a dispatcher-watch czyta ostatni cykl, który jest już zwykły. Rewizja R9: dziennik (do 10 wpisów) zamiast
jednego pola, żeby kolejny powrót nie zasłonił wcześniejszego, z zakresem utraty (to_data_at .. damaged_at); okno 72 h, bo watch
z harmonogramu GitHuba ma przerwy. Bramka w pamięci z testów R49/R57, bez sieci.
python -m unittest tests.test_v51_r8_alarm_powrotu_20261224 -v"""
import io, json, os, sys, unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

TESTY = Path(__file__).resolve().parent
sys.path[:0] = [str(TESTY.parent), str(TESTY)]
import test_claude_r49_generacje_20261223 as r49  # noqa: E402
import test_claude_r57_slot_bazy_20261224 as r57  # noqa: E402
from runner import dbstore  # noqa: E402
from test_dbstore import load_tool  # noqa: E402

watch = load_tool('gi_dispatcher_watch')


def alarmy(summary, now):
    github = mock.Mock()
    github.jobs.return_value = [{'name': 'cycle', 'id': 1}]
    github.job_log.return_value = '2026-12-05T12:00:00.0000000Z ' + json.dumps(summary)
    run = {'id': 7, 'status': 'completed', 'conclusion': 'success', 'created_at': '2026-12-05T12:00:00Z'}
    return [a for a in watch.evaluate_storage(github, [run], now)['alarms'] if a['code'] == 'STORAGE_FELL_BACK']


class AlarmPowrotu(r49.Magazyn):
    uszkodz, nadpisana = r57.Powrot.uszkodz, r57.Powrot.nadpisana     # bez dziedziczenia: testy R57 nie uruchamiają się drugi raz

    def powrot(self, cykle=3):
        """Uszkodzenie bieżącej i cykl powrotu: oczekiwany wpis dziennika."""
        self.uszkodz(cykle=cykle)
        przed = self.meta()
        kod, out, tekst = self.cykl('xz-ab')
        self.nadpisana()
        self.assertEqual(kod, 0, tekst)
        wpis = {'damaged': przed['generation'], 'damaged_at': przed['at'], 'to': przed['generation'] - 1,
                'to_data_at': przed['prev_store']['data_at'], 'at': self.meta()['at']}
        self.assertEqual(out['fell_back_log'][0], wpis, tekst)
        return wpis

    def test_powrot_i_nastepny_cykl_niosa_slad(self):
        wpis = self.powrot()
        self.assertEqual(self.meta()['fell_back_log'], [wpis])
        self.assertLess(wpis['to_data_at'], wpis['damaged_at'], 'zakres utraty')
        nastepny = self.dobre(1, 'xz-ab')
        self.assertNotIn('fell_back', nastepny)
        self.assertEqual(nastepny['fell_back_log'], [wpis])

    def test_odmowa_zapisu_po_powrocie_niesie_dziennik(self):
        wpis = self.powrot()
        with mock.patch.object(dbstore, 'stage_xz', side_effect=dbstore.TooLarge('próba')):
            kod, out, tekst = self.cykl('xz-ab')
        self.assertEqual((kod, out['size_state']), (7, 'refused'), tekst)
        self.assertEqual(out['fell_back_log'], [wpis])

    def test_drugi_powrot_nie_zaslania_pierwszego(self):
        pierwszy = self.powrot()
        drugi = self.powrot(cykle=1)
        self.assertEqual(self.meta()['fell_back_log'], [drugi, pierwszy])
        self.assertEqual(self.dobre(1, 'xz-ab')['fell_back_log'], [drugi, pierwszy])

    def test_dziennik_ma_najwyzej_10_wpisow(self):
        self.dobre(3, 'xz-ab')
        stare = [{'damaged': n, 'at': '2026-12-01T00:00:00Z'} for n in range(12)]
        meta = {**self.meta(), 'fell_back_log': stare}
        self.bramka.store[r49.META] = json.dumps(meta).encode()
        self.assertEqual(self.dobre(1, 'xz-ab')['fell_back_log'], stare, 'zwykły cykl niczego nie dopisuje ani nie tnie')
        self.powrot(cykle=1)
        self.assertEqual(len(self.meta()['fell_back_log']), 10)
        self.assertEqual(self.meta()['fell_back_log'][1:], stare[:9])

    def test_zwykle_cykle_bez_sladu(self):
        self.assertNotIn('fell_back_log', self.dobre(3, 'xz-ab'))

    def test_zgloszenie_przez_3_doby(self):
        teraz = datetime.fromisoformat('2026-12-08T10:00:00+00:00')
        podstawa = {'exit': 0, 'generation': 9, 'size_state': 'ok'}
        for at, ile in (('2026-12-08T09:00:00Z', 1), ('2026-12-05T10:00:00Z', 1), ('2026-12-05T09:59:00Z', 0),
                        ('2026-12-09T09:00:00Z', 0), ('wczoraj', 0), (None, 0), ('2026-12-08T09:00:00', 0)):
            with self.subTest(at=at):
                self.assertEqual(len(alarmy({**podstawa, 'fell_back_log': [{'damaged': 9, 'to': 8, 'at': at}]}, teraz)), ile)
        dwa = [{'damaged': 9, 'damaged_at': '2026-12-08T08:00:00Z', 'to': 8, 'to_data_at': '2026-12-08T07:00:00Z',
                'at': '2026-12-08T09:00:00Z'},
               {'damaged': 5, 'to': 4, 'at': '2026-12-07T09:00:00Z'}, {'damaged': 2, 'to': 1, 'at': '2026-12-01T09:00:00Z'}]
        znalezione = alarmy({**podstawa, 'fell_back_log': dwa}, teraz)
        self.assertEqual(len(znalezione), 2, 'oba powroty z okna, najstarszy poza nim')
        self.assertIn('2026-12-08T07:00:00Z', znalezione[0]['detail'])
        self.assertIn('2026-12-08T08:00:00Z', znalezione[0]['detail'])
        self.assertEqual(alarmy(podstawa, teraz), [])
        for zly in ('tak', {'at': '2026-12-08T09:00:00Z'}, ['tak', None, 3]):
            with self.subTest(zly=zly):
                self.assertEqual(alarmy({**podstawa, 'fell_back_log': zly}, teraz), [])


class OsobneZgloszenie(unittest.TestCase):
    """Odbiór paczki K: powrót bazy we wspólnym zgłoszeniu z miejscem zatrzymywał alarm miejsca (ValueError przy stanie ok),
    a odmowa zapisu i nowy powrót nie dawały powiadomienia (sama zmiana treści)."""
    TERAZ = datetime.fromisoformat('2026-12-08T10:00:00+00:00')

    def setUp(self):
        self.otwarte, self.kroki = {}, []       # tytuł → treść; kroki: (działanie, tytuł)
        numery = [watch.STORAGE_TITLE, watch.FELL_BACK_TITLE, watch.TITLE]
        self.gh = mock.Mock()
        self.gh.jobs.return_value = [{'name': 'cycle', 'id': 1}]
        self.gh.open_alarm = lambda title=watch.TITLE: ({'number': numery.index(title), 'body': self.otwarte[title]} if title in self.otwarte
                                                        else None)
        self.gh.create = lambda body, title=watch.TITLE: (self.otwarte.update({title: body}), self.kroki.append(('otwarte', title)))
        self.gh.update = lambda nr, body: self.otwarte.update({numery[nr]: body})
        self.gh.comment = lambda nr, tekst: self.kroki.append(('komentarz', numery[nr]))
        self.gh.resolve = lambda nr, tekst: (self.otwarte.pop(numery[nr]), self.kroki.append(('zamknięte', numery[nr])))

    def sprawdz(self, size_state, *powroty, po=timedelta(0), bledy=0):
        teraz = self.TERAZ + po
        self.gh.runs.return_value = [{'id': 7, 'event': 'schedule', 'status': 'completed', 'conclusion': 'success',
                                      **dict.fromkeys(('created_at', 'updated_at'), (teraz - timedelta(minutes=5)).isoformat())}]
        self.gh.job_log.return_value = json.dumps({'exit': 0, 'generation': 9, 'size_state': size_state, 'fell_back_log': [
            {'damaged': 9, 'to': 8, 'at': at} for at in powroty]})
        self.kroki.clear()
        wydruk = io.StringIO()
        with mock.patch.dict(os.environ, {'GI_DRIVE_FIRST_CLOUD_EDITION': ''}):
            self.assertEqual(watch.main([], now=teraz, github=self.gh, out=wydruk), 0)
        self.assertEqual(wydruk.getvalue().count('nie wykonał sprawdzenia'), bledy)
        return [k for k in self.kroki if k[1] != watch.TITLE]

    def test_miejsce_i_powrot_nie_zaslaniaja_sie(self):
        miejsce, powrot, a, b = watch.STORAGE_TITLE, watch.FELL_BACK_TITLE, '2026-12-08T09:00:00Z', '2026-12-08T09:30:00Z'
        self.assertEqual(self.sprawdz('warn'), [('otwarte', miejsce)])
        self.assertEqual(self.sprawdz('warn', a), [('otwarte', powrot)], 'powrót powiadamia także przy otwartym ostrzeżeniu o miejscu')
        self.assertNotIn('STORAGE_FELL_BACK', self.otwarte[miejsce])
        self.assertNotIn('STORAGE_SIZE', self.otwarte[powrot])
        self.assertEqual(self.sprawdz('warn', a), [], 'ten sam powrót nie powiadamia drugi raz')
        self.assertEqual(self.sprawdz('ok', a), [('zamknięte', miejsce)], 'miejsce wraca do normy mimo wpisu o powrocie')
        self.assertEqual(self.sprawdz('refused', a), [('otwarte', miejsce)], 'odmowa zapisu ma własne nowe zgłoszenie')
        self.assertEqual(self.sprawdz('refused', b, a), [('komentarz', powrot)], 'nowy powrót to nowa utrata danych')
        self.assertEqual(self.sprawdz('refused', b, a, po=timedelta(hours=71, minutes=15)), [], 'późniejszy powrót jest jeszcze w oknie')
        self.assertEqual(self.sprawdz('refused', b, a, po=timedelta(hours=73)), [('zamknięte', powrot)])

    def test_blad_jednego_zgloszenia_nie_zatrzymuje_drugiego(self):
        otworz = self.gh.create

        def awaria(body, title=watch.TITLE):
            if title == watch.STORAGE_TITLE:
                raise OSError('przerwane połączenie')
            otworz(body, title)
        self.gh.create = awaria
        self.assertEqual(self.sprawdz('refused', '2026-12-08T09:00:00Z', bledy=1), [('otwarte', watch.FELL_BACK_TITLE)])


if __name__ == '__main__':
    unittest.main()
