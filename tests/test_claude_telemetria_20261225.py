"""Telemetria: niezawodność silnika osobno, kompletność informacji osobno (R52-GI-158, decyzja właściciela z 25 XII 2026). Bez sieci.
python -m unittest tests.test_claude_telemetria_20261225 -v

- mianownikiem są wszystkie oczekiwane cykle, także nieuruchomione, a nie przebiegi widoczne na GitHubie;
- sukces wymaga danych w bazie: kod 0 bez śladu w dzienniku, przebieg przerwany i odpowiedź nieczytelna dla GI nim nie są;
- awaria źródła zostaje w wyniku (DEGRADED), nie znika w sukcesie silnika;
- dawny wskaźnik (kod 0) jest liczony dalej, z tych samych przebiegów.
"""
import sqlite3, sys, tempfile, unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for folder in (ROOT, ROOT / 'tests', ROOT / 'tools'):
    sys.path.insert(0, str(folder))
import gi_dispatcher_watch as watch  # noqa: E402
import test_claude_continuity_20261225 as continuity  # noqa: E402
import test_claude_silent_sources_20261225 as silent  # noqa: E402
from gi_sources.registry import build_adapters  # noqa: E402
from gi_sources.store import SourceStore  # noqa: E402
from runner import cycle, telemetry  # noqa: E402

START = datetime(2026, 12, 24, 0, 7, tzinfo=timezone.utc)
SLOT = timedelta(minutes=15)
AGENDA, NOAA = silent.AGENDA, silent.NOAA                                  # granice: 48 h i 6 h
z = continuity.z


def packed(marks):
    return ''.join(f'1{mark}' for mark in marks)


def journal(marks, **extra):
    return {'since': z(START), 'until': z(START + SLOT * len(marks)), 'slot_min': 15, 'slots': packed(marks), 'sources': {},
            'fresh': [0, 0], 'recovery': {key: telemetry.recovery([]) for key in ('external', 'own')}, **extra}


def cycle_run(slot, conclusion='success', late=0.2, lasts=1.0, sha='a', status='completed'):
    created = START + SLOT * slot + timedelta(minutes=late)
    return {'id': int(slot * 1000 + late * 10), 'event': 'workflow_dispatch', 'status': status, 'conclusion': conclusion, 'head_sha': sha,
            'created_at': z(created), 'updated_at': z(created + timedelta(minutes=lasts))}


