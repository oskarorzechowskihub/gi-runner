"""Alarm dyspozytora cykli GI (tools/gi_dispatcher_watch.py + zadanie dispatcher-watch w gi.yml). Bez sieci.
python -m unittest tests.test_claude_dispatcher_watch_20261219 -v

- zatrzymany dyspozytor (brak workflow_dispatch > 60 min) i brak udanego cyklu (> 2 h) dają alarm;
- jedno zgłoszenie: otwierane raz, w trakcie alarmu tylko aktualizowane, zamykane po powrocie do normy;
- błąd API ani alarm nie zmieniają kodu wyjścia (wynik przebiegu cyklu decyduje o dostawie);
- zadanie w gi.yml: tylko harmonogram, bez sekretów, minimalne uprawnienia, continue-on-error.
"""
import io, json, sys, unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
import gi_dispatcher_watch as watch  # noqa: E402

NOW = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)


def z(stamp):
    return stamp.isoformat().replace('+00:00', 'Z')


def run(minutes_ago, event='workflow_dispatch', conclusion='success', status='completed', run_id=1):
    created = NOW - timedelta(minutes=minutes_ago)
    return {'id': run_id, 'event': event, 'status': status, 'conclusion': conclusion,
            'created_at': z(created), 'updated_at': z(created + timedelta(seconds=50))}


def healthy():
    """Jak w produkcji: dyspozycje co 15 min, jedna porażka źródła, jeden przebieg z harmonogramu."""
    runs = [run(m, run_id=100 - i) for i, m in enumerate(range(8, 400, 15))]
    runs[3]['conclusion'] = 'failure'
    runs.insert(5, run(70, event='schedule', run_id=500))
    return runs


class Evaluate(unittest.TestCase):
    def test_healthy_production_pattern_has_no_alarm(self):
        state = watch.evaluate(healthy(), NOW)
        self.assertEqual(state['alarms'], [])
        self.assertEqual(state['last_dispatch'], z(NOW - timedelta(minutes=8)))

    def test_dispatcher_silent_after_threshold_only(self):
        runs = [run(m) for m in (61, 76, 91)]
        self.assertEqual([a['code'] for a in watch.evaluate(runs, NOW)['alarms']], ['DISPATCHER_SILENT'])
        runs = [run(m) for m in (59, 74, 89)]
        self.assertEqual(watch.evaluate(runs, NOW)['alarms'], [])

    def test_only_schedule_runs_means_dispatcher_silent(self):
        runs = [run(m, event='schedule') for m in (20, 300, 600)]
        alarms = watch.evaluate(runs, NOW)['alarms']
        self.assertEqual([a['code'] for a in alarms], ['DISPATCHER_SILENT'])
        self.assertIn('brak przebiegu workflow_dispatch', alarms[0]['detail'])

    def test_dispatches_that_all_fail_raise_no_successful_cycle(self):
        runs = [run(m, conclusion='failure') for m in range(5, 125, 15)] + [run(130)]
        self.assertEqual([a['code'] for a in watch.evaluate(runs, NOW)['alarms']], ['NO_SUCCESSFUL_CYCLE'])
        self.assertEqual([a['code'] for a in watch.evaluate(runs[:-1], NOW)['alarms']], ['NO_SUCCESSFUL_CYCLE'])

    def test_running_or_cancelled_runs_are_not_success(self):
        runs = [run(5, status='in_progress', conclusion=None), run(20, conclusion='cancelled'), run(200)]
        self.assertEqual([a['code'] for a in watch.evaluate(runs, NOW)['alarms']], ['NO_SUCCESSFUL_CYCLE'])

    def test_empty_history_raises_both(self):
        self.assertEqual([a['code'] for a in watch.evaluate([], NOW)['alarms']], ['DISPATCHER_SILENT', 'NO_SUCCESSFUL_CYCLE'])

    def test_body_is_public_safe(self):
        body = watch.issue_body(watch.evaluate([run(m, event='schedule') for m in (20, 300)], NOW))
        self.assertIn('DISPATCHER_SILENT', body)
        for forbidden in ('http', 'workers.dev', '@', 'token:'):
            self.assertNotIn(forbidden, body.lower())


class FakeGitHub:
    def __init__(self, runs, open_issue=None):
        self._runs, self._open, self.calls = runs, open_issue, []

    def runs(self):
        return self._runs

    def open_alarm(self, title=watch.TITLE):
        return self._open if title == watch.TITLE else None

    def create(self, body, title=watch.TITLE):
        self.calls.append(('create', body))

    def update(self, number, body):
        self.calls.append(('update', number))

    def resolve(self, number, text):
        self.calls.append(('resolve', number))


