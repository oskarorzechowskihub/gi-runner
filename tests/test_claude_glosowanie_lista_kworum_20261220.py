"""Zdanie o głosowaniu zgodne z jego rodzajem — regresja 20 XII 2026.

Pakiet GI dostarczony 18 XII 2026 podał dwa głosowania jako „za 0, przeciw 0, wstrzymało się 0”:
- 72/129 „Wyznaczenie przedstawiciela w Krajowej Radzie do spraw Usług Cyfrowych” — głosowanie na liście (ON_LIST):
  wynik to głosy na kandydatów (213, 108, 31) i „przeciw wszystkim” (12), pola za/przeciw są w źródle zerami;
- 72/28 „Głosowanie kworum” — posłowie potwierdzają tylko obecność (422 obecnych), nie ma wniosku.
Takich głosowań kworum było w posiedzeniach 68–72 sześć. Kształty odpowiedzi poniżej to pola z API Sejmu (pomiar
gałęzią diagnostyczną 20 XII, bez listy imiennej). Każdy test pada na 4d06c85 i przechodzi z poprawką.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gi_sources.adapters.sejm import voting_record  # noqa: E402
from gi_sources.newsroom import _sentence  # noqa: E402

ON_LIST = {"abstain": 0, "againstAll": 12, "date": "2026-12-18T18:07:52", "kind": "ON_LIST", "majorityType": "ABSOLUTE_MAJORITY",
           "majorityVotes": 183, "no": 0, "notParticipating": 96, "present": 0, "sitting": 72, "sittingDay": 2, "term": 10,
           "title": "Wyznaczenie przedstawiciela w Krajowej Radzie do spraw Usług Cyfrowych (druki nr 3456, 3457, 3458, 3462, 3463 i 3464)",
           "topic": "Wyznaczenie przedstawiciela w Krajowej Radzie do spraw Usług Cyfrowych", "totalVoted": 364,
           "votingNumber": 129, "yes": 0,
           "votingOptions": [{"option": "GIERADA ARTUR", "optionIndex": 1, "votes": 213},
                             {"option": "KOPOCZEK REMIGIUSZ", "optionIndex": 2, "votes": 108},
                             {"option": "LEWANDOWSKI PAWEŁ", "optionIndex": 3, "votes": 31}]}
QUORUM = {"abstain": 0, "date": "2026-12-18T16:03:08", "kind": "ELECTRONIC", "majorityType": "SIMPLE_MAJORITY", "majorityVotes": 230,
          "no": 0, "notParticipating": 38, "present": 422, "sitting": 72, "sittingDay": 2, "term": 10,
          "title": "72. posiedzenie Sejmu Rzeczypospolitej Polskiej w dniu 17 i 18 grudnia 2026 r.", "topic": "Głosowanie kworum",
          "totalVoted": 422, "votingNumber": 28, "yes": 0}
ORDINARY = {"abstain": 8, "date": "2026-12-18T12:00:00", "kind": "ELECTRONIC", "majorityType": "SIMPLE_MAJORITY", "majorityVotes": 210,
            "no": 0, "notParticipating": 33, "present": 0, "sitting": 72, "sittingDay": 2, "term": 10,
            "title": "Pkt. 3 Wniosek", "topic": "głosowanie nad przyjęciem wniosku z druku 3506", "totalVoted": 427,
            "votingNumber": 30, "yes": 419}


def sentence(item: dict) -> str:
    record = voting_record(10, item, "0" * 64, "votings[0]")
    return _sentence({"record_type": record.record_type, "title": record.title, "payload": record.payload})


class VotingSentence(unittest.TestCase):
    def test_a_vote_on_a_list_gives_the_votes_for_each_entry(self) -> None:
        text = sentence(ON_LIST)
        # przed poprawką: „… Wynik: za 0, przeciw 0, wstrzymało się 0.”
        self.assertNotIn("za 0, przeciw 0", text)
        self.assertTrue(text.endswith("Wynik: głosowanie na liście (wymagane: 183): GIERADA ARTUR — 213, KOPOCZEK REMIGIUSZ — 108, "
                                      "LEWANDOWSKI PAWEŁ — 31, przeciw wszystkim — 12."), text)

    def test_a_quorum_check_gives_the_number_present(self) -> None:
        text = sentence(QUORUM)
        self.assertNotIn("za 0, przeciw 0", text)
        self.assertEqual(text, "Sejm głosował: 72. posiedzenie Sejmu Rzeczypospolitej Polskiej w dniu 17 i 18 grudnia 2026 r. — "
                               "Głosowanie kworum. Wynik: sprawdzenie kworum — obecnych 422.")

    def test_a_quorum_check_without_the_number_present_says_so(self) -> None:
        # Brak pola zapisywał się jako 0, więc zdanie wracało do „za 0, przeciw 0, wstrzymało się 0”.
        text = sentence({key: value for key, value in QUORUM.items() if key != "present"})
        self.assertTrue(text.endswith("Wynik: sprawdzenie kworum — obecnych: brak liczby w źródle."), text)
        self.assertTrue(sentence(dict(QUORUM, present=0)).endswith("Wynik: za 0, przeciw 0, wstrzymało się 0."))   # zero podane wprost

    def test_an_ordinary_vote_is_unchanged(self) -> None:
        self.assertEqual(sentence(ORDINARY), "Sejm głosował: Pkt. 3 Wniosek — głosowanie nad przyjęciem wniosku z druku 3506. "
                                             "Wynik: za 419, przeciw 0, wstrzymało się 8.")


if __name__ == "__main__":
    unittest.main()
