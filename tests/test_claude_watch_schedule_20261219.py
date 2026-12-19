"""Harmonogram GitHuba w gi.yml jako zapas niezależny od zewnętrznego dyspozytora. Bez sieci.
python -m unittest tests.test_claude_watch_schedule_20261219 -v

Dane produkcyjne 12–19 XII 2026: GitHub odpala tu każdą linię harmonogramu najwyżej raz na kilka godzin,
z opóźnieniem 2–14 h. Linia co 15 min ('4,19,34,49 * * * *') dała 1–5 przebiegów na dobę (22 w 7,5 doby),
więc zadanie dispatcher-watch sprawdzało dyspozytora i dostawę z przerwami do 18 h. Każda z 5 linii dobowych
gi-drive-daily.yml odpaliła codziennie (60 przebiegów w 12 dób). Stąd osobne linie dobowe co 3 h.
"""
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FREQUENT = '4,19,34,49 * * * *'
KEEPALIVE = '17 3 * * 1'


def load():
    import yaml
    flow = yaml.safe_load((ROOT / '.github' / 'workflows' / 'gi.yml').read_text(encoding='utf-8'))
    triggers = flow.get('on') or flow.get(True)
    return flow, [entry['cron'] for entry in triggers['schedule']]


def daily(crons):
    """Linie 'M H * * *' z jedną minutą i jedną godziną: (minuta, godzina)."""
    lines = []
    for cron in crons:
        minute, hour, dom, month, dow = cron.split()
        if (dom, month, dow) == ('*', '*', '*') and minute.isdigit() and hour.isdigit():
            lines.append((int(minute), int(hour)))
    return lines


class IndependentSchedule(unittest.TestCase):
    def setUp(self):
        self.flow, self.crons = load()

    def test_existing_lines_are_kept(self):
        self.assertIn(FREQUENT, self.crons)
        self.assertIn(KEEPALIVE, self.crons)
        self.assertEqual(self.flow['jobs']['keepalive']['if'], f"github.event.schedule == '{KEEPALIVE}'")

    def test_at_least_eight_separate_daily_lines(self):
        lines = daily(self.crons)
        self.assertGreaterEqual(len(lines), 8, self.crons)
        self.assertEqual(len(set(self.crons)), len(self.crons))

    def test_daily_lines_cover_the_day_every_three_hours(self):
        minutes = sorted(hour * 60 + minute for minute, hour in daily(self.crons))
        gaps = [later - earlier for earlier, later in zip(minutes, minutes[1:])] + [24 * 60 - minutes[-1] + minutes[0]]
        self.assertLessEqual(max(gaps), 3 * 60, minutes)

    def test_daily_lines_avoid_full_quarters_and_other_minutes_of_this_file(self):
        for minute, hour in daily(self.crons):
            self.assertNotEqual(minute % 15, 0, (minute, hour))
            self.assertNotIn(minute, (4, 19, 34, 49, 17), (minute, hour))

    def test_watch_and_cycle_run_on_every_schedule_line(self):
        jobs = self.flow['jobs']
        # dispatcher-watch: każdy harmonogram na main, bez filtrowania po konkretnej linii
        self.assertEqual(jobs['dispatcher-watch']['if'], "github.event_name == 'schedule' && github.ref == 'refs/heads/main'")
        self.assertNotIn('event.schedule', jobs['cycle']['if'])
        self.assertEqual(jobs['cycle']['concurrency'], {'group': 'gi-cycle', 'cancel-in-progress': False})

    def test_delivery_still_accepts_only_cycles_from_main_with_success(self):
        import yaml
        delivery = yaml.safe_load((ROOT / '.github' / 'workflows' / 'gi-drive-daily.yml').read_text(encoding='utf-8'))
        gate = delivery['jobs']['drive']['if']
        for condition in ("github.event.workflow_run.conclusion == 'success'",
                          "github.event.workflow_run.head_branch == 'main'",
                          "github.event.workflow_run.event == 'schedule'"):
            self.assertIn(condition, gate)


if __name__ == '__main__':
    unittest.main()
