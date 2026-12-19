"""Pakiet redakcyjny GI: „Terminy w najbliższych dniach” tylko po zamknięciu wydania; czytelne zdania odczytów danych.

Pakiet z 17 XII 2026 (generacja 1739) miał 42 terminy, z czego 35 to posiedzenia już zakończone w oknie wydania
(np. 2026-12-16T18:00Z, status FINISHED) — klasyfikacja porównywała datę z początkiem okna zamiast z jego końcem. W aneksie danych 11 serii GLEIF z 11 krajów
miało tę samą nazwę bez kraju, a liczby szły w zapisie angielskim („33092294742603.44 USD”).
"""
from contextlib import closing
from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from gi_sources.newsroom import _pl_number, build_feed, classify
from gi_sources.store import Observation, Record, Series, SourceStore

SINCE = '2026-12-16T19:45:00Z'
UNTIL = '2026-12-17T19:45:00Z'
NOW = datetime.fromisoformat('2026-12-17T19:54:00+00:00')
SOURCE = 'fixture-source'
DETECTED = '2026-12-17T10:00:00Z'


def sitting(n, occurred_at, status, effective_from=None):
    return Record(f'sejm:committee-sitting:X:{n}', 'sejm_committee_sitting', SOURCE, str(n), {'committee_code': 'X'},
                  'a' * 64, title=f'Posiedzenie {n}', occurred_at=occurred_at, effective_from=effective_from, status=status)


class DatesAheadTests(unittest.TestCase):
    def feed(self, records):
        with TemporaryDirectory() as temp, closing(SourceStore(Path(temp) / 'gi.sqlite', data_nature='TEST_FIXTURE')) as store:
            for record in records:
                store.put_record(record, run_id='fixture', now=DETECTED, parser_version='1', rights_ref='fixture')
            return classify(store, {}, since=SINCE, until=UNTIL, now=NOW)

    def test_only_sittings_after_the_edition_cutoff_are_dates_ahead_in_time_order(self):
        found = self.feed([
            sitting(1, '2026-12-16T18:00:01Z', 'FINISHED'),            # przed oknem
            sitting(2, '2026-12-17T08:47:29Z', 'FINISHED'),            # w oknie, odbyte
            sitting(3, '2026-12-17T13:00:00Z', 'PLANNED'),             # „PLANNED”, ale godzina minęła przed cutoffem
            sitting(4, '2026-12-19T09:00:00Z', 'PLANNED'),
            sitting(5, '2026-12-18T10:00:00Z', 'PLANNED'),
            sitting(6, None, 'PLANNED', effective_from='2026-12-18'),  # sama data, następny dzień
            sitting(7, None, 'PLANNED', effective_from='2026-12-17'),  # sama data dnia wydania — już nie „najbliższe dni”
        ])
        self.assertEqual([a['canonical_id'].rsplit(':', 1)[1] for a in found['AHEAD']], ['6', '5', '4'])
        past = {b['canonical_id'].rsplit(':', 1)[1] for b in found['BACKFILL']}
        self.assertEqual(past, {'1', '2', '3', '7'})

    def test_feed_dates_ahead_follow_the_same_rule(self):
        with TemporaryDirectory() as temp, closing(SourceStore(Path(temp) / 'gi.sqlite', data_nature='TEST_FIXTURE')) as store:
            for record in (sitting(2, '2026-12-17T08:47:29Z', 'FINISHED'), sitting(4, '2026-12-19T09:00:00Z', 'PLANNED')):
                store.put_record(record, run_id='fixture', now=DETECTED, parser_version='1', rights_ref='fixture')
            feed = build_feed(store, {}, edition=date(2026, 12, 17), now=NOW)
        self.assertEqual([a['canonical_id'] for a in feed['dates_ahead']], ['sejm:committee-sitting:X:4'])
        self.assertTrue(all(a['occurred_at'] > feed['window']['until'] for a in feed['dates_ahead']))


class StatSentenceTests(unittest.TestCase):
    def test_polish_number_format_keeps_every_digit(self):
        self.assertEqual(_pl_number('33092294742603.44'), '33\u00a0092\u00a0294\u00a0742\u00a0603,44')
        self.assertEqual(_pl_number('2.65'), '2,65')
        self.assertEqual(_pl_number('1234'), '1234')
        self.assertEqual(_pl_number('-1234567.5'), '-1\u00a0234\u00a0567,5')
        for untouched in ('97', '1.2e3', 'n/a', ''):
            self.assertEqual(_pl_number(untouched), untouched)

    def test_same_named_series_get_their_country_and_values_are_written_in_polish(self):
        start, at = '2026-12-16T19:45:00Z', '2026-12-17T10:00:00Z'
        with TemporaryDirectory() as temp, closing(SourceStore(Path(temp) / 'gi.sqlite', data_nature='TEST_FIXTURE')) as store:
            specs = (('lei:BD', 'BD', 'Aktywne podmioty z ważnym LEI', 'identyfikatory', '96', '97'),
                     ('lei:GH', 'GH', 'Aktywne podmioty z ważnym LEI', 'identyfikatory', '66', '67'),
                     ('debt:US', 'US', 'Dług publiczny USA ogółem', 'USD', '40813138718473.76', '40888775757971.03'))
            for series_id, geo, name, unit, old, new in specs:
                store.put_series(Series(series_id, SOURCE, series_id, name, unit, 'D', geo, 'LEVEL', 'https://example.test/' + geo),
                                 now=start, parser_version='1', rights_ref='fixture')
                store.put_observation(Observation(series_id, '2026-12-15', '2026-12-15', '2026-12-15', old, 'a' * 64),
                                      run_id='fixture', now=start)
                store.put_observation(Observation(series_id, '2026-12-16', '2026-12-16', '2026-12-16', new, 'b' * 64),
                                      run_id='fixture', now=at)
                store.add_change(now=at, run_id='fixture', source_id=SOURCE, kind='OBSERVATION_NEW', entity_kind='series',
                                 entity_id=series_id, record_type=None, title=None, detail={'period_start': '2026-12-16'})
            feed = build_feed(store, {}, edition=date(2026, 12, 17), now=NOW)
        sentences = {s['series_id']: s['draft_sentence'] for s in feed['statistics']['releases']}
        # kraj po polsku (decyzja właściciela 19 XII 2026; wcześniej kod ISO „(BD)”)
        self.assertEqual(sentences['lei:BD'], 'Aktywne podmioty z ważnym LEI (Bangladesz): 97 identyfikatorów za 2026-12-16 (poprzednio 96 za 2026-12-15).')
        self.assertTrue(sentences['lei:GH'].startswith('Aktywne podmioty z ważnym LEI (Ghana): 67 '))
        self.assertEqual(sentences['debt:US'], 'Dług publiczny USA ogółem: 40\u00a0888\u00a0775\u00a0757\u00a0971,03 USD za 2026-12-16 '
                                               '(poprzednio 40\u00a0813\u00a0138\u00a0718\u00a0473,76 za 2026-12-15).')
        raw = {s['series_id']: s['value'] for s in feed['statistics']['releases']}
        self.assertEqual(raw['debt:US'], '40888775757971.03')   # dane w JSON bez zmian


if __name__ == '__main__':
    unittest.main()
