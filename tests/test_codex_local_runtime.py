"""IND-008: local, durable GI supervisor with genuine SQLite and no external traffic."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from gi_sources.registry import DB_NAME
from gi_sources.runner import Scheduler, RunResult, DEFERRED_STATUS
from gi_sources.store import SourceStore, utc_text
from runner.local_runtime import LocalRuntime, LocalRuntimeError, RuntimeBusy, LEDGER, slot_for, main
from test_claude_review_sources_20261218 import Clock, FakeSource, reply
from test_claude_backoff_host_20261219 import feed


@unittest.skipUnless(sys.platform in ("linux", "win32"), "the local runtime supports Linux and Windows")
class LocalRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="gi-local-runtime-test-")
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name) / "private"
        self.clock = Clock(datetime(2026, 12, 20, 10, 4, tzinfo=timezone.utc))
        self.sender = FakeSource(self.clock)
        adapter = feed("local-fixture", interval=900)
        self.adapters = {adapter.source_id: adapter}
        self.sender.on(r"/local-fixture$", reply({"items": [1]}))

    def factory(self, path, adapters, now):
        return Scheduler(path, adapters, sender=self.sender, now=now,
                         monotonic=self.clock.monotonic, sleeper=self.clock.sleep)

    def runtime(self, *, initialize=False, factory=None, nature="TEST_FIXTURE"):
        return LocalRuntime(self.directory, initialize=initialize, now=self.clock.now,
                            scheduler_factory=factory or self.factory, adapters=self.adapters, nature=nature)

    def records(self):
        with SourceStore(self.directory / DB_NAME, readonly=True) as store:
            return store.counts(), len(store.runs("local-fixture", limit=200))

    def test_explicit_initialization_and_status_read_only(self):
        with self.assertRaisesRegex(LocalRuntimeError, "NOT_INITIALIZED"):
            with self.runtime():
                pass
        self.assertFalse(self.directory.exists())
        with self.runtime(initialize=True):
            pass
        self.assertEqual(self.sender.calls, [])
        self.assertEqual(LocalRuntime.status(self.directory), [])
        with SourceStore(self.directory / DB_NAME, readonly=True) as store:
            self.assertEqual(store.db.execute("SELECT value FROM meta WHERE key='data_nature'").fetchone()[0], "TEST_FIXTURE")

    def test_real_sqlite_restart_and_same_slot_no_duplicate(self):
        with self.runtime(initialize=True) as r:
            first = r.run_slot()
        self.assertEqual(first["status"], "SUCCESS")
        with self.runtime() as r:
            self.assertEqual(r.run_slot()["status"], "NOT_DUE")
        self.assertEqual(len(self.sender.calls), 1)
        self.clock.advance(900)
        with self.runtime() as r:
            self.assertEqual(r.run_slot()["status"], "SUCCESS")
        self.assertEqual(len(self.sender.calls), 2)
        counts, runs = self.records()
        self.assertEqual(runs, 2)
        self.assertEqual(counts["records"], 1)
        self.assertEqual(len(LocalRuntime.status(self.directory)), 2)

    def test_four_missed_slots_are_not_replayed(self):
        with self.runtime(initialize=True) as r:
            r.run_slot()
        self.clock.advance(5 * 900)
        with self.runtime() as r:
            second = r.run_slot()
        self.assertEqual(second["missed_slots"], 4)
        self.assertEqual(len(self.sender.calls), 2)
        self.assertEqual(LocalRuntime.status(self.directory)[0]["missed_slots"], 4)

    def test_clock_rewind_does_not_repeat_slot(self):
        with self.runtime(initialize=True) as r:
            r.run_slot()
            self.clock.advance(900)
            r.run_slot()
            self.clock.advance(-1800)
            self.assertEqual(r.run_slot()["status"], "NOT_DUE")
        self.assertEqual(len(self.sender.calls), 2)

    def test_real_96_slot_day_and_reopen(self):
        with self.runtime(initialize=True) as r:
            for i in range(96):
                self.assertEqual(r.run_slot()["status"], "SUCCESS", i)
                self.clock.advance(900)
        with self.runtime() as r:
            self.assertEqual(r.run_slot()["status"], "SUCCESS")
        self.assertEqual(len(self.sender.calls), 97)
        counts, runs = self.records()
        self.assertEqual((counts["records"], runs), (1, 97))
        rows = LocalRuntime.status(self.directory, limit=100)
        self.assertEqual(len(rows), 97)
        self.assertTrue(all(x["missed_slots"] == 0 for x in rows))

    def test_late_slot_does_not_start_sources(self):
        self.clock.advance(850)
        with self.runtime(initialize=True) as r:
            result = r.run_slot()
        self.assertEqual((result["status"], result["error"]), ("PARTIAL", "SLOT_DEADLINE"))
        self.assertEqual(self.sender.calls, [])

    def test_existing_scheduler_lease_preserves_foreign_writer(self):
        with self.runtime(initialize=True) as r:
            with SourceStore(r.path) as store:
                self.assertTrue(store.acquire_lease("scheduler", "foreign", self.clock.now(), 1800))
            result = r.run_slot()
            self.assertEqual((result["status"], result["error"]), ("BLOCKED", "SCHEDULER_ALREADY_RUNNING"))
            with SourceStore(r.path, readonly=True) as store:
                self.assertEqual(store.lease("scheduler")["holder"], "foreign")
                self.assertEqual(store.source_states(), [])
        self.assertEqual(self.sender.calls, [])

    def test_failed_or_partial_or_idle_never_report_success(self):
        for result, expected in (([], "IDLE"), ([RunResult("x", DEFERRED_STATUS)], "PARTIAL"),
                                 ([RunResult("x", "PARTIAL")], "PARTIAL"),
                                 ([RunResult("x", "FAILED_SOURCE_UNAVAILABLE")], "FAILED")):
            def factory(path, adapters, now):
                scheduler = self.factory(path, adapters, now)
                scheduler.run_due = lambda *_a, **_kw: result
                return scheduler
            with self.runtime(initialize=True, factory=factory) as r:
                self.assertEqual(r.run_slot()["status"], expected)
            self.clock.advance(900)

    def test_source_disappears_no_silent_rebootstrap(self):
        with self.runtime(initialize=True) as r:
            r.run_slot()
        (self.directory / DB_NAME).unlink()
        with self.assertRaisesRegex(LocalRuntimeError, "SOURCE_DB_MISSING"):
            with self.runtime(initialize=True):
                pass
        self.assertFalse((self.directory / DB_NAME).exists())

    def test_status_refuses_lost_source_database(self):
        with self.runtime(initialize=True):
            pass
        (self.directory / DB_NAME).unlink()
        with self.assertRaisesRegex(LocalRuntimeError, "SOURCE_DB_MISSING"):
            LocalRuntime.status(self.directory)

    def test_shared_directory_is_not_accepted_for_private_runtime(self):
        self.directory.mkdir(mode=0o755)
        self.directory.chmod(0o755)
        if os.name == "nt":                 # there the access list decides, not the mode
            subprocess.run(["icacls", str(self.directory), "/grant", "*S-1-1-0:(OI)(CI)R"], check=True, capture_output=True)
        with self.assertRaisesRegex(LocalRuntimeError, "DIRECTORY_NOT_PRIVATE"):
            with self.runtime(initialize=True):
                pass
        self.assertFalse((self.directory / DB_NAME).exists())

    def test_failed_same_slot_once_exit_does_not_mask_failure(self):
        # Actual CLI, no provider traffic: preload the current slot as failed.
        from runner.local_runtime import now_utc
        moment = now_utc()
        with LocalRuntime(self.directory, initialize=True) as r:
            with r.journal:
                r.journal.execute("INSERT INTO slots VALUES(?,?,?,'FAILED',0,'{}','synthetic')",
                                  (slot_for(moment), utc_text(moment), utc_text(moment)))
        # Patch clock, not the CLI or SQLite; prevents boundary races.
        from unittest.mock import patch
        import contextlib, io
        original = LocalRuntime.__init__
        old_mask = os.umask(0o077)
        try:
            with patch("runner.local_runtime.LocalRuntime.__init__",
                       new=lambda obj, directory, **kw: original(obj, directory, now=lambda: moment, **kw)):
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(main(["--data-dir", str(self.directory), "once"]), 1)
        finally:
            os.umask(old_mask)
        self.assertEqual(json.loads(out.getvalue())["last_status"], "FAILED")

    def test_refuse_fixture_as_real_and_preserve_data(self):
        with self.runtime(initialize=True):
            pass
        with self.assertRaisesRegex(LocalRuntimeError, "DATA_NATURE_MISMATCH"):
            with self.runtime(nature="REAL_PUBLIC_SOURCES"):
                pass
        self.assertEqual(self.sender.calls, [])

    def test_abrupt_process_death_releases_lock_but_marks_interrupted(self):
        # A separate real interpreter holds the OS lock and commits RUNNING.
        # Kill it before it can finish; verify the next process never claims
        # success for, or reruns, that interrupted slot.
        code = """
