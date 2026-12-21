"""GI-I40: pokrycie liczy osobno serie w katalogu, serie z jakąkolwiek obserwacją (historia) i serie z aktualną liczbą.

Oczekiwanie (zapisane przed poprawką): jedna seria PL, rewizje „..” → 10 → „..”:
- seria w katalogu: 1 → 1 → 1; seria z obserwacjami: 1 → 1 → 1 (historia zostaje);
- seria z aktualną liczbą: 0 → 1 → 0; kraje z aktualną statystyką: 0 → 1 → 0;
- rzeczywiste zero jest wartością: „0” daje aktualną liczbę i pokrycie liczbowe.
Dane fikcyjne, stały zegar, bez sieci.
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from gi_sources.coverage import coverage_matrix
from gi_sources.store import Observation, Series, SourceStore

NOW = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)
SOURCE = 'fixture-stat'
SERIES_ID = 'fixture:stat:PL:X'


def adapters():
    schedule = SimpleNamespace(interval_seconds=86400, freshness_seconds=3 * 86400)
    rights = SimpleNamespace(public_projection='ALLOW')
    return {SOURCE: SimpleNamespace(title='Źródło testowe', domain='statistics', rights=rights, schedule=schedule)}


class CurrentValueCoverage(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.store = SourceStore(Path(self.temp.name) / 'gi.sqlite')
        self.store.put_series(Series(SERIES_ID, SOURCE, 'X/PL', 'Seria testowa', 'szt.', 'A', 'PL', 'LEVEL', 'https://example.test/x'),
                              now='2026-12-01T10:00:00Z', parser_version='1', rights_ref='fixture')

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def observe(self, value_text, when, series_id=SERIES_ID):
        self.store.put_observation(Observation(series_id, '2025', '2025-01-01', '2025-12-31', value_text, 'c' * 64),
                                   run_id='run-' + when, now=when)

    def snapshot(self):
        result = coverage_matrix(self.store, NOW, adapters())
        source = result['sources'][0]
        return (source['series'], source['series_with_observations'], source['series_with_current_value'],
                result['summary']['countries_with_statistics'], result['summary']['countries_with_current_statistics'],
                result['summary']['sources_with_current_values'])

    def test_revisions_missing_value_then_value_then_missing(self):
        seen = []
        for value_text, when in (('..', '2026-12-02T10:00:00Z'), ('10', '2026-12-03T10:00:00Z'), ('..', '2026-12-04T10:00:00Z')):
            self.observe(value_text, when)
            seen.append(self.snapshot())
        self.assertEqual(seen, [(1, 1, 0, 1, 0, 0), (1, 1, 1, 1, 1, 1), (1, 1, 0, 1, 0, 0)])
        result = coverage_matrix(self.store, NOW, adapters())
        self.assertEqual(result['gaps']['sources_without_current_values'], [SOURCE])

    def test_real_zero_is_a_current_value(self):
        self.observe('0', '2026-12-02T10:00:00Z')
        self.assertEqual(self.snapshot(), (1, 1, 1, 1, 1, 1))
        self.assertEqual(coverage_matrix(self.store, NOW, adapters())['gaps']['sources_without_current_values'], [])

    def test_catalog_series_without_observations_counted_apart(self):
        other = 'fixture:stat:DE:X'
        self.store.put_series(Series(other, SOURCE, 'X/DE', 'Seria DE', 'szt.', 'A', 'DE', 'LEVEL', 'https://example.test/x'),
                              now='2026-12-01T10:00:00Z', parser_version='1', rights_ref='fixture')
        self.observe('5', '2026-12-02T10:00:00Z')
        self.assertEqual(self.snapshot(), (2, 1, 1, 1, 1, 1))
        result = coverage_matrix(self.store, NOW, adapters())
        self.assertNotIn('DE', result['matrix'])                         # seria bez danych nie daje kraju z danymi


if __name__ == '__main__':
    unittest.main()
