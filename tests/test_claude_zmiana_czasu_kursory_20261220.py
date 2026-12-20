"""Wall-time cursors across the autumn clock change: a change made in the repeated hour is not skipped (GI-ZMIANA-CZASU).

Found by reviewing every Warsaw wall-time cursor (2026-12-20). Sejm (processes modifiedSince, interpellations
modifiedSince) and ELI (changes since) take and return local wall time without an offset. On the last Sunday of
October 02:00-03:00 is lived twice. A cursor set in the first pass (say 02:45 CEST) and a change made in the second
pass (02:05 CET, forty minutes later in real time) compare the wrong way round: asking "since 02:45" never returns the
02:05 change, and unless it changes again it is never read. The same night the +1 h clock-skew ceiling of the
interpellation cursor, counted in real time, showed the same wall time as now, so for that hour it allowed no skew.

The fix asks a cursor that falls inside the repeated hour from one real hour earlier (entries read again are UNCHANGED)
and counts the ceiling on the wall clock. Any other cursor is sent unchanged. Every test that crosses the change failed on
4b5a70c and passes with the fix. No network: a scripted server that filters by wall time like the real API, and a
controlled clock. The next autumn change is 2027-10-31.
"""
from __future__ import annotations

import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from gi_sources.adapters.eli import EliLegalActs  # noqa: E402
from gi_sources.adapters.sejm import SejmInterpellations, SejmLegislation, asked_since, local_stamp, wall_ceiling  # noqa: E402
from test_claude_review_sources_20261218 import SEJM, SejmCase, StoreCase, reply  # noqa: E402

FIRST_PASS = "2027-10-31T02:45:00"                                # 00:45Z, CEST
SECOND_PASS_NOW = datetime(2027, 10, 31, 1, 10, tzinfo=timezone.utc)   # 02:10 CET, 25 min after the change
SECOND_PASS_CHANGE = "2027-10-31T02:05:00"                        # 01:05Z, CET: forty minutes after FIRST_PASS


def since_of(url: str, name: str) -> str:
    return unquote(url.split(name + "=", 1)[1].split("&", 1)[0])


class AskedSince(unittest.TestCase):
    def test_a_cursor_inside_the_repeated_hour_is_asked_from_before_it(self) -> None:
        for cursor, asked in (("2027-10-31T02:45:00", "2027-10-31T01:45:00"), ("2027-10-31T02:00:00", "2027-10-31T01:00:00"),
                              ("2027-10-31T02:59:59", "2027-10-31T01:59:59"), ("2026-10-25T02:30:00", "2026-10-25T01:30:00"),
                              ("2027-10-31T02:45:00.517", "2027-10-31T01:45:00")):
            with self.subTest(cursor=cursor):
                self.assertEqual(asked_since(cursor), asked)

    def test_every_other_cursor_is_sent_unchanged(self) -> None:
        for cursor in ("2026-12-20T02:45:00", "2027-10-31T01:59:59", "2027-10-31T03:00:00", "2027-03-28T02:30:00",
                       "2027-03-28T03:30:00", "2026-11-25T22:00:16.250", "", "not a date"):
            with self.subTest(cursor=cursor):
                self.assertEqual(asked_since(cursor), cursor)

    def test_the_skew_ceiling_is_one_wall_hour_even_before_the_change(self) -> None:
        before_change = datetime(2027, 10, 31, 0, 30, tzinfo=timezone.utc)                 # 02:30 CEST
        self.assertEqual(wall_ceiling(before_change), "2027-10-31T03:30:00")
        ordinary = datetime(2026, 12, 20, 6, 50, tzinfo=timezone.utc)
        self.assertEqual(wall_ceiling(ordinary), local_stamp(datetime(2026, 12, 20, 7, 50, tzinfo=timezone.utc)))


def interpellation(number: int, mark: str) -> dict:
    return {"num": number, "title": "Interpelacja w sprawie testowej %d" % number, "lastModified": mark,
            "receiptDate": "2027-10-20", "sentDate": "2027-10-21", "from": ["1"], "to": ["Minister Testowy"], "replies": []}


