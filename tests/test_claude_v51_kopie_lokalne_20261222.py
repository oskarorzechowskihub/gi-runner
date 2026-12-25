"""IND-009: niezależna kopia lokalnej bazy GI. Przerwania na każdym kroku, uszkodzenia, pełny dysk, równoległy zapis i odtworzenie."""
from __future__ import annotations

from contextlib import closing, contextmanager, redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
import errno
import io
import itertools
import json
import multiprocessing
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
from gi_sources.store import SourceStore, utc_text
from runner import local_copies, local_runtime, local_windows
from runner.local_copies import CopyError, LEDGER, MANIFEST, check, copies, make, restore, states, taken_at, verdict
from runner.local_runtime import LocalRuntime
from test_claude_backoff_host_20261219 import feed
from test_claude_review_sources_20261218 import Clock, FakeSource, reply

SLOT = 900
WINDOWS = os.name == "nt"
PROCESSES = multiprocessing.get_context("spawn" if WINDOWS else "fork")


def private(path):
    return local_windows.private(path) if WINDOWS else not path.stat().st_mode & 0o077


def reading_the_medium(before):
    """Podstawia `before(plik)` tuż przed odczytem kopii z nośnika, czyli z pominięciem pamięci systemu."""
    if WINDOWS:
        real = local_windows.digest
        return mock.patch.object(local_windows, "digest", lambda path: (before(Path(path)), real(path))[1])
    real = os.posix_fadvise
    return mock.patch.object(local_copies.os, "posix_fadvise",
                             lambda fd, *args: (before(Path(os.readlink(f"/proc/self/fd/{fd}"))), real(fd, *args))[1])


class Checking:
    """Połączenie, w którym `missed()` mówi, czy quick_check trafia na błąd odczytu: SQLite nie zgłasza wtedy wyjątku, tylko oddaje tekst."""

    def __init__(self, db, missed):
        self.db, self.missed, self.close = db, missed, db.close

    def execute(self, sql):
        if sql == "PRAGMA quick_check" and self.missed():
            sql = "SELECT 'Tree 2 page 3: unable to get the page. error code=10'"
        return self.db.execute(sql)


@contextmanager
def not_giving_back(copy, *, since=1, once=False):
    """System nie oddaje bajtów tej kopii: przy odczycie numer `since`, a bez `once` także przy każdym następnym. Zwraca licznik odczytów."""
    reads, connect = [], local_copies._open

    def missed(path):
        if copy in Path(path).parts:
            reads.append(path)
            return len(reads) == since or len(reads) > since and not once

    def failing(real, error):
        def read(path, *args, **options):
            if missed(path):
                raise error
            return real(path, *args, **options)
        return read

    @contextmanager
    def checking(path):
        with connect(path) as db:
            yield Checking(db, lambda: missed(path))
    with mock.patch.object(local_copies, "_digest", failing(local_copies._digest, OSError(errno.EIO, "nośnik"))), \
            mock.patch.object(local_copies, "_manifest", failing(local_copies._manifest, OSError(errno.EIO, "nośnik"))), \
            mock.patch.object(local_copies, "_open", failing(checking, sqlite3.OperationalError("disk I/O error"))):
        yield reads


def perform(base, moment, work, *args):
    """W osobnym procesie, na tych samych katalogach. Na Windows proces nie dziedziczy stanu testu, więc odtwarza zegar i źródło."""
    try:
        case = LocalCopies()
        case.prepare(base, moment)
        os._exit(getattr(case, work)(*args) or 0)
    finally:
        os._exit(1)


