"""Pusta albo niepełna lista przebiegów z GitHuba to błąd odczytu, nie „zero cykli” (tools/gi_dispatcher_watch.py). Bez sieci.
python -m unittest tests.test_claude_watch_pusta_lista_20261231 -v

30 XII 2026 15:31:32Z strażnik dostał z API puste listy (`runs_seen: 0`), choć o 14:37Z widział 100 przebiegów, a cykle z 15:07
i 15:22 były udane. Otworzył zgłoszenia 208 (DISPATCHER_SILENT, NO_SUCCESSFUL_CYCLE) i 209 (DELIVERY_MISSING dla wydania,
które sam potwierdził 54 min wcześniej); zamknęły się same o 18:00Z.
"""
import io
import json
import re
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
import gi_dispatcher_watch as watch  # noqa: E402

NOW = datetime(2026, 12, 30, 15, 31, 32, tzinfo=timezone.utc)          # 16:31 w Warszawie: wydanie, które ma już być, to 29 XII
EDITION_START = datetime(2026, 12, 29, 19, 45, tzinfo=timezone.utc)
DRIVE = {'name': 'drive', 'conclusion': 'success', 'steps': [{'name': 'Potwierdź gotowy pakiet', 'conclusion': 'success'}]}


def z(stamp):
    return stamp.isoformat().replace('+00:00', 'Z')


def item(run_id, created, event='workflow_dispatch'):
    return {'id': run_id, 'event': event, 'status': 'completed', 'conclusion': 'success',
            'created_at': z(created), 'updated_at': z(created + timedelta(minutes=1))}


class Api:
    """Wierna w potrzebnym zakresie lista przebiegów API Actions: branch, created, strony, total_count. `broken(path)` psuje odpowiedź."""

    def __init__(self, cycles, deliveries, broken=lambda path, count: False):
        self.lists = {watch.WORKFLOW: cycles, watch.DELIVERY_WORKFLOW: deliveries}
        self.broken, self.asked, self.written = broken, [], []

    def __call__(self, method, path, payload=None):
        if method != 'GET':
            self.written.append((method, path, payload))
            return {'number': 1}
        self.asked.append(path)
        found = re.search(r'/workflows/([^/]+)/runs\?branch=main(.*)$', path)
        if not found:
            return {'jobs': [DRIVE]} if path.endswith('/jobs?per_page=100') else []
        runs, query = self.lists[found[1]], found[2]
        span = re.search(r'created=([^&]+)', query)
        if span:
            since, until = (watch.parse_time(part) for part in span[1].replace('%3A', ':').split('..'))
            runs = [run for run in runs if since <= watch.parse_time(run['created_at']) <= until]
        page = int((re.search(r'[?&]page=(\d+)', query) or [0, 1])[1])
        answer = {'total_count': len(runs), 'workflow_runs': runs[(page - 1) * 100:page * 100]}
        return self.broken(path, len(self.asked)) or answer


def cycles(hours=60):
    return [item(5000 - n, NOW - timedelta(minutes=9 + 15 * n)) for n in range(hours * 4)]


def deliveries():
    return [item(9000 - n, NOW - timedelta(minutes=7 + 15 * n), 'workflow_run') for n in range(240)]


EMPTY = {'total_count': 0, 'workflow_runs': []}


