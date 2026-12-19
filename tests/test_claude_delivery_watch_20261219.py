"""Alarm brakującej dostawy redakcyjnej (tools/gi_dispatcher_watch.py, zadanie dispatcher-watch w gi.yml). Bez sieci.
python -m unittest tests.test_claude_delivery_watch_20261219 -v

- wydanie D jest „należne” od D 22:30 Europe/Warsaw (po przebiegu zapasowym 22:12 i limicie 18 min joba drive);
- dowodem dostawy jest przebieg gi-drive-daily.yml na main z okna wydania (D 20:45, D+1 20:45], w którym job drive
  zakończył się sukcesem, a krok „Potwierdź gotowy pakiet…” się wykonał (nowa dostawa albo potwierdzony pakiet);
- przebiegi spoza okna, pominięte i niezakończone nie są dowodem; lista przebiegów jest czytana ze wszystkich stron;
- osobne zgłoszenie od alarmu cykli; błąd jednego sprawdzenia nie zatrzymuje drugiego; kod wyjścia zawsze 0;
- bez zmiennej GI_DRIVE_FIRST_CLOUD_EDITION (dostawa wyłączona) nie ma sprawdzenia ani zapytań o przebiegi;
- DELIVERY_RUN_FAILED: najnowszy niepominięty przebieg dostawy z 24 h z porażką joba drive (to samo zgłoszenie).
"""
import io, json, sys, unittest
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
import gi_dispatcher_watch as watch  # noqa: E402
import CloudGiWindow  # noqa: E402

WARSAW = ZoneInfo('Europe/Warsaw')
FIRST = date(2026, 12, 9)


def local(y, m, d, hh, mm):
    return datetime(y, m, d, hh, mm, tzinfo=WARSAW)


def z(stamp):
    return stamp.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')


def delivery_run(run_id, created, conclusion='success', status='completed', event='workflow_run'):
    return {'id': run_id, 'event': event, 'status': status, 'conclusion': conclusion, 'created_at': z(created)}


def drive_job(conclusion='success', proof='success', name='drive', step='Potwierdź gotowy pakiet GI'):
    return {'name': name, 'conclusion': conclusion,
            'steps': [{'name': 'Sprawdź datę i okno redakcyjne', 'conclusion': 'success'},
                      {'name': step, 'conclusion': proof},
                      {'name': 'Odbierz bazę i dostarcz pakiet redakcyjny', 'conclusion': 'skipped'}]}


class FakeGitHub:
    def __init__(self, delivery=(), jobs=None, cycles=(), open_issues=None, broken=()):
        self._delivery, self._jobs, self._cycles = list(delivery), jobs or {}, list(cycles)
        self._open = open_issues or {}
        self.broken = set(broken)
        self.calls = []

    def runs(self):
        if 'runs' in self.broken:
            raise HTTPError('u', 502, 'Bad Gateway', {}, None)
        return self._cycles

    def delivery_runs(self, since, until):
        self.calls.append(('delivery_runs', since, until))
        if 'delivery' in self.broken:
            raise HTTPError('u', 502, 'Bad Gateway', {}, None)
        return self._delivery  # celowo bez filtrowania: kod nie może polegać na filtrze API

    def jobs(self, run_id):
        self.calls.append(('jobs', run_id))
        return self._jobs.get(run_id, [])

    def open_alarm(self, title=watch.TITLE):
        self.calls.append(('open_alarm', title))
        return self._open.get(title)

    def create(self, body, title=watch.TITLE):
        self.calls.append(('create', title, body))

    def update(self, number, body):
        self.calls.append(('update', number, body))

    def resolve(self, number, text):
        self.calls.append(('resolve', number, text))


