"""R48 (wydajność, 22 XII 2026): zapisujący nie tworzy generacji, której żaden czytelnik nie odczyta.

`dbstore.read_db` odrzuca bazę większą niż RAW_READ_LIMIT (rozmiar po rozpakowaniu), ale zapis i `size_state` patrzyły tylko
na bajty po kompresji. Próba na syntetycznie powiększonej bazie: cykl zapisał generację 556 879 872 B kodem 0, a każdy
następny kończył się kodem 3 i nic nie zbierał. Baza 512 MiB zajmuje po xz ok. 74 % pułapu części, więc ostrzeżenie (75 %)
nie wyprzedzało zatrzymania. Atrapa KV w katalogu tymczasowym, bez sieci i produkcji.
python -m unittest tests.test_claude_r48_limit_odczytu_20261222 -v"""
import json, sys, unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(ROOT / 'tools'))
import gi_dispatcher_watch as watch  # noqa: E402
from runner import dbstore  # noqa: E402
from test_dbstore import Base  # noqa: E402


class LimitOdczytu(Base):
    def setUp(self):
        super().setUp()
        self.assertEqual((self.cycle('xz-ab'), self.cycle('xz-ab')), (0, 0))

    def pliki(self):
        return {p.name: p.read_bytes() for p in self.kvdir.iterdir()}

    def cykl(self, limit, payload=8000):
        """Kod cyklu i to, co wypisał, przy limicie odczytu `limit` (bajty rozpakowanej bazy)."""
        with mock.patch.object(dbstore, 'RAW_READ_LIMIT', limit), mock.patch('builtins.print') as p:
            code = self.cycle('xz-ab', payload=payload)
        return code, [str(c.args[0]) for c in p.call_args_list if c.args]

    def test_bazy_nieczytelnej_dla_czytelnikow_cykl_nie_zapisuje(self):
        meta, przed = self.meta(), self.pliki()
        limit = meta['bytes'] + 1000                    # bieżąca generacja mieści się w limicie, następna już nie
        code, out = self.cykl(limit)
        self.assertEqual(code, 7, 'odmowa zapisu jak przy bazie za dużej po kompresji')
        self.assertTrue(any(x.startswith('::error::') and str(limit) in x for x in out), out)
        self.assertIn('baza bez zmian', json.loads(out[-1])['error'])
        self.assertEqual({k: v for k, v in self.pliki().items() if k != 'gi__meta.json'},
                         {k: v for k, v in przed.items() if k != 'gi__meta.json'}, 'części bajt w bajt bez zmian')
        with mock.patch.object(dbstore, 'RAW_READ_LIMIT', limit):
            po = dbstore.load_consistent(self.kv.get, wait=0)[0]
        po.pop(dbstore.REFUSAL)                         # jedyna zmiana: notatka o odmowie (R50)
        self.assertEqual(po, meta, 'ostatnia generacja nadal czytelna')
        self.assertEqual(self.cycle('xz-ab'), 0, 'po podniesieniu limitu albo zmniejszeniu bazy cykl zapisuje dalej')

    def test_ostrzezenie_i_alarm_licza_rozpakowana_baze(self):
        for udzial, stan, kod, znak in ((0.80, 'warn', 0, '::warning::'), (0.95, 'alarm', 6, '::error::')):
            baza = self.meta()['bytes'] + 20 * 8000     # tyle dopisze najbliższy cykl (z dokładnością do stron SQLite)
            code, out = self.cykl(int(baza / udzial))
            self.assertEqual((code, self.meta()['size_state']), (kod, stan), out)
            self.assertTrue(any(x.startswith(znak) and str(self.meta()['bytes']) in x for x in out), out)
            self.assertLess(self.meta()['store']['stored_bytes'], 0.1 * dbstore.MAX_PARTS * dbstore.PART_BYTES,
                            'próg pochodzi z rozpakowanej bazy, nie z części')

    def test_zgloszenie_dla_wlasciciela_podaje_rozpakowana_baze(self):
        _, out = self.cykl(int((self.meta()['bytes'] + 20 * 8000) / 0.80))
        github = mock.Mock()
        github.jobs.return_value = [{'name': 'cycle', 'id': 1}]
        github.job_log.return_value = '\n'.join('2026-12-22T20:00:00.0Z ' + x for x in out)
        stan = watch.evaluate_storage(github, [{'id': 7, 'status': 'completed', 'conclusion': 'success',
                                                'created_at': '2026-12-22T20:00:00Z'}], datetime(2026, 12, 22, 21, tzinfo=timezone.utc))
        self.assertEqual([a['code'] for a in stan['alarms']], ['STORAGE_SIZE'])
        self.assertIn(f"rozpakowana baza {self.meta()['bytes']} B", watch.storage_issue_body(stan))

    def test_prog_przy_prawdziwych_stalych(self):
        czesci = 40 * dbstore.MIB                       # 67 % pułapu części: samo w sobie `ok`
        for bajty, stan in ((0, 'ok'), (383 * dbstore.MIB, 'ok'), (384 * dbstore.MIB, 'warn'), (461 * dbstore.MIB, 'alarm')):
            self.assertEqual(dbstore.size_alarm(20 * dbstore.MIB, czesci, 'xz-ab', raw_bytes=bajty), stan)

    def test_przywrocenie_kopii_ponad_limit_nic_nie_zapisuje(self):
        kopia = Path(self.tmp.name) / 'kopia.sqlite3'
        kopia.write_bytes(dbstore.load_consistent(self.kv.get, wait=0)[1])
        przed = self.pliki()
        with mock.patch.object(dbstore, 'RAW_READ_LIMIT', kopia.stat().st_size - 1), mock.patch('builtins.print'), \
                self.assertRaises(dbstore.TooLarge):
            dbstore.main(['restore-file', str(kopia), '--apply', '--allow-older'])
        self.assertEqual(self.pliki(), przed)

    def test_przywrocona_kopia_ma_stan_z_rozpakowanej_bazy(self):
        kopia = Path(self.tmp.name) / 'kopia.sqlite3'
        kopia.write_bytes(dbstore.load_consistent(self.kv.get, wait=0)[1])
        limit = int(kopia.stat().st_size / 0.95)
        for polecenie in (['restore-file', str(kopia)], ['restore-prev']):
            with mock.patch.object(dbstore, 'RAW_READ_LIMIT', limit), mock.patch('builtins.print'):
                dbstore.main([*polecenie, '--apply', '--allow-older'])
            self.assertIn(self.meta()['size_state'], ('warn', 'alarm'), polecenie[0])


if __name__ == '__main__':
    unittest.main()
