"""IND-008/010: codzienna dostawa z bazy lokalnego harmonogramu do prywatnego folderu, bez Actions, KV i Google Drive."""
from __future__ import annotations

from contextlib import closing, redirect_stdout
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import io
import json
import os
from pathlib import Path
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
from runner.local_runtime import LocalRuntime  # noqa: E402

delivery = fixture.delivery
DAY = fixture.DAY
FILES = ["GI_PAKIET.json", "GI_PAKIET.md", "MANIFEST.json", "REDAKCJA_READY.json"]


class Case(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "dostawy"
        self.root.mkdir(mode=0o700)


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
        command = [sys.executable, str(ROOT / "tools" / "Deliver-GiDrive.py"), "--date", DAY.isoformat(), "--folder", str(self.root),
                   "--package", str(self.source)]
        with drive.writing():
            second = subprocess.Popen(command, stdout=subprocess.PIPE, text=True, env={k: v for k, v in os.environ.items() if k != "GITHUB_ACTIONS"})
            with self.assertRaises(subprocess.TimeoutExpired):
                second.wait(3)
            self.assertEqual(list(self.root.iterdir()), [])
            folder = delivery.destination(drive, DAY.isoformat(), create=True)
            delivery.deliver(drive, folder, other, delivery.editorial_ticket(other, DAY))
        receipt = json.loads(second.communicate(timeout=60)[0])
        self.assertEqual((second.returncode, [f["created"] for f in receipt["files"]]), (0, [False] * 4))
        self.assertEqual(self.visible(), {**other, "REDAKCJA_READY.json": delivery.editorial_ticket(other, DAY)})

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


@unittest.skipUnless(sys.platform == "linux", "lokalny harmonogram działa na Linuksie")
class FromLocalDatabase(Case):
    def setUp(self):
        super().setUp()
        self.data = self.root.parent / "dane"
        now = datetime.now(WARSAW)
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

    def test_from_the_scheduler_database_to_a_receipted_package(self):
        self.slot(self.cutoff - timedelta(minutes=20))
        code, report = self.deliver()
        self.assertEqual((code, report["delivery"]), (3, "WAITING"))      # żaden przebieg po zamknięciu wydania
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertEqual(self.slot(self.cutoff + timedelta(minutes=5))["status"], "SUCCESS")
        code, report = self.deliver()
        self.assertEqual((code, report["delivery"], report["previous"]), (0, "DELIVERED", "NO_PREVIOUS_DELIVERY"), report)
        folder = self.root / self.edition.isoformat()
        package = json.loads((folder / "GI_PAKIET.json").read_bytes())
        self.assertEqual([e["title"] for e in package["events"]], ["Komunikat lokalny"])
        run = LocalRuntime.last_run(self.data)
        self.assertEqual(package["delivery_snapshot"]["gi_generation"], run["slot"] // 900)
        ticket = json.loads((folder / "REDAKCJA_READY.json").read_bytes())
        self.assertEqual((ticket["publication"], ticket["manifest_sha256"]),
                         ("HOLD", sha256((folder / "MANIFEST.json").read_bytes()).hexdigest()))
        before = {p.name: p.read_bytes() for p in folder.iterdir()}
        code, report = self.deliver()
        self.assertEqual((code, report["delivery"]), (0, "READY"))
        self.assertEqual({p.name: p.read_bytes() for p in folder.iterdir()}, before)

    def test_the_edition_is_what_was_known_at_the_cutoff(self):
        """Późniejsza budowa (sieć wróciła, przybyły dane) niesie to samo wydanie, więc nie ma na co czekać."""
        self.slot(self.cutoff - timedelta(minutes=20))
        self.assertEqual(self.slot(self.cutoff + timedelta(minutes=5), OFFLINE)["status"], "FAILED")
        code, report = self.deliver()
        self.assertEqual((code, report["delivery"]), (0, "DELIVERED"), report)
        first = self.package()
        self.slot(self.cutoff + timedelta(minutes=20), name="wieczorny", found=self.cutoff + timedelta(minutes=20))
        self.root = self.root.parent / "drugi"
        self.root.mkdir(mode=0o700)
        self.assertEqual(self.deliver()[1]["delivery"], "DELIVERED")
        later = self.package()
        for key in ("events", "cases", "edition_plan", "statistics", "dates_ahead", "source_gaps", "collection_breaks", "window"):
            self.assertEqual(first[key], later[key], key)
        self.assertEqual([e["title"] for e in later["events"]], ["Komunikat lokalny"])
        self.assertEqual([p["excluded"]["after_cutoff_next_edition"] for p in (first, later)], [0, 1])

    def test_an_edition_skipped_by_a_break_is_delivered_after_the_return(self):
        """Komputer wyłączony przez dwa zamknięcia: wydanie sprzed przerwy nie znika, a dzień bez pracy nie udaje dostawy."""
        day = timedelta(days=1)
        self.slot(self.cutoff - 2 * day - timedelta(hours=1), name="pierwszy", found=self.cutoff - 2 * day - timedelta(hours=1))
        self.slot(self.cutoff - 2 * day + timedelta(minutes=5), OFFLINE)
        with mock.patch.object(local, "editions", return_value=[self.edition - 2 * day]):
            self.assertEqual(self.deliver()[1]["delivery"], "DELIVERED")
        self.slot(self.cutoff - day - timedelta(hours=1), name="przed-przerwa", found=self.cutoff - day - timedelta(hours=1))
        self.slot(self.cutoff + timedelta(minutes=5), name="po-powrocie", found=self.cutoff + timedelta(minutes=5))
        code, (late, last) = self.deliveries()
        self.assertEqual((late["edition"], late["delivery"], late["previous"]), ((self.edition - day).isoformat(), "DELIVERED", "PREVIOUS_VERIFIED"))
        self.assertEqual((code, last), (3, {"edition": self.edition.isoformat(), "delivery": "EMPTY"}))
        package = self.package(self.edition - day)
        self.assertEqual([e["title"] for e in package["events"]], ["Komunikat przed-przerwa"])
        self.assertEqual(package["changes_vs_previous"]["previous_date"], (self.edition - 2 * day).isoformat())
        self.assertEqual(package["collection_breaks"], late["collection_breaks"])
        self.assertEqual(package["collection_breaks"][-1]["to"], utc_text(self.cutoff - day))
        self.assertFalse((self.root / self.edition.isoformat()).exists())
        self.assertEqual(self.deliveries(), (3, [last]))                       # zaległe już pokwitowane

    def test_which_editions_are_due(self):
        day = datetime(2027, 1, 16).date()
        self.assertEqual(local.editions(self.root, day), [day])                # pusty folder: od ostatniego zamkniętego
        (self.root / "2027-01-15").mkdir()                                     # pierwsza dostawa urwana przed pokwitowaniem
        self.assertEqual([d.day for d in local.editions(self.root, day)], [15, 16])
        for name in ("2027-01-10", "2027-01-13", "2027-01-14"):
            (self.root / name).mkdir()
            (self.root / name / "REDAKCJA_READY.json").write_bytes(b"{}")
        self.assertEqual([d.day for d in local.editions(self.root, day)], [11, 12, 15, 16])
        self.assertEqual(len(local.editions(self.root, day + timedelta(days=100))), local.LOOKBACK_DAYS + 1)

    def test_breaks_in_collecting_are_listed_and_the_clock_change_is_not_one(self):
        for edition, slots in ((datetime(2027, 1, 16).date(), 96), (datetime(2027, 3, 28).date(), 92), (datetime(2026, 10, 25).date(), 100)):
            since, until = planned_window(edition)
            first = local_runtime.slot_for(since) + 900
            rows = [{"slot": first + 900 * i, "finished_at": "x", "status": "SUCCESS", "counts": {"OK": 1}} for i in range(slots)]
            self.assertLessEqual(rows[-1]["slot"], until.timestamp())
            self.assertGreater(rows[-1]["slot"] + 900, until.timestamp())

            def breaks(kept):
                with mock.patch.object(LocalRuntime, "status", return_value=kept):
                    return [(b["from"], b["to"]) for b in LocalRuntime.breaks(self.data, since, until)]
            stamp = lambda index: utc_text(datetime.fromtimestamp(first + 900 * index, timezone.utc))  # noqa: E731
            self.assertEqual(breaks(rows), [])
            self.assertEqual(breaks([]), [(stamp(0), utc_text(until))])
            self.assertEqual(breaks(rows[:10] + rows[12:20] + rows[21:-1]),
                             [(stamp(10), stamp(12)), (stamp(20), stamp(21)), (stamp(slots - 1), utc_text(until))])
            idle = [{**row, "status": "IDLE", "counts": {}} for row in rows]
            self.assertEqual(breaks(idle), [])                                 # nic nie było należne: to nie przerwa
            self.assertEqual(breaks([{**row, "status": "BLOCKED", "counts": {}} for row in rows]), [(stamp(0), utc_text(until))])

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
        self.assertEqual(list(self.root.iterdir()), [])

    def test_stopping_during_the_build_leaves_no_private_files(self):
        self.slot(self.cutoff - timedelta(minutes=20))
        self.slot(self.cutoff + timedelta(minutes=5))
        temp = self.root.parent / "tymczasowe"
        temp.mkdir()
        code = ("import sys, gi_local_delivery as local; local.in_scope = lambda day: False; local.clean_up_when_stopped(); "
                "sys.exit(local.main(sys.argv[1:]))")
        process = subprocess.Popen([sys.executable, "-c", code, "--data-dir", str(self.data), "--folder", str(self.root)],
                                   env={**os.environ, "TMPDIR": str(temp), "PYTHONPATH": str(ROOT / "tools")}, stdout=subprocess.DEVNULL)
        while process.poll() is None and not list(temp.glob("*/*/" + DB_NAME)):  # kopia bazy w procesie budującym pakiet
            time.sleep(0.005)
        process.terminate()
        self.assertEqual(process.wait(60), 143)
        self.assertEqual(list(temp.iterdir()), [])
        self.assertEqual(self.deliver()[1]["delivery"], "DELIVERED")

    def test_only_a_run_that_read_the_sources_counts_as_current(self):
        after = self.cutoff + timedelta(minutes=5)
        for results, status, current in (([], "IDLE", True), ([RunResult("x", "FAILED_SOURCE_UNAVAILABLE")], "FAILED", True)):
            with self.subTest(status=status):
                self.assertEqual(self.slot(after, results)["status"], status)
                self.assertEqual(LocalRuntime.last_run(self.data)["status"], status)
            after += timedelta(minutes=15)
        with mock.patch.object(FakeScheduler, "acquire", return_value=False):
            self.assertEqual(self.slot(after)["status"], "BLOCKED")
        with mock.patch.object(FakeScheduler, "register", side_effect=sqlite3.OperationalError("database or disk is full")):
            self.assertEqual(self.slot(after + timedelta(minutes=15))["status"], "FAILED")
        self.assertEqual(LocalRuntime.last_run(self.data)["status"], "FAILED")
        self.assertEqual(LocalRuntime.last_run(self.data)["counts"], {"FAILED_SOURCE_UNAVAILABLE": 1})   # nie awaria zapisu

    def test_snapshot_never_contains_an_unfinished_write(self):
        self.slot(self.cutoff - timedelta(minutes=20))
        with closing(sqlite3.connect(self.data / DB_NAME, isolation_level=None)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("INSERT INTO voting_votes VALUES('v',1,'x',NULL,'y')")
            copy = self.root / "kopia.sqlite3"
            copy.write_bytes(LocalRuntime.snapshot(self.data))
            writer.execute("ROLLBACK")
        with closing(sqlite3.connect(copy)) as con:
            self.assertEqual(con.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(con.execute("SELECT count(*) FROM voting_votes").fetchone()[0], 0)
            self.assertEqual(con.execute("SELECT count(*) FROM records").fetchone()[0], 1)

    def test_approved_window_requires_the_pinned_catalog(self):
        self.slot(self.cutoff + timedelta(minutes=5))
        out = io.StringIO()
        with mock.patch.object(local, "in_scope", return_value=True), redirect_stdout(out):
            code = local.main(["--data-dir", str(self.data), "--folder", str(self.root)])
        report = json.loads(out.getvalue())
        self.assertEqual((code, report["delivery"]), (1, "FAILED"))
        self.assertIn("katalogu praw", report["error"])
        self.assertEqual(list(self.root.iterdir()), [])


@unittest.skipUnless(sys.platform == "linux", "lokalny harmonogram działa na Linuksie")
class SchedulerDelivers(Case):
    def once(self, slot_status, delivery_code):
        calls = []

        def run(command, **_kw):
            calls.append(command)
            return subprocess.CompletedProcess(command, delivery_code, stdout='{"delivery": "x"}\n')
        with mock.patch.object(LocalRuntime, "run_slot", return_value={"slot": 1, "status": slot_status}), \
                mock.patch.object(local_runtime.subprocess, "run", side_effect=run), redirect_stdout(io.StringIO()):
            code = local_runtime.main(["--data-dir", str(self.root / "dane"), "--initialize", "--deliver-to", str(self.root), "once"])
        return code, calls

    def test_exit_code_reports_the_slot_and_the_delivery(self):
        for slot_status, delivery_code, expected in (("SUCCESS", 0, 0), ("SUCCESS", 3, 0), ("SUCCESS", 1, 1), ("FAILED", 0, 1)):
            with self.subTest(slot=slot_status, delivery=delivery_code):
                code, calls = self.once(slot_status, delivery_code)
                self.assertEqual((code, len(calls)), (expected, 1))
                self.assertEqual(Path(calls[0][1]), ROOT / "tools" / "gi_local_delivery.py")
                self.assertEqual(calls[0][2:], ["--data-dir", str(self.root / "dane"), "--folder", str(self.root)])


if __name__ == "__main__":
    unittest.main()
