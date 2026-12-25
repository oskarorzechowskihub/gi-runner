"""IND-008 na Windows: te same polecenia, stany, kody wyjścia i trwałość danych co na Linuksie.

Testy bez dopisku przechodzą na obu systemach. `only_windows` sprawdza to, czego na Linuksie nie ma: prawdziwe listy dostępu,
katalog trzymany przez inny program, pythonw bez okna i polecenia z README. `closed` zamyka pliki przed tym kontem naprawdę, na każdym
systemie po jego myśli. Bez sieci i bez zmian w systemie."""
from __future__ import annotations

from contextlib import ExitStack, chdir, contextmanager, nullcontext, redirect_stderr, redirect_stdout
import ctypes
from ctypes import wintypes
import errno
import hashlib
import io
import itertools
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(Path(__file__).resolve().parent), str(ROOT / "tools"), str(ROOT)]

import gi_local_delivery as delivery  # noqa: E402
import test_claude_r42_wznowienie_renderer_20261221 as package  # noqa: E402
from gi_sources import coverage, live_check  # noqa: E402
from gi_sources.__main__ import main as gi_sources_main  # noqa: E402
from gi_sources.registry import DB_NAME  # noqa: E402
from gi_sources.store import SourceStore, replaces_database, utc_text  # noqa: E402
from runner import local_copies, local_runtime, local_windows  # noqa: E402
from runner.local_copies import LEDGER, CopyError, copies, restore, states  # noqa: E402
from runner.local_runtime import LocalRuntime, LocalRuntimeError, slot_for  # noqa: E402
from test_claude_backoff_host_20261219 import feed  # noqa: E402
from test_claude_review_sources_20261218 import reply  # noqa: E402
from test_claude_v51_kopie_lokalne_20261222 import SLOT, WINDOWS, Store, reading_the_medium  # noqa: E402

only_windows = unittest.skipUnless(WINDOWS, "tylko Windows")
folder_module = package.delivery


class Breaks(Store):
    """Komputer uśpiony albo wyłączony: po powrocie jedno pobranie tego, co należne, i wykaz kwadransów, które się nie odbyły."""

    def setUp(self):
        super().setUp()
        rare = feed("rzadkie", interval=6 * 3600)
        self.adapters[rare.source_id] = rare
        self.sender.on(r"/rzadkie$", reply({"items": [1]}))
        self.slot()

    def status(self):
        with mock.patch.object(local_runtime, "now_utc", self.clock.now):
            code, (report,) = self.cli("--data-dir", self.data, "status")
        self.assertEqual(code, 0)
        return report

    def test_after_a_break_the_due_work_is_done_once_and_every_missed_slot_is_listed(self):
        listed = []
        for hours, due in ((1, ["kopie-fixture"]), (24, ["kopie-fixture", "rzadkie"]), (7 * 24, ["kopie-fixture", "rzadkie"])):
            for asleep in (True, False):                             # uśpiony proces działa dalej, a wyłączony rusza od nowa
                with self.subTest(hours=hours, asleep=asleep):
                    first_missed = slot_for(self.clock.now()) + SLOT
                    before = self.runtime(self.data)
                    before.__enter__()
                    if not asleep:
                        before.__exit__(None, None, None)
                    self.clock.advance(hours * 3600)
                    current = slot_for(self.clock.now())
                    listed.append({"from": self.text(first_missed), "to": self.text(current), "cause": "NOT_RUNNING"})
                    self.assertEqual(self.status()["breaks"], listed)          # zanim harmonogram zdąży cokolwiek zrobić
                    asked = len(self.sender.calls)
                    runtime = before if asleep else self.runtime(self.data).__enter__()
                    try:
                        done, again = runtime.run_slot(), runtime.run_slot()
                    finally:
                        runtime.__exit__(None, None, None)
                    self.assertEqual((done["status"], done["missed_slots"], again["status"]), ("SUCCESS", hours * 4 - 1, "NOT_DUE"))
                    self.assertEqual(sorted(url.rsplit("/", 1)[1] for url in self.sender.calls[asked:]), due)
                    self.slot(count=24)                              # po sześciu godzinach pracy przerwy nie ma wśród ostatnich kwadransów
                    report = self.status()
                    self.assertEqual((sum(row["missed_slots"] for row in report["slots"]), report["breaks"]), (0, listed))

    @staticmethod
    def text(slot):
        return utc_text(local_runtime.datetime.fromtimestamp(slot, local_runtime.timezone.utc))

    def test_the_slot_that_has_just_begun_is_not_a_break(self):
        self.assertEqual(self.status()["breaks"], [])
        self.clock.advance(SLOT)
        self.assertEqual(self.status()["breaks"], [])
        self.clock.advance(SLOT)
        self.assertEqual([entry["cause"] for entry in self.status()["breaks"]], ["NOT_RUNNING"])

    def test_the_list_covers_a_month(self):
        self.clock.advance(100 * 86400)
        (entry,), current = self.status()["breaks"], slot_for(self.clock.now())
        self.assertEqual((entry["from"], entry["to"]), (self.text(current - 31 * 86400), self.text(current)))

    def test_a_lease_left_by_a_dead_process_expires_even_if_its_number_belongs_to_a_living_one(self):
        """Po restarcie komputera ten sam numer procesu ma już ktoś inny (tu: ten test). Blokada wygasa z czasem i o numer nie pyta."""
        with SourceStore(self.data / DB_NAME) as store:
            self.assertTrue(store.acquire_lease("scheduler", f"{os.getpid()}-przed-restartem", self.clock.now(), 1800))
        self.assertEqual([self.slot()["status"], self.slot()["status"]], ["BLOCKED", "SUCCESS"])


