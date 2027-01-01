"""One committee number listed on two days at once: two sittings, no record jumping between them (GI-JEDEN-NUMER-DWA-DNI).

Found by searching the store for A-B-A revisions (2026-12-20, copy of gen1739). From 25 to 30 XII 2026 the Sejm API
listed committee sitting INF 306 on 1 XII (17:00, room 312) and on 4 XII (13:15, Korfanty room), each with its own
agenda, in eight runs in a row. The id sejm:10:committee-sitting:INF:306 held whichever day was put last. Every run
moved it to 1 XII and back to 4 XII: 17 REVISED changes, and at any moment one of the two sittings was missing from the
schedule ("Terminy") and from the day view.

The fix keeps the first day under the source id and the later day as an entry of its own under the id with its date.
Every other sitting keeps its id. The behaviour tests failed on f599dff and pass with the fix. No network: a scripted
Sejm API and a controlled clock.
"""
from __future__ import annotations

import json
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from gi_sources.adapters.sejm import SejmProceedings  # noqa: E402
from test_claude_review_sources_20261218 import SEJM, SejmCase, reply  # noqa: E402

BASE = "sejm:10:committee-sitting:INF:306"


def sitting(code: str, number: int, day: str, start: str, agenda: str) -> dict:
    return {"code": code, "num": number, "date": day, "startDateTime": "%sT%s:00" % (day, start), "room": "sala",
            "status": "PLANNED", "agenda": "<p>%s</p>" % agenda}


class OneNumberOnTwoDays(SejmCase):
    def setUp(self) -> None:
        super().setUp()
        self.clock.moment = datetime(2026, 11, 28, 9, 0, tzinfo=timezone.utc)        # window 28 XI - 4 XII
        self.days = {
            "2026-12-01": [sitting("INF", 306, "2026-12-01", "17:00", "Przedstawienie informacji Ministra Finansów"),
                           sitting("ENM", 132, "2026-12-01", "10:00", "Rozpatrzenie projektu ustawy")],
            "2026-12-04": [sitting("INF", 306, "2026-12-04", "13:15", "Informacja o przewoźnikach kolejowych")],
        }
        self.source.on(SEJM + r"/term10/proceedings$", reply([]))
        self.source.on(SEJM + r"/term10/committees$", reply([]))
        self.source.on(SEJM + r"/term10/committees/sittings/(\d{4}-\d{2}-\d{2})$",
                       lambda _url, match: reply(self.days.get(match.group(1), [])))

    def sittings(self) -> dict[str, str]:
        rows = self.store.db.execute("SELECT canonical_id, effective_from FROM records WHERE record_type='sejm_committee_sitting'")
        return {row[0]: row[1] for row in rows}

    def revised(self) -> int:
        return self.count("SELECT COUNT(*) FROM changes WHERE kind='REVISED' AND entity_id LIKE ?", BASE + "%")

    def test_both_sittings_are_stored_each_with_its_own_day(self) -> None:
        self.run_adapter(SejmProceedings())
        stored = self.sittings()
        self.assertEqual(stored.get(BASE), "2026-12-01")
        self.assertEqual(stored.get(BASE + ":2026-12-04"), "2026-12-04")
        self.assertEqual(stored.get("sejm:10:committee-sitting:ENM:132"), "2026-12-01")       # an ordinary sitting keeps its id
        later = self.store.record(BASE + ":2026-12-04")
        self.assertEqual(later["title"], "Informacja o przewoźnikach kolejowych")
        self.assertIn(BASE + ":2026-12-04", self.notes("sejm-proceedings"))

    def test_further_runs_do_not_revise_either_sitting(self) -> None:
        for _ in range(3):
            self.run_adapter(SejmProceedings())
            self.clock.advance(3600)
        self.assertEqual(self.revised(), 0)

    def test_both_stay_on_the_schedule(self) -> None:
        self.run_adapter(SejmProceedings())
        self.clock.advance(3600)
        self.run_adapter(SejmProceedings())
        for canonical in (BASE, BASE + ":2026-12-04"):
            with self.subTest(canonical=canonical):
                self.assertTrue(self.store.still_listed(self.store.record(canonical)))

    def test_when_the_first_day_has_passed_the_schedule_shows_the_later_sitting_once(self) -> None:
        self.run_adapter(SejmProceedings())
        self.clock.moment = datetime(2026, 12, 2, 9, 0, tzinfo=timezone.utc)          # 1 XII left the window
        self.run_adapter(SejmProceedings())
        on_schedule = [canonical for canonical, day in self.sittings().items()
                       if day == "2026-12-04" and self.store.still_listed(self.store.record(canonical))]
        # V51-RUN-04 (GIA-09): under the id it already has; until then the sitting of 4 XII took over the id of 1 XII
        self.assertEqual(on_schedule, [BASE + ":2026-12-04"])
        self.assertEqual(self.sittings()[BASE], "2026-12-01")
        self.assertEqual(self.revised(), 0)

    def test_a_number_listed_once_keeps_the_source_id(self) -> None:
        del self.days["2026-12-04"]
        self.run_adapter(SejmProceedings())
        self.assertEqual(set(self.sittings()), {BASE, "sejm:10:committee-sitting:ENM:132"})
        self.assertNotIn("committee_number_on_two_days", json.dumps(self.notes("sejm-proceedings")))


if __name__ == "__main__":
    unittest.main()
