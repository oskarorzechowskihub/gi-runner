"""IND-009: niezależna kopia lokalnej bazy GI. Przerwania na każdym kroku, uszkodzenia, pełny dysk, równoległy zapis i odtworzenie."""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import errno
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest import mock

from gi_sources.registry import DB_NAME
from gi_sources.runner import Scheduler
from gi_sources.store import SourceStore
from runner import local_copies, local_runtime
from runner.local_copies import CopyError, LEDGER, MANIFEST, check, copies, make, restore
from runner.local_runtime import LocalRuntime
from test_claude_backoff_host_20261219 import feed
from test_claude_review_sources_20261218 import Clock, FakeSource, reply

SLOT = 900


@unittest.skipUnless(sys.platform == "linux", "lokalny harmonogram działa na Linuksie")
class LocalCopies(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="gi-kopie-")
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.data, self.folder = self.base / "dane", self.base / "kopie"
        self.folder.mkdir()
        self.clock = Clock(datetime(2026, 12, 20, 10, 4, tzinfo=timezone.utc))
        self.sender = FakeSource(self.clock)
        self.sender.on(r"/kopie-fixture$", lambda *_: reply({"items": [self.clock.now().minute + 60 * self.clock.now().hour]}))
        adapter = feed("kopie-fixture", interval=SLOT)
        self.adapters = {adapter.source_id: adapter}
        with self.runtime(self.data, initialize=True) as runtime:
            runtime.run_slot()

    def runtime(self, directory, **options):
        return LocalRuntime(directory, now=self.clock.now, adapters=self.adapters, nature="TEST_FIXTURE", scheduler_factory=self.scheduler, **options)

    def scheduler(self, path, adapters, now):
        return Scheduler(path, adapters, sender=self.sender, now=now, monotonic=self.clock.monotonic, sleeper=self.clock.sleep)

    def slot(self, directory=None, count=1):
        for _ in range(count):
            self.clock.advance(SLOT)
            with self.runtime(directory or self.data) as runtime:
                result = runtime.run_slot()
        return result

    def make(self, hours=0, keep=8):
        return make(self.data, self.folder, hours=hours, keep=keep)

    def three_copies(self):
        for _ in range(3):
            self.slot()
            self.assertEqual(self.make()["copy"], "SAVED")

    def names(self):
        return [p.name for p in copies(self.folder)]

    def damage(self, copy, name=DB_NAME):
        data = bytearray((copy / name).read_bytes())
        data[len(data) // 2] ^= 1
        (copy / name).write_bytes(data)

    def cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = local_runtime.main([str(a) for a in argv])
        return code, [json.loads(line) for line in (out.getvalue() + err.getvalue()).splitlines()]

    def test_a_copy_is_complete_checked_and_not_repeated(self):
        saved = self.make(hours=6)
        self.assertEqual((saved["copy"], saved["name"], saved["revisions"], saved["same_disk"]), ("SAVED", "gi-20261220T1004Z", 1, True))
        copy = self.folder / saved["name"]
        self.assertEqual(sorted(p.name for p in copy.iterdir()), sorted([DB_NAME, LEDGER, MANIFEST]))
        self.assertEqual(self.make(hours=6), {"copy": "CURRENT", "name": saved["name"]})
        self.slot(count=23)
        self.assertEqual(self.make(hours=6)["copy"], "CURRENT")
        self.slot()                                                  # dokładnie sześć godzin
        self.assertEqual(self.make(hours=6)["name"], "gi-20261220T1604Z")
        self.assertEqual([oct(p.stat().st_mode & 0o077) for p in copies(self.folder)], ["0o0", "0o0"])

    def test_old_copies_go_only_after_the_two_newest_are_good(self):
        self.three_copies()
        self.slot()
        before = self.names()
        self.damage(self.folder / before[0])
        told = self.make(keep=2)
        self.assertEqual((told["copy"], told["damaged"], self.names()[1:]), ("SAVED", [before[0]], before))
        self.slot()
        self.assertNotIn("damaged", self.make(keep=2))
        self.assertEqual(len(self.names()), 2)
        for copy in copies(self.folder):
            check(copy)

    def test_keeping_fewer_copies_frees_space_before_the_next_one(self):
        self.three_copies()
        self.slot()
        with mock.patch.object(local_copies.tempfile, "mkdtemp", side_effect=OSError(errno.ENOSPC, "pełny dysk")), self.assertRaises(OSError):
            self.make(keep=2)
        self.assertEqual(len(self.names()), 2)

    def test_a_race_of_processes_runs_one_slot_and_saves_one_copy(self):
        self.clock.advance(SLOT)
        wait, start = os.pipe()
        children = []
        for _ in range(6):
            pid = os.fork()
            if not pid:
                try:
                    os.close(start)
                    os.read(wait, 1)                                 # koniec potoku = wszystkie naraz
                    with self.runtime(self.data) as runtime:
                        done = runtime.run_slot()["status"], self.make()["copy"]
                    os._exit({("SUCCESS", "SAVED"): 10, ("NOT_DUE", "CURRENT"): 11}.get(done, 1))
                except local_runtime.RuntimeBusy:
                    os._exit(12)
                finally:
                    os._exit(1)
            children.append(pid)
        os.close(wait)
        os.close(start)
        codes = [os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) for pid in children]
        self.assertEqual((codes.count(10), set(codes) <= {10, 11, 12}), (1, True), codes)
        with SourceStore(self.data / DB_NAME, readonly=True) as store:
            self.assertEqual(len(store.runs("kopie-fixture", limit=50)), 2)
        self.assertEqual([bool(check(copy)) for copy in copies(self.folder)], [True])

    def test_restore_continues_the_history_and_names_the_gap(self):
        self.three_copies()
        self.slot(count=3)                                           # praca po ostatniej kopii przepada razem z dyskiem
        shutil.rmtree(self.data)
        told = restore(self.folder, self.data)
        self.assertEqual((told["restore"], told["name"], told["damaged"], told["revisions"]), ("RESTORED", self.names()[0], [], 4))
        with SourceStore(self.data / DB_NAME, readonly=True) as store:
            self.assertEqual((store.counts()["record_revisions"], len(store.runs("kopie-fixture", limit=50))), (4, 4))
        after = self.slot()
        self.assertEqual((after["status"], after["missed_slots"], len(LocalRuntime.status(self.data))), ("SUCCESS", 3, 5))
        self.assertEqual(self.make()["copy"], "SAVED")               # ta sama baza dalej używa swojego folderu

    def test_restore_skips_damaged_copies_and_says_so(self):
        self.three_copies()
        newest, second, third = copies(self.folder)
        self.damage(newest)
        self.damage(second, LEDGER)
        told = restore(self.folder, self.base / "nowe")
        self.assertEqual((told["restore"], told["name"], told["damaged"]), ("RESTORED_FROM_OLDER_COPY", third.name, [newest.name, second.name]))
        (third / MANIFEST).write_text("{")
        with self.assertRaisesRegex(CopyError, "NONE_USABLE"):
            restore(self.folder, self.base / "nowe-2")
        self.assertFalse((self.base / "nowe-2").exists())
        code, said = self.cli("--data-dir", self.data, "--copies-to", self.folder, "status")
        self.assertEqual((code, said[0]["copies"]), (0, dict.fromkeys(self.names(), "DAMAGED")))

    def test_restore_never_replaces_existing_data(self):
        self.make()
        before = {p.name: p.read_bytes() for p in self.data.iterdir()}
        code, said = self.cli("--data-dir", self.data, "--copies-to", self.folder, "restore")
        self.assertEqual((code, said), (1, [{"status": "FAILED", "error": "LOCAL_RUNTIME_DIRECTORY_NOT_EMPTY"}]))
        self.assertEqual({p.name: p.read_bytes() for p in self.data.iterdir()}, before)

    def test_one_folder_belongs_to_one_store(self):
        self.make()
        self.clock.advance(SLOT)
        with self.runtime(self.base / "inne", initialize=True) as runtime:
            runtime.run_slot()
        with self.assertRaisesRegex(CopyError, "ANOTHER_STORE"):
            make(self.base / "inne", self.folder, hours=0, keep=2)
        self.assertEqual(len(self.names()), 1)

    def test_the_folder_is_never_created_nor_placed_inside_the_data(self):
        inside = self.data / "kopie"
        inside.mkdir()
        for folder, error in ((self.base / "odlaczony", "FOLDER_MISSING"), (inside, "INSIDE_DATA"), (self.data, "INSIDE_DATA")):
            with self.subTest(error=error), self.assertRaisesRegex(CopyError, error):
                make(self.data, folder, hours=0, keep=2)
        self.assertFalse((self.base / "odlaczony").exists())

    def killed_at_every_line(self, work, verify):
        """Proces znika bez sprzątania (jak przy SIGKILL albo zaniku zasilania) kolejno na każdej wykonanej linii modułu."""
        line = 0
        while True:
            line += 1
            verify.prepare()
            child = os.fork()
            if not child:
                seen = 0

                def tracer(frame, event, _arg):
                    nonlocal seen
                    if frame.f_code.co_filename != local_copies.__file__:
                        return None
                    seen += event == "line"
                    if seen == line:
                        os._exit(9)
                    return tracer
                try:
                    sys.settrace(tracer)
                    work()
                    os._exit(0)
                finally:
                    os._exit(1)
            code = os.waitstatus_to_exitcode(os.waitpid(child, 0)[1])
            verify.check(line)
            if code != 9:
                self.assertEqual(code, 0)
                return line

    def test_killed_at_any_moment_every_visible_copy_is_good(self):
        self.three_copies()
        self.slot()
        template, before, test = self.base / "wzor", self.names(), self
        shutil.copytree(self.folder, template)

        class Verify:
            @staticmethod
            def prepare():
                shutil.rmtree(test.folder)
                shutil.copytree(template, test.folder)

            @staticmethod
            def check(line):
                with test.subTest(line=line):
                    left = copies(test.folder)
                    for copy in left:
                        check(copy)
                    test.assertTrue({p.name for p in left} >= set(before[:2]) or len(left) >= 2)
        self.assertGreater(self.killed_at_every_line(lambda: self.make(keep=2), Verify), 60)
        shutil.rmtree(self.folder)
        shutil.copytree(template, self.folder)
        (self.folder / ".gi-przerwana.czesc").mkdir()                 # resztka po przerwaniu znika przy następnej kopii
        self.assertEqual(self.make(keep=2)["copy"], "SAVED")
        self.assertEqual((len(self.names()), [p.name for p in self.folder.glob(".*")]), (2, []))

    def test_killed_at_any_moment_restore_leaves_all_or_nothing(self):
        self.three_copies()
        target, folder = self.base / "nowe", self.folder

        class Verify:
            @staticmethod
            def prepare():
                shutil.rmtree(target, ignore_errors=True)

            @staticmethod
            def check(line):
                if target.exists():
                    self.assertEqual([local_copies._digest(target / n) for n in (DB_NAME, LEDGER)],
                                     [local_copies._digest(copies(folder)[0] / n) for n in (DB_NAME, LEDGER)], line)
        self.assertGreater(self.killed_at_every_line(lambda: restore(folder, target), Verify), 30)

    def test_full_disk_at_any_write_keeps_earlier_copies_and_never_says_saved(self):
        self.three_copies()
        self.slot()
        before, real, full = self.names(), os.fsync, OSError(errno.ENOSPC, "No space left on device")
        for failing in range(1, 6):
            calls = iter(range(1, 100))
            with self.subTest(failing=failing), mock.patch.object(local_copies.os, "fsync", lambda fd: real(fd) if next(calls) != failing else (_ for _ in ()).throw(full)):
                with redirect_stdout(io.StringIO()) as out:
                    code = local_runtime.copy(mock.Mock(data_dir=self.data, copies_to=self.folder, copy_hours=0, copies_keep=8))
            self.assertEqual((code, json.loads(out.getvalue())), (1, {"copy": "FAILED", "error": "No space left on device"}))
            self.assertEqual([p.name for p in self.folder.glob(".*")], [])
            # Piąty zapis utrwala tylko nazwę gotowej kopii, więc zostaje ona dobra, choć wynik to FAILED.
            self.assertEqual(self.names()[-3:] if failing == 5 else self.names(), before)
            for copy in copies(self.folder):
                check(copy)
        self.slot()
        self.assertEqual(self.make(keep=2)["copy"], "SAVED")

    def test_a_copy_taken_during_foreign_writes_is_one_committed_state(self):
        stop, wrote = threading.Event(), threading.Event()

        def writer():
            db = sqlite3.connect(self.data / DB_NAME, timeout=30, isolation_level=None)
            n = 0
            while not stop.is_set():
                n += 1
                db.execute("BEGIN IMMEDIATE")
                db.execute("INSERT OR REPLACE INTO meta VALUES('para_a', ?)", (str(n),))
                db.execute("INSERT OR REPLACE INTO meta VALUES('para_b', ?)", (str(n),))
                db.execute("COMMIT")
                wrote.set()
            db.close()
        thread = threading.Thread(target=writer)
        thread.start()
        try:
            self.assertTrue(wrote.wait(10))
            for step in range(8):
                with sqlite3.connect(self.data / LEDGER) as ledger:
                    ledger.execute("INSERT INTO slots SELECT max(slot)+900, started_at, finished_at, status, 0, counts, NULL FROM slots")
                ledger.close()
                self.assertEqual(self.make()["copy"], "SAVED")
        finally:
            stop.set()
            thread.join()
        for copy in copies(self.folder):
            with local_copies._open(copy / DB_NAME) as db:
                pair = [db.execute("SELECT value FROM meta WHERE key=?", (k,)).fetchone()[0] for k in ("para_a", "para_b")]
            self.assertEqual(*pair)

    def test_the_command_line_copies_after_a_slot_and_harvesting_goes_on_when_it_fails(self):
        self.clock.advance(SLOT)
        arguments = ("--data-dir", self.data, "--copies-to", self.folder)
        with mock.patch.object(local_runtime, "LocalRuntime", lambda directory, **_: self.runtime(directory)):
            code, said = self.cli(*arguments, "once")
            self.assertEqual((code, said[0]["status"], said[1]["copy"]), (0, "SUCCESS", "SAVED"))
            self.clock.advance(SLOT)
            self.folder.rename(self.base / "odlaczony")
            code, said = self.cli(*arguments, "once")
        self.assertEqual((code, said[0]["status"], said[1]), (1, "SUCCESS", {"copy": "FAILED", "error": "LOCAL_COPY_FOLDER_MISSING"}))
        code, said = self.cli("--data-dir", self.base / "nowe", "--copies-to", self.base / "odlaczony", "restore")
        self.assertEqual((code, said[0]["restore"]), (0, "RESTORED"))


if __name__ == "__main__":
    unittest.main()
