"""V51 R18: aktywny czytelnik lokalnego eksportu v1 (read_export) a zapisujący; awaria między wskaźnikiem a katalogiem głównym.

Przyczyna (POTWIERDZONE, narzedzia_r18/proba_r18_czytelnik.py, E3): zatwierdzona generacja N+1 jest uszkodzona, a katalog główny
został przy N (awaria po podmianie snapshot.json, przed katalogiem głównym). read_export wracał wtedy do katalogu głównego
i podawał starszą generację N jako OK — bez znaku, że nowsza była już zatwierdzona. Jeśli w N+1 cofnięto zgodę na pokazywanie
źródła, starszy zestaw pokazywał jego treść.

Oczekiwanie (zapisane przed poprawką; dane fikcyjne, bez sieci, przeploty deterministyczne — bez sleep):
- czytelnik przerwany po każdym odczycie pliku pełnym albo przerwanym eksportem: zawsze OK z jednym pełnym zestawem
  (stary albo nowy), nigdy mieszanka; z ponowieniami tak samo;
- uszkodzona zatwierdzona N+1 i katalog główny przy N: NIEPELNY (odbiorca zostaje przy swoim ostatnim pełnym zestawie),
  nigdy N jako OK; treść źródła wycofanego w N+1 nie wraca;
- zły (niepoprawny) wskaźnik nadal prowadzi do katalogu głównego z kontrolą generacji, jak w R12.
"""
from __future__ import annotations

import builtins
import errno
import io
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from gi_sources import portal_export as pe  # noqa: E402
from gi_sources.store import Record  # noqa: E402
from test_claude_v51_newsroom_20261220 import Base, EDITION, GOOD, NOW as FEED_NOW  # noqa: E402

NOW = datetime(2026, 12, 24, 10, 30, tzinfo=timezone.utc)


def result(tag, at, codes):
    return {"contract": pe.CONTRACT, "generated_at": at, "sources": {}, "overview": [], "areas": {},
            "countries": {c: {"events": [{"id": "%s-%s" % (c, tag), "title": "[TEST/SYNTHETIC] %s" % tag}]} for c in codes}}


A = lambda: result("A", "2026-12-24T10:00:00Z", ["DE", "JP", "PL"])  # noqa: E731
B = lambda: result("B", "2026-12-24T10:10:00Z", ["FR", "JP", "PL"])  # noqa: E731


def tags(r):
    return {e["id"].split("-", 1)[1] for p in (r.get("countries") or {}).values() for e in p["events"]}


def interrupted(res, out, k):
    n = [0]
    real_open, real_replace = io.open, os.replace

    def point():
        n[0] += 1
        if n[0] > k:
            raise OSError(errno.ENOSPC, "symulacja")

    def fopen(file, mode="r", *a, **kw):
        if any(c in mode for c in "wxa+"):
            point()
        return real_open(file, mode, *a, **kw)

    def frep(*a, **kw):
        point()
        return real_replace(*a, **kw)
    with mock.patch.object(io, "open", fopen), mock.patch.object(builtins, "open", fopen), mock.patch.object(os, "replace", frep):
        try:
            pe.write_export(res, out, snapshot=True)
        except OSError:
            pass


def reading(out, at_read, writer, attempts):
    real, n = Path.read_bytes, [0]

    def rb(path):
        n[0] += 1
        if n[0] == at_read:
            writer(out)
        return real(path)
    with mock.patch.object(Path, "read_bytes", rb):
        return pe.read_export(out, now=NOW, attempts=attempts, wait=0)


def root_left_behind(out, res):
    """Awaria po podmianie snapshot.json, przed katalogiem głównym."""
    with mock.patch.object(pe, "_replace", side_effect=OSError(errno.ENOSPC, "symulacja")):
        try:
            pe.write_export(res, out, snapshot=True)
        except OSError:
            pass
    return json.loads((out / "snapshot.json").read_bytes())["generation"]