import sys,time
from runner.local_runtime import LocalRuntime,slot_for
from datetime import datetime
from gi_sources.store import utc_text
moment=datetime.fromisoformat(sys.argv[2])
with LocalRuntime(sys.argv[1],initialize=True,nature='TEST_FIXTURE',now=lambda:moment) as runtime:
    with runtime.journal:
        runtime.journal.execute("INSERT INTO slots VALUES(?,?,NULL,'RUNNING',0,'{}',NULL)",(slot_for(moment),utc_text(moment)))
    print('READY',flush=True)
    time.sleep(60)
"""
        child = subprocess.Popen([sys.executable, "-c", code, str(self.directory), self.clock.now().isoformat()],
                                 cwd=Path(__file__).resolve().parents[1], stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, text=True)
        try:
            self.assertEqual(child.stdout.readline().strip(), "READY")
            with self.assertRaises(RuntimeBusy):
                with self.runtime():
                    pass
        finally:
            child.kill()
            child.communicate(timeout=10)
        with self.runtime() as r:
            result = r.run_slot()
            self.assertEqual((result["status"], result["last_status"]), ("NOT_DUE", "INTERRUPTED"))
        self.assertEqual(self.sender.calls, [])
        self.assertEqual(LocalRuntime.status(self.directory)[0]["status"], "INTERRUPTED")
        self.clock.advance(900)
        with self.runtime() as r:
            self.assertEqual(r.run_slot()["status"], "SUCCESS")
        self.assertEqual(len(self.sender.calls), 1)

    def test_kill_during_real_source_transaction_recovers_after_lease_expiry(self):
        code = """