class Copies(Store):
    def test_status_checks_the_same_folder_when_its_path_is_relative(self):
        self.make()
        with chdir(self.base):
            self.assertEqual(states(self.data, self.folder.name), {self.names()[0]: "OK"})

    def test_restore_fills_an_existing_empty_directory(self):
        saved, target = self.make()["name"], self.base / "pusty"
        target.mkdir()
        self.assertEqual(restore(self.folder, target)["name"], saved)
        self.assertEqual(self.slot(target)["status"], "SUCCESS")

    def test_an_old_copy_that_cannot_be_removed_is_named_and_does_not_stop_the_new_ones(self):
        """Windows nie zmieni nazwy kopii otwartej w innym programie, a otwartej chwilę później nie usunie do końca. Na Linuksie odmawia
        system plików: zmiany nazwy (tu podstawiona odmowa, jak po chattr +i) albo usunięcia plików z kopii tylko do odczytu."""
        renamed = local_copies._rename
        for late in (False, True):
            with self.subTest(late=late):
                self.three_copies()
                oldest = copies(self.folder)[-1]
                reader = [open(oldest / DB_NAME, "rb")] if WINDOWS and not late else []

                def rename(source, target):
                    if source == oldest and not (WINDOWS or late):
                        raise PermissionError(errno.EPERM, "Operation not permitted")
                    renamed(source, target)
                    if source == oldest and WINDOWS:
                        reader.append(open(target / DB_NAME, "rb"))
                with nullcontext() if WINDOWS or not late else closed(oldest, readable=True), \
                        mock.patch.object(local_windows, "PATIENCE_SECONDS", 0.5), mock.patch.object(local_copies, "_rename", rename):
                    for _ in range(2):
                        self.slot()
                        code, told = self.copy(hours=0, keep=2)
                        self.assertEqual((code, told["copy"], told["not_removed"]), (1, "SAVED", [f".{oldest.name}.czesc" if late else oldest.name]))
                for stream in reader:
                    stream.close()
                self.slot()
                code, told = self.copy(hours=0, keep=2)
                self.assertEqual((code, "not_removed" in told, len(self.names()), list(self.folder.glob(".*"))), (0, False, 2, []))

    def test_every_old_copy_that_cannot_be_removed_is_named(self):
        self.three_copies()
        self.slot()
        self.make()
        old, renamed = self.names()[1:], local_copies._rename

        def rename(source, target):
            if source.name in old:
                raise PermissionError(errno.EACCES, "zajęty")
            renamed(source, target)
        self.slot()
        with mock.patch.object(local_copies, "_rename", rename):
            code, told = self.copy(hours=0, keep=2)
        self.assertEqual((code, told["copy"], told["not_removed"]), (1, "SAVED", old))
        self.assertEqual(self.names()[2:], old)

    def test_the_rest_of_an_interrupted_restore_vanishes_whatever_the_name_of_the_folder(self):
        """`[1]` w nazwie folderu (np. pobranego drugi raz) to nie wzorzec: znikają tylko resztki po tym folderze."""
        self.make()
        own, other = (self.base / f".dane {name}-0123456789abcdef.czesc" for name in ("[1]", "1"))
        for rest in (own, other):
            rest.mkdir()
        self.assertEqual(restore(self.folder, self.base / "dane [1]")["restore"], "RESTORED")
        self.assertEqual((own.exists(), other.exists()), (False, True))

    def test_a_rest_of_an_interrupted_restore_that_cannot_be_removed_is_named(self):
        self.make()
        rest = self.base / ".nowa-0123456789abcdef.czesc"
        rest.mkdir()
        (rest / DB_NAME).write_bytes(b"x")
        with open(rest / DB_NAME, "rb") if WINDOWS else closed(rest, readable=True):
            told = restore(self.folder, self.base / "nowa")
        self.assertEqual((told["restore"], told["not_removed"]), ("RESTORED", [rest.name]))

    def test_a_copy_whose_name_could_not_be_changed_is_not_saved(self):
        self.three_copies()
        self.slot()
        before = self.names()
        with mock.patch.object(local_copies, "_rename", side_effect=PermissionError(13, "zajęty")), self.assertRaises(PermissionError):
            self.make()
        self.assertEqual((self.names(), list(self.folder.glob(".*"))), (before, []))

    def test_a_network_share_is_given_to_sqlite_without_the_name_of_the_server(self):
        """`file://serwer/udział/…` SQLite odrzuca; ta sama ścieżka z pustą nazwą serwera to `file:////serwer/udział/…`."""
        class Share:
            @staticmethod
            def as_uri():
                return "file://serwer/kopie%20gi/gi-1/baza.sqlite3"
        with mock.patch.object(local_copies.sqlite3, "connect") as connect:
            local_copies._open(Share)
            local_copies._open(self.data / DB_NAME)
        given = [call.args[0] for call in connect.call_args_list]
        self.assertEqual(given, ["file:////serwer/kopie%20gi/gi-1/baza.sqlite3?mode=ro&immutable=1",
                                 (self.data / DB_NAME).as_uri() + "?mode=ro&immutable=1"])

    @only_windows
    def test_copies_on_a_network_share(self):
        share = Path(r"\\localhost\%s$" % self.folder.resolve().drive[0], *self.folder.resolve().parts[1:])
        if not os.path.isdir(share):
            self.skipTest("udział administracyjny niedostępny")
        for _ in range(3):
            self.slot()
            self.assertEqual(local_copies.make(self.data, share, hours=0, keep=2)["copy"], "SAVED")
        self.assertEqual(set(states(self.data, share).values()), {"OK"})
        self.assertEqual(restore(share, self.base / "z udziału")["restore"], "RESTORED")


