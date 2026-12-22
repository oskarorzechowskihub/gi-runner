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

    def test_disk_without_hard_links_keeps_the_same_rules(self):
        with mock.patch("os.link", side_effect=PermissionError("brak twardych dowiązań")):
            self.command("--package", str(self.source))
            self.assertEqual(self.visible(), self.parts)
            with self.assertRaises(FileExistsError):
                delivery.Folder._write(self.target / "MANIFEST.json", b"inny")
        self.assertEqual(self.visible(), self.parts)


class FakeScheduler:
    """Zapisuje jeden komunikat przed zamknięciem wydania; reszta (baza, rejestr kwadransów, blokada) jest prawdziwa."""
    results, moment = [RunResult("ec-press-corner", "OK", "r", None, {}, 1)], None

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
        adapter, at, sha = self.adapters["ec-press-corner"], utc_text(self.moment), "a" * 64
        if self.results and store.record("press:lokalny") is None:
            store.start_run(run_id="r", source_id=adapter.source_id, trigger="schedule", correlation_id="c", now=at, app_version="t",
                            parser_version=adapter.parser_version)
            url = "https://%s/lokalny" % adapter.allowed_hosts[0]
            store.record_fetch(run_id="r", source_id=adapter.source_id, url=url, requested_at=at, attempt=1, status=200, outcome="OK",
                               byte_length=10, elapsed_ms=1, response_sha256=sha, etag=None, last_modified=None)
            store.put_record(Record("press:lokalny", "press_release", adapter.source_id, "lokalny", {"institution": adapter.publisher}, sha,
                                    title="Komunikat z lokalnej bazy", occurred_at=at, published_at=at, document_url=url, status="komunikat"),
                             run_id="r", now=at, parser_version=adapter.parser_version, rights_ref=adapter.rights.ref)
            store.finish_run("r", now=at, status="OK", duration_ms=1, counters={}, error_code=None, error_detail=None, notes={})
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

    def slot(self, moment, results=FakeScheduler.results):
        with mock.patch.multiple(FakeScheduler, moment=self.cutoff - timedelta(minutes=30), results=results), \
                LocalRuntime(self.data, initialize=True, now=lambda: moment.astimezone(timezone.utc),
                             scheduler_factory=FakeScheduler) as runtime:
            return runtime.run_slot()

    def deliver(self, patient=True):
        """Prawdziwe procesy narzędzi; martwe proxy: każda próba sieci skończyłaby się błędem. Przypięcie praw 13-22 XII osobno."""
        out, dead = io.StringIO(), {k: "http://127.0.0.1:9" for k in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy")}
        with mock.patch.object(local, "in_scope", return_value=False), mock.patch.dict(os.environ, dead), redirect_stdout(out), \
                mock.patch.object(local, "patience_end", return_value=datetime.now(WARSAW) + timedelta(days=1 if patient else -1)):
            code = local.main(["--data-dir", str(self.data), "--folder", str(self.root)])
        return code, json.loads(out.getvalue())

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
        self.assertIn("Komunikat z lokalnej bazy", json.dumps(package, ensure_ascii=False))
        run = LocalRuntime.last_run(self.data)
        self.assertEqual(package["delivery_snapshot"]["gi_generation"], run["slot"] // 900)
        ticket = json.loads((folder / "REDAKCJA_READY.json").read_bytes())
        self.assertEqual((ticket["publication"], ticket["manifest_sha256"]),
                         ("HOLD", sha256((folder / "MANIFEST.json").read_bytes()).hexdigest()))
        before = {p.name: p.read_bytes() for p in folder.iterdir()}
        code, report = self.deliver()
        self.assertEqual((code, report["delivery"]), (0, "READY"))
        self.assertEqual({p.name: p.read_bytes() for p in folder.iterdir()}, before)

    def test_waits_for_the_network_and_the_backlog_but_not_past_the_morning(self):
        """Dostawy nie da się zastąpić, więc pierwszy kwadrans po przerwie w pracy komputera nie może jej zamknąć."""
        after = self.cutoff + timedelta(minutes=5)
        for name, results in (("bez sieci", [RunResult("x", "FAILED_SOURCE_UNAVAILABLE")]),
                              ("nadrabianie", [RunResult("x", "OK"), RunResult("y", DEFERRED_STATUS)])):
            with self.subTest(name=name):
                self.slot(after, results)
                self.assertEqual(self.deliver()[1]["delivery"], "WAITING")
                self.assertEqual(list(self.root.iterdir()), [])
            after += timedelta(minutes=15)
        self.slot(after, [RunResult("x", DEFERRED_STATUS)])                    # niczego nie przeczytano: nigdy
        with mock.patch.object(LocalRuntime, "status", return_value=LocalRuntime.status(self.data)[:1]):
            self.assertEqual(self.deliver(patient=False)[1]["delivery"], "WAITING")
        code, report = self.deliver(patient=False)                             # rano: to, co jest, z jawnymi brakami
        self.assertEqual((code, report["delivery"]), (0, "DELIVERED"), report)
        package = json.loads((self.root / self.edition.isoformat() / "GI_PAKIET.json").read_bytes())
        self.assertGreater(len(package["source_gaps"]), 0)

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

    def test_patience_ends_at_six_in_warsaw(self):
        self.assertEqual(local.patience_end(datetime(2026, 12, 23).date()).isoformat(), "2026-12-24T06:00:00+01:00")
        self.assertEqual(local.patience_end(datetime(2027, 7, 1).date()).isoformat(), "2027-07-02T06:00:00+02:00")

    def test_approved_window_requires_the_pinned_catalog(self):
        out = io.StringIO()
        with mock.patch.object(local, "in_scope", return_value=True), redirect_stdout(out):
            code = local.main(["--data-dir", str(self.data), "--folder", str(self.root)])
        self.assertEqual((code, json.loads(out.getvalue())["delivery"]), (1, "FAILED"))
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
