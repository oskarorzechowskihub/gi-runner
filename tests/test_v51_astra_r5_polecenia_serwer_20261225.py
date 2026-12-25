"""Astra R5, łatki 15, 16, 19 i 20: złe opcje nie zaczynają pracy, awaria daje jedną linię JSON, a serwer znosi rozłączenie i zatrzymanie."""
from __future__ import annotations

import contextlib
import errno
import io
import json
from pathlib import Path
import queue
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT)]

from gi_sources import __main__ as cli  # noqa: E402
from gi_sources.registry import DB_NAME  # noqa: E402
from gi_sources.server import Handler, HttpError, Worker  # noqa: E402
from gi_sources.store import SourceStore, StoreError  # noqa: E402


class Temporary(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.folder = self.root / "prywatne"


class Options(Temporary):
    """Łatka 15."""

    def test_wrong_options_create_nothing_and_start_nothing(self):
        for args in (["run"], ["run", "--source", "nieznane"], ["run", "--source", "x", "--due"], ["run", "--due", "--max", "-1"],
                     ["run", "--due", "--deadline-seconds", "nan"], ["run", "--due", "--deadline-seconds", "inf"],
                     ["run", "--due", "--deadline-seconds", "-1"], ["schedule", "--tick", "inf"], ["schedule", "--tick", "nan"]):
            with self.subTest(args=args), mock.patch.object(cli, "build_adapters", dict), \
                    mock.patch.object(cli.Scheduler, "acquire", return_value=False) as acquire, \
                    contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaises(SystemExit) as refused:
                    cli.main(["--data-dir", str(self.folder), *args])
                self.assertEqual(refused.exception.code, 2)
                acquire.assert_not_called()
                self.assertFalse(self.folder.exists())

    def test_the_call_of_the_production_cycle_is_unchanged(self):
        with mock.patch.object(cli, "build_adapters", dict), mock.patch.object(cli.Scheduler, "run_due", return_value=[]) as run_due, \
                contextlib.redirect_stdout(io.StringIO()) as said:
            for deadline, expected in (("930", 930.0), ("0", None)):
                self.assertEqual(cli.main(["--data-dir", str(self.folder), "run", "--due", "--deadline-seconds", deadline]), 0)
                self.assertEqual(run_due.call_args.kwargs, {"max_runs": 0, "deadline_seconds": expected})
        self.assertEqual(said.getvalue().split(), ["[]", "[]"])


class Failures(Temporary):
    """Łatka 16: na prawdziwym poleceniu w osobnym procesie."""

    def run_command(self, *args):
        return subprocess.run([sys.executable, "-B", "-m", "gi_sources", "--data-dir", str(self.folder), *args],
                              cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=60)

    def failed(self, result, **problem):
        self.assertEqual((result.returncode, result.stdout), (1, ""))
        self.assertEqual(json.loads(result.stderr), problem)

    def test_failures_and_the_next_correct_run(self):
        out, db = self.root / "dziennik.jsonl", self.folder / DB_NAME
        self.failed(self.run_command("audit-export", "--out", str(out)), error="STORE_MISSING")
        self.assertFalse(out.exists())
        self.folder.mkdir()
        db.write_bytes(b"uszkodzona baza " * 100)
        self.failed(self.run_command("status"), error="STORE_ERROR", sqlite="SQLITE_NOTADB")
        self.assertEqual(db.read_bytes(), b"uszkodzona baza " * 100)
        db.rename(self.folder / "uszkodzona")
        SourceStore(db, data_nature="TEST_FIXTURE").close()
        self.failed(self.run_command("audit-export", "--out", str(ROOT / "dziennik.jsonl")), error="EXPORT_INSIDE_CHECKOUT")
        self.failed(self.run_command("brief", "--since", "2999-01-01T00:00:00Z", "--out", str(self.root)), error="since must be earlier than now")
        result = self.run_command("audit-export", "--out", str(self.folder))
        self.assertEqual(json.loads(result.stderr)["error"], "PATH_ERROR")
        self.assertNotIn(self.folder.name, result.stderr)
        result = self.run_command("audit-export", "--out", str(out))
        self.assertEqual((result.returncode, result.stderr, json.loads(result.stdout)["events"]), (0, "", 0))
        self.assertEqual(list(self.folder.glob("*.tmp")), [])

    def test_every_failure_of_a_path_is_one_line_and_a_port_is_not_a_path(self):
        for number, name, code in ((errno.EACCES, "/prywatny/folder", "PATH_ERROR"), (errno.ENAMETOOLONG, "/prywatny/folder", "PATH_ERROR"),
                                   (errno.ENOSPC, "/prywatny/folder", "DISK_FULL"), (errno.ENOSPC, None, "DISK_FULL")):
            with self.subTest(number=number, name=name), contextlib.redirect_stderr(io.StringIO()) as said, \
                    mock.patch.object(cli, "main", side_effect=OSError(number, "x", name)):
                self.assertEqual(cli._command(), 1)
                self.assertEqual(json.loads(said.getvalue())["error"], code)
                self.assertNotIn("prywatny", said.getvalue())
        with mock.patch.object(cli, "main", side_effect=PermissionError(errno.EACCES, "bind")), self.assertRaises(PermissionError):
            cli._command()

    def test_a_folder_inside_the_program_is_named(self):
        self.folder = ROOT / "dane-w-programie"
        self.failed(self.run_command("status"), error="DATA_DIR_INSIDE_CHECKOUT")
        self.assertFalse(self.folder.exists())

    def test_a_fault_of_the_program_keeps_its_traceback(self):
        def wrong_query():
            with contextlib.closing(sqlite3.connect(":memory:")) as db:
                db.execute("SELECT nie_ma FROM nigdzie")

        def wrong_value():
            raise ValueError("cokolwiek innego")

        for broken, error in ((wrong_query, sqlite3.OperationalError), (wrong_value, ValueError)):
            with self.subTest(error=error.__name__), mock.patch.object(cli, "main", broken), self.assertRaises(error):
                cli._command()


class Disconnected(unittest.TestCase):
    """Łatka 19."""

    def test_the_reader_leaves_while_the_error_is_being_sent(self):
        for gone in (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            for failure in (HttpError(400, "INVALID_QUERY"), StoreError("STORE_MISSING"), ValueError()):
                with self.subTest(gone=gone.__name__, failure=failure), contextlib.redirect_stderr(io.StringIO()):
                    handler = object.__new__(Handler)
                    handler.respond = mock.Mock(side_effect=gone())
                    handler.dispatch(mock.Mock(side_effect=failure))
                    handler.respond.assert_called_once()
                    self.assertTrue(handler.close_connection)

    def test_the_reader_leaves_while_the_answer_is_being_sent(self):
        for gone in (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            with self.subTest(gone=gone.__name__), contextlib.redirect_stderr(io.StringIO()) as said:
                handler = object.__new__(Handler)
                handler.respond = mock.Mock()
                handler.dispatch(mock.Mock(side_effect=gone()))
                handler.respond.assert_not_called()
                self.assertEqual(said.getvalue(), "")


class DamagedStore(Temporary):
    def test_a_change_to_a_damaged_store_is_answered_as_an_unavailable_one(self):
        damaged, wrong = sqlite3.DatabaseError("x"), sqlite3.OperationalError("x")
        damaged.sqlite_errorcode, wrong.sqlite_errorcode = 11, 1
        for failure, status, code in ((damaged, 503, "STORE_ERROR"), (wrong, 500, "INTERNAL_ERROR")):
            with self.subTest(code=code), contextlib.redirect_stderr(io.StringIO()):
                handler = object.__new__(Handler)
                handler.respond = mock.Mock()
                handler.dispatch(mock.Mock(side_effect=failure))
                (said, body), _ = handler.respond.call_args
                self.assertEqual((said, body["error"]), (status, code))


class Stopping(Temporary):
    """Łatka 20."""

    def test_a_stop_during_the_wait_starts_no_further_work(self):
        path = self.root / DB_NAME
        SourceStore(path, data_nature="TEST_FIXTURE").close()
        for waiting in (queue.Empty, [("test", "c")]):
            with self.subTest(waiting=str(waiting)):
                worker = Worker(path, {}, auto=True)
                worker.scheduler.acquire = mock.Mock(return_value=False)
                worker.scheduler.run_one = mock.Mock()

                def stopped(**_):
                    worker.stop_event.set()
                    if waiting is queue.Empty:
                        raise queue.Empty
                    return waiting[0]

                worker.requests.get = stopped
                worker.run()
                worker.scheduler.acquire.assert_not_called()
                worker.scheduler.run_one.assert_not_called()
        with SourceStore(path, readonly=True) as reader:
            self.assertIsNone(reader.lease("scheduler"))

    def test_the_lease_is_given_back_at_once(self):
        path = self.root / DB_NAME
        SourceStore(path, data_nature="TEST_FIXTURE").close()

        def lease():
            with SourceStore(path, readonly=True) as reader:
                return reader.lease("scheduler")
        worker = Worker(path, {}, auto=True, tick_seconds=0.05)
        worker.start()
        try:
            for _ in range(200):
                if lease():
                    break
                time.sleep(0.05)
            self.assertIsNotNone(lease())
            worker.tick_seconds = 600                      # the next wait would last ten minutes
            time.sleep(0.2)
        finally:
            worker.stop()
        self.assertFalse(worker.is_alive())
        self.assertIsNone(lease())


if __name__ == "__main__":
    unittest.main()
