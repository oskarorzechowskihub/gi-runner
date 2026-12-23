"""Etapy procesów Sejmu, które nie są ustawą, i data zamknięcia w eksporcie portalu — regresja 23 XII 2026.

Uchwała, wniosek, informacja albo sprawozdanie nie idzie do Senatu ani do Prezydenta, a oś etapów podawała przy nich
„nieosiągnięty” (NOT_REACHED), czyli zapowiadała etapy, których nie będzie; ogłoszenie z Monitora Polskiego miało etykietę
„w Dzienniku Ustaw”. Eksport portalu nie mówił też, że proces zamknięto, więc proces zamknięty bez podanego wyniku wyglądał jak
trwający. Procesy syntetyczne w kształcie API Sejmu, bez sieci."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from gi_sources import portal_contract_v2
from gi_sources.adapters.sejm import process_record
from gi_sources.lifecycle import ELI_SOURCE, SEJM_SOURCE, build_lifecycle
from gi_sources.portal_export import build_export
from gi_sources.store import Record
from test_claude_v51_newsroom_20261220 import EDITION, GOOD, NOW, Base

WORK = {"stageName": "Rozpatrywanie w komisjach", "stageType": "CommitteeWork", "date": "2026-12-10"}
ADOPTED = {"stageName": "II czytanie na posiedzeniu Sejmu", "stageType": "SejmReading", "date": "2026-12-17", "decision": "uchwalono"}
CLOSED = {"closureDate": "2026-12-18"}
LAW_ONLY = ("SENATE", "TO_PRESIDENT", "PRESIDENT_DECISION")
DU, MP = "Ogłoszenie w Dzienniku Ustaw (ELI)", "Ogłoszenie w Monitorze Polskim (ELI)"


def process(*stages: dict, kind: str | None = None, code: str | None = None, title: str = "Proces testowy", number: str = "3500", **fields):
    item = {"number": number, "title": title, "documentType": kind, "documentTypeEnum": code, "stages": list(stages), **fields}
    return process_record(10, item, GOOD, "process")[0]


def lifecycle(record: Record, *acts: dict) -> dict:
    return build_lifecycle({"canonical_id": record.canonical_id, "document_url": record.document_url, "title": record.title,
                            "payload": record.payload}, acts=acts)


class PhasesOfAProcessThatIsNotALaw(unittest.TestCase):
    def states(self, *stages: dict, acts: tuple = (), **fields) -> list[str]:
        """Stany kolejno: Senat, przekazanie Prezydentowi, decyzja Prezydenta, ogłoszenie, wejście w życie."""
        return [phase["state"] for phase in lifecycle(process(*stages, **fields), *acts)["phases"][6:]]

    def test_only_a_law_goes_to_the_senate_and_the_president(self) -> None:
        kinds = [{"code": "DRAFT_RESOLUTION"}, {"code": "CONSTITUTIONAL_TRIBUNAL_RULING"}, {"code": "OTHER", "kind": "sprawozdanie"}]
        kinds += [{"kind": kind} for kind in ("projekt uchwały", "Projekt uchwały", "wniosek", "wniosek (bez druku)", "informacja rządowa",
                                              "informacja innych organów", "zawiadomienie", "sprawozdanie")]
        for kind in kinds:
            with self.subTest(**kind):
                self.assertEqual(self.states(WORK, **kind), ["NOT_APPLICABLE"] * 3 + ["NOT_REACHED"] * 2)       # w toku
                for outcome in ({}, {"passed": True}, {"passed": False}):                                        # zamknięty bez ELI
                    self.assertEqual(self.states(WORK, **CLOSED, **outcome, **kind), ["NOT_APPLICABLE"] * 3 + ["NOT_IN_SOURCE"] * 2)
                self.assertEqual(self.states(WORK, ADOPTED, passed=True, **kind), ["NOT_APPLICABLE"] * 3 + ["NOT_IN_SOURCE"] * 2)

    def test_a_law_and_an_unknown_kind_stay_as_they_were(self) -> None:
        end = {"stageName": "Uchwalono", "stageType": "End", "date": "2026-12-18"}
        for kind in ({"code": "BILL"}, {"code": "BILL", "kind": "wniosek"}, {"kind": "projekt ustawy"}, {"kind": "Rządowy projekt ustawy"},
                     {"code": "OTHER"}, {"kind": "nowy rodzaj dokumentu"}, {}):
            with self.subTest(**kind):
                self.assertEqual(self.states(WORK, **kind), ["NOT_REACHED"] * 5)
                self.assertEqual(self.states(WORK, end, passed=True, **CLOSED, **kind), ["NOT_REACHED"] * 5)     # czeka na Senat
                self.assertEqual(self.states(WORK, passed=False, **CLOSED, **kind), ["NOT_REACHED"] * 5)         # odrzucona
                self.assertEqual(self.states(WORK, **CLOSED, **kind), ["NOT_IN_SOURCE"] * 5)                     # wynik nieznany

    def test_the_senate_may_consent_to_an_appointment(self) -> None:
        # Senat wyraża zgodę np. na powołanie Rzecznika Praw Obywatelskich; Prezydent takiego wniosku nie podpisuje.
        for fields in ({"kind": "wniosek", "title": "Wniosek o powołanie Rzecznika Praw Obywatelskich"},
                       {"kind": "wniosek (bez druku)", "title": "WNIOSEK W SPRAWIE ODWOŁANIA PREZESA INSTYTUTU PAMIĘCI NARODOWEJ"},
                       {"kind": "lista kandydatów", "title": "Kandydaci na stanowisko Prezesa Najwyższej Izby Kontroli"}):
            with self.subTest(**fields):
                self.assertEqual(self.states(WORK, **fields), ["NOT_REACHED", "NOT_APPLICABLE", "NOT_APPLICABLE", "NOT_REACHED", "NOT_REACHED"])
                self.assertEqual(self.states(WORK, **CLOSED, **fields)[:3], ["NOT_IN_SOURCE", "NOT_APPLICABLE", "NOT_APPLICABLE"])
        for fields in ({"kind": "wniosek", "title": "Wniosek o wyrażenie wotum nieufności wobec ministra"},
                       {"kind": "projekt uchwały", "code": "DRAFT_RESOLUTION", "title": "Projekt uchwały w sprawie powołania komisji śledczej"}):
            with self.subTest(**fields):
                self.assertEqual(self.states(WORK, **fields)[:3], ["NOT_APPLICABLE"] * 3)

    def test_a_stage_given_by_the_source_always_counts(self) -> None:
        senate = {"stageName": "Stanowisko Senatu", "stageType": "SenatePosition", "date": "2026-12-19"}
        sent = {"stageName": "Przekazano Prezydentowi", "stageType": "ToPresident", "date": "2026-12-20"}
        for last, state in (({"stageName": "Podpis", "stageType": "PresidentSignature", "date": "2026-12-21"}, "SIGNED"),
                            ({"stageName": "Weto", "stageType": "Veto", "date": "2026-12-21"}, "VETOED")):
            self.assertEqual(self.states(senate, sent, last, kind="wniosek")[:3], ["CONFIRMED", "CONFIRMED", state])
        self.assertEqual(self.states(senate, sent, kind="wniosek")[:3], ["CONFIRMED", "CONFIRMED", "PENDING"])


class NameOfTheJournal(unittest.TestCase):
    def publication(self, record: Record, *acts: dict) -> tuple:
        cycle = lifecycle(record, *acts)
        phase = cycle["phases"][9]
        return phase["phase"], phase["state"], phase["label"], cycle["current_label"]

    def test_the_label_names_the_journal_of_the_act(self) -> None:
        for eli, label in (("MP/2026/1300", MP), ("DU/2026/1300", DU)):
            record = process(ADOPTED, code="DRAFT_RESOLUTION", passed=True, ELI=eli, **CLOSED)
            act = {"canonical_id": "eli:" + eli, "published_at": "2026-12-20", "document_url": "https://isap.sejm.gov.pl/1"}
            with self.subTest(eli=eli):
                self.assertEqual(self.publication(record), ("PUBLICATION", "IDENTIFIER_ONLY", label, "Głosowanie końcowe w Sejmie"))
                self.assertEqual(self.publication(record, act), ("PUBLICATION", "CONFIRMED", label, label))
        self.assertEqual(self.publication(process(WORK, code="DRAFT_RESOLUTION")), ("PUBLICATION", "NOT_REACHED", DU, "Druk sejmowy"))


class ProcessInThePortalExport(Base):
    SOURCES = (SEJM_SOURCE, ELI_SOURCE)

    def test_the_export_says_when_a_process_was_closed(self) -> None:
        unknown = process(WORK, code="BILL", number="1", **CLOSED)                      # zamknięty, wyniku źródło nie podaje
        adopted = process(ADOPTED, code="DRAFT_RESOLUTION", number="2", passed=True, ELI="MP/2026/1300", **CLOSED)
        for record in (unknown, adopted, process(WORK, code="BILL", number="3")):
            self.put(record)
        index = build_export(self.store, self.adapters, now=NOW, edition=EDITION, permitted=self.SOURCES)
        items = {item["number"]: item for item in index["legislation"]["items"]}
        self.assertEqual({number: item["closure_date"] for number, item in items.items()}, {"1": "2026-12-18", "2": "2026-12-18", "3": None})
        self.assertEqual({number: [p["state"] for p in item["phases"]][6:9] for number, item in items.items()},
                         {"1": ["NOT_IN_SOURCE"] * 3, "2": ["NOT_APPLICABLE"] * 3, "3": ["NOT_REACHED"] * 3})
        self.assertEqual(portal_contract_v2.upgrade(index)["legislation"], index["legislation"])      # kontrakt 2 przenosi listę bez zmian


if __name__ == "__main__":
    unittest.main()
