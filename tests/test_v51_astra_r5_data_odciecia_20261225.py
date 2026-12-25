"""Astra R5, łatka 14: `--since`, które nie jest chwilą UTC, kończy się odmową, zanim cokolwiek zostanie otwarte albo zapisane.
Porównywane jako tekst dawało pusty eksport z kodem 0 na miejscu poprzedniego, dobrego."""
from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path[:0] = [str(Path(__file__).resolve().parents[1])]

from gi_sources.__main__ import main  # noqa: E402
from gi_sources.registry import DB_NAME  # noqa: E402
from gi_sources.store import SourceStore  # noqa: E402

BAD = ("", "wczoraj", "2026-12-01", "2026-12-01T00:00:00", "2026-12-01T00:00:00+00:00", "2026-12-01 00:00:00Z", "2026-02-30T00:00:00Z",
       "2026-2-01T00:00:00Z", "2026-12-01T24:00:00Z", "2026-12-01T00:00:00z", " 2026-12-01T00:00:00Z", "2026-12-01T00:00:60Z")


class Cutoff(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        with SourceStore(self.root / DB_NAME, data_nature="TEST_FIXTURE") as store:
            store.ensure_source("fixture", 900)

    def run_main(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = main(["--data-dir", str(self.root), *args])
            except SystemExit as refused:
                code = refused.code
        return code, out.getvalue(), err.getvalue()

    def test_a_cutoff_that_is_not_a_moment_leaves_the_previous_export(self):
        target, directory = self.root / "dziennik.jsonl", self.root / "pakiety"
        for since in BAD:
            target.write_bytes(b"poprzedni")
            for args in (("audit-export", "--out", str(target)), ("brief", "--out", str(directory))):
                with self.subTest(since=since, command=args[0]):
                    code, out, err = self.run_main(*args, "--since=" + since)
                    self.assertEqual((code, out), (2, ""))
                    self.assertIn("--since", err)
                    self.assertEqual(target.read_bytes(), b"poprzedni")
                    self.assertFalse(directory.exists())

    def test_a_refused_cutoff_does_not_even_need_the_database(self):
        (self.root / DB_NAME).unlink()
        self.assertEqual(self.run_main("audit-export", "--out", str(self.root / "x"), "--since", "wczoraj")[0], 2)
        self.assertEqual(list(self.root.glob(DB_NAME + "*")), [])

    def test_a_moment_and_no_cutoff_still_work(self):
        for since in ([], ["--since", "2026-12-01T00:00:00Z"], ["--since", "2024-02-29T23:59:59Z"], ["--since", "2099-01-01T00:00:00Z"]):
            with self.subTest(since=since):
                code, out, err = self.run_main("audit-export", "--out", str(self.root / "dziennik.jsonl"), *since)
                self.assertEqual((code, err), (0, ""))
                self.assertEqual(json.loads(out)["events"], 0)
        self.assertEqual(self.run_main("brief", "--out", str(self.root / "pakiety"), "--since", "2026-12-01T00:00:00Z")[0], 0)


if __name__ == "__main__":
    unittest.main()
