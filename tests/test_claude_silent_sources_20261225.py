"""Źródło, które milczy dłużej niż jego granica świeżości (SOURCE_SILENT). Bez sieci.
python -m unittest tests.test_claude_silent_sources_20261225 -v

23–25 XII 2026 wykaz prac Rady Ministrów nie odpowiadał ponad dwie doby (dziewięć prób z rzędu), a żaden alarm tego nie
zgłosił: cykle z innymi źródłami były udane. Teraz:
- cykl podaje w `silent` każde włączone źródło bez udanego odczytu ponad jego własną granicę (runner.cycle.silent_sources);
- istniejący alarm prowadzi z tego jedno zgłoszenie: otwiera, dopisuje, powiadamia o kolejnym źródle i sam zamyka;
- brak pomiaru nie jest ani alarmem, ani powrotem do normy; błąd diagnozy nie zmienia wyniku cyklu.
"""
import io, json, os, sqlite3, sys, tempfile, unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for folder in (ROOT, ROOT / 'tests', ROOT / 'tools'):
    sys.path.insert(0, str(folder))
import gi_dispatcher_watch as watch  # noqa: E402
import test_claude_continuity_20261225 as continuity  # noqa: E402
import test_claude_storage_watch_20261219 as storage  # noqa: E402
import test_dbstore  # noqa: E402
from gi_sources.registry import build_adapters  # noqa: E402
from gi_sources.store import SourceStore  # noqa: E402
from runner import cycle  # noqa: E402

NOW = storage.NOW
AGENDA, NOAA = 'gov-rm-legislative-agenda', 'noaa-swpc-geomagnetic'       # granice: 48 h i 6 h
z = storage.z


def silent(**items):
    return {name.replace('_', '-'): {'last_success_at': z(NOW - timedelta(hours=hours)), 'limit_h': 48, 'failures': 9, 'code': 'TIMEOUT'}
            for name, hours in items.items()}


