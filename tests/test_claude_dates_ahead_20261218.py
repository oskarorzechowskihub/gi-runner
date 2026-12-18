"""„Terminy w najbliższych dniach” (dates_ahead) zawierają tylko posiedzenia po zamknięciu wydania, chronologicznie.

Pakiet z 17 XII 2026 (generacja 1739) miał 42 terminy, z czego 35 to posiedzenia już zakończone w oknie wydania
(np. 2026-12-16T18:00Z, status FINISHED) — klasyfikacja porównywała datę z początkiem okna zamiast z jego końcem.
"""
from contextlib import closing
from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from gi_sources.newsroom import build_feed, classify
from gi_sources.store import Record, SourceStore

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


if __name__ == '__main__':
    unittest.main()
