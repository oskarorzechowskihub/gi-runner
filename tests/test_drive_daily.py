from datetime import date, datetime, timezone
import gzip
from hashlib import sha256
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import runpy
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
from CloudGiWindow import SCHEDULE_CLOCKS, WARSAW, edition_for, warsaw_timestamp

WORKFLOW = yaml.load((ROOT / '.github/workflows/gi-drive-daily.yml').read_bytes(), Loader=yaml.BaseLoader)
JOB = WORKFLOW['jobs']['drive']
WINDOW = next(step for step in JOB['steps'] if step.get('id') == 'window')
EXISTING_DELIVERY = next(step for step in JOB['steps'] if step.get('id') == 'existing_delivery')
# po nazwie, nie po pozycji: po dostawie jest jeszcze krok samokontroli jakości pakietu (raport)
RIGHTS_CATALOG = next(step for step in JOB['steps'] if step.get('name') == 'Pobierz przypięty katalog praw z prywatnego repozytorium')
DELIVERY = next(step for step in JOB['steps'] if step.get('name') == 'Odbierz bazę i dostarcz pakiet redakcyjny')
FIRST = date(2026, 12, 2)
_package = importlib.util.spec_from_file_location('build_cloud', ROOT / 'tools/Build-CloudGiPackage.py')
build_cloud = importlib.util.module_from_spec(_package)
_package.loader.exec_module(build_cloud)
projection_required = runpy.run_path(str(ROOT / 'tools/Check-PublicProjection.py'))['projection_required']


def local(day, clock):
    return datetime.fromisoformat(f'{day}T{clock}').replace(tzinfo=WARSAW)


def utc(day, clock):
    return local(day, clock).astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')