class FromTheStore(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'gi.sqlite3'
        with SourceStore(self.path) as store:
            for source_id, adapter in build_adapters().items():
                store.ensure_source(source_id, enabled=True, interval_seconds=adapter.schedule.interval_seconds)
        self.write("UPDATE source_state SET last_success_at=?, last_status='OK'", z(NOW - timedelta(minutes=5)))

    def write(self, sql, *values):
        con = sqlite3.connect(self.path)
        with con:
            con.execute(sql, values)
        con.close()

    def state(self, source_id, hours, failures=9, status='FAILED_SOURCE_UNAVAILABLE'):
        self.write('UPDATE source_state SET last_success_at=?, last_status=?, consecutive_failures=?, last_run_id=? WHERE source_id=?',
                   None if hours is None else z(NOW - timedelta(hours=hours)), status, failures, 'run-' + source_id, source_id)
        self.write("INSERT INTO runs(run_id,source_id,trigger,correlation_id,started_at,finished_at,status,error_code,app_version,"
                   "parser_version) VALUES(?,?,'test','c',?,?,?,'TIMEOUT','t','t')", 'run-' + source_id, source_id,
                   z(NOW - timedelta(hours=1)), z(NOW - timedelta(hours=1)), status)

    def found(self):
        return cycle.silent_sources(self.path, NOW)

    def test_a_source_past_its_own_limit_is_named(self):
        self.state(AGENDA, 51)
        self.assertEqual(self.found(), {AGENDA: {'last_success_at': z(NOW - timedelta(hours=51)), 'limit_h': 48, 'failures': 9,
                                                 'code': 'TIMEOUT'}})

    def test_failures_inside_the_limit_are_no_silence(self):
        self.state(AGENDA, 47)
        self.assertEqual(self.found(), {})

    def test_each_source_has_its_own_limit(self):
        self.state(AGENDA, 7)
        self.state(NOAA, 7)
        self.assertEqual(sorted(self.found()), [NOAA])

    def test_a_source_nobody_asks_is_named_too(self):
        """Cisza bez porażek (źródło stale odkładane) to też brak danych."""
        self.state(AGENDA, 60, failures=0, status='OK')
        self.assertEqual(self.found()[AGENDA]['failures'], 0)

    def test_disabled_or_retired_sources_are_not_named(self):
        self.state(AGENDA, 500)
        self.write('UPDATE source_state SET enabled=0 WHERE source_id=?', AGENDA)
        self.write("INSERT INTO source_state(source_id,enabled,interval_seconds,last_success_at) VALUES('wycofane-zrodlo',1,900,?)",
                   z(NOW - timedelta(days=90)))
        self.assertEqual(self.found(), {})

    def test_never_read_counts_from_the_first_try(self):
        self.state(AGENDA, None)
        self.assertEqual(self.found(), {})                                   # pierwsza próba godzinę temu
        self.write("INSERT INTO runs(run_id,source_id,trigger,correlation_id,started_at,status,app_version,parser_version) "
                   "VALUES('pierwsza',?,'test','c',?,'FAILED_SOURCE_UNAVAILABLE','t','t')", AGENDA, z(NOW - timedelta(hours=49)))
        self.assertIsNone(self.found()[AGENDA]['last_success_at'])           # świeże próby nie odsuwają zgłoszenia

    def test_a_success_dated_in_the_future_confirms_nothing(self):
        self.state(AGENDA, -700)
        self.assertEqual(list(self.found()), [AGENDA])

    def test_the_measurement_never_creates_a_database(self):
        missing = self.path.with_name('brak.sqlite3')
        with self.assertRaises(sqlite3.OperationalError):
            cycle.silent_sources(missing, NOW)
        self.assertFalse(missing.exists())

    def test_a_source_slowed_down_by_the_owner_gets_more_time(self):
        self.state(AGENDA, 51)
        self.write('UPDATE source_state SET interval_seconds=? WHERE source_id=?', 7 * 86400, AGENDA)
        self.assertEqual(self.found(), {})


class CycleLine(test_dbstore.Base):
    """Wiersz prawdziwego cycle.main() (atrapa KV) niesie pomiar, a alarm go czyta."""

    def line(self):
        with mock.patch('builtins.print') as printed:
            code = self.cycle('xz-ab')
        return code, watch.cycle_summary('\n'.join(str(c.args[0]) for c in printed.call_args_list if c.args))

    def test_the_line_always_has_the_measurement(self):
        self.assertEqual((lambda code, line: (code, line['silent']))(*self.line()), (0, {}))

    def test_a_silent_source_does_not_change_the_result(self):
        self.line()
        with mock.patch.object(cycle, 'silent_sources', return_value=silent(a_b=60)):
            code, line = self.line()
        self.assertEqual((code, sorted(line['silent'])), (0, ['a-b']))

    def test_a_broken_measurement_does_not_change_the_result(self):
        with mock.patch.object(cycle, 'silent_sources', side_effect=sqlite3.OperationalError('x')):
            code, line = self.line()
        self.assertEqual((code, line['silent_error'], 'silent' in line), (0, 'OperationalError', False))
        self.assertTrue(self.meta()['generation'])


class GitHub(storage.FakeGitHub):
    def comment(self, number, text):
        self.calls.append(('comment', number, text))


class Alarm(unittest.TestCase):
    def run_main(self, line, issue=None, broken=()):
        text = storage.log('ok')
        if line is not None:
            text = text.replace('"size_state": "ok"', '"size_state": "ok", "silent": ' + json.dumps(line))
        self.gh, out = GitHub([storage.cycle_run(1, 5)], {1: text}, {watch.SOURCES_TITLE: issue} if issue else {}, broken), io.StringIO()
        with mock.patch.dict(os.environ, {'GI_DRIVE_FIRST_CLOUD_EDITION': ''}):
            self.assertEqual(watch.main([], now=NOW, github=self.gh, out=out), 0)
        return out.getvalue()

    def did(self, *kinds):
        return [c for c in self.gh.calls if c[0] in kinds]

    def opened(self, line):
        self.run_main(line)
        [(_kind, title, body)] = self.did('create')
        self.assertEqual(title, watch.SOURCES_TITLE)
        return {'number': 30, 'body': body}

    def test_one_issue_names_the_source_its_age_and_what_to_do(self):
        out = self.run_main(silent(gov_rm_legislative_agenda=51))
        body = self.opened(silent(gov_rm_legislative_agenda=51))['body']
        self.assertIn('::warning::SOURCE_SILENT: gov-rm-legislative-agenda', out)
        self.assertIn('(51 h temu), granica tego źródła 48 h, nieudanych prób z rzędu 9, ostatni kod TIMEOUT', body)
        self.assertEqual(self.gh.calls.count(('job_log', 10)), 1)             # bez nowych zapytań: wiersz odczytany dla magazynu

    def test_the_same_source_is_updated_without_a_new_notification(self):
        issue = self.opened(silent(a_b=51))
        self.run_main(silent(a_b=54), issue)
        self.assertEqual([c[0] for c in self.did('create', 'comment', 'update', 'resolve')], ['update'])
        self.assertIn('54 h temu', self.did('update')[0][2])

    def test_the_next_source_notifies_once(self):
        issue = self.opened(silent(a_b=51))
        self.run_main(silent(a_b=54, c_d=70, e_f=71), issue)
        self.assertEqual([c[0] for c in self.did('comment', 'update')], ['comment', 'update'])   # dwa źródła, jeden komentarz
        text = self.did('comment')[0][2]
        self.assertEqual(('- c-d: ostatni udany odczyt' in text, '- e-f: ' in text, 'a-b' in text), (True, True, False))
        self.run_main(silent(a_b=57, c_d=73, e_f=74), {'number': 30, 'body': self.did('update')[0][2]})
        self.assertEqual(self.did('comment'), [])

    def test_the_issue_closes_after_every_source_answered(self):
        issue = self.opened(silent(a_b=51))
        self.run_main({}, issue)
        self.assertEqual([c[:2] for c in self.did('resolve', 'update', 'create')], [('resolve', 30)])

    def test_no_measurement_neither_opens_nor_closes(self):
        issue = self.opened(silent(a_b=51))
        out = self.run_main(None, issue)                                       # wiersz starszego kodu albo błąd diagnozy
        self.assertEqual(self.did('resolve', 'update', 'create', 'comment'), [])
        self.assertIn('"sources": {', out)

    def test_an_issue_without_the_marker_is_only_updated(self):
        self.run_main(silent(a_b=54), {'number': 30, 'body': 'ktoś zmienił treść'})
        self.assertEqual([c[0] for c in self.did('comment', 'update')], ['update'])

    def test_a_refused_save_says_nothing_about_the_stored_database(self):
        text = storage.log('refused', exit_code=7).replace('"size_state"', '"silent": {}, "size_state"')
        gh = GitHub([storage.cycle_run(1, 5, 'failure')], {1: text})
        state = watch.evaluate_sources(watch.evaluate_storage(gh, gh._runs, NOW), NOW)
        self.assertEqual((state['run'], state['checked'], state['alarms']), (1, False, []))

    def test_a_broken_measurement_is_reported(self):
        text = storage.log('ok').replace('"size_state": "ok"', '"size_state": "ok", "silent_error": "ValueError"')
        self.gh, out = GitHub([storage.cycle_run(1, 5)], {1: text}), io.StringIO()
        with mock.patch.dict(os.environ, {'GI_DRIVE_FIRST_CLOUD_EDITION': ''}):
            watch.main([], now=NOW, github=self.gh, out=out)
        self.assertIn('::warning::Cykl 1 nie zmierzył ciszy źródeł: ValueError', out.getvalue())

    def test_the_help_names_the_codes_gi_really_writes(self):
        body = self.opened(silent(a_b=51))['body']
        from gi_sources import transport
        written = Path(transport.__file__).read_text(encoding='utf-8')
        for code in ('TIMEOUT', 'UPSTREAM_UNAVAILABLE', 'NETWORK_UNAVAILABLE', 'DNS_FAILURE', 'RATE_LIMITED', 'HTTP_STATUS_BLOCKED'):
            self.assertIn(code, body)
            self.assertIn(f'"{code}"', written)

    def test_a_future_date_is_named(self):
        body = self.opened(silent(a_b=-700))['body']
        self.assertIn('(data z przyszłości)', body)

    def test_an_odd_entry_stops_only_this_alarm(self):
        out = self.run_main({'a-b': 'x'})
        self.assertIn('Alarm źródeł nie wykonał sprawdzenia: AttributeError', out)
        self.assertIn('"storage"', out)

    def test_nothing_silent_and_no_issue_is_quiet(self):
        out = self.run_main({})
        self.assertNotIn('SOURCE_SILENT', out)
        self.assertEqual(self.did('resolve', 'update', 'create', 'comment'), [])


class LostConfirmation(unittest.TestCase):
    """Uwaga z odbioru PR 175: gdy zginęło tylko potwierdzenie zapisu mety, pomiar ciągłości nie może mówić „NIEZAPISANA”."""

    def text(self, reason):
        text = continuity.log({'a-b': 'TIMEOUT'}, error=reason)
        gh = continuity.FakeGitHub([continuity.run(5, 'failure', run_id=7)], {7: text})
        found = watch.evaluate_continuity(gh, continuity.NOW)
        return found['failed_24h'][0]['saved'], watch.continuity_text(found)

    def test_three_answers(self):
        for reason, saved, said in (
                ('ktoś zapisał bazę; magazyn pokazuje już metę tego cyklu, więc zapis się udał, tylko potwierdzenie zginęło', True, '; baza zapisana'),
                ('zapis gi/meta.json nieudany', None, 'nie wiadomo, czy baza zapisana'),
                ('mety nie da się teraz odczytać, więc nie wiadomo, czy wskazywana baza jest cała', None, 'nie wiadomo, czy baza zapisana'),
                ('magazyn pokazuje jeszcze metę sprzed konfliktu, więc nie wiadomo, czy wskazywana baza jest cała', None, 'nie wiadomo, czy baza zapisana'),
                ('meta nie zmieniona przez ten cykl, a jej bazy nie da się teraz odczytać, więc nie wiadomo, czy jest cała', False, 'baza NIEZAPISANA'),
                ('obowiązująca meta ma nieznany opis bazy, więc nie wiadomo, czy baza jest cała', False, 'baza NIEZAPISANA'),
                ('ktoś zapisał bazę w trakcie cyklu', False, 'baza NIEZAPISANA')):
            with self.subTest(reason=reason):
                found, text = self.text(reason)
                self.assertIs(found, saved)
                self.assertIn(said, text)


if __name__ == '__main__':
    unittest.main()
