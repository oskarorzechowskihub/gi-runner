"""Pusta odpowiedź EBC nie jest „brakiem zmian” — predykcja 20 XII 2026 (fuzz wszystkich adapterów pustą odpowiedzią).

Fuzz: każde źródło dostało HTTP 200 z ciałem pustym, `null`, `[]` i `{}`. Wszystkie kończyły przebieg jako
FAILED_SOURCE_FORMAT z kodem błędu — poza EBC (stopy procentowe), które w każdym z czterech wariantów (i przy samym
nagłówku CSV) kończyło jako OK_NO_CHANGE: źródło wyglądało na świeże, choć nic nie odczytano. Zapytanie EBC zawsze
obejmuje dni robocze TARGET z obserwacją (okno zaczyna się 14 dni przed ostatnim zapisanym okresem; w kopii magazynu
753 obserwacje na serię w 2 lata), a „brak danych” EBC zgłasza kodem HTTP 404. W produkcji pusta odpowiedź jeszcze się
nie zdarzyła (najmniejsza 15 238 B) — poprawka jest predykcyjna: pusty wynik = FAILED_SOURCE_FORMAT / EMPTY_RESULT.

Testy padają na 336f27c i przechodzą z poprawką. Bez sieci.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import test_claude_review_sources_20261218 as review  # noqa: E402
from gi_sources.adapters.europe import EcbKeyInterestRates  # noqa: E402
from gi_sources.transport import WireResponse  # noqa: E402

HEAD = "KEY,FREQ,TIME_PERIOD,OBS_VALUE,OBS_STATUS\n"
ROW = "FM.D.U2.EUR.4F.KR.MRR_FR.LEV,D,2026-11-20,2.15,A\n"


class EcbEmptyAnswer(review.StoreCase):
    def run_ecb(self, body: bytes) -> tuple[str, dict]:
        self.source.on(r"data-api\.ecb\.europa\.eu", WireResponse(200, {"content-type": "text/csv"}, body))
        result = self.run_adapter(EcbKeyInterestRates())
        return result.status, dict(self.store.runs("ecb-key-interest-rates", 1)[0])

    def test_an_empty_answer_is_a_format_failure(self) -> None:
        for body in (b"", b"null", b"[]", b"{}", HEAD.encode("utf-8")):
            with self.subTest(body=body):
                status, run = self.run_ecb(body)
                self.assertEqual((status, run["error_code"]), ("FAILED_SOURCE_FORMAT", "EMPTY_RESULT"), run)

    def test_an_answer_with_rows_is_read_as_before(self) -> None:
        status, run = self.run_ecb((HEAD + ROW).encode("utf-8"))
        self.assertEqual((status, run["observations_new"]), ("OK", 1), run)


if __name__ == "__main__":
    unittest.main()
