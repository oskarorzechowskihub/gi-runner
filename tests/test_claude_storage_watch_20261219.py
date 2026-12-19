"""Alarm magazynu bazy GI (STORAGE_SIZE w tools/gi_dispatcher_watch.py). Bez sieci.
python -m unittest tests.test_claude_storage_watch_20261219 -v

- stan magazynu pochodzi z wiersza podsumowania cyklu (runner/cycle.py), progi liczy sam cykl (dbstore.size_alarm);
- warn (cykl zielony, dotąd tylko ::warning:: w logu) i alarm (kod 6) otwierają osobne zgłoszenie, ok je zamyka;
- cykl bez wiersza podsumowania (przerwany przed zapisem) jest pomijany na rzecz poprzedniego; bez odczytu — bez decyzji;
- kontrakt: wiersz, który cycle.main() faktycznie wypisuje, jest czytany przez cycle_summary (atrapa KV z test_dbstore);
- token nigdy nie idzie za przekierowaniem logu (podpisany adres poza API);
- błąd jednej sekcji alarmu (cykle, dostawa, magazyn) nie zatrzymuje pozostałych; kod wyjścia zawsze 0.
"""
import io, json, os, sys, unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
sys.path.insert(0, str(ROOT / 'tests'))
import gi_dispatcher_watch as watch  # noqa: E402
import test_dbstore  # noqa: E402
from runner import dbstore  # noqa: E402

NOW = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)


def z(stamp):
    return stamp.isoformat().replace('+00:00', 'Z')


def cycle_run(run_id, minutes_ago, conclusion='success', status='completed'):
    created = NOW - timedelta(minutes=minutes_ago)
    return {'id': run_id, 'event': 'workflow_dispatch', 'status': status, 'conclusion': conclusion,
            'created_at': z(created), 'updated_at': z(created + timedelta(seconds=60))}


def log(size_state='ok', stored=7637648, generation=1862, exit_code=0):
    summary = {'exit': exit_code, 'seconds': 80.5, 'sources': 2, 'generation': generation, 'layout': 'xz-ab',
               'stored_bytes': stored, 'largest_value': stored, 'size_state': size_state}
    return '\n'.join(['2026-12-19T02:07:20.1Z ##[group]Run python -m runner.cycle',
                      '2026-12-19T02:08:56.5Z {"exit": 1, "seconds": 3.0, "note": "linia bez size_state"}',
                      '2026-12-19T02:08:56.6Z {"exit": niepoprawny json',
                      f'2026-12-19T02:08:56.7Z {json.dumps(summary)}',
                      '2026-12-19T02:08:57.0Z ##[endgroup]'])


