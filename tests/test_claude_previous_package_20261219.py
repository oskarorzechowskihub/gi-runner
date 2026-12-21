"""Pakiet w chmurze porównany z poprzednim dostarczonym pakietem (decyzja właściciela 19 XII 2026). Bez sieci.
python -m unittest tests.test_claude_previous_package_20261219 -v

Lokalny pakiet od początku miał sekcję „Zmiany względem poprzedniego pakietu” (nowe, kontynuowane i zakończone sprawy,
kraje i tematy, które zniknęły — sygnał możliwego pominięcia). W dostawie chmurowej `changes_vs_previous` było zawsze None,
bo runner nie ma lokalnego katalogu pakietów. Teraz poprzedni pakiet jest czytany z Drive (tylko odczyt, weryfikacja jak
przy każdej dostawie), a jego brak albo błąd nigdy nie zatrzymuje dostawy.
"""
from datetime import date, timezone
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / 'tools'
sys.path.insert(0, str(TOOLS))


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, TOOLS / file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


delivery = load('deliver_gi_drive_prev', 'Deliver-GiDrive.py')
build_cloud = load('build_cloud_prev', 'Build-CloudGiPackage.py')
from CloudGiWindow import planned_window  # noqa: E402
from gi_editorial_handoff import compare_packages  # noqa: E402


def case(case_id, title, geo=('PL',), topic='polityka-polska', importance=3):
    return {'case_id': case_id, 'title': title, 'geo': list(geo), 'topic': topic, 'importance': importance}


def package(day, cases, generation=5):
    since, until = planned_window(day)
    utc = lambda moment: moment.astimezone(timezone.utc).isoformat()  # noqa: E731
    return {'contract': 'gi-editorial-handoff/1', 'edition_date': day.isoformat(), 'plan_status': 'CUTOFF_REACHED',
            'feed_generated_at': utc(until), 'approval': {'published': False},
            'window': {'since': utc(since), 'until': utc(until), 'effective_until': utc(until), 'since_source': 'PLANNED_WINDOW'},
            'delivery_snapshot': {'gi_generation': generation, 'feed_sha256': 'a' * 64}, 'cases': cases}


def delivered(day, cases):
    """Zakończona dostawa jak na Drive: pliki, manifest i pokwitowanie REDAKCJA_READY.json (GI-I30)."""
    with patch('gi_editorial_handoff.render', return_value='Markdown'):
        parts = dict(delivery.recover_package(json.dumps(package(day, cases)).encode(), day))
    parts[delivery.EDITORIAL_READY] = delivery.editorial_ticket(parts, day)
    return parts


class DaysDrive:
    """Folder redakcji z datowanymi podfolderami dostaw; tylko odczyt."""
    root_folder = 'root'

    def __init__(self, days):
        self.days = days

    def metadata(self, ident):
        return {'id': ident, 'mimeType': delivery.FOLDER_MIME, 'capabilities': {'canAddChildren': True}}

    def by_name(self, parent, name):
        if parent == self.root_folder:
            return ({'id': name, 'mimeType': delivery.FOLDER_MIME, 'parents': [parent],
                     'appProperties': {'sd_writer': 'gi-delivery-v1'}} if name in self.days else None)
        data = self.days[parent].get(name)
        return None if data is None else {'id': parent + '/' + name, 'parents': [parent],
                                          'appProperties': {'sd_sha256': delivery.sha(data)}}

    def media(self, ident):
        parent, name = ident.split('/', 1)
        return self.days[parent][name]

    def put(self, *_):
        raise AssertionError('Odczyt poprzedniego pakietu nie może niczego zapisywać.')

    mkdir = put


EDITION = date(2026, 12, 5)
FIRST = date(2026, 12, 1)
OLD = [case('gi-case:a', 'Sprawa A'), case('gi-case:b', 'Sprawa B', geo=('US',), topic='swiat'), case('gi-case:c', 'Sprawa C')]
NEW = [case('gi-case:a', 'Sprawa A'), case('gi-case:d', 'Sprawa D', importance=5)]


