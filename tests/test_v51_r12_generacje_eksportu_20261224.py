"""V51 R12 (audytor): lokalny eksport v1 nigdy nie pokazuje krajów z różnych generacji jako jednego pełnego obrazu.
Na R11 przerwany albo równoległy zapis zostawiał w katalogu mieszankę starych i nowych plików krajów, a przy tym samym
generated_at odbiorca nie miał jak tego wykryć; poprzedni pełny zestaw był już nadpisany. R12: generations/<N>/ zapisywane raz
+ snapshot.json z sumami (podmieniany w całości) + read_export (kontrakt odbiorcy). Dane fikcyjne, bez sieci.
python -m unittest tests.test_v51_r12_generacje_eksportu_20261224 -v"""
import builtins
import errno
import hashlib
import inspect
import io
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from gi_sources import portal_export as pe

T1, T2, T3 = "2026-12-24T10:00:00Z", "2026-12-24T11:00:00Z", "2026-12-24T11:10:00Z"
NOW = datetime(2026, 12, 24, 11, 30, tzinfo=timezone.utc)
SNAPSHOT = "snapshot" in inspect.signature(pe.write_export).parameters


def result(tag, at, codes):
    return {"contract": pe.CONTRACT, "generated_at": at, "sources": {}, "overview": [], "areas": {},
            "countries": {c: {"events": [{"id": "%s-%s" % (c, tag), "title": "[TEST/SYNTHETIC] %s" % tag}]} for c in codes}}


def write(res, out):
    # Na R11 nie ma parametru snapshot: test wtedy sprawdza zachowanie zwykłego zapisu (i ma się nie udać).
    return pe.write_export(res, out, snapshot=True) if SNAPSHOT else pe.write_export(res, out)


def tags(pages):
    return {e["id"].split("-", 1)[1] for p in pages.values() for e in p.get("events", [])}


def contract_view(out):
    """Niezależny od produktu odczyt według kontraktu: snapshot.json (sumy, jedna generacja), a bez niego index.json + kraje
    z tą samą generacją i generated_at. Zwraca (stan, zestaw znaczników)."""
    try:
        pointer = json.loads((out / "snapshot.json").read_bytes())
        folder = out / pointer["path"]
        pages = {}
        for name, want in pointer["files"].items():
            data = (folder / name).read_bytes()
            if hashlib.sha256(data).hexdigest() != want["sha256"]:
                return "NIEPELNY", None
            page = json.loads(data)
            if page.get("generation") != pointer["generation"]:
                return "NIEPELNY", None
            if name != "index.json":
                pages[name] = page
        return "OK", tags(pages)
    except FileNotFoundError:
        pass
    index = json.loads((out / "index.json").read_bytes())
    pages = {}
    for code in index["countries_available"]:
        try:
            page = json.loads((out / "countries" / (code + ".json")).read_bytes())
        except (OSError, ValueError):
            return "NIEPELNY", None
        if page.get("generated_at") != index["generated_at"] or page.get("generation") != index.get("generation"):
            return "NIEPELNY", None
        pages[code] = page
    return "OK", tags(pages)


class Stop(BaseException):
    pass


def interrupted(out, res, k, disk_full=False):
    """Zapis przerwany w k-tym punkcie: otwarcie pliku do zapisu albo os.replace (zabicie procesu albo brak miejsca)."""
    n = [0]
    real_open, real_replace = io.open, os.replace

    def point():
        n[0] += 1
        if n[0] > k:
            raise OSError(errno.ENOSPC, "No space left on device") if disk_full else Stop()

    def fake_open(file, mode="r", *a, **kw):
        if any(c in mode for c in "wxa+"):
            point()
        return real_open(file, mode, *a, **kw)

    def fake_replace(*a, **kw):
        point()
        return real_replace(*a, **kw)
    with mock.patch.object(io, "open", fake_open), mock.patch.object(builtins, "open", fake_open), \
            mock.patch.object(os, "replace", fake_replace):
        try:
            write(res, out)
            return True
        except (Stop, OSError):
            return False


