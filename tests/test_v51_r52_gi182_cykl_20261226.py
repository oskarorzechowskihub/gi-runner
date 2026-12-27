"""GI-182: całe cykle przy milczącym wykazie prac Rady Ministrów, od zapytania do zapisanej generacji. Bez sieci.
python -m unittest tests.test_v51_r52_gi182_cykl_20261226 -v

Prawdziwe są: cykl (runner.cycle.main), polecenie `gi_sources run --due`, planista, czytniki, baza i magazyn (katalog testowy); każdy cykl
zaczyna od pustego dysku, jak w GitHub Actions. Podstawione są tylko odpowiedzi stron i zegar źródeł. Sprawdzane po każdym cyklu:
- ostatni dobry wykaz zostaje w zapisanej generacji, a jego ostatni udany odczyt się nie przesuwa;
- cykl, w którym nikt nie odpowiedział, i cykl bez ani jednego zapytanego źródła nie liczą się jako sukces;
- log mówi, na czym stanęła próba (GI-183, GI-196), bez adresu i bez treści błędu;
- po poprawnym odczycie seria porażek się zeruje, nowe dane wchodzą, a ostrzeżenie o ciszy znika.
Porażki samego źródła (503, 429, ucięty plik) sprawdza tests/test_v51_r47_01_rm_przerwy_wykazu_20261225.py.
"""
import contextlib
import functools
import io
import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for folder in (ROOT, ROOT / 'tests', ROOT / 'tools'):
    sys.path.insert(0, str(folder))
import gi_dispatcher_watch as watch  # noqa: E402
import test_dbstore  # noqa: E402
from gi_sources import __main__ as cli, transport  # noqa: E402
from gi_sources.adapters.fcdo import FcdoAdviceUpdates  # noqa: E402
from gi_sources.adapters.govpl import RmLegislativeAgenda  # noqa: E402
from gi_sources.runner import Scheduler  # noqa: E402
from gi_sources.transport import TransportError  # noqa: E402
from runner import cycle, telemetry  # noqa: E402
from test_claude_review_sources_20261218 import Clock, FakeSource, reply  # noqa: E402
from test_v51_r47_01_rm_przerwy_wykazu_20261225 import GOOD, PAGE, register, timeout  # noqa: E402
from test_v51_r52_gi182_adresy_20261226 import broken  # noqa: E402

AGENDA, OTHER = 'gov-rm-legislative-agenda', 'fcdo-advice-updates'


def mute(_url, _match):
    raise TransportError('TIMEOUT', transient=True, phase='response')       # jak https_sender: połączenie jest, odpowiedzi brak