class ActiveReader(unittest.TestCase):
    def test_a_full_export_at_every_read_point(self):
        for attempts in (1, 3):
            for k in range(1, 9):
                with self.subTest(attempts=attempts, k=k), tempfile.TemporaryDirectory() as tmp:
                    out = Path(tmp)
                    pe.write_export(A(), out, snapshot=True)
                    r = reading(out, k, lambda o: pe.write_export(B(), o, snapshot=True), attempts)
                    self.assertEqual(r["state"], "OK")
                    self.assertIn((r["generation"], tags(r)), ((1, {"A"}), (2, {"B"})))
                    self.assertEqual(sorted(r["countries"]), r["index"]["countries_available"])

    def test_an_export_that_dies_at_every_write_point(self):
        for k in (1, 2, 3):
            for j in range(0, 14):
                with self.subTest(k=k, j=j), tempfile.TemporaryDirectory() as tmp:
                    out = Path(tmp)
                    pe.write_export(A(), out, snapshot=True)
                    r = reading(out, k, lambda o, j=j: interrupted(B(), o, j), 1)
                    self.assertEqual(r["state"], "OK")
                    self.assertIn((r["generation"], tags(r)), ((1, {"A"}), (2, {"B"})))


class CommittedGenerationDamaged(unittest.TestCase):
    def test_the_older_root_is_not_shown_as_current(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            pe.write_export(A(), out, snapshot=True)
            gen = root_left_behind(out, B())
            self.assertEqual(pe.read_export(out, now=NOW, attempts=1, wait=0)["generation"], gen)     # N+1 cała: OK
            (out / "generations" / str(gen) / "countries" / "PL.json").write_bytes(b'{"contract":')
            r = pe.read_export(out, now=NOW, attempts=2, wait=0)
            self.assertEqual(r["state"], "NIEPELNY", r)
            self.assertNotIn("countries", r)
            self.assertTrue(any("starsza niż zatwierdzona" in p for p in r["problems"]), r["problems"])

    def test_an_invalid_pointer_still_falls_back_to_the_checked_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            pe.write_export(A(), out, snapshot=True)
            pe.write_export(B(), out, snapshot=True)
            (out / "snapshot.json").write_text("{}", encoding="utf-8")
            r = pe.read_export(out, now=NOW, attempts=1, wait=0)
            self.assertEqual((r["state"], r["mode"], tags(r)), ("OK", "legacy", {"B"}))


class WithdrawnSource(Base):
    """Istniejący mechanizm praw (permitted): źródło src-b traci decyzję o pokazywaniu między eksportami."""
    SOURCES = ("src-a", "src-b")

    def setUp(self):
        super().setUp()
        for sid, geo in (("src-a", "PL"), ("src-b", "DE")):
            self.put(Record("%s:1" % sid, "press_release", sid, "1", {"institution": sid, "geo": geo}, GOOD,
                            title="[TEST/SYNTHETIC] komunikat " + sid, occurred_at="2026-12-17T09:00:00Z",
                            document_url="https://%s.gov.pl/1" % sid, status="komunikat"))

    def export(self, out, permitted):
        return pe.write_export(pe.build_export(self.store, self.adapters, now=FEED_NOW, edition=EDITION, permitted=permitted),
                               out, snapshot=True)

    def shown(self, r):
        return {e["source_id"] for p in (r.get("countries") or {}).values() for e in p["events"]} | set((r.get("index") or {}).get("sources", {}))

    def test_withdrawn_source_does_not_come_back_from_an_older_generation(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            self.export(out, {"src-a", "src-b"})
            read = lambda: pe.read_export(out, now=FEED_NOW, attempts=1, wait=0)  # noqa: E731
            self.assertEqual(self.shown(read()), {"src-a", "src-b"})
            with mock.patch.object(pe, "_replace", side_effect=OSError(errno.ENOSPC, "symulacja")):
                with self.assertRaises(OSError):
                    self.export(out, {"src-a"})                 # src-b wycofane; awaria przed katalogiem głównym
            self.assertEqual(self.shown(read()), {"src-a"})
            gen = json.loads((out / "snapshot.json").read_bytes())["generation"]
            (out / "generations" / str(gen) / "index.json").write_bytes(b"")
            r = read()
            self.assertNotIn("src-b", self.shown(r))
            self.assertEqual(r["state"], "NIEPELNY")


if __name__ == "__main__":
    unittest.main()
