"""N29 in the daily brief (gi/brief/<date>, gi-editorial-brief/1): an entry dated before the window but read in it.

The brief listed acts by their promulgation date (published_at >= the window's first day) and government projects by the
register's date (published_at >= since). On the 17 XII copy of the store 49 Dz.U. acts — those of Friday 4 XII and 11 XII
read on Monday, those of 7 XII read on Wednesday — and 8 KPRM entries read a few hours after their date were in no brief.
"""
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from gi_sources.briefing import build_brief
from gi_sources.newsroom import days_before
from gi_sources.store import Record, SourceStore

SINCE = '2026-12-06T19:45:00Z'          # Sunday 20:45 Warsaw: the Monday package
NOW = datetime.fromisoformat('2026-12-07T19:46:00+00:00')


def run(store, run_id, source, started, finished):
    store.start_run(run_id=run_id, source_id=source, trigger='schedule', correlation_id=run_id, now=started,
                    app_version='test', parser_version='1')
    if finished:
        store.finish_run(run_id, now=finished, status='OK', duration_ms=1, counters={}, error_code=None,
                         error_detail=None, notes={})


def act(number, promulgated):
    return Record('eli:DU/2026/%d' % number, 'legal_act', 'sejm-eli-legal-acts', 'DU/2026/%d' % number,
                  {'type': 'Rozporządzenie', 'display_address': 'Dz.U. 2026 poz. %d' % number}, 'a' * 64,
                  title='Rozporządzenie %d' % number, document_url='https://isap.sejm.gov.pl/isap.nsf/x',
                  published_at=promulgated, occurred_at='2026-11-30')


def project(key, dated):
    return Record('rm:agenda:' + key, 'government_project', 'gov-rm-legislative-agenda', key, {'planned_adoption': 'I kwartał 2027 r.'},
                  'b' * 64, title='Projekt ustawy ' + key, document_url='https://www.gov.pl/web/premier/projekt-' + key.lower(),
                  published_at=dated)


class LateReadBriefTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.store = SourceStore(Path(self.temp.name) / 'gi.sqlite')

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def put(self, record, when, run_id):
        self.store.put_record(record, run_id=run_id, now=when, parser_version='1', rights_ref='fixture')

    def brief(self):
        return build_brief(self.store, {}, since=SINCE, now=NOW)

    def test_friday_acts_read_on_monday_are_in_the_monday_brief(self):
        run(self.store, 'eli-first', 'sejm-eli-legal-acts', '2026-11-25T10:00:00Z', '2026-11-25T10:05:00Z')
        run(self.store, 'eli-monday', 'sejm-eli-legal-acts', '2026-12-07T09:22:00Z', '2026-12-07T09:23:00Z')
        self.put(act(1613, '2026-12-04'), '2026-12-07T09:22:24Z', 'eli-monday')
        self.put(act(1149, '2026-08-31'), '2026-12-07T09:22:30Z', 'eli-monday')     # months old: not new
        self.put(act(1620, '2026-12-07'), '2026-12-07T09:22:40Z', 'eli-monday')     # dated in the window, as before
        listed = [a['canonical_id'] for a in self.brief()['legislation']['acts_published']]
        self.assertEqual(sorted(listed), ['eli:DU/2026/1613', 'eli:DU/2026/1620'])

    def test_first_import_of_the_register_is_not_listed_as_new(self):
        run(self.store, 'eli-first', 'sejm-eli-legal-acts', '2026-12-07T09:00:00Z', None)
        self.put(act(1613, '2026-12-04'), '2026-12-07T09:01:00Z', 'eli-first')
        self.store.finish_run('eli-first', now='2026-12-07T09:05:00Z', status='OK', duration_ms=1, counters={},
                              error_code=None, error_detail=None, notes={})
        self.assertEqual(self.brief()['legislation']['acts_published'], [])

    def test_government_entry_dated_before_the_cutoff_and_read_after_it(self):
        source = 'gov-rm-legislative-agenda'
        run(self.store, 'rm-first', source, '2026-11-25T10:00:00Z', '2026-11-25T10:05:00Z')
        run(self.store, 'rm-late', source, '2026-12-06T19:52:00Z', '2026-12-06T19:53:00Z')
        self.put(project('UD516', '2026-12-06T15:05:00Z'), '2026-12-06T19:52:37Z', 'rm-late')   # 4 h before the cutoff
        self.put(project('UD100', '2026-10-01T10:00:00Z'), '2026-12-06T19:52:40Z', 'rm-late')   # an old entry
        listed = [g['canonical_id'] for g in self.brief()['government']]
        self.assertEqual(listed, ['rm:agenda:UD516'])

    def test_a_week_back_from_the_earliest_dates_stays_a_valid_stamp(self):
        # /editorial/brief accepts any four-digit year; seven days before 1000-01-05 or 0001-01-01 must not become
        # an unpadded or overflowing stamp that the brief then refuses with HTTP 400.
        self.assertEqual(days_before('2026-12-06T19:45:00Z', 7), '2026-11-29T19:45:00Z')
        for since in ('0001-01-01T00:00:00Z', '0999-12-30T00:00:00Z', '1000-01-05T00:00:00Z'):
            self.assertEqual(days_before(since, 7), since)
            with TemporaryDirectory() as tmp:
                store = SourceStore(Path(tmp) / 'gi.sqlite3')
                self.assertEqual(build_brief(store, {}, since=since, now=NOW)['contract'], 'gi-editorial-brief/1')


if __name__ == '__main__':
    unittest.main()
