"""Komunikat Komisji bez godziny: kanał RSS podaje wtedy północ w Brukseli, a czytelnik portalu widział „22.12.2026 00:00” (22 XII: 7 z 21)."""
from __future__ import annotations

import unittest

from gi_sources.newsroom import portal_projection, shown_time

VERIFIED = {"status": "VERIFIED_OFFICIAL_SOURCE"}


def release(number: int, when: str, source: str = "ec-press-corner") -> dict:
    return {"canonical_id": "x:%d" % number, "source_id": source, "occurred_at": when, "geo": "EU", "importance": 0, "verification": VERIFIED}


class DayWithoutAnHour(unittest.TestCase):
    def test_midnight_in_brussels_is_a_day_in_winter_and_in_summer(self) -> None:
        self.assertEqual(shown_time(release(1, "2026-12-21T23:00:00Z")), "2026-12-22")
        self.assertEqual(shown_time(release(1, "2026-07-01T22:00:00Z")), "2026-07-02")

    def test_a_given_hour_and_every_other_source_stay_as_they_are(self) -> None:
        for when, source in (("2026-12-22T10:56:00Z", "ec-press-corner"), ("2026-12-21T23:00:30Z", "ec-press-corner"),
                             ("2026-07-01T23:00:00Z", "ec-press-corner"), ("2026-12-22", "ec-press-corner"), ("2026-12-21T23:00:00Z", "fed-press")):
            with self.subTest(when=when, source=source):
                self.assertEqual(shown_time(release(1, when, source)), when)

    def test_the_overview_shows_the_day_and_keeps_the_order_by_the_stored_moment(self) -> None:
        events = [release(1, "2026-12-21T23:00:00Z"), release(2, "2026-12-21T20:00:00Z"), release(3, "2026-12-22T09:00:00Z")]
        cases = [{"case_id": "c:%d" % n, "title": "Sprawa", "topic": "instytucje-ue", "geo": ["EU"], "importance": 0, "verification": "VERIFIED",
                  "items": ["x:%d" % n], "draft": {"facts": [], "links": [], "sources": []}} for n in (1, 2, 3)]
        shown = portal_projection(cases, events, [])["overview"]
        self.assertEqual([(c["case_id"], c["when"]) for c in shown],
                         [("c:3", "2026-12-22T09:00:00Z"), ("c:1", "2026-12-22"), ("c:2", "2026-12-21T20:00:00Z")])


if __name__ == "__main__":
    unittest.main()
