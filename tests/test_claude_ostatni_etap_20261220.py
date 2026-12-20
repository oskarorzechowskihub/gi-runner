"""Ostatni etap procesu legislacyjnego przy kilku etapach z tą samą datą — regresja 20 XII 2026.

Lista projektów (API /sejm/processes, aplikacja: "ostatni etap: ...") brała last_stage = max(etapy, po dacie), a max
zwraca PIERWSZY z etapów o tej samej dacie. Sejm podaje II i III czytanie jednego dnia jako dwa etapy z tą samą datą,
więc projekt uchwalony wyglądał na nieuchwalony: "ostatni etap: II czytanie na posiedzeniu Sejmu — niezwłocznie
przystąpiono do III czytania" zamiast "III czytanie na posiedzeniu Sejmu — uchwalono". Na kopii bazy (17 XII): 27 z 206
procesów, m.in. 7 uchwalonych pokazanych jako II czytanie, 3 jako "Praca w komisjach po II czytaniu", 4 z przyjętymi
poprawkami Senatu jako "Praca w komisjach nad stanowiskiem Senatu", 11 skierowanych do I czytania jako "Projekt wpłynął".

Poprawka: najpóźniejsza data, a przy równych datach ostatni w kolejności źródła etap najwyższego poziomu tego dnia
(etap podrzędny tylko, gdy tego dnia nie ma nadrzędnego — dotychczasowe zachowanie dla "Praca w komisjach" +
"Sprawozdanie komisji"). API liczy ostatni etap z listy etapów, bo zapisane rekordy mają starą wartość do najbliższej
zmiany procesu u źródła (szczegół procesu pobierany jest tylko po zmianie changeDate — poprawka nie tworzy rewizji).
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gi_sources.adapters.sejm import process_record  # noqa: E402
from gi_sources.api import Api  # noqa: E402


def stage(name: str, day: str | None, *, decision: str | None = None, kind: str = "Reading",
          children: list | None = None) -> dict:
    entry = {"stageName": name, "date": day, "stageType": kind}
    if decision:
        entry["decision"] = decision
    if children:
        entry["children"] = children
    return entry


PASSED_SAME_DAY = [
    stage("Projekt wpłynął do Sejmu", "2026-11-03", kind="Start"),
    stage("Skierowano do I czytania na posiedzeniu Sejmu", "2026-11-04", kind="ReadingReferral"),
    stage("I czytanie na posiedzeniu Sejmu", "2026-11-20", kind="SejmReading"),
    stage("II czytanie na posiedzeniu Sejmu", "2026-12-04", kind="SejmReading",
          decision="niezwłocznie przystąpiono do III czytania"),
    stage("III czytanie na posiedzeniu Sejmu", "2026-12-04", kind="SejmReading", decision="uchwalono"),
]


def process(stages: list) -> dict:
    return {"number": "1889", "title": "Rządowy projekt ustawy", "changeDate": "2026-12-04T15:10:00",
            "documentType": "projekt ustawy", "processStartDate": "2026-11-03", "documentDate": "2026-11-03",
            "stages": stages}


class LatestStage(unittest.TestCase):
    def test_third_reading_on_the_day_of_the_second_is_the_last_stage(self) -> None:
        record, _links = process_record(10, process(PASSED_SAME_DAY), "0" * 64, "process")
        last = record.payload["last_stage"]
        self.assertEqual(last["name"], "III czytanie na posiedzeniu Sejmu")
        self.assertEqual(last["decision"], "uchwalono")

    def test_senate_amendments_considered_after_committee_work_the_same_day(self) -> None:
        stages = [stage("Stanowisko Senatu", "2026-11-28", kind="SenatePosition", decision="wprowadził poprawki"),
                  stage("Praca w komisjach nad stanowiskiem Senatu", "2026-12-03", kind="CommitteeWork",
                        children=[stage("Sprawozdanie komisji", "2026-12-03", kind="CommitteeReport")]),
                  stage("Rozpatrywanie na forum Sejmu stanowiska Senatu", "2026-12-03",
                        kind="SenatePositionConsideration", decision="przyjęto poprawki")]
        last = process_record(10, process(stages), "0" * 64, "process")[0].payload["last_stage"]
        self.assertEqual((last["name"], last.get("decision")),
                         ("Rozpatrywanie na forum Sejmu stanowiska Senatu", "przyjęto poprawki"))

    def test_parent_stage_kept_over_its_child_of_the_same_day(self) -> None:
        stages = [stage("Projekt wpłynął do Sejmu", "2026-11-03", kind="Start"),
                  stage("Skierowano do I czytania w komisjach", "2026-11-05", kind="ReadingReferral",
                        children=[stage("Skierowanie", "2026-11-05", kind="Referral")])]
        record, _links = process_record(10, process(stages), "0" * 64, "process")
        self.assertEqual(record.payload["last_stage"]["name"], "Skierowano do I czytania w komisjach")

    def test_child_stage_when_only_it_carries_the_latest_date(self) -> None:
        stages = [stage("Praca w komisjach po I czytaniu", "2026-11-05", kind="CommitteeWork",
                        children=[stage("Sprawozdanie komisji", "2026-11-26", kind="CommitteeReport")])]
        record, _links = process_record(10, process(stages), "0" * 64, "process")
        self.assertEqual(record.payload["last_stage"]["name"], "Sprawozdanie komisji")

    def test_no_dated_stage(self) -> None:
        from gi_sources.lifecycle import latest_stage
        self.assertIsNone(latest_stage([{"name": "Etap", "date": None, "depth": 0}]))
        self.assertIsNone(latest_stage(None))

    def test_api_brief_recomputes_the_stored_value(self) -> None:
        record, _links = process_record(10, process(PASSED_SAME_DAY), "0" * 64, "process")
        payload = dict(record.payload)
        payload["last_stage"] = payload["stages"][3]      # zapisane starą regułą: II czytanie
        row = {key: None for key in ("canonical_id", "record_type", "source_id", "title", "status", "occurred_at",
                                     "published_at", "source_updated_at", "effective_from", "effective_to",
                                     "document_url", "api_url", "revision", "validation_status", "first_fetched_at",
                                     "last_fetched_at", "last_changed_at")}
        row["payload"] = payload
        brief = Api._process_brief(row)
        self.assertEqual((brief["last_stage"]["name"], brief["last_stage"]["decision"]),
                         ("III czytanie na posiedzeniu Sejmu", "uchwalono"))


if __name__ == "__main__":
    unittest.main()