class OutputFile(unittest.TestCase):
    """Astra R5, łatka 13: raport podany jako `--out` nigdy nie zastępuje bazy, jej pliku pomocniczego ani innej bazy SQLite."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="gi-raport-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.data, self.elsewhere = self.root / "dane", self.root / "inne"
        self.elsewhere.mkdir()
        self.db = self.data / DB_NAME
        with SourceStore(self.db, data_nature="TEST_FIXTURE") as store:
            store.ensure_source("fixture", 900)
        self.copy = self.elsewhere / "kopia sprzed roku.db"
        shutil.copyfile(self.db, self.copy)

    def files(self):
        return {str(path): hashlib.sha256(path.read_bytes()).hexdigest() for path in self.root.rglob("*") if path.is_file()}

    def write(self, command, target, data=None):
        """(kod wyjścia, komunikat). live_check bez sieci: nie wybrano żadnego źródła."""
        data = str(data or self.data)
        run = {"audit-export": lambda: gi_sources_main(["--data-dir", data, "audit-export", "--out", str(target)]),
               "coverage": lambda: coverage.main(["--data-dir", data, "--out", str(target)]),
               "live_check": lambda: live_check.main(["--out", str(target)])}[command]
        said = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(said), mock.patch.object(live_check, "build_adapters", dict):
            try:
                code = run()
            except SystemExit as refused:
                code = refused.code
        return code, said.getvalue()

    def refused(self, target, data=None, commands=("audit-export", "coverage", "live_check")):
        for command in commands:
            with self.subTest(command=command, target=str(target)):
                before = self.files()
                code, said = self.write(command, target, data)
                self.assertEqual(code, 2)
                self.assertIn("--out", said)
                self.assertEqual(self.files(), before)

    def link(self, make):
        try:
            make()
        except OSError as error:                                     # Windows: dowiązania symboliczne wymagają uprawnienia
            if not WINDOWS:
                raise
            self.skipTest("dowiązania niedostępne: %s" % error)

    def test_the_database_under_any_spelling_of_its_path(self):
        self.refused(self.db)
        self.refused(self.elsewhere / ".." / "dane" / DB_NAME)
        with chdir(self.data):
            self.refused(DB_NAME)
            self.refused(Path("..") / "dane" / DB_NAME)

    def test_side_files_whether_they_exist_or_not(self):
        for suffix in ("-wal", "-shm", "-journal"):
            self.refused(str(self.db) + suffix)
            self.refused(str(self.copy) + suffix)

    def test_side_files_of_a_database_in_use(self):
        with SourceStore(self.db) as store:                          # ostatnia zmiana jest na razie tylko w pliku -wal
            store.db.execute("PRAGMA wal_autocheckpoint=0")
            store.ensure_source("tylko w dzienniku", 900)
            wal = Path(str(self.db) + "-wal")
            kept = wal.read_bytes()
            self.assertTrue(kept)
            for target in (self.db, wal, str(self.db) + "-shm"):
                for command in ("audit-export", "coverage", "live_check"):
                    with self.subTest(command=command, target=str(target)):
                        self.assertEqual(self.write(command, target)[0], 2)
            self.assertEqual(wal.read_bytes(), kept)
            other = sqlite3.connect(self.db)                         # drugi program nadal widzi tę zmianę
            self.addCleanup(other.close)
            self.assertEqual(other.execute("SELECT count(*) FROM source_state").fetchone(), (2,))

    def test_a_symbolic_link_to_the_database_or_to_its_directory(self):
        self.link(lambda: (self.elsewhere / "raport.jsonl").symlink_to(self.db))
        self.link(lambda: (self.elsewhere / "skrót").symlink_to(self.data, target_is_directory=True))
        self.refused(self.elsewhere / "raport.jsonl")
        self.refused(self.elsewhere / "skrót" / DB_NAME)
        self.refused(self.elsewhere / "skrót" / (DB_NAME + "-wal"))
        self.refused(self.db, data=self.elsewhere / "skrót")

    def test_a_hard_link_to_the_database(self):
        os.link(self.db, self.elsewhere / "raport.jsonl")
        self.refused(self.elsewhere / "raport.jsonl")
        self.refused(self.elsewhere / "raport.jsonl-wal")

    def test_a_damaged_empty_or_missing_database_is_still_the_database(self):
        wal = Path(str(self.db) + "-wal")
        wal.write_bytes(b"ostatnie zmiany")
        os.link(wal, self.elsewhere / "dziennik.jsonl")
        os.link(self.db, self.elsewhere / "raport.jsonl")
        with mock.patch.dict(os.environ, {"GI_SOURCES_DATA_DIR": str(self.data)}):
            for content in (b"\0" * 100, b"", None):
                self.db.unlink() if content is None else self.db.write_bytes(content)
                for target in (self.db, wal, self.elsewhere / "dziennik.jsonl", *([] if content is None else [self.elsewhere / "raport.jsonl"])):
                    self.refused(target)

    def test_a_symbolic_link_to_the_journal(self):
        Path(str(self.db) + "-wal").write_bytes(b"ostatnie zmiany")
        self.link(lambda: (self.elsewhere / "raport.jsonl").symlink_to(str(self.db) + "-wal"))
        self.refused(self.elsewhere / "raport.jsonl")

    def test_another_database(self):
        self.refused(self.copy)

    def test_a_file_that_cannot_be_read_is_not_replaced(self):
        with mock.patch.object(Path, "open", side_effect=PermissionError):      # os.replace nie potrzebuje prawa do tego pliku
            self.assertTrue(replaces_database(self.copy, self.db))

    @only_windows
    def test_names_that_windows_treats_as_the_same_file(self):
        self.refused(str(self.db).upper())
        self.refused(str(self.db).upper() + "-WAL")
        self.refused(str(self.db).replace("\\", "/"))
        self.refused("\\\\?\\" + str(self.db))
        self.refused(str(self.db) + "::$DATA")
        Path(str(self.db) + "-wal").write_bytes(b"ostatnie zmiany")
        self.refused(str(self.db) + "-wal::$DATA")
        short = ctypes.create_unicode_buffer(1024)
        if ctypes.windll.kernel32.GetShortPathNameW(str(self.db), short, 1024) and short.value != str(self.db):
            self.refused(short.value)

    def test_ordinary_reports_are_written_and_replaced(self):
        for command in ("audit-export", "coverage", "live_check"):
            for name in ("raport.json", "notatki-wal", DB_NAME + ".jsonl", "nowa-journal"):
                for content in (None, b"wczorajszy raport"):
                    with self.subTest(command=command, name=name, content=content):
                        target = self.elsewhere / name
                        target.unlink(missing_ok=True)
                        if content is not None:
                            target.write_bytes(content)
                        code, said = self.write(command, target)
                        self.assertEqual((code, said), (1 if command == "live_check" else 0, ""))
                        self.assertNotEqual(target.read_bytes() if target.is_file() else None, content)


@only_windows
class OnTheMedium(unittest.TestCase):
    def test_the_system_is_told_to_write_through_and_to_read_without_its_memory(self):
        """Bez zaniku zasilania skutku tych dwóch próśb nie widać, więc sprawdzane jest, czy system je dostaje."""
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        asked = mock.Mock(**{name: mock.Mock(side_effect=getattr(kernel32, name)) for name in ("MoveFileExW", "CreateFileW")})
        with tempfile.TemporaryDirectory() as root, mock.patch.object(local_windows, "_library", lambda _name: asked):
            made, named = Path(root) / "robocza", Path(root) / "gotowa"
            made.write_bytes(b"x" * 5000)
            local_windows.move(made, named)
            self.assertEqual(local_windows.digest(named), hashlib.sha256(b"x" * 5000).hexdigest())
        self.assertEqual(asked.MoveFileExW.call_args.args[2], 0x8)                  # MOVEFILE_WRITE_THROUGH
        self.assertEqual(asked.CreateFileW.call_args.args[5], 0x20000000)           # FILE_FLAG_NO_BUFFERING


@only_windows
class HeldByAnotherProgram(unittest.TestCase):
    """Antywirus albo indeks czyta świeży plik, więc Windows przez chwilę nie pozwala zmienić nazwy jego katalogu."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.made = self.root / "robocza"
        self.made.mkdir()
        (self.made / "plik").write_bytes(b"x")

    def test_the_name_changes_as_soon_as_the_file_is_released(self):
        reader = open(self.made / "plik", "rb")
        with mock.patch.object(local_windows.time, "sleep", side_effect=lambda _seconds: reader.close()) as waited:
            local_windows.move(self.made, self.root / "gotowa")
        self.assertEqual(((self.root / "gotowa" / "plik").read_bytes(), waited.call_count), (b"x", 1))

    def test_waiting_is_limited(self):
        waited = []                                                  # suma czekania zamiast zegara
        with open(self.made / "plik", "rb"), mock.patch.object(local_windows.time, "sleep", waited.append), \
                mock.patch.object(local_windows.time, "monotonic", lambda: sum(waited)), self.assertRaises(PermissionError):
            local_windows.move(self.made, self.root / "gotowa")
        self.assertEqual((round(sum(waited)), self.made.is_dir()), (local_windows.PATIENCE_SECONDS, True))

    def test_an_existing_folder_is_never_replaced(self):
        (self.root / "gotowa").mkdir()
        with mock.patch.object(local_windows.time, "sleep") as waited, self.assertRaises(FileExistsError):
            local_windows.move(self.made, self.root / "gotowa")
        waited.assert_not_called()                                   # to nie chwilowa odmowa

    def test_the_folder_of_an_edition_waits_too(self):
        real, reader = os.rename, []

        def rename(source, target):
            if not reader:                                           # znacznik wydania właśnie zapisano; ktoś go czyta
                reader.append(open(Path(source) / folder_module.Folder.WRITER, "rb"))
            real(source, target)
        with mock.patch.object(os, "rename", rename), \
                mock.patch.object(folder_module.time, "sleep", side_effect=lambda _seconds: reader[0].close()) as waited:
            made = folder_module.Folder(self.root).mkdir("2027-01-15")
        self.assertEqual((made["appProperties"], waited.call_count), ({"sd_writer": "gi-delivery-v1"}, 1))