class DueEdition(unittest.TestCase):
    def test_edition_is_due_only_after_2230_warsaw(self):
        self.assertEqual(watch.due_edition(local(2026, 12, 19, 22, 29)), date(2026, 12, 18))
        self.assertEqual(watch.due_edition(local(2026, 12, 19, 22, 30)), date(2026, 12, 19))
        self.assertEqual(watch.due_edition(local(2026, 12, 20, 9, 0)), date(2026, 12, 19))
        # Zegar UTC nie decyduje: 21:45Z 19 XII to 22:45 w Warszawie.
        self.assertEqual(watch.due_edition(datetime(2026, 12, 19, 21, 45, tzinfo=timezone.utc)), date(2026, 12, 19))

    def test_window_matches_cloud_gi_window_including_dst_days(self):
        for day in (date(2026, 12, 19), date(2027, 3, 27), date(2027, 3, 28), date(2026, 10, 24), date(2026, 10, 25)):
            start, end = watch.edition_window(day)
            # Każda chwila w oknie (poza granicą początkową) to dokładnie wydanie D według CloudGiWindow.
            for probe in (start + timedelta(minutes=1), end - timedelta(minutes=1), end):
                self.assertTrue(CloudGiWindow.edition_is_open(probe.astimezone(WARSAW), day), (day, probe))
            self.assertFalse(CloudGiWindow.edition_is_open(start.astimezone(WARSAW), day))
        self.assertEqual(watch.CUTOFF, CloudGiWindow.CUTOFF)

    def test_due_time_is_after_last_evening_backup_and_its_timeout(self):
        import yaml
        flow = yaml.safe_load((ROOT / '.github' / 'workflows' / 'gi-drive-daily.yml').read_text(encoding='utf-8'))
        timeout = timedelta(minutes=flow['jobs']['drive']['timeout-minutes'])
        evening = [clock for clock in CloudGiWindow.SCHEDULE_CLOCKS.values() if clock > CloudGiWindow.CUTOFF]
        latest = max(datetime.combine(date(2026, 12, 19), clock) for clock in evening) + timeout
        self.assertLessEqual(latest.time(), watch.DELIVERY_DUE)


class Proof(unittest.TestCase):
    def test_only_successful_drive_job_with_executed_confirmation_step(self):
        self.assertTrue(watch.delivered_by([drive_job()]))
        self.assertTrue(watch.delivered_by([drive_job(step='Potwierdź gotowy pakiet lub odbierz bazę GI')]))  # do 11 XII
        self.assertFalse(watch.delivered_by([drive_job(conclusion='failure')]))
        self.assertFalse(watch.delivered_by([drive_job(proof='skipped')]))   # okno nieotwarte: ready=false
        self.assertFalse(watch.delivered_by([drive_job(name='candidate-tests')]))
        self.assertFalse(watch.delivered_by([]))

    def test_proof_step_exists_in_delivery_workflow(self):
        import yaml
        flow = yaml.safe_load((ROOT / '.github' / 'workflows' / 'gi-drive-daily.yml').read_text(encoding='utf-8'))
        steps = flow['jobs'][watch.DELIVERY_JOB]['steps']
        proof = [s for s in steps if str(s.get('name', '')).startswith(watch.DELIVERY_PROOF_STEP)]
        self.assertEqual(len(proof), 1)
        # Wykonuje się tylko w otwartym oknie wydania; jego sukces z sukcesem joba = pakiet wysłany albo potwierdzony.
        self.assertEqual(proof[0]['if'], "steps.window.outputs.ready == 'true'")
        names = [s.get('name') for s in steps]
        self.assertLess(names.index(proof[0]['name']), names.index('Odbierz bazę i dostarcz pakiet redakcyjny'))


