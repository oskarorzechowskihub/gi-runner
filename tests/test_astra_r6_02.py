"""IND-009. Rotacja przed nieudaną próbą zapisu."""
from contextlib import closing
import errno
import json
import sqlite3
from unittest.mock import patch

from test_astra_r6_01 import Copies, c


def changed(copy, name, sql):
    with closing(sqlite3.connect(copy / name)) as db, db:
        db.execute(sql)
    path = copy / c.MANIFEST
    data = json.loads(path.read_bytes())
    data["sha256"][name] = c._digest(copy / name, written=True)
    path.write_text(json.dumps(data), encoding="utf-8")


class Rotation(Copies):
    def test_unsupported_pair_cannot_retire_last_usable_copy(self):
        self.slot()
        first = self.folder / self.save()["name"]
        for _ in range(2):
            self.slot()
            new = self.folder / self.save()["name"]
            changed(new, c.DB_NAME, "PRAGMA user_version=2")
            self.assertEqual(c.states(self.source, self.folder)[new.name], "SCHEMA_UNSUPPORTED")
        self.slot()
        with patch.object(c, "_workplace", side_effect=OSError(errno.ENOSPC, "full")):
            with self.assertRaises(OSError) as error:
                self.save(keep=2)
            self.assertEqual(error.exception.errno, errno.ENOSPC)
        self.assertTrue(first.exists(), "utracono ostatnią zgodną kopię")
        self.assertEqual(c.verdict(first), "OK")
        self.save(keep=2)
        self.assertTrue(first.exists())
        self.slot()
        saved = self.save(keep=2)
        self.assertEqual(len(c.copies(self.folder)), 2)
        self.assertEqual(self.restart()["name"], saved["name"])
