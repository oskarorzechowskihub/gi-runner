"""V51 R39-04: rejestr KPRM, z którego nie przyjęto żadnego wiersza, nie jest „odczytanym rejestrem”.

Adapter gov-rm-legislative-agenda zapisuje skrót pliku CSV (register_sha256) i przy tym samym pliku kończy przebieg bez czytania
(unchanged_export). Gdy żaden wiersz nie przeszedł (zmieniony format numeru, liczba kolumn), przebieg kończył się OK_NO_CHANGE
(FRESH, FULL), a skrót był zapisywany: ten sam plik nie był już czytany — także po poprawce czytnika — aż KPRM zmieni plik, a
register_rows = 0. Na 8ecb2a5 test pada. Oczekiwanie: PARTIAL z ALL_ROWS_REJECTED, skrót i liczba wierszy bez zmian (następny
przebieg czyta plik ponownie); rejestr z choćby jednym przyjętym wierszem — jak dotąd (skrót zapisany, ten sam plik pomijany).
Dane TEST_FIXTURE, bez sieci.
"""
from __future__ import annotations

from datetime import datetime

from gi_sources.adapters.govpl import COLUMNS, RmLegislativeAgenda
from gi_sources.transport import WireResponse
from tests.test_claude_review_sources_20261218 import StoreCase

SOURCE = "gov-rm-legislative-agenda"
PAGE = WireResponse(200, {"content-type": "text/html"}, b'<a href="/register-file/Rejestr_20261225.csv">Pobierz dane do pliku csv</a>')


def register(*numbers) -> WireResponse:
    header = ";".join(COLUMNS.values())
    rows = []
    for number in numbers:
        row = {key: "" for key in COLUMNS}
        row.update(number=number, title="Projekt ustawy o zmianie ustawy %s" % number, published="2026-12-20 10:00")
        rows.append(";".join('"%s"' % row[key] for key in COLUMNS))
    return WireResponse(200, {"content-type": "text/csv"}, ("\n".join([header] + rows) + "\n").encode("utf-8"))


class RegisterWithoutAcceptedRows(StoreCase):
    def run_register(self, csv):
        self.source.on(r"/web/premier/wplip-rm$", PAGE)
        self.source.on(r"/register-file/", csv)
        result = self.run_adapter(RmLegislativeAgenda())
        self.wait = self.store.source_state(SOURCE)["next_due_at"], self.now_text()
        self.clock.advance(6 * 3600)
        return result

    def test_no_accepted_row_is_not_a_read_register(self) -> None:
        bad = register("projekt 1", "projekt 2")                    # numbers in a format the reader does not accept
        result = self.run_register(bad)
        self.assertEqual((result.status, result.counters["rejected"]), ("PARTIAL", 2))
        self.assertIn("ALL_ROWS_REJECTED", self.notes(SOURCE))
        self.assertIsNone(self.store.checkpoint(SOURCE, "register_sha256"))
        self.assertIsNone(self.store.checkpoint(SOURCE, "register_rows"))
        self.run_register(bad)
        self.assertNotIn("unchanged_export", self.notes(SOURCE))   # the same file is read again, not skipped as known

    def test_a_file_whose_rows_all_have_another_width_is_not_a_read_register(self) -> None:
        good = register("UD101", "UD102")
        cut = WireResponse(200, good.headers, "\n".join(line if n == 0 else line + ';"extra"' for n, line in
                                                        enumerate(good.body.decode("utf-8").splitlines())).encode("utf-8"))
        result = self.run_register(cut)
        self.assertEqual((result.status, result.counters["rejected"]), ("PARTIAL", 2))
        self.assertIsNone(self.store.checkpoint(SOURCE, "register_sha256"))

    def test_the_same_large_file_is_not_downloaded_every_cycle(self) -> None:
        self.run_register(register("projekt 1"))
        due, end = (datetime.fromisoformat(moment.replace("Z", "+00:00")) for moment in self.wait)
        self.assertGreaterEqual((due - end).total_seconds(), RmLegislativeAgenda.schedule.interval_seconds - 60)

    def test_a_register_with_accepted_rows_is_kept_as_before(self) -> None:
        good = register("UD101", "projekt 2")
        result = self.run_register(good)
        self.assertEqual((result.status, result.counters["records_new"], result.counters["rejected"]), ("OK", 1, 1))
        self.assertEqual(self.store.checkpoint(SOURCE, "register_rows"), 1)
        self.run_register(good)
        self.assertIn("unchanged_export", self.notes(SOURCE))


if __name__ == "__main__":
    import unittest
    unittest.main()