class Compare(unittest.TestCase):
    def test_counts_titles_countries_and_topics(self):
        result = compare_packages({'cases': NEW}, {'cases': OLD}, '2026-12-04')
        self.assertEqual((result['new_cases'], result['continuing_cases'], result['ended_cases']), (1, 1, 2))
        self.assertEqual(result['new_top'], ['Sprawa D'])
        self.assertEqual(result['countries_gone'], ['US'])
        self.assertEqual(result['topics_gone'], ['swiat'])
        self.assertEqual(result['ended_top'], ['Sprawa B', 'Sprawa C'])

    def test_order_does_not_depend_on_the_hash_seed(self):
        cases = [case(f'gi-case:{n:02d}', f'Sprawa {n:02d}') for n in range(12)]
        code = ('import json, sys; sys.path.insert(0, "tools"); from gi_editorial_handoff import compare_packages; '
                f'print(json.dumps(compare_packages({{"cases": {cases[:6]!r}}}, {{"cases": {cases[3:]!r}}}, "d")))')
        runs = {subprocess.run([sys.executable, '-I', '-B', '-c', code], cwd=ROOT, text=True, capture_output=True, check=True,
                               env={'PYTHONHASHSEED': str(seed)}).stdout for seed in (1, 2, 3, 4)}
        self.assertEqual(len(runs), 1, runs)

    def test_cloud_comparison_carries_no_titles_from_the_previous_package(self):
        result = compare_packages({'cases': NEW}, {'cases': OLD}, '2026-12-04', ended_titles=False)
        self.assertNotIn('ended_top', result)
        self.assertNotIn('Sprawa B', json.dumps(result, ensure_ascii=False))
        self.assertEqual(result['ended_cases'], 2)


class BuildSide(unittest.TestCase):
    def write(self, folder, data):
        path = Path(folder) / 'GI_PAKIET.json'
        path.write_bytes(data if isinstance(data, bytes) else json.dumps(data).encode())
        return path

    def test_without_previous_package_nothing_changes(self):
        self.assertIsNone(build_cloud.previous_changes({'cases': NEW}, None, EDITION, compare_packages))

    def test_previous_package_gives_the_comparison(self):
        with TemporaryDirectory() as folder:
            path = self.write(folder, package(date(2026, 12, 4), OLD))
            result = build_cloud.previous_changes({'cases': NEW}, path, EDITION, compare_packages)
        self.assertEqual(result['previous_date'], '2026-12-04')
        self.assertNotIn('ended_top', result)

    def test_missing_previous_package_is_stated_with_its_reason(self):
        for status, words in (('NO_PREVIOUS_DELIVERY', 'brak poprzedniej dostawy'), ('PREVIOUS_UNAVAILABLE', 'nie udało się odczytać')):
            with self.subTest(status=status):
                result = build_cloud.previous_changes({'cases': NEW}, None, EDITION, compare_packages, status)
                self.assertEqual(result['previous_date'], None)
                self.assertIn(words, result['note'])

    def test_markdown_says_when_there_is_no_comparison(self):
        import gi_editorial_handoff
        base = {'edition_date': EDITION.isoformat(), 'plan_status': 'CUTOFF_REACHED', 'rules': [], 'cases': [],
                'window': {'since': 's', 'until': 'u', 'cutoff_local': '20:45'}, 'source_gaps': [],
                'edition_plan': {'ekspres_candidates': [], 'koneser_candidates': []}, 'dates_ahead': [], 'sources': [],
                'statistics': {'releases': [], 'revisions_not_news': [], 'older_periods_backfilled': 0},
                'excluded': {'events_without_rights': 0, 'cases_with_restricted_items': 0, 'statistics_without_rights': 0,
                             'dates_ahead_without_rights': 0}}
        for changes, present, text in ((None, False, None),
                                       ({'previous_date': None, 'note': 'brak poprzedniej dostawy w ostatnich 7 dniach'}, True,
                                        'Porównanie niedostępne: brak poprzedniej dostawy w ostatnich 7 dniach.')):
            with self.subTest(changes=changes):
                markdown = gi_editorial_handoff.render({**base, 'changes_vs_previous': changes})
                self.assertEqual('## Zmiany względem poprzedniego pakietu' in markdown, present)
                if text:
                    self.assertIn(text, markdown)

    def test_unusable_previous_package_is_reported_not_fatal(self):
        for data in (b'{', package(EDITION, OLD), package(date(2026, 12, 6), OLD), {'edition_date': '2026-12-04'}):
            with self.subTest(data=str(data)[:40]), TemporaryDirectory() as folder:
                result = build_cloud.previous_changes({'cases': NEW}, self.write(folder, data), EDITION, compare_packages)
                self.assertIsNone(result['previous_date'])
                self.assertIn('nieczytelny', result['note'])