class InterpellationsAcrossTheChange(SejmCase):
    """The server lists by wall time (lastModified >= modifiedSince, sorted), as the real API does."""

    def setUp(self) -> None:
        super().setUp()
        self.items = [interpellation(1, "2027-10-31T02:40:00"), interpellation(2, FIRST_PASS)]
        self.source.on(SEJM + r"/term10/interpellations\?modifiedSince=([^&]+)&", self.listing)

    def listing(self, _url, match):
        since = unquote(match.group(1))
        return reply(sorted((item for item in self.items if item["lastModified"] >= since), key=lambda item: item["lastModified"]))

    def stored(self) -> set[int]:
        rows = self.store.db.execute("SELECT canonical_id FROM records WHERE record_type='sejm_interpellation'").fetchall()
        return {int(row[0].rsplit(":", 1)[1]) for row in rows}

    def test_a_change_made_in_the_second_pass_of_the_hour_is_read(self) -> None:
        self.clock.moment = datetime(2027, 10, 31, 0, 50, tzinfo=timezone.utc)              # 02:50 CEST
        self.run_adapter(SejmInterpellations())
        self.assertEqual(self.store.checkpoint("sejm-interpellations", "modified_since"), FIRST_PASS)
        self.items.append(interpellation(3, SECOND_PASS_CHANGE))
        self.clock.moment = SECOND_PASS_NOW
        result = self.run_adapter(SejmInterpellations())
        self.assertIn(result.status, ("OK", "OK_NO_CHANGE"))
        self.assertEqual(since_of(self.source.calls[-1], "modifiedSince"), "2027-10-31T01:45:00")
        self.assertEqual(self.stored(), {1, 2, 3})

    def test_a_mark_a_few_minutes_ahead_is_accepted_in_the_hour_before_the_change(self) -> None:
        self.items = [interpellation(4, "2027-10-31T02:50:00")]           # 20 min ahead of the local clock
        self.clock.moment = datetime(2027, 10, 31, 0, 30, tzinfo=timezone.utc)              # 02:30 CEST
        self.run_adapter(SejmInterpellations())
        run = dict(self.store.runs("sejm-interpellations", 1)[0])
        self.assertEqual(run["rejected"], 0, run["notes_json"])
        self.assertEqual(self.stored(), {4})

    def test_an_ordinary_cursor_is_asked_as_it_is(self) -> None:
        self.items = [interpellation(5, "2026-11-25T08:40:00")]
        self.run_adapter(SejmInterpellations())
        self.assertEqual(self.store.checkpoint("sejm-interpellations", "modified_since"), "2026-11-25T08:40:00")
        self.clock.advance(7 * 3600)
        self.run_adapter(SejmInterpellations())
        self.assertEqual(since_of(self.source.calls[-1], "modifiedSince"), "2026-11-25T08:40:00")


class ProcessesAcrossTheChange(SejmCase):
    def setUp(self) -> None:
        super().setUp()
        self.marks = {"100": "2027-10-31T02:30:00"}
        self.source.on(SEJM + r"/term10/processes\?modifiedSince=([^&]+)&limit=200&offset=(\d+)$", self.listing)
        self.source.on(SEJM + r"/term10/processes/([0-9A-Za-z-]+)$", self.detail)
        self.source.on(SEJM + r"/term10/prints$", reply([]))

    def listing(self, _url, match):
        return reply([{"number": number, "changeDate": mark} for number, mark in sorted(self.marks.items())
                      if mark >= match.group(1)])

    def detail(self, _url, match):
        number = match.group(1)
        return reply({"number": number, "title": "Rządowy projekt ustawy nr %s" % number, "changeDate": self.marks[number],
                      "documentType": "projekt ustawy", "processStartDate": "2027-10-20", "documentDate": "2027-10-20"})

    def test_a_process_changed_in_the_second_pass_of_the_hour_is_read(self) -> None:
        self.clock.moment = datetime(2027, 10, 31, 0, 55, tzinfo=timezone.utc)              # 02:55 CEST
        self.run_adapter(SejmLegislation())
        cursor = self.store.checkpoint("sejm-legislative-processes", "modified_since")
        self.assertEqual(cursor, "2027-10-31T02:45:00")                                     # pass start: now − 10 min
        self.marks["101"] = SECOND_PASS_CHANGE
        self.clock.moment = SECOND_PASS_NOW
        self.run_adapter(SejmLegislation())
        asked = [since_of(url, "modifiedSince") for url in self.source.calls if "processes?modifiedSince" in url]
        self.assertEqual(asked[-1], "2027-10-31T01:45:00")
        self.assertIsNotNone(self.store.record("sejm:10:process:101"))


class EliChangesAcrossTheChange(StoreCase):
    def setUp(self) -> None:
        super().setUp()
        empty = {"count": 0, "items": [], "offset": 0, "totalCount": 0}
        self.source.on(r"/eli/acts/search\?", reply(empty))
        self.source.on(r"/eli/changes/acts\?", reply(empty))

    def test_the_changes_pass_is_asked_from_before_the_repeated_hour(self) -> None:
        self.clock.moment = datetime(2027, 10, 31, 0, 40, tzinfo=timezone.utc)              # 02:40 CEST
        self.run_adapter(EliLegalActs())
        cursor = self.store.checkpoint("sejm-eli-legal-acts", "changes_since")
        self.assertTrue(cursor.startswith("2027-10-31T02:40:"), cursor)                    # pass start (requests take time)
        self.clock.moment = SECOND_PASS_NOW
        self.run_adapter(EliLegalActs())
        asked = [since_of(url, "since") for url in self.source.calls if "/changes/acts?" in url]
        self.assertEqual(asked[-1], "2027-10-31T01" + cursor[13:])


if __name__ == "__main__":
    unittest.main()
