"""IND-008 na Windows: te same polecenia, stany, kody wyjścia i trwałość danych co na Linuksie.

Testy bez dopisku przechodzą na obu systemach. `only_windows` sprawdza to, czego na Linuksie nie ma: prawdziwe listy dostępu,
katalog trzymany przez inny program, pythonw bez okna i polecenia z README. Bez sieci i bez zmian w systemie."""
from __future__ import annotations

from contextlib import chdir
import json
import os
from pathlib import Path
import re
import shutil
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
from gi_sources.registry import DB_NAME  # noqa: E402
from gi_sources.store import SourceStore, utc_text  # noqa: E402
from runner import local_copies, local_runtime, local_windows  # noqa: E402
from runner.local_copies import LEDGER, copies, restore, states  # noqa: E402
from runner.local_runtime import LocalRuntime, LocalRuntimeError, slot_for  # noqa: E402
from test_claude_backoff_host_20261219 import feed  # noqa: E402
from test_claude_review_sources_20261218 import reply  # noqa: E402
from test_claude_v51_kopie_lokalne_20261222 import SLOT, WINDOWS, Store  # noqa: E402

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

    def test_an_old_copy_open_in_another_program_does_not_stop_the_new_ones(self):
        """Otwarty plik nie pozwala Windows zmienić nazwy kopii albo, jeśli ktoś otworzył go chwilę później, usunąć jej do końca."""
        renamed = local_copies._rename
        for late in (False, True):
            with self.subTest(late=late):
                self.three_copies()
                oldest = copies(self.folder)[-1]
                reader = [] if late else [open(oldest / DB_NAME, "rb")]

                def rename(source, target):
                    renamed(source, target)
                    if source == oldest and not reader:
                        reader.append(open(target / DB_NAME, "rb"))
                with mock.patch.object(local_windows, "PATIENCE_SECONDS", 0.5), mock.patch.object(local_copies, "_rename", rename):
                    for _ in range(2):
                        self.slot()
                        self.assertEqual(self.make(keep=2)["copy"], "SAVED")
                reader[0].close()
                self.slot()
                self.assertEqual((self.make(keep=2)["copy"], len(self.names())), ("SAVED", 2))
                self.assertEqual(list(self.folder.glob(".*")), [])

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
    def icacls(self, path, *args):
        subprocess.run(["icacls", str(path), *args], check=True, capture_output=True)

    def shared(self, name):
        folder = self.base / name
        folder.mkdir()
        self.icacls(folder, "/grant", "*S-1-1-0:(OI)(CI)R")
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
                powershell(readme("icacls", {'"$HOME\\gi\\dane"': f"'{self.data}'"}))
                self.assertEqual(self.slot()["status"], "SUCCESS")

    def test_status_says_what_was_checked_and_what_was_not(self):
        code, (report,) = self.cli("--data-dir", self.data, "status")
        self.assertEqual((code, report["privacy"]), (0, {"access": "OWNER_AND_ADMINISTRATORS", "not_checked": ["CLOUD_SYNC", "DISK_ENCRYPTION"]}))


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
                              capture_output=True, text=True, errors="replace", env=environment)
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

    @only_windows
    def test_without_a_window_the_work_is_the_same(self):
        """pythonw, jak w Harmonogramie zadań: nie ma okna ani gdzie pisać, a dostawa i kopia odbywają się tak samo."""
        pythonw = Path(sys.executable).with_name("pythonw.exe")
        for deliver, expected in ((("--deliver-to", self.base / "odłączony"), 1), ((), 0)):
            done = subprocess.run(**self.command("--copies-to", self.folder, *deliver, "once", python=pythonw), timeout=120)
            self.assertEqual((done.returncode, len(copies(self.folder))), (expected, 1))

    @only_windows
    def test_the_task_from_the_readme(self):
        """Polecenie z README składa zadanie o opisanych ustawieniach. Zamiast rejestracji jest podgląd, więc w systemie nic nie zostaje."""
        show = """function Show-Task($TaskName, $Action, $Trigger, $Settings) {
    $z = New-ScheduledTask -Action $Action -Trigger $Trigger -Settings $Settings
    $a, $u = $z.Actions[0], $z.Settings
    ConvertTo-Json -Compress @($a.Execute, $a.WorkingDirectory, $a.Arguments, $z.Triggers[0].CimClass.CimClassName,
        [string]$z.Triggers[1].Repetition.Interval, $u.StartWhenAvailable, [int]$u.MultipleInstances, [string]$u.ExecutionTimeLimit,
        $u.DisallowStartIfOnBatteries, $u.StopIfGoingOnBatteries)
}
"""
        report = json.loads(powershell(show + readme("Register-ScheduledTask", {"Register-ScheduledTask": "Show-Task"})))
        home = os.environ["USERPROFILE"]
        self.assertEqual(report, [
            home + r"\gi\gi-runner\.venv\Scripts\pythonw.exe", home + r"\gi\gi-runner",
            rf'-m runner.local_runtime --data-dir "{home}\gi\dane" --copies-to "E:\gi-kopie" watch',
            "MSFT_TaskLogonTrigger", "PT15M", True, 2, "PT0S", False, False])        # 2: IgnoreNew


class DeliveryTool(unittest.TestCase):
    def test_what_a_tool_says_is_read_whole_whatever_the_code_page(self):
        with tempfile.TemporaryDirectory() as root, mock.patch.dict(os.environ, {"PYTHONIOENCODING": "cp1252"}):
            tool = Path(root) / "pisze.py"
            tool.write_text("import sys\nprint('żółć ×')\nsys.exit('nie da się: ł' if sys.argv[1:] else 0)\n", encoding="utf-8")
            self.assertEqual(delivery.run_tool(root, tool).stdout, "żółć ×\n")
            with self.assertRaisesRegex(delivery.StepFailed, "nie da się: ł$"):
                delivery.run_tool(root, tool, "błąd")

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