class EvaluateDelivery(unittest.TestCase):
    now = local(2026, 12, 19, 23, 27)           # wydanie 19 XII należne od 22:30
    start = local(2026, 12, 19, 20, 45)

    def test_delivered_edition_has_no_alarm_and_stops_at_newest_proof(self):
        runs = [delivery_run(1, self.start + timedelta(minutes=8)), delivery_run(2, self.start + timedelta(minutes=23)),
                delivery_run(3, self.start + timedelta(minutes=26), event='schedule')]
        gh = FakeGitHub(runs, {1: [drive_job()], 2: [drive_job(proof='success')], 3: [drive_job()]})
        state = watch.evaluate_delivery(gh, self.now, FIRST)
        self.assertEqual((state['edition'], state['alarms'], state['delivered_by_run']), ('2026-12-19', [], 3))
        self.assertEqual([c for c in gh.calls if c[0] == 'jobs'], [('jobs', 3)])
        since, until = gh.calls[0][1:]
        self.assertEqual((since, until), (self.start.astimezone(timezone.utc), self.now))

    def test_failed_deliveries_raise_delivery_missing(self):
        runs = [delivery_run(i, self.start + timedelta(minutes=8 + 15 * i), conclusion='failure') for i in range(4)]
        gh = FakeGitHub(runs, {i: [drive_job(conclusion='failure')] for i in range(4)})
        state = watch.evaluate_delivery(gh, self.now, FIRST)
        self.assertEqual([a['code'] for a in state['alarms']], ['DELIVERY_MISSING'])
        self.assertIn('wydanie 2026-12-19', state['alarms'][0]['detail'])
        self.assertIn('2026-12-19 20:45', state['alarms'][0]['detail'])

    def test_no_runs_at_all_raises_delivery_missing(self):
        self.assertEqual([a['code'] for a in watch.evaluate_delivery(FakeGitHub(), self.now, FIRST)['alarms']],
                         ['DELIVERY_MISSING'])

    def test_runs_outside_window_skipped_or_running_are_not_proof(self):
        runs = [delivery_run(1, self.start - timedelta(minutes=1)),                    # przed oknem (wydanie D−1)
                delivery_run(2, self.start),                                           # granica należy do D−1
                delivery_run(3, self.now + timedelta(minutes=5)),                      # przyszłość względem sprawdzenia
                delivery_run(4, self.start + timedelta(minutes=8), conclusion='skipped'),
                delivery_run(5, self.start + timedelta(minutes=9), status='in_progress', conclusion=None)]
        gh = FakeGitHub(runs, {i: [drive_job()] for i in range(1, 6)})
        state = watch.evaluate_delivery(gh, self.now, FIRST)
        self.assertEqual([a['code'] for a in state['alarms']], ['DELIVERY_MISSING'])
        self.assertEqual([c for c in gh.calls if c[0] == 'jobs'], [])

    def test_run_with_failed_other_job_still_proves_delivery(self):
        jobs = [drive_job(), {'name': 'portal-projection', 'conclusion': 'failure', 'steps': []}]
        gh = FakeGitHub([delivery_run(7, self.start + timedelta(minutes=8), conclusion='failure')], {7: jobs})
        self.assertEqual(watch.evaluate_delivery(gh, self.now, FIRST)['delivered_by_run'], 7)

    def test_job_lookups_are_capped(self):
        runs = [delivery_run(i, self.start + timedelta(minutes=i)) for i in range(1, 40)]
        gh = FakeGitHub(runs, {})
        state = watch.evaluate_delivery(gh, self.now, FIRST)
        self.assertEqual(len([c for c in gh.calls if c[0] == 'jobs']), watch.MAX_JOB_LOOKUPS)
        self.assertEqual([a['code'] for a in state['alarms']], ['DELIVERY_MISSING'])

    def test_disabled_delivery_or_edition_before_first_is_not_checked(self):
        for first in (None, date(2026, 12, 20)):
            gh = FakeGitHub()
            state = watch.evaluate_delivery(gh, self.now, first)
            self.assertEqual((state['checked'], state['alarms']), (False, []))
            self.assertEqual(gh.calls, [])

    def test_body_is_public_safe(self):
        state = watch.evaluate_delivery(FakeGitHub([delivery_run(1, self.start + timedelta(minutes=8), conclusion='failure')]),
                                        self.now, FIRST)
        body = watch.delivery_issue_body(state)
        self.assertIn('DELIVERY_MISSING', body)
        for forbidden in ('http', 'workers.dev', '@', 'token:', 'drive.google'):
            self.assertNotIn(forbidden, body.lower())