class Engine(unittest.TestCase):
    def day(self, runs, marks):
        return watch.evaluate_engine(runs, journal(marks))['windows'][0]

    def states(self, runs, marks):
        return {name: n for name, n in self.day(runs, marks)['states'].items() if n}

    def test_a_cycle_that_never_started_is_in_the_denominator(self):
        found = self.day([cycle_run(0), cycle_run(3)], 'S..S')
        self.assertEqual((found['expected'], found['engine_ok'], found['states']['MISSED']), (4, 2, 2))
        self.assertEqual((found['exit_zero'], found['runs']), (2, 2))          # dawny wskaźnik: 100 % na tych samych danych

    def test_a_source_outage_counts_for_the_engine_and_not_for_the_information(self):
        found = self.day([cycle_run(0), cycle_run(1, 'failure')], 'SE')
        self.assertEqual((found['engine_ok'], found['informed'], found['states']['DEGRADED']), (2, 1, 1))
        self.assertEqual((found['exit_zero'], found['runs']), (1, 2))

    def test_partial_data_is_not_full_information_although_the_exit_code_is_zero(self):
        found = self.day([cycle_run(0)], 'P')
        self.assertEqual((found['engine_ok'], found['informed']), (1, 0))

    def test_nothing_in_the_database_is_never_a_success(self):
        self.assertEqual(self.states([cycle_run(0), cycle_run(1)], 'S.'), {'SUCCESS': 1, 'EMPTY': 1})
        self.assertEqual(self.states([cycle_run(0), cycle_run(1, 'failure')], 'S.'), {'SUCCESS': 1, 'FAILED': 1})
        self.assertEqual(self.states([cycle_run(0), cycle_run(1, 'failure')], 'SX'), {'SUCCESS': 1, 'EMPTY': 1})
        self.assertEqual(self.day([cycle_run(0), cycle_run(1)], 'S.')['exit_zero_in_db'], 1)

    def test_an_answer_gi_could_not_read_is_a_failure_of_gi(self):
        for conclusion in ('failure', 'success'):
            found = self.day([cycle_run(0, conclusion)], 'I')
            self.assertEqual((found['engine_ok'], found['states']['FAILED'], found['own_fault']), (0, 1, 1))

    def test_what_cannot_be_settled_is_unknown(self):
        self.assertEqual(self.states([cycle_run(0, 'cancelled')], 'S'), {'UNKNOWN': 1})
        self.assertEqual(self.states([cycle_run(0, None, status='in_progress')], 'S'), {'UNKNOWN': 1})
        self.assertEqual(self.states([cycle_run(0, 'failure')], 'S'), {'UNKNOWN': 1})

    def test_a_cycle_just_before_the_slot_serves_it_and_is_counted_apart(self):
        """Dyspozytor nie wysyła cyklu, gdy poprzedni skończył się przed chwilą; później niż EARLY to już brak cyklu."""
        extra = cycle_run(0, late=8)                                           # koniec 6 min przed następnym terminem
        found = self.day([cycle_run(0), extra, cycle_run(2)], 'S.S')
        self.assertEqual((found['engine_ok'], found['early'], found['states']['MISSED']), (3, 1, 0))
        found = self.day([cycle_run(0, late=0.2, lasts=2), cycle_run(2)], 'S.S')     # koniec 12,8 min przed terminem
        self.assertEqual((found['engine_ok'], found['early'], found['states']['MISSED']), (2, 0, 1))

    def test_a_failed_cycle_before_the_slot_does_not_serve_it_as_a_success(self):
        runs = [cycle_run(0), cycle_run(0, 'failure', late=8), cycle_run(2)]
        self.assertEqual(self.states(runs, 'S.S'), {'SUCCESS': 1, 'UNKNOWN': 1, 'RECOVERED': 1})

    def test_a_long_cycle_serves_the_slots_it_covers_but_not_in_time(self):
        found = self.day([cycle_run(0, lasts=40), cycle_run(3)], 'S..S')
        self.assertEqual((found['engine_ok'], found['states']['MISSED'], found['on_time']), (4, 0, 2))

    def test_recovered_is_the_first_full_cycle_after_a_break_on_the_same_code(self):
        found = self.day([cycle_run(0), cycle_run(1, 'failure'), cycle_run(3), cycle_run(4)], 'S..SS')
        self.assertEqual({k: v for k, v in found['states'].items() if v}, {'SUCCESS': 2, 'RECOVERED': 1, 'FAILED': 1, 'MISSED': 1})
        self.assertEqual((found['outages'], found['back_same_code'], found['back_new_code'], found['longest_outage_min']), (1, 1, 0, 30))

    def test_a_return_after_a_code_change_is_not_called_recovery(self):
        found = self.day([cycle_run(0), cycle_run(1, 'failure'), cycle_run(2, sha='b')], 'S.S')
        self.assertEqual((found['states']['RECOVERED'], found['back_same_code'], found['back_new_code']), (0, 0, 1))

    def test_a_break_that_lasts_is_open(self):
        found = self.day([cycle_run(0)], 'S...')
        self.assertEqual((found['outages'], found['outage_open'], found['longest_outage_min']), (1, 1, None))

    def test_a_day_is_cut_from_the_end_and_the_rest_stays_in_the_longer_window(self):
        marks = 'S' * 100
        found = watch.evaluate_engine([cycle_run(i) for i in range(4, 100)], journal(marks))['windows']
        self.assertEqual([(w['expected'], w['states']['MISSED']) for w in found], [(96, 0), (100, 4), (100, 4)])

    def test_a_broken_map_is_an_error_not_a_zero(self):
        for broken in ({'slots': '4Q'}, {'slots': '3S'}, {'slots': '', 'until': z(START)}, {'slots': None}):
            with self.assertRaises((ValueError, TypeError)):
                watch.evaluate_engine([], {**journal('SSSS'), **broken})