class EmptyList(unittest.TestCase):
    def setUp(self):
        self.sleep = mock.patch.object(watch.clock, 'sleep').start()
        mock.patch.dict(watch.os.environ, {'GI_DRIVE_FIRST_CLOUD_EDITION': '2026-12-10'}).start()
        mock.patch.dict(watch.os.environ).start()
        watch.os.environ.pop('GITHUB_STEP_SUMMARY', None)
        self.addCleanup(mock.patch.stopall)

    def github(self, api):
        gh = watch.GitHub('o/r')
        gh.call = api
        gh.job_log = lambda job_id: ''
        return gh

    def run_main(self, api):
        out = io.StringIO()
        self.assertEqual(watch.main([], now=NOW, github=self.github(api), out=out), 0)
        return out.getvalue()

    def created_titles(self, api):
        return [payload['title'] for method, path, payload in api.written if method == 'POST' and path.endswith('/issues')]

    def test_incident_of_30_december_opens_no_issue(self):
        api = Api(cycles(), deliveries(), broken=lambda path, count: EMPTY if '/runs?branch' in path else None)
        text = self.run_main(api)
        self.assertEqual(api.written, [])
        self.assertIn('Alarm dyspozytora nie wykonał sprawdzenia: ValueError', text)
        self.assertIn('Alarm dostawy nie wykonał sprawdzenia: ValueError', text)
        self.assertNotIn('DISPATCHER_SILENT', text)
        self.assertNotIn('DELIVERY_MISSING', text)

    def test_second_answer_after_a_pause_is_used(self):
        once = set()

        def first_time_empty(path, count):
            if '/runs?branch' in path and path not in once:
                once.add(path)
                return EMPTY
        api = Api(cycles(), deliveries(), broken=first_time_empty)
        text = self.run_main(api)
        state = json.loads(text.splitlines()[0])
        self.assertEqual((state['runs_seen'], state['alarms'], api.written), (100, [], []))
        self.assertIn('"delivered_by_run": 9000', text)
        continuity = json.loads(next(line for line in text.splitlines() if line.startswith('{"continuity"')))['continuity']
        self.assertEqual([window['cycles'] for window in continuity['windows']], [96, 240, 240])     # nie 100, jak 30 XII
        self.assertEqual(self.sleep.call_args_list[0], mock.call(watch.LIST_WAITS[0]))

    def test_missing_second_page_is_not_a_complete_list(self):
        """Ten sam odczyt dał „100 cykli w 30 dniach”: druga strona była pusta, choć total_count mówił więcej."""
        for total in (240, 0):
            broken = lambda path, count: {'total_count': total, 'workflow_runs': []} if '&page=2' in path else None  # noqa: B023, E731
            with self.assertRaisesRegex(ValueError, f'100 z {total}'):
                self.github(Api(cycles(), deliveries(), broken)).cycle_runs(NOW - timedelta(days=5), NOW)
        with self.assertRaisesRegex(ValueError, 'Pusta lista'):
            self.github(Api(cycles(), deliveries(), lambda path, count: EMPTY)).cycle_runs(NOW - timedelta(days=5), NOW)

    def test_complete_lists_ask_once_and_never_wait(self):
        api = Api(cycles(), deliveries())
        self.assertEqual(len(self.github(api).cycle_runs(NOW - timedelta(days=5), NOW)), 240)
        self.assertEqual(len(api.asked), 3)
        self.sleep.assert_not_called()

    def test_real_silence_still_raises_both_alarms(self):
        """Poprawka nie może wyciszyć prawdziwej awarii: brak dyspozycji i brak dostawy mają dalej otwierać zgłoszenia."""
        old = [item(1, EDITION_START - timedelta(hours=5), 'schedule'), item(2, EDITION_START - timedelta(hours=9))]
        api = Api(old, old)
        text = self.run_main(api)
        self.assertEqual(self.created_titles(api), [watch.TITLE, watch.DELIVERY_TITLE])
        self.assertIn('NO_SUCCESSFUL_CYCLE', text)
        self.assertIn('DELIVERY_MISSING', text)

    def test_empty_window_contradicted_by_newest_run_is_an_error(self):
        broken = lambda path, count: EMPTY if 'created=' in path else None  # noqa: E731
        with self.assertRaisesRegex(ValueError, 'Sprzeczna'):
            self.github(Api(cycles(), deliveries(), broken)).delivery_runs(EDITION_START, NOW)

    def test_waiting_fits_the_two_minute_job(self):
        """Najgorzej: lista cykli, dwa okna dostawy z potwierdzeniem i okno jakości czekają po kolei, pomiar ma własny termin."""
        self.assertLessEqual(6 * sum(watch.LIST_WAITS), 48)


if __name__ == '__main__':
    unittest.main()
