"""Skrót głosowania w API niesie wynik każdego rodzaju — regresja 20 XII 2026 (port z aplikacji GI).

Pomiar API Sejmu (gałąź diagnostyczna, 20 XII): 72/129 (ON_LIST) ma za/przeciw/wstrzymało się równe 0, a wynik w
`votingOptions` (213, 108, 31) i `againstAll` (12); głosowania kworum (72/28, 70/12) mają za/przeciw 0 i `present`
422/445. Lista głosowań, przegląd dnia i strona głosowania w API (`_voting_brief`) nie przekazywały `options`,
`against_all` ani `present`, więc interfejs aplikacji GI pokazywał oba rodzaje jako „Za: 0, Przeciw: 0”. Moduł api.py
jest wspólny z aplikacją GI (tam poprawiony jest też widok). Testy padają na 955a223 i przechodzą z poprawką.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gi_sources.adapters.sejm import voting_record  # noqa: E402
from gi_sources.api import Api  # noqa: E402

ON_LIST = {"abstain": 0, "againstAll": 12, "date": "2026-12-18T18:07:52", "kind": "ON_LIST", "majorityType": "ABSOLUTE_MAJORITY",
           "majorityVotes": 183, "no": 0, "notParticipating": 96, "present": 0, "sitting": 72, "sittingDay": 2, "term": 10,
           "title": "Wyznaczenie przedstawiciela w Krajowej Radzie do spraw Usług Cyfrowych",
           "topic": "Wyznaczenie przedstawiciela w Krajowej Radzie do spraw Usług Cyfrowych", "totalVoted": 364,
           "votingNumber": 129, "yes": 0,
           "votingOptions": [{"option": "GIERADA ARTUR", "optionIndex": 1, "votes": 213},
                             {"option": "KOPOCZEK REMIGIUSZ", "optionIndex": 2, "votes": 108},
                             {"option": "LEWANDOWSKI PAWEŁ", "optionIndex": 3, "votes": 31}]}
QUORUM = {"abstain": 0, "date": "2026-12-18T16:03:08", "kind": "ELECTRONIC", "majorityType": "SIMPLE_MAJORITY", "majorityVotes": 230,
          "no": 0, "notParticipating": 38, "present": 422, "sitting": 72, "sittingDay": 2, "term": 10,
          "title": "72. posiedzenie Sejmu Rzeczypospolitej Polskiej w dniu 17 i 18 grudnia 2026 r.", "topic": "Głosowanie kworum",
          "totalVoted": 0, "votingNumber": 28, "yes": 0}
ORDINARY = {"abstain": 2, "date": "2026-12-18T15:00:00", "kind": "ELECTRONIC", "majorityType": "SIMPLE_MAJORITY", "majorityVotes": 220,
            "no": 1, "notParticipating": 19, "present": 0, "sitting": 72, "sittingDay": 2, "term": 10,
            "title": "Projekt ustawy", "topic": "głosowanie nad całością projektu", "totalVoted": 441,
            "votingNumber": 20, "yes": 438}


def _api_brief(item: dict) -> dict:
    record = voting_record(10, item, "0" * 64, "votings[0]")
    row = {key: None for key in ("canonical_id", "record_type", "source_id", "title", "status", "occurred_at", "published_at",
                                 "source_updated_at", "effective_from", "effective_to", "document_url", "api_url", "revision",
                                 "validation_status", "first_fetched_at", "last_fetched_at", "last_changed_at")}
    row.update(canonical_id=record.canonical_id, title=record.title, payload=record.payload)
    return Api._voting_brief(row)


class ApiCarriesTheResultOfEveryKind(unittest.TestCase):
    def test_list_voting_brief_has_options_and_against_all(self) -> None:
        item = _api_brief(ON_LIST)
        self.assertEqual([(option["option"], option["votes"]) for option in item["options"]],
                         [("GIERADA ARTUR", 213), ("KOPOCZEK REMIGIUSZ", 108), ("LEWANDOWSKI PAWEŁ", 31)])
        self.assertEqual(item["against_all"], 12)

    def test_quorum_brief_has_present(self) -> None:
        self.assertEqual(_api_brief(QUORUM)["present"], 422)


if __name__ == "__main__":
    unittest.main()
