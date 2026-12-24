"""V51 R7 (audytor): wyzwalacze APPEND_ONLY naprawdę zatrzymują zmianę historii. Mutacja R7 M2 (usunięcie
record_revisions_no_update ze schematu) przeżyła cały zestaw: porównanie schematu bierze wzorzec z tego samego SCHEMA,
więc nie widzi jego zubożenia. Ten test wiąże zachowanie, nie tekst schematu."""
import sqlite3
import tempfile
import unittest
from pathlib import Path

from gi_sources.store import SourceStore

GUARDS = [  # (tabela, wyzwalacz, operacja)
    ("fetch_receipts", "fetch_receipts_no_update", "UPDATE"),
    ("record_revisions", "record_revisions_no_update", "UPDATE"),
    ("record_revisions", "record_revisions_no_delete", "DELETE"),
    ("changes", "changes_no_update", "UPDATE"),
    ("event_log", "event_log_no_update", "UPDATE"),
]


class AppendOnlyGuards(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = SourceStore(Path(self.tmp.name) / "gi.sqlite3", data_nature="TEST_FIXTURE")
        self.db = self.store.db

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_every_history_table_has_its_guard(self):
        have = {(r[0], r[1]) for r in self.db.execute("SELECT tbl_name, name FROM sqlite_master WHERE type='trigger'")}
        for table, trigger, _ in GUARDS:
            with self.subTest(trigger=trigger):
                self.assertIn((table, trigger), have)

    def test_revision_history_cannot_be_changed_or_removed(self):
        self.db.execute("INSERT INTO record_revisions(canonical_id, revision, content_sha256, payload_json, response_sha256, "
                        "parser_version, recorded_at, run_id, changed_fields_json) "
                        "VALUES ('test:1', 1, ?, '{}', ?, 'p1', '2026-12-24T00:00:00Z', 'run-1', '[]')", ("0" * 64, "0" * 64))
        for sql in ("UPDATE record_revisions SET title='inna' WHERE canonical_id='test:1'",
                    "DELETE FROM record_revisions WHERE canonical_id='test:1'"):
            with self.subTest(sql=sql), self.assertRaisesRegex(sqlite3.IntegrityError, "APPEND_ONLY"):
                self.db.execute(sql)
        self.assertEqual(self.db.execute("SELECT COUNT(*), MAX(title) FROM record_revisions").fetchone()[:], (1, None))

    def test_a_detected_change_cannot_be_rewritten(self):
        self.db.execute("INSERT INTO changes(detected_at, run_id, source_id, kind, entity_kind, entity_id, detail_json) "
                        "VALUES ('2026-12-24T00:00:00Z', 'run-1', 'test', 'NEW', 'record', 'test:1', '{}')")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "APPEND_ONLY"):
            self.db.execute("UPDATE changes SET detected_at='2026-12-23T00:00:00Z'")


if __name__ == "__main__":
    unittest.main()
