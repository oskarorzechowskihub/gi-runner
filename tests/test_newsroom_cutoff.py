from contextlib import closing
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from gi_sources.newsroom import build_feed, classify
from gi_sources.store import Link, Observation, Record, Series, SourceStore, utc_text
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_claude_v51_newsroom_20261220 import source  # noqa: E402

START = '2026-12-01T19:45:00Z'
CUTOFF = '2026-12-02T19:45:00Z'
AT_CUTOFF = '2026-12-02T19:45:00Z'
AFTER = '2026-12-02T19:47:00Z'
NOW = datetime.fromisoformat('2026-12-02T19:54:00Z')
SOURCE = 'fixture-source'
# GI-I07: rekordy źródła bez adaptera nie dają treści sprawy (brak praw = nie pokazujemy) — fixture ma prawo ALLOW
ADAPTERS = {SOURCE: source(SOURCE)}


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
            # GI-057: dowód mówi też, czy pokwitowanie pobrania tego źródła zarejestrowało ten skrót (w fixture brak pokwitowań)
            self.assertEqual(event['evidence'], {'response_sha256': source.response_sha256, 'revision': 1, 'receipt': False})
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
            # GI-I05: odczyt niesie wersję z chwili cutoffu i to, czy pokwitowanie źródła zarejestrowało skrót (tu brak pokwitowań)
            self.assertEqual(entry['evidence'], {'response_sha256': october.response_sha256, 'revision': 1, 'receipt': False})
            self.assertEqual(entry['validation_status'], 'VALID')


    def test_closed_case_ignores_later_titles_and_links_during_48_and_72_hour_replay(self):
        self.maxDiff = None
        anchor_id = 'leg:process:201'
        print_id = 'leg:print:12'
        voting_id = 'leg:voting:50'
        later_act_id = 'leg:publication:77'
        anchor = Record(anchor_id, 'sejm_process', SOURCE, '201', {}, 'a' * 64, title='Known process title',
                        published_at='2026-12-02T10:00:00Z')
        earlier = Record(print_id, 'sejm_print', SOURCE, '12', {}, 'b' * 64, title='Known previous print',
                         published_at='2026-12-01T19:44:00Z')
        for edition, hours in ((date(2026, 12, 3), 48), (date(2026, 12, 4), 72)):
            cutoff = datetime.fromisoformat(START) + timedelta(hours=hours)
            after = utc_text(cutoff + timedelta(seconds=1))
            end = utc_text(cutoff)
            voting = Record(voting_id, 'sejm_voting', SOURCE, '50', {'yes': 3}, 'c' * 64, title='Vote at cutoff',
                            occurred_at=end)
            later_act = Record(later_act_id, 'legal_act', SOURCE, '77', {}, 'd' * 64, title='Publication after cutoff',
                               published_at=after)
            with self.subTest(edition=edition), TemporaryDirectory() as temp, closing(
                SourceStore(Path(temp) / 'gi.sqlite', data_nature='TEST_FIXTURE')
            ) as store:
                for record, when in (
                    (earlier, earlier.published_at), (anchor, anchor.published_at), (voting, end),
                    (replace(anchor, title='Process revised after cutoff'), after),
                    (replace(earlier, title='Print revised after cutoff'), after), (later_act, after),
                ):
                    store.put_record(record, run_id='fixture', now=when, parser_version='1', rights_ref='fixture')
                for to_id, relation, when in (
                    (print_id, 'INITIATED_BY_PRINT', end), (voting_id, 'DECIDED_IN_VOTING', end),
                    (later_act_id, 'PUBLISHED_AS', after),
                ):
                    store.put_link(Link(anchor_id, relation, to_id, {}), source_id=SOURCE, now=when)
                feed = build_feed(store, ADAPTERS, edition=edition, now=cutoff + timedelta(hours=12),
                                  since_at=datetime.fromisoformat(START))
                case = next(case for case in feed['cases'] if case['anchor'] == anchor_id)
                self.assertEqual(feed['window']['since'], START)
                self.assertEqual(feed['window']['effective_until'], end)
                self.assertEqual(
                    (case['title'], case['linked_records'], case['related_earlier'], sorted(case['items'])),
                    (
                        anchor.title,
                        [print_id],
                        [
                            {'id': print_id, 'relation': 'INITIATED_BY_PRINT', 'title': earlier.title,
                             'source_id': SOURCE, 'date': earlier.published_at},   # GI-I07: źródło wpisu historii
                        ],
                        [anchor_id, voting_id],
                    ),
                )