class WriterLeavesOneCompleteSet(unittest.TestCase):
    def test_every_interruption_point_leaves_the_old_or_the_new_set_never_a_mix(self):
        """Ten sam generated_at (dwa eksporty w tej samej sekundzie): na R11 mieszanka jest nie do wykrycia."""
        for disk_full in (False, True):
            k, done = 0, False
            while not done and k < 60:
                with self.subTest(disk_full=disk_full, point=k), tempfile.TemporaryDirectory() as tmp:
                    out = Path(tmp)
                    write(result("A", T1, ["JP", "PL", "US"]), out)
                    done = interrupted(out, result("B", T1, ["DE", "JP", "PL"]), k, disk_full)
                    state, seen = contract_view(out)
                    self.assertEqual(state, "OK", "zawsze dostępny jest pełny zestaw jednej generacji")
                    self.assertIn(seen, ({"A"}, {"B"}), "nigdy mieszanka krajów z dwóch eksportów")
                    if done:
                        self.assertEqual(seen, {"B"})
                k += 1
            self.assertTrue(done)

    def test_the_previous_complete_set_stays_on_disk_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            write(result("A", T1, ["JP", "PL"]), out)
            first = json.loads((out / "snapshot.json").read_bytes())
            before = {p.relative_to(out): p.read_bytes() for p in (out / first["path"]).rglob("*.json")}
            write(result("B", T2, ["DE"]), out)
            self.assertEqual({p.relative_to(out): p.read_bytes() for p in (out / first["path"]).rglob("*.json")}, before)
            self.assertEqual(json.loads((out / "snapshot.json").read_bytes())["generation"], first["generation"] + 1)

    def test_generations_are_kept_and_nothing_else_is_touched(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as elsewhere:
            out = Path(tmp)
            write(result("A", T1, ["PL"]), out)
            (out / "generations" / "notatka.txt").write_text("cudze", encoding="utf-8")
            (out / "generations" / "007").mkdir()
            (Path(elsewhere) / "plik.json").write_text("{}", encoding="utf-8")
            if sys.platform != "win32":
                (out / "generations" / "0").symlink_to(elsewhere, target_is_directory=True)
            for tag in "BCDE":
                summary = write(result(tag, T2, ["PL"]), out)
            kept = sorted(p.name for p in (out / "generations").iterdir())
            # R17 (G3): bez retencji nic nie jest usuwane — wszystkie generacje i cudze pliki zostają (retencja: delta G3b)
            self.assertEqual(kept, sorted(["1", "2", "3", "4", "5", "notatka.txt", "007"] + (["0"] if sys.platform != "win32" else [])))
            self.assertNotIn("removed_generations", summary["snapshot"])
            self.assertTrue((Path(elsewhere) / "plik.json").exists())

    def test_each_export_has_its_own_generation_in_every_file_and_the_contract_name_is_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            gens = []
            for tag in ("A", "B", "B"):                     # ten sam czas i (raz) ta sama treść: i tak osobna generacja
                gens.append(write(result(tag, T1, ["JP", "PL"]), out)["generation"])
                files = [out / "index.json", *(out / "countries").glob("*.json")]
                self.assertEqual({json.loads(f.read_bytes())["generation"] for f in files}, {gens[-1]})
                self.assertEqual({json.loads(f.read_bytes())["contract"] for f in files}, {"gi-portal-current/1"})
            self.assertEqual(gens, [1, 2, 3])
            self.assertEqual(sorted(p.name for p in out.iterdir()), [".export.lock", "countries", "generations", "index.json", "snapshot.json"])
            self.assertEqual([p.name for p in out.rglob("*.tmp")], [])

    def test_durable_before_visible(self):
        """Każdy plik generacji jest utrwalony (fsync), zanim snapshot.json zacznie go wskazywać."""
        with tempfile.TemporaryDirectory() as tmp:
            out, log = Path(tmp), []
            real_fsync, real_replace = os.fsync, os.replace

            def fsync(fd):
                log.append("fsync")
                return real_fsync(fd)

            def replace(src, dst, *a, **kw):
                log.append("replace:" + Path(dst).name)
                return real_replace(src, dst, *a, **kw)
            with mock.patch.object(os, "fsync", fsync), mock.patch.object(os, "replace", replace):
                write(result("A", T1, ["JP", "PL"]), out)
            pointer = log.index("replace:snapshot.json")
            self.assertGreaterEqual(log[:pointer].count("fsync"), 3 + 1, log)    # 3 pliki + wskaźnik


class ReaderContract(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.out = Path(self.tmp.name)
        write(result("A", T1, ["JP", "PL", "US"]), self.out)

    def tearDown(self):
        self.tmp.cleanup()

    def read(self, **kw):
        return pe.read_export(self.out, now=NOW, attempts=2, wait=0, **kw)

    def test_interrupted_writer_reader_gets_the_old_or_the_new_complete_set(self):
        k, done = 0, False
        while not done:
            with self.subTest(point=k), tempfile.TemporaryDirectory() as tmp:
                out = Path(tmp)
                write(result("A", T1, ["JP", "PL", "US"]), out)
                done = interrupted(out, result("B", T1, ["DE", "JP", "PL"]), k)
                r = pe.read_export(out, now=NOW, attempts=1, wait=0)
                self.assertEqual(r["state"], "OK")
                self.assertIn((r["generation"], tags(r["countries"])), ((1, {"A"}), (2, {"B"})))
                self.assertEqual(sorted(r["countries"]), r["index"]["countries_available"])
            k += 1

    def test_reading_while_the_next_export_runs_and_dies(self):
        real = Path.read_bytes
        calls = [0]

        def read_bytes(path):
            calls[0] += 1
            if calls[0] == 3:                                       # po snapshot.json i index.json generacji 1
                write(result("B", T1, ["DE"]), self.out)
                interrupted(self.out, result("C", T1, ["FR"]), 3)
            return real(path)
        with mock.patch.object(Path, "read_bytes", read_bytes):
            r = self.read()
        self.assertEqual((r["state"], r["generation"], tags(r["countries"])), ("OK", 1, {"A"}))
        self.assertEqual(tags(self.read()["countries"]), {"B"})

    def test_damage_is_never_shown_as_complete(self):
        gen = self.out / "generations" / "1"
        cases = {"pusty": lambda: (gen / "countries" / "PL.json").write_bytes(b""),
                 "uciety": lambda: (gen / "countries" / "PL.json").write_bytes(b'{"contract":'),
                 "brak": lambda: (gen / "countries" / "PL.json").unlink(),
                 "podmieniony": lambda: (gen / "countries" / "PL.json").write_bytes((self.out / "countries" / "JP.json").read_bytes())}
        for name, damage in cases.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                self.out = Path(tmp)
                write(result("A", T1, ["JP", "PL", "US"]), self.out)
                gen = self.out / "generations" / "1"
                damage()
                (self.out / "countries" / "PL.json").write_bytes(b"")   # i kopia w katalogu głównym
                r = self.read()
                self.assertEqual(r["state"], "NIEPELNY", r)
                self.assertNotIn("countries", r)

    def test_a_snapshot_pointer_cannot_lead_outside_the_export(self):
        outside = Path(self.tmp.name).parent
        bad = [{"path": "../x"}, {"path": "generations/2"}, {"generation": "1"}, {"generation": True},
               {"files": {"../index.json": {"sha256": "0" * 64, "bytes": 1}}}, {"files": {}}, {"contract": "x"}]
        pointer = json.loads((self.out / "snapshot.json").read_bytes())
        opened = []
        real = Path.read_bytes

        def read_bytes(path):
            opened.append(Path(path).resolve())
            return real(path)
        for change in bad:
            with self.subTest(change):
                (self.out / "snapshot.json").write_text(json.dumps({**pointer, **change}), encoding="utf-8")
                with mock.patch.object(Path, "read_bytes", read_bytes):
                    r = self.read()
                self.assertEqual((r["state"], r.get("mode")), ("OK", "legacy"), "zły wskaźnik: odczyt katalogu głównego z kontrolą generacji")
                self.assertTrue(all(p.is_relative_to(self.out.resolve()) for p in opened), opened)
                self.assertFalse(any(p == outside / "x" for p in opened))

    def test_changing_number_of_countries(self):
        for codes in (["PL"], [], ["DE", "FR", "JP", "PL", "PL-14"]):
            with self.subTest(codes):
                write(result("N", T2, codes), self.out)
                r = self.read()
                self.assertEqual((r["state"], sorted(r["countries"])), ("OK", sorted(codes)))

    def test_rollback_to_a_writer_without_snapshots_is_neither_hidden_nor_shown_as_complete(self):
        """Po cofnięciu kodu do R11 eksport pisze tylko katalog główny, bez generacji: odbiorca nie pokazuje starego snapshot.json
        jako aktualnego, a nowego zapisu nie może potwierdzić jako jednej generacji — NIEPELNY (zostaje przy ostatnim pełnym)."""
        pe.write_export(result("R", T2, ["DE"]), self.out)            # zapis jak w R11 (bez generacji)
        r = self.read()
        self.assertEqual(r["state"], "NIEPELNY")
        self.assertNotIn("countries", r)
        write(result("S", T3, ["DE"]), self.out)                       # powrót do R12: znowu pełny zestaw
        r = self.read()
        self.assertEqual((r["state"], tags(r["countries"])), ("OK", {"S"}))

    def test_an_export_without_generation_is_not_confirmed_as_one_set(self):
        """Eksport sprzed R12 (bez generacji): przy tym samym generated_at mieszanki nie da się wykryć, więc nie ma stanu OK."""
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            pe.write_export(result("A", T1, ["JP", "PL"]), out)
            r = pe.read_export(out, now=NOW, attempts=1)
            self.assertEqual(r["state"], "NIEPELNY")
            self.assertTrue(any("generation" in p for p in r["problems"]), r)

    def test_older_stale_missing(self):
        self.assertEqual(self.read(last_generation=2)["state"], "STARSZY")
        self.assertEqual(self.read(last_generated_at=T2)["state"], "STARSZY")
        self.assertEqual(pe.read_export(self.out, now=datetime(2026, 12, 24, 12, 0, 1, tzinfo=timezone.utc), attempts=1)["state"], "STALE")
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(pe.read_export(Path(tmp), attempts=1)["state"], "BRAK")

    def test_a_slower_older_writer_does_not_move_the_pointer_back(self):
        (self.out / "generations" / "2").mkdir()                       # wolniejszy zapis dostał numer 2
        write(result("B", T2, ["DE"]), self.out)                       # szybszy dostał 3 i zatwierdził
        texts = {"index.json": "{}"}
        self.assertEqual(pe._commit_generation(self.out, self.out / "generations" / "2", 2, T2, texts), "SUPERSEDED")
        r = self.read()
        self.assertEqual((r["generation"], tags(r["countries"])), (3, {"B"}))

    @unittest.skipIf(sys.platform == "win32", "dowiązania symboliczne wymagają uprawnień na Windows")
    def test_generations_as_a_link_elsewhere_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as elsewhere:
            out = Path(tmp)
            (out / "generations").symlink_to(elsewhere, target_is_directory=True)
            with self.assertRaises(ValueError):
                write(result("A", T1, ["PL"]), out)
            self.assertEqual(list(Path(elsewhere).iterdir()), [])


if __name__ == "__main__":
    unittest.main()
