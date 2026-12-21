"""A file export represents the whole filtered journal, independent of API page sizes."""
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from gi_sources import __main__ as cli
from gi_sources import audit_export as audit
from gi_sources.registry import DB_NAME
from gi_sources.store import SourceStore


class JournalFile(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.out = self.root / "zdarzenia.jsonl"
        self.store = SourceStore(self.root / DB_NAME, data_nature="TEST_FIXTURE")
        self.addCleanup(self.store.close)
        self.store.ensure_source("sejm-votings", 900)
        self.add_run("earlier", "2026-12-19T19:00:00Z")
        self.add_run("final")
        self.add_run("active", finished=False)

    def add_run(self, name, at="2026-12-20T19:00:00Z", finished=True):
        self.store.start_run(run_id=name, source_id="sejm-votings", trigger="schedule",
                             correlation_id="c", now=at, app_version="t", parser_version="1")
        if finished:
            self.store.finish_run(name, now=at, status="OK", duration_ms=1, counters={"requests": 0},
                                  error_code=None, error_detail=None, notes={})

    def export(self, *args):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(cli.main(["--data-dir", str(self.root), "audit-export",
                                       "--out", str(self.out), *args]), 0)
        return json.loads(buf.getvalue()), [json.loads(row) for row in self.out.read_text(encoding="utf-8").splitlines()]

    def test_file_includes_the_last_finished_run_even_beyond_5000(self):
        db = self.store.db
        fields = [r[1] for r in db.execute("PRAGMA table_info(runs)") if r[1] != "run_id"]
        cols = ", ".join(fields)
        db.execute("BEGIN")
        db.executemany(f"INSERT INTO runs (run_id, {cols}) SELECT ?, {cols} FROM runs WHERE run_id='final'",
                       ((f"bulk-{n}",) for n in range(5000)))
        db.commit()
        info, rows = self.export("--since", "2026-12-20T00:00:00Z")
        self.assertEqual((info["events"], len(rows), len({r["log_id"] for r in rows})), (5001, 5001, 5001))
        self.assertEqual(rows[-1]["log_id"], audit.id32("gi-source-run", "bulk-4999"))
        self.assertEqual({r["schema"] for r in rows}, {"sd-audit/1"})
        v2, other = self.export("--schema", "sd-audit/2")
        self.assertEqual((v2["events"], len(other)), (5002, 5002))
        self.assertEqual([r["log_id"] for r in rows], [r["log_id"] for r in other[1:]])

    def test_error_writing_later_record_keeps_previous_file(self):
        self.out.write_bytes(b"previous\n")
        original = audit.canonical_json
        def fail(row):
            if isinstance(row, dict) and row.get("log_id") == audit.id32("gi-source-run", "final"):
                raise OSError("interrupted")
            return original(row)
        with patch.object(audit, "canonical_json", fail), self.assertRaises(OSError):
            self.export()
        self.assertEqual(self.out.read_bytes(), b"previous\n")
        self.assertEqual(list(self.root.glob("*.tmp")), [])

    def test_empty_interval_writes_empty_file(self):
        info, rows = self.export("--since", "2026-12-21T00:00:00Z")
        self.assertEqual((info["events"], rows), (0, []))
