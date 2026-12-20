"""A bulk revision of a statistical database must not push the day's record changes out of the daily brief.

The brief read the newest CHANGES_LIMIT change rows of the window, records and series together. World Bank WDI revises
observations in bulk (716, 849, 995 and 1628 OBSERVATION_REVISED rows in single runs between 25 XI and 17 XII 2026, the
last two 66 and 23 minutes before the 20:45 cutoff); it keeps 11 192 observations, so one broad revision fills the cap
alone and the government entries and corrections read earlier that day vanish from gi/brief/<date>.
"""
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

from gi_sources import briefing
from gi_sources.store import Observation, Record, Series, SourceStore

SINCE = '2026-12-16T19:45:00Z'
NOW = datetime.fromisoformat('2026-12-17T19:46:00+00:00')
SERIES = 'worldbank:wdi:POL:NY.GDP.MKTP.KD.ZG'


class BulkSeriesRevisionTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.store = SourceStore(Path(self.temp.name) / 'gi.sqlite')
        self.store.put_series(Series(SERIES, 'worldbank-wdi-core', 'NY.GDP.MKTP.KD.ZG/POL', 'PKB Polski, zmiana r/r', '%', 'A',
                                     'POL', 'YOY_CHANGE_PCT', 'https://data.worldbank.org/indicator/NY.GDP.MKTP.KD.ZG'),
                              now='2026-11-25T10:00:00Z', parser_version='1', rights_ref='fixture')
        for year in range(2010, 2020):
            self.observe(year, '1.0', '2026-11-25T10:00:00Z', 'wdi-first')

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def observe(self, year, value, when, run_id):
        self.store.put_observation(Observation(SERIES, str(year), '%d-01-01' % year, '%d-12-31' % year, value, 'c' * 64),
                                   run_id=run_id, now=when)

    def test_record_changes_survive_a_later_bulk_revision(self):
        project = Record('rm:agenda:UD520', 'government_project', 'gov-rm-legislative-agenda', 'UD520',
                         {'planned_adoption': 'I kwartał 2027 r.'}, 'b' * 64, title='Projekt ustawy UD520',
                         document_url='https://www.gov.pl/web/premier/projekt-ud520', published_at='2026-12-17T08:00:00Z')
        self.store.put_record(project, run_id='rm', now='2026-12-17T09:00:00Z', parser_version='1', rights_ref='fixture')
        for year in range(2010, 2020):                                  # 10 revisions at 19:22Z, after the entry
            self.observe(year, '2.0', '2026-12-17T19:22:%02dZ' % (year - 2010), 'wdi-bulk')
        with mock.patch.object(briefing, 'CHANGES_LIMIT', 5):
            brief = briefing.build_brief(self.store, {}, since=SINCE, now=NOW)
        self.assertEqual([entry['canonical_id'] for entry in brief['government']], ['rm:agenda:UD520'])
        # the series part was cut, and the package says so
        self.assertTrue(brief['truncated'])
        self.assertEqual(brief['counts']['changes_in_window_total'], 11)
        self.assertEqual(brief['counts']['changes_in_window'], 6)
        self.assertTrue(any(entry['what'].startswith('Pakiet niepełny') for entry in brief['needs_verification']))

    def test_no_cut_when_each_kind_fits(self):
        self.observe(2019, '3.0', '2026-12-17T19:22:00Z', 'wdi-one')
        with mock.patch.object(briefing, 'CHANGES_LIMIT', 5):
            brief = briefing.build_brief(self.store, {}, since=SINCE, now=NOW)
        self.assertFalse(brief['truncated'])
        self.assertIsNone(brief['oldest_change_read'])
        self.assertEqual(brief['counts']['changes_in_window_total'], 1)


if __name__ == '__main__':
    unittest.main()
