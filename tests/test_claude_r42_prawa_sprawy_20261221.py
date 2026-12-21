"""V51 r42 GI-I07: zasady użycia źródła w całej sprawie — tytuł z kotwicy, historia i powiązania.

Sprawa łączy zdarzenia z okna z rekordami spoza niego (kotwica procesu, wcześniejsze etapy, druk, akt). Prawo pokazania
sprawdzano tylko dla zdarzeń z okna: tytuł sprawy brany z kotwicy, „wcześniej w tej sprawie” i identyfikatory powiązań
pochodziły z dowolnego źródła, także bez prawa publicznej projekcji — i trafiały do przeglądu portalu (/overview/current)
oraz do pakietu redakcyjnego, który ma zawierać tylko źródła z tym prawem. Teraz każdy element sprawy przechodzi tę samą
regułę: rekordy źródeł bez prawa są pomijane i liczone, a sprawa zakotwiczona w takim rekordzie nie trafia do projekcji.

Bez sieci: magazyn tymczasowy (TEST_FIXTURE), źródła-fixture, kontrolowany zegar (NOW 17 XII 19:54Z, cutoff 19:45Z).
python3 -m unittest discover -s tests -p test_claude_r42_prawa_sprawy_20261221.py -v"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

from gi_sources.store import Link  # noqa: E402
from test_claude_v51_newsroom_20261220 import Base, source  # noqa: E402

import gi_editorial_handoff  # noqa: E402

BEFORE = "2026-12-10T10:00:00Z"
LINKED = "2026-12-17T10:30:00Z"


class CaseBase(Base):
    SOURCES = ("src-a", "src-b")
    ANCHOR_SOURCE = "src-b"

    def setUp(self) -> None:
        super().setUp()
        self.adapters["src-b"] = source("src-b", projection=self.PROJECTION_B)
        self.anchor = "p:%s:process:7" % self.ANCHOR_SOURCE
        self.put(self.press("p:src-a:1", title="Komunikat z okna"))
        self.put(self.press(self.anchor, source_id=self.ANCHOR_SOURCE, title="Tytuł procesu", published="2026-12-01"), at=BEFORE)
        self.put(self.press("p:src-a:druk", title="Druk źródła z prawem", published="2026-12-02"), at=BEFORE)
        self.put(self.press("p:src-b:akt", source_id="src-b", title="Akt źródła src-b", published="2026-12-03"), at=BEFORE)
        self.link("p:src-a:1", "PART_OF_PROCESS", self.anchor)
        self.link(self.anchor, "INITIATED_BY_PRINT", "p:src-a:druk")
        self.link(self.anchor, "PUBLISHED_AS", "p:src-b:akt")

    def link(self, a: str, relation: str, b: str) -> None:
        self.store.put_link(Link(a, relation, b, {"rule": "fixture"}), source_id="fixture", now=LINKED)

    def case(self, feed: dict) -> dict:
        found = [c for c in feed["cases"] if "p:src-a:1" in c["items"]]
        self.assertEqual(len(found), 1)
        return found[0]

    def package(self, feed: dict) -> dict:
        rights = {sid: {"public": a.rights.public_projection == "ALLOW", "attribution": a.rights.attribution}
                  for sid, a in self.adapters.items()}
        return gi_editorial_handoff.build(feed, rights)


class AnchorAndHistoryFromASourceWithoutRights(CaseBase):
    PROJECTION_B = "DENY_PENDING_REVIEW"

    def test_case_text_comes_only_from_sources_that_may_be_shown(self) -> None:
        case = self.case(self.feed())
        self.assertEqual(case["verification"], "VERIFIED")            # zdarzenie z okna jest kompletne
        self.assertEqual(case["anchor"], self.anchor)
        self.assertEqual(case["title"], "Komunikat z okna")            # nie tytuł kotwicy bez prawa
        self.assertEqual([r["id"] for r in case["related_earlier"]], ["p:src-a:druk"])
        self.assertEqual(case["related_withheld"], 1)
        self.assertEqual(case["linked_records"], ["p:src-a:druk"])
        self.assertEqual(case["linked_withheld"], 1)
        self.assertFalse(case["anchor_public"])

    def test_projection_leaves_out_a_case_anchored_in_a_source_without_rights(self) -> None:
        feed = self.feed()
        case = self.case(feed)
        projection = feed["portal_projection"]
        self.assertNotIn(case["case_id"], [c["case_id"] for c in projection["overview"]])
        self.assertNotIn(case["case_id"], [cid for ids in projection["topics"].values() for cid in ids])

    def test_editorial_package_leaves_out_the_case_and_carries_no_text_of_that_source(self) -> None:
        feed = self.feed()
        package = self.package(feed)
        self.assertNotIn(self.case(feed)["case_id"], [c["case_id"] for c in package["cases"]])
        self.assertEqual(package["excluded"]["cases_with_restricted_items"], 1)
        text = gi_editorial_handoff.render({**package, "rights_catalog_status": None})
        for withheld in ("Tytuł procesu", "Akt źródła src-b", "p:src-b:"):
            self.assertNotIn(withheld, text)


class SourceWithoutAdapter(AnchorAndHistoryFromASourceWithoutRights):
    """Źródło bez adaptera (np. wycofane z rejestru) nie ma zapisanych praw: jak brak prawa, nie jak zgoda."""

    def setUp(self) -> None:
        super().setUp()
        del self.adapters["src-b"]


class EverythingMayBeShown(CaseBase):
    """Kontrola: gdy wszystkie źródła mają prawo, sprawa wygląda jak dotąd (tytuł z kotwicy, pełna historia)."""
    PROJECTION_B = "ALLOW"

    def test_unchanged_when_all_sources_may_be_shown(self) -> None:
        feed = self.feed()
        case = self.case(feed)
        self.assertEqual(case["title"], "Tytuł procesu")
        self.assertEqual([r["id"] for r in case["related_earlier"]], ["p:src-a:druk", "p:src-b:akt"])
        self.assertEqual((case["related_withheld"], case["linked_withheld"]), (0, 0))
        self.assertEqual(sorted(case["linked_records"]), ["p:src-a:druk", "p:src-b:akt"])
        self.assertTrue(case["anchor_public"])
        self.assertIn(case["case_id"], [c["case_id"] for c in feed["portal_projection"]["overview"]])
        self.assertIn(case["case_id"], [c["case_id"] for c in self.package(feed)["cases"]])


if __name__ == "__main__":
    unittest.main()
