"""Rebuilding a closed edition must not borrow the source's later schedule."""
import json
from pathlib import Path
import tempfile
import unittest

from gi_sources.store import SourceStore


CUT = "2026-12-27T19:45:00Z"
UNTIL = "2026-12-27T20:20:00Z"
LATER = "2026-12-27T20:21:00Z"


class BackoffAtCutoff(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "sources.sqlite3"
        self.store = SourceStore(self.path)
        self.addCleanup(self.store.close)
        self.store.ensure_source("s", 3600)
        self.record("failure", "2026-12-27T19:20:00Z", UNTIL)

    def record(self, run, stamp, until=None):
        store = self.store
        store.start_run(run_id=run, source_id="s", trigger="test", correlation_id=run,
                        now=stamp, app_version="1", parser_version="1")
        status = "FAILED_SOURCE_UNAVAILABLE" if until else "OK"
        with store.unit():
            store.finish_run(run, now=stamp, status=status, duration_ms=1, counters={},
                             error_code=None, error_detail=None, notes={"keep": 42})
            store.update_state_after_run("s", status=status, now=stamp, success=not until,
                                         changed=False, next_due_at=until or stamp, backoff_until=until)

    def at_cutoff(self):
        with SourceStore(self.path, readonly=True) as reader:
            state, = reader.source_states_at(CUT)
            self.assertEqual(state, reader.source_state_at("s", CUT))
            return state

    def test_retry_after_recovery_preserves_the_original_gap(self):
        original = self.at_cutoff()
        self.assertEqual(original["backoff_until"], UNTIL)
        self.record("retry", LATER)
        self.assertIsNone(self.store.source_state_at("s", LATER)["backoff_until"])
        self.assertEqual(self.at_cutoff(), original)

    def test_second_failure_has_its_own_delay(self):
        new = "2026-12-27T22:21:00Z"
        self.record("retry", LATER, new)
        self.assertFalse(self.store.release_backoff("s", expected_backoff_until=UNTIL, now=LATER))
        self.assertEqual(self.store.source_state_at("s", LATER)["backoff_until"], new)
        self.assertEqual(self.at_cutoff()["backoff_until"], UNTIL)

    def test_release_before_at_and_after_cutoff(self):
        self.assertTrue(self.store.release_backoff("s", expected_backoff_until=UNTIL, now=CUT))
        self.assertFalse(self.store.release_backoff("s", expected_backoff_until=UNTIL, now=LATER))
        self.assertEqual(json.loads(self.store.runs("s")[0]["notes_json"])["keep"], 42)
        self.record("retry", LATER)
        for at, expected in (("19:44:59", UNTIL), ("19:45:00", None), ("19:45:01", None)):
            state = self.store.source_state_at("s", "2026-12-27T" + at + "Z")
            self.assertEqual(state["backoff_until"], expected, at)

    def test_release_after_cutoff_before_retry(self):
        self.assertTrue(self.store.release_backoff("s", expected_backoff_until=UNTIL, now="2026-12-27T19:46:00Z"))
        self.assertIsNone(self.store.source_state("s")["backoff_until"])
        self.assertEqual(self.at_cutoff()["backoff_until"], UNTIL)

    def test_legacy_run_uses_only_its_own_live_state(self):
        self.store.db.execute("UPDATE runs SET notes_json='{}'")
        self.assertEqual(self.at_cutoff()["backoff_until"], UNTIL)
        self.record("retry", LATER, "2026-12-27T22:21:00Z")
        self.assertIsNone(self.at_cutoff()["backoff_until"])

    def test_release_during_retry_belongs_to_the_finished_run(self):
        self.store.start_run(run_id="pending", source_id="s", trigger="test", correlation_id="pending",
                             now="2026-12-27T19:46:00Z", app_version="1", parser_version="1")
        self.assertTrue(self.store.release_backoff("s", expected_backoff_until=UNTIL, now="2026-12-27T19:47:00Z"))
        self.assertEqual(self.at_cutoff()["backoff_until"], UNTIL)
        self.assertIsNone(self.store.source_state_at("s", LATER)["backoff_until"])
        self.assertEqual(json.loads(self.store.runs("s")[0]["notes_json"]), {})

    def test_rolled_back_release_changes_neither_history_nor_schedule(self):
        with self.assertRaises(InterruptedError), self.store.unit():
            self.assertTrue(self.store.release_backoff("s", expected_backoff_until=UNTIL, now=CUT))
            raise InterruptedError
        self.assertEqual(self.store.source_state("s")["backoff_until"], UNTIL)
        self.assertEqual(self.at_cutoff()["backoff_until"], UNTIL)
