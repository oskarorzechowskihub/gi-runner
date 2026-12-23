"""Pole, którego API Sejmu nie podało, zostaje nieznane — regresja 22 XII 2026.

Brak `active` zapisywał się jako „nie”, czyli „mandat wygasł”; brak `passed` przy dacie zamknięcia jako „zakończono bez
uchwalenia”; brak liczby głosów jako 0 („przeciw 0”, „nie głosowało 0”). W próbkach z 25 XI i 20 XII 2026 API podaje te pola
w każdym rekordzie, także fałsz i zero, więc pełne odpowiedzi zapisują się tak samo jak dotąd. Testy padają na 657c90d poza
`test_stated_values_are_stored_as_before`, który pilnuje zapisu wartości podanych wprost. Bez sieci."""
from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from gi_sources import live_check
from gi_sources.adapter import SchemaError
from gi_sources.adapters.sejm import SejmLegislation, SejmMembers, SejmVotings, flatten_stages, process_record, voting_record
from gi_sources.lifecycle import build_lifecycle
from gi_sources.runner import run_source
from gi_sources.store import Record, SourceStore
from gi_sources.transport import WireResponse

NOW = datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)
VOTING = {"sitting": 72, "votingNumber": 5, "date": "2026-12-18T12:00:00", "kind": "ELECTRONIC", "title": "Pkt. 1", "topic": "poprawka 1",
          "yes": 230, "no": 0, "abstain": 1, "present": 0, "notParticipating": 29, "totalVoted": 431, "majorityVotes": 216}


def without(item: dict, name: str) -> dict:
    return {key: value for key, value in item.items() if key != name}


class Members(unittest.TestCase):
    def setUp(self) -> None:
        directory = Path(tempfile.mkdtemp(prefix="gi-v51-nieznane-"))
        self.addCleanup(shutil.rmtree, directory, True)
        self.store = SourceStore(directory / "store.sqlite3", data_nature="TEST_FIXTURE")
        self.addCleanup(self.store.close)

    def fetch(self, *members: dict):
        answers = {"/term": [{"num": 10, "current": True}], "/MP": list(members), "/clubs": []}

        def sender(url, headers, timeout_seconds, max_response_bytes, **_other):
            data = next(value for tail, value in answers.items() if url.endswith(tail))
            return WireResponse(200, {"content-type": "application/json"}, json.dumps(data).encode("utf-8"))

        return run_source(self.store, SejmMembers(), trigger="manual", sender=sender, now=lambda: NOW,
                          sleeper=lambda _seconds: None, monotonic=lambda: 0.0)

    def member(self, number: int, **fields) -> dict:
        return {"id": number, "firstLastName": "Osoba Testowa %d" % number, "club": "KLUB", **fields}

    def stored(self, number: int) -> tuple:
        record = self.store.record("sejm:10:mp:%d" % number)
        return record["status"], record["payload"]["active"]

    def test_a_missing_field_does_not_end_a_mandate(self) -> None:
        self.fetch(self.member(1), self.member(2, active=None), self.member(3, active="tak"), self.member(4, active=False),
                   self.member(5, active=True))
        self.assertEqual([self.stored(n) for n in range(1, 6)],
                         [("UNKNOWN", None), ("UNKNOWN", None), ("UNKNOWN", None), ("INACTIVE", False), ("ACTIVE", True)])

    def test_stated_values_are_stored_as_before(self) -> None:
        for number, active in ((1, True), (2, False)):          # treść rekordu zapisana wersją 657c90d
            self.store.put_record(Record(
                "sejm:10:mp:%d" % number, "sejm_mp", "sejm-members", "10/%d" % number,
                {"term": 10, "id": number, "name": "Osoba Testowa %d" % number, "last_first_name": None, "club": "KLUB", "active": active,
                 "district_number": None, "district_name": None, "voivodeship": None, "mandate_expiry_date": None}, "a" * 64,
                title="Osoba Testowa %d" % number, document_url="https://api.sejm.gov.pl/sejm/term10/MP/%d" % number,
                api_url="https://api.sejm.gov.pl/sejm/term10/MP/%d" % number, status="ACTIVE" if active else "INACTIVE"),
                run_id="fixture", now="2026-12-01T10:00:00Z", parser_version="1", rights_ref="fixture")
        counters = self.fetch(self.member(1, active=True), self.member(2, active=False)).counters
        self.assertEqual((counters["records_new"], counters["records_revised"], counters["records_unchanged"]), (0, 0, 2))

    def test_the_live_check_uses_the_same_rule(self) -> None:
        self.fetch(self.member(1))
        vote, process = without(VOTING, "notParticipating"), {"number": "3500", "title": "Projekt ustawy", "closureDate": "2026-12-18"}
        for record in (voting_record(10, vote, "a" * 64, "v"), process_record(10, process, "a" * 64, "process")[0]):
            self.store.put_record(record, run_id="fixture", now="2026-12-18T20:00:00Z", parser_version="1", rights_ref="fixture")
        for check, adapter, answer in ((live_check.check_members, SejmMembers(), {"club": "KLUB"}),
                                       (live_check.check_votings, SejmVotings(), vote),
                                       (live_check.check_processes, SejmLegislation(), process)):
            client = mock.Mock(**{"get_json.return_value": (answer, None)})
            with self.subTest(check=check.__name__), mock.patch.object(live_check, "_client", return_value=client):
                self.assertTrue(check(self.store, adapter)[0]["match"])


