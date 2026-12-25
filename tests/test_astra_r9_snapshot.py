"""Zachowany wyjątek z eksportu nie może blokować checkpointu WAL."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from gi_sources import audit_export, __main__ as cli
from gi_sources.registry import DB_NAME
from gi_sources.store import SourceStore


class ExportSnapshot(unittest.TestCase):
    def test_interrupted_batch_releases_reader_even_with_traceback(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / DB_NAME
            target = Path(folder) / "out.jsonl"
            with SourceStore(path, data_nature="TEST_FIXTURE") as writer:
                db = writer.db
                db.execute("PRAGMA busy_timeout=100")
                db.execute("""WITH RECURSIVE seq(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM seq WHERE i<501)
                    INSERT INTO runs(run_id,source_id,trigger,correlation_id,started_at,finished_at,status,app_version,parser_version)
                    SELECT i,'test','manual','x','2026-12-25T00:00:00Z','2026-12-25T00:00:00Z','OK_NO_CHANGE','1','1' FROM seq""")
                def stop_writer(events, path):
                    next(events)
                    raise InterruptedError("stop")

                for point, failure in (("_events", InterruptedError("stop")), ("write_jsonl", stop_writer)):
                    with self.subTest(point=point), patch.object(audit_export, point, side_effect=failure):
                        try:
                            cli.main(["--data-dir", folder, "audit-export", "--out", str(target)])
                        except InterruptedError as error:
                            self.assertIsNotNone(error.__traceback__)
                            self.assertFalse(target.exists())
                            self.assertFalse(list(Path(folder).glob("*.tmp")))
                            writer.ensure_source(point, 900)
                            self.assertEqual(tuple(db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()), (0, 0, 0))
                        else:
                            self.fail("missing interruption")
