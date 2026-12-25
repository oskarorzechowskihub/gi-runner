"""Pomiar ciągłości cykli (tools/gi_dispatcher_watch.py, „continuity”). Bez sieci.
python -m unittest tests.test_claude_continuity_20261225 -v

- liczy cykle z kodem 0, najdłuższą przerwę między udanymi (także na brzegach okna) i podaje przyczynę każdego nieudanego;
- brak odczytu jest nazwany, nie liczony jako sukces; pułap liczników GitHuba nie zaniża cicho wyniku;
- pomiar idzie po wszystkich alarmach, niczego nie zgłasza, nie zmienia kodu wyjścia i nie zatrzymuje się na jednym złym logu.
"""
import io, json, os, re, sys, tempfile, unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError

ROOT = Path(__file__).resolve().parents[1]
for folder in (ROOT, ROOT / 'tests', ROOT / 'tools'):
    sys.path.insert(0, str(folder))
import gi_dispatcher_watch as watch  # noqa: E402
import test_claude_r50_odmowa_zapisu_20261223 as store  # noqa: E402

NOW = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)


def z(stamp):
    return stamp.isoformat().replace('+00:00', 'Z')


def run(minutes_ago, conclusion='success', status='completed', run_id=None):
    created = NOW - timedelta(minutes=minutes_ago)
    return {'id': run_id or int(minutes_ago * 10) + 1, 'event': 'workflow_dispatch', 'status': status, 'conclusion': conclusion,
            'created_at': z(created), 'updated_at': z(created + timedelta(minutes=1))}


def log(failed=None, generation=2520, exit_code=1, **extra):
    line = json.dumps({'exit': exit_code, 'failed': failed or {}, 'generation': generation, 'size_state': 'ok', **extra})
    return f'2026-12-25T11:00:00.0000000Z start\n2026-12-25T11:00:01.0000000Z {line}\n'


class FakeGitHub:
    """Tylko odczyt: każda próba zapisu kończy test błędem AttributeError."""
    def __init__(self, runs, logs=None, counts=None):
        self._runs, self._logs, self._counts, self.asked = runs, logs or {}, counts, []

    def cycle_runs(self, since, until):
        self.asked.append(('runs', since, until))
        return self._runs

    def cycle_count(self, since, until, status):
        self.asked.append(('count', since, until, status))
        return self._counts[status] if self._counts else 10

    def jobs(self, run_id):
        self.asked.append(('jobs', run_id))
        return [{'name': 'dispatcher-watch', 'id': -1}, {'name': 'cycle', 'id': run_id}]

    def job_log(self, job_id):
        text = self._logs.get(job_id, '')
        if isinstance(text, Exception):
            raise text
        return text


class Window(unittest.TestCase):
    def test_counts_only_finished_cycles_inside_the_window(self):
        runs = [run(m) for m in range(5, 24 * 60, 15)] + [run(24 * 60 + 5), run(1, status='in_progress', conclusion=None)]
        found = watch.cycle_window(runs, NOW, 24)
        self.assertEqual((found['cycles'], found['ok']), (96, 96))

    def test_the_longest_gap_is_between_successful_cycles(self):
        runs = [run(m) for m in range(5, 24 * 60, 15) if not 300 <= m <= 400]
        runs += [run(m, 'failure') for m in range(305, 400, 15)]
        self.assertEqual(watch.cycle_window(runs, NOW, 24)['longest_gap_min'], 120)

    def test_the_edges_of_the_window_count_as_a_gap(self):
        self.assertEqual(watch.cycle_window([run(200)], NOW, 24)['longest_gap_min'], 24 * 60 - 199)
        self.assertEqual(watch.cycle_window([run(24 * 60 - 1)], NOW, 24)['longest_gap_min'], 24 * 60 - 2)
        self.assertEqual(watch.cycle_window([], NOW, 24), {'hours': 24, 'cycles': 0, 'ok': 0, 'longest_gap_min': 24 * 60})

    def test_a_cycle_finished_after_the_reading_does_not_move_the_edge(self):
        late = {**run(10), 'updated_at': z(NOW + timedelta(minutes=30))}
        self.assertEqual(watch.cycle_window([late], NOW, 24)['longest_gap_min'], 24 * 60)

    def test_a_cancelled_cycle_is_not_a_success(self):
        found = watch.cycle_window([run(20), run(5, 'cancelled')], NOW, 24)
        self.assertEqual((found['cycles'], found['ok']), (2, 1))