class DeliveryRunsPaging(unittest.TestCase):
    def test_reads_all_pages_of_the_window_range_on_main(self):
        gh = watch.GitHub('o/r')
        pages = [{'workflow_runs': [{'id': i} for i in range(100)]}, {'workflow_runs': [{'id': 100 + i} for i in range(7)]}]
        since = datetime(2026, 12, 19, 19, 45, tzinfo=timezone.utc)
        with mock.patch.object(gh, 'call', side_effect=pages) as call:
            runs = gh.delivery_runs(since, since + timedelta(hours=25))
        self.assertEqual(len(runs), 107)
        paths = [c[0][1] for c in call.call_args_list]
        self.assertEqual(len(paths), 2)
        self.assertIn('/actions/workflows/gi-drive-daily.yml/runs?branch=main&created=2026-12-19T19%3A45%3A00Z..2026-12-20T20%3A45%3A00Z', paths[0])
        self.assertTrue(paths[0].endswith('&page=1') and paths[1].endswith('&page=2'))

    def test_unbounded_paging_is_an_error_not_a_silent_partial_list(self):
        gh = watch.GitHub('o/r')
        full = {'workflow_runs': [{'id': i} for i in range(100)]}
        with mock.patch.object(gh, 'call', return_value=full):
            with self.assertRaises(ValueError):
                gh.delivery_runs(datetime(2026, 12, 19, tzinfo=timezone.utc), datetime(2026, 12, 20, tzinfo=timezone.utc))


class Lifecycle(unittest.TestCase):
    now = local(2026, 12, 19, 23, 27)
    missing = [delivery_run(1, local(2026, 12, 19, 20, 53), conclusion='failure')]

    def test_opens_separate_issue_with_delivery_title(self):
        gh = FakeGitHub(self.missing)
        state = watch.evaluate_delivery(gh, self.now, FIRST)
        self.assertEqual(watch.act(state, gh, title=watch.DELIVERY_TITLE), 'opened')
        created = [c for c in gh.calls if c[0] == 'create']
        self.assertEqual([c[1] for c in created], [watch.DELIVERY_TITLE])
        self.assertIn(('open_alarm', watch.DELIVERY_TITLE), gh.calls)
        self.assertNotEqual(watch.DELIVERY_TITLE, watch.TITLE)

    def test_updates_then_resolves_with_proving_run(self):
        gh = FakeGitHub(self.missing, open_issues={watch.DELIVERY_TITLE: {'number': 12}})
        self.assertEqual(watch.act(watch.evaluate_delivery(gh, self.now, FIRST), gh, title=watch.DELIVERY_TITLE), 'updated')
        gh = FakeGitHub([delivery_run(9, local(2026, 12, 20, 0, 12), event='schedule')], {9: [drive_job()]},
                        open_issues={watch.DELIVERY_TITLE: {'number': 12}})
        self.assertEqual(watch.act(watch.evaluate_delivery(gh, self.now + timedelta(hours=1), FIRST), gh,
                                   title=watch.DELIVERY_TITLE), 'resolved')
        resolved = [c for c in gh.calls if c[0] == 'resolve']
        self.assertEqual(resolved[0][1], 12)
        self.assertIn('przebieg 9', resolved[0][2])

    def test_dry_run_never_writes(self):
        for issues in ({}, {watch.DELIVERY_TITLE: {'number': 12}}):
            gh = FakeGitHub(self.missing, open_issues=issues)
            watch.act(watch.evaluate_delivery(gh, self.now, FIRST), gh, dry_run=True, title=watch.DELIVERY_TITLE)
            self.assertFalse([c for c in gh.calls if c[0] in ('create', 'update', 'resolve')])

    def test_cycle_alarm_does_not_touch_delivery_issue(self):
        gh = FakeGitHub(open_issues={watch.DELIVERY_TITLE: {'number': 12}})
        cycles = watch.evaluate([], datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc))
        self.assertEqual(watch.act(cycles, gh), 'opened')
        self.assertEqual([c[1] for c in gh.calls if c[0] == 'create'], [watch.TITLE])


