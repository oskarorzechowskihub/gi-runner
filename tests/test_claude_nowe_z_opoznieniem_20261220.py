"""N29 (20 XII 2026): a NEW record dated before the edition window but read only now appeared in no edition.

Measured on the 17 XII copy of the GI store: the Dz.U. acts of Friday 4 XII and 11 XII appeared in the ELI API on Monday
(15 + 15 acts, BACKFILL in the Monday editions, which listed 0 acts), the acts of Monday 7 XII on Wednesday (19), and an FCDO
update dated 14:39Z was read at 19:52Z, seven minutes after the 19:45Z cutoff: neither edition carried it. Each change belongs
to exactly one window by its detected_at, so such an item is new in the window that read it; only a first import of the
source's register (or anything older than 7 days, the horizon already used for EVENT_UPDATE) stays BACKFILL.
"""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from datetime import datetime

from gi_sources.newsroom import classify
from gi_sources.store import Record, SourceStore

NOW = datetime.fromisoformat('2026-12-07T19:54:00+00:00')


def run(store, run_id, source, started, finished, status='OK'):
    store.start_run(run_id=run_id, source_id=source, trigger='schedule', correlation_id=run_id, now=started,
                    app_version='test', parser_version='1')
    if finished:
        store.finish_run(run_id, now=finished, status=status, duration_ms=1000, counters={}, error_code=None,
                         error_detail=None, notes={})


def act(number, promulgated):
    return Record('eli:DU/2026/%d' % number, 'legal_act', 'sejm-eli-legal-acts', 'DU/2026/%d' % number, {'type': 'Rozporządzenie'},
                  'a' * 64, title='Rozporządzenie %d' % number, document_url='https://isap.sejm.gov.pl/isap.nsf/x',
                  published_at=promulgated, occurred_at='2026-11-30')


def put(store, record, when, run_id):
    store.put_record(record, run_id=run_id, now=when, parser_version='1', rights_ref='fixture')


def kinds(feed, entity):
    return sorted(name for name, items in feed.items() for item in items
                  if item.get('canonical_id', item.get('entity_id')) == entity)


class LateReadNewItemsTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.store = SourceStore(Path(self.temp.name) / 'gi.sqlite')

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def test_friday_acts_read_on_monday_are_events_of_the_monday_edition(self):
        run(self.store, 'eli-first', 'sejm-eli-legal-acts', '2026-11-25T10:00:00Z', '2026-11-25T10:05:00Z')
        run(self.store, 'eli-monday', 'sejm-eli-legal-acts', '2026-12-07T09:22:00Z', '2026-12-07T09:23:00Z')
        put(self.store, act(1613, '2026-12-04'), '2026-12-07T09:22:24Z', 'eli-monday')
        put(self.store, act(1149, '2026-08-31'), '2026-12-07T09:22:30Z', 'eli-monday')   # a months-old act, first seen now
        feed = classify(self.store, {}, since='2026-12-06T19:45:00Z', until='2026-12-07T19:45:00Z', now=NOW)
        self.assertEqual(kinds(feed, 'eli:DU/2026/1613'), ['EVENT'])
        self.assertEqual(kinds(feed, 'eli:DU/2026/1149'), ['BACKFILL'])
        # The Friday and the weekend editions did not carry it: it was read on Monday, after their cutoffs.
        for since, until in (('2026-12-03T19:45:00Z', '2026-12-04T19:45:00Z'), ('2026-12-05T19:45:00Z', '2026-12-06T19:45:00Z')):
            self.assertEqual(kinds(classify(self.store, {}, since=since, until=until, now=NOW), 'eli:DU/2026/1613'), ['AFTER_CUTOFF'])

    def test_item_dated_before_the_cutoff_and_read_after_it_is_in_the_next_edition(self):
        source = 'fcdo-advice-updates'
        run(self.store, 'fcdo-first', source, '2026-11-25T10:00:00Z', '2026-11-25T10:01:00Z')
        run(self.store, 'fcdo-late', source, '2026-11-30T19:52:00Z', '2026-11-30T19:53:00Z')
        item = Record('fcdo:travel-update:ET', 'fcdo_advice_update', source, 'ET', {'country': 'ET'}, 'b' * 64,
                      title='Aktualizacja komunikatu FCDO · Ethiopia', document_url='https://www.gov.uk/foreign-travel-advice/ethiopia',
                      occurred_at='2026-11-30T14:39:48Z', published_at='2026-11-30T14:39:48Z')
        put(self.store, item, '2026-11-30T19:52:30Z', 'fcdo-late')
        before = classify(self.store, {}, since='2026-11-29T19:45:00Z', until='2026-11-30T19:45:00Z', now=NOW)
        after = classify(self.store, {}, since='2026-11-30T19:45:00Z', until='2026-12-01T19:45:00Z', now=NOW)
        self.assertEqual(kinds(before, item.canonical_id), ['AFTER_CUTOFF'])     # read after the cutoff: next edition
        self.assertEqual(kinds(after, item.canonical_id), ['EVENT'])             # and there it is news, not BACKFILL

    def test_first_import_of_a_source_stays_backfill(self):
        source = 'worldbank-projects'
        run(self.store, 'wb-partial', source, '2026-12-07T08:00:00Z', '2026-12-07T08:10:00Z', status='PARTIAL')
        run(self.store, 'wb-first', source, '2026-12-07T09:00:00Z', None)
        item = Record('worldbank:project:P1', 'worldbank_project_approval', source, 'P1', {'country': 'Fiji'}, 'c' * 64,
                      title='Projekt', document_url='https://projects.worldbank.org/en/projects-operations/project-detail/P1',
                      occurred_at='2026-12-04')
        put(self.store, item, '2026-12-07T09:01:00Z', 'wb-first')
        self.store.finish_run('wb-first', now='2026-12-07T09:05:00Z', status='OK', duration_ms=1, counters={},
                              error_code=None, error_detail=None, notes={})
        feed = classify(self.store, {}, since='2026-12-06T19:45:00Z', until='2026-12-07T19:45:00Z', now=NOW)
        self.assertEqual(kinds(feed, item.canonical_id), ['BACKFILL'])
        # A later run of the same source: a 3-day-old approval read now is news.
        later = Record('worldbank:project:P2', 'worldbank_project_approval', source, 'P2', {'country': 'Fiji'}, 'd' * 64,
                       title='Projekt 2', document_url='https://projects.worldbank.org/en/projects-operations/project-detail/P2',
                       occurred_at='2026-12-04')
        run(self.store, 'wb-next', source, '2026-12-07T15:00:00Z', None)
        put(self.store, later, '2026-12-07T15:01:00Z', 'wb-next')
        feed = classify(self.store, {}, since='2026-12-06T19:45:00Z', until='2026-12-07T19:45:00Z', now=NOW)
        self.assertEqual(kinds(feed, later.canonical_id), ['EVENT'])

    def test_store_without_run_history_keeps_the_previous_rule(self):
        put(self.store, act(1700, '2026-12-04'), '2026-12-07T09:22:24Z', 'fixture')
        feed = classify(self.store, {}, since='2026-12-06T19:45:00Z', until='2026-12-07T19:45:00Z', now=NOW)
        self.assertEqual(kinds(feed, 'eli:DU/2026/1700'), ['BACKFILL'])


if __name__ == '__main__':
    unittest.main()