class Report(unittest.TestCase):
    def test_both_definitions_stand_side_by_side(self):
        now = START + SLOT * 4 + timedelta(minutes=1)
        runs = [cycle_run(0), cycle_run(1, 'failure'), cycle_run(3)]
        state = watch.evaluate_continuity(continuity.FakeGitHub(runs), now, journal('SE.S'))
        text = watch.continuity_text(state)
        self.assertIn('| Niezawodność silnika: dane zapisane, awarie źródeł nazwane | 3 z 4 (75,0 %) |', text)
        self.assertIn('| Dawny wskaźnik, te same przebiegi: kod 0 | 2 z 3 (66,6 %) |', text)
        self.assertIn('- 30 dni: 2 z 3 z kodem 0 (66,7 %)', text)
        self.assertIn('to inny sposób liczenia, nie poprawa działania', text)

    def test_a_percent_is_never_rounded_up_to_the_goal(self):
        self.assertEqual(watch.percent(9899, 10000), '9899 z 10000 (98,9 %)')
        self.assertEqual(watch.percent(0, 0), '0 z 0')

    def test_without_the_journal_the_old_measure_stays_and_the_gap_is_named(self):
        for given, said in ((None, 'brak pola telemetry'), ({'since': None}, 'dziennik przebiegów jest pusty'), ({'since': 5}, 'niedostępna')):
            state = watch.evaluate_continuity(continuity.FakeGitHub([cycle_run(0)]), START + SLOT, given)
            self.assertIsNone(state['engine'])
            self.assertIn(said, watch.continuity_text(state))
            self.assertIn('- 24 h: 1 z 1 z kodem 0', watch.continuity_text(state))
        state = watch.evaluate_continuity(continuity.FakeGitHub([]), START, None, 'OperationalError')
        self.assertIn('OperationalError', watch.continuity_text(state))

    def test_weak_sources_are_listed_and_the_rest_counted(self):
        good = {'tries': 10, 'ok': 10, 'partial': 0, 'external': 0, 'own': 0, 'covered': 100.0}
        bad = {'tries': 10, 'ok': 6, 'partial': 1, 'external': 2, 'own': 1, 'covered': 88.8}
        text = watch.engine_text(watch.evaluate_engine([cycle_run(0)], journal('S')), {
            'sources': {'dobre': good, 'slabe': bad, 'niepytane': {**good, 'tries': 0, 'ok': 0, 'covered': None}}, 'fresh': [2, 3],
            'recovery': {'external': {'series': 2, 'back': 1, 'open': 1, 'median_min': 40, 'longest_min': 40}, 'own': telemetry.recovery([])}})
        self.assertIn('| slabe | 6 z 10 (60,0 %) | 1 | 2 | 1 | 88,8 % |', text)
        self.assertIn('| niepytane | 0 z 0 | 0 | 0 | 0 | brak |', text)
        self.assertIn('Bez żadnej porażki: 1 źródeł', text)
        self.assertIn('świeże dane ma teraz 2 z 3 (66,6 %)', text)
        self.assertIn('Awarie źródeł w 30 dniach: 2, zakończone udanym odczytem 1, trwa 1', text)


