"""V51 (łatka audytora P2-1, do oceny przez S1/S2): zdarzenie albo korekta już dostarczone we wcześniejszym wydaniu są nazwane
w pakiecie (repeated_from_earlier, sekcja UWAGA w MD). Nic nie jest usuwane z pakietu."""
from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import gi_editorial_handoff as handoff  # noqa: E402
_spec = importlib.util.spec_from_file_location("build_cloud", ROOT / "tools" / "Build-CloudGiPackage.py")

BASE = {"edition_date": "2026-12-04", "plan_status": "CUTOFF_REACHED", "rules": [], "cases": [],
        "window": {"since": "s", "until": "u", "cutoff_local": "20:45"}, "source_gaps": [], "events": [],
        "edition_plan": {"ekspres_candidates": [], "koneser_candidates": []}, "dates_ahead": [], "sources": [],
        "statistics": {"releases": [], "revisions_not_news": [], "older_periods_backfilled": 0},
        "excluded": {"events_without_rights": 0, "cases_with_restricted_items": 0, "statistics_without_rights": 0,
                     "dates_ahead_without_rights": 0}}


def ev(cid: str, kind: str, title: str | None = None) -> dict:
    return {"canonical_id": cid, "change_kind": kind, "title": title or "T " + cid, "occurred_at": "2026-12-01T15:00:00Z"}


def pkg(day: str, events: list[dict]) -> dict:
    return {**BASE, "edition_date": day, "events": events}


def ids(found: list[dict]) -> list[tuple[str, str]]:
    return [(r["canonical_id"], r["earlier_edition"]) for r in found]


class P21RepeatsAreNamed(unittest.TestCase):
    def test_new_again_and_the_same_correction_again_are_repeats_a_changed_correction_is_not(self) -> None:
        earlier = {"x": ("2026-12-03", ev("x", "NEW")), "y": ("2026-12-03", ev("y", "REVISED", "T y v2")),
                   "w": ("2026-12-03", ev("w", "NEW"))}
        current = pkg("2026-12-04", [ev("x", "NEW"), ev("y", "REVISED", "T y v2"), ev("w", "REVISED", "T w v2"), ev("z", "NEW")])
        self.assertEqual(ids(handoff.repeated_events(current, earlier)), [("x", "2026-12-03"), ("y", "2026-12-03")])

    def test_packages_of_the_last_days_are_read_from_the_folder_and_a_broken_one_is_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            for day, events in (("2026-11-20", [ev("old", "NEW")]), ("2026-12-01", [ev("x", "NEW"), ev("y", "NEW")]),
                                ("2026-12-03", [ev("y", "REVISED", "T y v2")])):
                (Path(root) / day).mkdir()
                (Path(root) / day / "GI_PAKIET.json").write_text(json.dumps(pkg(day, events)), encoding="utf-8")
            (Path(root) / "2026-12-02").mkdir()
            (Path(root) / "2026-12-02" / "GI_PAKIET.json").write_text("{", encoding="utf-8")
            current = pkg("2026-12-04", [ev("x", "NEW"), ev("y", "REVISED", "T y v2"), ev("old", "NEW")])
            found = handoff.repeated_from_earlier(current, Path(root), "2026-12-04")
        self.assertEqual(ids(found), [("x", "2026-12-01"), ("y", "2026-12-03")])
        self.assertEqual(len(current["events"]), 3)

    def test_the_cloud_build_compares_with_the_previous_package_and_never_stops_on_a_bad_one(self) -> None:
        build = importlib.util.module_from_spec(_spec)
        _spec.loader.exec_module(build)
        with tempfile.TemporaryDirectory() as root:
            previous = Path(root) / "prev.json"
            current = pkg("2026-12-04", [ev("x", "NEW"), ev("y", "REVISED")])
            previous.write_text(json.dumps(pkg("2026-12-03", [ev("x", "NEW"), ev("y", "REVISED")])), encoding="utf-8")
            self.assertEqual(ids(build.previous_repeats(current, previous, date(2026, 12, 4), handoff.repeated_events)),
                             [("x", "2026-12-03"), ("y", "2026-12-03")])
            self.assertEqual(build.previous_repeats(current, previous, date(2026, 12, 3), handoff.repeated_events), [])
            for broken in ("{", "[]", json.dumps({"edition_date": "2026-12-03", "events": [{}]})):
                previous.write_text(broken, encoding="utf-8")
                self.assertEqual(build.previous_repeats(current, previous, date(2026, 12, 4), handoff.repeated_events), [])
            self.assertEqual(build.previous_repeats(current, None, date(2026, 12, 4), handoff.repeated_events), [])

    def test_the_local_delivery_gives_the_build_its_delivered_folder(self) -> None:
        """Dostawa lokalna (gi_local_delivery) porównuje z wydaniami z 7 dni w folderze dostaw, nie tylko z poprzednim (próba R6, gałąź C)."""
        source = (ROOT / "tools" / "gi_local_delivery.py").read_text(encoding="utf-8")
        self.assertIn("'--delivered-folder', args.folder", source)
        self.assertIn("'--delivered-folder'", (ROOT / "tools" / "Build-CloudGiPackage.py").read_text(encoding="utf-8"))

    def test_markdown_names_the_repeats_and_says_nothing_without_them(self) -> None:
        repeated = [{"canonical_id": "x", "title": "T x", "change_kind": "NEW", "earlier_edition": "2026-12-03"},
                    {"canonical_id": "y", "title": "T y", "change_kind": "REVISED", "earlier_edition": "2026-12-03"}]
        lines = handoff.render({**BASE, "repeated_from_earlier": repeated}).splitlines()
        self.assertIn("## UWAGA: zdarzenia już dostarczone we wcześniejszym wydaniu (2)", lines)
        self.assertEqual([x for x in lines if "było w wydaniu" in x],
                         ["- T x (`x`, NEW) — było w wydaniu 2026-12-03", "- T y (`y`, REVISED) — było w wydaniu 2026-12-03, ta sama treść korekty"])
        self.assertFalse(any("UWAGA" in x for x in handoff.render({**BASE, "repeated_from_earlier": []}).splitlines()))

    def test_the_named_cause_fits_the_kind_of_the_repeat(self) -> None:
        """23 XII 2026: trzy akty z ELI poprawione w źródle drugi raz poza polami pakietu. Bazy nie odtwarzano, więc samo
        „odtworzenie z kopii” byłoby nieprawdą."""
        def causes(kind: str) -> list[str]:
            row = {"canonical_id": "a", "title": "T a", "change_kind": kind, "earlier_edition": "2026-12-22"}
            return [x for x in handoff.render({**BASE, "repeated_from_earlier": [row]}).splitlines() if x.startswith("- Ponowna ")]
        [correction], [news] = causes("REVISED"), causes("NEW")
        self.assertIn("źródło zmieniło pole, którego pakiet nie pokazuje", correction)
        self.assertIn("baza odtworzona z kopii starszej", news)
        self.assertNotIn("źródło zmieniło", news)


if __name__ == "__main__":
    unittest.main()