class Refused(unittest.TestCase):
    def test_a_refusal_is_final_at_once_where_nothing_else_holds_files(self):
        """Na Linuksie odmowa zmiany nazwy to brak praw, a nie chwilowo zajęty plik, więc czekanie tylko opóźniałoby błąd."""
        answers = [PermissionError("zajęty"), PermissionError("zajęty"), None]
        with mock.patch.object(folder_module.time, "sleep") as sleep:
            if WINDOWS:
                folder_module.patiently(mock.Mock(side_effect=answers))
            else:
                self.assertRaises(PermissionError, folder_module.patiently, mock.Mock(side_effect=answers))
        self.assertEqual(sleep.call_count, 2 if WINDOWS else 0)


ME, OTHER = (local_windows._sid(5, 21, 1, 2, 3, number) for number in (1001, 1002))
SYSTEM, ADMINISTRATORS = local_windows._sid(5, 18), local_windows._sid(5, 32, 544)
OWNER_RIGHTS, CREATOR_OWNER = local_windows._sid(3, 4), local_windows._sid(3, 0)
EVERYONE, USERS, AUTHENTICATED = local_windows._sid(1, 0), local_windows._sid(5, 32, 545), local_windows._sid(5, 11)
FULL, READ, INHERITED_BY_ALL, ONLY_INHERITED = 0x1F01FF, 0x1200A9, 0x03, 0x0B


def access_list(owner, *entries, missing=False):
    """Właściciel i lista dostępu w układzie, w jakim oddaje je Windows (SECURITY_DESCRIPTOR_RELATIVE)."""
    listed = b"".join(struct.pack("<BBHL", kind, flags, 8 + len(sid), mask) + sid for kind, flags, mask, sid in entries)
    listed = struct.pack("<BBHHH", 2, 0, 8 + len(listed), len(entries), 0) + listed
    head = struct.pack("<BBH4L", 1, 0, 0x8004, 20, 0, 0, 0 if missing else 20 + len(owner))
    return head + owner + (b"" if missing else listed)


def root_obeys_file_permissions(yes):
    """Root omija prawa plików dzięki CAP_DAC_OVERRIDE i CAP_DAC_READ_SEARCH (bity 1 i 2); bez nich chmod działa na niego jak na każdego."""
    libc, header, sets = ctypes.CDLL(None), (ctypes.c_uint32 * 2)(0x20080522, 0), (ctypes.c_uint32 * 6)()    # sets: czynne, dozwolone, dziedziczone
    assert libc.capget(header, sets) == 0
    sets[0] = sets[0] & ~6 if yes else sets[0] | sets[1] & 6
    assert libc.capset(header, sets) == 0


@contextmanager
def closed(*places, readable=False):
    """Na ten czas `places` są jak założone przez inne konto (poprzedni komputer, Windows od nowa): widać je w folderze, w którym leżą,
    ale system nie daje ich otworzyć. `readable`: daje czytać, a nie daje pisać."""
    if not WINDOWS:
        held = [(handle := os.open(place, os.O_RDONLY), os.fstat(handle).st_mode & 0o777) for place in places]
        try:
            for handle, _mode in held:
                os.fchmod(handle, 0o500 if readable else 0)
            if os.getuid() == 0:
                root_obeys_file_permissions(True)
            yield
        finally:
            if os.getuid() == 0:
                root_obeys_file_permissions(False)
            for handle, mode in held:
                os.fchmod(handle, mode)                              # także gdy w tym czasie zmieniła nazwę
                os.close(handle)
        return
    kernel32, advapi32 = (ctypes.WinDLL(name, use_last_error=True) for name in ("kernel32", "advapi32"))
    kernel32.CreateFileW.restype = wintypes.HANDLE
    me, held = local_windows._me(), []
    allowed = access_list(me, (0, INHERITED_BY_ALL, FULL, SYSTEM), *([(0, INHERITED_BY_ALL, READ, me)] if readable else []))
    try:
        for path in reversed([path for place in places for path in (place, *(() if readable else place.rglob("*")))]):   # katalog po plikach
            before = local_windows._access(path)                     # listę zmienia i potem przywraca uchwyt otwarty, póki wolno
            handle = wintypes.HANDLE(kernel32.CreateFileW(str(path), 0x60000, 7, None, 3, 0x02000000, None))      # READ_CONTROL | WRITE_DAC
            held.append((handle, before))
            local_windows._checked(advapi32.SetKernelObjectSecurity(handle, 4, allowed))
        yield
    finally:
        for handle, before in held:
            local_windows._checked(advapi32.SetKernelObjectSecurity(handle, 4, before))
            kernel32.CloseHandle(handle)