class Journal(unittest.TestCase):
    """Pomiar z prawdziwego schematu bazy."""
    NOW = START + timedelta(hours=3, minutes=5)

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'gi.sqlite3'
        with SourceStore(self.path) as store:
            for source_id, adapter in build_adapters().items():
                store.ensure_source(source_id, enabled=source_id in (AGENDA, NOAA), interval_seconds=adapter.schedule.interval_seconds)
        self.n = 0

    def run_at(self, minutes, status='OK', source=NOAA, finished=True):
        self.n += 1
        started = START + timedelta(minutes=minutes)
        con = sqlite3.connect(self.path)
        with con:
            con.execute("INSERT INTO runs(run_id,source_id,trigger,correlation_id,started_at,finished_at,status,app_version,parser_version) "
                        "VALUES(?,?,'schedule','c',?,?,?,'t','t')",
                        (str(self.n), source, z(started), z(started + timedelta(minutes=1)) if finished else None, status))
        con.close()

    def measure(self, **kw):
        return telemetry.measure(self.path, kw.pop('now', self.NOW), **kw)

    def test_the_map_names_the_worst_answer_of_each_slot(self):
        for minutes, status in ((0, 'OK'), (16, 'OK_NO_CHANGE'), (17, 'PARTIAL'), (31, 'FAILED_SOURCE_UNAVAILABLE'), (32, 'OK'),
                                (46, 'FAILED_RATE_LIMITED'), (61, 'FAILED_SOURCE_FORMAT'), (62, 'OK'), (91, 'FAILED_INTERNAL'), (106, 'OK')):
            self.run_at(minutes, status)
        found = self.measure()
        self.assertEqual((found['since'], found['until']), (z(START), z(START + SLOT * 12)))
        self.assertEqual(found['slots'], '1S1P1E1X1I1.1I1S4.')

    def test_the_cycle_that_is_still_running_is_not_confirmed_yet(self):
        self.run_at(0)
        self.run_at(181)                                                       # termin bieżącego cyklu: zapis dopiero nastąpi
        self.assertEqual(self.measure()['slots'], '1S11.')

    def test_an_unfinished_or_future_run_confirms_nothing(self):
        self.run_at(0)
        self.run_at(16, 'RUNNING', finished=False)
        self.run_at(5000)
        found = self.measure()
        self.assertTrue(found['slots'].startswith('1S1I'), found['slots'])
        self.assertEqual(found['sources'][NOAA]['tries'], 2)

    def test_each_source_has_its_own_result(self):
        for minutes in (0, 30, 60):
            self.run_at(minutes)
        self.run_at(1, 'FAILED_SOURCE_UNAVAILABLE', AGENDA)
        self.run_at(90, 'FAILED_SOURCE_FORMAT', AGENDA)
        found = self.measure()
        self.assertEqual(found['sources'][AGENDA], {'tries': 2, 'ok': 0, 'partial': 0, 'external': 1, 'own': 1, 'covered': 0.0})
        self.assertEqual({k: v for k, v in found['sources'][NOAA].items() if k != 'covered'},
                         {'tries': 3, 'ok': 3, 'partial': 0, 'external': 0, 'own': 0})
        self.assertEqual((sorted(found['sources']), found['fresh']), ([AGENDA, NOAA], [1, 2]))

    def test_stale_data_lower_the_covered_time(self):
        self.run_at(0)                                                         # NOAA: granica 6 h
        found = self.measure(now=START + timedelta(hours=12, minutes=1))
        self.assertEqual((found['sources'][NOAA]['covered'], found['fresh']), (49.9, [0, 2]))

    def test_returns_after_outages_are_kept_apart_from_our_own_failures(self):
        for minutes, status in ((0, 'OK'), (15, 'FAILED_SOURCE_UNAVAILABLE'), (30, 'FAILED_RATE_LIMITED'), (45, 'OK'),
                                (60, 'FAILED_SOURCE_UNAVAILABLE'), (75, 'FAILED_SOURCE_FORMAT'), (90, 'PARTIAL'), (105, 'FAILED_SOURCE_UNAVAILABLE')):
            self.run_at(minutes, status)
        self.assertEqual(self.measure()['recovery'], {
            'external': {'series': 2, 'back': 1, 'open': 1, 'median_min': 31, 'longest_min': 31},
            'own': {'series': 1, 'back': 1, 'open': 0, 'median_min': 31, 'longest_min': 31}})

    def test_the_window_starts_with_its_first_full_slot(self):
        self.run_at(-20 * 24 * 60)
        self.run_at(0)
        found = self.measure(days=1)
        self.assertEqual((found['since'], sum(int(n) for n in found['slots'].replace('S', ' ').replace('.', ' ').split())),
                         (z(START - timedelta(hours=20, minutes=45)), 95))

    def test_an_empty_journal_is_said_not_scored(self):
        found = self.measure()
        self.assertEqual((found['since'], found['slots']), (None, ''))
        state = watch.evaluate_continuity(continuity.FakeGitHub([]), self.NOW, found)
        self.assertIsNone(state['engine'])

    def test_the_watch_reads_what_the_cycle_wrote(self):
        for minutes, status in ((0, 'OK'), (15, 'FAILED_SOURCE_UNAVAILABLE'), (16, 'OK'), (45, 'OK')):
            self.run_at(minutes, status)
        runs = [cycle_run(0), cycle_run(1, 'failure'), cycle_run(3)] + [cycle_run(i) for i in range(4, 12)]
        found = watch.evaluate_continuity(continuity.FakeGitHub(runs), self.NOW, self.measure())['engine']['windows'][0]
        self.assertEqual({k: v for k, v in found['states'].items() if v},
                         {'SUCCESS': 1, 'RECOVERED': 1, 'DEGRADED': 1, 'EMPTY': 8, 'MISSED': 1})

    def test_the_measurement_never_creates_a_database(self):
        missing = self.path.with_name('brak.sqlite3')
        with self.assertRaises(sqlite3.OperationalError):
            telemetry.measure(missing, self.NOW)
        self.assertFalse(missing.exists())


class CycleLine(silent.CycleLine):
    def test_the_line_carries_the_measurement_and_the_exit_code_stays(self):
        code, line = self.line()
        self.assertEqual((code, sorted(line['telemetry'])[:2]), (0, ['fresh', 'recovery']))

    def test_a_broken_telemetry_does_not_change_the_result(self):
        with mock.patch.object(cycle.telemetry, 'measure', side_effect=sqlite3.OperationalError('x')):
            code, line = self.line()
        self.assertEqual((code, line['telemetry_error']), (0, 'OperationalError'))
        self.assertNotIn('telemetry', line)


if __name__ == '__main__':
    unittest.main()