class FetchPrevious(unittest.TestCase):
    def test_takes_the_latest_complete_delivery(self):
        drive = DaysDrive({'2026-12-04': delivered(date(2026, 12, 4), OLD), '2026-12-03': delivered(date(2026, 12, 3), NEW)})
        day, raw = delivery.fetch_previous(drive, EDITION, FIRST)
        self.assertEqual(day, date(2026, 12, 4))
        self.assertEqual(json.loads(raw)['cases'], OLD)

    def test_skips_a_missing_or_unfinished_day(self):
        unfinished = dict(delivered(date(2026, 12, 4), OLD))
        del unfinished['MANIFEST.json']
        for days in ({'2026-12-03': delivered(date(2026, 12, 3), OLD)},
                     {'2026-12-04': unfinished, '2026-12-03': delivered(date(2026, 12, 3), OLD)}):
            with self.subTest(days=sorted(days)):
                day, _ = delivery.fetch_previous(DaysDrive(days), EDITION, FIRST)
                self.assertEqual(day, date(2026, 12, 3))

    def test_tampered_delivery_stops_the_search(self):
        tampered = dict(delivered(date(2026, 12, 4), OLD))
        tampered['GI_PAKIET.json'] = json.dumps(package(date(2026, 12, 4), NEW)).encode()
        drive = DaysDrive({'2026-12-04': tampered, '2026-12-03': delivered(date(2026, 12, 3), OLD)})
        with self.assertRaises(ValueError):
            delivery.fetch_previous(drive, EDITION, FIRST)

    def test_never_reaches_before_the_first_cloud_edition(self):
        drive = DaysDrive({'2026-11-30': delivered(date(2026, 11, 30), OLD)})
        self.assertEqual(delivery.fetch_previous(drive, EDITION, FIRST), (None, None))


class WritePrevious(unittest.TestCase):
    def run_main(self, drive, folder, extra=()):
        out = io.StringIO()
        target = Path(folder) / 'prev' / 'GI_PAKIET.json'
        argv = ['Deliver-GiDrive.py', '--date', EDITION.isoformat(), '--fetch-previous', str(target), *extra]
        with (patch.object(delivery, 'Drive', side_effect=drive), patch.object(sys, 'argv', argv),
              patch.dict(os.environ, {'GI_DRIVE_OAUTH': '{}', 'GI_DRIVE_FIRST_CLOUD_EDITION': FIRST.isoformat()}),
              redirect_stdout(out)):
            delivery.main()
        return target, json.loads(out.getvalue())

    def test_verified_previous_package_is_written_exactly(self):
        parts = delivered(date(2026, 12, 4), OLD)
        with TemporaryDirectory() as folder:
            target, report = self.run_main(lambda _: DaysDrive({'2026-12-04': parts}), folder)
            self.assertEqual(target.read_bytes(), parts['GI_PAKIET.json'])
        self.assertEqual(report, {'previous_date': '2026-12-04', 'status': 'PREVIOUS_VERIFIED'})

    def test_any_error_means_no_file_and_exit_zero(self):
        def broken(_):
            raise OSError('drive down')
        for drive, status in ((broken, 'PREVIOUS_UNAVAILABLE'), (lambda _: DaysDrive({}), 'NO_PREVIOUS_DELIVERY')):
            with self.subTest(status=status), TemporaryDirectory() as folder:
                target, report = self.run_main(drive, folder)
                self.assertFalse(target.exists())
                self.assertEqual(report['status'], status)
                self.assertNotIn('root', json.dumps(report))       # publiczny log: bez identyfikatorów Drive

    def test_refuses_mixing_with_other_modes(self):
        with TemporaryDirectory() as folder, self.assertRaises(SystemExit):
            with redirect_stdout(io.StringIO()), patch('sys.stderr', io.StringIO()):
                self.run_main(lambda _: DaysDrive({}), folder, extra=('--dry-run',))