class AnotherAccount(Store):
    """Kopie, katalog danych i folder wydań (ten w r46) po zmianie komputera: brak prawa odczytu to nie uszkodzenie ani brak danych."""

    def once(self, *argv):
        with mock.patch.object(local_runtime, "LocalRuntime", lambda directory, **_: self.runtime(directory)):
            return self.cli("--data-dir", self.data, *argv, "once")

    def test_a_copy_closed_to_this_account_is_not_damaged_and_stops_copying_and_restoring(self):
        self.three_copies()
        self.slot()
        names, new, target = self.names(), self.base / "nowa", ("--copies-to", self.folder)
        for shut in (names[:1], names):                              # także jedna: nowsza nie może po cichu ustąpić starszej
            refusal = {"error": "LOCAL_COPY_NO_ACCESS", "copies": shut, "help": local_runtime.NO_ACCESS_HELP}
            with self.subTest(closed=len(shut)), closed(*(self.folder / name for name in shut)):
                self.assertEqual(self.cli("--data-dir", new, *target, "restore"), (1, [{"status": "FAILED", **refusal}]))
                code, (_, told) = self.once(*target, "--copy-hours", 0)
                self.assertEqual((code, told), (1, {"copy": "FAILED", **refusal}))
                code, (report,) = self.cli("--data-dir", self.data, *target, "status")
                self.assertEqual((code, report["copies"], report["help"]),
                                 (1, {name: "NO_ACCESS" if name in shut else "OK" for name in names}, local_runtime.NO_ACCESS_HELP))
                self.assertEqual(report["newest_copy"], {"name": names[0], "state": "NO_ACCESS"})        # a nie: nie ma dobrej
                self.assertNotIn("kept_copies", report)
                self.assertEqual((self.names(), list(self.folder.glob(".*")), new.exists()), (names, [], False))
        self.damage(self.folder / names[1])                          # naprawdę uszkodzona zostaje uszkodzona, także obok zamkniętej
        with closed(self.folder / names[0]):
            self.assertEqual(states(self.data, self.folder), {names[0]: "NO_ACCESS", names[1]: "DAMAGED", names[2]: "OK"})
        self.assertEqual((self.make()["copy"], restore(self.folder, new)["restore"]), ("SAVED", "RESTORED"))

    def test_a_copy_with_only_its_list_closed_is_not_damaged_either(self):
        self.make()
        self.slot()
        name, = self.names()
        with closed(self.folder / name / local_copies.MANIFEST):
            self.assertEqual(states(self.data, self.folder), {name: "NO_ACCESS"})
            for work in (self.make, lambda: restore(self.folder, self.base / "nowa")):
                with self.assertRaisesRegex(CopyError, "^LOCAL_COPY_NO_ACCESS$") as refused:
                    work()
                self.assertEqual(refused.exception.names, [name])
        self.assertEqual(states(self.data, self.folder), {name: "OK"})

    def test_a_copy_that_closes_in_the_middle_of_the_work_is_not_damaged(self):
        """Np. inny program otworzył ją na wyłączność. Zamyka się przy każdym kolejnym wywołaniu w module, na Windows przy co jedenastym."""
        self.three_copies()
        template, name, new = self.base / "wzor", self.names()[0], self.base / "nowa"
        shutil.copytree(self.folder, template)

        def closing_at(moment, work):
            seen = 0
            with ExitStack() as closing:
                def tracer(frame, event, _arg):
                    nonlocal seen
                    if event == "call" and frame.f_code.co_filename == local_copies.__file__:
                        seen += 1
                        if seen == moment:
                            closing.enter_context(closed(self.folder / name))
                sys.settrace(tracer)
                try:
                    told = work()
                    told = told.get("copy") or told.get("restore") or told[name], *told.get("damaged", ())
                except CopyError as error:
                    told = str(error), *error.names
                finally:
                    sys.settrace(None)
            return told, seen >= moment

        def answers(work):
            said, in_time = set(), True
            for moment in itertools.count(1, 11 if WINDOWS else 1):
                if not in_time:
                    return said
                shutil.rmtree(self.folder)
                shutil.copytree(template, self.folder)
                shutil.rmtree(new, ignore_errors=True)
                told, in_time = closing_at(moment, work)
                said.add(told)

        refused = ("LOCAL_COPY_NO_ACCESS", name)
        self.assertEqual(answers(self.make), {("CURRENT",), refused})
        self.slot()
        self.assertEqual(answers(lambda: self.make(keep=2)), {("SAVED",), refused})
        self.assertEqual(answers(lambda: restore(self.folder, new)), {("RESTORED",), refused})
        self.assertEqual(answers(lambda: states(self.data, self.folder)), {("OK",), ("NO_ACCESS",)})
        self.assertEqual(answers(lambda: states(self.base / "stracona", self.folder)), {("OK",), ("NO_ACCESS",), refused})

    def test_a_folder_of_copies_closed_to_this_account(self):
        self.three_copies()
        self.slot()
        with closed(self.folder):
            self.assertRaisesRegex(CopyError, "^LOCAL_COPY_NO_ACCESS$", self.make)
            code, (report,) = self.cli("--data-dir", self.data, "--copies-to", self.folder, "status")
            self.assertEqual((code, report["copies"], report["help"]), (1, {"error": "LOCAL_COPY_NO_ACCESS"}, local_runtime.NO_ACCESS_HELP))
        with closed(self.folder, readable=True), mock.patch.object(local_windows, "PATIENCE_SECONDS", 0):       # odmowa dopiero przy zapisie
            with mock.patch.object(os, "mkdir", side_effect=os.mkdir) as tried:
                self.assertRaisesRegex(CopyError, "^LOCAL_COPY_NO_ACCESS$", self.make)
            self.assertEqual(tried.call_count, 1)                    # mkdtemp w starszych wydaniach Pythona 3.13 próbowałoby na Windows bez końca
            self.assertRaisesRegex(CopyError, "^LOCAL_COPY_NO_ACCESS$", self.make, keep=2)                      # i przy usuwaniu starej
        self.assertEqual((len(self.names()), self.make()["copy"]), (3, "SAVED"))

    @staticmethod
    def refused(number=None):
        error = PermissionError(errno.EACCES, "odmowa albo nośnik")
        if number:
            error.winerror = number
        return error

    def test_a_medium_that_gives_back_no_bytes_is_damage_even_if_windows_calls_it_a_lack_of_permission(self):
        """Błąd odczytu sektora (CRC, 23) to w Pythonie na Windows także PermissionError. Taka kopia nie może zatrzymać odtwarzania."""
        self.assertEqual([number for number in (None, 5, 19, 23, 27, 30, 32) if local_copies.no_access(self.refused(number))], [None, 5, 32])
        self.assertFalse(local_copies.no_access(OSError(errno.EIO, "nośnik")))
        self.three_copies()
        newest = self.names()[0]

        def unreadable(path):
            if path.parent.name == newest:
                raise self.refused(23)
        with reading_the_medium(unreadable):
            self.assertEqual(states(self.data, self.folder)[newest], "DAMAGED")
            told = restore(self.folder, self.base / "nowa")
        self.assertEqual((told["restore"], told["damaged"]), ("RESTORED_FROM_OLDER_COPY", [newest]))

    @only_windows
    def test_windows_says_why_a_copy_does_not_open(self):
        """Kopia, którą ktoś akurat trzyma na wyłączność, jest dobra. Numer błędu podaje tylko reader(): open() go gubi."""
        self.make()
        name, = self.names()
        create = ctypes.WinDLL("kernel32").CreateFileW
        create.restype = wintypes.HANDLE
        held = wintypes.HANDLE(create(str(self.folder / name / DB_NAME), 0x80000000, 0, None, 3, 0, None))       # GENERIC_READ, tylko dla siebie
        self.assertEqual(states(self.data, self.folder), {name: "NO_ACCESS"})
        ctypes.windll.kernel32.CloseHandle(held)
        self.assertEqual(states(self.data, self.folder), {name: "OK"})
        for number, state in ((5, "NO_ACCESS"), (32, "NO_ACCESS"), (23, "DAMAGED")):
            with mock.patch.object(local_windows, "reader", side_effect=self.refused(number)):
                self.assertEqual(states(self.data, self.folder), {name: state})
        with closed(self.folder / name), self.assertRaises(PermissionError) as refused:
            local_windows.reader(self.folder / name / DB_NAME)
        self.assertEqual(refused.exception.winerror, 5)

    def test_a_data_directory_of_another_account_is_neither_missing_nor_started_anew(self):
        self.make()
        profile = self.base / "stary profil"
        with self.runtime(profile / "dane", initialize=True) as runtime:
            runtime.run_slot()
        refusal = {"status": "FAILED", "error": "LOCAL_RUNTIME_NO_ACCESS", "help": local_runtime.NO_ACCESS_HELP}
        for place, data in ((self.data, self.data), (profile, profile / "dane")):
            before = {path.name: path.read_bytes() for path in data.iterdir()}
            another = nullcontext() if WINDOWS else mock.patch.object(os, "geteuid", return_value=os.geteuid() + 1)
            with self.subTest(closed=place.name), closed(place), another:
                for command in (["status"], ["once"], ["--initialize", "once"], ["--copies-to", self.folder, "restore"]):
                    self.assertEqual(self.cli("--data-dir", data, *command), (1, [refusal]), command)
                name, = self.names()
                self.assertEqual(self.cli("--data-dir", data, "--copies-to", self.folder, "status"),
                                 (1, [{"slots": {"error": "LOCAL_RUNTIME_NO_ACCESS"}, "copies": {name: "STORE_UNREADABLE"},
                                       "newest_copy": {"name": name, "age_hours": 0.0, "limit_hours": 13, "state": "OK"},
                                       "help": local_runtime.NO_ACCESS_HELP}]))
            self.assertEqual({path.name: path.read_bytes() for path in data.iterdir()}, before)
        self.assertEqual(self.slot()["status"], "SUCCESS")
        with closed(profile, readable=True), self.assertRaisesRegex(CopyError, "^LOCAL_RUNTIME_NO_ACCESS$"):
            restore(self.folder, profile / "nowa")

    def test_the_advice_is_readable_and_the_readme_has_that_chapter(self):
        raw = io.BytesIO()
        with closed(self.data), mock.patch.object(sys, "stderr", io.TextIOWrapper(raw, encoding="cp1252")):     # jak potok na Windows
            self.assertEqual(local_runtime.main(["--data-dir", str(self.data), "status"]), 1)
            sys.stderr.flush()
            said = json.loads(raw.getvalue().decode("utf-8"))
        chapter = re.search("„(.+)”", said["help"])[1]
        self.assertIn(f"\n#### {chapter}\n", (ROOT / "README.md").read_text(encoding="utf-8"))

    @only_windows
    def test_the_commands_from_the_readme_give_the_access_back(self):
        """Kopie ze starego komputera: administrator ma do nich prawa tylko w swoim oknie, a program pracuje w zwykłym."""
        self.three_copies()
        names, new, target = self.names(), self.base / "nowa", {'"E:\\gi-kopie"': f"'{self.folder}'"}
        me = local_windows._me()
        me = "-".join(map(str, ("*S", me[0], int.from_bytes(me[2:8], "big"), *struct.unpack_from(f"<{me[1]}L", me, 8))))
        icacls(self.base, "/grant", me + ":(OI)(CI)F")               # sam dysk jest dostępny; kopie mają własne listy, więc ich to nie zmienia
        for copy in copies(self.folder):
            icacls(copy, "/setowner", "*S-1-5-19", "/T")             # LOCAL SERVICE jako konto z tamtego komputera
        with ordinary_window():
            code, (said,) = self.cli("--data-dir", new, "--copies-to", self.folder, "restore")
            self.assertEqual((code, said["error"], said["copies"]), (1, "LOCAL_COPY_NO_ACCESS", names))
        told = powershell(readme("icacls", {**target, "Start-Process powershell -Verb RunAs -ArgumentList": "Write-Output"}))
        self.assertEqual((told.count(str(self.folder)), told.count(me[1:]), "$" in told), (4, 2, False))   # podniesione okno nic nie liczy
        powershell(readme("icacls", {**target, **WITHOUT_ASKING}))
        with ordinary_window():
            self.assertEqual(restore(self.folder, new)["name"], names[0])
            self.assertEqual(self.slot(new)["status"], "SUCCESS")
            self.assertEqual(local_copies.make(new, self.folder, hours=0, keep=2)["copy"], "SAVED")
            self.assertEqual(set(states(new, self.folder).values()), {"OK"})
        command = readme("restore\n", {**target, ".venv\\Scripts\\python": f"& '{sys.executable}'", '"$HOME\\gi\\dane"': f"'{self.base / 'z README'}'"})
        self.assertEqual(json.loads(powershell(command))["restore"], "RESTORED")


