"""V51 R32 (następca K): dostawa zamkniętego wydania z bazy odtworzonej z kopii sprzed jego zamknięcia.

Przyczyna (POTWIERDZONE, narzedzia_r30/proba_r30_produkt.py P1): po `local_runtime restore` z kopii zrobionej przed zamknięciem
wydania baza nie ma odczytów z czasu między kopią a odtworzeniem (na pierwotnym komputerze były). tools/gi_local_delivery.py budował
z niej pakiet i oznaczał go DELIVERED (kod 0) — 1 z 2 komunikatów — a następna próba mówiła READY, choć pakiet nigdy nie był pełny.
Oczekiwanie (dane TEST/SYNTHETIC, prawdziwe procesy narzędzi, bez sieci):
- takie wydanie: RESTORE_UNCONFIRMED (kod 3), nic nie zapisane w folderze dostaw, nazwa kopii w raporcie i w `status`;
- oryginalny folder wydania przywrócony z własnej kopii (w całości, jak każe README) jest potwierdzany: READY z kompletem komunikatów;
- kopia z kwadransa po zamknięciu wydania obejmuje całe okno: zwykłe DELIVERED, powtórka READY (bez zmian);
- ograniczenie: kopia sprzed zamknięcia daje RESTORE_UNCONFIRMED także wtedy, gdy pierwotny komputer potem nie pracował (tego odtworzona
  baza nie wie) — decyzja właściciela (HOLD).
"""
from __future__ import annotations

from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(Path(__file__).resolve().parent), str(ROOT / "tools"), str(ROOT)]

import gi_local_delivery as local  # noqa: E402
from CloudGiWindow import CUTOFF, WARSAW, planned_window  # noqa: E402
from runner import local_copies, local_runtime  # noqa: E402
from runner.local_copies import make  # noqa: E402
from runner.local_runtime import LocalRuntime  # noqa: E402
from test_claude_r46_dostawa_lokalna_20261222 import OK, FakeScheduler  # noqa: E402