import sys,time
from datetime import datetime
from gi_sources.adapter import SourceAdapter,Limits,Rights,SchedulePolicy
from gi_sources.runner import Scheduler
from gi_sources.store import Record
from runner.local_runtime import LocalRuntime
moment=datetime.fromisoformat(sys.argv[2])
class Broken(SourceAdapter):
    source_id='local-fixture'
    title='fixture'
    allowed_hosts=('api.example-sejm.gov.pl',)
    limits=Limits(minimum_interval_seconds=0,max_requests_per_run=1,max_run_seconds=900)
    rights=Rights(ref='test',attribution='test',terms_url='https://example.gov.pl/',public_projection='ALLOW')
    schedule=SchedulePolicy(interval_seconds=900,freshness_seconds=86400)
    def run(self,ctx):
        with ctx.unit():
            ctx.put_record(Record(canonical_id='test:local-fixture:should-rollback',record_type='test_item',
                source_id=self.source_id,source_record_id='should-rollback',payload={'id':'should-rollback'},
                response_sha256='0'*64,title='test'))
            print('IN_TRANSACTION',flush=True)
            time.sleep(60)
with LocalRuntime(sys.argv[1],initialize=True,nature='TEST_FIXTURE',now=lambda:moment,
                  adapters={'local-fixture':Broken()}) as runtime:
    runtime.run_slot()
"""
        child = subprocess.Popen([sys.executable, "-c", code, str(self.directory), self.clock.now().isoformat()],
                                 cwd=Path(__file__).resolve().parents[1], stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, text=True)
        try:
            self.assertEqual(child.stdout.readline().strip(), "IN_TRANSACTION")
        finally:
            child.kill()
            child.communicate(timeout=10)
        with SourceStore(self.directory / DB_NAME, readonly=True) as store:
            self.assertIsNone(store.record("test:local-fixture:should-rollback"))
            self.assertEqual(store.runs("local-fixture")[0]["status"], "RUNNING")
        with self.runtime() as r:
            self.assertEqual(r.run_slot()["last_status"], "INTERRUPTED")
        self.clock.advance(900)
        with self.runtime() as r:
            self.assertEqual(r.run_slot()["status"], "BLOCKED")
        self.clock.advance(901)
        with self.runtime() as r:
            self.assertEqual(r.run_slot()["status"], "SUCCESS")
        with SourceStore(self.directory / DB_NAME, readonly=True) as store:
            self.assertIsNone(store.record("test:local-fixture:should-rollback"))
            self.assertEqual({row["status"] for row in store.runs("local-fixture")}, {"INTERRUPTED", "OK"})
            self.assertEqual(store.counts()["records"], 1)

    def test_utc_slots_across_dst(self):
        from zoneinfo import ZoneInfo
        zone = ZoneInfo("Europe/Warsaw")
        first = datetime(2026, 10, 25, 2, 4, tzinfo=zone, fold=0)
        second = datetime(2026, 10, 25, 2, 4, tzinfo=zone, fold=1)
        self.assertEqual(slot_for(second) - slot_for(first), 3600)
        with self.assertRaises(ValueError):
            slot_for(datetime(2026, 12, 20))

    def test_nonfinite_budget_does_not_create_directory(self):
        for value in (float("nan"), float("inf"), -1, 781):
            with self.assertRaises(ValueError):
                LocalRuntime(self.directory, initialize=True, budget=value)
        self.assertFalse(self.directory.exists())
