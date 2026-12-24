"""V51 R14a (audytor): równoległe zapisy lokalnego eksportu i chwilowo zajęty plik (Windows).
Na R13: (1) dwa eksporty do jednego katalogu dzieliły plik tymczasowy wskaźnika i sprawdzały wskaźnik bez wzajemnego wykluczenia —
wolniejszy kończył się błędem albo mógł cofnąć snapshot.json na starszą generację; (2) jedna odmowa podmiany zajętego pliku
(Windows: inny program go czyta, winerror 5/32) kończyła eksport błędem. Przebiegi deterministyczne (zdarzenia, nie losowe sleep).
Dane fikcyjne, bez sieci. python -m unittest tests.test_v51_r14_wspolbieznosc_20261224 -v"""
import errno
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from gi_sources import portal_export as pe

T1, T2, T3 = "2026-12-24T10:00:00Z", "2026-12-24T10:10:00Z", "2026-12-24T10:20:00Z"
NOW = datetime(2026, 12, 24, 10, 30, tzinfo=timezone.utc)


def result(tag, at, codes):
    return {"contract": pe.CONTRACT, "generated_at": at, "sources": {}, "overview": [], "areas": {},
            "countries": {c: {"events": [{"id": "%s-%s" % (c, tag), "title": "[TEST/SYNTHETIC] %s" % tag}]} for c in codes}}


def pointer(out):
    return json.loads((out / "snapshot.json").read_bytes())["generation"]


def tags(r):
    return {e["id"].split("-", 1)[1] for p in r["countries"].values() for e in p["events"]}


def busy(winerror):
    error = PermissionError(errno.EACCES, "The process cannot access the file because it is being used by another process")
    error.winerror = winerror
    return error


class TwoWriters(unittest.TestCase):
    def test_a_slower_writer_that_looked_first_never_moves_the_pointer_back(self):
        """A sprawdza wskaźnik i staje tuż przed jego podmianą; B robi cały eksport; A kończy. Wskaźnik ma wskazywać nowszą."""
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            pe.write_export(result("A0", T1, ["PL"]), out, snapshot=True)
            at_pointer, go, b_waits = threading.Event(), threading.Event(), threading.Event()
            real_replace, real_open = os.replace, os.open
            errors = {}

            def replace(src, dst, *a, **kw):
                if Path(dst).name == "snapshot.json" and threading.current_thread().name == "A" and not at_pointer.is_set():
                    at_pointer.set()
                    go.wait(10)
                return real_replace(src, dst, *a, **kw)

            def os_open(path, *a, **kw):
                if str(path).endswith(".export.lock") and threading.current_thread().name == "B":
                    b_waits.set()
                return real_open(path, *a, **kw)

            def run(name, res):
                try:
                    pe.write_export(res, out, snapshot=True)
                except Exception as error:              # noqa: BLE001 — zapisane do sprawdzenia
                    errors[name] = error
            with mock.patch.object(os, "replace", replace), mock.patch.object(os, "open", os_open):
                a = threading.Thread(target=run, name="A", args=("A", result("A", T2, ["DE"])))
                a.start()
                self.assertTrue(at_pointer.wait(10))
                b = threading.Thread(target=run, name="B", args=("B", result("B", T3, ["FR"])))
                b.start()
                for _ in range(1000):                      # B skończył (R13) albo czeka na blokadę (R14)
                    if not b.is_alive() or b_waits.is_set():
                        break
                    b.join(0.01)
                go.set()
                a.join(20)
                b.join(20)
            self.assertEqual(errors, {})
            r = pe.read_export(out, now=NOW, attempts=1)
            self.assertEqual((r["state"], tags(r)), ("OK", {"B"}), "ostatni zatwierdzony eksport to B")
            self.assertEqual(r["generation"], max(int(p.name) for p in (out / "generations").iterdir() if p.name.isdigit()))

    def test_a_writer_waiting_too_long_for_the_lock_fails_and_leaves_the_last_complete_set(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            pe.write_export(result("A", T1, ["PL"]), out, snapshot=True)
            with pe._export_lock(out, 1):
                with self.assertRaisesRegex(ValueError, "EXPORT_BUSY"):
                    pe.write_export(result("B", T2, ["PL"]), out, snapshot=True, lock_wait=0.2)
            r = pe.read_export(out, now=NOW, attempts=1)
            self.assertEqual((r["state"], r["generation"], tags(r)), ("OK", 1, {"A"}))



class BusyFileOnWindows(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.out = Path(self.tmp.name)
        pe.write_export(result("A", T1, ["PL"]), self.out, snapshot=True)

    def tearDown(self):
        self.tmp.cleanup()

    def flaky(self, name, failures, winerror):
        real, calls = os.replace, []

        def replace(src, dst, *a, **kw):
            if Path(dst).name == name:
                calls.append(1)
                if len(calls) <= failures:
                    raise busy(winerror)
            return real(src, dst, *a, **kw)
        return replace, calls

    def test_a_briefly_busy_pointer_or_index_is_retried(self):
        for name in ("snapshot.json", "index.json", "PL.json"):
            with self.subTest(name):
                replace, calls = self.flaky(name, 2, 32)
                with mock.patch.object(os, "replace", replace), mock.patch.object(time, "sleep"):
                    summary = pe.write_export(result("B" + name[0], T2, ["PL"]), self.out, snapshot=True)
                self.assertEqual(len(calls), 3)
                r = pe.read_export(self.out, now=NOW, attempts=1)
                self.assertEqual((r["state"], r["generation"]), ("OK", summary["generation"]))

    def test_a_file_busy_for_good_fails_the_export_and_keeps_the_last_complete_set(self):
        replace, calls = self.flaky("snapshot.json", 10**6, 5)
        with mock.patch.object(os, "replace", replace), mock.patch.object(time, "sleep"), \
                mock.patch.object(time, "monotonic", side_effect=[0.0] + [0.1 * n for n in range(1, 1000)]):
            with self.assertRaises(PermissionError):
                pe.write_export(result("B", T2, ["PL"]), self.out, snapshot=True)
        self.assertGreater(len(calls), 1)
        r = pe.read_export(self.out, now=NOW, attempts=1)
        self.assertEqual((r["state"], r["generation"], tags(r)), ("OK", 1, {"A"}))

    def test_a_real_access_denial_is_not_retried(self):
        replace, calls = self.flaky("snapshot.json", 10**6, None)        # Linux EACCES / brak prawa: od razu błąd
        with mock.patch.object(os, "replace", replace), self.assertRaises(PermissionError):
            pe.write_export(result("B", T2, ["PL"]), self.out, snapshot=True)
        self.assertEqual(len(calls), 1)

    @unittest.skipUnless(sys.platform == "win32", "prawdziwy zajęty plik: tylko Windows (zadanie windows w CI)")
    def test_windows_reader_holding_the_pointer_open(self):
        handle = open(self.out / "snapshot.json", "rb")
        timer = threading.Timer(0.5, handle.close)
        timer.start()
        try:
            summary = pe.write_export(result("B", T2, ["PL"]), self.out, snapshot=True)
        finally:
            timer.join()
        self.assertEqual(pointer(self.out), summary["generation"])


if __name__ == "__main__":
    unittest.main()
