"""Sprawa statystyczna w pakiecie redakcyjnym: każdy odnośnik raz.

Pakiet z 18 XII 2026 (generacja 1837): sprawa „gi-case:stat:eurostat-eu:hicp” łączy serie UE i PL z tego samego zbioru
Eurostatu, więc w draft.links i w GI_PAKIET.md ten sam odsyłacz był dwa razy (sprawy zdarzeń deduplikowały już linki).
"""
from contextlib import closing
from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from gi_sources.newsroom import build_feed
from gi_sources.store import Observation, Series, SourceStore

NOW = datetime.fromisoformat('2026-12-18T19:53:00+00:00')
SOURCE = 'fixture-source'
TABLE = 'https://ec.europa.eu/eurostat/databrowser/view/prc_hicp_minr/default/table'


class StatCaseLinkTests(unittest.TestCase):
    def feed(self, urls):
        start, at = '2026-12-16T10:00:00Z', '2026-12-18T10:00:00Z'
        with TemporaryDirectory() as temp, closing(SourceStore(Path(temp) / 'gi.sqlite', data_nature='TEST_FIXTURE')) as store:
            for geo, url in urls.items():
                series_id = 'eurostat-eu:hicp:' + geo
                store.put_series(Series(series_id, SOURCE, series_id, 'Inflacja HICP r/r — ' + geo, '% r/r', 'M', geo, 'RATE', url),
                                 now=start, parser_version='1', rights_ref='fixture')
                store.put_observation(Observation(series_id, '2026-10', '2026-10-01', '2026-10-31', '4.0', 'a' * 64),
                                      run_id='fixture', now=start)
                store.put_observation(Observation(series_id, '2026-11', '2026-11-01', '2026-11-30', '3.7', 'b' * 64),
                                      run_id='fixture', now=at)
                store.add_change(now=at, run_id='fixture', source_id=SOURCE, kind='OBSERVATION_NEW', entity_kind='series',
                                 entity_id=series_id, record_type=None, title=None, detail={'period_start': '2026-11-01'})
            feed = build_feed(store, {}, edition=date(2026, 12, 18), now=NOW)
        cases = [c for c in feed['cases'] if c['case_id'] == 'gi-case:stat:eurostat-eu:hicp']
        self.assertEqual(len(cases), 1, [c['case_id'] for c in feed['cases']])
        return cases[0]

    def test_shared_dataset_link_is_listed_once(self):
        case = self.feed({'EU': TABLE, 'PL': TABLE})
        self.assertEqual(case['items'], ['eurostat-eu:hicp:EU', 'eurostat-eu:hicp:PL'])
        self.assertEqual(len(case['draft']['facts']), 2)
        self.assertEqual(case['draft']['links'], [TABLE])

    def test_distinct_links_keep_member_order(self):
        case = self.feed({'EU': TABLE, 'PL': TABLE + '?geo=PL'})
        self.assertEqual(case['draft']['links'], [TABLE, TABLE + '?geo=PL'])


if __name__ == '__main__':
    unittest.main()
