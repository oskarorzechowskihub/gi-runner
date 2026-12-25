"""IND-009. Tylko syntetyczna baza i lokalne SQLite."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest

from runner import local_copies as c
from runner.local_runtime import LocalRuntime


class Copies(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / "source"
        self.folder = self.root / "copies"
        self.folder.mkdir(mode=0o700)
        self.now = datetime(2026, 12, 20, 10, 4, tzinfo=timezone.utc)

    def runtime(self, path):
        return LocalRuntime(path, initialize=path == self.source, adapters={},
                            nature="TEST_FIXTURE", now=lambda: self.now)

    def slot(self):
        self.now += timedelta(minutes=15)
        with self.runtime(self.source) as run:
            self.assertEqual(run.run_slot()["status"], "IDLE")

    def save(self, hours=0, keep=8):
        return c.make(self.source, self.folder, hours=hours, keep=keep)

    def restart(self):
        target = self.root / "restored"
        result = c.restore(self.folder, target)
        self.assertEqual(LocalRuntime.status(target), LocalRuntime.status(self.source))
        with self.runtime(target) as run:
            self.assertEqual(run.run_slot()["status"], "NOT_DUE")
        return result


class Current(Copies):
    def test_corrupt_source_is_not_current(self):
        self.slot()
        first = self.folder / self.save()["name"]
        (first / c.DB_NAME).write_bytes(b"short")
        self.assertEqual(c.verdict(first), "DAMAGED")
        self.slot()
        result = self.save(hours=6)
        self.assertEqual(result["copy"], "SAVED", result)
        self.assertEqual(result["damaged"], [first.name])
        self.assertEqual(self.save(hours=6), {"copy": "CURRENT", "name": result["name"]})
        self.assertEqual(self.restart()["name"], result["name"])
