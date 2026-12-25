"""V51 R39-06: rejestr KPRM z samym wierszem nagłówka to pusty rejestr, nie „bez zmian”.

parse_register odrzuca plik bez żadnego wiersza (CSV_EMPTY), ale plik z samym nagłówkiem (albo nagłówkiem i pustymi liniami)
przechodził: przebieg OK_NO_CHANGE (FRESH, FULL), zapisany skrót pliku (ten sam plik dalej pomijany) i register_rows = 0 —
wykaz prac Rady Ministrów, który ma setki pozycji, wyglądał na sprawdzony. Na 8ecb2a5 test pada. Oczekiwanie:
FAILED_SOURCE_FORMAT / CSV_EMPTY, skrót nie zapisany; rejestr z wierszami — jak dotąd. Dane TEST_FIXTURE, bez sieci.
"""
from __future__ import annotations

from gi_sources.adapters.govpl import COLUMNS, RmLegislativeAgenda
from gi_sources.transport import WireResponse
from tests.test_claude_review_sources_20261218 import StoreCase

SOURCE = "gov-rm-legislative-agenda"
PAGE = WireResponse(200, {"content-type": "text/html"}, b'<a href="/register-file/Rejestr_20261225.csv">csv</a>')
HEADER = ";".join(COLUMNS.values())


class HeaderOnlyRegister(StoreCase):
    def run_register(self, text: str):
        self.source.on(r"/web/premier/wplip-rm$", PAGE)
        self.source.on(r"/register-file/", WireResponse(200, {"content-type": "text/csv"}, text.encode("utf-8")))
        result = self.run_adapter(RmLegislativeAgenda())
        return result.status, dict(self.store.runs(SOURCE, 1)[0])["error_code"]

    def test_a_header_alone_is_an_empty_register(self) -> None:
        for text in (HEADER + "\n", HEADER + "\n\n;;\n"):
            with self.subTest(text=text[-6:]):
                self.assertEqual(self.run_register(text), ("FAILED_SOURCE_FORMAT", "CSV_EMPTY"))
                self.assertIsNone(self.store.checkpoint(SOURCE, "register_sha256"))
                self.clock.advance(6 * 3600)

    def test_a_register_with_rows_is_read(self) -> None:
        row = {key: "" for key in COLUMNS}
        row.update(number="UD101", title="Projekt ustawy", published="2026-12-20 10:00")
        self.assertEqual(self.run_register(HEADER + "\n" + ";".join('"%s"' % row[key] for key in COLUMNS) + "\n"), ("OK", None))


if __name__ == "__main__":
    import unittest
    unittest.main()
