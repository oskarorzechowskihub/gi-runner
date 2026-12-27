"""IND-008/010: codzienna dostawa z bazy lokalnego harmonogramu do prywatnego folderu, bez Actions, KV i Google Drive."""
from __future__ import annotations

from contextlib import closing, redirect_stdout
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(Path(__file__).resolve().parent), str(ROOT / "tools"), str(ROOT)]

import gi_local_delivery as local  # noqa: E402
import test_claude_r42_wznowienie_renderer_20261221 as fixture  # noqa: E402
from CloudGiWindow import CUTOFF, WARSAW, planned_window  # noqa: E402
from gi_sources.registry import DB_NAME, build_adapters  # noqa: E402
from gi_sources.runner import DEFERRED_STATUS, RunResult  # noqa: E402
from gi_sources.store import Record, SourceStore, utc_text  # noqa: E402
from runner import local_runtime  # noqa: E402
from runner.local_runtime import NO_ACCESS_HELP, LocalRuntime  # noqa: E402
from test_claude_v51_windows_20261222 import closed  # noqa: E402

delivery = fixture.delivery
DAY = fixture.DAY
FILES = ["GI_PAKIET.json", "GI_PAKIET.md", "MANIFEST.json", "REDAKCJA_READY.json"]
WINDOWS = os.name == "nt"


