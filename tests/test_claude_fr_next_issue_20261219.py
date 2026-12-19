"""Następny numer Federal Register to nie odrzucony rekord — regresje 19 XII 2026.

Pierwszy cykl z polem `rejected` (#48, 19 XII 16:07Z) pokazał: `us-federal-register` 117 odrzuconych przy 217 przyjętych,
kod DATE. Pomiar tym samym zapytaniem z sieci runnera (gałąź diagnostyczna, 16:10Z): 334 dokumenty w oknie, z czego
113 z 17 XII, 104 z 18 XII i 117 z 21 XII (poniedziałek) — Federal Register wystawia w API następny numer przed datą
publikacji (w sobotę numer poniedziałkowy). Adapter słusznie ich jeszcze nie zapisuje (zapisze je, gdy data nadejdzie:
okno obejmuje dziś − 2 dni), ale liczył je jako odrzucenia, czyli wiersze, które źródło podało źle. Skutki:

- licznik `rejected` i pole `summary.rejected` (#48) codziennie zaszumione — prawdziwa zmiana formatu ginie w szumie;
- notatki przebiegu trzymają do 25 odrzuceń, a dokumenty z przyszłą datą idą pierwsze (order=newest), więc zajmowały
  całą listę i wypierały prawdziwe usterki (IDENTITY, DATE_FORMAT);
- brief (needs_verification) codziennie zgłaszał „Niepełny przebieg źródła us-federal-register … dane mogą być
  niekompletne”, choć nic nie brakowało.

Poprawka: dokument z datą publikacji późniejszą niż dziś (Warszawa) jest liczony w notatkach (`not_yet_published`), nie
jako odrzucenie; nadal nie jest zapisywany przed swoją datą. Wiersz bez daty pozostaje odrzuceniem DATE.

Bez sieci.
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

from gi_sources.adapters.governments import FederalRegisterDocuments  # noqa: E402
from gi_sources.briefing import build_brief  # noqa: E402
from gi_sources.store import utc_text  # noqa: E402
from test_claude_review_sources_20261218 import START, StoreCase, reply  # noqa: E402

SOURCE = "us-federal-register"


def doc(number: int, day, kind: str = "Notice") -> dict:
    return {"document_number": "2026-%05d" % number, "type": kind, "title": "Doc %d" % number, "publication_date": day,
            "html_url": "https://www.federalregister.gov/documents/x/2026-%05d/x" % number, "agencies": [], "abstract": ""}


class NextIssueIsNotARejection(StoreCase):
    """Zegar: 2026-11-25 09:00 w Warszawie. Numer z 27 XI jest już w API (jak 21 XII w sobotę 19 XII)."""

    def serve(self, docs: list[dict]) -> None:
        self.source.on(r"federalregister\.gov/api/v1/documents", reply({"count": len(docs), "results": docs, "next_page_url": None}))

    def run_once(self):
        return self.run_adapter(FederalRegisterDocuments())

    def stored(self, day: str | None = None) -> int:
        sql = "SELECT COUNT(*) FROM records WHERE source_id=?" + (" AND published_at=?" if day else "")
        return self.count(sql, *((SOURCE, day) if day else (SOURCE,)))

    def notes_of_last_run(self) -> dict:
        return json.loads(self.store.runs(SOURCE, 1)[0]["notes_json"] or "{}")

    def test_the_next_issue_is_counted_apart_and_real_defects_stay_rejections(self) -> None:
        self.serve([doc(1, "2026-11-27"), doc(2, "2026-11-27", "Rule"), doc(3, "2026-11-27", "Proposed Rule"),
                    doc(4, "2026-11-25"), doc(5, "2026-11-24"), doc(6, None), doc(7, "2026-11-24", "Sprostowanie")])
        result = self.run_once()
        # przed poprawką: rejected 5 (trzy dokumenty następnego numeru + brak daty + zły typ)
        self.assertEqual((result.status, result.counters["rejected"]), ("OK", 2))
        notes = self.notes_of_last_run()
        self.assertEqual(notes["not_yet_published"], 3)
        self.assertEqual(sorted(item["code"] for item in notes["rejections"]), ["DATE", "IDENTITY"])
        self.assertEqual((self.stored(), self.stored("2026-11-27")), (2, 0))       # przed swoją datą nadal niezapisany

    def test_the_next_issue_is_stored_when_its_day_comes(self) -> None:
        docs = [doc(1, "2026-11-27"), doc(2, "2026-11-27"), doc(4, "2026-11-25")]
        self.serve(docs)
        self.run_once()
        self.clock.advance(2 * 86400)                                   # 2026-11-27 09:00 w Warszawie
        result = self.run_once()
        self.assertEqual((result.counters["rejected"], result.counters["records_new"]), (0, 2))
        self.assertEqual(self.stored("2026-11-27"), 2)
        self.assertNotIn("not_yet_published", self.notes_of_last_run())

    def test_a_full_next_issue_no_longer_crowds_real_defects_out_of_the_notes(self) -> None:
        # order=newest: następny numer idzie pierwszy; notatki trzymają do 25 odrzuceń
        self.serve([doc(n, "2026-11-27") for n in range(30)] + [doc(99, "2026-11-25", "Sprostowanie")])
        self.run_once()
        notes = self.notes_of_last_run()
        self.assertEqual([item["code"] for item in notes["rejections"]], ["IDENTITY"])  # przed poprawką: 25 × DATE, bez IDENTITY
        self.assertEqual(notes["not_yet_published"], 30)

    def test_the_brief_does_not_call_the_source_incomplete_for_the_next_issue(self) -> None:
        self.serve([doc(1, "2026-11-27"), doc(2, "2026-11-27"), doc(4, "2026-11-25")])
        self.run_once()
        self.clock.advance(60)
        brief = build_brief(self.store, {SOURCE: FederalRegisterDocuments()}, since=utc_text(START), now=self.clock.now())
        flagged = [item["what"] for item in brief["needs_verification"] if SOURCE in item["what"]]
        self.assertEqual(flagged, [])                                   # przed poprawką: „Niepełny przebieg źródła us-federal-register”


if __name__ == "__main__":
    unittest.main()
