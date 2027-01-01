"""V51-RUN-10: literówka w poleceniu odtworzenia kończy się jednym zdaniem i kodem 1, jak każdy inny błąd `runner.dbstore` (GI-026).

Przyczyna: cli() tłumaczył błędy magazynu i kopii, ale nie błąd pliku podanego w poleceniu (nieistniejąca kopia, nieistniejący
katalog eksportu) ani zły `--not-before`. Operator w trakcie odtwarzania dostawał ślad Pythona, a przy `--not-before` dopiero po
pobraniu i sprawdzeniu baz. Próg bez strefy (2026-12-05T19:45:00) kończył się podobnie, TypeError przy porównaniu z czasem danych.

Oczekiwanie (zapisane przed poprawką; magazyn-atrapa w katalogu, bez sieci): zdanie na stderr, kod 1, magazyn bajt w bajt bez zmian;
poprawne polecenia działają jak dotąd.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from test_claude_v51_dbstore_20261220 import gi_db  # noqa: E402


class CommandLine(unittest.TestCase):
    def setUp(self) -> None:
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        self.kv = self.dir / "kv"
        self.kv.mkdir()
        self.copy = self.dir / "kopia.sqlite3"
        self.copy.write_bytes(gi_db(self.dir / "gi.sqlite3"))
        self.assertEqual(self.run_cli("restore-file", self.copy, "--empty-store", "--apply").returncode, 0)

    def run_cli(self, *args: object) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, "-B", "-m", "runner.dbstore", *map(str, args)], cwd=ROOT, text=True, encoding="utf-8",
                              capture_output=True, timeout=120, env={**os.environ, "KV_MOCK_DIR": str(self.kv), "PYTHONIOENCODING": "utf-8"})

    def refused(self, said: str, *args: object) -> None:
        before = {path.name: path.read_bytes() for path in self.kv.iterdir()}
        done = self.run_cli(*args)
        self.assertEqual((done.returncode, done.stdout), (1, ""), done.stderr)
        self.assertNotIn("Traceback", done.stderr)
        self.assertEqual(len(done.stderr.strip().splitlines()), 1, done.stderr)
        self.assertIn(said, done.stderr)
        self.assertEqual({path.name: path.read_bytes() for path in self.kv.iterdir()}, before)

    def test_a_missing_copy_or_folder(self) -> None:
        self.refused("nie-ma.sqlite3", "restore-file", self.dir / "nie-ma.sqlite3")
        self.refused("kopia.xz", "export", "current", self.dir / "nie-ma-katalogu" / "kopia.xz")

    def test_a_continuity_floor_that_is_no_moment(self) -> None:
        for floor in ("wczoraj", "2026-13-05T19:45:00Z", "2026-12-05T19:45:00", "2026-12-05", "--allow-older"):
            with self.subTest(floor=floor):
                self.refused("2026-12-05T19:45:00Z", "restore-file", self.copy, "--not-before", floor)
        self.refused("2026-12-05T19:45:00Z", "restore-file", self.copy, "--not-before")

    def test_good_commands_work_as_before(self) -> None:
        for floor in ("2026-12-05T19:45:00Z", "2026-12-05T20:45:00+01:00"):
            done = self.run_cli("restore-file", self.copy, "--not-before", floor)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(json.loads(done.stdout)["continuity_floor"], floor)
        target = self.dir / "eksport.sqlite3"
        self.assertEqual(self.run_cli("export", "current", target).returncode, 0)
        self.assertEqual(target.read_bytes(), self.copy.read_bytes())


if __name__ == "__main__":
    unittest.main()
