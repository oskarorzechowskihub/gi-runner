"""V51 (łatka audytora Q-02, do oceny przez S1/S2): korekta (change_kind REVISED) jest w GI_PAKIET.md odróżnialna od nowej informacji."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import gi_editorial_handoff as handoff  # noqa: E402

BASE = {"edition_date": "2026-12-04", "plan_status": "CUTOFF_REACHED", "rules": [], "cases": [],
        "window": {"since": "s", "until": "u", "cutoff_local": "20:45"}, "source_gaps": [], "events": [],
        "edition_plan": {"ekspres_candidates": [], "koneser_candidates": []}, "dates_ahead": [], "sources": [],
        "statistics": {"releases": [], "revisions_not_news": [], "older_periods_backfilled": 0},
        "excluded": {"events_without_rights": 0, "cases_with_restricted_items": 0, "statistics_without_rights": 0,
                     "dates_ahead_without_rights": 0}}


def case(case_id: str, items: list[str]) -> dict:
    return {"case_id": case_id, "title": "Sprawa " + case_id, "items": items, "importance": 1, "geo": [], "topic": "t",
            "draft": {"links": []}}


def pkg(day: str, events: list[tuple[str, str]], cases: list[tuple[str, list[str]]]) -> dict:
    return {**BASE, "edition_date": day, "events": [{"canonical_id": cid, "change_kind": kind, "title": "T " + cid} for cid, kind in events],
            "cases": [case(c, items) for c, items in cases]}


class Q02RevisedIsMarked(unittest.TestCase):
    def test_comparison_marks_a_case_with_a_revised_event_and_not_a_new_one(self) -> None:
        current = pkg("2026-12-03", [("a", "REVISED"), ("b", "NEW")], [("c:a", ["a"]), ("c:b", ["b"])])
        result = handoff.compare_packages(current, pkg("2026-12-02", [], []), "2026-12-02")
        self.assertEqual(sorted(result["new_top"]), ["Sprawa c:a" + handoff.REVISED_MARK, "Sprawa c:b"])

    def test_markdown_line_of_a_revised_case_says_correction(self) -> None:
        current = pkg("2026-12-03", [("a", "REVISED"), ("b", "NEW")], [("c:a", ["a"]), ("c:b", ["b"])])
        current["edition_plan"] = {"ekspres_candidates": [], "koneser_candidates": ["c:a", "c:b"]}
        lines = handoff.render(current).splitlines()
        self.assertEqual([x for x in lines if "KOREKTA" in x], [x for x in lines if x.startswith("- Sprawa c:a" + handoff.REVISED_MARK)])
        self.assertEqual(len([x for x in lines if x.startswith("- Sprawa c:a")]), 1)
        self.assertTrue(any(x.startswith("- Sprawa c:b (") for x in lines))

    def test_news_corrected_in_the_same_window_is_still_news(self) -> None:
        """22 i 23 XII 2026: ustawy z Dziennika Ustaw wykryte i poprawione tego samego dnia mają w pakiecie NEW i REVISED."""
        for order in ((("a", "NEW"), ("a", "REVISED")), (("a", "REVISED"), ("a", "NEW"))):
            current = pkg("2026-12-03", [*order, ("c", "REVISED")], [("c:a", ["a"]), ("c:c", ["c"])])
            current["cases"][0]["draft"] = {"links": [], "facts": [], "sources": []}
            current["cases"][0]["verification"] = "v"
            current["edition_plan"] = {"ekspres_candidates": ["c:a"], "koneser_candidates": ["c:a", "c:c"]}
            result = handoff.compare_packages(current, pkg("2026-12-02", [], []), "2026-12-02")
            self.assertEqual(sorted(result["new_top"]), ["Sprawa c:a", "Sprawa c:c" + handoff.REVISED_MARK])
            marked = [x for x in handoff.render(current).splitlines() if "KOREKTA" in x]
            self.assertEqual([x[:len("- Sprawa c:c")] for x in marked], ["- Sprawa c:c"])

    def test_json_package_is_not_changed_by_rendering(self) -> None:
        current = pkg("2026-12-03", [("a", "REVISED")], [("c:a", ["a"])])
        handoff.render(current)
        self.assertEqual(current["cases"][0]["title"], "Sprawa c:a")


if __name__ == "__main__":
    unittest.main()