class DailyDeliveryTests(unittest.TestCase):
    def test_snapshot_retries_inconsistent_and_stale_edge_values(self):
        cutoff = local('2026-12-02', '20:45')
        data = b'fresh sqlite snapshot bytes'

        def metadata(clock):
            return json.dumps({'bytes': len(data), 'sha256': sha256(data).hexdigest(),
                               'at': utc('2026-12-02', clock), 'generation': 17}).encode()

        fresh = metadata('20:52')
        stale = metadata('20:44')
        wrong = gzip.compress(b'other generation')
        good = gzip.compress(data)

        class KV:
            def __init__(self, reads):
                self.reads = {key: iter(values) for key, values in reads.items()}

            def get(self, key):
                return next(self.reads[key])

        meta_key, db_key, prev_key = 'gi/meta.json', 'gi/db.sqlite3.gz', 'gi/db.prev.sqlite3.gz'
        with patch.object(build_cloud, 'sleep') as pause:
            rollover = KV({meta_key: [stale, fresh, fresh], db_key: [wrong, good], prev_key: [None]})
            self.assertEqual(build_cloud.load_consistent(rollover, cutoff), (json.loads(fresh), data))
            self.assertEqual([call.args[0] for call in pause.call_args_list], [5, 15])
        with patch.object(build_cloud, 'sleep') as pause:
            committed = KV({meta_key: [fresh], db_key: [wrong], prev_key: [good]})
            self.assertEqual(build_cloud.load_consistent(committed, cutoff), (json.loads(fresh), data))
            pause.assert_not_called()
        with patch.object(build_cloud, 'sleep'):
            inconsistent = KV({meta_key: [fresh] * 5, db_key: [wrong] * 5, prev_key: [b'invalid gzip'] * 5})
            with self.assertRaisesRegex(ValueError, 'Brak spójnej pary'):
                build_cloud.load_consistent(inconsistent, cutoff)
            with self.assertRaisesRegex(ValueError, 'poprzedza cutoff'):
                build_cloud.load_consistent(KV({meta_key: [stale] * 5, 'gi/lease.json': [None]}), cutoff)   # notatka o odmowie: raz, na końcu

    def test_schedule_and_job_conditions(self):
        schedules = WORKFLOW['on']['schedule']
        self.assertEqual([(slot['cron'], slot['timezone']) for slot in schedules],
                         [(cron, 'Europe/Warsaw') for cron in SCHEDULE_CLOCKS])
        self.assertEqual(JOB['concurrency']['group'], 'gi-drive-delivery')
        self.assertEqual(JOB['concurrency']['cancel-in-progress'], 'false')
        candidate = WORKFLOW['jobs']['candidate-tests']
        self.assertIn("github.event_name == 'workflow_dispatch' && github.ref != 'refs/heads/main'", candidate['if'])
        self.assertEqual(candidate['uses'], './.github/workflows/gi-drive-tests.yml')
        self.assertNotIn('secrets', candidate)
        self.assertEqual(EXISTING_DELIVERY['if'], "steps.window.outputs.ready == 'true'")
        self.assertEqual(DELIVERY['if'], "steps.existing_delivery.outputs.needs_package == 'true'")
        for gate in ("github.ref == 'refs/heads/main'", "conclusion == 'success'",
                     "head_branch == 'main'", 'head_repository.full_name == github.repository'):
            self.assertIn(gate, JOB['if'])
        projection = WORKFLOW['jobs']['portal-projection']
        self.assertEqual(projection['needs'], 'drive')
        self.assertIn("vars.GI_PUBLIC_PROJECTION_ENABLED == 'true'", projection['if'])
        self.assertEqual(projection['environment'], 'gi-portal-projection')

    def test_public_projection_checks_the_signed_publisher_before_execution(self):
        steps = WORKFLOW['jobs']['portal-projection']['steps']
        guard = next(i for i, step in enumerate(steps) if 'tools/gi_publisher_gate.py' in step.get('run', ''))
        first_use = next(i for i, step in enumerate(steps)
                         if 'python "$RUNNER_TEMP/publish-gi-public-kv.py"' in step.get('run', ''))
        self.assertLess(guard, first_use)
        self.assertNotIn('if', steps[guard])
        self.assertNotIn('continue-on-error', steps[guard])
        self.assertEqual(steps[guard]['env']['GI_PORTAL_PUBLISHER_SSH_FINGERPRINT'],
                         '${{ vars.GI_PORTAL_PUBLISHER_SSH_FINGERPRINT }}')
        self.assertIn('--output "$RUNNER_TEMP/publish-gi-public-kv.py"', steps[guard]['run'])
        prepare = next(i for i, step in enumerate(steps) if 'Project-GiDrive.py prepare' in step.get('run', ''))
        promote = next(i for i, step in enumerate(steps) if 'tools/ScopedProjectionKv.py' in step.get('run', ''))
        finalize = next(i for i, step in enumerate(steps) if 'Project-GiDrive.py finalize' in step.get('run', ''))
        self.assertLess(first_use, prepare)
        self.assertLess(prepare, promote)
        self.assertLess(promote, finalize)
        self.assertNotIn('GI_DRIVE_OAUTH', steps[promote]['env'])
        self.assertIn('--publisher "$RUNNER_TEMP/publish-gi-public-kv.py"', steps[promote]['run'])
        for index in (prepare, promote, finalize):
            self.assertEqual(steps[index]['env']['GI_PROJECTION_WRITER_TOKEN'],
                             '${{ secrets.GI_PROJECTION_WRITER_TOKEN }}')
            self.assertNotIn('CLOUDFLARE_API_TOKEN', steps[index]['env'])

    def test_fresh_projection_accepts_only_a_complete_pin_and_reads_the_existing_delivery(self):
        pin = {'FRESH_GENERATION': '1158', 'FRESH_INPUT_COMMIT': 'a' * 40, 'FRESH_INPUT_SHA256': 'b' * 64}
        stub = 'python() { printf "%s\\n" "$*"; [[ "$*" == *--verify-existing-generation\\ 1158* ]]; }\n'
        ready = self.shell(stub + EXISTING_DELIVERY['run'], {**pin, 'SD_GI_EDITION': '2026-12-11'})
        self.assertEqual(ready.returncode, 0, ready.stderr)
        self.assertEqual(ready.stdout.splitlines(), [
            'tools/Deliver-GiDrive.py --date 2026-12-11 --verify-existing-generation 1158',
        ])
        for key in pin:
            with self.subTest(missing=key):
                incomplete = self.shell(stub + EXISTING_DELIVERY['run'], {**pin, key: '', 'SD_GI_EDITION': '2026-12-11'})
                self.assertNotEqual(incomplete.returncode, 0)
                self.assertEqual(incomplete.stdout, '')
        with_rights = self.shell(stub + EXISTING_DELIVERY['run'], {
            **pin, 'SD_GI_EDITION': '2026-12-11', 'RIGHTS_CATALOG_COMMIT': 'c' * 40, 'RIGHTS_CATALOG_SHA256': 'd' * 64,
        })
        self.assertEqual(with_rights.returncode, 0, with_rights.stderr)
        self.assertIn('--expected-rights-catalog-sha256 ' + 'd' * 64, with_rights.stdout)
        projection = WORKFLOW['jobs']['portal-projection']
        self.assertIn("== vars.GI_FRESH_PROJECTION_PERMIT", projection['if'])
        self.assertIn("== vars.GI_STAGED_PROJECTION_PERMIT", projection['if'])
        steps = projection['steps']
        prepare = next(step for step in steps if 'Project-GiDrive.py prepare' in step.get('run', ''))
        promote = next(step for step in steps if 'tools/ScopedProjectionKv.py --publisher' in step.get('run', ''))
        for step in (prepare, promote):
            self.assertIn('--fresh-generation "$FRESH_GENERATION" --fresh-input-sha256 "$FRESH_INPUT_SHA256"', step['run'])

    def test_workflow_builds_the_planned_window_without_a_window_secret(self):
        self.assertNotIn(b'GI_DRIVE_WINDOW_START', (ROOT / '.github/workflows/gi-drive-daily.yml').read_bytes())
        builds = [step['run'] for job in WORKFLOW['jobs'].values() for step in job.get('steps', [])
                  if 'Build-CloudGiPackage.py' in step.get('run', '')]
        self.assertEqual(len(builds), 2)
        for run in builds:
            self.assertIn('--planned-window', run)
            self.assertNotIn('--since', run)

    def test_delivery_tests_run_on_changes_to_everything_they_load(self):
        # Testy dostawy ładują tools/*.py (tools/ jest na sys.path; m.in. gi_editorial_handoff → edition_standard dla
        # build/render, Check-PublicProjection), cały pakiet gi_sources (generator, portal_export, adaptery z build_adapters),
        # runner/ oraz dane testowe z tests/ (np. OKNO_PLANOWANE_WEKTORY.json). Poza tymi katalogami czytają oba workflowy
        # (gi-drive-daily.yml: WORKFLOW i harness basha; gi-drive-tests.yml: ten test), a CI instaluje requirements.txt.
        # Zmiana każdego z tych plików uruchamia testy.
        def covered(path, patterns):
            # Składnia filtrów ścieżek GitHub: '*' nie przechodzi przez '/', '**' przechodzi.
            return any(re.fullmatch(re.escape(p).replace(r'\*\*', '.*').replace(r'\*', '[^/]*'), path) for p in patterns)

        loaded = [path.relative_to(ROOT).as_posix() for folder in ('tools', 'gi_sources', 'runner', 'tests')
                  for path in sorted((ROOT / folder).rglob('*')) if path.is_file() and '__pycache__' not in path.parts]
        for outside in ('.github/workflows/gi-drive-daily.yml', '.github/workflows/gi-drive-tests.yml', 'requirements.txt'):
            self.assertTrue((ROOT / outside).is_file(), outside)
            loaded.append(outside)
        for required in ('tools/gi_editorial_handoff.py', 'tools/edition_standard.py', 'gi_sources/portal_export.py',
                         'tests/OKNO_PLANOWANE_WEKTORY.json'):
            self.assertIn(required, loaded)
        triggers = yaml.load((ROOT / '.github/workflows/gi-drive-tests.yml').read_bytes(), Loader=yaml.BaseLoader)['on']
        for event in ('push', 'pull_request'):
            with self.subTest(event=event):
                self.assertEqual([path for path in loaded if not covered(path, triggers[event]['paths'])], [])

    def test_package_takes_either_the_planned_window_or_an_explicit_start(self):
        base = ['Build-CloudGiPackage.py', '--out', 'out', '--repo', '.', '--tools', 'tools']
        # Okno planowane ma stały cutoff 20:45: budowanie nie przyjmuje żadnego --cutoff.
        for extra in (['--date', '2026-12-02'], ['--date', '2026-12-02', '--planned-window', '--since', '2026-12-01T19:45:00Z'],
                      ['--date', '2026-12-02', '--planned-window', '--cutoff', '19:30']):
            with self.subTest(extra=extra), patch.object(sys, 'argv', base + extra), \
                    patch('sys.stderr', new_callable=io.StringIO), self.assertRaises(SystemExit) as stop:
                build_cloud.main()
            self.assertEqual(stop.exception.code, 2)
        # The planned start is computed from the date alone; a future edition stops at the cutoff gate.
        with patch.object(sys, 'argv', base + ['--date', '2099-01-02', '--planned-window']), \
                self.assertRaisesRegex(SystemExit, 'osiągnięty cutoff'):
            build_cloud.main()

    def test_public_projection_retry_uses_the_committed_edition(self):
        prefix = 'gi-public/v1'
        key = f'{prefix}/snapshots/296/index.json'
        store = unittest.mock.Mock()
        store.pointer.return_value = None
        self.assertTrue(projection_required(store, prefix, FIRST))
        store.pointer.return_value = {'current': '296'}
        store.values.return_value = {key: None}
        with self.assertRaisesRegex(ValueError, 'chwilowo niedostępny'):
            projection_required(store, prefix, FIRST)
        store.values.return_value = {key: json.dumps({
            'contract': 'gi-portal-current/1', 'generation': 296, 'edition_date': FIRST.isoformat()})}
        self.assertFalse(projection_required(store, prefix, FIRST))
        self.assertTrue(projection_required(store, prefix, date(2026, 12, 3)))
        self.assertFalse(projection_required(store, prefix, date(2026, 12, 1)))

    def test_actions_completion_filter_covers_the_python_window(self):
        buckets = re.findall(r"contains\(github\.event\.workflow_run\.updated_at, '([^']+)'\)", JOB['if'])
        self.assertTrue(buckets)
        self.assertNotIn('workflow_run.created_at', JOB['if'])
        for day in ('2026-12-02', '2027-07-02', '2027-03-28', '2027-10-31'):
            for hour, minutes in ((20, range(51, 60)), (21, range(29))):
                for minute in minutes:
                    clock = f'{hour}:{minute:02}:59'
                    stamp = utc(day, clock)
                    with self.subTest(day=day, clock=clock):
                        self.assertTrue(any(bucket in stamp for bucket in buckets))
                        run = {'run_started_at': utc(day, '20:44'), 'updated_at': stamp}
                        self.assertEqual(edition_for(local(day, '22:10'), FIRST, 'workflow_run', None, run),
                                         date.fromisoformat(day))

    def test_source_started_before_and_after_cutoff(self):
        for day in ('2026-12-02', '2027-07-02'):
            for started, completed, expected in (
                ('20:40', '20:44', False), ('20:44', '20:50:59', False), ('20:44', '20:51', True),
                ('20:49', '20:51', True), ('21:20', '21:28:59', True), ('21:20', '21:29', False),
                ('21:22', '21:18', False), ('21:45', '22:15', False),
            ):
                with self.subTest(day=day, started=started, completed=completed):
                    run = {'run_started_at': utc(day, started), 'updated_at': utc(day, completed)}
                    self.assertEqual(edition_for(local(day, '22:10'), FIRST, 'workflow_run', None, run) is not None,
                                     expected)

    def test_scheduled_delay_and_midnight(self):
        day = '2026-12-02'
        scheduled = utc(day, '20:54')
        regular = '54 20 * * *'
        self.assertIsNone(edition_for(local(day, '20:45'), FIRST, 'schedule', scheduled, schedule=regular))
        self.assertEqual(edition_for(local(day, '21:42'), FIRST, 'schedule', scheduled, schedule=regular), FIRST)
        self.assertEqual(edition_for(local(day, '22:10'), FIRST, 'schedule', utc(day, '21:11'),
                                     schedule='11 21 * * *'), FIRST)
        after_midnight = local('2026-12-03', '00:01')
        self.assertEqual(edition_for(after_midnight, FIRST, 'schedule', scheduled, schedule=regular), FIRST)
        self.assertEqual(edition_for(after_midnight, FIRST, 'schedule', utc('2026-12-03', '00:00'),
                                     schedule=regular), FIRST)
        self.assertIsNone(edition_for(local('2026-12-03', '21:11'), FIRST, 'schedule', scheduled, schedule=regular))
        crossed = {'run_started_at': utc(day, '23:59'), 'updated_at': utc('2026-12-03', '00:01')}
        self.assertIsNone(edition_for(local('2026-12-03', '21:11'), FIRST, 'workflow_run', None, crossed))
        completed = {'run_started_at': utc(day, '20:49'), 'updated_at': utc(day, '20:51')}
        self.assertEqual(edition_for(after_midnight, FIRST, 'workflow_run', None, completed), FIRST)
        self.assertEqual(edition_for(local(day, '22:10'), FIRST, 'workflow_dispatch', utc(day, '21:47')), FIRST)
        self.assertEqual(warsaw_timestamp(scheduled).date(), FIRST)

    def test_scheduled_recovery_uses_the_canonical_edition_on_both_utc_offsets(self):
        for day, next_day in (('2026-12-02', '2026-12-03'), ('2027-07-02', '2027-07-03')):
            for cron, queued_day, clock in (
                ('12 22 * * *', day, '22:12'), ('12 22 * * *', next_day, '01:00'),
                ('12 0 * * *', next_day, '00:12'), ('12 8 * * *', next_day, '08:12'),
            ):
                with self.subTest(day=day, queued_day=queued_day, clock=clock):
                    queued = utc(queued_day, clock)
                    self.assertEqual(edition_for(local(next_day, '09:00'), FIRST, 'schedule', queued, schedule=cron),
                                     date.fromisoformat(day))
                    self.assertIsNone(edition_for(local(next_day, '21:00'), FIRST, 'schedule', queued, schedule=cron))
            self.assertIsNone(edition_for(local(next_day, '09:00'), FIRST, 'schedule', utc(next_day, '08:12'),
                                           schedule='12 9 * * *'))

    def test_explicit_recovery_uses_the_last_closed_edition(self):
        queued = utc('2026-12-03', '00:05')
        now = local('2026-12-03', '00:06')
        self.assertIsNone(edition_for(now, FIRST, 'workflow_dispatch', queued))
        self.assertEqual(edition_for(now, FIRST, 'workflow_dispatch', queued, requested_edition='2026-12-02'), FIRST)
        self.assertIsNone(edition_for(now, FIRST, 'workflow_dispatch', queued, requested_edition='2026-12-03'))
        self.assertIsNone(edition_for(now, FIRST, 'workflow_dispatch', queued, requested_edition='2026-12-01'))
        with self.assertRaises(ValueError):
            edition_for(now, FIRST, 'workflow_dispatch', queued, requested_edition='20261202')

    def shell(self, source, environment):
        bash = os.environ.get('GI_TEST_BASH', 'bash')
        return subprocess.run([bash, '-e', '-o', 'pipefail', '-c', source], cwd=ROOT, text=True,
                              capture_output=True, env={**os.environ, **environment}, check=False)

    def test_workflow_routes_schedule_and_checks_source_payload(self):
        day = '2026-12-02'
        with TemporaryDirectory() as temp:
            fixture = Path(temp)
            output = fixture / 'output'
            payload = fixture / 'payload.json'
            # Run the configured Bash step against the real Python CLI with a fixed clock and local event JSON.
            wrapper = fixture / 'clock.py'
            wrapper.write_text(
                'import os, sys\nfrom datetime import datetime\n'
                'sys.path.insert(0, "tools")\nimport CloudGiWindow as gate\n'
                'class Fixed(datetime):\n'
                '    @classmethod\n'
                '    def now(cls, tz):\n'
                '        return datetime.fromisoformat(os.environ["HARNESS_NOW"]).replace(tzinfo=tz)\n'
                'gate.datetime = Fixed\ngate.main()\n', encoding='utf-8')
            prelude = ('gh() { test "$GITHUB_EVENT_NAME" != workflow_run; printf "%s\\n" "$HARNESS_QUEUED"; }\n'
                       'python() { test "$1" = tools/CloudGiWindow.py; "$HARNESS_PYTHON" "$HARNESS_CLOCK"; }\n')
            ready = 'ready=true\nedition=2026-12-02\n'
            for event, event_data, queued, now, expected in (
                ('workflow_run', {'workflow_run': {'run_started_at': utc(day, '20:49'),
                                                   'updated_at': utc(day, '20:51')}}, '', day + 'T22:10', ready),
                ('schedule', {'schedule': '11 21 * * *'}, utc(day, '21:11'), day + 'T22:10', ready),
                ('schedule', {'schedule': '11 21 * * *'}, utc('2026-12-01', '21:11'), day + 'T22:10', 'ready=false\n'),
                ('schedule', {'schedule': '12 0 * * *'}, utc('2026-12-03', '00:12'), '2026-12-03T00:13', ready),
                ('workflow_dispatch', {'inputs': {'edition_date': day}},
                 utc('2026-12-03', '00:05'), '2026-12-03T00:06', ready),
            ):
                with self.subTest(event=event, queued=queued):
                    payload.write_text(json.dumps(event_data), encoding='utf-8')
                    output.write_bytes(b'')
                    result = self.shell(prelude + WINDOW['run'], {
                        'GITHUB_EVENT_NAME': event, 'GITHUB_EVENT_PATH': payload.as_posix(),
                        'GITHUB_OUTPUT': output.as_posix(), 'GITHUB_REPOSITORY': 'local/test', 'GITHUB_RUN_ID': '1',
                        'GI_DRIVE_FIRST_CLOUD_EDITION': day,
                        'HARNESS_PYTHON': Path(sys.executable).as_posix(), 'HARNESS_CLOCK': wrapper.as_posix(),
                        'HARNESS_QUEUED': queued, 'HARNESS_NOW': now,
                    })
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(output.read_text(), expected)

    def test_workflow_retries_from_existing_or_builds_once(self):
        stub = ('python() { printf "%s\\n" "$*"; if [[ "$*" == *--check-existing ]]; '
                'then return "$HARNESS_CHECK"; fi; }\n')
        with TemporaryDirectory() as folder:
            output = Path(folder) / 'output'
            environment = {'SD_GI_EDITION': '2026-12-02', 'RUNNER_TEMP': Path(folder).as_posix(),
                           'GITHUB_OUTPUT': output.as_posix(), 'RIGHTS_CATALOG_COMMIT': '',
                           'RIGHTS_CATALOG_SHA256': ''}
            for check, code in ((0, 0), (3, 0), (1, 1)):
                with self.subTest(check=check):
                    output.write_text('')
                    result = self.shell(stub + EXISTING_DELIVERY['run'], {**environment, 'HARNESS_CHECK': str(check)})
                    self.assertEqual(result.returncode, code, result.stderr)
                    self.assertIn('--check-existing', result.stdout)
                    self.assertNotIn('--expected-rights-catalog-sha256', result.stdout)
                    self.assertEqual(output.read_text(), 'needs_package=true\n' if check == 3 else '')
            result = self.shell(stub + DELIVERY['run'], environment)
            self.assertEqual(result.returncode, 0, result.stderr)
            previous, build, deliver = result.stdout.splitlines()
            self.assertIn('--fetch-previous', previous)        # najpierw odczyt poprzedniego pakietu (tylko odczyt Drive)
            self.assertIn('Build-CloudGiPackage.py', build)
            self.assertIn('--planned-window', build)
            self.assertNotIn('--rights-catalog', build)
            self.assertNotIn('--previous-package', build)      # bez zweryfikowanego poprzedniego pakietu: budowa bez porównania
            self.assertIn('--package', deliver)

    def test_approved_private_dates_require_exact_pins_in_a_separate_environment(self):
        drive = WORKFLOW['jobs']['drive']
        projection = WORKFLOW['jobs']['portal-projection']
        self.assertEqual(drive['environment'], 'gi-private-editorial-delivery')
        self.assertEqual(projection['environment'], 'gi-portal-projection')
        pin_step = next(step for step in drive['steps'] if step.get('id') == 'rights')
        self.assertEqual(pin_step['if'], "steps.window.outputs.ready == 'true'")
        self.assertEqual(pin_step['env']['SD_GI_EDITION'], '${{ steps.window.outputs.edition }}')
        self.assertIn("steps.rights.outputs.commit != ''", RIGHTS_CATALOG['if'])
        for step in (EXISTING_DELIVERY, RIGHTS_CATALOG, DELIVERY):
            self.assertEqual(step['env']['RIGHTS_CATALOG_SHA256'], '${{ steps.rights.outputs.sha256 }}')
        with TemporaryDirectory() as folder:
            output = Path(folder) / 'output'
            pins = {
                'SD_GI_EDITION': '2026-12-13',
                'RIGHTS_CATALOG_COMMIT': '2087af46d8cac0991ccd00a920cdba27701e2b45',
                'RIGHTS_CATALOG_SHA256': 'e8696c37fee590ed9dd7f23414bb805e797edf275ee57896ea69dbdfa39fe439',
                'GITHUB_OUTPUT': output.as_posix(),
            }
            for override in ({'RIGHTS_CATALOG_COMMIT': ''}, {'RIGHTS_CATALOG_SHA256': '0' * 64},
                             {'SD_GI_EDITION': '20261213'}):
                with self.subTest(override=override):
                    result = self.shell(pin_step['run'], {**pins, **override})
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(output.read_bytes(), b'')
            expected = [
                f"commit={pins['RIGHTS_CATALOG_COMMIT']}",
                f"sha256={pins['RIGHTS_CATALOG_SHA256']}",
            ]
            for day, rows in (('2026-12-12', []), ('2026-12-13', expected), ('2026-12-17', expected),
                              ('2026-12-22', expected), ('2026-12-23', [])):
                with self.subTest(day=day):
                    output.write_bytes(b'')
                    result = self.shell(pin_step['run'], {**pins, 'SD_GI_EDITION': day})
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(output.read_text().splitlines(), rows)

    def test_planned_rights_validate_pin_and_pass_exact_sha_before_delivery(self):
        stub = ('python() { printf "%s\\n" "$*"; if [[ "$*" == *--check-existing ]]; '
                'then return 3; fi; }\n'
                'gh() { if [[ "$*" == *"--jq .private"* ]]; then printf "%s\\n" "$HARNESS_PRIVATE"; '
                'else [[ "$*" == *"private-gi-rights/KATALOG_PRAW.json?ref=$RIGHTS_CATALOG_COMMIT"* ]] && '
                'printf "%s" "$HARNESS_CATALOG"; fi; }\n')
        with TemporaryDirectory() as folder:
            output = Path(folder) / 'output'
            raw = '{"version":"1.0-rc.2"}'
            digest = sha256(raw.encode()).hexdigest()
            env = {'SD_GI_EDITION': '2026-12-02', 'RUNNER_TEMP': Path(folder).as_posix(),
                   'GITHUB_OUTPUT': output.as_posix(), 'RIGHTS_CATALOG_COMMIT': 'a' * 40,
                   'RIGHTS_CATALOG_SHA256': digest, 'SD_PUBLISHER_REPOSITORY': 'oskarorzechowskihub/swiat-dzisiaj-portal',
                   'HARNESS_PRIVATE': 'true', 'HARNESS_CATALOG': raw}
            for override in ({'RIGHTS_CATALOG_COMMIT': ''}, {'RIGHTS_CATALOG_SHA256': 'wrong'}):
                result = self.shell(stub + EXISTING_DELIVERY['run'], {**env, **override})
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, '')
            checked = self.shell(stub + EXISTING_DELIVERY['run'], env)
            self.assertEqual(checked.returncode, 0, checked.stderr)
            self.assertIn(f'--expected-rights-catalog-sha256 {digest}', checked.stdout)
            for override in ({'HARNESS_PRIVATE': 'false'}, {'HARNESS_CATALOG': 'different'},
                             {'SD_PUBLISHER_REPOSITORY': 'owner/other-private-repo'}):
                result = self.shell(stub + RIGHTS_CATALOG['run'], {**env, **override})
                self.assertNotEqual(result.returncode, 0)
            fetched = self.shell(stub + RIGHTS_CATALOG['run'], env)
            self.assertEqual(fetched.returncode, 0, fetched.stderr)
            self.assertEqual((Path(folder) / 'gi-rights-catalog.json').read_text(), raw)
            result = self.shell(stub + DELIVERY['run'], env)
            self.assertEqual(result.returncode, 0, result.stderr)
            previous, build, deliver = result.stdout.splitlines()
            self.assertNotIn('--expected-rights-catalog-sha256', previous)
            self.assertIn(f'--rights-catalog {Path(folder).as_posix()}/gi-rights-catalog.json', build)
            self.assertIn(f'--rights-catalog-sha256 {digest}', build)
            self.assertIn(f'--expected-rights-catalog-sha256 {digest}', deliver)