class Cycles(test_dbstore.Base):
    def setUp(self):
        super().setUp()
        self.clock = Clock(datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=60))
        self.source = FakeSource(self.clock)
        self.adapters = {AGENDA: RmLegislativeAgenda(), OTHER: FcdoAdviceUpdates()}
        self.source.on(r'/register-file/', GOOD)
        self.other_answers(True)

    def agenda_answers(self, page, file=None):
        self.source.on(r'/web/premier/wplip-rm$', page)
        if file is not None:
            self.source.on(r'/register-file/', file)

    def other_answers(self, yes):
        def advice(_url, _match):
            stamp = (self.clock.now() - timedelta(hours=1)).strftime('%Y-%m-%dT%H:%M:%SZ')
            return reply({'results': [{'title': 'Kenya travel advice', 'link': '/foreign-travel-advice/kenya', 'public_timestamp': stamp}], 'total': 1})
        self.source.on(r'/api/search\.json\?', advice if yes else timeout)

    def cycle(self, hours=0.0):
        """(kod wyjścia, podsumowanie z zapisanej mety) cyklu po `hours` godzinach."""
        self.clock.advance(hours * 3600)
        shutil.rmtree(self.data, ignore_errors=True)

        def gi(*args, timeout=0):
            scheduler = functools.partial(Scheduler, sender=self.source, now=self.clock.now, sleeper=self.clock.sleep,
                                          monotonic=self.clock.monotonic)
            with mock.patch.object(cli, 'build_adapters', return_value=self.adapters), mock.patch.object(cli, 'Scheduler', scheduler), \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                code = cli.main(['--data-dir', str(cycle.DATA), *args])
            return subprocess.CompletedProcess(args, code, stdout=out.getvalue(), stderr='')
        with mock.patch.dict('os.environ', {'GI_DB_LAYOUT': 'xz-ab'}), mock.patch.object(cycle, 'gi', side_effect=gi), \
                mock.patch('builtins.print'):
            code = cycle.main()
        return code, self.meta()['summary']

    def saved(self):
        """Z zapisanej generacji: (numer, wykaz, stan wykazu, znaki cykli z dziennika)."""
        meta, raw = self.snapshot()
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'zapisana.sqlite3'
            path.write_bytes(raw)
            con = sqlite3.connect(path)
            con.row_factory = sqlite3.Row
            rows = [tuple(r) for r in con.execute('SELECT canonical_id, payload_json FROM records WHERE source_id=? ORDER BY 1', (AGENDA,))]
            state = dict(con.execute('SELECT * FROM source_state WHERE source_id=?', (AGENDA,)).fetchone())
            con.close()
            packed = telemetry.measure(path, self.clock.now() + timedelta(minutes=1))['cycles']
        return meta['generation'], rows, state, ''.join(c for c in packed if c.isalpha())

    def copy(self):
        path = Path(self.tmp.name) / 'kopia.sqlite3'
        path.write_bytes(self.snapshot()[1])
        return path

    @staticmethod
    def phases(detail):
        return {key: detail[key] for key in detail if key.endswith('_phase')}

    def test_the_last_good_register_survives_the_outage_and_comes_back(self):
        self.agenda_answers(PAGE)
        self.assertEqual(self.cycle()[0], 0)
        generation, good, state, marks = self.saved()
        success = state['last_success_at']
        self.assertEqual((generation, len(good), marks), (1, 2, 'S'))
        self.agenda_answers(mute)
        for streak in range(1, 9):
            code, summary = self.cycle(6.5)
            self.assertEqual((code, summary['failed'], summary['sources']), (1, {AGENDA: 'TIMEOUT'}, 2))
            self.assertEqual(summary['failed_detail'][AGENDA]['timeout_phase'], 'response')
            number, rows, state, _marks = self.saved()
            self.assertEqual((number, rows), (1 + streak, good))                    # nowa generacja niesie ten sam, ostatni dobry wykaz
            self.assertEqual((state['last_success_at'], state['consecutive_failures']), (success, streak))
        self.assertEqual(sorted(summary['silent']), [AGENDA])                       # ponad 48 h ciszy: nazwana
        self.agenda_answers(PAGE, register({'UD101': 'I kwartał 2027', 'UD102': 'I kwartał 2027', 'UD103': 'II kwartał 2027'}))
        code, summary = self.cycle(6.5)
        number, rows, state, marks = self.saved()
        self.assertEqual((code, summary['ok'][AGENDA], 'failed' in summary), (0, 'OK', False))
        self.assertEqual([json.loads(row[1])['planned_adoption'] for row in rows], ['I kwartał 2027', 'I kwartał 2027', 'II kwartał 2027'])
        self.assertEqual((number, len(rows), state['consecutive_failures'], state['backoff_until']), (10, 3, 0, None))
        self.assertGreater(state['last_success_at'], success)
        self.assertEqual((marks, summary['silent']), ('SEEEEEEEES', {}))

    def test_no_answer_and_no_question_are_never_a_success(self):
        self.agenda_answers(PAGE)
        self.cycle()
        _generation, good, before, _marks = self.saved()
        self.agenda_answers(timeout)
        self.other_answers(False)
        code, summary = self.cycle(6.5)                                             # zapytano wszystkie, nie odpowiedziało żadne
        self.assertEqual((code, summary['sources'], sorted(summary['failed'])), (1, 2, sorted((AGENDA, OTHER))))
        self.assertNotIn('ok', summary)
        self.assertEqual((self.saved()[1], self.saved()[3]), (good, 'SX'))
        code, summary = self.cycle(0.1)                                             # oba czekają na ponowienie: nikogo nie zapytano
        number, rows, state, marks = self.saved()
        self.assertEqual((code, summary['sources'], summary['statuses']), (0, 0, {}))
        self.assertFalse({'ok', 'failed'} & set(summary))
        self.assertEqual((number, rows, state['last_success_at'], state['consecutive_failures']), (3, good, before['last_success_at'], 1))
        self.assertEqual(marks, 'SX')                                               # dziennik nie dopisuje takiego cyklu
        self.assertEqual([watch.run_state('success', '.'), watch.run_state('failure', 'X'), watch.run_state('success', 'X')], ['EMPTY'] * 3)
        self.assertNotIn('EMPTY', watch.ENGINE_OK)

    def test_a_broken_connection_is_named_from_the_socket_to_the_summary(self):
        """GI-196: prawdziwy https_sender w całym cyklu. Zmienia się tylko `network_phase`; bez etapu z połączenia nie ma go też w podsumowaniu."""
        def real(url, _match):
            return transport.https_sender(url, {}, 5.0, 1 << 20)

        def unknown(_url, _match):
            raise OSError('coś innego')
        self.agenda_answers(PAGE)
        self.cycle()
        good = self.saved()[1]
        for streak, where in enumerate(('connect', 'tls', 'response', 'body', None), 1):
            with self.subTest(where=where), broken(where) if where else contextlib.nullcontext():
                self.agenda_answers(real if where else unknown)
                code, summary = self.cycle(6.5)
                self.assertEqual((code, summary['exit'], summary['failed'], summary['statuses']['FAILED_SOURCE_UNAVAILABLE']),
                                 (1, 1, {AGENDA: 'NETWORK_UNAVAILABLE'}, 1))
                self.assertEqual(self.phases(summary['failed_detail'][AGENDA]), {'network_phase': where} if where else {})
                for secret in ('127.0.0.1', 'wplip', 'tajna', 'reset', 'refused', 'IncompleteRead', 'coś innego'):
                    self.assertNotIn(secret, json.dumps(summary, ensure_ascii=False))
                _number, rows, state, _marks = self.saved()
                self.assertEqual((rows, state['consecutive_failures']), (good, streak))
                path = self.copy()                                                  # dziennik w zapisanej bazie: nadal trzy próby bez odpowiedzi
                attempts = cycle.failure_detail(path, [(AGENDA, state['last_run_id'])], self.clock.now())[AGENDA]['last_attempts']
                self.assertEqual([row[:3] for row in attempts], [[n, 'NETWORK_UNAVAILABLE', None] for n in (1, 2, 3)])
                with contextlib.closing(sqlite3.connect(path)) as con:
                    self.assertEqual(con.execute('SELECT error_detail, bytes_fetched FROM runs WHERE run_id=?', (state['last_run_id'],)).fetchone(),
                                     ('attempts=3' + (' phase=' + where if where else ''), 0))

    def test_a_stage_is_never_guessed(self):
        """Baza sprzed zmiany nie ma etapu przy NETWORK_UNAVAILABLE, a obce słowo i inny błąd go nie dają. Dawny etap TIMEOUT zostaje."""
        self.agenda_answers(timeout)
        self.cycle()
        path = self.copy()
        with contextlib.closing(sqlite3.connect(path)) as con:
            run = con.execute('SELECT run_id FROM runs WHERE source_id=?', (AGENDA,)).fetchone()[0]
            for code, why, expected in (('NETWORK_UNAVAILABLE', 'attempts=3', {}), ('NETWORK_UNAVAILABLE', None, {}), (None, None, {}),
                                        ('NETWORK_UNAVAILABLE', 'attempts=3 phase=dns', {}), ('INTERNAL_ERROR', 'attempts=3 phase=tls', {}),
                                        ('NETWORK_UNAVAILABLE', 'attempts=3 phase=tls', {'network_phase': 'tls'}),
                                        ('TIMEOUT', 'attempts=3', {}), ('TIMEOUT', 'attempts=3 phase=tls', {'timeout_phase': 'tls'})):
                with self.subTest(code=code, why=why):
                    con.execute('UPDATE runs SET error_code=?, error_detail=? WHERE run_id=?', (code, why, run))
                    con.commit()
                    self.assertEqual(self.phases(cycle.failure_detail(path, [(AGENDA, run)], self.clock.now())[AGENDA]), expected)
        self.assertEqual(cycle.failure_detail(path, [(AGENDA, 'nie ma takiego')], self.clock.now())[AGENDA]['last_attempts'], [])


if __name__ == '__main__':
    unittest.main()
