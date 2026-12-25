"""Dwa połączenia WAL, deterministyczny commit cyklu w trakcie eksportu."""
from unittest.mock import patch

from gi_sources import portal_export as pe
from gi_sources.store import Record, SourceStore
from test_claude_v51_newsroom_20261220 import Base, EDITION, GOOD, NOW


class CycleDuringExport(Base):
    def test_cycle_moves_status_and_content_together(self):
        reader = SourceStore(self.path, readonly=True)
        self.addCleanup(reader.close)
        original = reader.source_state
        before = original("src-a")["last_success_at"]
        after = "2026-12-17T19:40:00Z"

        def read_then_commit(sid):
            state = original(sid)
            if not self.store.record("src-a:1"):
                with self.store.unit():
                    self.put(Record("src-a:1", "press_release", sid, "1", {"institution": sid, "geo": "PL"},
                                    GOOD, title="[TEST] A", occurred_at="2026-12-17T09:00:00Z",
                                    document_url="https://src-a.gov.pl/1", status="komunikat"))
                    self.store.update_state_after_run(sid, status="OK", now=after, success=True, changed=True,
                                                      next_due_at="2026-12-17T19:55:00Z", backoff_until=None)
            return state

        def export():
            data = pe.build_export(reader, self.adapters, now=NOW, permitted=self.adapters, edition=EDITION)
            events = data["countries"].get("PL", {}).get("events", [])
            return data["sources"]["src-a"]["last_success_at"], [e["id"] for e in events]

        with patch.object(reader, "source_state", read_then_commit):
            self.assertEqual(export(), (before, []))
        self.assertFalse(reader.db.in_transaction)
        self.assertEqual(export(), (after, ["src-a:1"]))
        reader.db.execute("BEGIN")
        self.assertEqual(export(), (after, ["src-a:1"]))
        self.assertTrue(reader.db.in_transaction)

    def test_failed_export_releases_own_snapshot(self):
        with patch.object(pe, "build_feed", side_effect=OSError("interrupted")):
            with self.assertRaises(OSError):
                pe.build_export(self.store, self.adapters, now=NOW, permitted=self.adapters)
        self.assertFalse(self.store.db.in_transaction)
