"""Offline SOURCE_SILENT regressions, with the real run journal and no external requests."""
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from gi_sources.registry import build_adapters
from gi_sources.runner import run_source
from gi_sources.store import Observation, Record, Series, SourceStore, utc_text
from runner.cycle import silent_sources

RM = 'gov-rm-legislative-agenda'
GUS = 'gus-bdl-statistics'


def empty(ctx):
    ctx.reject('row', 'INVALID')
    ctx.mark_partial('ALL_ROWS_REJECTED')


def missing(ctx):
    ctx.mark_partial('SERIES_WITHOUT_VALUES')


def value(ctx):
    with ctx.unit():
        ctx.put_series(Series('test', GUS, 'test', 'test', '%', 'A', 'PL', 'LEVEL', 'https://example.org'))
        ctx.put_observation(Observation('test', '2025', '2025-01-01', '2025-12-31', '1', 'a'*64))
    missing(ctx)


class SilentPartial(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'test.db'
        self.db = SourceStore(self.path)
        self.addCleanup(self.db.close)
        self.now = datetime(2026, 12, 1, tzinfo=timezone.utc)
        self.adapters = build_adapters()

    def attempt(self, key, action, status='PARTIAL'):
        adapter = self.adapters[key]
        with patch.object(adapter, 'run', side_effect=action):
            result = run_source(self.db, adapter, trigger='manual', now=lambda: self.now,
                                sender=lambda *a, **k: self.fail('unexpected request'))
        self.assertEqual(result.status, status)
        self.now += timedelta(minutes=5)
        return result.run_id

    def stale(self, key):
        self.now += timedelta(seconds=self.adapters[key].schedule.freshness_seconds + 1)

    def test_repeated_rejections_after_outage_then_full_recovery(self):
        good = utc_text(self.now)
        self.attempt(RM, lambda ctx: None, 'OK_NO_CHANGE')
        self.stale(RM)
        self.attempt(RM, RuntimeError('fixture'), 'FAILED_INTERNAL')
        for i in range(3):
            self.attempt(RM, empty)
            alarm = silent_sources(self.path, self.now)[RM]
            self.assertEqual((alarm['last_success_at'], alarm['failures'], alarm['code']),
                             (good, i+2, 'ALL_ROWS_REJECTED'))
        self.attempt(RM, lambda ctx: None, 'OK_NO_CHANGE')
        self.assertNotIn(RM, silent_sources(self.path, self.now))

    def test_never_read_and_first_attempt_grace(self):
        self.attempt(GUS, missing)
        self.assertNotIn(GUS, silent_sources(self.path, self.now))
        self.stale(GUS)
        self.attempt(GUS, missing)
        self.assertIsNone(silent_sources(self.path, self.now)[GUS]['last_success_at'])

    def test_unchanged_observation_really_read_after_empty_partials(self):
        first = utc_text(self.now)
        self.attempt(GUS, value)
        self.stale(GUS)
        for _ in range(3):
            self.attempt(GUS, missing)
        self.assertEqual(silent_sources(self.path, self.now)[GUS]['last_success_at'], first)
        self.attempt(GUS, value)
        self.assertNotIn(GUS, silent_sources(self.path, self.now))

    def test_old_journal_no_new_notes(self):
        first = utc_text(self.now)
        self.attempt(GUS, value)
        self.stale(GUS)
        self.attempt(GUS, empty)
        self.db.db.execute("UPDATE runs SET notes_json='{}'")
        self.db.db.commit()
        self.assertEqual(silent_sources(self.path, self.now)[GUS]['last_success_at'], first)

    def test_state_only_legacy_database(self):
        self.attempt(RM, lambda ctx: None, 'OK_NO_CHANGE')
        self.db.db.execute('DELETE FROM runs')
        self.db.db.commit()
        self.assertNotIn(RM, silent_sources(self.path, self.now))
        self.stale(RM)
        self.assertIn(RM, silent_sources(self.path, self.now))

    def test_partial_record_and_outage_again(self):
        def accepted(ctx):
            ctx.put_record(Record('rm:1', 'project', RM, '1', {'id': '1'}, 'b'*64))
            ctx.mark_partial('REQUEST_BUDGET')
        self.attempt(RM, accepted)
        self.stale(RM)
        self.attempt(RM, empty)
        self.assertIn(RM, silent_sources(self.path, self.now))
        good = utc_text(self.now)
        self.attempt(RM, accepted)
        self.assertNotIn(RM, silent_sources(self.path, self.now))
        self.stale(RM)
        self.attempt(RM, empty)
        self.attempt(RM, RuntimeError('fixture'), 'FAILED_INTERNAL')
        alarm = silent_sources(self.path, self.now)[RM]
        self.assertEqual((alarm['last_success_at'], alarm['failures']), (good, 2))

    def test_empty_partial_does_not_alarm_within_grace(self):
        self.attempt(RM, lambda ctx: None, 'OK_NO_CHANGE')
        self.attempt(RM, empty)
        self.assertNotIn(RM, silent_sources(self.path, self.now))
        self.stale(RM)
        self.assertIn(RM, silent_sources(self.path, self.now))
        self.db.db.execute('UPDATE source_state SET enabled=0')
        self.db.db.commit()
        self.assertNotIn(RM, silent_sources(self.path, self.now))