class Main(unittest.TestCase):
    now = local(2026, 12, 19, 23, 27).astimezone(timezone.utc)

    def run_main(self, gh, first='2026-12-09'):
        out = io.StringIO()
        with mock.patch.dict('os.environ', {'GI_DRIVE_FIRST_CLOUD_EDITION': first}):
            code = watch.main([], now=self.now, github=gh, out=out)
        return code, out.getvalue()

    def test_cycle_api_error_does_not_stop_delivery_check(self):
        gh = FakeGitHub(broken={'runs'})
        code, out = self.run_main(gh)
        self.assertEqual(code, 0)
        self.assertIn('::warning::Alarm dyspozytora nie wykonał sprawdzenia', out)
        self.assertIn('::warning::DELIVERY_MISSING', out)
        self.assertEqual([c[1] for c in gh.calls if c[0] == 'create'], [watch.DELIVERY_TITLE])

    def test_delivery_api_error_does_not_stop_cycle_alarm(self):
        gh = FakeGitHub(broken={'delivery'})
        code, out = self.run_main(gh)
        self.assertEqual(code, 0)
        self.assertIn('::warning::Alarm dostawy nie wykonał sprawdzenia', out)
        self.assertEqual([c[1] for c in gh.calls if c[0] == 'create'], [watch.TITLE])

    def test_disabled_delivery_makes_no_run_queries(self):
        gh = FakeGitHub()
        code, out = self.run_main(gh, first='')
        self.assertEqual(code, 0)
        self.assertFalse([c for c in gh.calls if c[0] in ('delivery_runs', 'jobs')])
        delivery = [json.loads(line)['delivery'] for line in out.splitlines() if line.startswith('{"delivery"')]
        self.assertEqual((delivery[0]['checked'], delivery[0]['action']), (False, 'none'))