@contextmanager
def ordinary_window():
    """Ta sama osoba w zwykłym oknie: przynależność do administratorów służy tam tylko do odmowy, a nowe pliki należą do niej samej."""
    advapi32, checked = ctypes.WinDLL("advapi32", use_last_error=True), local_windows._checked
    administrators, me = (ctypes.create_string_buffer(sid) for sid in (ADMINISTRATORS, local_windows._me()))
    whole, limited = wintypes.HANDLE(), wintypes.HANDLE()
    disabled, owner = (ctypes.c_void_p * 2)(ctypes.addressof(administrators)), ctypes.c_void_p(ctypes.addressof(me))
    checked(advapi32.OpenProcessToken(wintypes.HANDLE(-1), 0x8B, ctypes.byref(whole)))       # ASSIGN_PRIMARY, DUPLICATE, QUERY, ADJUST_DEFAULT
    checked(advapi32.CreateRestrictedToken(whole, 1, 1, disabled, 0, None, 0, None, ctypes.byref(limited)))              # 1: bez przywilejów
    checked(advapi32.SetTokenInformation(limited, 4, ctypes.byref(owner), ctypes.sizeof(owner)))                         # 4: właściciel nowych plików
    checked(advapi32.ImpersonateLoggedOnUser(limited))
    try:
        yield
    finally:
        checked(advapi32.RevertToSelf())
        for token in (limited, whole):
            ctypes.windll.kernel32.CloseHandle(token)