class Continuity(unittest.TestCase):
    def test_every_failed_cycle_of_the_day_gets_its_cause(self):
        runs = [run(5), run(20, 'failure', run_id=77), run(35, 'failure', run_id=78), run(25 * 60, 'failure', run_id=79)]
        github = FakeGitHub(runs, {77: log({'sejm-eli-legal-acts': 'TIMEOUT'}), 78: 'przerwany przed podsumowaniem\n'})
        found = watch.evaluate_continuity(github, NOW)
        self.assertEqual([(f['run'], f['sources'], f['saved']) for f in found['failed_24h']],
                         [(77, {'sejm-eli-legal-acts': 'TIMEOUT'}, True), (78, None, None)])
        text = watch.continuity_text(found)
        self.assertIn('sejm-eli-legal-acts TIMEOUT; baza zapisana', text)
        self.assertIn('przyczyna i zapis bazy nieznane, bez wiersza wyniku', text)
        self.assertNotIn('przebieg 79', text)

    def test_a_failed_cycle_that_saved_its_data_counts_as_saved_not_as_successful(self):
        runs = [run(5), run(20, 'failure', run_id=77), run(35, 'failure', run_id=78), run(50, 'failure', run_id=79)]
        github = FakeGitHub(runs, {77: log({'x': 'TIMEOUT'}), 78: log(save_refused={'reason': 'limit'}), 79: OSError('log')})
        text = watch.continuity_text(watch.evaluate_continuity(github, NOW))
        self.assertIn('24 h: 1 z 4 z kodem 0 (25,0 %)', text)
        self.assertIn('- dane z ostatnich 24 h zapisało 2 z 4 cykli; o 1 nie wiadomo\n', text)

    def test_saved_cycles_without_doubt_have_no_remark(self):
        text = watch.continuity_text(watch.evaluate_continuity(FakeGitHub([run(5), run(20)]), NOW))
        self.assertIn('- dane z ostatnich 24 h zapisało 2 z 2 cykli\n', text)

    def test_an_interrupted_collection_names_its_code_and_limit(self):
        github = FakeGitHub([run(20, 'failure', run_id=77), run(35, 'failure', run_id=78)],
                            {77: log(exit_code=124, timeout_seconds=1260), 78: log(exit_code=1)})
        text = watch.continuity_text(watch.evaluate_continuity(github, NOW))
        self.assertIn('zbieranie zakończone kodem 124 po limicie 1260 s, bez nazwy źródła; baza zapisana', text)
        self.assertIn('zbieranie zakończone kodem 1, bez nazwy źródła; baza zapisana', text)

    def test_a_cancelled_cycle_without_a_log_is_named(self):
        github = FakeGitHub([run(20, 'cancelled', run_id=77)], {77: HTTPError('x', 404, 'Not Found', None, None)})
        text = watch.continuity_text(watch.evaluate_continuity(github, NOW))
        self.assertIn('(przebieg 77, cancelled): przyczyna i zapis bazy nieznane, bez wiersza wyniku (HTTPError)', text)

    def test_one_unreadable_log_is_named_and_the_rest_is_measured(self):
        github = FakeGitHub([run(20, 'failure', run_id=77), run(35, 'failure', run_id=78)],
                            {77: OSError('log'), 78: log({'gus-bdl-statistics': 'RATE_LIMITED'})})
        found = watch.evaluate_continuity(github, NOW)
        self.assertEqual(found['failed_24h'][0]['error'], 'OSError')
        self.assertEqual(found['failed_24h'][1]['sources'], {'gus-bdl-statistics': 'RATE_LIMITED'})
        self.assertIn('bez wiersza wyniku (OSError)', watch.continuity_text(found))

    def test_causes_beyond_the_limit_are_counted_not_hidden(self):
        runs = [run(m, 'failure', run_id=1000 + m) for m in range(5, 5 + 15 * (watch.MAX_CAUSE_LOOKUPS + 3), 15)]
        github = FakeGitHub(runs, {r['id']: log({'x': 'TIMEOUT'}) for r in runs})
        found = watch.evaluate_continuity(github, NOW)
        self.assertEqual((len(found['failed_24h']), found['failed_24h_not_read']), (watch.MAX_CAUSE_LOOKUPS, 3))
        self.assertEqual(found['failed_24h'][0]['run'], 1005)         # najnowsze najpierw
        self.assertIn('nieudane bez odczytanej przyczyny: 3', watch.continuity_text(found))

    def test_thirty_days_are_added_from_parts_that_do_not_overlap(self):
        github = FakeGitHub([run(5)], counts={'completed': 1000, 'success': 940})
        found = watch.evaluate_continuity(github, NOW)
        self.assertEqual((found['days'], found['days_cycles'], found['days_ok']), (30, 3000, 2820))
        self.assertIn('30 dni: 2820 z 3000 z kodem 0 (94,0 %)', watch.continuity_text(found))
        spans = sorted(a[1:3] for a in github.asked if a[0] == 'count' and a[3] == 'success')
        self.assertEqual((spans[0][0], spans[-1][1]), (NOW - timedelta(days=30), NOW))
        for (_, end), (start, _) in zip(spans, spans[1:]):
            self.assertEqual(start - end, timedelta(seconds=1))

    def test_a_count_at_githubs_ceiling_is_refused(self):
        github = FakeGitHub([run(5)], counts={'completed': watch.COUNT_CEILING, 'success': 2300})
        with self.assertRaises(ValueError):
            watch.evaluate_continuity(github, NOW)

    def test_no_cycles_is_not_a_perfect_score(self):
        text = watch.continuity_text(watch.evaluate_continuity(FakeGitHub([], counts={'completed': 0, 'success': 0}), NOW))
        self.assertIn('24 h: 0 z 0 z kodem 0, najdłuższa przerwa między udanymi 1440 min', text)
        self.assertNotIn('%', text)


