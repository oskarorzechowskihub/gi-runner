"""Warsaw wall time to UTC across both clock changes, with one explicit rule (GI-I16).

Sejm, ELI and the KPRM register publish Warsaw wall time without an offset. Two hours a year are not one instant:
- the repeated hour (last Sunday of October, 02:00-02:59 shown twice) is read as its first pass (CEST), the reading
  the wall-time cursors already assume (sejm.asked_since, GI-ZMIANA-CZASU);
- the missing hour (last Sunday of March, 02:00-02:59 never shown) has no instant. zoneinfo's default reading put
  02:30 at 01:30Z: after a real 03:00-03:29 (01:00Z-01:29Z) and on the same instant as 03:30, so stored times lost the
  wall-time order the sources sort and filter by, and two different source times became one. The rule is now "the
  earliest real instant at which a Warsaw clock showed this wall time or later": the moment the clocks jumped.

The private copy (data to 17 XII) has 0 Sejm/ELI/KPRM records in either changeover hour of 2025-2026, so this is
latent. No network, no real data: fixed wall times and the adapter's own record builder.
"""
from __future__ import annotations

import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gi_sources.adapter import warsaw_local_to_utc  # noqa: E402
from gi_sources.adapters.govpl import COLUMNS, project_record  # noqa: E402
from gi_sources.adapters.sejm import local_stamp  # noqa: E402

SPRING = ("2026-03-29", "2027-03-28")
AUTUMN = ("2026-10-25", "2027-10-31")


def utc(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def minutes_of(day: str) -> list[str]:
    start = datetime.fromisoformat(day + "T00:00:00")
    return [(start + timedelta(minutes=step)).strftime("%Y-%m-%dT%H:%M:%S") for step in range(24 * 60)]


class MissingHour(unittest.TestCase):
    def test_a_wall_time_in_the_missing_hour_is_the_moment_of_the_jump(self) -> None:
        for day in SPRING:
            jump = day + "T01:00:00Z"                                          # 02:00 CET = 03:00 CEST
            for wall in ("T02:00:00", "T02:00:01", "T02:30:00", "T02:59:59"):
                with self.subTest(wall=day + wall):
                    self.assertEqual(warsaw_local_to_utc(day + wall, "x"), jump)
            self.assertEqual(warsaw_local_to_utc(day + "T03:00:00", "x"), jump)
            self.assertEqual(warsaw_local_to_utc(day + "T01:59:59", "x"), day + "T00:59:59Z")

    def test_no_missing_wall_time_lands_after_a_later_real_one_or_on_its_instant(self) -> None:
        for day in SPRING:
            gap = warsaw_local_to_utc(day + "T02:30:00", "x")
            self.assertLessEqual(utc(gap), utc(warsaw_local_to_utc(day + "T03:00:00", "x")))
            self.assertNotEqual(gap, warsaw_local_to_utc(day + "T03:30:00", "x"))


class RepeatedHour(unittest.TestCase):
    def test_the_repeated_hour_is_read_as_its_first_pass(self) -> None:
        for day, before in (("2026-10-25", "2026-10-24"), ("2027-10-31", "2027-10-30")):
            for wall, expected in (("T02:00:00", day + "T00:00:00Z"), ("T02:30:00", day + "T00:30:00Z"),
                                   ("T02:59:59", day + "T00:59:59Z"), ("T03:00:00", day + "T02:00:00Z"),
                                   ("T01:59:59", before + "T23:59:59Z")):
                with self.subTest(wall=day + wall):
                    self.assertEqual(warsaw_local_to_utc(day + wall, "x"), expected)

    def test_every_real_wall_time_reads_back_as_itself(self) -> None:
        for day in AUTUMN + ("2026-12-21", "2026-07-01"):
            for wall in minutes_of(day):
                self.assertEqual(local_stamp(utc(warsaw_local_to_utc(wall, "x"))), wall, wall)


class WallOrder(unittest.TestCase):
    def test_the_instants_keep_the_wall_time_order_on_both_changeover_days(self) -> None:
        for day in SPRING + AUTUMN:
            walls = minutes_of(day) + [day + "T02:59:59", day + "T03:00:00"]
            walls.sort()
            instants = [utc(warsaw_local_to_utc(wall, "x")) for wall in walls]
            for earlier, later, wall in zip(instants, instants[1:], walls[1:]):
                self.assertLessEqual(earlier, later, wall)

    def test_fractions_and_ordinary_times_are_unchanged(self) -> None:
        self.assertEqual(warsaw_local_to_utc("2026-12-21T10:15:00.517", "x"), "2026-12-21T09:15:00Z")
        self.assertEqual(warsaw_local_to_utc("2026-07-01T12:00:00", "x"), "2026-07-01T10:00:00Z")
        self.assertIsNone(warsaw_local_to_utc("", "x"))


class GovernmentRegister(unittest.TestCase):
    """The KPRM register's 'Data publikacji' is Warsaw wall time 'YYYY-MM-DD HH:MM' and follows the same rule."""

    def record(self, published: str):
        item = {key: "" for key in COLUMNS}
        item.update(number="UD123", title="Projekt ustawy o zmianie ustawy testowej", published=published,
                    page="https://www.gov.pl/web/premier/projekt-ustawy-o-zmianie-ustawy-testowej")
        return project_record("gov-rm-legislative-agenda", item, "0" * 64, "register[0]", "https://www.gov.pl/web/premier")

    def test_the_register_time_follows_the_same_rule(self) -> None:
        for published, expected in (("2027-03-28 02:30", "2027-03-28T01:00:00Z"), ("2027-03-28 03:00", "2027-03-28T01:00:00Z"),
                                    ("2027-10-31 02:30", "2027-10-31T00:30:00Z"), ("2026-12-21 10:15", "2026-12-21T09:15:00Z")):
            with self.subTest(published=published):
                record = self.record(published)
                self.assertEqual(record.published_at, expected)
                self.assertEqual(record.validation_status, "VALID")

    def test_a_date_before_utc_day_one_marks_the_row_instead_of_failing_the_register(self) -> None:
        # One row with year 0001 raised OverflowError past `except ValueError`, and the whole register run failed.
        record = self.record("0001-01-01 00:30")
        self.assertIsNone(record.published_at)
        self.assertEqual(record.validation_status, "PARTIAL")


if __name__ == "__main__":
    unittest.main()
