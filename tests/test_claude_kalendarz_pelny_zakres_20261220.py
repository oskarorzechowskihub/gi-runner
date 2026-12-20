"""Kalendarz API nie obcina rodzaju terminów po cichu — regresja 20 XII 2026.

/calendar ma limit na rodzaj (posiedzenia Sejmu 60, posiedzenia komisji 120, wejścia w życie 150), a zakres do 400 dni.
Kopia bazy (17 XII): od 15 XI do 30 XII jest 207 posiedzeń komisji, a od 1 XII do 15 I — 204. API zwracało 120
najwcześniejszych i nic nie mówiło: posiedzenia komisji kończyły się w połowie zakresu, a wejścia w życie szły dalej,
więc koniec zakresu wyglądał na wolny od posiedzeń komisji.

Poprawka: limity bez zmian, ale kalendarz kończy się przed pierwszym dniem, którego któryś rodzaj nie oddał w całości,
i mówi to wprost: complete_to (ostatni pełny dzień) i truncated. Bez obcięcia complete_to = to.
"""
from __future__ import annotations

import shutil
import tempfile
import unittest
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from gi_sources.adapters.sejm import SejmLegislation, SejmProceedings, SejmVotings
from gi_sources.api import PREFIX, Api
from gi_sources.store import Record, SourceStore

NOW = "2026-12-17T20:00:00Z"


class CalendarSaysWhereItStops(unittest.TestCase):
    def setUp(self) -> None:
        directory = Path(tempfile.mkdtemp(prefix="gi-runner-calendar-"))
        self.addCleanup(shutil.rmtree, directory, True)
        self.path = directory / "store.sqlite3"
        adapters = {cls.source_id: cls() for cls in (SejmProceedings, SejmVotings, SejmLegislation)}
        self.api = Api(self.path, adapters, now=lambda: datetime(2026, 12, 17, 20, 0, tzinfo=timezone.utc))

    def fill(self, committee_days: int, per_day: int) -> None:
        """per_day posiedzeń komisji dziennie od 1 XII i jedno wejście w życie dziennie przez cały grudzień."""
        with closing(SourceStore(self.path, data_nature="TEST_FIXTURE")) as store:
            for offset in range(committee_days):
                day = (date(2026, 12, 1) + timedelta(days=offset)).isoformat()
                for number in range(per_day):
                    record = Record("sejm:10:committee-sitting:%s:%d" % (day, number), "sejm_committee_sitting",
                                    "sejm-proceedings", "%s/%d" % (day, number), {"committee_code": "K%d" % number},
                                    "a" * 64, title="Komisja %d" % number, occurred_at="%sT09:%02d:00Z" % (day, number),
                                    effective_from=day, status="PLANNED")
                    store.put_record(record, run_id="fixture", now=NOW, parser_version="1", rights_ref="fixture")
            for offset in range(31):
                day = (date(2026, 12, 1) + timedelta(days=offset)).isoformat()
                record = Record("eli:DU/2026/%d" % (2000 + offset), "legal_act", "sejm-eli-legal-acts",
                                "DU/2026/%d" % (2000 + offset), {"display_address": "Dz.U. 2026 poz. %d" % (2000 + offset)},
                                "b" * 64, title="Ustawa %d" % offset, effective_from=day, status="IN_FORCE")
                store.put_record(record, run_id="fixture", now=NOW, parser_version="1", rights_ref="fixture")

    def calendar(self, start: str, end: str) -> dict:
        status, body = self.api.get(PREFIX + "/calendar", {"from": start, "to": end})
        self.assertEqual(status, 200, body)
        return body["data"]

    def test_capped_kind_ends_the_whole_calendar_and_says_so(self) -> None:
        self.fill(committee_days=20, per_day=13)          # 260 posiedzeń komisji: limit 120 kończy się 10 XII
        data = self.calendar("2026-12-01", "2026-12-31")
        days = {entry["date"] for entry in data["entries"]}
        self.assertEqual(max(days), "2026-12-09")         # 10 XII nie zmieścił się w całości (9 x 13 = 117)
        committees = [entry for entry in data["entries"] if entry["kind"] == "COMMITTEE_SITTING"]
        acts = [entry for entry in data["entries"] if entry["kind"] == "ACT_ENTERS_INTO_FORCE"]
        self.assertEqual(len(committees), 9 * 13)         # każdy pokazany dzień w całości
        self.assertEqual(len(acts), 9)                    # wejścia w życie nie idą dalej niż komisje
        self.assertEqual((data.get("truncated"), data.get("complete_to")), (True, "2026-12-09"))

    def test_without_cap_the_whole_range_is_complete(self) -> None:
        self.fill(committee_days=5, per_day=13)
        data = self.calendar("2026-12-01", "2026-12-31")
        self.assertEqual((data.get("truncated"), data.get("complete_to")), (False, "2026-12-31"))
        self.assertEqual(len([entry for entry in data["entries"] if entry["kind"] == "COMMITTEE_SITTING"]), 65)
        self.assertEqual(len([entry for entry in data["entries"] if entry["kind"] == "ACT_ENTERS_INTO_FORCE"]), 31)


if __name__ == "__main__":
    unittest.main()