DEAD = {k: "http://127.0.0.1:9" for k in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy")}


@unittest.skipUnless(sys.platform in ("linux", "win32"), "lokalny harmonogram działa na Linuksie i Windows")
class DeliveryAfterRestore(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        for name in ("A", "B"):
            (self.base / name).mkdir(mode=0o700)
            (self.base / name / "dostawy").mkdir(mode=0o700)
        (self.base / "kopie").mkdir(mode=0o700)
        now = datetime.now(WARSAW)
        clock = mock.patch.object(local, "datetime", mock.Mock(wraps=datetime, now=lambda _zone: now))
        clock.start()
        self.addCleanup(clock.stop)
        self.edition = now.date() if now.time() > CUTOFF else now.date() - timedelta(days=1)
        self.cutoff = planned_window(self.edition)[1]

    def slot(self, data, hours_before_cutoff, name):
        moment = self.cutoff - timedelta(hours=hours_before_cutoff)
        with mock.patch.multiple(FakeScheduler, moment=moment, results=OK, name=name), \
                LocalRuntime(data, initialize=True, now=lambda: moment.astimezone(timezone.utc), scheduler_factory=FakeScheduler) as rt:
            return rt.run_slot()["status"]

    def deliver(self, data, folder):
        out = io.StringIO()
        with mock.patch.object(local, "in_scope", return_value=False), mock.patch.dict(os.environ, DEAD), redirect_stdout(out):
            code = local.main(["--data-dir", str(data), "--folder", str(folder)])
        return code, [json.loads(line) for line in out.getvalue().splitlines()]

    def restore(self, target):
        with redirect_stdout(io.StringIO()):
            return local_runtime.main(["--data-dir", str(target), "--copies-to", str(self.base / "kopie"), "restore"])

    def titles(self, folder):
        return sorted(e["title"] for e in json.loads((folder / self.edition.isoformat() / "GI_PAKIET.json").read_bytes())["events"])

    def original(self, copy_after_second):
        A = self.base / "A" / "dane"
        self.assertEqual(self.slot(A, 5, "r32-1"), "SUCCESS")
        if not copy_after_second:
            self.assertEqual(make(A, self.base / "kopie", hours=0, keep=2)["copy"], "SAVED")    # kopia sprzed zamknięcia
        self.assertEqual(self.slot(A, 2, "r32-2"), "SUCCESS")
        code, reports = self.deliver(A, self.base / "A" / "dostawy")
        self.assertEqual((code, reports[-1]["delivery"]), (0, "DELIVERED"), reports)
        self.assertEqual(self.titles(self.base / "A" / "dostawy"), ["Komunikat r32-1", "Komunikat r32-2"])
        if copy_after_second:                                                     # pierwszy kwadrans po zamknięciu, potem kopia
            self.assertEqual(self.slot(A, -0.25, "r32-3"), "SUCCESS")
            self.assertEqual(make(A, self.base / "kopie", hours=0, keep=2)["copy"], "SAVED")

    def test_a_closed_edition_is_not_delivered_as_complete_from_an_earlier_copy(self):
        self.original(copy_after_second=False)
        B = self.base / "B" / "dane"
        self.assertEqual(self.restore(B), 0)
        code, reports = self.deliver(B, self.base / "B" / "dostawy")
        report = reports[-1]
        self.assertNotEqual(report["delivery"], "DELIVERED", report)                  # przed poprawką: DELIVERED, 1 z 2 komunikatów
        self.assertEqual((code, report["delivery"], report["edition"]), (3, "RESTORE_UNCONFIRMED", self.edition.isoformat()))
        self.assertTrue(report["restored_copy"].startswith("gi-"))
        self.assertFalse((self.base / "B" / "dostawy" / self.edition.isoformat()).exists())
        self.assertEqual(LocalRuntime.last_results(B)["restore"]["name"], report["restored_copy"])
        code, reports = self.deliver(B, self.base / "B" / "dostawy")                     # ponowienie nie zmienia oceny
        self.assertEqual((code, reports[-1]["delivery"]), (3, "RESTORE_UNCONFIRMED"))

    def test_the_original_package_from_own_copy_is_confirmed(self):
        self.original(copy_after_second=False)
        B = self.base / "B" / "dane"
        self.restore(B)
        source = self.base / "A" / "dostawy" / self.edition.isoformat()          # folder wydania z własnej kopii, z ukrytymi plikami (README)
        shutil.copytree(source, self.base / "B" / "dostawy" / self.edition.isoformat())
        code, reports = self.deliver(B, self.base / "B" / "dostawy")
        self.assertEqual((code, reports[-1]["delivery"]), (0, "READY"), reports)
        self.assertEqual(self.titles(self.base / "B" / "dostawy"), ["Komunikat r32-1", "Komunikat r32-2"])

    def test_a_copy_from_after_the_closing_delivers_as_usual(self):
        self.original(copy_after_second=True)
        B = self.base / "B" / "dane"
        self.restore(B)
        code, reports = self.deliver(B, self.base / "B" / "dostawy")
        self.assertEqual((code, reports[-1]["delivery"]), (0, "DELIVERED"), reports)
        self.assertEqual(self.titles(self.base / "B" / "dostawy"), ["Komunikat r32-1", "Komunikat r32-2"])
        code, reports = self.deliver(B, self.base / "B" / "dostawy")
        self.assertEqual((code, reports[-1]["delivery"]), (0, "READY"))

    def test_a_second_restore_does_not_hide_the_first(self):
        self.original(copy_after_second=False)
        B, C = self.base / "B" / "dane", self.base / "C" / "dane"
        self.restore(B)
        first = LocalRuntime.last_results(B)["restore"]
        self.assertEqual(self.slot(B, -0.25, "r32-3"), "SUCCESS")                 # B pracuje dalej i robi własną kopię, już po zamknięciu
        self.assertEqual(make(B, self.base / "kopie", hours=0, keep=2)["copy"], "SAVED")
        (C.parent / "dostawy").mkdir(parents=True, mode=0o700)
        self.assertEqual(self.restore(C), 0)
        code, reports = self.deliver(C, C.parent / "dostawy")                    # przed poprawką: DELIVERED, 1 z 2 komunikatów
        self.assertEqual((code, reports[-1]["delivery"], reports[-1]["restored_copy"]), (3, "RESTORE_UNCONFIRMED", first["name"]))
        self.assertFalse((C.parent / "dostawy" / self.edition.isoformat()).exists())

    def test_there_is_no_restored_store_without_its_note(self):
        self.original(copy_after_second=False)
        B = self.base / "B" / "dane"
        with mock.patch.object(local_copies, "_note_restore", side_effect=sqlite3.OperationalError("database or disk is full")):
            self.assertNotEqual(self.restore(B), 0)
        self.assertEqual([path.name for path in B.parent.iterdir()], ["dostawy"])   # ani bazy, ani niedokończonego katalogu
        with mock.patch.object(local_runtime, "remember"):                        # proces przerwany zaraz po odtworzeniu
            self.assertEqual(self.restore(B), 0)
        code, reports = self.deliver(B, self.base / "B" / "dostawy")
        self.assertEqual((code, reports[-1]["delivery"]), (3, "RESTORE_UNCONFIRMED"), reports)


if __name__ == "__main__":
    unittest.main()
