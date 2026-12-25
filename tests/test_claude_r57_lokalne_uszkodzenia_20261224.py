"""V51 R57: lokalna baza i jej kopia, których sumy się zgadzają, a treść jest zepsuta; zgubiona baza; przerwany kwadrans.

Próba psucia kodu 24 XII 2026: usunięcie tych odmów przechodziło przez cały zestaw testów, a korzysta z nich także własny serwer.
Uszkodzenie przychodzi tu z samej bazy (zepsuta, zanim powstała kopia), więc suma w spisie kopii jest dobra.
python -m unittest tests.test_claude_r57_lokalne_uszkodzenia_20261224 -v"""
import json, shutil, sqlite3, sys, unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]
from gi_sources.registry import DB_NAME  # noqa: E402
from gi_sources.store import SourceStore  # noqa: E402
from runner import local_copies  # noqa: E402
from runner.local_copies import CopyError, FILES, LEDGER, MANIFEST, check, restore, verdict  # noqa: E402
from runner.local_runtime import LocalRuntimeError  # noqa: E402
import test_claude_v51_kopie_lokalne_20261222 as lokalne  # noqa: E402


def zlam_klucze(plik):
    """Obserwacja serii, której nie ma: plik i schemat są całe, a dane nie."""
    with closing(sqlite3.connect(plik)) as db, db:
        kolumny = [(name, kind) for _, name, kind, _, _, _ in db.execute("PRAGMA table_info(observations)")]
        db.execute(f"INSERT INTO observations VALUES ({','.join('?' * len(kolumny))})",
                   [1 if kind == "INTEGER" else 1.5 if kind == "REAL" else f"nie-ma-{name}" for name, kind in kolumny])
    with closing(sqlite3.connect(plik)) as db:
        assert db.execute("PRAGMA foreign_key_check").fetchone(), "próba nic nie zepsuła"


def zlam_strony(plik):
    """Nagłówek drugiej strony pliku: baza się otwiera, ale jej drzewo stron jest zepsute."""
    dane = bytearray(plik.read_bytes())
    rozmiar = int.from_bytes(dane[16:18], "big")
    dane[rozmiar:rozmiar + 8] = b"\xff" * 8
    plik.write_bytes(dane)


def ukryj_strony(plik):
    """Strony, do których nic nie prowadzi: każde zapytanie programu działa, a błąd widzi tylko kontrola całości pliku."""
    with closing(sqlite3.connect(plik)) as db, db:
        db.execute("CREATE TABLE do_ukrycia (a)")
        db.executemany("INSERT INTO do_ukrycia VALUES (?)", [("x" * 300,)] * 200)
        db.execute("PRAGMA writable_schema=ON")
        db.execute("DELETE FROM sqlite_master WHERE name='do_ukrycia'")
    with closing(sqlite3.connect(plik)) as db:
        assert db.execute("PRAGMA quick_check").fetchone()[0] != "ok", "próba nic nie zepsuła"


class Baza(lokalne.Store):
    def stan(self, folder):
        return {p.name: p.read_bytes() for p in sorted(folder.iterdir()) if p.is_file()}

    def popraw_spis(self, copy):
        spis = json.loads((copy / MANIFEST).read_text(encoding="utf-8"))
        spis["sha256"] = {name: local_copies._digest(copy / name) for name in FILES}
        (copy / MANIFEST).write_text(json.dumps(spis), encoding="utf-8")