class Processes(unittest.TestCase):
    def status(self, **fields) -> str:
        return process_record(10, {"number": "3500", "title": "Projekt ustawy", **fields}, "a" * 64, "process")[0].status

    def test_a_closed_process_without_the_outcome_is_not_a_failed_one(self) -> None:
        self.assertEqual(self.status(closureDate="2026-12-18"), "UNKNOWN")
        self.assertEqual(self.status(closureDate="2026-12-18", passed=None), "UNKNOWN")
        self.assertEqual(self.status(closureDate="2026-12-18", passed=False), "CLOSED_WITHOUT_ADOPTION")
        self.assertEqual(self.status(closureDate="2026-12-18", passed=True), "PASSED")
        self.assertEqual((self.status(passed=False), self.status()), ("IN_PROGRESS", "IN_PROGRESS"))

    def phases(self, *stages: dict, **fields) -> list:
        record = process_record(10, {"number": "3500", "title": "Projekt", "stages": list(stages), **fields}, "a" * 64, "process")[0]
        cycle = build_lifecycle({"canonical_id": record.canonical_id, "document_url": record.document_url, "payload": record.payload})
        self.vote = next(p["evidence"] for p in cycle["phases"] if p["phase"] == "SEJM_VOTE")
        self.later = [p["state"] for p in cycle["phases"][6:]]          # Senat, przekazanie, decyzja Prezydenta, ogłoszenie, wejście w życie
        return [(p["state"], p["date"]) for p in cycle["phases"] if p["phase"] in ("SEJM_WORK", "SEJM_VOTE")]

    def test_the_phases_of_a_closed_process_say_only_what_the_source_says(self) -> None:
        # Bez etapu końcowego zamknięty proces miał prace IN_PROGRESS, a głosowanie NOT_REACHED z datą zamknięcia.
        work = {"stageName": "Rozpatrywanie w komisjach", "stageType": "CommitteeWork", "date": "2026-12-10"}
        reading = {"stageName": "II czytanie na posiedzeniu Sejmu", "stageType": "SejmReading", "date": "2026-12-17"}
        for outcome in ({}, {"passed": None}, {"passed": True}):                # bez wyniku albo bez etapu, w którym zapadł
            self.assertEqual(self.phases(work, closureDate="2026-12-18", **outcome),
                             [("CONFIRMED", "2026-12-10"), ("NOT_IN_SOURCE", None)], outcome)
            self.assertEqual(self.later, ["NOT_IN_SOURCE"] * 5, outcome)        # bez wyniku nie wiadomo też, czy będzie Senat
            self.assertEqual(self.phases(closureDate="2026-12-18", **outcome), [("NOT_IN_SOURCE", None)] * 2, outcome)
        self.assertEqual(self.phases(passed=True), [("NOT_IN_SOURCE", None)] * 2)                          # uchwalony, bez daty zamknięcia
        self.assertEqual(self.phases(work, reading, closureDate="2026-12-18", passed=False),
                         [("CONFIRMED", "2026-12-17"), ("CLOSED_WITHOUT_ADOPTION", "2026-12-18")])
        self.assertEqual(self.later, ["NOT_REACHED"] * 5)
        self.phases(closureDate="2026-12-18", passed=True, ELI="MP/2026/1300")
        self.assertEqual(self.later, ["NOT_IN_SOURCE"] * 3 + ["IDENTIFIER_ONLY", "NOT_STATED_IN_SOURCE"])
        self.assertEqual(self.phases(work, dict(reading, decision="skierowano ponownie do komisji"), passed=False),
                         [("IN_PROGRESS", "2026-12-17"), ("NOT_REACHED", None)])                          # proces trwa
        self.assertEqual(self.phases(), [("NOT_REACHED", None)] * 2)
        self.assertEqual(self.later, ["NOT_REACHED"] * 5)

    def test_an_adopted_law_still_waits_for_the_senate(self) -> None:
        # Proces ustawy ma datę zamknięcia już w dniu uchwalenia: wynik jest znany, a Senat i Prezydent są jeszcze przed nią.
        end = {"stageName": "Uchwalono", "stageType": "End", "date": "2026-12-18"}
        self.assertEqual(self.phases(end, closureDate="2026-12-18", passed=True), [("CONFIRMED", None), ("CONFIRMED", "2026-12-18")])
        self.assertEqual(self.later, ["NOT_REACHED"] * 5)

    def test_a_resolution_is_adopted_by_the_decision_of_its_reading(self) -> None:
        # Uchwały nie mają etapu „Uchwalono” (End), który kończy ustawy; wynik głosowania jest decyzją czytania.
        reading = {"stageName": "II czytanie na posiedzeniu Sejmu", "stageType": "SejmReading", "date": "2026-12-17"}
        self.assertEqual(self.phases(dict(reading, decision="uchwalono"), closureDate="2026-12-18", passed=True),
                         [("CONFIRMED", "2026-12-17")] * 2)
        self.assertEqual((self.vote["decision"], self.vote["date_basis"]), ("uchwalono", "data etapu „II czytanie na posiedzeniu Sejmu”"))
        self.assertEqual(self.phases(dict(reading, decision="nie uchwalono"), closureDate="2026-12-18", passed=False),
                         [("CONFIRMED", "2026-12-17"), ("CLOSED_WITHOUT_ADOPTION", "2026-12-18")])


