"""Telemetria: niezawodność silnika osobno, kompletność informacji osobno (R52-GI-158, decyzja właściciela z 25 XII 2026). Bez sieci.
python -m unittest tests.test_claude_telemetria_20261225 -v

- mianownikiem są wszystkie oczekiwane cykle, także nieuruchomione, a nie przebiegi widoczne na GitHubie;
- sukces wymaga danych w bazie: kod 0 bez śladu w dzienniku, przebieg przerwany i odpowiedź nieczytelna dla GI nim nie są;
- awaria źródła zostaje w wyniku (DEGRADED), nie znika w sukcesie silnika;
- dawny wskaźnik (kod 0) jest liczony dalej, z tych samych przebiegów.
"""
import json, sqlite3, sys, tempfile, time, unittest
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


def journal(marks, **extra):
    """Znak na termin: wpis minutę po jego początku; kropka to brak wpisu. Para (minuta, znak) wskazuje inną chwilę."""
    found = [(15 * i + 1, mark) for i, mark in enumerate(marks) if mark != '.'] if isinstance(marks, str) else marks
    length = 15 * len(marks) if isinstance(marks, str) else marks[-1][0] // 15 * 15 + 15
    return {'since': z(START), 'until': z(START + timedelta(minutes=length)), 'sources': {}, 'fresh': [0, 0],
            'cycles': telemetry.packed([(START + timedelta(minutes=m), mark) for m, mark in found], START),
            'recovery': {key: telemetry.recovery([]) for key in ('external', 'own')}, **extra}


def cycle_run(slot, conclusion='success', late=0.2, lasts=1.0, sha='a', status='completed'):
    created = START + SLOT * slot + timedelta(minutes=late)
    return {'id': int(slot * 1000 + late * 10), 'event': 'workflow_dispatch', 'status': status, 'conclusion': conclusion, 'head_sha': sha,
            'created_at': z(created), 'updated_at': z(created + timedelta(minutes=lasts))}


