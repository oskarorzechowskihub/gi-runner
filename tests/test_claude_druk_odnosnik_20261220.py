"""Odnośnik druku Sejmu nie zależy od kolejności załączników w API — regresja 20 XII 2026.

Kopia bazy produkcyjnej (stan 17 XII): API Sejmu podaje załączniki druku w zmiennej kolejności (druk 3399: „3399.pdf”
pierwszy 25 XI, ostatni 27 XI, po „3399-uzasadnienie.docx” i „3399-ustawa.docx”). Adapter brał pierwszy załącznik jako
oficjalny odnośnik dokumentu, więc:
- 10 z 351 druków wskazywało plik .docx (uzasadnienie, ustawa, NK), choć „<numer>.pdf” był wśród załączników;
- 7 rewizji druków powstało wyłącznie z przestawienia kolejności (bez zmiany po stronie źródła) i przełączało odnośnik.

Poprawka: stała kolejność — sam druk („<numer>.pdf”) pierwszy, potem inne PDF, potem reszta według nazwy.

Każdy test pada na 9323e5c i przechodzi z poprawką. Bez sieci: skryptowany nadawca, kontrolowany zegar, syntetyczne
odpowiedzi w kształcie czytanym przez adapter.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

from gi_sources.adapters.sejm import API, SejmLegislation  # noqa: E402
from test_claude_review_sources_20261218 import SEJM, SejmCase, reply  # noqa: E402

PRINTS = SEJM + r"/term10/prints$"
LIST = SEJM + r"/term10/processes\?"


def print_item(number: str, attachments: list) -> dict:
    return {"number": number, "title": "Rządowy projekt ustawy (druk %s)" % number, "documentDate": "2026-12-10",
            "deliveryDate": "2026-12-10", "changeDate": "2026-12-10T09:00:00", "attachments": attachments}


class PrintLink(SejmCase):
    def setUp(self) -> None:
        super().setUp()
        self.source.on(LIST, reply([]))
        self.items: list = []
        self.source.on(PRINTS, lambda _url, _match: reply(self.items))

    def run_once(self, status: str = "OK"):
        result = self.run_adapter(SejmLegislation())
        self.assertEqual(result.status, status, result)
        return result

    def stored(self, number: str) -> tuple:
        row = self.store.db.execute("SELECT document_url, revision FROM records WHERE source_record_id=?",
                                    ("10/print/" + number,)).fetchone()
        return tuple(row)

    def url(self, number: str, name: str | None = None) -> str:
        base = "%s/term10/prints/%s" % (API, number)
        return base + "/" + name if name else base

    def test_reordered_attachments_are_not_a_revision(self) -> None:
        self.items = [print_item("3399", ["3399.pdf", "3399-uzasadnienie.docx", "3399-ustawa.docx"])]
        self.run_once()
        self.assertEqual(self.stored("3399"), (self.url("3399", "3399.pdf"), 1))
        self.clock.advance(7 * 3600)                     # druki pobierane ponownie co prints_every_hours
        self.items = [print_item("3399", ["3399-uzasadnienie.docx", "3399-ustawa.docx", "3399.pdf"])]
        self.run_once("OK_NO_CHANGE")                    # przed poprawką: OK z rewizją
        self.assertEqual(self.count("SELECT COUNT(*) FROM records WHERE record_type='sejm_print'"), 1)
        # przed poprawką: odnośnik przeskakiwał na .docx i powstawała rewizja 2 bez zmiany w źródle
        self.assertEqual(self.stored("3399"), (self.url("3399", "3399.pdf"), 1))

    def test_the_link_is_the_print_itself_then_any_pdf_then_by_name(self) -> None:
        self.items = [
            print_item("3242", ["3242-ustawa.docx", "3242-NK.pdf", "3242.pdf"]),   # druk sam w sobie, nie pierwszy
            print_item("3243", ["3243-uzasadnienie.docx", "3243-A.pdf"]),          # bez <numer>.pdf: pierwszy PDF
            print_item("3244", ["b.docx", "a.docx"]),                              # bez PDF: według nazwy
            print_item("3245", []),                                                # bez załączników: strona druku
        ]
        self.run_once()
        self.assertEqual(self.stored("3242")[0], self.url("3242", "3242.pdf"))
        self.assertEqual(self.stored("3243")[0], self.url("3243", "3243-A.pdf"))
        self.assertEqual(self.stored("3244")[0], self.url("3244", "a.docx"))
        self.assertEqual(self.stored("3245")[0], self.url("3245"))


if __name__ == "__main__":
    unittest.main()
