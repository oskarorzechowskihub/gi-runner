from contextlib import closing
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from gi_sources.newsroom import classify
from gi_sources.store import Observation, Record, Series, SourceStore

START = '2026-12-01T19:45:00Z'
CUTOFF = '2026-12-02T19:45:00Z'
AT_CUTOFF = '2026-12-02T19:45:00Z'
AFTER = '2026-12-02T19:47:00Z'
NOW = datetime.fromisoformat('2026-12-02T19:54:00Z')
SOURCE = 'fixture-source'


class NewsroomCutoffTests(unittest.TestCase):
    def test_record_version_and_source_link_as_known_at_cutoff(self):
        source = Record('event-1', 'press_release', SOURCE, '1', {'value': 12}, 'a' * 64,
                        title='Pierwszy komunikat', document_url='https://example.test/first', published_at=AT_CUTOFF)
        later = replace(source, payload={'value': 91}, response_sha256='b' * 64,
                        title='Sprostowanie', document_url='https://example.test/later')
        with TemporaryDirectory() as temp, closing(SourceStore(Path(temp) / 'gi.sqlite')) as store:
            for record, when in ((source, AT_CUTOFF), (later, AFTER)):
                store.put_record(record, run_id='fixture', now=when, parser_version='1', rights_ref='fixture')
            feed = classify(store, {}, since=START, until=CUTOFF, now=NOW)
            self.assertEqual(len(feed['EVENT']), 1)
            event = feed['EVENT'][0]
            self.assertEqual(event['title'], source.title)
            self.assertEqual(event['official_url'], source.document_url)
            self.assertEqual(event['payload'], source.payload)
            self.assertEqual(event['evidence'], {'response_sha256': source.response_sha256, 'revision': 1})
            self.assertEqual(len(feed['AFTER_CUTOFF']), 1)

    def test_new_period_and_revised_value_after_cutoff_are_excluded(self):
        series = Series('test.series', SOURCE, 'test', 'Fixture', '%', 'M', 'PL', 'LEVEL', 'https://example.test/data')
        september = Observation(series.series_id, '2026-09', '2026-09-01', '2026-09-30', '12', 'a' * 64)
        october = Observation(series.series_id, '2026-10', '2026-10-01', '2026-10-31', '14', 'a' * 64)
        november = Observation(series.series_id, '2026-11', '2026-11-01', '2026-11-30', '73', 'b' * 64)
        with TemporaryDirectory() as temp, closing(SourceStore(Path(temp) / 'gi.sqlite')) as store:
            store.put_series(series, now=START, parser_version='1', rights_ref='fixture')
            for item, when in ((september, START), (october, AT_CUTOFF), (november, AFTER),
                               (replace(october, value_text='99', response_sha256='b' * 64), AFTER)):
                store.put_observation(item, run_id='fixture', now=when)
            store.add_change(now=AT_CUTOFF, run_id='fixture', source_id=SOURCE, kind='OBSERVATION_NEW',
                             entity_kind='series', entity_id=series.series_id, record_type=None, title=None,
                             detail={'period_start': october.period_start})
            feed = classify(store, {}, since=START, until=CUTOFF, now=NOW)
            self.assertEqual(len(feed['STAT_RELEASE']), 1)
            entry = feed['STAT_RELEASE'][0]
            self.assertEqual((entry['period'], entry['value']), ('2026-10', '14'))
            self.assertEqual((entry['previous_period'], entry['previous_value']), ('2026-09', '12'))
            self.assertEqual(entry['evidence'], {'response_sha256': october.response_sha256})