class Case(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "dostawy"
        self.root.mkdir(mode=0o700)

    def delivered(self):
        """Co przybyło w folderze dostaw poza blokadą, którą na Windows jest plik."""
        return [p.name for p in self.root.iterdir() if not (WINDOWS and p.name == delivery.Folder.LOCK)]


# Uruchamia narzędzie bez zmian, a za każdym razem, gdy system odmawia mu blokady folderu, pisze BUSY.
SAYING_WHEN_IT_WAITS = """import os, runpy, sys
if os.name == 'nt':
    import msvcrt as system
    name, refused = 'locking', PermissionError
else:
    import fcntl as system
    name, refused = 'flock', BlockingIOError
real = getattr(system, name)
def lock(handle, mode, *size):
    try:
        real(handle, mode | getattr(system, 'LOCK_NB', 0), *size)
    except refused:
        print('BUSY', flush=True)
        if os.name == 'nt':
            raise
        real(handle, mode)
setattr(system, name, lock)
sys.argv = sys.argv[1:]
sys.path.insert(0, os.path.dirname(sys.argv[0]))
runpy.run_path(sys.argv[0], run_name='__main__')
"""


class FolderInPlaceOfDrive(Case):
    """Ten sam kod dostawy co dla Drive, inny adapter: jednorazowy zapis, pokwitowanie na końcu, wznowienie po przerwaniu."""

    def setUp(self):
        super().setUp()
        self.package = delivery.recover_package(json.dumps(fixture.bundle()).encode(), DAY)
        self.parts = {**self.package, "REDAKCJA_READY.json": delivery.editorial_ticket(self.package, DAY)}
        self.source = self.root.parent / "pakiet"
        self.source.mkdir()
        for name, raw in self.package.items():
            (self.source / name).write_bytes(raw)
        self.target = self.root / DAY.isoformat()

    def command(self, *args):
        """Prawdziwe polecenie, jak na komputerze właściciela (w Actions pokwitowanie jest celowo krótsze); bez sieci i konta Google."""
        out = io.StringIO()
        clean = {k: v for k, v in os.environ.items() if k != "GITHUB_ACTIONS" and not k.startswith("GI_DRIVE")}
        with mock.patch.object(sys, "argv", ["Deliver-GiDrive.py", "--date", DAY.isoformat(), "--folder", str(self.root), *args]), \
                mock.patch.dict(os.environ, clean, clear=True), redirect_stdout(out), \
                mock.patch("socket.socket.connect", side_effect=AssertionError("bez sieci")):
            delivery.main()
        return json.loads(out.getvalue())

    def visible(self):
        return {p.name: p.read_bytes() for p in self.target.iterdir() if not p.name.startswith(".")}

    def test_complete_delivery_is_verified_and_repeatable(self):
        receipt = self.command("--package", str(self.source))
        self.assertEqual([f["name"] for f in receipt["files"]], FILES)
        self.assertTrue(all(f["created"] for f in receipt["files"]))
        self.assertEqual(self.visible(), self.parts)
        self.assertFalse([p.name for p in self.target.iterdir() if p.name.endswith(".czesc")])
        self.assertFalse(any(f["created"] for f in self.command("--check-existing")["files"]))
        generation = json.loads(self.parts["MANIFEST.json"])["gi_generation"]
        self.assertEqual(self.command("--verify-existing-generation", str(generation))["status"], "VERIFIED_EXISTING_DELIVERY")

    def test_interruption_at_any_write_resumes_to_the_same_bytes(self):
        write, cuts = delivery.Folder._write.__func__, 0
        for cut in range(1, 20):
            for when in ("przed zapisem", "po zapisie"):
                with self.subTest(cut=cut, when=when), tempfile.TemporaryDirectory() as temp:
                    self.root = Path(temp).resolve()
                    self.target = self.root / DAY.isoformat()
                    calls = 0

                    def broken(cls, path, data, replace=False):
                        nonlocal calls
                        calls += 1
                        if calls == cut and when == "przed zapisem":
                            raise KeyboardInterrupt
                        write(cls, path, data, replace)
                        if calls == cut:
                            raise KeyboardInterrupt
                    with mock.patch.object(delivery.Folder, "_write", classmethod(broken)):
                        try:
                            self.command("--package", str(self.source))
                        except KeyboardInterrupt:
                            cuts += 1
                            if "REDAKCJA_READY.json" in (self.visible() if self.target.exists() else {}):
                                self.assertEqual(self.visible(), self.parts)      # pokwitowanie tylko przy komplecie
                    self.command("--package", str(self.source))
                    self.assertEqual(self.visible(), self.parts)
        self.assertEqual(cuts, 2 * 9)       # znacznik folderu + 4 pliki, każdy z sumą; przerwane przed i po każdym zapisie

    def test_a_changed_file_is_reported_and_never_replaced(self):
        self.command("--package", str(self.source))
        (self.target / "GI_PAKIET.md").write_bytes(b"dopisek")
        for args in (("--check-existing",), ("--package", str(self.source))):
            with self.assertRaisesRegex(ValueError, "suma kontrolna"):
                self.command(*args)
        self.assertEqual((self.target / "GI_PAKIET.md").read_bytes(), b"dopisek")

    def test_foreign_folder_and_missing_disk_are_refused_without_a_trace(self):
        self.target.mkdir()
        (self.target / "notatka.txt").write_text("moje", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "innym obiegu"):
            self.command("--package", str(self.source))
        self.assertEqual(self.visible(), {"notatka.txt": b"moje"})
        self.root = self.root / "niepodlaczony"
        with self.assertRaisesRegex(ValueError, "Nie potwierdzono możliwości zapisu"):
            self.command("--package", str(self.source))
        self.assertFalse(self.root.exists())

    def test_a_second_delivery_waits_and_confirms_the_first(self):
        """Harmonogram i ręczne uruchomienie naraz, każde z innym pakietem: jeden komplet, oba bez błędu."""
        other = fixture.bundle()
        other["delivery_snapshot"]["gi_generation"] = 3
        other = delivery.recover_package(json.dumps(other).encode(), DAY)
        drive = delivery.Folder(self.root)
        command = [sys.executable, "-c", SAYING_WHEN_IT_WAITS, str(ROOT / "tools" / "Deliver-GiDrive.py"), "--date", DAY.isoformat(),
                   "--folder", str(self.root), "--package", str(self.source)]
        with drive.writing():
            second = subprocess.Popen(command, stdout=subprocess.PIPE, text=True, env={k: v for k, v in os.environ.items() if k != "GITHUB_ACTIONS"})
            self.addCleanup(second.kill)
            for _ in range(2 if WINDOWS else 1):                     # tam pyta co chwilę, a na Linuksie po odmowie czeka w systemie
                self.assertEqual(second.stdout.readline(), "BUSY\n")
            self.assertEqual((second.poll(), self.delivered()), (None, []))
            folder = delivery.destination(drive, DAY.isoformat(), create=True)
            delivery.deliver(drive, folder, other, delivery.editorial_ticket(other, DAY))
        receipt = json.loads(second.communicate(timeout=60)[0].replace("BUSY\n", ""))
        self.assertEqual((second.returncode, [f["created"] for f in receipt["files"]]), (0, [False] * 4))
        self.assertEqual(self.visible(), {**other, "REDAKCJA_READY.json": delivery.editorial_ticket(other, DAY)})

    def test_report_uses_the_package_that_won_the_race(self):
        """Pierwszy proces dostarczył wersję 2, gdy drugi budował wersję 3."""
        args = mock.Mock(folder=self.root, data_dir=self.root.parent / "data", rights_ledger=None)
        original = local.run_tool

        def run(temp, name, *argv, **kwargs):
            if name != "Build-CloudGiPackage.py":
                return original(temp, name, *argv, **kwargs)
            self.command("--package", str(self.source))
            candidate = fixture.bundle()
            candidate["delivery_snapshot"]["gi_generation"] = 3
            candidate["read_after_cutoff"] = True
            path = argv[argv.index("--out") + 1]
            path.mkdir()
            for filename, raw in delivery.recover_package(json.dumps(candidate).encode(), DAY).items():
                (path / filename).write_bytes(raw)

        with mock.patch.object(local, "run_tool", side_effect=run), \
                mock.patch.object(LocalRuntime, "answered", return_value=True), \
                mock.patch.object(LocalRuntime, "collecting", return_value=False), \
                mock.patch.object(local, "restored_before", return_value=None):
            report = local.deliver(args, DAY, DAY, str(self.root.parent))
        self.assertEqual(self.visible(), self.parts)
        self.assertEqual(report["delivery"], "DELIVERED")
        self.assertEqual(report["package_quality"]["gi_generation"], 2)
        self.assertNotIn("read_after_cutoff", report)

    def test_ticket_with_missing_or_wrong_writer_checksum_is_not_ready(self):
        self.command("--package", str(self.source))
        mark = self.target / ".REDAKCJA_READY.json.sha256"
        original = mark.read_bytes()
        for bad in (None, b"0" * 64):
            with self.subTest(missing=bad is None):
                if bad is None:
                    mark.unlink()
                else:
                    mark.write_bytes(bad)
                before = {p.name: p.read_bytes() for p in self.target.iterdir()}
                self.assertEqual(local.delivered_state(self.target), "DAMAGED")
                self.assertEqual(local.archive_gaps(self.root), {DAY.isoformat(): {"archive": "DAMAGED"}})
                for option in (("--check-existing",), ("--package", str(self.source)), ("--verify-existing-generation", "2")):
                    with self.assertRaisesRegex(ValueError, "suma kontrolna"):
                        self.command(*option)
                self.assertEqual({p.name: p.read_bytes() for p in self.target.iterdir()}, before)
        mark.write_bytes(original)
        self.assertEqual(local.delivered_state(self.target), "OK")
        self.assertFalse(any(f["created"] for f in self.command("--check-existing")["files"]))

    def test_invalid_ticket_stops_resume_before_rebuilding_a_missing_manifest(self):
        self.command("--package", str(self.source))
        (self.target / ".REDAKCJA_READY.json.sha256").unlink()
        for option in (("--check-existing",), ("--package", str(self.source))):
            with self.subTest(option=option[0]):
                (self.target / "MANIFEST.json").unlink(missing_ok=True)
                before = {p.name: p.read_bytes() for p in self.target.iterdir()}
                with self.assertRaisesRegex(ValueError, "suma kontrolna"):
                    self.command(*option)
                self.assertEqual({p.name: p.read_bytes() for p in self.target.iterdir()}, before)

    def test_a_refused_write_leaves_the_checksum_of_the_existing_file(self):
        self.command("--package", str(self.source))
        with self.assertRaises(FileExistsError):
            delivery.Folder(self.root).put(str(self.target), "GI_PAKIET.md", b"inny")
        self.assertFalse(any(f["created"] for f in self.command("--check-existing")["files"]))

    def test_disk_without_hard_links_keeps_the_same_rules(self):
        with mock.patch("os.link", side_effect=PermissionError("brak twardych dowiązań")):
            self.command("--package", str(self.source))
            self.assertEqual(self.visible(), self.parts)
            with self.assertRaises(FileExistsError):
                delivery.Folder._write(self.target / "MANIFEST.json", b"inny")
        self.assertEqual(self.visible(), self.parts)


OK = [RunResult("ec-press-corner", "OK")]
OFFLINE = [RunResult("ec-press-corner", "FAILED_SOURCE_UNAVAILABLE")]


def in_a_terminal():
    signal.signal(signal.SIGHUP, signal.SIG_DFL)        # środowisko testów może go ignorować, a to przechodzi na procesy potomne


def under_nohup():
    signal.signal(signal.SIGHUP, signal.SIG_IGN)


def stoppable(start):
    """Ustawienia procesu, który test zatrzyma sygnałem. Na Windows jest nim Ctrl+Break, a dostaje go cała grupa procesów, więc osobna."""
    return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if WINDOWS else {"preexec_fn": start}


WAIT = "for _ in range(1200):\n    time.sleep(0.05)\n"      # nie jedno długie sleep: dlaczego, mówi test_claude_ind008_sigterm_20261220.py


class FakeScheduler:
    """Zapisuje jeden komunikat, wykryty w podanej chwili; reszta (baza, rejestr kwadransów, blokada) jest prawdziwa."""
    results, moment, name = OK, None, "lokalny"

    def __init__(self, path, adapters, now):
        self.adapters = adapters

    def acquire(self, _store):
        return True

    def release(self, _store):
        pass

    def register(self, store):
        for sid, adapter in self.adapters.items():
            store.ensure_source(sid, adapter.schedule.interval_seconds)

    def run_due(self, store, deadline_seconds):
        adapter, at, sha, name = self.adapters["ec-press-corner"], utc_text(self.moment), "a" * 64, self.name
        if self.results == OK and store.record("press:" + name) is None:
            store.start_run(run_id=name, source_id=adapter.source_id, trigger="schedule", correlation_id="c", now=at, app_version="t",
                            parser_version=adapter.parser_version)
            url = "https://%s/%s" % (adapter.allowed_hosts[0], name)
            store.record_fetch(run_id=name, source_id=adapter.source_id, url=url, requested_at=at, attempt=1, status=200, outcome="OK",
                               byte_length=10, elapsed_ms=1, response_sha256=sha, etag=None, last_modified=None)
            store.put_record(Record("press:" + name, "press_release", adapter.source_id, name, {"institution": adapter.publisher}, sha,
                                    title="Komunikat " + name, occurred_at=at, published_at=at, document_url=url, status="komunikat"),
                             run_id=name, now=at, parser_version=adapter.parser_version, rights_ref=adapter.rights.ref)
            store.finish_run(name, now=at, status="OK", duration_ms=1, counters={}, error_code=None, error_detail=None, notes={})
            store.update_state_after_run(adapter.source_id, status="OK", now=at, success=True, changed=True, next_due_at=at, backoff_until=None)
        return self.results


@unittest.skipUnless(sys.platform in ("linux", "win32"), "lokalny harmonogram działa na Linuksie i Windows")
class FromLocalDatabase(Case):
    def setUp(self):
        super().setUp()
        self.data = self.root.parent / "dane"
        now = datetime.now(WARSAW)
        # 20:45 może wypaść w trakcie testu, a dostawa ma pytać o to samo ostatnie zamknięte wydanie co on.
        clock = mock.patch.object(local, "datetime", mock.Mock(wraps=datetime, now=lambda _zone: now))
        clock.start()
        self.addCleanup(clock.stop)
        self.edition = now.date() if now.time() > CUTOFF else now.date() - timedelta(days=1)
        self.cutoff = planned_window(self.edition)[1]

    def slot(self, moment, results=OK, name="lokalny", found=None):
        with mock.patch.multiple(FakeScheduler, moment=found or self.cutoff - timedelta(minutes=30), results=results, name=name), \
                LocalRuntime(self.data, initialize=True, now=lambda: moment.astimezone(timezone.utc),
                             scheduler_factory=FakeScheduler) as runtime:
            return runtime.run_slot()

    def deliveries(self):
        """Prawdziwe procesy narzędzi; martwe proxy: każda próba sieci skończyłaby się błędem. Przypięcie praw 13-22 XII osobno."""
        out, dead = io.StringIO(), {k: "http://127.0.0.1:9" for k in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy")}
        with mock.patch.object(local, "in_scope", return_value=False), mock.patch.dict(os.environ, dead), redirect_stdout(out):
            code = local.main(["--data-dir", str(self.data), "--folder", str(self.root)])
        return code, [json.loads(line) for line in out.getvalue().splitlines()]

    def deliver(self):
        code, (report,) = self.deliveries()
        return code, report

    def package(self, day=None):
        return json.loads((self.root / (day or self.edition).isoformat() / "GI_PAKIET.json").read_bytes())

    def ledger(self, sql, rows=((),)):
        with closing(sqlite3.connect(self.data / local_runtime.LEDGER)) as con, con:
            con.executemany(sql, rows)

    def test_from_the_scheduler_database_to_a_receipted_package(self):
        self.assertEqual(self.slot(self.cutoff - timedelta(minutes=11))["status"], "SUCCESS")
        self.ledger("UPDATE slots SET status='RUNNING', finished_at=NULL")
        working = local_runtime.process_lock(self.data)
        working.__enter__()
        code, report = self.deliver()
        self.assertEqual((code, report["delivery"]), (3, "WAITING"))      # przebieg zaczęty przed zamknięciem jeszcze trwa
        self.assertEqual(self.delivered(), [])
        working.__exit__(None, None, None)                                # harmonogram zginął: na przerwany przebieg nie ma co czekać
        code, report = self.deliver()
        self.assertEqual((code, report["delivery"], report["previous"]), (0, "DELIVERED", "NO_PREVIOUS_DELIVERY"), report)
        folder = self.root / self.edition.isoformat()
        package = json.loads((folder / "GI_PAKIET.json").read_bytes())
        self.assertEqual([e["title"] for e in package["events"]], ["Komunikat lokalny"])
        self.assertEqual(package["delivery_snapshot"]["gi_generation"], local_runtime.slot_for(self.cutoff - timedelta(minutes=30)) // 900)
        self.assertNotIn("read_after_cutoff", package)
        ticket = json.loads((folder / "REDAKCJA_READY.json").read_bytes())
        self.assertEqual((ticket["publication"], ticket["manifest_sha256"]),
                         ("HOLD", sha256((folder / "MANIFEST.json").read_bytes()).hexdigest()))
        before = {p.name: p.read_bytes() for p in folder.iterdir()}
        code, report = self.deliver()
        self.assertEqual((code, report["delivery"]), (0, "READY"))
        self.assertEqual({p.name: p.read_bytes() for p in folder.iterdir()}, before)

    def test_a_package_built_after_later_readings_says_so(self):
        """Pierwsza próba się nie udała, baza poszła dalej: te same wydarzenia, a o nowszym stanie terminów mówi pakiet."""
        self.slot(self.cutoff - timedelta(minutes=20))
        self.assertEqual(self.deliver()[1]["delivery"], "DELIVERED")
        first = self.package()
        later = self.cutoff + timedelta(minutes=20)
        self.slot(later, name="wieczorny", found=later)
        self.root = self.root.parent / "drugi"
        self.root.mkdir(mode=0o700)
        code, report = self.deliver()
        self.assertEqual((code, report["delivery"], report["read_after_cutoff"]), (0, "DELIVERED", utc_text(later)))
        second = self.package()
        for key in ("events", "cases", "edition_plan", "statistics", "dates_ahead", "source_gaps", "collection_breaks", "window"):
            self.assertEqual(first[key], second[key], key)
        self.assertEqual([e["title"] for e in second["events"]], ["Komunikat lokalny"])
        self.assertEqual([p["excluded"]["after_cutoff_next_edition"] for p in (first, second)], [0, 1])
        text = lambda root: (root / self.edition.isoformat() / "GI_PAKIET.md").read_text(encoding="utf-8")  # noqa: E731
        self.assertIn(utc_text(later), text(self.root).split("## Pakiet zbudowany po późniejszych odczytach")[1].split("##")[0])
        self.assertNotIn("późniejszych odczytach", text(self.root.parent / "dostawy"))

    def test_editions_from_before_a_break_are_delivered_from_the_first_one(self):
        """Folder pusty od początku pracy (np. dysk dołączono później), a potem komputer wyłączony przez zamknięcia: nic nie znika."""
        day, hour = timedelta(days=1), timedelta(hours=1)
        for back, name in ((2, "pierwszy"), (1, "przed-przerwa")):
            self.slot(self.cutoff - back * day - hour, name=name, found=self.cutoff - back * day - hour)
        code, (first, late, last) = self.deliveries()
        self.assertEqual([(r["edition"], r["delivery"], r.get("previous")) for r in (first, late)],
                         [((self.edition - 2 * day).isoformat(), "DELIVERED", "NO_PREVIOUS_DELIVERY"),
                          ((self.edition - day).isoformat(), "DELIVERED", "PREVIOUS_VERIFIED")])
        self.assertEqual((code, last), (3, {"edition": self.edition.isoformat(), "delivery": "EMPTY"}))
        self.assertEqual([[e["title"] for e in self.package(self.edition - n * day)["events"]] for n in (2, 1)],
                         [["Komunikat pierwszy"], ["Komunikat przed-przerwa"]])
        package = self.package(self.edition - day)
        self.assertEqual(package["changes_vs_previous"]["previous_date"], (self.edition - 2 * day).isoformat())
        self.assertEqual(package["collection_breaks"], late["collection_breaks"])
        self.assertEqual(package["collection_breaks"][-1]["to"], utc_text(self.cutoff - day))
        self.assertFalse((self.root / self.edition.isoformat()).exists())
        self.assertEqual(self.deliveries(), (3, [last]))                       # zaległe już pokwitowane

    def test_a_delivery_started_from_a_store_that_is_gone(self):
        """Komplet plików bez pokwitowania kończy się także z nową bazą, niepełny jest zgłaszany, a cudze pliki o nazwie daty pomijane."""
        whole, partial, foreign, note = (self.edition - timedelta(days=back) for back in (2, 3, 4, 5))
        earlier = self.cutoff - timedelta(days=2, hours=1)
        self.slot(earlier, found=earlier)
        self.assertEqual([r["delivery"] for r in self.deliveries()[1]], ["DELIVERED", "EMPTY"])
        for name in ("REDAKCJA_READY.json", ".REDAKCJA_READY.json.sha256"):
            (self.root / whole.isoformat() / name).unlink()
        delivery.Folder(self.root).mkdir(partial.isoformat())
        (self.root / foreign.isoformat()).mkdir()
        (self.root / note.isoformat()).write_text("notatka")
        shutil.rmtree(self.data)
        self.slot(self.cutoff - timedelta(hours=1))
        code, reports = self.deliveries()
        self.assertEqual((code, {r["edition"]: r["delivery"] for r in reports}),
                         (3, {partial.isoformat(): "UNFINISHED", whole.isoformat(): "READY", self.edition.isoformat(): "DELIVERED"}))
        self.assertTrue((self.root / whole.isoformat() / "REDAKCJA_READY.json").is_file())
        self.assertEqual([p.name for p in (self.root / partial.isoformat()).iterdir()], [local.WRITER])
        self.assertEqual((list((self.root / foreign.isoformat()).iterdir()), (self.root / note.isoformat()).read_text()), ([], "notatka"))

    def test_editions_and_folders_of_another_account_are_named_and_nothing_is_started_over(self):
        """Wydania z poprzedniego komputera: nie wiadomo, czy są gotowe, ale nowe powstaje obok nich; zamknięty folder to jeden wiersz."""
        day, hour = timedelta(days=1), timedelta(hours=1)
        for back, name in ((2, "pierwszy"), (1, "drugi"), (0, "nowy")):
            self.slot(self.cutoff - back * day - hour, name=name, found=self.cutoff - back * day - hour)
        old, last = [(self.edition - back * day).isoformat() for back in (2, 1)], self.edition.isoformat()
        self.assertEqual([r["delivery"] for r in self.deliveries()[1]], ["DELIVERED"] * 3)
        shutil.rmtree(self.root / last)
        with closed(*(self.root / name for name in old)):
            code, (new, refused) = self.deliveries()
            self.assertEqual((code, new["edition"], new["delivery"]), (1, last, "DELIVERED"))
            self.assertEqual(refused, {"delivery": "NO_ACCESS", "editions": old, "help": NO_ACCESS_HELP})
        with closed(self.root):
            self.assertEqual(self.deliveries(), (1, [{"delivery": "NO_ACCESS", "editions": [last], "help": NO_ACCESS_HELP}]))
        failed = {"edition": last, "delivery": "FAILED", "help": NO_ACCESS_HELP}
        with closed(self.data):
            self.assertEqual(self.deliveries(), (1, [{**failed, "error": "LOCAL_RUNTIME_NO_ACCESS"}]))
        said = "Deliver-GiDrive.py: PermissionError: [Errno 13] Permission denied: '.sd_lock'"
        with mock.patch.object(local, "run_tool", side_effect=local.StepFailed(said)):
            self.assertEqual(self.deliveries(), (1, [{**failed, "error": said}]))
        self.assertEqual(self.deliveries(), (0, [{"edition": last, "delivery": "READY"}]))

    def test_due_dates_ignore_calendar_typos_and_ordinary_files(self):
        day = datetime(2026, 12, 27).date()
        for name, folder in (("2026-02-30", True), ("2026-1x-20", True), ("2026-11-30", False)):
            with self.subTest(name=name):
                path = self.root / name
                if folder:
                    path.mkdir()
                else:
                    path.write_text("notatka", encoding="utf-8")
                try:
                    self.assertEqual(local.editions(self.root, day, day), [day])
                    self.assertEqual(local.editions(self.root, day, day - timedelta(days=1)), [day - timedelta(days=1), day])
                finally:
                    path.rmdir() if folder else path.unlink()

    def test_which_editions_are_due(self):
        day = datetime(2027, 1, 16).date()
        due = lambda first, last=day: [d.day for d in local.editions(self.root, last, first)]  # noqa: E731
        self.assertEqual(due(day), [16])
        self.assertEqual(due(day - timedelta(days=2)), [14, 15, 16])           # pusty folder: od pierwszego kwadransa rejestru
        (self.root / "2027-01-15").mkdir()                                     # dostawa urwana przed pokwitowaniem
        self.assertEqual(due(day), [15, 16])
        for name in ("2027-01-10", "2027-01-13", "2027-01-14"):
            (self.root / name).mkdir()
            (self.root / name / "REDAKCJA_READY.json").write_bytes(b"{}")
        self.assertEqual(due(day), [11, 12, 15, 16])
        self.assertEqual(len(due(day, day + timedelta(days=100))), local.LOOKBACK_DAYS + 1)
        self.root = self.root / "odlaczony"
        self.assertEqual(due(day - timedelta(days=9)), [16])                   # jeden błąd, nie po jednym na wydanie

    def test_breaks_in_collecting_are_listed_and_the_clock_change_is_not_one(self):
        self.slot(self.cutoff)
        for edition, slots in ((datetime(2027, 1, 16).date(), 96), (datetime(2027, 3, 28).date(), 92), (datetime(2026, 10, 25).date(), 100)):
            since, until = planned_window(edition)
            first = local_runtime.slot_for(since) + 900
            self.assertLessEqual(first + 900 * (slots - 1), until.timestamp())
            self.assertGreater(first + 900 * slots, until.timestamp())
            stamp = lambda index: utc_text(datetime.fromtimestamp(first + 900 * index, timezone.utc))  # noqa: E731

            def breaks(kinds):
                """Rejestr z jedną literą na kwadrans: O odpowiedź, F same błędy, I nic należnego, B zablokowany, . brak wiersza."""
                rows = {"O": ("SUCCESS", '{"OK": 1, "FAILED_SOURCE_FORMAT": 1}'), "F": ("FAILED", '{"FAILED_SOURCE_UNAVAILABLE": 2}'),
                        "I": ("IDLE", "{}"), "B": ("BLOCKED", "{}"), "D": ("PARTIAL", '{"%s": 3}' % DEFERRED_STATUS)}
                self.assertEqual(len(kinds), slots)
                self.ledger("DELETE FROM slots")
                self.ledger("INSERT INTO slots VALUES(?,'x','x',?,0,?,NULL)",
                            [(first + 900 * i, *rows[kind]) for i, kind in enumerate(kinds) if kind != "."])
                return [(b["from"], b["to"], b["cause"]) for b in LocalRuntime.breaks(self.data, since, until)]
            off, silent, end = "NOT_RUNNING", "NO_ANSWER", utc_text(until)
            self.assertEqual(breaks("O" * slots), [])
            self.assertEqual(breaks("I" * slots), [])                          # nic nie było należne: to nie przerwa
            for kind in ".BD":
                self.assertEqual(breaks(kind * slots), [(stamp(0), end, off)])
            self.assertEqual(breaks("O" * 10 + ".." + "O" * 8 + "." + "O" * (slots - 22) + "."),
                             [(stamp(10), stamp(12), off), (stamp(20), stamp(21), off), (stamp(slots - 1), end, off)])
            self.assertEqual(breaks("O" * 5 + "FFF" + "O" * (slots - 8)), [])   # pojedyncze źródła, nie sieć komputera
            self.assertEqual(breaks("O" * 5 + "FIIF" + "III" + "O" * (slots - 12)), [(stamp(5), stamp(12), silent)])
            self.assertEqual(breaks("O" * 5 + "FFFFF" + ".." + "FF" + "O" * (slots - 14)),
                             [(stamp(5), stamp(10), silent), (stamp(10), stamp(12), off)])

    def test_time_before_an_adopted_store_is_judged_by_its_own_runs(self):
        """Baza z historią i nowy rejestr: odczyty sprzed rejestru nie są przerwą w pracy komputera."""
        since, until = planned_window(self.edition)
        for hours in (20, 19):
            moment = self.cutoff - timedelta(hours=hours)
            self.slot(moment, name="h%d" % hours, found=moment)
        (self.data / local_runtime.LEDGER).unlink()
        self.slot(self.cutoff - timedelta(hours=1), name="po-przejeciu", found=self.cutoff - timedelta(hours=1))
        slots = {local_runtime.slot_for(self.cutoff - timedelta(hours=h)) for h in (20, 19, 1)}
        broken = [datetime.fromisoformat(b[k]).timestamp() for b in LocalRuntime.breaks(self.data, since, until) for k in ("from", "to")]
        self.assertEqual(broken, [local_runtime.slot_for(since) + 900, *sorted(x for slot in slots for x in (slot, slot + 900)), until.timestamp()])

    def test_a_problem_with_the_place_is_reported_in_one_line(self):
        self.slot(self.cutoff + timedelta(minutes=5))
        folder, self.root = self.root, ROOT / "tests"
        code, report = self.deliver()
        self.assertEqual((code, report["delivery"]), (1, "FAILED"))
        self.assertIn("poza repozytorium", report["error"])
        self.assertFalse((ROOT / "tests" / self.edition.isoformat()).exists())
        self.root = folder
        (self.data / local_runtime.LEDGER).write_bytes(b"uszkodzony rejestr" * 100)
        code, report = self.deliver()
        self.assertEqual((code, report["delivery"]), (1, "FAILED"), report)
        self.assertEqual(self.delivered(), [])

    def test_stopping_during_the_build_leaves_no_private_files(self):
        self.slot(self.cutoff - timedelta(minutes=20))
        self.slot(self.cutoff + timedelta(minutes=5))
        temp, build = self.root.parent / "tymczasowe", self.root.parent / "budowa.py"
        temp.mkdir()
        # Ctrl+Break dostaje na Windows także to narzędzie; kończy się sekundę później, więc już po obsłudze sygnału w dostawie.
        build.write_text("import signal, sys, tempfile, time\nfrom pathlib import Path\n"
                         "def stop(*_):\n    time.sleep(1)\n    sys.exit(1)\nsignal.signal(getattr(signal, 'SIGBREAK', signal.SIGTERM), stop)\n"
                         "Path(tempfile.mkdtemp(), 'prywatna-kopia').write_text('x')\n" + WAIT)
        # Drugi sygnał trafia w sam środek sprzątania: przy zatrzymaniu całej grupy procesów harmonogram przysyła go jeszcze raz.
        code = ("import shutil, signal, sys, gi_local_delivery as local; remove, tool = shutil.rmtree, local.run_tool\n"
                "def again(*args, **more):\n    signal.raise_signal(signal.SIGTERM)\n    remove(*args, **more)\n"
                "def run(temp, name, *args, **more):\n    return tool(temp, %r if name.startswith('Build') else name, *args, **more)\n"
                "shutil.rmtree, local.run_tool, local.in_scope = again, run, lambda day: False\n"
                "local.clean_up_when_stopped(); sys.exit(local.main(sys.argv[1:]))") % str(build)
        for stop, result in ((signal.CTRL_BREAK_EVENT, 149),) if WINDOWS else ((signal.SIGTERM, 143), (signal.SIGINT, 130), (signal.SIGHUP, 129)):
            process = subprocess.Popen([sys.executable, "-c", code, "--data-dir", str(self.data), "--folder", str(self.root)], **stoppable(in_a_terminal),
                                       env={**os.environ, "TMPDIR": str(temp), "PYTHONPATH": str(ROOT / "tools")}, stdout=subprocess.DEVNULL)
            self.addCleanup(process.kill)                 # gdyby sygnał nie dotarł
            while process.poll() is None and not list(temp.glob("*/*/prywatna-kopia")):
                time.sleep(0.005)
            process.send_signal(stop)
            self.assertEqual(process.wait(30), result)
            self.assertEqual(list(temp.iterdir()), [])
        self.assertEqual(self.deliver()[1]["delivery"], "DELIVERED")

    def test_a_refused_or_failed_slot_did_not_collect(self):
        with mock.patch.object(FakeScheduler, "acquire", return_value=False):
            self.assertEqual(self.slot(self.cutoff - timedelta(hours=2))["status"], "BLOCKED")
        with mock.patch.object(FakeScheduler, "register", side_effect=sqlite3.OperationalError("database or disk is full")):
            self.assertEqual(self.slot(self.cutoff - timedelta(hours=1))["status"], "FAILED")
        self.assertEqual([b["cause"] for b in LocalRuntime.breaks(self.data, *planned_window(self.edition))], ["NOT_RUNNING"])
        self.assertFalse(LocalRuntime.answered(self.data, *planned_window(self.edition)))

    def test_snapshot_never_contains_an_unfinished_write(self):
        self.slot(self.cutoff - timedelta(minutes=20))
        with closing(sqlite3.connect(self.data / DB_NAME, isolation_level=None)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("INSERT INTO voting_votes VALUES('v',1,'x',NULL,'y')")
            copy = self.root / "kopia.sqlite3"
            raw, read_at = LocalRuntime.snapshot(self.data)
            copy.write_bytes(raw)
            writer.execute("ROLLBACK")
        self.assertEqual(read_at, utc_text(self.cutoff - timedelta(minutes=30)))
        with closing(sqlite3.connect(copy)) as con:
            self.assertEqual(con.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(con.execute("SELECT count(*) FROM voting_votes").fetchone()[0], 0)
            self.assertEqual(con.execute("SELECT count(*) FROM records").fetchone()[0], 1)

    def test_approved_window_requires_the_pinned_catalog(self):
        self.slot(self.cutoff - timedelta(days=1, hours=1), name="wczoraj", found=self.cutoff - timedelta(days=1, hours=1))
        self.slot(self.cutoff - timedelta(minutes=20))
        out = io.StringIO()
        with mock.patch.object(local, "in_scope", return_value=True), redirect_stdout(out):
            code = local.main(["--data-dir", str(self.data), "--folder", str(self.root)])
        old, report = map(json.loads, out.getvalue().splitlines())
        self.assertEqual((code, report["delivery"], old["delivery"]), (1, "FAILED", "NO_RIGHTS_CATALOG"))
        self.assertIn("katalogu praw", report["error"])
        self.assertEqual(self.delivered(), [])
        out = io.StringIO()                       # zaległe wydanie z okna praw nie zasłania stanu dzisiejszego
        with mock.patch.object(local, "in_scope", side_effect=lambda day: day != self.edition), redirect_stdout(out):
            code = local.main(["--data-dir", str(self.data), "--folder", str(self.root)])
        self.assertEqual((code, [json.loads(line)["delivery"] for line in out.getvalue().splitlines()]), (3, ["NO_RIGHTS_CATALOG", "DELIVERED"]))


@unittest.skipUnless(sys.platform in ("linux", "win32"), "lokalny harmonogram działa na Linuksie i Windows")
class SchedulerDelivers(Case):
    def tool(self, text):
        path = self.root.parent / "narzedzie.py"
        path.write_text("import sys, time\n" + text, encoding="utf-8")
        return path

    def test_exit_code_reports_the_slot_and_the_delivery(self):
        for slot_status, delivery_code, expected in (("SUCCESS", 0, 0), ("SUCCESS", 3, 0), ("SUCCESS", 1, 1), ("FAILED", 0, 1)):
            with self.subTest(slot=slot_status, delivery=delivery_code):
                out = io.StringIO()
                with mock.patch.object(LocalRuntime, "run_slot", return_value={"slot": 1, "status": slot_status}), redirect_stdout(out), \
                        mock.patch.object(local_runtime, "DELIVERY_TOOL", self.tool("print(sys.argv[1:]); sys.exit(%d)" % delivery_code)):
                    code = local_runtime.main(["--data-dir", str(self.root / "dane"), "--initialize", "--deliver-to", str(self.root),
                                               "--rights-catalog", "k.json", "once"])
                self.assertEqual(code, expected)
                self.assertEqual(out.getvalue().splitlines()[0], str(["--data-dir", str(self.root / "dane"), "--folder", str(self.root),
                                                                      "--rights-catalog", "k.json"]))
        self.assertEqual(local_runtime.DELIVERY_TOOL, ROOT / "tools" / "gi_local_delivery.py")

    def test_status_shows_what_the_last_delivery_said(self):
        """Harmonogram bez okna nie ma gdzie tego wypisać. Rada przy braku dostępu stoi w `status` raz, na końcu."""
        failed = {"edition": "2027-01-13", "delivery": "FAILED", "error": "zażółć\u2028gęślą"}       # znak, na którym splitlines() dzieli wiersz
        closed_ones = {"delivery": "NO_ACCESS", "editions": ["2027-01-14"]}
        lines = "\n".join(json.dumps(line, ensure_ascii=False) for line in (failed, {**closed_ones, "help": NO_ACCESS_HELP}))
        for text, expected, advice in (("sys.stdout.buffer.write(%r); sys.exit(1)" % lines.encode(), [failed, closed_ones], NO_ACCESS_HELP),
                                       ("sys.exit(5)", [{"delivery": "FAILED", "error": "exit 5"}], None)):
            with mock.patch.object(LocalRuntime, "run_slot", return_value={"slot": 1, "status": "SUCCESS"}), \
                    mock.patch.object(local_runtime, "DELIVERY_TOOL", self.tool(text)), redirect_stdout(io.StringIO()) as out:
                local_runtime.main(["--data-dir", str(self.root / "dane"), "--initialize", "--deliver-to", str(self.root), "once"])
                out.truncate(0), out.seek(0)
                self.assertEqual(local_runtime.main(["--data-dir", str(self.root / "dane"), "status"]), 0)
            report = json.loads(out.getvalue())
            self.assertEqual((report["last"]["delivery"]["editions"], report.get("help")), (expected, advice))

    def test_the_delivery_goes_before_the_first_collection_after_the_closing(self):
        """Tylko wtedy pakiet powstaje z bazy z chwili zamknięcia: rano źródła mogły już skreślić termin podany wieczorem."""
        order, clock = [], [datetime(2027, 1, 14, 19, 50, tzinfo=timezone.utc)]

        class Slots(FakeScheduler):
            def run_due(self, store, deadline_seconds):
                order.append("pobranie %s" % clock[0].strftime("%d %H:%M"))
                return []

        def sleep(_seconds):
            clock[0] += timedelta(minutes=5) if len(order) < 4 else timedelta(hours=11)
            if len(order) > 5:
                raise local_runtime.StopRequested
        with mock.patch.object(LocalRuntime.__init__, "__kwdefaults__", {**LocalRuntime.__init__.__kwdefaults__, "now": lambda: clock[0],
                                                                        "scheduler_factory": Slots}), \
                mock.patch.object(local_runtime, "deliver", side_effect=lambda _args: order.append("dostawa %s" % clock[0].strftime("%d %H:%M")) or 0), \
                mock.patch.object(local_runtime.time, "sleep", side_effect=sleep), redirect_stdout(io.StringIO()):
            local_runtime.main(["--data-dir", str(self.root / "dane"), "--initialize", "--deliver-to", str(self.root), "watch"])
        self.assertEqual(order, ["dostawa 14 19:50", "pobranie 14 19:50", "dostawa 14 20:05", "pobranie 14 20:05",
                                 "dostawa 15 07:05", "pobranie 15 07:05"])

    def test_stopping_the_scheduler_lets_the_delivery_remove_its_private_files(self):
        copy, ready = self.root / "prywatna-kopia", self.root / "gotowe"      # Windows nie usunie kopii, dopóki narzędzie ją zapisuje
        tool = self.tool("import signal\nfrom pathlib import Path\ncopy, ready = Path(%r), Path(%r)\n" % (str(copy), str(ready)) +
                         "def stop(*_):\n    time.sleep(1)\n    copy.unlink()\n    sys.exit(143)\n"
                         "signal.signal(getattr(signal, 'SIGBREAK', signal.SIGTERM), stop)\ncopy.write_text('x')\nready.touch()\n" + WAIT)
        code = "import sys; from pathlib import Path; from runner import local_runtime as r; r.DELIVERY_TOOL = Path(sys.argv[1]); sys.exit(r.main(sys.argv[2:]))"
        for stop, start in ((signal.CTRL_BREAK_EVENT, None),) if WINDOWS else (
                (signal.SIGTERM, in_a_terminal), (signal.SIGHUP, in_a_terminal), (signal.SIGTERM, under_nohup)):
            process = subprocess.Popen([sys.executable, "-c", code, str(tool), "--data-dir", str(self.root / "dane"), "--initialize",
                                        "--deliver-to", str(self.root), "watch"], cwd=ROOT, stdout=subprocess.DEVNULL, **stoppable(start))
            self.addCleanup(process.kill)
            while process.poll() is None and not ready.exists():
                time.sleep(0.01)
            if not WINDOWS:
                ignored = int(re.search(r"SigIgn:\s*(\w+)", Path(f"/proc/{process.pid}/status").read_text())[1], 16) >> signal.SIGHUP - 1 & 1
                self.assertEqual(ignored, int(start is under_nohup))
            process.send_signal(stop)
            self.assertEqual((process.wait(30), copy.exists()), (0, False))
            ready.unlink()

    @unittest.skipIf(WINDOWS, "nohup i SIGHUP są na Linuksie; na Windows zamknięcie okna zabija proces")
    def test_under_nohup_the_delivery_outlives_the_terminal(self):
        code = "import signal, gi_local_delivery as local; local.clean_up_when_stopped(); print(signal.getsignal(signal.SIGHUP) == signal.SIG_IGN)"
        for start, expected in ((in_a_terminal, "False"), (under_nohup, "True")):
            done = subprocess.run([sys.executable, "-c", code], cwd=ROOT / "tools", preexec_fn=start, capture_output=True, text=True, check=True)
            self.assertEqual(done.stdout.strip(), expected)


if __name__ == "__main__":
    unittest.main()
