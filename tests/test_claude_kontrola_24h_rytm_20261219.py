"""Kontrola 24 h (tools/Check-GiRunner24h.py) zgodna z rytmem źródła (gi-runner #56) — regresja integracji 19 XII 2026.

#56: po pełnym sukcesie w okresie ciszy (głosowania Sejmu poza dniami posiedzeń, procesy legislacyjne w dni wolne) runner
wyznacza następny przebieg po 3 h i zapisuje to w notatkach przebiegu (`quiet_interval_seconds`). Kontrola odbiorcza
`database_report` uznawała źródło za spóźnione, gdy przerwa między sukcesami przekraczała 2 × interval_seconds ze stanu
źródła (głosowania: 1 h, procesy: 2 h) — doba 19/20 XII dałaby fałszywe `late_gaps` i `all_active_sources_ok: false` przy
poprawnie działającym runnerze. Poprawka: przerwa po sukcesie dozwolona do 2 × odstęp, który ten sukces sam wyznaczył
(notatka rytmu albo interval_seconds); prawdziwa przerwa dłuższa niż 2 × 3 h nadal jest spóźnieniem.

Bez sieci: prawdziwy runner i adaptery Sejmu ze skryptowanym API, kontrolowany zegar.
"""
from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

from gi_sources.adapters.sejm import SejmLegislation, SejmProceedings, SejmVotings  # noqa: E402
from gi_sources.runner import Scheduler  # noqa: E402
from test_claude_review_sources_20261218 import StoreCase, reply  # noqa: E402
from test_claude_rytm_zrodla_20261219 import CALENDAR, SEJM, at  # noqa: E402


def load_tool():
    spec = importlib.util.spec_from_file_location('Check_GiRunner24h', ROOT / 'tools' / 'Check-GiRunner24h.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


TOOL = load_tool()
START, END = at("2026-12-19T05:00:00Z"), at("2026-12-20T05:00:00Z")   # sobota 06:00 – niedziela 06:00 w Warszawie


class DayAfterTheSitting(StoreCase):
    def setUp(self) -> None:
        super().setUp()
        self.clock.moment = START - timedelta(hours=1)
        self.adapters = {a.source_id: a for a in (SejmProceedings(), SejmVotings(), SejmLegislation())}
        self.scheduler = Scheduler(self.path, self.adapters, sender=self.source, now=self.clock.now,
                                   sleeper=self.clock.sleep, monotonic=self.clock.monotonic)
        self.scheduler.register(self.store)
        self.source.on(SEJM + r"/term$", reply([{"num": 10, "current": True, "from": "2023-11-13"}]))
        self.source.on(SEJM + r"/term10/proceedings$", reply(CALENDAR))
        self.source.on(SEJM + r"/term10/committees$", reply([]))
        self.source.on(SEJM + r"/term10/committees/sittings/[0-9-]+$", reply([]))
        self.source.on(SEJM + r"/term10/votings$", reply([{"proceeding": 72, "date": "2026-12-18", "votingsNum": 0}]))
        self.source.on(SEJM + r"/term10/votings/\d+$", reply([]))
        self.source.on(SEJM + r"/term10/processes\?", reply([]))
        self.source.on(SEJM + r"/term10/prints$", reply([]))

    def cycles(self, until) -> None:
        """Cykle co 15 min, jak w produkcji."""
        while self.clock.now() < until:
            self.scheduler.run_due(self.store)
            self.clock.advance(15 * 60)

    def report(self, drop_votings_between: tuple[str, str] | None = None) -> dict:
        with tempfile.TemporaryDirectory() as directory:
            copy = Path(directory, 'copy.sqlite3')
            target = sqlite3.connect(copy)
            self.store.db.commit()
            self.store.db.backup(target)
            if drop_votings_between:
                target.execute("DELETE FROM runs WHERE source_id='sejm-votings' AND finished_at>? AND finished_at<?",
                               drop_votings_between)
                target.commit()
            target.close()
            raw = copy.read_bytes()
        return {s['source_id']: s for s in TOOL.database_report(raw, START, END)['sources']}

    def test_a_correct_day_on_the_rhythm_is_not_reported_late(self) -> None:
        self.cycles(END)
        sources = self.report()
        for source_id in ("sejm-votings", "sejm-legislative-processes"):
            with self.subTest(source_id):
                # przed poprawką: przerwy 3 h > 2 × 30 min (głosowania) i > 2 × 1 h (procesy) → ok False
                self.assertEqual(sources[source_id]['late_gaps'], [])
                self.assertTrue(sources[source_id]['ok'])
                self.assertGreater(sources[source_id]['quiet_successes'], 0)
        self.assertTrue(sources["sejm-proceedings"]['ok'])

    def test_a_real_gap_on_the_rhythm_is_still_late(self) -> None:
        self.cycles(END)
        sources = self.report(drop_votings_between=("2026-12-19T09:00:00Z", "2026-12-19T17:00:00Z"))
        self.assertFalse(sources["sejm-votings"]['ok'])               # ok. 10 h bez sukcesu > 2 × 3 h
        self.assertEqual(len(sources["sejm-votings"]['late_gaps']), 1)
        self.assertTrue(sources["sejm-legislative-processes"]['ok'])


class ScheduledDelay(unittest.TestCase):
    def test_the_rhythm_note_widens_the_allowed_gap_only_upwards(self) -> None:
        self.assertEqual(TOOL.scheduled_delay(json.dumps({"quiet_interval_seconds": 10800}), 1800), 10800)
        for notes in (None, "", "nie json", "[]", json.dumps({"quiet_interval_seconds": True}),
                      json.dumps({"quiet_interval_seconds": "10800"}), json.dumps({"quiet_interval_seconds": 600})):
            with self.subTest(notes=notes):
                self.assertEqual(TOOL.scheduled_delay(notes, 1800), 1800)

    def test_gaps_without_the_rhythm_keep_the_old_rule(self) -> None:
        start, end = at("2026-12-19T00:00:00Z"), at("2026-12-19T03:00:00Z")
        points = [(at("2026-12-19T00:30:00Z"), 1800), (at("2026-12-19T01:31:00Z"), 1800), (at("2026-12-19T02:30:00Z"), 1800)]
        late = TOOL.late_gaps(points, None, start, end, 1800)
        self.assertEqual([gap['minutes'] for gap in late], [61.0])    # 00:30 → 01:31 > 60 min, jak dotąd
        # sukces przed oknem z rytmem 3 h: 4 h do końca okna mieszczą się w 2 × 3 h
        self.assertEqual(TOOL.late_gaps([], (at("2026-12-18T23:00:00Z"), 10800), start, end, 1800), [])


if __name__ == "__main__":
    unittest.main()