class KopiaZepsutaPrzedZapisem(Baza):
    def test_odtworzenie_bierze_starsza(self):
        for nazwa, plik, zepsuj in (("klucze obce", DB_NAME, zlam_klucze), ("strony bazy", DB_NAME, zlam_strony), ("strony dziennika", LEDGER, zlam_strony)):
            with self.subTest(nazwa):
                shutil.rmtree(self.folder)
                self.folder.mkdir()
                self.three_copies()
                najnowsza, starsza = local_copies.copies(self.folder)[:2]
                zepsuj(najnowsza / plik)
                self.popraw_spis(najnowsza)
                with self.assertRaisesRegex(CopyError, "LOCAL_COPY_DAMAGED"):
                    check(najnowsza)
                self.assertEqual((verdict(najnowsza), verdict(starsza)), ("DAMAGED", "OK"))
                cel = self.base / f"nowy-{len(list(self.base.iterdir()))}"
                wynik = restore(self.folder, cel)
                self.assertEqual((wynik["restore"], wynik["name"], wynik["damaged"]), ("RESTORED_FROM_OLDER_COPY", starsza.name, [najnowsza.name]))
                self.assertEqual(self.slot(cel)["status"], "SUCCESS")

    def test_zla_kopia_w_drodze_na_dysk_nie_zostaje(self):
        """Dysk docelowy oddaje inne bajty, niż dostał: katalog danych nie powstaje, kopia zostaje."""
        self.three_copies()
        cel, przed = self.base / "nowy", {c.name: self.stan(c) for c in local_copies.copies(self.folder)}
        kopiuj = shutil.copyfile

        def psuje(skad, dokad):
            kopiuj(skad, dokad)
            if Path(dokad).name == DB_NAME:
                zlam_strony(Path(dokad))
        with mock.patch.object(local_copies.shutil, "copyfile", psuje), self.assertRaisesRegex(CopyError, "LOCAL_COPY_READBACK"):
            restore(self.folder, cel)
        self.assertFalse(cel.exists())
        self.assertEqual([p.name for p in self.base.iterdir() if p.name.endswith(".czesc")], [])
        self.assertEqual({c.name: self.stan(c) for c in local_copies.copies(self.folder)}, przed)
        self.assertEqual(restore(self.folder, cel)["restore"], "RESTORED")

    @unittest.skipIf(sys.platform == "win32", "Windows nie zapisuje w ten sposób katalogów")
    def test_odtworzone_pliki_sa_na_dysku_przed_nazwa(self):
        """Zanik zasilania tuż po odtworzeniu: katalog danych nie może pojawić się przed treścią plików."""
        self.three_copies()
        kolejno, zapisz, nazwij = [], local_copies._sync, local_copies._rename
        with mock.patch.object(local_copies, "_sync", lambda path: (kolejno.append(Path(path).name), zapisz(path))[1]), \
                mock.patch.object(local_copies, "_rename", lambda skad, dokad: (kolejno.append("NAZWA"), nazwij(skad, dokad))[1]):
            restore(self.folder, self.base / "nowy")
        # dziennik drugi raz: po dopisaniu, z której kopii powstała ta baza
        self.assertEqual(kolejno[:3] + [kolejno[3].endswith(".czesc")] + kolejno[4:], [*FILES, LEDGER, True, "NAZWA", self.base.name])

    def test_spis_z_blednymi_liczbami(self):
        self.three_copies()
        copy = local_copies.copies(self.folder)[0]
        dobry = json.loads((copy / MANIFEST).read_text(encoding="utf-8"))
        for pole, wartosc in (("schema", "inny"), ("slot", "1"), ("revisions", None), ("observations", True)):
            with self.subTest(pole):
                (copy / MANIFEST).write_text(json.dumps({**dobry, pole: wartosc}), encoding="utf-8")
                self.assertEqual(verdict(copy), "DAMAGED")


