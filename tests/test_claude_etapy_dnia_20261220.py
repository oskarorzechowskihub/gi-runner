"""Przegląd dnia Sejmu (/poland/sejm/overview, process_events): nagłówek procesu = ostatni etap dnia — regresja 20 XII 2026.

Nagłówek procesu w „Etapy procesów tego dnia” był pierwszym etapem najwyższego poziomu z tą datą, a aplikacja GI
pod nagłówkiem pokazywała tylko podetapy (depth > 0). Gdy Sejm tego samego dnia przeprowadzał II i III czytanie,
widok dnia mówił „II czytanie na posiedzeniu Sejmu — decyzja: niezwłocznie przystąpiono do III czytania”, a
„III czytanie — uchwalono” nie było widać wcale. Kopia bazy (17 XII): 151 z 1169 par (proces, dzień) ma co najmniej
dwa etapy najwyższego poziomu, np. 3 XII: 16 procesów.

Poprawka (jak lifecycle.latest_stage): nagłówek = ostatni w kolejności źródła etap najwyższego poziomu tego dnia,
`stage_index` = jego pozycja w `stages`; lista `stages` nadal ma wszystkie etapy dnia (nic nie znika).
"""
from __future__ import annotations

import shutil
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from gi_sources.adapters.sejm import SejmLegislation, SejmProceedings, SejmVotings
from gi_sources.api import PREFIX, Api
from gi_sources.store import Record, SourceStore

DAY = "2026-12-04"


def stage(name: str, day: str, depth: int = 0, decision: str | None = None, committee: str | None = None) -> dict:
    entry = {"name": name, "date": day, "depth": depth}
    if decision:
        entry["decision"] = decision
    if committee:
        entry["committee_code"] = committee
    return entry


class DayHeadlineIsTheLastStage(unittest.TestCase):
    def setUp(self) -> None:
        directory = Path(tempfile.mkdtemp(prefix="gi-runner-sejm-day-"))
        self.addCleanup(shutil.rmtree, directory, True)
        self.path = directory / "store.sqlite3"
        self.api = Api(self.path, {cls.source_id: cls() for cls in (SejmProceedings, SejmVotings, SejmLegislation)},
                       now=lambda: datetime(2026, 12, 4, 20, 0, tzinfo=timezone.utc))

    def events(self, processes: dict[str, list[dict]]) -> dict[str, dict]:
        with closing(SourceStore(self.path, data_nature="TEST_FIXTURE")) as store:
            for number, stages in processes.items():
                record = Record("sejm:10:process:" + number, "sejm_process", "sejm-legislative-processes", "10/" + number,
                                {"number": number, "stages": stages}, "a" * 64, title="Projekt " + number)
                store.put_record(record, run_id="fixture", now="2026-12-04T18:00:00Z", parser_version="1", rights_ref="fixture")
        status, body = self.api.get(PREFIX + "/poland/sejm/overview", {"date": DAY})
        self.assertEqual(status, 200, body)
        return {event["canonical_id"].rsplit(":", 1)[1]: event for event in body["data"]["process_events"]}

    def test_third_reading_heads_the_day_and_the_second_stays_listed(self) -> None:
        stages = [stage("Projekt wpłynął do Sejmu", "2026-11-03"),
                  stage("II czytanie na posiedzeniu Sejmu", DAY, decision="niezwłocznie przystąpiono do III czytania"),
                  stage("III czytanie na posiedzeniu Sejmu", DAY, decision="uchwalono")]
        event = self.events({"1889": stages})["1889"]
        self.assertEqual((event["stage"], event["decision"]), ("III czytanie na posiedzeniu Sejmu", "uchwalono"))
        self.assertEqual([item["name"] for item in event["stages"]],
                         ["II czytanie na posiedzeniu Sejmu", "III czytanie na posiedzeniu Sejmu"])
        self.assertEqual(event.get("stage_index"), 1)

    def test_referral_with_committee_substages_keeps_its_headline(self) -> None:
        stages = [stage("Skierowano do I czytania w komisjach", DAY),
                  stage("Skierowanie", DAY, depth=1, committee="FPB"), stage("Skierowanie", DAY, depth=1, committee="ESK")]
        event = self.events({"3477": stages})["3477"]
        self.assertEqual(event["stage"], "Skierowano do I czytania w komisjach")
        self.assertEqual(event.get("stage_index"), 0)
        self.assertEqual(len(event["stages"]), 3)


if __name__ == "__main__":
    unittest.main()