class WorkflowStep(unittest.TestCase):
    def setUp(self):
        import yaml
        flow = yaml.safe_load((ROOT / '.github/workflows/gi-drive-daily.yml').read_text(encoding='utf-8'))
        self.step = next(step for step in flow['jobs']['drive']['steps']
                         if step.get('name') == 'Odbierz bazę i dostarcz pakiet redakcyjny')['run']

    def shell(self, stub, folder):
        env = {**os.environ, 'SD_GI_EDITION': '2026-12-05', 'RUNNER_TEMP': folder, 'RIGHTS_CATALOG_SHA256': ''}
        return subprocess.run([os.environ.get('GI_TEST_BASH', 'bash'), '-e', '-o', 'pipefail', '-c', stub + self.step],
                              cwd=ROOT, text=True, capture_output=True, env=env, check=False)

    def stub(self, status, write):
        """Narzędzie odczytu: wypisuje wywołanie i (jak write_previous) jeden wiersz stanu; opcjonalnie zapisuje plik."""
        body = 'mkdir -p "$RUNNER_TEMP/gi-previous"; printf "{}" > "$RUNNER_TEMP/gi-previous/GI_PAKIET.json"; ' if write else ''
        line = 'printf "%%s\\n" \'{"previous_date": null, "status": "%s"}\'; ' % status if status else 'return 1; '
        return ('python() { printf "%s\\n" "$*"; if [[ "$1" == tools/Deliver-GiDrive.py && "$*" == *--fetch-previous* ]]; '
                'then ' + body + line + 'fi; }\n')

    def test_build_gets_the_previous_package_or_the_reason_it_is_missing(self):
        for status, write, expected in (('PREVIOUS_VERIFIED', True, '--previous-package'),
                                         ('NO_PREVIOUS_DELIVERY', False, '--previous-status NO_PREVIOUS_DELIVERY'),
                                         ('PREVIOUS_UNAVAILABLE', False, '--previous-status PREVIOUS_UNAVAILABLE'),
                                         (None, False, '--previous-status PREVIOUS_UNAVAILABLE'),      # narzędzie padło
                                         ('PREVIOUS_VERIFIED', False, '--previous-status PREVIOUS_UNAVAILABLE')):  # bez pliku
            with self.subTest(status=status, write=write), TemporaryDirectory() as folder:
                result = self.shell(self.stub(status, write), folder)
                self.assertEqual(result.returncode, 0, result.stderr)
                lines = result.stdout.splitlines()
                self.assertIn('--fetch-previous', lines[0])
                build = next(line for line in lines if 'Build-CloudGiPackage.py' in line)
                self.assertIn(expected, build)
                self.assertEqual(build.count('--previous-'), 1)
                self.assertIn('--package', lines[-1])
                if status:
                    self.assertIn(status, result.stdout)        # stan odczytu widoczny w logu dostawy


if __name__ == '__main__':
    unittest.main()