class FakeGitHub:
    def __init__(self, runs=(), logs=None, open_issues=None, broken=()):
        self._runs, self._logs, self._open, self.broken = list(runs), logs or {}, open_issues or {}, set(broken)
        self.calls = []

    def runs(self):
        self.calls.append(('runs',))
        if 'runs' in self.broken:
            raise OSError('sieć')
        return self._runs

    def jobs(self, run_id):
        self.calls.append(('jobs', run_id))
        return [{'name': 'cycle', 'id': run_id * 10}, {'name': 'dispatcher-watch', 'id': run_id * 10 + 1}]

    def job_log(self, job_id):
        self.calls.append(('job_log', job_id))
        if 'log' in self.broken:
            raise OSError('log')
        return self._logs.get(job_id // 10, '')

    def delivery_runs(self, since, until):
        return []

    def open_alarm(self, title=watch.TITLE):
        self.calls.append(('open_alarm', title))
        return self._open.get(title)

    def create(self, body, title=watch.TITLE):
        self.calls.append(('create', title, body))

    def update(self, number, body):
        self.calls.append(('update', number, body))

    def resolve(self, number, text):
        self.calls.append(('resolve', number, text))


class Summary(unittest.TestCase):
    def test_last_summary_line_with_size_state_is_used(self):
        item = watch.cycle_summary(log('warn', stored=47_000_000))
        self.assertEqual((item['size_state'], item['stored_bytes']), ('warn', 47_000_000))

    def test_no_summary_line(self):
        self.assertIsNone(watch.cycle_summary('2026-12-19T02:07:20Z Traceback (most recent call last):\n  ...'))
        self.assertIsNone(watch.cycle_summary(''))


class CycleContract(test_dbstore.Base):
    """Wiersz wypisany przez prawdziwy cycle.main() (atrapa KV) jest czytany przez alarm — z każdym stanem progu."""

    def printed(self, **caps):
        with mock.patch.multiple(dbstore, **caps), mock.patch('builtins.print') as p:
            code = self.cycle('xz-ab')
        return code, '\n'.join(f'2026-12-19T02:08:56.7Z {c.args[0]}' for c in p.call_args_list if c.args)

    def test_ok_warn_alarm_from_real_cycle_output(self):
        for caps, state, exit_code in (({'CAP_WARN': dbstore.CAP_WARN, 'CAP_ALARM': dbstore.CAP_ALARM}, 'ok', 0), ({'CAP_WARN': 0, 'CAP_ALARM': 10}, 'warn', 0),
                                       ({'CAP_WARN': 0, 'CAP_ALARM': 0}, 'alarm', 6)):
            code, text = self.printed(**caps)
            self.assertEqual(code, exit_code)
            item = watch.cycle_summary(text)
            self.assertIsNotNone(item, state)
            self.assertEqual(item['size_state'], state)
            self.assertEqual(item['layout'], 'xz-ab')
            self.assertEqual(item['generation'], self.meta()['generation'])
            for key in ('stored_bytes', 'largest_value'):
                self.assertIsInstance(item[key], int)


class EvaluateStorage(unittest.TestCase):
    def test_ok_has_no_alarm(self):
        gh = FakeGitHub([cycle_run(1, 5)], {1: log('ok')})
        st = watch.evaluate_storage(gh, gh._runs, NOW)
        self.assertEqual((st['checked'], st['size_state'], st['alarms'], st['run']), (True, 'ok', [], 1))

    def test_warn_on_green_cycle_and_alarm_on_exit_6_raise_storage_size(self):
        for state, conclusion in (('warn', 'success'), ('alarm', 'failure')):
            gh = FakeGitHub([cycle_run(1, 5, conclusion=conclusion)], {1: log(state, stored=50_000_000)})
            st = watch.evaluate_storage(gh, gh._runs, NOW)
            self.assertEqual([a['code'] for a in st['alarms']], ['STORAGE_SIZE'])
            self.assertIn(f'size_state {state}', st['alarms'][0]['detail'])
            self.assertIn('50000000 B', st['alarms'][0]['detail'])

    def test_newest_completed_cycle_wins_and_unfinished_or_cancelled_are_skipped(self):
        runs = [cycle_run(1, 50), cycle_run(2, 35), cycle_run(3, 20, conclusion='cancelled'),
                cycle_run(4, 2, status='in_progress', conclusion=None)]
        gh = FakeGitHub(runs, {1: log('warn'), 2: log('ok'), 3: log('alarm'), 4: log('alarm')})
        st = watch.evaluate_storage(gh, runs, NOW)
        self.assertEqual((st['run'], st['size_state']), (2, 'ok'))

    def test_cycle_without_summary_falls_back_to_previous_within_limit(self):
        runs = [cycle_run(i, 5 + 15 * i, conclusion='failure') for i in range(1, 6)]
        gh = FakeGitHub(runs, {3: log('warn')})
        st = watch.evaluate_storage(gh, runs, NOW)
        self.assertEqual((st['run'], st['size_state']), (3, 'warn'))
        gh = FakeGitHub(runs, {4: log('warn')})                       # poza MAX_LOG_LOOKUPS
        st = watch.evaluate_storage(gh, runs, NOW)
        self.assertEqual((st['checked'], st['alarms']), (False, []))
        self.assertEqual(len([c for c in gh.calls if c[0] == 'job_log']), watch.MAX_LOG_LOOKUPS)

    def test_body_is_public_safe_and_names_owner_decision(self):
        gh = FakeGitHub([cycle_run(1, 5)], {1: log('warn')})
        body = watch.storage_issue_body(watch.evaluate_storage(gh, gh._runs, NOW))
        self.assertIn('STORAGE_SIZE', body)
        self.assertIn('GI_DB_COMPACT=1', body)
        for forbidden in ('http', 'workers.dev', '@', 'token:'):
            self.assertNotIn(forbidden, body.lower())


class Lifecycle(unittest.TestCase):
    def test_open_update_resolve_with_storage_title(self):
        warn = FakeGitHub([cycle_run(1, 5)], {1: log('warn')})
        self.assertEqual(watch.act(watch.evaluate_storage(warn, warn._runs, NOW), warn, title=watch.STORAGE_TITLE), 'opened')
        self.assertEqual([c[1] for c in warn.calls if c[0] == 'create'], [watch.STORAGE_TITLE])
        warn = FakeGitHub([cycle_run(1, 5)], {1: log('warn')}, {watch.STORAGE_TITLE: {'number': 21}})
        self.assertEqual(watch.act(watch.evaluate_storage(warn, warn._runs, NOW), warn, title=watch.STORAGE_TITLE), 'updated')
        ok = FakeGitHub([cycle_run(1, 5)], {1: log('ok', generation=1999)}, {watch.STORAGE_TITLE: {'number': 21}})
        self.assertEqual(watch.act(watch.evaluate_storage(ok, ok._runs, NOW), ok, title=watch.STORAGE_TITLE), 'resolved')
        text = [c for c in ok.calls if c[0] == 'resolve'][0][2]
        self.assertIn('size_state ok', text)
        self.assertIn('generacja 1999', text)
        self.assertEqual(len({watch.TITLE, watch.DELIVERY_TITLE, watch.STORAGE_TITLE}), 3)


class Main(unittest.TestCase):
    def run_main(self, gh):
        out = io.StringIO()
        with mock.patch.dict(os.environ, {'GI_DRIVE_FIRST_CLOUD_EDITION': ''}):
            self.assertEqual(watch.main([], now=NOW, github=gh, out=out), 0)
        return out.getvalue()

    def test_storage_reuses_cycle_run_list(self):
        gh = FakeGitHub([cycle_run(1, 5)], {1: log('warn')})
        out = self.run_main(gh)
        self.assertEqual(gh.calls.count(('runs',)), 1)
        self.assertIn('::warning::STORAGE_SIZE', out)
        self.assertIn(watch.STORAGE_TITLE, [c[1] for c in gh.calls if c[0] == 'create'])

    def test_unreadable_storage_never_closes_an_open_issue(self):
        gh = FakeGitHub([cycle_run(1, 5)], {}, {watch.STORAGE_TITLE: {'number': 21}})
        out = self.run_main(gh)
        self.assertIn('brak wiersza podsumowania', out)
        self.assertNotIn(('open_alarm', watch.STORAGE_TITLE), gh.calls)
        self.assertFalse([c for c in gh.calls if c[0] == 'resolve'])

    def test_errors_in_one_section_do_not_stop_the_others(self):
        gh = FakeGitHub(broken={'runs'})
        out = self.run_main(gh)
        self.assertIn('::warning::Alarm dyspozytora nie wykonał sprawdzenia: OSError', out)
        self.assertIn('::warning::Alarm magazynu nie wykonał sprawdzenia: ValueError', out)
        self.assertIn('"delivery"', out)
        gh = FakeGitHub([cycle_run(1, 5)], broken={'log'})
        out = self.run_main(gh)
        self.assertIn('::warning::Alarm magazynu nie wykonał sprawdzenia: OSError', out)
        self.assertIn('"delivery"', out)

    def test_unexpected_exception_is_contained(self):
        class Odd(FakeGitHub):
            def jobs(self, run_id):
                raise AttributeError('nieoczekiwany kształt')
        out = self.run_main(Odd([cycle_run(1, 5)]))
        self.assertIn('::warning::Alarm magazynu nie wykonał sprawdzenia: AttributeError', out)


class TokenNotForwarded(unittest.TestCase):
    def test_authorization_is_unredirected(self):
        seen = []

        class Response(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def fake_urlopen(request, timeout):
            seen.append(request)
            return Response(b'log')

        gh = watch.GitHub('o/r', token='t0k3n')
        with mock.patch.object(watch, 'urlopen', fake_urlopen):
            self.assertEqual(gh.job_log(42), 'log')
        request = seen[0]
        self.assertTrue(request.full_url.endswith('/repos/o/r/actions/jobs/42/logs'))
        self.assertEqual(request.unredirected_hdrs.get('Authorization'), 'Bearer t0k3n')
        self.assertNotIn('Authorization', request.headers)


if __name__ == '__main__':
    unittest.main()
