"""Jednostka po liczbie w zgodnej formie: „97 identyfikatorów”, nie „97 identyfikatory”.

Pakiet z 18 XII 2026 (generacja 1837) miał w aneksie danych 11 zdań GLEIF w rodzaju „Aktywne podmioty z ważnym LEI (BD):
97 identyfikatory za 2026-12-18”. Jednostka szeregu („identyfikatory”) szła do zdania bez względu na liczbę. Ten sam błąd
dotyczył WHO HALE („64.2 lata” zamiast „roku”) i briefu („**97** identyfikatory”). Zapisana jednostka szeregu się nie zmienia.
"""
from contextlib import closing
from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from gi_sources.briefing import build_brief, render_markdown
from gi_sources.comparison import unit_after
from gi_sources.newsroom import build_feed
from gi_sources.store import Observation, Series, SourceStore

SOURCE = 'fixture-source'


class UnitAfterTests(unittest.TestCase):
    def test_count_nouns_agree_with_the_number(self):
        cases = {'1': 'identyfikator', '2': 'identyfikatory', '4': 'identyfikatory', '5': 'identyfikatorów',
                 '12': 'identyfikatorów', '14': 'identyfikatorów', '22': 'identyfikatory', '97': 'identyfikatorów',
                 '0': 'identyfikatorów', '101': 'identyfikatorów', '112': 'identyfikatorów', '1234': 'identyfikatory'}
        for value, unit in cases.items():
            self.assertEqual(unit_after(value, 'identyfikatory'), unit, value)

    def test_fractions_take_the_genitive_singular(self):
        self.assertEqual(unit_after('64.2', 'lata'), 'roku')
        self.assertEqual(unit_after('70', 'lata'), 'lat')
        self.assertEqual(unit_after('2', 'lata'), 'lata')
        self.assertEqual(unit_after('1000002', 'osób'), 'osoby')
        self.assertEqual(unit_after('1000005', 'osób'), 'osób')

    def test_other_units_and_values_stay_as_they_are(self):
        for value, unit in (('97', '% PKB'), ('3.1', 'USD'), ('n/a', 'identyfikatory'), ('1.2e3', 'lata'), ('', 'osób')):
            self.assertEqual(unit_after(value, unit), unit)
        self.assertEqual(unit_after('5', None), '')


class RenderedUnitTests(unittest.TestCase):
    def store_with(self, store, series_id, unit, old, new, start, at, metadata=None):
        store.put_series(Series(series_id, SOURCE, series_id, 'Aktywne podmioty z ważnym LEI', unit, 'D', 'BD', 'LEVEL',
                                'https://example.test/' + series_id, metadata=metadata or {}),
                         now=start, parser_version='1', rights_ref='fixture')
        for period, value, sha, when in (('2026-12-17', old, 'a', start), ('2026-12-18', new, 'b', at)):
            store.put_observation(Observation(series_id, period, period, period, value, sha * 64), run_id='fixture', now=when)
        store.add_change(now=at, run_id='fixture', source_id=SOURCE, kind='OBSERVATION_NEW', entity_kind='series',
                         entity_id=series_id, record_type=None, title=None, detail={'period_start': '2026-12-18'})

    def test_package_sentence_and_brief_line(self):
        start, at = '2026-12-17T19:45:00Z', '2026-12-18T10:00:00Z'
        now = datetime.fromisoformat('2026-12-18T19:54:00+00:00')
        with TemporaryDirectory() as temp, closing(SourceStore(Path(temp) / 'gi.sqlite', data_nature='TEST_FIXTURE')) as store:
            self.store_with(store, 'lei:BD', 'identyfikatory', '96', '97', start, at, metadata={'dashboard': True})
            feed = build_feed(store, {}, edition=date(2026, 12, 18), now=now)
            brief_md = render_markdown(build_brief(store, {}, since=start, now=now))
        sentence = feed['statistics']['releases'][0]['draft_sentence']
        self.assertEqual(sentence, 'Aktywne podmioty z ważnym LEI: 97 identyfikatorów za 2026-12-18 (poprzednio 96 za 2026-12-17).')
        self.assertEqual(feed['statistics']['releases'][0]['unit'], 'identyfikatory')     # dane w JSON bez zmian
        self.assertIn('**97** identyfikatorów za 2026-12-18', brief_md)
        self.assertNotIn('identyfikatory za', brief_md)


if __name__ == '__main__':
    unittest.main()