class AccessList(unittest.TestCase):
    """Odpowiednik „właściciel i chmod 700”: nikt poza mną, SYSTEM i administratorami."""
    mine = [(0, INHERITED_BY_ALL, FULL, sid) for sid in (SYSTEM, ADMINISTRATORS, ME)]

    def private(self, raw):
        return local_windows.only_mine(raw, ME)

    def test_only_the_owner_the_system_and_administrators(self):
        self.assertTrue(self.private(access_list(ME, *self.mine)))
        self.assertTrue(self.private(access_list(ADMINISTRATORS, *self.mine)))
        as_made_by_python = [(0, INHERITED_BY_ALL, FULL, sid) for sid in (SYSTEM, ADMINISTRATORS, OWNER_RIGHTS)]
        self.assertTrue(self.private(access_list(ME, *as_made_by_python, (0, ONLY_INHERITED, FULL, CREATOR_OWNER))))
        self.assertTrue(self.private(access_list(ME, (1, INHERITED_BY_ALL, FULL, EVERYONE), *self.mine)))      # zakaz niczego nie daje

    def test_anybody_else_makes_it_shared(self):
        for sid in (EVERYONE, USERS, AUTHENTICATED, OTHER):
            for flags in (0, INHERITED_BY_ALL, ONLY_INHERITED):      # także to, co dostaną dopiero nowe pliki
                with self.subTest(sid=sid.hex(), flags=flags):
                    self.assertFalse(self.private(access_list(ME, *self.mine, (0, flags, READ, sid))))
        self.assertFalse(self.private(access_list(OTHER, *self.mine)))

    def test_what_cannot_be_judged_is_not_private(self):
        self.assertFalse(self.private(access_list(ME, missing=True)))                          # brak listy: dostęp dla każdego
        self.assertFalse(self.private(access_list(ME, *self.mine, (9, 0, READ, ME))))          # wpis warunkowy


@only_windows
class PrivateDirectory(Store):
    def shared(self, name):
        folder = self.base / name
        folder.mkdir()
        icacls(folder, "/grant", "*S-1-1-0:(OI)(CI)R")
        return folder

    def test_the_directory_made_here_is_private_wherever_it_lies(self):
        made = self.shared("wspólny") / "dane"
        with self.runtime(made, initialize=True):
            pass
        self.assertTrue(all(local_windows.private(path) for path in (made, *made.iterdir())))
        plain = self.base / "wspólny" / "zwykły"
        plain.mkdir()                                                # zwykły katalog dziedziczy odczyt dla wszystkich
        with self.assertRaisesRegex(LocalRuntimeError, "DIRECTORY_NOT_PRIVATE"):
            self.runtime(plain, initialize=True).__enter__()
        self.assertEqual(list(plain.iterdir()), [])

    def test_a_store_moved_from_a_shared_folder_is_refused_until_its_access_list_is_repaired(self):
        """Przeniesiony plik zachowuje listę dostępu, a otwiera się go pełną ścieżką, więc sam prywatny katalog go nie chroni."""
        for name in (DB_NAME, LEDGER):
            with self.subTest(file=name):
                elsewhere = self.shared("pobrane " + name) / name
                shutil.copyfile(self.data / name, elsewhere)
                os.replace(elsewhere, self.data / name)
                with self.assertRaisesRegex(LocalRuntimeError, "DIRECTORY_NOT_PRIVATE"):
                    LocalRuntime.status(self.data)
                with self.assertRaisesRegex(LocalRuntimeError, "DIRECTORY_NOT_PRIVATE"):
                    self.runtime(self.data).__enter__()
                powershell(readme("icacls", {'"E:\\gi-kopie"': f"'{self.data}'", **WITHOUT_ASKING}))
                self.assertEqual(self.slot()["status"], "SUCCESS")

    def test_status_says_what_was_checked_and_what_was_not(self):
        code, (report,) = self.cli("--data-dir", self.data, "status")
        self.assertEqual((code, report["privacy"]), (0, {"access": "OWNER_AND_ADMINISTRATORS", "not_checked": ["CLOUD_SYNC", "DISK_ENCRYPTION"]}))


def icacls(path, *args):
    done = subprocess.run(["icacls", str(path), *args], capture_output=True, text=True, errors="replace")
    if done.returncode:
        raise AssertionError(done.stdout + done.stderr)


# Zgodę administratora daje człowiek, a wynik zostaje w osobnym oknie. Testy na Windows mają już prawa administratora.
WITHOUT_ASKING = {"-Verb RunAs": "-Wait -NoNewWindow", "-NoExit ": ""}


def readme(word, changes):
    """Blok PowerShell z README, w którym jest `word`: testy uruchamiają to, co skopiuje właściciel, poza podanymi zmianami."""
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    block, = (block for block in re.findall(r"```powershell\n(.*?)```", text, re.S) if word in block)
    for old, new in changes.items():
        if old not in block:
            raise AssertionError(f"w README nie ma już: {old}")
        block = block.replace(old, new)
    return block


def powershell(script):
    """Jak w zwykłym oknie Windows PowerShell. PowerShell 7, z którego CI uruchamia testy, zostawia procesom w PSModulePath katalogi
    swoich modułów, a tych Windows PowerShell nie wczyta."""
    environment = {name: value for name, value in os.environ.items() if name.upper() != "PSMODULEPATH"}
    with tempfile.TemporaryDirectory() as temp:
        path = Path(temp) / "polecenia.ps1"
        path.write_text("$ErrorActionPreference = 'Stop'\n" + script + "\nexit $LASTEXITCODE\n", encoding="utf-8-sig")
        done = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(path)],
                              capture_output=True, text=True, errors="replace", env=environment, cwd=ROOT)
    if done.returncode:
        raise AssertionError(done.stdout + done.stderr)
    return done.stdout