class Votings(unittest.TestCase):
    def test_a_missing_result_is_not_zero_votes(self) -> None:
        self.assertEqual(voting_record(10, VOTING, "a" * 64, "v").payload["no"], 0)                   # zero podane przez źródło
        for name in ("yes", "no", "abstain"):
            with self.subTest(field=name):
                with self.assertRaises(SchemaError):
                    voting_record(10, without(VOTING, name), "a" * 64, "v")
                stage = {"stageName": "Głosowanie", "voting": without(VOTING, name)}
                self.assertIsNone(flatten_stages(10, [stage], "stages")[0]["voting"])

    def test_a_missing_number_of_absentees_is_unknown(self) -> None:
        for name, key in (("notParticipating", "not_participating"), ("present", "present"), ("totalVoted", "total_voted")):
            with self.subTest(field=name):
                self.assertEqual(voting_record(10, VOTING, "a" * 64, "v").payload[key], VOTING[name])
                for item in (without(VOTING, name), dict(VOTING, **{name: None})):
                    self.assertIsNone(voting_record(10, item, "a" * 64, "v").payload[key])
                with self.assertRaises(SchemaError):
                    voting_record(10, dict(VOTING, **{name: "29"}), "a" * 64, "v")


if __name__ == "__main__":
    unittest.main()