class ZepsutaBazaRobocza(Baza):
    """Zbieranie nie rusza na zepsutych danych i niczego w nich nie zmienia."""

    def odmowa(self, kod):
        przed, pytania = self.stan(self.data), len(self.sender.calls)
        with self.assertRaisesRegex(LocalRuntimeError, kod):
            with self.runtime(self.data) as runtime:
                runtime.run_slot()
        po = self.stan(self.data)
        for nazwa in FILES:
            for plik in (nazwa, nazwa + "-wal"):             # pusty plik -wal to nie zmiana danych
                self.assertEqual(po.get(plik, b""), przed.get(plik, b""), plik)
        self.assertEqual(len(self.sender.calls), pytania)
        return po

    def test_klucze_obce(self):
        zlam_klucze(self.data / DB_NAME)
        self.odmowa("LOCAL_RUNTIME_SOURCE_INTEGRITY")

    def test_ukryte_uszkodzenie_bazy(self):
        ukryj_strony(self.data / DB_NAME)
        self.odmowa("LOCAL_RUNTIME_SOURCE_INTEGRITY")

    def test_ukryte_uszkodzenie_dziennika(self):
        ukryj_strony(self.data / LEDGER)
        self.odmowa("LOCAL_RUNTIME_LEDGER_INTEGRITY")

    def test_zgubiona_baza_nie_powstaje_od_nowa(self):
        (self.data / DB_NAME).unlink()
        self.assertNotIn(DB_NAME, self.odmowa("LOCAL_RUNTIME_SOURCE_DB_MISSING"))

    def test_zgubiony_dziennik(self):
        (self.data / LEDGER).unlink()
        self.assertNotIn(LEDGER, self.odmowa("LOCAL_RUNTIME_NOT_INITIALIZED"))

    def test_dowiazanie_zamiast_pliku(self):
        for nazwa in FILES:
            with self.subTest(nazwa):
                prawdziwy = self.base / f"gdzie-indziej-{nazwa}"
                (self.data / nazwa).rename(prawdziwy)
                try:
                    (self.data / nazwa).symlink_to(prawdziwy)
                except OSError:
                    self.skipTest("system nie pozwala temu kontu na dowiązania")
                self.odmowa("LOCAL_RUNTIME_INVALID_FILE")
                (self.data / nazwa).unlink()
                prawdziwy.rename(self.data / nazwa)

    def test_zapis_przezywa_zanik_zasilania(self):
        """synchronous=FULL (2) w dzienniku i w bazie źródeł, a w bazie także klucze obce: wartości domyślne SQLite są inne."""
        with self.runtime(self.data) as runtime:
            ustawienia = [runtime.journal.execute(f"PRAGMA {name}").fetchone()[0] for name in ("journal_mode", "synchronous")]
        self.assertEqual(ustawienia, ["wal", 2])
        with SourceStore(self.data / DB_NAME) as store:
            ustawienia = [store.db.execute(f"PRAGMA {name}").fetchone()[0] for name in ("journal_mode", "synchronous", "foreign_keys")]
        self.assertEqual(ustawienia, ["wal", 2, 1])

    def test_baza_podmieniona_w_trakcie_kwadransa(self):
        """Dziennik nie zapisuje sukcesu, gdy baza znika po starcie: kwadrans jest nieudany i ma powód."""
        self.clock.advance(lokalne.SLOT)
        with self.runtime(self.data) as runtime:
            (self.data / DB_NAME).unlink()
            wynik = runtime.run_slot()
        self.assertEqual((wynik["status"], wynik["error"]), ("FAILED", "LOCAL_RUNTIME_SOURCE_DB_MISSING"))
        self.assertFalse((self.data / DB_NAME).exists())


class PrzerwanyKwadrans(Baza):
    def test_nie_uchodzi_za_udany_ani_nie_powtarza_sie(self):
        self.clock.advance(lokalne.SLOT)
        with self.runtime(self.data) as runtime, runtime.journal as db:
            slot = db.execute("SELECT MAX(slot) FROM slots").fetchone()[0] + lokalne.SLOT
            db.execute("INSERT INTO slots VALUES(?,'2026-12-20T10:19:00Z',NULL,'RUNNING',0,'{}',NULL)", (slot,))
        pytania = len(self.sender.calls)
        with self.runtime(self.data) as runtime:
            wiersz = runtime.journal.execute("SELECT status, error, finished_at FROM slots WHERE slot=?", (slot,)).fetchone()
            self.assertEqual((wiersz["status"], wiersz["error"], bool(wiersz["finished_at"])), ("INTERRUPTED", "PREVIOUS_PROCESS_INTERRUPTED", True))
            wynik = runtime.run_slot()
        self.assertEqual((wynik["status"], wynik["last_status"], len(self.sender.calls)), ("NOT_DUE", "INTERRUPTED", pytania))

    def test_wynik_bez_wlasnego_kwadransa_to_blad(self):
        with self.runtime(self.data) as runtime, self.assertRaisesRegex(LocalRuntimeError, "LOCAL_RUNTIME_LOST_SLOT"):
            runtime._finish(1, "SUCCESS")


if __name__ == "__main__":
    unittest.main()