class Engine(unittest.TestCase):
    def day(self, runs, marks, now=None):
        found = journal(marks)
        return watch.evaluate_engine(runs, found, now or watch.parse_time(found['until']) + timedelta(minutes=1))['windows'][0]

    def states(self, *given):
        return {name: n for name, n in self.day(*given)['states'].items() if n}

    def test_a_cycle_that_never_started_is_in_the_denominator(self):
        found = self.day([cycle_run(0), cycle_run(3)], 'S..S')
        self.assertEqual((found['expected'], found['engine_ok'], found['states']['MISSED']), (4, 2, 2))
        self.assertEqual((found['exit_zero'], found['runs']), (2, 2))          # dawny wskaźnik: 100 % na tych samych danych

    def test_a_source_outage_counts_for_the_engine_and_not_for_the_information(self):
        found = self.day([cycle_run(0), cycle_run(1, 'failure')], 'SE')
        self.assertEqual((found['engine_ok'], found['informed'], found['states']['DEGRADED']), (2, 1, 1))
        self.assertEqual((found['exit_zero'], found['runs']), (1, 2))

    def test_partial_data_or_a_source_waiting_after_an_outage_is_not_full_information(self):
        for mark in 'PW':
            found = self.day([cycle_run(0)], mark)
            self.assertEqual((found['engine_ok'], found['informed']), (1, 0))

    def test_nothing_in_the_database_is_never_a_success(self):
        self.assertEqual(self.states([cycle_run(0), cycle_run(1)], 'S.'), {'SUCCESS': 1, 'EMPTY': 1})
        self.assertEqual(self.states([cycle_run(0), cycle_run(1, 'failure')], 'S.'), {'SUCCESS': 1, 'FAILED': 1})
        self.assertEqual(self.states([cycle_run(0), cycle_run(1, 'failure')], 'SX'), {'SUCCESS': 1, 'EMPTY': 1})
        self.assertEqual(self.day([cycle_run(0), cycle_run(1)], 'S.')['exit_zero_in_db'], 1)

    def test_an_empty_cycle_does_not_borrow_the_entry_of_its_neighbour(self):
        """Dwa przebiegi w jednym terminie: drugi, pusty, obsługuje następny termin i nie dostaje sukcesu pierwszego."""
        runs = [cycle_run(0), cycle_run(0, late=8), cycle_run(2)]
        found = self.day(runs, 'S.S')
        self.assertEqual({k: v for k, v in found['states'].items() if v}, {'SUCCESS': 2, 'EMPTY': 1})
        self.assertEqual((found['exit_zero_in_db'], found['exit_zero']), (2, 3))

    def test_a_run_over_the_edge_of_a_slot_does_not_take_the_next_entry(self):
        for conclusion, state in (('failure', 'FAILED'), ('success', 'EMPTY')):
            runs = [cycle_run(0, conclusion, late=14, lasts=3), cycle_run(1, late=5), cycle_run(2)]
            self.assertEqual(self.states(runs, [(21, 'S'), (31, 'S')]),
                             {'FAILED': 1, 'RECOVERED': 1, 'SUCCESS': 1} if state == 'FAILED' else {'EMPTY': 1, 'SUCCESS': 2})

    def test_a_queued_run_answers_only_for_its_own_work(self):
        """Drugi przebieg powstał, gdy pierwszy jeszcze pracował; wpis z tego czasu należy do pierwszego."""
        runs = [cycle_run(0, lasts=20), cycle_run(1, lasts=8), cycle_run(2)]
        for marks, owned in (([(16, 'S'), (31, 'S')], ['S', '.', 'S']), ([(1, 'E'), (20, 'S'), (31, 'S')], ['E', 'S', 'S']),
                             ([(1, 'E'), (12, 'S'), (31, 'S')], ['E', '.', 'S'])):        # dwa wpisy jednego przebiegu: gorszy
            self.assertEqual([item['mark'] for item in watch.confirmed_runs(runs, journal(marks))], owned)

    def test_an_entry_without_its_run_improves_nothing(self):
        self.assertEqual(self.states([cycle_run(0), cycle_run(1)], [(9, 'S'), (16, 'S')]), {'EMPTY': 1, 'SUCCESS': 1})

    def test_a_rerun_belongs_to_the_time_it_really_ran(self):
        again = {**cycle_run(0), 'run_started_at': z(START + SLOT * 2), 'updated_at': z(START + SLOT * 2 + timedelta(minutes=2))}
        self.assertEqual(self.states([again], '..S'), {'SUCCESS': 1, 'MISSED': 2})

    def test_an_answer_gi_could_not_read_is_a_failure_of_gi(self):
        for conclusion in ('failure', 'success'):
            found = self.day([cycle_run(0, conclusion)], 'I')
            self.assertEqual((found['engine_ok'], found['states']['FAILED'], found['own_fault']), (0, 1, 1))

    def test_what_cannot_be_settled_is_unknown(self):
        for mark in 'SE':
            self.assertEqual(self.states([cycle_run(0, 'cancelled'), cycle_run(1)], mark + 'S'), {'UNKNOWN': 1, 'RECOVERED': 1})
        self.assertEqual(self.states([cycle_run(0, None, status='in_progress'), cycle_run(1)], 'SS'), {'UNKNOWN': 1, 'RECOVERED': 1})
        for mark in 'SW':
            self.assertEqual(self.states([cycle_run(0, 'failure')], mark), {'UNKNOWN': 1})
        self.assertEqual(self.states([cycle_run(0, 'timed_out')], '.'), {'FAILED': 1})

    def test_a_cycle_just_before_the_slot_serves_it_and_is_counted_apart(self):
        """Dyspozytor nie wysyła cyklu, gdy poprzedni skończył się przed chwilą; później niż EARLY to już brak cyklu."""
        for late, lasts, served in ((8, 1, 1), (4, 1.2, 1), (4, 0.8, 0)):      # koniec 6, 9,8 i 10,2 min przed następnym terminem
            runs = [cycle_run(0), cycle_run(0, late=late, lasts=lasts), cycle_run(2)]
            found = self.day(runs, [(1, 'S'), (late, 'S'), (31, 'S')])
            self.assertEqual((found['engine_ok'], found['early'], found['states']['MISSED']), (2 + served, served, 1 - served))

    def test_a_failed_cycle_before_the_slot_does_not_serve_it_as_a_success(self):
        runs = [cycle_run(0), cycle_run(0, 'failure', late=8), cycle_run(2)]
        self.assertEqual(self.states(runs, 'S.S'), {'SUCCESS': 1, 'FAILED': 1, 'RECOVERED': 1})

    def test_a_long_cycle_serves_the_slots_it_covers_but_not_in_time(self):
        found = self.day([cycle_run(0, lasts=40), cycle_run(3)], 'S..S')
        self.assertEqual((found['engine_ok'], found['states']['MISSED'], found['on_time']), (4, 0, 2))

    def test_recovered_is_the_first_full_cycle_after_a_break_on_the_same_code(self):
        found = self.day([cycle_run(0), cycle_run(1, 'failure'), cycle_run(3), cycle_run(4)], 'S..SS')
        self.assertEqual({k: v for k, v in found['states'].items() if v}, {'SUCCESS': 2, 'RECOVERED': 1, 'FAILED': 1, 'MISSED': 1})
        self.assertEqual((found['outages'], found['back_same_code'], found['back_new_code'], found['longest_outage_min']), (1, 1, 0, 30))

    def test_an_empty_cycle_neither_starts_nor_ends_a_break(self):
        found = self.day([cycle_run(0), cycle_run(2), cycle_run(3)], 'S..S')
        self.assertEqual((found['outages'], found['longest_outage_min'], found['states']['RECOVERED'], found['states']['EMPTY']), (1, 30, 1, 1))
        self.assertEqual(self.day([cycle_run(0), cycle_run(1), cycle_run(2)], 'S.S')['outages'], 0)

    def test_a_return_after_a_code_change_is_not_called_recovery(self):
        found = self.day([cycle_run(0), cycle_run(1, 'failure'), cycle_run(2, sha='b')], 'S.S')
        self.assertEqual((found['states']['RECOVERED'], found['back_same_code'], found['back_new_code']), (0, 0, 1))

    def test_a_return_from_a_break_of_unknown_code_is_not_called_recovery(self):
        found = self.day([cycle_run(2)], '..S')
        self.assertEqual((found['outages'], found['states']['RECOVERED'], found['back_same_code'], found['back_new_code']), (1, 0, 0, 0))

    def test_silence_until_now_is_counted_although_the_journal_ends_earlier(self):
        """Dziennik kończy się na ostatnim cyklu. Godziny ciszy po nim to nieuruchomione cykle, a nie brak danych do oceny."""
        runs = [cycle_run(i) for i in range(5)]
        found = self.day(runs, 'SSSS', START + SLOT * 29 + timedelta(minutes=3))
        self.assertEqual((found['expected'], found['states']['MISSED'], found['outage_open'], found['longest_outage_min']), (29, 24, 1, 375))
        self.assertEqual(found['states']['UNKNOWN'], 1)                        # piąty cykl: jego zapisu nikt jeszcze nie potwierdził

    def test_the_cycle_that_reports_waits_for_the_next_one(self):
        for status, conclusion in (('completed', 'success'), ('in_progress', None)):
            found = self.day([cycle_run(0), cycle_run(1), cycle_run(2, conclusion, status=status)], 'SS', START + SLOT * 3)
            self.assertEqual((found['expected'], found['states']['SUCCESS'], found['exit_zero'], found['runs']), (2, 2, 2, 2))
        found = self.day([cycle_run(0), cycle_run(1), cycle_run(2, 'failure')], 'SS', START + SLOT * 3)
        self.assertEqual((found['expected'], found['states']['UNKNOWN']), (3, 1))
        last = cycle_run(2, 'failure')                                         # jego wiersz mówi, że bazę zapisał: awaria źródła to nie przerwa silnika
        found = watch.evaluate_engine([cycle_run(0), cycle_run(1), last], journal('SS'), START + SLOT * 3, last['id'])['windows'][0]
        self.assertEqual((found['expected'], found['engine_ok'], found['outage_open']), (2, 2, 0))

    def test_waiting_for_confirmation_has_an_end(self):
        runs = [cycle_run(i, 'success' if i < 2 else None, status='completed' if i < 2 else 'queued') for i in range(20)]
        found = self.day(runs, 'SS', START + SLOT * 20)
        self.assertEqual((found['expected'], found['states']['UNKNOWN'], found['outage_open']), (17, 15, 1))

    def test_a_run_from_before_the_journal_is_not_called_empty(self):
        found = {**journal('SS'), 'since': z(START + SLOT), 'until': z(START + SLOT * 2), 'cycles': '1S'}
        self.assertEqual([i['mark'] for i in watch.confirmed_runs([cycle_run(0), cycle_run(1)], found)], [None, 'S'])

    def test_a_break_that_began_before_the_day_is_still_in_it(self):
        runs = [cycle_run(0)] + [cycle_run(i) for i in range(101, 105)]
        found = watch.evaluate_engine(runs, journal('S' + '.' * 100 + 'SSSS'), START + SLOT * 105)['windows']
        self.assertEqual([(w['expected'], w['states']['MISSED'], w['outages'], w['longest_outage_min']) for w in found],
                         [(96, 92, 1, 1500), (105, 100, 1, 1500), (105, 100, 1, 1500)])
        found = watch.evaluate_engine(runs, journal('S' + '.' * 100 + 'S' * 200), START + SLOT * 301)['windows'][0]
        self.assertEqual((found['outages'], found['outage_open']), (1, 1))     # ta sprzed doby już się skończyła, trwa nowa

    def test_the_first_slot_is_the_first_whole_one_of_the_journal(self):
        found = {**journal('SSS'), 'since': z(START + timedelta(minutes=1)), 'cycles': '0S15S15S'}
        self.assertEqual(watch.evaluate_engine([cycle_run(0), cycle_run(1), cycle_run(2)], found, START + SLOT * 3)['windows'][0]['expected'], 2)

    def test_a_broken_journal_is_an_error_not_a_zero(self):
        for broken in ({'cycles': '4Q'}, {'cycles': '99S'}, {'cycles': '', 'until': z(START)}, {'cycles': None}):
            with self.assertRaises((ValueError, TypeError)):
                watch.evaluate_engine([], {**journal('SSSS'), **broken}, START + SLOT * 4)
        with self.assertRaises(ValueError):                                    # sam bieżący cykl: nic do oceny
            watch.evaluate_engine([cycle_run(0)], {**journal('S'), 'until': z(START + timedelta(minutes=1)), 'cycles': ''}, START + SLOT)