class Lifecycle(unittest.TestCase):
    silent = [run(m) for m in (90, 105)]

    def test_new_alarm_opens_one_issue(self):
        gh = FakeGitHub(self.silent)
        self.assertEqual(watch.act(watch.evaluate(gh.runs(), NOW), gh), 'opened')
        self.assertEqual([c[0] for c in gh.calls], ['create'])

    def test_ongoing_alarm_only_updates_without_new_issue(self):
        gh = FakeGitHub(self.silent, {'number': 7})
        self.assertEqual(watch.act(watch.evaluate(gh.runs(), NOW), gh), 'updated')
        self.assertEqual(gh.calls, [('update', 7)])

    def test_recovery_comments_and_closes(self):
        gh = FakeGitHub(healthy(), {'number': 7})
        self.assertEqual(watch.act(watch.evaluate(gh.runs(), NOW), gh), 'resolved')
        self.assertEqual(gh.calls, [('resolve', 7)])

    def test_healthy_without_issue_does_nothing(self):
        gh = FakeGitHub(healthy())
        self.assertEqual(watch.act(watch.evaluate(gh.runs(), NOW), gh), 'none')
        self.assertEqual(gh.calls, [])

    def test_dry_run_never_writes(self):
        for gh in (FakeGitHub(self.silent), FakeGitHub(self.silent, {'number': 7}), FakeGitHub(healthy(), {'number': 7})):
            watch.act(watch.evaluate(gh.runs(), NOW), gh, dry_run=True)
            self.assertEqual(gh.calls, [])


class OpenAlarmLookup(unittest.TestCase):
    def test_only_bot_issue_with_exact_title(self):
        items = [
            {'number': 3, 'title': watch.TITLE, 'user': {'login': 'someone'}},
            {'number': 4, 'title': watch.TITLE, 'user': {'login': watch.BOT}, 'pull_request': {}},
            {'number': 5, 'title': 'Inny', 'user': {'login': watch.BOT}},
            {'number': 9, 'title': watch.TITLE, 'user': {'login': watch.BOT}},
            {'number': 8, 'title': watch.TITLE, 'user': {'login': watch.BOT}},
        ]
        gh = watch.GitHub('o/r')
        with mock.patch.object(gh, 'call', return_value=items) as call:
            self.assertEqual(gh.open_alarm()['number'], 8)
        self.assertIn('creator=github-actions%5Bbot%5D', call.call_args[0][1])

    def test_resolve_comments_then_closes(self):
        gh = watch.GitHub('o/r')
        with mock.patch.object(gh, 'call') as call:
            gh.resolve(8, 'ok')
        self.assertEqual([(c[0][0], c[0][1]) for c in call.call_args_list],
                         [('POST', '/repos/o/r/issues/8/comments'), ('PATCH', '/repos/o/r/issues/8')])
        self.assertEqual(call.call_args_list[1][0][2]['state'], 'closed')


class ExitCode(unittest.TestCase):
    def test_api_error_is_a_warning_with_exit_zero(self):
        class Broken(FakeGitHub):
            def runs(self):
                raise HTTPError('u', 502, 'Bad Gateway', {}, None)
        out = io.StringIO()
        self.assertEqual(watch.main([], now=NOW, github=Broken([]), out=out), 0)
        self.assertIn('::warning::', out.getvalue())

    def test_alarm_is_reported_with_exit_zero(self):
        out = io.StringIO()
        gh = FakeGitHub([run(m) for m in (90, 105)])
        with mock.patch.dict('os.environ', {}, clear=False):
            self.assertEqual(watch.main([], now=NOW, github=gh, out=out), 0)
        state = json.loads(out.getvalue().splitlines()[0])
        self.assertEqual(state['action'], 'opened')
        self.assertIn('::warning::DISPATCHER_SILENT', out.getvalue())


class Workflow(unittest.TestCase):
    def setUp(self):
        import yaml
        self.flow = yaml.safe_load((ROOT / '.github' / 'workflows' / 'gi.yml').read_text(encoding='utf-8'))
        self.job = self.flow['jobs']['dispatcher-watch']

    def test_runs_only_from_github_schedule_on_main(self):
        self.assertIn("github.event_name == 'schedule'", self.job['if'])
        self.assertIn("refs/heads/main", self.job['if'])

    def test_cannot_block_or_delay_delivery(self):
        self.assertIs(self.job['continue-on-error'], True)
        self.assertLessEqual(self.job['timeout-minutes'], 2)
        self.assertNotIn('needs', self.job)

    def test_least_privilege_and_no_secrets(self):
        self.assertEqual(self.job['permissions'], {'actions': 'read', 'issues': 'write'})
        self.assertNotIn('secrets.', json.dumps(self.job))
        checkout = self.job['steps'][0]
        self.assertRegex(checkout['uses'], r'^actions/checkout@[0-9a-f]{40}$')
        self.assertIs(checkout['with']['persist-credentials'], False)

    def test_cycle_job_keeps_read_only_default(self):
        self.assertEqual(self.flow['permissions'], {'contents': 'read'})
        self.assertNotIn('permissions', self.flow['jobs']['cycle'])


if __name__ == '__main__':
    unittest.main()