class DeliveryRunFailed(unittest.TestCase):
    """DELIVERY_RUN_FAILED: najnowszy niepominięty przebieg dostawy z 24 h ma porażkę joba drive (np. 08:12 przy
    wygasłym poświadczeniu Drive) — alarm na wiele godzin przed wieczorną dostawą."""
    now = local(2026, 12, 20, 9, 0)          # rano: wydanie 19 XII dostarczone wieczorem
    delivered = local(2026, 12, 19, 20, 53)

    def state(self, runs, jobs, first=FIRST):
        gh = FakeGitHub(runs, jobs)
        st = watch.evaluate_delivery(gh, self.now, first)
        return watch.evaluate_delivery_failures(gh, self.now, st), gh

    def test_failing_morning_backup_raises_alarm_although_edition_was_delivered(self):
        runs = [delivery_run(1, self.delivered), delivery_run(2, local(2026, 12, 20, 8, 12), conclusion='failure', event='schedule')]
        st, _ = self.state(runs, {1: [drive_job()], 2: [drive_job(conclusion='failure', proof='failure')]})
        self.assertEqual(st['delivered_by_run'], 1)
        self.assertEqual([a['code'] for a in st['alarms']], ['DELIVERY_RUN_FAILED'])
        self.assertIn('przebieg dostawy 2', st['alarms'][0]['detail'])
        self.assertEqual(st['latest_run']['drive'], 'failure')
        self.assertIn('Najnowszy przebieg dostawy', watch.delivery_issue_body(st))

    def test_only_newest_run_counts_so_later_success_clears_it(self):
        runs = [delivery_run(2, local(2026, 12, 20, 0, 12), conclusion='failure', event='schedule'),
                delivery_run(3, local(2026, 12, 20, 8, 12), event='schedule')]
        st, _ = self.state(runs, {2: [drive_job(conclusion='failure')], 3: [drive_job()]})
        self.assertEqual(st['alarms'], [])
        self.assertEqual(st['latest_run']['id'], 3)

    def test_other_job_failure_cancel_skip_and_old_runs_are_not_delivery_failures(self):
        projection = {'name': 'portal-projection', 'conclusion': 'failure', 'steps': []}
        cases = [
            ([delivery_run(4, local(2026, 12, 20, 8, 12), conclusion='failure')], {4: [drive_job(), projection]}),
            ([delivery_run(5, local(2026, 12, 20, 8, 12), conclusion='cancelled')], {5: [drive_job(conclusion='cancelled')]}),
            ([delivery_run(6, local(2026, 12, 20, 8, 12), conclusion='skipped')], {6: [drive_job(conclusion='failure')]}),
            ([delivery_run(7, local(2026, 12, 20, 8, 12), status='in_progress', conclusion=None)], {7: [drive_job(conclusion='failure')]}),
            ([delivery_run(8, self.now - timedelta(hours=25), conclusion='failure')], {8: [drive_job(conclusion='failure')]}),
        ]
        for runs, jobs in cases:
            st, _ = self.state([delivery_run(1, self.delivered)] + runs, {1: [drive_job()], **jobs})
            self.assertNotIn('DELIVERY_RUN_FAILED', [a['code'] for a in st['alarms']], runs)

    def test_timed_out_drive_job_is_a_failure(self):
        st, _ = self.state([delivery_run(1, self.delivered), delivery_run(9, local(2026, 12, 20, 8, 12), conclusion='failure')],
                           {1: [drive_job()], 9: [drive_job(conclusion='timed_out')]})
        self.assertEqual([a['code'] for a in st['alarms']], ['DELIVERY_RUN_FAILED'])

    def test_both_codes_share_one_issue(self):
        gh = FakeGitHub([delivery_run(2, local(2026, 12, 19, 20, 53), conclusion='failure')], {2: [drive_job(conclusion='failure')]})
        now = local(2026, 12, 19, 23, 27)
        st = watch.evaluate_delivery_failures(gh, now, watch.evaluate_delivery(gh, now, FIRST))
        self.assertEqual([a['code'] for a in st['alarms']], ['DELIVERY_MISSING', 'DELIVERY_RUN_FAILED'])
        self.assertEqual(watch.act(st, gh, title=watch.DELIVERY_TITLE), 'opened')
        self.assertEqual(len([c for c in gh.calls if c[0] == 'create']), 1)

    def test_disabled_delivery_makes_no_failure_queries(self):
        gh = FakeGitHub([delivery_run(2, local(2026, 12, 20, 8, 12), conclusion='failure')], {2: [drive_job(conclusion='failure')]})
        st = watch.evaluate_delivery_failures(gh, self.now, watch.evaluate_delivery(gh, self.now, None))
        self.assertEqual((st['alarms'], gh.calls), ([], []))

    def test_lookback_window_is_queried(self):
        gh = FakeGitHub()
        st = watch.evaluate_delivery(gh, self.now, date(2026, 12, 25))      # wydanie przed pierwszym: bez sprawdzenia D
        watch.evaluate_delivery_failures(gh, self.now, st)
        self.assertEqual([c[1:] for c in gh.calls if c[0] == 'delivery_runs'],
                         [(self.now - watch.FAILED_LOOKBACK, self.now)])

    def test_resolution_text_without_due_edition_check(self):
        gh = FakeGitHub(open_issues={watch.DELIVERY_TITLE: {'number': 12}})
        st = watch.evaluate_delivery_failures(gh, self.now, watch.evaluate_delivery(gh, self.now, date(2026, 12, 25)))
        self.assertEqual(watch.act(st, gh, title=watch.DELIVERY_TITLE), 'resolved')
        self.assertIn('Stan dostawy w normie', [c for c in gh.calls if c[0] == 'resolve'][0][2])


class Workflow(unittest.TestCase):
    def test_watch_step_gets_first_edition_variable_and_no_secrets(self):
        import yaml
        flow = yaml.safe_load((ROOT / '.github' / 'workflows' / 'gi.yml').read_text(encoding='utf-8'))
        job = flow['jobs']['dispatcher-watch']
        step = job['steps'][-1]
        self.assertEqual(step['env']['GI_DRIVE_FIRST_CLOUD_EDITION'], '${{ vars.GI_DRIVE_FIRST_CLOUD_EDITION }}')
        self.assertNotIn('secrets.', json.dumps(job))
        self.assertEqual(job['permissions'], {'actions': 'read', 'issues': 'write'})


if __name__ == '__main__':
    unittest.main()