class Empty(unittest.TestCase):
    """Kod 0 bez wpisu w bazie. 29 XI – 25 XII 2026: 78 takich cykli, z tego 69 bez niczego do odczytu, 8 z wpisem przypisanym
    przebiegowi obok i jeden utracony zapis (24 XII, 02:52 UTC, usterka P1 usunięta w #143)."""

    class GitHub(continuity.FakeGitHub):
        def __init__(self, runs, answers, began=None):
            super().__init__(runs, {n: continuity.log(exit_code=0, **(count if isinstance(count, dict) else {'sources': count})) if isinstance(count, (int, dict)) else count
                                    for n, (count, *_) in answers.items()})
            self.answers, self.began = answers, began

        def scheduled_since(self):
            return self.began or super().scheduled_since()

        def jobs(self, run_id):
            _count, start, end = self.answers[run_id]
            return [{'name': 'dispatcher-watch', 'id': -1, 'started_at': z(START), 'completed_at': z(START + timedelta(days=1))},
                    {'name': 'cycle', 'id': run_id, 'started_at': z(START + timedelta(minutes=start)), 'completed_at': z(START + timedelta(minutes=end))}]

    def measure(self, runs, marks, answers, began=None):
        found = journal(marks)
        state = watch.evaluate_continuity(self.GitHub(runs, answers, began), watch.parse_time(found['until']) + timedelta(minutes=1), found)
        return state['engine']['windows'][0], watch.continuity_text(state)

    def test_a_lost_write_is_a_failure_and_lowers_the_integrity(self):
        runs = [cycle_run(0), cycle_run(1), cycle_run(2)]
        day, text = self.measure(runs, 'S.S', {runs[1]['id']: (3, 15.3, 16.1)})
        self.assertEqual((day['lost'], day['states']['FAILED'], day['states']['EMPTY'], day['engine_ok'], day['outages']), (1, 1, 0, 2, 1))
        self.assertIn('mają swój wpis w bazie (bez tych, które na pewno nie miały nic do odczytu) | 2 z 3 (66,6 %) |', text)
        self.assertIn('| Zapisy, które przepadły | 1 |', text)

    def test_nothing_to_read_is_no_success_and_no_lost_write(self):
        runs = [cycle_run(0), cycle_run(1), cycle_run(2)]
        day, text = self.measure(runs, 'S.S', {runs[1]['id']: (0, 15.3, 16.1)})
        self.assertEqual((day['lost'], day['idle'], day['states']['EMPTY'], day['states']['FAILED'], day['engine_ok'], day['expected']), (0, 1, 1, 0, 2, 3))
        self.assertIn('nic do odczytu) | 2 z 2 (100,0 %) |', text)
        self.assertIn('| Zapisy, które przepadły | 0 |', text)
        self.assertIn('nic nie było do odczytu) | 1 (1) |', text)

    def test_the_entry_belongs_to_the_run_whose_job_was_working(self):
        """20 XII 2026: przebieg z 16:22 czekał na maszynę do 16:38 i na liście obejmował cykl z 16:37, który w tym czasie zapisał dane.
        Sam nie miał nic do odczytu, a dostawał jego wpis."""
        runs = [cycle_run(0, lasts=17), cycle_run(1, lasts=1), cycle_run(2)]
        marks = [(15, 'S'), (31, 'S')]
        for waited, states, lost in ((0, {'EMPTY': 1, 'SUCCESS': 2}, 0), (5, {'FAILED': 1, 'RECOVERED': 1, 'SUCCESS': 1}, 1)):       # drugi: odczytał i zapis przepadł
            day, text = self.measure(runs, marks, {runs[0]['id']: (waited, 16.2, 17.1), runs[1]['id']: (7, 15.4, 16.0)})
            self.assertEqual(({k: v for k, v in day['states'].items() if v}, day['lost'], day['exit_zero_in_db'], day['unread']), (states, lost, 2, 0))
            self.assertNotIn('nie dało się sprawdzić', text)

    def test_two_jobs_in_one_minute_do_not_share_an_entry(self):
        """17 XII (13:37:17 i 13:37:46) i 23 XII 2026 (16:37:07 i 16:37:51). Dziennik ma dokładność do minuty."""
        runs = [cycle_run(0), cycle_run(1, late=0.2, lasts=0.5), cycle_run(1, late=0.4, lasts=1.1), cycle_run(2)]
        jobs = {runs[1]['id']: (3, 15.2, 15.7), runs[2]['id']: (3, 15.8, 16.5)}
        for marks, lost in (([(1, 'S'), (15, 'S'), (31, 'S')], 1), ([(1, 'S'), (15, 'S'), (15, 'S'), (31, 'S')], 0)):
            day, _text = self.measure(runs, marks, jobs)
            self.assertEqual((day['lost'], day['exit_zero_in_db'], day['exit_zero']), (lost, 4 - lost, 4))
        read = {run: (count, START + timedelta(minutes=a), START + timedelta(minutes=b)) for run, (count, a, b) in jobs.items()}
        found = watch.confirmed_runs(runs, journal([(1, 'S'), (15, 'E'), (15, 'W'), (31, 'S')]), read)
        self.assertEqual([i['mark'] for i in found], ['S', 'E', 'W', 'S'])                  # w kolejności, w jakiej pracowały

    def test_a_run_with_nothing_to_read_does_not_take_the_entry_of_the_same_minute(self):
        """8 XII 2026: przebieg z 20:52:12 odczytał 5 źródeł, następny, z 20:52:53, nie miał nic do odczytu, a dostawał jego wpis."""
        runs = [cycle_run(0), cycle_run(1, 'failure', late=0.2, lasts=0.6), cycle_run(1, late=0.9, lasts=0.3), cycle_run(2)]
        day, _text = self.measure(runs, [(1, 'S'), (15, 'I'), (31, 'S')], {runs[1]['id']: (5, 15.3, 15.7), runs[2]['id']: (0, 15.95, 16.2)})
        self.assertEqual((day['states']['FAILED'], day['own_fault'], day['idle_runs'], day['lost']), (1, 1, 1, 0))
        self.assertEqual((day['exit_zero_in_db'], day['exit_zero']), (2, 3))

    def test_an_unreadable_log_is_said_also_when_the_run_got_an_entry(self):
        """Dwa zadania w jednej minucie, a log drugiego nieczytelny: wpis mógł należeć do pierwszego, więc wynik nie jest pewny."""
        runs = [cycle_run(0), cycle_run(1, late=0.2, lasts=0.5), cycle_run(1, late=0.4, lasts=1.1), cycle_run(2)]
        day, _text = self.measure(runs, [(1, 'S'), (15, 'S'), (31, 'S')], {runs[1]['id']: (3, 15.2, 15.7), runs[2]['id']: (OSError('x'), 15.8, 16.5)})
        self.assertEqual((day['lost'], day['unread']), (1, 1))
        runs[2]['conclusion'] = 'failure'       # tak samo, gdy drugi się nie udał: mógł zabrać wpis udanemu
        day, _text = self.measure(runs, [(1, 'S'), (15, 'S'), (31, 'S')], {runs[1]['id']: (3, 15.2, 15.7), runs[2]['id']: (OSError('x'), 15.8, 16.5)})
        self.assertEqual((day['lost'], day['unread']), (1, 1))

    def test_a_shared_entry_whose_runs_could_not_be_read_is_said(self):
        runs = [cycle_run(0, lasts=17), cycle_run(1, lasts=1), cycle_run(2)]
        day, text = self.measure(runs, [(16, 'S'), (31, 'S')], {})
        self.assertEqual(day['unread'], 2)
        self.assertIn('a 2 przebiegów nie dało się sprawdzić', text)

    def test_a_run_still_waiting_in_the_queue_owns_nothing(self):
        """7 XII 2026, 19:22 UTC: przebieg, który nigdy nie dostał maszyny, a kolejne pracowały."""
        stuck = cycle_run(1, None, status='queued')
        runs = [cycle_run(0), stuck, cycle_run(2), cycle_run(3)]
        items = watch.confirmed_runs(runs, journal('S.SS'))
        self.assertEqual([(i['mark'], i['unclear']) for i in items], [('S', False), (None, False), ('S', False), ('S', False)])
        self.assertEqual(self.measure(runs, 'S.SS', {})[0]['states']['UNKNOWN'], 1)

    def test_the_worst_answer_of_a_run_with_two_entries_stays(self):
        runs = [cycle_run(0, lasts=20), cycle_run(1, lasts=8), cycle_run(2)]
        day, _text = self.measure(runs, [(2, 'E'), (17, 'S'), (31, 'S')], {runs[0]['id']: (2, 0.4, 18.0), runs[1]['id']: (0, 18.5, 19)})
        self.assertEqual((day['states']['DEGRADED'], day['states']['EMPTY'], day['states']['SUCCESS']), (1, 1, 1))

    def test_what_could_not_be_read_is_said_and_settles_nothing(self):
        runs = [cycle_run(0), cycle_run(1), cycle_run(2)]
        for answer in ('przerwany log', OSError('x'), {'sources': None}, {'sources': True}, {'sources': 2.7}, {'sources': -1}, {'note': 'x'},
                       {'sources': 1, 'deferred': ['a', 'b']}):
            day, text = self.measure(runs, 'S.S', {runs[1]['id']: (answer, 15.3, 16.1)})
            self.assertEqual((day['lost'], day['idle'], day['unread'], day['states']['EMPTY']), (0, 0, 1, 1), answer)
            self.assertIn('nic do odczytu) | 2 z 3 (66,6 %) |', text)
            self.assertIn('| Zapisy, które przepadły | 0, a 1 przebiegów nie dało się sprawdzić |', text)
        self.assertEqual(self.measure(runs, 'S.S', {})[0]['unread'], 1)                     # nie odpowiedziała nawet lista zadań

    def test_a_source_put_off_to_the_next_cycle_was_not_read(self):
        runs = [cycle_run(0), cycle_run(1), cycle_run(2)]
        for put_off, lost, idle in ((['a', 'b'], 0, 1), (['a'], 1, 0)):
            day, _text = self.measure(runs, 'S.S', {runs[1]['id']: ({'sources': 2, 'deferred': put_off}, 15.3, 16.1)})
            self.assertEqual((day['lost'], day['idle']), (lost, idle))

    def test_only_unclear_runs_are_read_and_the_newest_first(self):
        runs = [cycle_run(0), cycle_run(1), cycle_run(2, 'failure'), cycle_run(3), cycle_run(4)]
        github = self.GitHub(runs, {r['id']: (0, 1, 2) for r in runs})
        items = watch.confirmed_runs(runs, journal('S...S'))
        self.assertEqual(sorted(watch.read_runs(github, items)), [runs[1]['id'], runs[3]['id']])
        with mock.patch.object(watch, 'MAX_UNCLEAR_LOOKUPS', 1):
            self.assertEqual(sorted(watch.read_runs(github, items)), [runs[3]['id']])

    def test_no_cycle_was_expected_before_the_schedule_existed(self):
        runs = [cycle_run(2), cycle_run(4)]
        for began, expected, missed in ((None, 5, 3), (START + timedelta(minutes=20), 3, 1)):
            day, _text = self.measure(runs, '..S.S', {}, began)
            self.assertEqual((day['expected'], day['states']['MISSED']), (expected, missed))
            self.assertEqual('terminów sprzed założenia harmonogramu' in _text, began is not None)
        self.assertIn('W dzienniku jest też 2 terminów', _text)

    def test_a_schedule_set_up_again_does_not_hide_a_break(self):
        runs = [cycle_run(i) for i in (0, 1, 6, 7)]
        day, _text = self.measure(runs, 'SS....SS', {}, START + SLOT * 6)
        self.assertEqual((day['expected'], day['states']['MISSED']), (8, 4))

    def test_the_start_of_the_schedule_comes_from_the_workflow_itself(self):
        github, asked = watch.GitHub('o/r'), []
        with mock.patch.object(github, 'call', lambda *given: asked.append(given) or {'created_at': '2026-11-29T14:22:37.000Z'}):
            self.assertEqual(z(github.scheduled_since()), '2026-11-29T14:22:37Z')
        self.assertEqual(asked, [('GET', '/repos/o/r/actions/workflows/gi.yml')])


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
        for given, said in ((None, 'brak pola telemetry'), ({'since': None}, 'dziennik przebiegów jest pusty'), ({'since': 5}, 'niedostępna'),
                            ({**journal('S'), 'fresh': None}, 'niedostępna'), ({**journal('S'), 'recovery': {}}, 'niedostępna'),
                            ({**journal('S'), 'sources': {'x': {}}}, 'niedostępna')):
            state = watch.evaluate_continuity(continuity.FakeGitHub([cycle_run(0)]), START + SLOT, given)
            self.assertIsNone(state['engine'])
            self.assertIn(said, watch.continuity_text(state))
            self.assertIn('- 24 h: 1 z 1 z kodem 0', watch.continuity_text(state))
        state = watch.evaluate_continuity(continuity.FakeGitHub([]), START, None, 'OperationalError')
        self.assertIn('OperationalError', watch.continuity_text(state))

    def test_the_table_comes_from_the_line_of_the_last_saved_cycle(self):
        """Cała droga: wiersz cyklu w logu, odczyt magazynu, tabela. Odmowa zapisu mówi o bazie, której nie zapisano, więc nie wchodzi."""
        for size, shown in (('ok', True), ('refused', False)):
            line = continuity.log(size_state=size, telemetry=journal('S'), save_refused={'since': 'x', 'reason': 'y'})
            github = continuity.FakeGitHub([cycle_run(0)], {cycle_run(0)['id']: line})
            storage = watch.evaluate_storage(github, [cycle_run(0)], START + SLOT)
            state = watch.evaluate_continuity(github, START + SLOT, storage['telemetry'], storage['telemetry_error'])
            text = watch.continuity_text(state)
            self.assertEqual('| Niezawodność silnika: dane zapisane, awarie źródeł nazwane | 1 z 1 (100,0 %) |' in text, shown, text)
            self.assertEqual('pomiar dotyczy bazy, której nie zapisano' in text, not shown)

    def test_weak_sources_are_listed_and_the_rest_counted(self):
        good = {'tries': 10, 'ok': 10, 'partial': 0, 'external': 0, 'own': 0, 'covered': 100.0}
        bad = {'tries': 10, 'ok': 6, 'partial': 1, 'external': 2, 'own': 1, 'covered': 88.8}
        text = watch.engine_text(watch.evaluate_engine([cycle_run(0)], journal('S'), START + SLOT), {
            'sources': {'dobre': good, 'slabe': bad, 'niepytane': {**good, 'tries': 0, 'ok': 0, 'covered': None},
                        'uciete': {**good, 'ok': 9, 'partial': 1}}, 'fresh': [2, 3],
            'recovery': {'external': {'series': 2, 'back': 1, 'open': 1, 'median_min': 40, 'longest_min': 40}, 'own': telemetry.recovery([])}})
        self.assertIn('| slabe | 6 z 10 (60,0 %) | 1 | 2 | 1 | 88,8 % |', text)
        self.assertIn('| niepytane | 0 z 0 | 0 | 0 | 0 | brak |', text)
        self.assertIn('| uciete | 9 z 10 (90,0 %) | 1 | 0 | 0 | 100,0 % |', text)
        self.assertIn('Bez porażek i braków: 1 źródeł', text)
        self.assertIn('świeże dane ma teraz 2 z 3 (66,6 %)', text)
        self.assertIn('Awarie źródeł w 30 dniach: 2, zakończone udanym odczytem 1, trwa 1', text)