class RealOutput(store.Magazyn):
    """Przyczyna czytana z prawdziwego wydruku runner.cycle na atrapie magazynu, nie z wiersza ułożonego w teście."""
    def measured(self, code, printed):
        self.assertNotEqual(code, 0)
        stamped = '\n'.join('2026-12-25T11:00:01.0000000Z ' + line for line in '\n'.join(printed).splitlines())
        state = watch.evaluate_continuity(FakeGitHub([run(20, 'failure', run_id=1)], {1: stamped}), NOW)
        return state['failed_24h'][0], watch.continuity_text(state).strip().splitlines()[-1]

    def assertUnsaved(self, code, printed, reason):
        found, text = self.measured(code, printed)
        self.assertIs(found['saved'], False)
        self.assertIn(reason, text)
        self.assertTrue(text.endswith('; baza NIEZAPISANA'), text)
        self.assertNotIn('kod 0', text)

    def test_a_refused_save(self):
        code, printed, _ = self.cykl(RAW_READ_LIMIT=self.za_maly())
        self.assertEqual(code, 7)
        self.assertUnsaved(code, printed, self.notatka()['reason'])

    def test_another_cycle_saved_first(self):
        current = store.cycle.current_generation
        with mock.patch.object(store.cycle, 'current_generation', lambda kv: current(kv) + 1):
            code, printed, _ = self.cykl()
        self.assertEqual(code, 4)
        self.assertUnsaved(code, printed, 'ktoś zapisał bazę w trakcie cyklu')

    def test_a_database_rejected_before_the_save(self):
        with mock.patch.object(store.dbstore, 'check_gi_db', side_effect=store.dbstore.Inconsistent('integrity_check')):
            code, printed, _ = self.cykl()
        self.assertEqual(code, 5)
        self.assertUnsaved(code, printed, 'obraz bazy odrzucony przed zapisem (integrity_check)')

    def test_a_stored_database_that_cannot_be_read(self):
        with mock.patch.object(store.dbstore, 'load_consistent', side_effect=store.dbstore.Inconsistent('brak części')):
            code, printed, _ = self.cykl('gzip-legacy')
        self.assertEqual(code, 3)
        self.assertUnsaved(code, printed, 'baza w KV niespójna z meta (brak części)')

    def test_the_storage_alarm_still_reads_only_lines_with_a_size(self):
        with mock.patch.object(store.dbstore, 'check_gi_db', side_effect=store.dbstore.Inconsistent('integrity_check')):
            _, printed, _ = self.cykl()
        self.assertIsNotNone(watch.last_cycle_line('\n'.join(printed)))
        self.assertIsNone(watch.cycle_summary('\n'.join(printed)))