@unittest.skipUnless(sys.platform in ("linux", "win32"), "lokalny harmonogram działa na Linuksie i Windows")
class Store(unittest.TestCase):
    """Prawdziwa baza z syntetycznym źródłem na sterowanym zegarze i folder jej kopii."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="gi-kopie-")
        self.addCleanup(temp.cleanup)
        self.prepare(temp.name, datetime(2026, 12, 20, 10, 4, tzinfo=timezone.utc))
        self.folder.mkdir()
        with self.runtime(self.data, initialize=True) as runtime:
            runtime.run_slot()

    def prepare(self, base, moment):
        self.base = Path(base).resolve()
        self.data, self.folder = self.base / "dane", self.base / "kopie"
        self.clock = Clock(moment)
        self.sender = FakeSource(self.clock)
        self.sender.on(r"/kopie-fixture$", lambda *_: reply({"items": [self.clock.now().minute + 60 * self.clock.now().hour]}))
        adapter = feed("kopie-fixture", interval=SLOT)
        self.adapters = {adapter.source_id: adapter}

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

    def start(self, work, *args):
        process = PROCESSES.Process(target=perform, args=(str(self.base), self.clock.now(), work, *args))
        process.start()
        return process

    def names(self):
        return [p.name for p in copies(self.folder)]

    def damage(self, copy, name=DB_NAME):
        data = bytearray((copy / name).read_bytes())
        data[len(data) // 2] ^= 1
        (copy / name).write_bytes(data)

    def cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), mock.patch.object(local_runtime, "now_utc", self.clock.now):
            code = local_runtime.main([str(a) for a in argv])
        return code, [json.loads(line) for line in (out.getvalue() + err.getvalue()).splitlines()]

    def copy(self, hours=6, keep=8):
        """Kopia po kwadransie, tak jak robi ją harmonogram."""
        with redirect_stdout(io.StringIO()) as out, mock.patch.object(local_runtime, "now_utc", self.clock.now):
            code = local_runtime.copy(mock.Mock(data_dir=self.data, copies_to=self.folder, copy_hours=hours, copies_keep=keep))
        return code, json.loads(out.getvalue())


class LocalCopies(Store):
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
        self.assertEqual([private(p) for p in copies(self.folder)], [True, True])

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

    def test_a_copy_kept_by_the_owner_never_goes_and_does_not_count(self):
        self.three_copies()
        newest, middle, oldest = copies(self.folder)
        (oldest / "zachowaj.txt").touch()                        # tak nazwie plik Eksplorator Windows
        for _ in range(3):
            self.slot()
            self.make(keep=2)
        self.assertEqual([copy.name for copy in copies(self.folder)][2:], [oldest.name])
        self.assertFalse(newest.exists() or middle.exists())
        self.assertEqual(set(states(self.data, self.folder).values()), {"OK"})
        with mock.patch.object(local_copies.os, "listdir", side_effect=OSError(errno.EIO, "nośnik")):
            self.assertTrue(local_copies.kept(newest))           # nie wiadomo, czy ma znak: zostaje
        output = io.StringIO()
        with redirect_stdout(output):
            local_runtime.main(["--data-dir", str(self.data), "--copies-to", str(self.folder), "status"])
        self.assertEqual(json.loads(output.getvalue())["kept_copies"], [oldest.name])
        (oldest / "zachowaj.txt").unlink()
        self.slot()
        self.make(keep=2)
        self.assertFalse(oldest.exists())

    def test_a_kept_newest_copy_does_not_count_and_its_damage_shows(self):
        self.three_copies()
        newest, middle, oldest = copies(self.folder)
        (newest / "ZACHOWAJ").touch()
        self.slot()
        self.assertNotIn("damaged", self.make(keep=2))
        self.assertEqual([copy.name for copy in copies(self.folder)][1:], [newest.name, middle.name])      # dwie zwykłe i zachowana
        self.damage(newest)
        for _ in range(3):                                       # zwykła po takim czasie by zniknęła, a ta zostaje i jest zgłaszana
            self.slot()
            told = self.make(keep=2)
        self.assertEqual(told["damaged"], [newest.name])
        self.assertEqual([copy.name for copy in copies(self.folder)][2:], [newest.name])

    def test_nothing_goes_while_the_newest_copy_is_damaged_even_if_kept(self):
        self.three_copies()
        newest = copies(self.folder)[0]
        (newest / "ZACHOWAJ").touch()
        self.damage(newest)
        before = self.names()
        self.slot()
        self.make(keep=2)
        self.assertEqual(self.names()[1:], before)

    def changed(self, copy, name, script):
        """Dobra kopia, którą zrobiła inna wersja programu: inna treść i zgodna z nią suma."""
        with closing(sqlite3.connect(copy / name)) as db:
            db.executescript(script)
        manifest = json.loads((copy / MANIFEST).read_text(encoding="utf-8"))
        manifest["sha256"][name] = local_copies._digest(copy / name, written=True)
        (copy / MANIFEST).write_text(json.dumps(manifest), encoding="utf-8")

    def test_a_copy_that_this_program_would_not_open_is_refused_and_not_passed_over(self):
        self.three_copies()
        newest = copies(self.folder)[0]
        good = self.base / "wzór"
        shutil.copytree(newest, good)
        for name, script, said in ((DB_NAME, "DROP TRIGGER fetch_receipts_no_update", "trigger:fetch_receipts_no_update"),
                                   (DB_NAME, "DROP INDEX records_changed", "index:records_changed"),
                                   (DB_NAME, "ALTER TABLE records ADD COLUMN nowa TEXT", "table:records"),
                                   (DB_NAME, "PRAGMA user_version=2", "wersję schematu 2"), (LEDGER, "PRAGMA user_version=2", "dziennik kwadransów ma wersję 2")):
            with self.subTest(script=script):
                shutil.rmtree(newest)
                shutil.copytree(good, newest)
                self.changed(newest, name, script)
                self.assertEqual(check(newest)["schema"], local_copies.SCHEMA)       # same sumy i spójność tego nie pokazują
                with self.assertRaisesRegex(CopyError, "^LOCAL_COPY_SCHEMA_UNSUPPORTED$") as refused:
                    restore(self.folder, self.base / "nowe")
                self.assertEqual(refused.exception.names, [newest.name])
                self.assertIn(said, refused.exception.help)
                self.assertFalse((self.base / "nowe").exists())
                output = io.StringIO()
                with redirect_stdout(output):
                    code = local_runtime.main(["--data-dir", str(self.data), "--copies-to", str(self.folder), "status"])
                report = json.loads(output.getvalue())           # właściciel dowiaduje się o tym teraz, a nie po awarii
                self.assertEqual((code, report["copies"][newest.name], report["newest_copy"]["state"]), (1, "SCHEMA_UNSUPPORTED", "SCHEMA_UNSUPPORTED"))

    def test_an_old_kept_copy_of_another_version_is_shown_without_an_alarm(self):
        self.three_copies()
        oldest = copies(self.folder)[-1]
        (oldest / "ZACHOWAJ").touch()
        self.changed(oldest, DB_NAME, "PRAGMA user_version=2")
        code, (report,) = self.cli("--data-dir", self.data, "--copies-to", self.folder, "status")
        self.assertEqual((code, report["copies"][oldest.name], report["kept_copies"]), (0, "SCHEMA_UNSUPPORTED", [oldest.name]))

    def test_a_copy_marked_while_the_others_are_checked_stays(self):
        self.three_copies()
        self.slot()
        oldest, real = copies(self.folder)[-1], local_copies.verdict

        def marking(copy, *args):
            (oldest / "ZACHOWAJ").touch()
            return real(copy, *args)
        with mock.patch.object(local_copies, "verdict", marking):
            self.make(keep=2)
        self.assertTrue(oldest.exists())

    def test_a_copy_that_stops_being_readable_before_its_schema_is_read_is_not_shown_as_good(self):
        self.three_copies()
        name = self.names()[0]

        def broken(copy):
            self.damage(copy)
            raise sqlite3.DatabaseError("disk I/O error")
        with mock.patch.object(local_copies, "_schema_problem", side_effect=broken):
            self.assertEqual(states(self.data, self.folder)[name], "DAMAGED")

    def test_a_store_without_its_full_schema_is_neither_taken_over_nor_run(self):
        taken = self.base / "przejęta"
        taken.mkdir(mode=0o700)
        shutil.copyfile(self.data / DB_NAME, taken / DB_NAME)
        with closing(sqlite3.connect(taken / DB_NAME)) as db:
            db.execute("DROP TRIGGER fetch_receipts_no_update")
        with self.assertRaisesRegex(local_runtime.LocalRuntimeError, "^LOCAL_RUNTIME_SOURCE_SCHEMA$") as refused:
            self.runtime(taken, initialize=True).__enter__()
        self.assertIn("fetch_receipts_no_update", local_runtime.named(refused.exception)["help"])
        self.assertFalse((taken / LEDGER).exists())
        with closing(sqlite3.connect(taken / DB_NAME)) as db:
            db.execute("PRAGMA user_version=2")
        with self.assertRaisesRegex(local_runtime.LocalRuntimeError, "^LOCAL_RUNTIME_SOURCE_SCHEMA$") as refused:
            self.runtime(taken, initialize=True).__enter__()
        self.assertIn("inna wersja programu", local_runtime.named(refused.exception)["help"])

    def test_a_ledger_of_another_version_is_refused_unchanged(self):
        with closing(sqlite3.connect(self.data / LEDGER)) as db:
            db.execute("PRAGMA journal_mode=DELETE")
            db.execute("PRAGMA user_version=2")
        before = (self.data / LEDGER).read_bytes()
        with self.assertRaisesRegex(local_runtime.LocalRuntimeError, "^LOCAL_RUNTIME_LEDGER_VERSION$"):
            self.runtime(self.data).__enter__()
        self.assertEqual((self.data / LEDGER).read_bytes(), before)

    @unittest.skipUnless(sys.platform == "linux", "tylko na Linuksie ścieżka może mieć bajty spoza UTF-8")
    def test_a_folder_with_any_name_gets_copies(self):
        self.folder = self.folder.with_name(os.fsdecode("kopie-ż-".encode() + b"\xff"))
        self.folder.mkdir()
        first = self.make()
        self.assertEqual(first["copy"], "SAVED")
        self.slot()
        self.damage(self.folder / first["name"])                    # rozpoznana ze spisu, więc nie zatrzymuje następnej
        told = self.make()
        self.assertEqual((told["copy"], told["damaged"]), ("SAVED", [first["name"]]))

    def test_keeping_fewer_copies_frees_space_before_the_next_one(self):
        self.three_copies()
        self.slot()
        with mock.patch.object(local_copies, "_workplace", side_effect=OSError(errno.ENOSPC, "pełny dysk")), self.assertRaises(OSError):
            self.make(keep=2)
        self.assertEqual(len(self.names()), 2)

    def test_a_race_of_processes_runs_one_slot_and_saves_one_copy(self):
        self.clock.advance(SLOT)
        gate = PROCESSES.Barrier(6)
        children = [self.start("race", gate) for _ in range(6)]
        codes = [child.join() or child.exitcode for child in children]
        self.assertEqual((codes.count(10), set(codes) <= {10, 11, 12}), (1, True), codes)
        with SourceStore(self.data / DB_NAME, readonly=True) as store:
            self.assertEqual(len(store.runs("kopie-fixture", limit=50)), 2)
        self.assertEqual([bool(check(copy)) for copy in copies(self.folder)], [True])

    def race(self, gate):
        gate.wait(60)                                                # wszystkie naraz
        try:
            with self.runtime(self.data) as runtime:
                done = runtime.run_slot()["status"], self.make()["copy"]
        except local_runtime.RuntimeBusy:
            return 12
        return {("SUCCESS", "SAVED"): 10, ("NOT_DUE", "CURRENT"): 11}.get(done, 1)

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
        self.assertEqual((code, said[0]["copies"], len(said[0]["slots"])), (1, dict.fromkeys(self.names(), "DAMAGED"), 4))

    def test_restore_never_replaces_existing_data(self):
        self.make()
        with mock.patch.object(Path, "is_mount", lambda path: path.name == "nowy-dysk"):
            with self.assertRaisesRegex(CopyError, "IS_MOUNT_POINT"):
                restore(self.folder, self.base / "nowy-dysk")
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

    def test_a_new_store_never_pushes_out_copies_of_the_lost_one(self):
        """Dysk z danymi przepadł, a harmonogram ruszył od nowa ze starym poleceniem: kopie utraconej bazy mają zostać."""
        self.three_copies()
        lost, newest = self.names(), self.folder / self.names()[0]
        other = self.base / "nowa"
        self.clock.advance(SLOT)
        with self.runtime(other, initialize=True) as runtime:
            runtime.run_slot()
        good = (newest / MANIFEST).read_bytes()
        for state in ("cały spis", "pusty spis", "brak spisu"):
            with self.subTest(newest=state):
                if state == "pusty spis":
                    (newest / MANIFEST).write_bytes(b"")
                elif state == "brak spisu":
                    (newest / MANIFEST).unlink()
                for _ in range(4):
                    self.slot(other)
                    with self.assertRaisesRegex(CopyError, "ANOTHER_STORE"):
                        make(other, self.folder, hours=0, keep=2)
                self.assertEqual(self.names(), lost)
        # Gdy żaden spis nie mówi, czyje to kopie, nowa baza zapisuje swoje, ale cudzych nie usuwa, a odtworzenie nie zgaduje.
        for copy in copies(self.folder):
            (copy / MANIFEST).write_bytes(b"")
        for _ in range(4):
            self.slot(other)
            self.assertEqual(make(other, self.folder, hours=0, keep=2)["copy"], "SAVED")
        self.assertEqual((len(self.names()), self.names()[-3:]), (5, lost))
        (newest / MANIFEST).write_bytes(good)
        with self.assertRaisesRegex(CopyError, "SEVERAL_STORES"):
            restore(self.folder, self.base / "odtworzona")

    def test_a_disk_that_kept_something_else_than_was_written_is_not_a_copy(self):
        """Np. pendrive o fałszywej pojemności: tuż po zapisie system oddaje z pamięci dobre bajty, a na nośniku są inne."""
        self.three_copies()
        before = self.names()
        for name, written, kept in ((DB_NAME, b'{"id":', b'{"iq":'), (LEDGER, b'{"OK"', b'{"OQ"')):    # baza dalej jest spójna
            def from_the_medium(path):                               # dopiero odczyt z pominięciem pamięci pokazuje, co zostało zapisane
                if path.name == name and path.parent.name.startswith(".gi-"):
                    path.write_bytes(path.read_bytes().replace(written, kept))
            self.slot()
            with self.subTest(file=name), reading_the_medium(from_the_medium):
                with self.assertRaisesRegex(CopyError, "DAMAGED"):
                    self.make(keep=2)
                self.assertEqual(self.names(), before[:2])           # --copies-keep 2 zwolniło miejsce, dwie najnowsze zostały
        for copy in copies(self.folder):
            check(copy)

    def together(self, *directories):
        """Ten sam kwadrans w kilku bazach, jedna kilka sekund po drugiej."""
        self.clock.advance(SLOT)
        for directory in directories:
            with self.runtime(directory) as runtime:
                self.assertEqual(runtime.run_slot()["status"], "SUCCESS")
            self.clock.advance(5)
        self.clock.advance(-5 * len(directories))

    def refused(self, directory, names):
        with self.assertRaisesRegex(CopyError, "LOCAL_COPY_FOLDER_OF_ANOTHER_STORE") as raised:
            make(directory, self.folder, hours=0, keep=2)
        self.assertEqual(raised.exception.names, names)

    def test_two_stores_from_one_copy_never_push_out_each_others_copies(self):
        """Baza odtworzona na próbę pracuje obok oryginału z tym samym folderem."""
        self.three_copies()
        trial = self.base / "próba"
        restore(self.folder, trial)
        self.together(trial, self.data)
        make(trial, self.folder, hours=0, keep=8)
        first, common = self.names()[:1], self.names()[1:]
        for _ in range(4):
            self.together(trial, self.data)
            self.refused(self.data, first)                       # od pierwszego kwadransa, także gdy próbna już nic nie zapisuje
        self.assertEqual(self.names(), first + common)
        self.assertEqual(make(trial, self.folder, hours=0, keep=2)["copy"], "SAVED")
        self.assertEqual((len(self.names()), self.names()[1:]), (2, first))   # wspólne wcześniejsze stany są w obu nowszych

    def test_going_back_to_the_old_store_keeps_the_copies_of_the_restored_one(self):
        """Po awarii praca trwa na odtworzonej bazie, a potem ktoś uruchamia harmonogram na starym katalogu."""
        self.three_copies()
        restored = self.base / "odtworzona"
        restore(self.folder, restored)
        for _ in range(3):
            self.slot(restored)
            self.assertEqual(make(restored, self.folder, hours=0, keep=4)["copy"], "SAVED")
        kept, only_there = self.names(), self.names()[:3]
        for _ in range(4):
            self.slot(self.data)
            self.refused(self.data, only_there)
        self.assertEqual(self.names(), kept)
        self.slot(restored)
        self.assertEqual(make(restored, self.folder, hours=0, keep=4)["copy"], "SAVED")   # właściwa baza pracuje dalej

    def test_a_copy_made_during_a_slot_is_still_an_earlier_state_of_the_store(self):
        """Wiersz trwającego kwadransa jeszcze się zmieni, więc nie rozstrzyga, czyja to kopia."""
        self.slot()
        self.clock.advance(SLOT)
        with self.runtime(self.data) as runtime:
            slot = local_runtime.slot_for(self.clock.now())
            with runtime.journal:
                runtime.journal.execute("INSERT INTO slots VALUES(?,?,NULL,'RUNNING',0,'{}',NULL)", (slot, "2026-12-20T10:34:00Z"))
            self.assertEqual(self.make()["copy"], "SAVED")
            runtime._finish(slot, "SUCCESS", {"OK": 1})
        self.assertEqual((self.make()["copy"], len(self.names())), ("SAVED", 2))
        self.assertEqual(restore(self.folder, self.base / "nowa")["restore"], "RESTORED")

    def test_copies_of_both_branches_in_one_folder_are_never_chosen_by_chance(self):
        self.three_copies()
        trial, other = self.base / "próba", self.base / "kopie próby"
        restore(self.folder, trial)
        other.mkdir()
        self.together(trial, self.data)
        make(trial, other, hours=0, keep=8)
        self.together(trial, self.data)
        self.make()
        moved = copies(other)[0].name
        os.rename(other / moved, self.folder / moved)
        code, said = self.cli("--data-dir", self.base / "nowa", "--copies-to", self.folder, "restore")
        self.assertEqual((code, said), (1, [{"status": "FAILED", "error": "LOCAL_COPY_FOLDER_OF_SEVERAL_STORES", "copies": [moved]}]))
        os.rename(self.folder / moved, other / moved)
        self.assertEqual(restore(self.folder, self.base / "nowa")["restore"], "RESTORED")

    def test_after_going_on_from_an_older_copy_the_damaged_newer_one_neither_blocks_nor_vanishes(self):
        self.three_copies()
        newest = self.names()[0]
        self.damage(self.folder / newest)
        restored = self.base / "odtworzona"
        self.assertEqual(restore(self.folder, restored)["damaged"], [newest])
        for _ in range(4):
            self.slot(restored)
            told = make(restored, self.folder, hours=0, keep=2)
            self.assertEqual((told["copy"], told["damaged"]), ("SAVED", [newest]))
        self.assertEqual((len(self.names()), self.names()[-1]), (3, newest))
        # Ta sama data co nowa kopia: nazwa zajęta przez uszkodzoną, więc błąd, a następny kwadrans robi nową.
        self.slot(restored)
        with self.runtime(restored) as runtime:
            slot = runtime.journal.execute("SELECT max(slot) FROM slots").fetchone()[0]
        taken = self.folder / datetime.fromtimestamp(slot, timezone.utc).strftime("gi-%Y%m%dT%H%MZ")
        shutil.copytree(self.folder / newest, taken)
        with self.assertRaisesRegex(CopyError, "DAMAGED") as raised:
            make(restored, self.folder, hours=0, keep=2)
        self.assertEqual(raised.exception.names, [taken.name])
        self.slot(restored)
        self.assertEqual(make(restored, self.folder, hours=0, keep=2)["copy"], "SAVED")

    def test_one_flipped_bit_in_a_ledger_stops_neither_copying_nor_restoring(self):
        """Bit w opisie tabeli: SQLite zgłasza wtedy błąd dekodowania, a nie błąd bazy."""
        self.three_copies()
        oldest, newest = self.names()[-1], self.names()[0]
        ledger = self.folder / oldest / LEDGER
        data = bytearray(ledger.read_bytes())
        data[data.rindex(b"KEY", 0, 4096)] ^= 0x80
        ledger.write_bytes(data)
        with self.assertRaises(UnicodeDecodeError):
            with local_copies._open(ledger) as db:
                local_copies._history(db)
        self.assertEqual(restore(self.folder, self.base / "nowa")["name"], newest)
        self.slot()
        told = self.make()
        self.assertEqual((told["copy"], told["damaged"]), ("SAVED", [oldest]))

    def test_a_damaged_newer_copy_that_looks_like_an_earlier_state_does_not_vanish(self):
        self.three_copies()
        newest, middle = self.names()[:2]
        shutil.copyfile(self.folder / middle / LEDGER, self.folder / newest / LEDGER)   # czytelny, krótszy, ale nie jej dziennik
        restored = self.base / "odtworzona"
        self.assertEqual(restore(self.folder, restored)["damaged"], [newest])
        for _ in range(4):
            self.slot(restored)
            told = make(restored, self.folder, hours=0, keep=2)
            self.assertEqual((told["copy"], told["damaged"]), ("SAVED", [newest]))
        self.assertIn(newest, self.names())

    def test_a_damaged_list_of_a_copy_is_noticed_before_anything_is_restored(self):
        self.three_copies()
        newest, middle = self.names()[:2]
        manifest = self.folder / newest / MANIFEST
        manifest.write_text(manifest.read_text(encoding="utf-8").replace("observations", "observatiojs"), encoding="utf-8")
        told = restore(self.folder, self.base / "nowa")
        self.assertEqual((told["restore"], told["name"], told["damaged"]), ("RESTORED_FROM_OLDER_COPY", middle, [newest]))

    def test_status_says_that_copying_is_stopped_by_another_history(self):
        self.three_copies()
        common, trial = self.names(), self.base / "próba"
        restore(self.folder, trial)
        self.together(trial, self.data)
        make(trial, self.folder, hours=0, keep=8)
        other = self.names()[0]
        self.refused(self.data, [other])
        states = {store: self.cli("--data-dir", store, "--copies-to", self.folder, "status") for store in (self.data, trial)}
        self.assertEqual((states[self.data][0], states[self.data][1][0]["copies"]), (1, {other: "OTHER_STORE", **dict.fromkeys(common, "OK")}))
        self.assertEqual((states[trial][0], set(states[trial][1][0]["copies"].values())), (0, {"OK"}))
        self.assertEqual([states[store][1][0]["newest_copy"]["name"] for store in (self.data, trial)], [common[0], other])     # tylko własna
        # Oba dyski z bazami przepadły, a w folderze są kopie obu gałęzi: odtwarzanie odmówi, więc status też nie mówi „OK”.
        os.rename(self.folder / other, self.base / other)
        self.together(trial, self.data)
        newest = self.make()["name"]
        os.rename(self.base / other, self.folder / other)
        shutil.rmtree(self.data)
        code, said = self.cli("--data-dir", self.data, "--copies-to", self.folder, "status")
        self.assertEqual((code, said[0]["copies"]), (1, {newest: "OK", other: "OTHER_STORE", **dict.fromkeys(common, "OK")}))

    def test_one_failed_read_never_makes_an_own_copy_foreign(self):
        """Nośnik raz nie oddał pliku, a chwilę potem już tak: sprawdzone dla każdego odczytu kopii z osobna."""
        self.three_copies()
        targets = (self.base / f"nowa-{number}" for number in itertools.count())

        def copied():
            self.slot()
            return self.make(keep=3)["copy"]

        for work, undisturbed in ((copied, "SAVED"), (lambda: restore(self.folder, next(targets))["restore"], "RESTORED"),
                                  (lambda: set(states(self.data, self.folder).values()), {"OK"})):
            for failing in itertools.count(1):
                reads = itertools.count(1)

                def from_the_medium(_path):
                    if next(reads) == failing:
                        raise OSError(errno.EIO, "chwilowy błąd")

                with reading_the_medium(from_the_medium):
                    try:
                        told = work()
                    except (CopyError, OSError) as error:        # np. nie dało się odczytać właśnie zapisanej kopii
                        told = str(error)
                if next(reads) <= failing:                       # tylu odczytów już nie ma, więc żaden nie zawiódł
                    break
                self.assertNotRegex(str(told), "OTHER_STORE|SEVERAL_STORES", (undisturbed, failing))
            self.assertEqual((told, failing > 6), (undisturbed, True))

    def test_nothing_is_saved_next_to_a_copy_of_another_store_that_cannot_be_read(self):
        """Raz albo od pewnej chwili stale, przy każdym odczycie z osobna. O bajtach, których nie ma, nie wiadomo, czy to nie dobra cudza kopia."""
        self.three_copies()
        trial, new = self.base / "próba", self.base / "nowa"
        restore(self.folder, trial)
        with self.runtime(new, initialize=True) as runtime:
            runtime.run_slot()
        self.together(trial, self.data)
        foreign = make(trial, self.folder, hours=0, keep=8)["name"]
        self.together(trial, self.data, new)
        lost = self.base / "kopie utraconej"
        lost.mkdir()
        shutil.copytree(self.folder / foreign, lost / foreign)
        # Druga gałąź tej samej bazy z jej kopią obok wspólnych i nowa baza w folderze, w którym jest tylko kopia utraconej.
        for store, folder in ((self.data, self.folder), (new, lost)):
            before = [p.name for p in copies(folder)]
            for once in (True, False):
                said = set()
                for since in itertools.count(1):
                    with not_giving_back(foreign, since=since, once=once) as reads, self.assertRaises(CopyError) as refused:
                        make(store, folder, hours=0, keep=8)
                    if len(reads) < since:
                        break
                    said.add(str(refused.exception))
                    self.assertEqual((refused.exception.names, [p.name for p in folder.iterdir() if p.name not in before]), ([foreign], []))
                self.assertEqual(said, {"LOCAL_COPY_UNREADABLE", "LOCAL_COPY_FOLDER_OF_ANOTHER_STORE"})
            with self.assertRaisesRegex(CopyError, "ANOTHER_STORE"):     # czytelna mówi już, czyja jest
                make(store, folder, hours=0, keep=8)
        with not_giving_back(foreign):
            code, said = self.copy(hours=0)
            self.assertEqual((code, said), (1, {"copy": "FAILED", "error": "LOCAL_COPY_UNREADABLE", "copies": [foreign]}))

    def test_an_own_copy_that_cannot_be_read_does_not_stop_the_next_ones(self):
        """Zły sektor w kopii jedynej bazy: kopie powstają dalej, a nieczytelna jest wymieniana i nie znika."""
        self.three_copies()
        oldest = self.names()[-1]
        self.forget_copies()                                         # bez zapisu w dzienniku wystarcza nowsza własna
        self.slot()
        with not_giving_back(oldest):
            self.assertEqual(self.make()["damaged"], [oldest])
        self.slot()
        newest = self.copy(hours=0)[1]["name"]
        no_space = mock.patch.object(local_copies, "_workplace", side_effect=OSError(errno.ENOSPC, "No space left on device"))
        with not_giving_back(newest):
            self.slot()
            with no_space:                                           # nieudana próba nie zaciera, że tamtą kopię zapisała ta baza
                self.assertEqual(self.copy(hours=0)[1]["error"], "No space left on device")
            for _ in range(2):
                self.slot()
                code, said = self.copy(hours=0)
                self.assertEqual((code, said["copy"], said["damaged"]), (1, "SAVED", [newest]))
        self.assertIn(newest, self.names())
        # Zapis w dzienniku mówi o kopii w tamtym folderze, a nie o tej samej nazwie w innym.
        self.slot()
        newest = self.copy(hours=0)[1]["name"]
        elsewhere = self.base / "inny folder"
        elsewhere.mkdir()
        shutil.copytree(self.folder / newest, elsewhere / newest)
        self.folder = elsewhere
        with not_giving_back(newest):
            for _ in range(2):
                self.slot()
                self.assertEqual(self.copy(hours=0)[1], {"copy": "FAILED", "error": "LOCAL_COPY_UNREADABLE", "copies": [newest]})

    def test_however_many_own_copies_cannot_be_read_the_next_ones_are_made(self):
        """Własnej nieczytelnej nie da się poznać po treści, więc pamięta je wszystkie dziennik bazy, a nie tylko ostatnią."""
        self.slot()
        planned = self.copy()[1]["name"]
        self.slot(count=4)
        extra = self.copy(hours=0)[1]["name"]                        # ręczna, godzinę po planowej
        with not_giving_back(extra):
            said = []
            for _ in range(24):
                self.slot()
                said.append(self.copy()[1])
        self.assertEqual([told["copy"] for told in said], ["CURRENT"] * 19 + ["SAVED"] + ["CURRENT"] * 4)
        self.assertEqual((said[0]["name"], said[19]["damaged"]), (planned, [extra]))
        self.assertEqual(LocalRuntime.last_results(self.data)["copy"]["damaged"], [extra])        # `status` pokazuje to też po CURRENT
        for _ in range(2):
            self.slot()
            self.copy(hours=0)
        with not_giving_back(self.names()[0]), not_giving_back(self.names()[1]):
            self.slot()
            self.assertEqual(self.copy(hours=0)[1]["copy"], "SAVED")

    def test_a_copy_is_known_even_if_saving_was_cut_off_right_after_it_appeared(self):
        self.three_copies()
        rename = local_copies._rename

        def cut_off(source, target):
            rename(source, target)
            if target.parent == self.folder and target.name.startswith("gi-"):
                raise KeyboardInterrupt
        self.slot()
        with mock.patch.object(local_copies, "_rename", cut_off), self.assertRaises(KeyboardInterrupt):
            self.copy(hours=0)
        self.assertEqual(len(self.names()), 4)
        with not_giving_back(self.names()[0]):
            self.slot()
            self.assertEqual(self.copy(hours=0)[1]["copy"], "SAVED")

    def forget_copies(self):
        """Dziennik jak z wcześniejszej wersji programu albo po zmianie ścieżki folderu."""
        with closing(sqlite3.connect(self.data / LEDGER)) as ledger, ledger:
            ledger.execute("DROP TABLE known_copies")

    def test_copies_from_before_the_ledger_listed_them_are_known_too(self):
        """Dziennik z wcześniejszej wersji: tylko ostatni wynik. Mówi o najnowszej, a reszta wpisuje się, gdy choć raz się przeczyta."""
        away = self.base / "odłączony"
        self.slot()
        self.copy()
        self.slot()
        newest = self.copy(hours=0)[1]["name"]
        self.forget_copies()
        with not_giving_back(newest):
            os.rename(self.folder, away)
            self.assertEqual(self.copy()[1]["error"], "LOCAL_COPY_FOLDER_MISSING")        # nie zaciera, którą kopię zapisała ta baza
            os.rename(away, self.folder)
            self.assertEqual([(self.slot(), self.copy()[1]["copy"])[1] for _ in range(3)], ["CURRENT"] * 3)
            self.slot()
            self.assertEqual(self.copy(hours=0)[1]["copy"], "SAVED")
        for _ in range(2):
            self.slot()
            self.copy(hours=0)
        self.forget_copies()
        self.slot()
        self.assertEqual(self.copy()[1]["copy"], "CURRENT")
        with not_giving_back(self.names()[0]), not_giving_back(self.names()[1]):
            self.slot()
            self.assertEqual(self.copy(hours=0)[1]["copy"], "SAVED")

    def test_after_restoring_past_an_unreadable_copy_the_next_ones_are_made(self):
        self.three_copies()
        newest, folder, away = self.names()[0], self.folder, self.base / "odłączony"
        self.data, self.folder = self.base / "odtworzona", self.base / "skrót do kopii"         # ten sam folder pod inną ścieżką
        if WINDOWS:
            import _winapi
            _winapi.CreateJunction(str(folder), str(self.folder))
        else:
            self.folder.symlink_to(folder)
        with not_giving_back(newest):
            code, said = self.cli("--data-dir", self.data, "--copies-to", self.folder, "restore")
            self.assertEqual((code, said[0]["restore"], said[0]["damaged"]), (0, "RESTORED_FROM_OLDER_COPY", [newest]))
            self.slot()
            os.rename(folder, away)
            self.assertEqual(self.copy(hours=0)[1]["error"], "LOCAL_COPY_FOLDER_MISSING")  # nie zaciera, co pominęło odtworzenie
            os.rename(away, folder)
            code, said = self.copy(hours=0)
            self.assertEqual((code, said["copy"], said["damaged"]), (1, "SAVED", [newest]))
        self.slot()                                                  # znów się czyta, więc widać, że to inna historia: rozstrzyga właściciel
        self.refused(self.data, [newest])

    def test_a_copy_without_a_file_is_damaged_and_stops_nothing(self):
        """Brak pliku to wiadomość o kopii, a nie błąd odczytu."""
        for name in (MANIFEST, LEDGER, DB_NAME):
            self.slot()
            newest = self.make()["name"]
            (self.folder / newest / name).unlink()
            self.slot()
            told = self.make()
            self.assertEqual((told["copy"], told["damaged"][0]), ("SAVED", newest))

    def test_every_way_of_not_giving_back_the_bytes_is_the_same(self):
        """Nośnik i sieć mają różne błędy: Windows nazywa zły sektor brakiem uprawnień, a udział, który zniknął przy open(), brakiem pliku."""
        self.three_copies()
        trial = self.base / "próba"
        restore(self.folder, trial)
        self.together(trial, self.data)
        foreign = make(trial, self.folder, hours=0, keep=8)["name"]
        self.together(trial, self.data)
        sector = PermissionError(errno.EACCES, "CRC")
        sector.winerror = 23
        for error in (OSError(errno.EIO, "nośnik"), OSError(errno.ETIMEDOUT, "sieć"), sector, FileNotFoundError(errno.ENOENT, "udział")):
            for step in ("_manifest", "_digest"):
                real = getattr(local_copies, step)

                def failing(path, *args, **options):
                    if foreign in Path(path).parts:
                        raise error
                    return real(path, *args, **options)
                with self.subTest(error=error, step=step), mock.patch.object(local_copies, step, failing), \
                        self.assertRaisesRegex(CopyError, "UNREADABLE"):
                    self.make()
        # Pliku brakuje naprawdę, ale o tym mówi dopiero lista plików kopii.
        (self.folder / foreign / MANIFEST).unlink()
        listed = mock.patch.object(local_copies.os, "listdir", side_effect=OSError(errno.EIO, "nośnik"))
        with listed, self.assertRaisesRegex(CopyError, "UNREADABLE"):
            self.make()
        self.assertEqual(self.make()["damaged"], [foreign])

    def test_a_damaged_ledger_of_the_store_is_not_a_missing_one(self):
        """Uszkodzona strona ze starszymi kwadransami, których `status` nie pokazuje: nowe kopie nie powstają, więc nic nie jest „OK”."""
        self.slot(count=120)                                         # dziennik na kilku stronach
        self.make()
        self.slot()
        self.make()
        (newest, older), ledger = self.names(), self.data / LEDGER
        self.damage(self.folder / older)
        good = ledger.read_bytes()
        rows = next(at for at in range(4096, len(good), 4096) if good[at] == 13 and b"2026-12-20T10:04" in good[at:at + 4096])   # 13: strona z wierszami
        for at, bit, slots in ((rows, 0xFF, 20), (good.rindex(b"KEY", 0, 4096), 0x80, {"error": "UnicodeDecodeError"})):
            ledger.write_bytes(good[:at] + bytes([good[at] ^ bit]) + good[at + 1:])
            with self.subTest(slots=slots):
                with self.assertRaises((sqlite3.DatabaseError, UnicodeDecodeError)):
                    self.make()
                code, said = self.cli("--data-dir", self.data, "--copies-to", self.folder, "status")
                shown = said[0]["slots"] if isinstance(slots, dict) else len(said[0]["slots"])
                self.assertEqual(said[0].get("breaks"), None if isinstance(slots, dict) else {"error": "DatabaseError"})
                self.assertEqual((code, shown, said[0]["copies"]), (1, slots, {newest: "STORE_UNREADABLE", older: "DAMAGED"}))
                code, (alone,) = self.cli("--data-dir", self.data, "status")
                self.assertEqual((code, alone.get("slots", {"error": alone.get("error")})), (1, said[0]["slots"]))
        ledger.unlink()                                              # dopiero bez dziennika porównanie jest z najnowszą dobrą kopią
        self.assertEqual(states(self.data, self.folder), {newest: "OK", older: "DAMAGED"})

    def test_after_a_clock_jump_the_store_goes_on_from_a_copy_made_before_it(self):
        """Data na chwilę skoczyła o rok: dziennik i kopia mają kwadrans z przyszłości, więc baza czekałaby do tej daty."""
        self.three_copies()
        before, year = self.names(), 365 * 86400
        self.clock.advance(year)
        self.slot()
        self.assertEqual(self.make()["copy"], "SAVED")
        self.clock.advance(-year)
        self.assertEqual((self.slot()["error"], self.make()["copy"]), ("CLOCK_INCONSISTENT", "CURRENT"))
        ahead, aside, restored = self.folder / self.names()[0], self.base / "z przyszłości", self.base / "odtworzona"
        os.rename(ahead, aside)
        self.assertEqual((restore(self.folder, restored)["name"], self.slot(restored)["status"]), (before[0], "SUCCESS"))
        self.assertEqual(make(restored, self.folder, hours=0, keep=8)["copy"], "SAVED")
        os.rename(aside, ahead)
        self.refused(restored, [ahead.name])

    def test_a_clock_far_behind_the_ledger_is_an_error_not_a_quiet_wait(self):
        with mock.patch.object(local_runtime, "LocalRuntime", lambda directory, **_: self.runtime(directory)):
            self.clock.advance(-3 * SLOT)
            code, said = self.cli("--data-dir", self.data, "once")
            self.assertEqual((code, said[0]["status"], said[0]["error"]), (1, "NOT_DUE", "CLOCK_INCONSISTENT"))
            self.clock.advance(3 * SLOT)
            self.assertEqual(self.cli("--data-dir", self.data, "once")[0], 0)

    def test_status_shows_the_copies_when_the_store_is_lost_and_the_slots_when_the_copies_are(self):
        self.three_copies()
        names = self.names()
        shutil.rmtree(self.data)
        code, said = self.cli("--data-dir", self.data, "--copies-to", self.folder, "status")
        self.assertEqual((code, said), (1, [{"slots": {"error": "LOCAL_RUNTIME_NOT_INITIALIZED"}, "copies": dict.fromkeys(names, "OK"),
                                             "newest_copy": {"name": names[0], "age_hours": 0.0, "limit_hours": 13, "state": "OK"}}]))
        restore(self.folder, self.data)
        code, said = self.cli("--data-dir", self.data, "--copies-to", self.base / "odlaczony", "status")
        self.assertEqual((code, len(said[0]["slots"]), said[0]["copies"]), (1, 4, {"error": "FileNotFoundError"}))
        self.assertEqual(self.cli("--data-dir", self.data, "--copies-to", self.folder, "status")[0], 0)

    def test_a_link_among_the_copies_is_neither_a_copy_nor_an_obstacle(self):
        self.three_copies()
        elsewhere = self.base / "archiwum"
        os.rename(self.folder / self.names()[-1], elsewhere)
        link = self.folder / "gi-20261220T0004Z"
        if WINDOWS:
            import _winapi
            _winapi.CreateJunction(str(elsewhere), str(link))        # dowiązanie, które może tam założyć zwykły użytkownik
        else:
            link.symlink_to(elsewhere)
        self.slot()
        self.assertEqual((self.make(keep=2)["copy"], len(self.names())), ("SAVED", 2))
        check(elsewhere)

    def test_the_folder_is_never_created_nor_placed_inside_the_data(self):
        inside, checkout = self.data / "kopie", Path(local_copies.__file__).resolve().parents[1]
        inside.mkdir()
        for folder, error in ((self.base / "odlaczony", "FOLDER_MISSING"), (inside, "INSIDE_DATA"), (self.data, "INSIDE_DATA"),
                              (checkout / "runner", "INSIDE_CHECKOUT")):
            with self.subTest(error=error), self.assertRaisesRegex(CopyError, error):
                make(self.data, folder, hours=0, keep=2)
        self.assertFalse((self.base / "odlaczony").exists())

    def killed_at_line(self, line, work):
        seen = 0

        def tracer(frame, event, _arg):
            nonlocal seen
            if frame.f_code.co_filename != local_copies.__file__:
                return None
            seen += event == "line"
            if seen == line:
                os._exit(9)
            return tracer
        sys.settrace(tracer)
        getattr(self, work)()

    def killed_at_every_line(self, work, verify):
        """Proces znika bez sprzątania (jak przy SIGKILL albo zaniku zasilania) kolejno na każdej wykonanej linii modułu;
        na Windows na co ósmej, bo tam każdy proces wczytuje wszystko od nowa."""
        for line in itertools.count(1, 8 if WINDOWS else 1):
            verify.prepare()
            child = self.start("killed_at_line", line, work)
            child.join()
            verify.check(line)
            if child.exitcode != 9:
                self.assertEqual(child.exitcode, 0)
                return line

    def copy_keeping_two(self):
        self.make(keep=2)

    def restore_to_new(self):
        restore(self.folder, self.base / "nowe")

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
        self.assertGreater(self.killed_at_every_line("copy_keeping_two", Verify), 60)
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
                self.assertLessEqual(len(list(target.parent.glob(".nowe-*"))), 1, line)   # resztkę po poprzednim przerwaniu usuwa następne
                if target.exists():
                    newest = copies(folder)[0]
                    self.assertEqual(local_copies._digest(target / DB_NAME), local_copies._digest(newest / DB_NAME), line)
                    said, note = ledger(target / LEDGER)          # ten sam dziennik i zawsze wpis, z której kopii powstał
                    self.assertEqual((said, note["name"]), (ledger(newest / LEDGER)[0], newest.name), line)

        def ledger(path):
            with local_copies._open(path) as db:
                tables = db.execute("SELECT name, sql FROM sqlite_master WHERE name NOT LIKE '%last_results%' ORDER BY name").fetchall()
                rows = {name: db.execute(f'SELECT * FROM "{name}"').fetchall() for name, sql in tables if sql and sql.startswith("CREATE TABLE")}
                has = db.execute("SELECT 1 FROM sqlite_master WHERE name='last_results'").fetchone()
                last = dict(db.execute("SELECT what, result FROM last_results").fetchall()) if has else {}
            note = json.loads(last.pop("restore", "null"))
            return (tables, rows, last), note
        self.assertGreater(self.killed_at_every_line("restore_to_new", Verify), 30)

    def test_full_disk_at_any_write_keeps_earlier_copies_and_never_says_saved(self):
        self.three_copies()
        self.slot()
        before, real, full = self.names(), os.fsync, OSError(errno.ENOSPC, "No space left on device")
        for failing in range(1, 4 if WINDOWS else 6):                # tam nazwy utrwala sama ich zmiana
            calls = iter(range(1, 100))
            with self.subTest(failing=failing), mock.patch.object(local_copies.os, "fsync", lambda fd: real(fd) if next(calls) != failing else (_ for _ in ()).throw(full)):
                self.assertEqual(self.copy(hours=0), (1, {"copy": "FAILED", "error": "No space left on device"}))
            self.assertEqual([p.name for p in self.folder.glob(".*")], [])
            # Piąty zapis utrwala tylko nazwę gotowej kopii, więc zostaje ona dobra, choć wynik to FAILED.
            self.assertEqual(self.names()[-3:] if failing == 5 else self.names(), before)
            for copy in copies(self.folder):
                check(copy)
        self.slot()
        self.assertEqual(self.make(keep=2)["copy"], "SAVED")
        with mock.patch.object(local_copies.os, "fsync", side_effect=full):
            self.assertEqual(self.cli("--data-dir", self.base / "nowe", "--copies-to", self.folder, "restore"),
                             (1, [{"status": "FAILED", "error": "LOCAL_RUNTIME_DISK_FULL"}]))
        self.assertEqual(sorted(self.base.glob("*nowe*")), [])

    def newest(self, folder=None):
        code, (report,) = self.cli("--data-dir", self.data, "--copies-to", folder or self.folder, "status")
        return code, report["newest_copy"], report.get("last", {}).get("copy")

    def test_status_says_how_old_the_newest_good_copy_is_and_why_there_is_no_newer_one(self):
        """Harmonogram bez okna nie ma gdzie wypisać, że kopie się nie udają. Granica to dwa odstępy między kopiami i godzina."""
        no_space = mock.patch.object(local_copies, "_workplace", side_effect=OSError(errno.ENOSPC, "No space left on device"))
        self.assertEqual(self.newest(), (1, {"state": "NONE", "cause": "NOT_ATTEMPTED"}, None))
        with no_space:
            self.copy()
        failed = {"at": "2026-12-20T10:04:00Z", "copy": "FAILED", "error": "No space left on device", "copies_to": str(self.folder), "copy_hours": 6}
        self.assertEqual(self.newest(), (1, {"state": "NONE", "cause": "FAILED"}, failed))
        name = self.copy()[1]["name"]

        def told(hours, state="OK", cause=None, limit=13):
            code, newest, last = self.newest()
            why = {"cause": cause} if cause else {}
            self.assertEqual((code, newest), (int(state != "OK"), {"name": name, "age_hours": hours, "limit_hours": limit, "state": state, **why}))
            return last["copy"]

        def at(hours, seconds=0):
            self.clock.advance((taken_at(name) + timedelta(hours=hours, seconds=seconds) - self.clock.now()).total_seconds())

        self.assertEqual(told(0.0), "SAVED")
        at(6, 60)
        self.slot()
        with no_space:
            self.copy()
            self.assertEqual(told(6.3), "FAILED")                    # od razu widać błąd, ale kopia nie jest jeszcze za stara
            at(13)
            told(13.0)
            at(13, 1)                                                # komputer stoi: zapis zawiódł raz, ale nie dlatego kopia jest stara
            told(13.0, "TOO_OLD", "NOT_RUNNING")
            self.slot()
            told(13.3, "TOO_OLD", "FAILED")                          # harmonogram pracuje, a ostatnia próba się nie udała
        name = self.copy()[1]["name"]
        at(120)
        self.assertEqual(told(120.0, "TOO_OLD", "NOT_RUNNING"), "SAVED")
        self.slot()
        told(120.3, "TOO_OLD", "NOT_ATTEMPTED")                      # np. zadanie bez --copies-to
        earlier, name = name, self.copy(hours=24)[1]["name"]
        at(48)
        told(48.0, limit=49)                                         # odstęp ustawiony w harmonogramie, a nie domyślny
        at(-0.25)
        told(-0.2, limit=49)
        at(-0.25, -1)                                                # od tej różnicy także kwadrans mówi o niezgodnym zegarze
        told(-0.3, "CLOCK_INCONSISTENT", limit=49)
        self.damage(self.folder / name)
        name = earlier
        told(120.0, "TOO_OLD", limit=49)                             # liczy się najnowsza dobra; o nowszej mówi `copies`
        elsewhere = self.base / "inny folder"
        elsewhere.mkdir()
        self.assertEqual(self.newest(elsewhere)[:2], (1, {"state": "NONE"}))      # `last` mówi, w którym folderze kopie są

    def test_the_cause_is_known_from_the_moment_the_copy_becomes_too_old(self):
        """Granicą jest koniec ostatniego kwadransa: pracował do progu, więc winne są próby, albo skończył się wcześniej i stał."""
        no_space = mock.patch.object(local_copies, "_workplace", side_effect=OSError(errno.ENOSPC, "No space left on device"))
        # początek ostatniego kwadransa (godziny po kopii; próg: 13), czy próbował zrobić kopię, przyczyna
        for last, tried, cause in ((12.5, True, "NOT_RUNNING"), (12.75, True, "FAILED"), (13, True, "FAILED"), (12.75, False, "NOT_ATTEMPTED")):
            with self.subTest(last=last, tried=tried):
                self.slot()
                taken = taken_at(self.copy(hours=0)[1]["name"])
                self.clock.moment = taken + timedelta(hours=last, seconds=30 - SLOT)
                self.slot()
                if tried:
                    with no_space:
                        self.assertEqual(self.copy()[1]["copy"], "FAILED")
                self.clock.moment = taken + timedelta(hours=13, seconds=60)
                self.assertEqual({key: self.newest()[1].get(key) for key in ("state", "cause")}, {"state": "TOO_OLD", "cause": cause})

    def test_a_slot_that_is_still_running_is_not_the_last_one(self):
        """Komputer włączony po przerwie: dopóki trwa pierwszy kwadrans, kopia jest stara dlatego, że harmonogram stał."""
        self.copy()
        with mock.patch.object(local_copies, "_workplace", side_effect=OSError(errno.ENOSPC, "No space left on device")):
            self.slot()
            self.copy(hours=0)
        self.clock.advance(20 * 3600)
        during, scheduler = [], self.scheduler

        def begin(*args, **options):
            during.append(self.newest()[1]["cause"])
            return scheduler(*args, **options)
        with mock.patch.object(self, "scheduler", begin):
            self.slot()
        self.assertEqual((during, self.newest()[1]["cause"]), (["NOT_RUNNING"], "FAILED"))

    def test_the_last_result_stays_in_the_ledger_until_the_next_copy(self):
        self.copy()
        with mock.patch.object(local_copies, "_discard", return_value=[".gi-20261220T0404Z.czesc"]):
            self.slot()
            code, said = self.copy(hours=0)
        self.assertEqual((code, said["copy"], said["not_removed"]), (1, "SAVED", [".gi-20261220T0404Z.czesc"]))
        for _ in range(2):
            self.slot()
            self.assertEqual(self.copy(), (0, {"copy": "CURRENT", "name": said["name"]}))
            last = self.newest()[2]
            self.assertEqual((last["copy"], last["at"], last["not_removed"]), ("CURRENT", utc_text(self.clock.now()), said["not_removed"]))
        self.slot()
        self.copy(hours=0)
        self.assertNotIn("not_removed", self.newest()[2])
        # Dziennik z wcześniejszej wersji nie ma jeszcze tej tabeli, a utraconego zapis wyniku nie zakłada od nowa.
        with closing(sqlite3.connect(self.data / LEDGER)) as ledger, ledger:
            ledger.execute("DROP TABLE last_results")
        self.assertEqual(self.newest()[::2], (0, None))
        self.assertNotIn("last", self.cli("--data-dir", self.data, "status")[1][0])        # bez kopii i dostaw nic nowego
        self.assertEqual(self.slot()["status"], "SUCCESS")
        (self.data / LEDGER).unlink()
        self.assertEqual((self.copy()[1]["copy"], (self.data / LEDGER).exists()), ("FAILED", False))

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


class CopyDate(Store):
    """O kolejności kopii decyduje kwadrans w nazwie katalogu, więc musi być ten sam co w kopii."""

    def test_old_copy_with_future_name_does_not_replace_newer_data(self):
        old = self.folder / self.make()["name"]
        self.slot()
        newer = self.make()["name"]
        future = old.rename(self.folder / "gi-20991220T1004Z")
        result = restore(self.folder, self.base / "target")
        self.assertEqual((result["name"], result["damaged"]), (newer, [future.name]))
        self.slot()
        self.assertEqual(self.make()["copy"], "SAVED")
        future.rename(old)                                       # przywrócona nazwa: kopia nic nie straciła
        self.assertEqual(verdict(old), "OK")

    def test_newest_copy_with_an_earlier_name_is_not_quietly_replaced_by_an_older_one(self):
        self.three_copies()
        newest = copies(self.folder)[0]
        for name in ("gi-20261101T0000Z", "gi-20261320T1004Z"):  # wcześniejsza data i data, której nie ma w kalendarzu
            with self.subTest(name=name):
                moved = newest.rename(self.folder / name)
                code, (said,) = self.cli("--data-dir", self.base / "nowa", "--copies-to", self.folder, "restore")
                self.assertEqual((code, said["error"], said["copies"]), (1, "LOCAL_COPY_NAME_DATE", [name]))
                self.assertIn(f"{name} → {newest.name}", said["help"])
                self.assertNotIn("zajęta", said["help"])
                self.assertFalse((self.base / "nowa").exists())
                moved.rename(newest)
        self.assertEqual(restore(self.folder, self.base / "nowa")["name"], newest.name)

    def test_duplicate_under_another_date_does_not_stop_recovery_from_the_good_original(self):
        self.three_copies()
        newest = copies(self.folder)[0]
        shutil.copytree(newest, self.folder / "gi-20261101T0000Z")
        self.assertEqual(restore(self.folder, self.base / "nowa")["name"], newest.name)

    def test_help_says_when_the_right_name_is_taken(self):
        self.three_copies()
        newest = copies(self.folder)[0]
        shutil.copytree(newest, self.folder / "gi-20261101T0000Z")
        (newest / DB_NAME).write_bytes(b"uszkodzona")
        with self.assertRaisesRegex(CopyError, "LOCAL_COPY_NAME_DATE") as raised:
            restore(self.folder, self.base / "nowa")
        self.assertIn(f"najpierw przenieś poza folder kopii: {newest.name}.", raised.exception.help)

    def test_only_copy_with_a_changed_date_is_named(self):
        copy = self.folder / self.make()["name"]
        copy.rename(self.folder / "gi-20261101T0000Z")
        with self.assertRaisesRegex(CopyError, "LOCAL_COPY_NAME_DATE") as raised:
            restore(self.folder, self.base / "nowa")
        self.assertEqual(raised.exception.names, ["gi-20261101T0000Z"])

    def test_damaged_copy_with_a_changed_date_does_not_stop_recovery(self):
        self.three_copies()
        newest, second = copies(self.folder)[:2]
        (newest / DB_NAME).write_bytes(b"uszkodzona")
        newest.rename(self.folder / "gi-20261101T0000Z")
        self.assertEqual(restore(self.folder, self.base / "nowa")["name"], second.name)

    def test_invalid_calendar_does_not_block_next_backup(self):
        old = self.folder / self.make()["name"]
        old.rename(self.folder / "gi-20261320T1004Z")
        self.slot()
        self.assertEqual(self.make()["copy"], "SAVED")

    def test_manifest_slot_different_from_name(self):
        self.three_copies()
        copy, second = copies(self.folder)[:2]
        path = copy / MANIFEST
        manifest = json.loads(path.read_bytes())
        for slot in (manifest["slot"] + SLOT, 10 ** 30):         # uszkodzony spis: tego kwadransa nie ma w dzienniku kopii
            with self.subTest(slot=slot):
                path.write_text(json.dumps({**manifest, "slot": slot}), encoding="utf-8")
                self.assertEqual(verdict(copy), "DAMAGED")
                result = restore(self.folder, self.base / f"nowa-{slot}")
                self.assertEqual((result["name"], result["damaged"]), (second.name, [copy.name]))

    def test_nested_json_does_not_block_recovery(self):
        first = self.make()["name"]
        self.slot()
        last = self.make()["name"]
        (self.folder / last / MANIFEST).write_bytes(b"[" * 100000 + b"]" * 100000)
        result = restore(self.folder, self.base / "nowa")
        self.assertEqual((result["name"], result["damaged"]), (first, [last]))


if __name__ == "__main__":
    unittest.main()