class Main(unittest.TestCase):
    """Cały przebieg `dispatcher-watch`, tak jak go uruchamia gi.yml."""
    Quiet, call = continuity.Main.Quiet, continuity.Main.call

    def test_a_source_outage_in_the_newest_cycle_is_not_a_break_of_the_engine(self):
        last, before, first = continuity.run(20, 'failure'), continuity.run(35), continuity.run(50)
        since = watch.parse_time(first['created_at'])
        given = {**journal('S'), 'since': first['created_at'], 'until': last['created_at'], 'cycles': '0S15S'}
        for size, open_breaks in (('ok', 0), ('refused', None)):
            line = continuity.log({'x': 'TIMEOUT'}, size_state=size, telemetry=given, save_refused={'since': 'x', 'reason': 'y'})
            out = self.call(self.Quiet([last, before, first], logs={last['id']: line}))[1]
            engine = json.loads(out.splitlines()[-1])['continuity']['engine']
            self.assertEqual(engine and engine['windows'][0]['outage_open'], open_breaks)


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

    def run_at(self, minutes, status='OK', source=NOAA, finished=True, lasts=1, rejected=0):
        self.n += 1
        started = START + timedelta(minutes=minutes)
        con = sqlite3.connect(self.path)
        with con:
            con.execute("INSERT INTO runs(run_id,source_id,trigger,correlation_id,started_at,finished_at,status,app_version,parser_version,rejected) "
                        "VALUES(?,?,'schedule','c',?,?,?,'t','t',?)",
                        (str(self.n), source, z(started), z(started + timedelta(minutes=lasts)) if finished else None, status, rejected))
        con.close()

    def measure(self, **kw):
        return telemetry.measure(self.path, kw.pop('now', self.NOW), **kw)

    def test_each_cycle_has_the_worst_answer_of_its_sources(self):
        for minutes, status, source in ((0, 'OK', NOAA), (16, 'OK_NO_CHANGE', NOAA), (16.3, 'PARTIAL', AGENDA), (31, 'FAILED_SOURCE_UNAVAILABLE', NOAA),
                                        (31.3, 'OK', AGENDA), (46, 'FAILED_RATE_LIMITED', NOAA), (61, 'FAILED_SOURCE_FORMAT', NOAA), (61.3, 'OK', AGENDA),
                                        (91, 'FAILED_INTERNAL', AGENDA), (106, 'OK', NOAA), (121, 'OK', AGENDA)):
            self.run_at(minutes, status, source, lasts=0.2)
        found = self.measure()
        self.assertEqual((found['since'], found['until']), (z(START), z(self.NOW)))
        self.assertEqual(found['cycles'], '0S16P15E15X15I30I15W15S')

    def test_two_cycles_one_right_after_the_other_stay_apart(self):
        self.run_at(0, lasts=1)
        self.run_at(1 + 21 / 60, 'PARTIAL')                                    # najkrótsza prawdziwa przerwa między cyklami: 8 XII 2026
        self.assertEqual(self.measure()['cycles'], '0S1P')

    def test_an_interrupted_run_does_not_swallow_the_following_cycles(self):
        self.run_at(0, 'INTERRUPTED', AGENDA, lasts=60)                        # koniec wpisał cykl z minuty 60
        for minutes in (15, 30, 45):
            self.run_at(minutes)
        self.run_at(60, 'OK', AGENDA)
        self.assertEqual(self.measure()['cycles'], '0I15W15W15W15S')

    def test_a_source_waiting_after_an_outage_is_not_hidden_by_the_others(self):
        """Źródło po awarii jest pytane rzadziej. Cykle między próbami odpowiadają, ale informacja nadal jest niepełna."""
        self.run_at(-40 * 24 * 60, 'FAILED_SOURCE_UNAVAILABLE', AGENDA)          # także porażka sprzed okna
        for minutes in (0, 15, 30):
            self.run_at(minutes)
        self.run_at(45, 'OK', AGENDA)
        self.run_at(60)
        self.assertTrue(self.measure()['cycles'].endswith('W15W15W15S15S'))

    def test_rejected_rows_are_partial_data(self):
        self.run_at(0, 'OK_NO_CHANGE', rejected=3)
        found = self.measure()
        self.assertEqual((found['cycles'], found['sources'][NOAA]['ok'], found['sources'][NOAA]['partial']), ('0P', 0, 1))

    def test_the_cycle_that_is_still_running_is_not_confirmed_yet(self):
        self.run_at(0)
        self.run_at(185)                                                       # bieżący cykl: zapis dopiero nastąpi
        found = self.measure()
        self.assertEqual((found['cycles'], found['sources'][NOAA]['tries'], found['fresh']), ('0S', 1, [1, 2]))

    def test_an_unfinished_run_confirms_nothing(self):
        self.run_at(0)
        self.run_at(16, 'RUNNING', finished=False)
        found = self.measure()
        self.assertEqual((found['cycles'], found['sources'][NOAA]['tries'], found['sources'][NOAA]['own']), ('0S16I', 2, 1))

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
        self.assertEqual((found['sources'][NOAA]['covered'], found['fresh']), (49.9, [0, 2]))      # 6 h z 12 h 1 min
        self.run_at(60, 'PARTIAL')
        self.assertEqual(self.measure(now=START + timedelta(hours=12, minutes=1))['sources'][NOAA]['covered'], 58.2)       # odczyt częściowy też

    def test_returns_after_outages_are_kept_apart_from_our_own_failures(self):
        for minutes, status in ((0, 'OK'), (15, 'FAILED_SOURCE_UNAVAILABLE'), (30, 'FAILED_RATE_LIMITED'), (45, 'OK'),
                                (60, 'FAILED_SOURCE_UNAVAILABLE'), (75, 'FAILED_SOURCE_FORMAT'), (90, 'PARTIAL'), (105, 'FAILED_SOURCE_UNAVAILABLE')):
            self.run_at(minutes, status)
        self.assertEqual(self.measure()['recovery'], {
            'external': {'series': 2, 'back': 1, 'open': 1, 'median_min': 31, 'longest_min': 31},
            'own': {'series': 1, 'back': 1, 'open': 0, 'median_min': 31, 'longest_min': 31}})

    def test_a_success_from_before_the_window_covers_its_beginning(self):
        """Granica świeżości bywa dłuższa niż okno (do 120 dni), a próby sprzed okna nie są jego próbami."""
        self.run_at(-20 * 24 * 60, source=AGENDA)
        self.run_at(-23 * 60, source=AGENDA)                                   # 26 h przed teraz; granica 48 h
        self.run_at(-90)
        found = self.measure(days=1)
        self.assertEqual((found['since'], found['cycles']), (z(self.NOW - timedelta(days=1)), '1165S'))
        self.run_at(-22 * 60, 'FAILED_SOURCE_UNAVAILABLE', AGENDA)             # późniejsza porażka nie zabiera dawnego odczytu
        self.assertEqual(self.measure(days=1)['sources'][AGENDA]['covered'], 100.0)
        self.assertEqual((found['sources'][AGENDA]['tries'], found['sources'][AGENDA]['covered'], found['fresh']), (0, 100.0, [2, 2]))

    def test_a_reader_removed_from_the_program_is_not_expected(self):
        self.run_at(0)
        kept = {name: adapter for name, adapter in build_adapters().items() if name != AGENDA}
        with mock.patch('gi_sources.registry.build_adapters', return_value=kept):
            found = self.measure()
        self.assertEqual((sorted(found['sources']), found['fresh']), ([NOAA], [1, 1]))

    def test_an_empty_journal_is_said_not_scored(self):
        found = self.measure()
        self.assertEqual((found['since'], found['cycles']), (None, ''))
        state = watch.evaluate_continuity(continuity.FakeGitHub([]), self.NOW, found)
        self.assertIsNone(state['engine'])

    def test_the_watch_reads_what_the_cycle_wrote(self):
        for minutes, status, source in ((0, 'OK', NOAA), (16, 'FAILED_SOURCE_UNAVAILABLE', AGENDA), (16.2, 'OK', NOAA), (46, 'OK', AGENDA)):
            self.run_at(minutes, status, source, lasts=0.1)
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
        self.assertEqual((code, sorted(line['telemetry'])[:2]), (0, ['cycles', 'fresh']))
        self.assert_measurement_not_later(line['telemetry']['until'], datetime.now(timezone.utc))

    def assert_measurement_not_later(self, until, now):
        # ISO bez ułamka sekundy sortuje się po tej samej sekundzie z ułamkiem ('Z' > '.').
        self.assertLessEqual(datetime.fromisoformat(until.replace('Z', '+00:00')), now)

    def test_measurement_at_the_start_of_the_same_second(self):
        now = START + timedelta(microseconds=1)
        self.assert_measurement_not_later(z(START), now)
        with self.assertRaises(AssertionError):
            self.assert_measurement_not_later(z(START + timedelta(seconds=1)), now)

    def test_the_measurement_ends_where_the_cycle_began(self):
        """Wpisy bieżącego cyklu nie są jeszcze zapisane, więc nie mogą potwierdzić, że zapis się udał."""
        begun = datetime.now(timezone.utc)
        with mock.patch.object(cycle, 'silent_sources', side_effect=lambda path: time.sleep(1.5) or {}), \
                mock.patch.object(cycle.telemetry, 'measure', return_value={}) as measure:
            self.line()
        self.assertLess(measure.call_args.args[1] - begun, timedelta(seconds=1.4))

    def test_a_broken_telemetry_does_not_change_the_result(self):
        with mock.patch.object(cycle.telemetry, 'measure', side_effect=sqlite3.OperationalError('x')):
            code, line = self.line()
        self.assertEqual((code, line['telemetry_error']), (0, 'OperationalError'))
        self.assertNotIn('telemetry', line)


if __name__ == '__main__':
    unittest.main()
