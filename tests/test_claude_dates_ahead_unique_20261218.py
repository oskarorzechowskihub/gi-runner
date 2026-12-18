"""„Terminy w najbliższych dniach”: każdy termin raz.

Pakiet z 18 XII 2026 (generacja 1837) miał dwie identyczne pozycje „2027-01-13: 73. Posiedzenie Sejmu RP…”. Posiedzenie zmieniło się
w oknie jako NOWE i jako POPRAWIONE, a klasyfikacja pomija powtórki po (rodzaj zmiany, rekord). Obie zmiany dawały więc ten sam
stan rekordu na cutoff jako dwa terminy i zajmowały dwa z 60 miejsc listy.
"""
from contextlib import closing
from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from gi_sources.newsroom import build_feed, classify
from gi_sources.store import Record, SourceStore

SINCE = '2026-12-17T19:45:00Z'
UNTIL = '2026-12-18T19:45:00Z'
NOW = datetime.fromisoformat('2026-12-18T19:53:00+00:00')
SOURCE = 'fixture-source'


def sitting(n, title, occurred_at='2027-01-13', status='NUMBERED'):
    return Record(f'sejm:10:proceeding:{n}', 'sejm_sitting', SOURCE, str(n), {'number': n}, 'a' * 64,
                  title=title, occurred_at=occurred_at, status=status)


class UniqueDatesAheadTests(unittest.TestCase):
    def store_with_new_and_revised(self, store):
        store.put_record(sitting(73, '73. Posiedzenie Sejmu RP'), run_id='a', now='2026-12-18T08:00:00Z',
                         parser_version='1', rights_ref='fixture')
        outcome = store.put_record(sitting(73, '73. Posiedzenie Sejmu RP w dniach 13, 14 i 15 stycznia 2027 r.'), run_id='b',
                                   now='2026-12-18T12:00:00Z', parser_version='1', rights_ref='fixture')
        self.assertEqual(outcome, 'REVISED')
        store.put_record(sitting(74, '74. Posiedzenie Sejmu RP', occurred_at='2027-01-27'), run_id='a', now='2026-12-18T08:00:00Z',
                         parser_version='1', rights_ref='fixture')

    def test_record_new_and_revised_in_window_is_one_date_ahead(self):
        with TemporaryDirectory() as temp, closing(SourceStore(Path(temp) / 'gi.sqlite', data_nature='TEST_FIXTURE')) as store:
            self.store_with_new_and_revised(store)
            found = classify(store, {}, since=SINCE, until=UNTIL, now=NOW)
            feed = build_feed(store, {}, edition=date(2026, 12, 18), now=NOW)
        self.assertEqual([a['canonical_id'] for a in found['AHEAD']], ['sejm:10:proceeding:73', 'sejm:10:proceeding:74'])
        self.assertEqual([a['canonical_id'] for a in feed['dates_ahead']], ['sejm:10:proceeding:73', 'sejm:10:proceeding:74'])
        self.assertEqual(feed['dates_ahead'][0]['title'], '73. Posiedzenie Sejmu RP w dniach 13, 14 i 15 stycznia 2027 r.')


if __name__ == '__main__':
    unittest.main()
