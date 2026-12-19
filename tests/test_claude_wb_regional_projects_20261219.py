"""Bank Światowy: projekt regionalny to nie odrzucony wiersz — regresje 19 XII 2026.

Cykl 19 XII 16:52Z (pole `rejected` z #48): `worldbank-projects` 6 odrzuconych przy 47 przyjętych, kod
SINGLE_ECONOMY_REQUIRED. Pomiar tym samym zapytaniem z sieci runnera (gałąź diagnostyczna
claude/diag-wb-projekty-20261219, 16:55Z): wszystkie 6 to projekty regionalne i globalne z kodami regionów Banku
Światowego — P3 (Pacific Islands), 3W (Western and Central Africa, np. „Cameroon-Chad Transport Corridor”),
3E (Eastern and Southern Africa, „Regional Climate Resilience Program…”), 1W (World). To poprawne wiersze źródła, tylko
poza zakresem tego adaptera („One economy per project” w rejestrze praw).

Skutek przed poprawką, w każdym przebiegu (co 6 h) przez 30 dni okna każdego takiego projektu: szum w `rejected`
i `summary.rejected` oraz codzienny fałszywy „Niepełny przebieg źródła worldbank-projects … dane mogą być niekompletne”
w briefie — trzeci przypadek tej samej klasy co #49 (Federal Register) i #50 (NOAA): wiersz spoza zakresu liczony jak wada.

Poprawka: projekt z poprawnie zbudowanymi kodami (kraj ISO albo kod regionu/agregatu Banku Światowego), ale nie jedną
gospodarką, jest liczony w notatkach (`not_single_economy`, `not_single_economy_ids`), nie zapisywany i nie odrzucany.
Brak kodu, zły typ albo kod niezgodny z formatem pozostaje odrzuceniem SINGLE_ECONOMY_REQUIRED.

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

from gi_sources.adapters.worldbank_projects import WorldBankProjects  # noqa: E402
from gi_sources.briefing import build_brief  # noqa: E402
from gi_sources.store import utc_text  # noqa: E402
from test_claude_review_sources_20261218 import START, StoreCase, reply  # noqa: E402

SOURCE = "worldbank-projects"
API = r"search\.worldbank\.org/api/v3/projects"


def project(identifier: str, codes, *, date: str = "2026-11-20T00:00:00Z", region: str = "Example region") -> dict:
    return {"id": identifier, "project_name": "Project " + identifier, "countrycode": codes,
            "boardapprovaldate": date, "status": "Active", "regionname": region}


# jak w pomiarze 19 XII (identyfikatory i kody regionów z odpowiedzi; daty przesunięte w okno zegara testu)
REGIONAL = {
    "P518516": project("P518516", ["P3"], region="East Asia and Pacific"),
    "P520095": project("P520095", ["3W"], region="Western and Central Africa"),
    "P519948": project("P519948", ["3E"], region="Eastern and Southern Africa"),
    "P515712": project("P515712", ["1W"], region="Other"),
}
SINGLE = {"P510001": project("P510001", ["KE"]), "P510002": project("P510002", ["BR"])}


class RegionalProjectsAreNotRejections(StoreCase):
    """Zegar: 2026-11-25 09:00 w Warszawie; okno 30 dni od 2026-10-26."""

    def serve(self, projects: dict) -> None:
        self.source.on(API, reply({"os": "0", "projects": projects}))

    def run_once(self):
        return self.run_adapter(WorldBankProjects())

    def notes_of_last_run(self) -> dict:
        return json.loads(self.store.runs(SOURCE, 1)[0]["notes_json"] or "{}")

    def stored_ids(self) -> list[str]:
        return sorted(row[0] for row in self.store.db.execute("SELECT source_record_id FROM records WHERE source_id=?", (SOURCE,)))

    def test_regional_and_multi_country_projects_are_counted_not_rejected(self) -> None:
        self.serve({**SINGLE, **REGIONAL, "P510003": project("P510003", ["KE", "TZ"])})
        result = self.run_once()
        # przed poprawką: rejected 5 (4 regionalne + 1 wielokrajowy)
        self.assertEqual((result.status, result.counters["rejected"], result.counters["records_new"]), ("OK", 0, 2))
        self.assertEqual(self.stored_ids(), ["P510001", "P510002"])           # zakres bez zmian: jedna gospodarka
        notes = self.notes_of_last_run()
        self.assertEqual(notes["not_single_economy"], 5)
        self.assertEqual(notes["not_single_economy_ids"], ["P518516", "P520095", "P519948", "P515712", "P510003"])
        self.assertNotIn("rejections", notes)

    def test_a_malformed_economy_code_is_still_a_rejection(self) -> None:
        self.serve({**SINGLE, "P510004": project("P510004", []), "P510005": project("P510005", ["ken"]),
                    "P510006": project("P510006", "KE"), "P510007": project("P510007", ["KE", None]),
                    "P510008": project("P510008", ["3W"])})
        result = self.run_once()
        self.assertEqual(result.counters["rejected"], 4)
        notes = self.notes_of_last_run()
        self.assertEqual(sorted(item["where"] for item in notes["rejections"]), ["P510004", "P510005", "P510006", "P510007"])
        self.assertEqual({item["code"] for item in notes["rejections"]}, {"SINGLE_ECONOMY_REQUIRED"})
        self.assertEqual(notes["not_single_economy_ids"], ["P510008"])
        self.assertEqual(self.stored_ids(), ["P510001", "P510002"])

    def test_the_brief_does_not_call_the_source_incomplete(self) -> None:
        self.serve({**SINGLE, **REGIONAL})
        self.run_once()
        self.clock.advance(60)
        brief = build_brief(self.store, {SOURCE: WorldBankProjects()}, since=utc_text(START), now=self.clock.now())
        flagged = [item["what"] for item in brief["needs_verification"] if SOURCE in item["what"]]
        self.assertEqual(flagged, [])            # przed poprawką: „Niepełny przebieg źródła worldbank-projects”


if __name__ == "__main__":
    unittest.main()