class Reading(unittest.TestCase):
    def test_past_the_deadline_nothing_more_is_asked(self):
        gh = watch.GitHub('o/r')
        with mock.patch.object(watch, 'urlopen') as net:
            net.return_value.__enter__.return_value.read.return_value = b'{"total_count": 5}'
            self.assertEqual(gh.cycle_count(NOW - timedelta(days=1), NOW, 'success'), 5)
            gh.deadline = watch.clock.monotonic() - 1
            with self.assertRaises(TimeoutError):
                gh.cycle_count(NOW - timedelta(days=1), NOW, 'success')
        self.assertEqual(net.call_count, 1)

    def test_pages_are_read_to_the_end_without_repeats(self):
        gh = watch.GitHub('o/r')
        pages = [[{'id': i} for i in range(100)], [{'id': i} for i in range(98, 150)]]
        with mock.patch.object(gh, 'call', side_effect=[{'workflow_runs': p} for p in pages]) as call:
            self.assertEqual(len(gh.cycle_runs(NOW - timedelta(days=7), NOW)), 150)
        self.assertIn('/workflows/gi.yml/runs?branch=main&created=2026-12-18T12%3A00%3A00Z..2026-12-25T12%3A00%3A00Z&per_page=100&page=2',
                      call.call_args[0][1])

    def test_a_list_cut_by_the_page_limit_is_an_error_not_a_result(self):
        gh = watch.GitHub('o/r')
        answers = ({'workflow_runs': [{'id': page * 100 + i} for i in range(100)]} for page in range(99))
        with mock.patch.object(gh, 'call', side_effect=answers), self.assertRaises(ValueError):
            gh.cycle_runs(NOW - timedelta(days=7), NOW)

    def test_the_count_asks_for_one_status(self):
        gh = watch.GitHub('o/r')
        with mock.patch.object(gh, 'call', return_value={'total_count': 909}) as call:
            self.assertEqual(gh.cycle_count(NOW - timedelta(days=10), NOW, 'success'), 909)
        self.assertIn('&status=success&per_page=1', call.call_args[0][1])


class Main(unittest.TestCase):
    class Quiet(FakeGitHub):
        """Alarmy w normie; pomiar może się nie udać."""
        def __init__(self, runs, broken=False, **kw):
            super().__init__(runs, **kw)
            self.broken = broken

        def runs(self):
            return self._runs

        def delivery_runs(self, since, until):
            return []

        def open_alarm(self, title=watch.TITLE):
            self.asked.append(('alarm', getattr(self, 'deadline', None)))
            return None

        def cycle_runs(self, since, until):
            if self.broken:
                raise OSError('sieć')
            return super().cycle_runs(since, until)

    def call(self, github):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'summary.md'
            keep = {k: v for k, v in os.environ.items() if k != 'GI_DRIVE_FIRST_CLOUD_EDITION'}
            with mock.patch.dict(os.environ, {**keep, 'GITHUB_STEP_SUMMARY': str(path)}, clear=True):
                out = io.StringIO()
                code = watch.main([], now=NOW, github=github, out=out)
            return code, out.getvalue(), path.read_text(encoding='utf-8')

    def test_the_measurement_comes_last_and_reports_nothing(self):
        runs = [run(m) for m in range(5, 24 * 60, 15)]
        github = self.Quiet(runs, logs={runs[0]['id']: log(exit_code=0)})
        before = watch.clock.monotonic()
        code, out, summary = self.call(github)
        self.assertEqual(code, 0)
        self.assertEqual({a for a in github.asked if a[0] == 'alarm'}, {('alarm', None)}, 'limit czasu dotyczy tylko pomiaru')
        self.assertTrue(before + 60 < github.deadline < watch.clock.monotonic() + 90, 'zadanie ma 120 s')
        self.assertEqual(json.loads(out.splitlines()[-1])['continuity']['windows'][0], {'hours': 24, 'cycles': 96, 'ok': 96, 'longest_gap_min': 15})
        self.assertLess(summary.index('Dyspozytor i cykle w normie'), summary.index('Ciągłość cykli'))
        self.assertNotIn('::warning::', out)

    def test_a_failed_measurement_keeps_the_alarms_and_the_exit_code(self):
        runs = [run(m) for m in range(5, 24 * 60, 15)]
        code, out, summary = self.call(self.Quiet(runs, broken=True, logs={runs[0]['id']: log(exit_code=0)}))
        self.assertEqual(code, 0)
        self.assertIn('Pomiar ciągłości cykli się nie wykonał: OSError', out)
        self.assertIn('Dyspozytor i cykle w normie', summary)
        self.assertNotIn('Ciągłość cykli', summary)

    def test_the_text_is_safe_for_a_public_page(self):
        github = FakeGitHub([run(20, 'failure', run_id=77)], {77: log({'sejm-eli-legal-acts': 'TIMEOUT'})})
        text = watch.continuity_text(watch.evaluate_continuity(github, NOW))
        for forbidden in ('http', 'workers.dev', '@', 'token'):
            self.assertNotIn(forbidden, text.lower())
        self.assertIsNone(re.search(r'\n\n\n', text))


if __name__ == '__main__':
    unittest.main()