class CommandLine(unittest.TestCase):
    """Prawdziwe procesy `python -m runner.local_runtime`. Bieżący i następny kwadrans są już w dzienniku, więc nic nie jest pobierane."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.data, self.folder = self.base / "dane", self.base / "kopie"
        self.folder.mkdir()
        moment = local_runtime.now_utc()
        with LocalRuntime(self.data, initialize=True) as runtime, runtime.journal:
            for slot in (slot_for(moment), slot_for(moment) + SLOT):
                runtime.journal.execute("INSERT INTO slots VALUES(?,?,?,'SUCCESS',0,'{}',NULL)", (slot, utc_text(moment), utc_text(moment)))
        # Strona kodowa Windows bez polskich liter i martwe proxy: każda próba sieci skończyłaby się błędem.
        self.environment = {**os.environ, "PYTHONIOENCODING": "cp1252", "HTTPS_PROXY": "http://127.0.0.1:9", "HTTP_PROXY": "http://127.0.0.1:9"}

    def command(self, *args, python=sys.executable):
        return dict(args=[str(python), "-m", "runner.local_runtime", "--data-dir", str(self.data), *map(str, args)], cwd=ROOT, env=self.environment)

    def run_command(self, *args, **options):
        return subprocess.run(**self.command(*args, **options), capture_output=True, timeout=120)

    def test_one_writer_also_after_the_first_was_killed(self):
        first = subprocess.Popen(**self.command("--poll", "1", "watch"), stdout=subprocess.PIPE)
        try:
            self.assertEqual(json.loads(first.stdout.readline())["status"], "NOT_DUE")         # pracuje i ma blokadę
            second = self.run_command("once")
            self.assertEqual((second.returncode, json.loads(second.stderr)), (1, {"status": "FAILED", "error": "LOCAL_RUNTIME_ALREADY_RUNNING"}))
            self.assertEqual(self.run_command("status").returncode, 0)                         # odczyt stanu nie czeka
        finally:
            first.kill()                                             # jak „Zakończ zadanie” albo zamknięcie okna
            first.communicate()
        self.assertEqual((self.data / local_runtime.LOCK).stat().st_size, 0)                   # plik zostaje, ale o nikim nie mówi
        self.assertEqual(self.run_command("once").returncode, 0)

    def test_polish_text_survives_a_code_page_without_polish_letters(self):
        """Powód błędu przechodzi przez trzy procesy (narzędzie, dostawa, harmonogram) i wychodzi w UTF-8."""
        done = self.run_command("--deliver-to", self.base / "odłączony", "once")
        report = json.loads(done.stdout.decode("utf-8").splitlines()[0])
        self.assertEqual((done.returncode, report["delivery"]), (1, "FAILED"), done)
        self.assertRegex(report["error"], "wymagają przypiętego katalogu praw|Nie potwierdzono możliwości zapisu")
        self.assertEqual(self.last()["delivery"]["editions"], [report])

    def last(self):
        """Ostatnie wyniki kopii i dostawy według `status`."""
        done = self.run_command("status")
        self.assertEqual(done.returncode, 0, done)
        return json.loads(done.stdout.decode("utf-8")).get("last", {})

    @only_windows
    def test_without_a_window_the_work_is_the_same(self):
        """pythonw, jak w Harmonogramie zadań: nie ma okna ani gdzie pisać, a dostawa i kopia odbywają się tak samo. Wyniki ma `status`."""
        pythonw = Path(sys.executable).with_name("pythonw.exe")
        for deliver, expected in ((("--deliver-to", self.base / "odłączony"), 1), ((), 0)):
            done = subprocess.run(**self.command("--copies-to", self.folder, *deliver, "once", python=pythonw), timeout=120)
            self.assertEqual((done.returncode, len(copies(self.folder))), (expected, 1))
            last = self.last()
            self.assertEqual((last["copy"]["copy"], last["delivery"]["editions"][0]["delivery"]), ("SAVED" if deliver else "CURRENT", "FAILED"))

    @only_windows
    def test_the_task_from_the_readme(self):
        """Polecenie z README składa zadanie o opisanych ustawieniach. Zamiast rejestracji jest podgląd, więc w systemie nic nie zostaje."""
        show = """function Show-Task($TaskName, $Action, $Trigger, $Settings, [switch]$Force) {
    $z = New-ScheduledTask -Action $Action -Trigger $Trigger -Settings $Settings
    $a, $u = $z.Actions[0], $z.Settings
    ConvertTo-Json -Compress @($a.Execute, $a.WorkingDirectory, $a.Arguments, $z.Triggers[0].CimClass.CimClassName,
        [string]$z.Triggers[1].Repetition.Interval, $u.StartWhenAvailable, [int]$u.MultipleInstances, [string]$u.ExecutionTimeLimit,
        $u.DisallowStartIfOnBatteries, $u.StopIfGoingOnBatteries, [bool]$Force)
}
"""
        home, task = os.environ["USERPROFILE"], {"Register-ScheduledTask": "Show-Task"}
        slashes = {'gi-runner", ': 'gi-runner\\", ', 'dane", ': 'dane\\", ', 'gi-kopie" ': 'gi-kopie\\" '}      # tak podpowiada ścieżki klawisz Tab
        for changes in (task, {**task, **slashes}):
            report = json.loads(powershell(show + readme("Register-ScheduledTask", changes)))
            self.assertEqual(report, [
                home + r"\gi\gi-runner\.venv\Scripts\pythonw.exe", home + r"\gi\gi-runner",
                rf'-m runner.local_runtime --data-dir "{home}\gi\dane" --copies-to "E:\gi-kopie" watch',
                "MSFT_TaskLogonTrigger", "PT15M", True, 2, "PT0S", False, False, True])        # 2: IgnoreNew


class DeliveryTool(unittest.TestCase):
    def test_what_a_tool_says_is_read_whole_whatever_the_code_page(self):
        with tempfile.TemporaryDirectory() as root, mock.patch.dict(os.environ, {"PYTHONIOENCODING": "cp1252"}):
            tool = Path(root) / "pisze.py"
            tool.write_text("import sys\nprint('żółć ×')\nsys.exit('nie da się: ł' if sys.argv[1:] else 0)\n", encoding="utf-8")
            self.assertEqual(delivery.run_tool(root, tool).stdout, "żółć ×\n")
            with self.assertRaisesRegex(delivery.StepFailed, "nie da się: ł$"):
                delivery.run_tool(root, tool, "błąd")

    def test_help_is_readable_whatever_the_code_page(self):
        for words, tool in (("źródeł", ("tools/gi_source_rights.py",)), ("usage", ("-m", "gi_sources.portal_export")), ("usage", ("tools/gi_package_quality.py",))):
            done = subprocess.run([sys.executable, "-B", *tool, "--help"], cwd=ROOT, env={**os.environ, "PYTHONPATH": str(ROOT), "PYTHONIOENCODING": "cp1252"},
                                  capture_output=True, timeout=60)
            self.assertEqual((done.returncode, done.stderr), (0, b""), tool)
            self.assertIn(words, done.stdout.decode("utf-8"), tool)

    def test_a_tool_over_the_limit_is_stopped_and_its_private_files_vanish(self):
        with tempfile.TemporaryDirectory() as root:
            tool = Path(root) / "wolne.py"
            tool.write_text("import pathlib, sys, tempfile, time\npathlib.Path(tempfile.mkdtemp(), 'prywatna-kopia').write_text('x')\n"
                            "print('gotowe', flush=True)\nprint('gotowe', file=sys.stderr, flush=True)\ntime.sleep(60)\n", encoding="utf-8")
            started = time.monotonic()
            with mock.patch.object(delivery, "STEP_SECONDS", 5), self.assertRaisesRegex(delivery.StepFailed, "przekroczony limit 5 s"):
                with tempfile.TemporaryDirectory(dir=root) as temp:
                    delivery.run_tool(temp, tool)
            self.assertLess(time.monotonic() - started, 50)
            self.assertEqual([path.name for path in Path(root).iterdir()], [tool.name])


if __name__ == "__main__":
    unittest.main()
