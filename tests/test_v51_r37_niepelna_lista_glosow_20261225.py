"""V51 R37: niepełna lista głosów posłów nie jest kompletnym arkuszem i nie kasuje zapisanych głosów.

Szczegół głosowania elektronicznego Sejmu (/term10/votings/{posiedzenie}/{numer}) podaje wynik (yes, no, abstain) i listę
głosów posłów (votes). Na cc2fa6e lista była zapisywana bez porównania z wynikiem z tej samej odpowiedzi: pusta albo ucięta
lista dawała rekord sejm_voting_votes ze statusem COMPLETE (API: individual_votes.state = AVAILABLE), przebieg OK, głosowanie
znikało z kolejki szczegółów i nie wracało; ponowny odczyt na żądanie (fetch-votes) z uciętą listą kasował wcześniej zapisane
pełne głosy (replace_votes). Oczekiwanie: odpowiedź, w której głosów YES/NO/ABSTAIN jest mniej, niż ta sama odpowiedź podaje
w wyniku, niczego nie zapisuje ani nie kasuje; głosowanie wraca na koniec kolejki jak szczegół, którego nie udało się pobrać
(VOTES_INCOMPLETE; przebieg PARTIAL), po max_detail_attempts jest porzucone z odrzuceniem, a pełna odpowiedź zapisuje się jak
dotąd. Dane TEST_FIXTURE, bez sieci.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from gi_sources.adapters.sejm import SejmVotings  # noqa: E402
from test_claude_review_sources_20261218 import SEJM, SejmCase, reply, voting  # noqa: E402

SHEET = "sejm:10:voting-votes:69:20"


def answer(votes):
    data = voting(69, 20)
    data.update({"yes": 2, "no": 1, "abstain": 0, "present": 3, "totalVoted": 3, "majorityVotes": 2})
    every = [{"MP": 1, "vote": "YES", "firstName": "Jan", "lastName": "Testowy", "club": "K1"},
             {"MP": 2, "vote": "YES", "firstName": "Anna", "lastName": "Testowa", "club": "K1"},
             {"MP": 3, "vote": "NO", "firstName": "Ewa", "lastName": "Próbna", "club": "K2"},
             {"MP": 4, "vote": "ABSENT", "firstName": "Piotr", "lastName": "Próbny", "club": "K2"}]
    data["votes"] = every[:votes]
    return data


class IncompleteVoteSheet(SejmCase):
    def setUp(self) -> None:
        super().setUp()
        self.source.on(SEJM + r"/term10/votings$", reply([{"proceeding": 69, "date": "2026-11-21", "votingsNum": 1}]))
        self.store.set_checkpoint("sejm-votings", "day_counts", {"69|2026-11-21": 1}, self.now_text())

    def detail(self, *answers) -> None:
        self.source.on(SEJM + r"/term10/votings/69/20$", *[reply(item) for item in answers])

    def queue(self, name="pending_details") -> None:
        self.store.set_checkpoint("sejm-votings", name, [[69, 20]], self.now_text())

    def run_once(self):
        result = self.run_adapter(SejmVotings())
        self.clock.advance(300)
        return result

    def votes(self) -> int:
        return self.count("SELECT COUNT(*) FROM voting_votes WHERE canonical_id=?", SHEET)

    def test_an_empty_list_is_not_a_complete_sheet(self) -> None:
        self.detail(answer(0))
        self.queue()
        self.assertEqual(self.run_once().status, "PARTIAL")
        self.assertIsNone(self.store.record(SHEET))                            # API: NOT_FETCHED_YET, nie AVAILABLE z []
        self.assertEqual(self.store.checkpoint("sejm-votings", "pending_details"), [[69, 20]])
        self.assertIn("VOTES_INCOMPLETE", self.notes("sejm-votings"))

    def test_the_full_list_arriving_later_is_stored(self) -> None:
        self.detail(answer(0), answer(4))
        self.queue()
        self.run_once()
        self.assertIn(self.run_once().status, ("OK", "OK_NO_CHANGE"))
        self.assertEqual((self.store.record(SHEET)["payload"]["votes_count"], self.votes()), (4, 4))
        self.assertEqual(self.store.checkpoint("sejm-votings", "pending_details"), [])

    def test_a_list_that_stays_short_is_given_up_not_stored(self) -> None:
        self.detail(answer(2))
        self.queue()
        for _ in range(SejmVotings.max_detail_attempts):
            self.run_once()
        self.assertIsNone(self.store.record(SHEET))
        self.assertEqual(self.store.checkpoint("sejm-votings", "pending_details"), [])
        self.assertIn("VOTES_INCOMPLETE:GIVEN_UP", self.notes("sejm-votings"))

    def test_a_cut_reread_does_not_erase_the_stored_votes(self) -> None:
        self.detail(answer(4), answer(1))
        self.queue()
        self.run_once()
        self.assertEqual(self.votes(), 4)
        revision = self.store.record(SHEET)["revision"]
        self.queue("priority_details")                                        # POST .../fetch-votes
        self.run_once()
        self.assertEqual(self.votes(), 4)
        self.assertEqual(self.store.record(SHEET)["revision"], revision)

    def many(self, numbers, short) -> None:
        self.source.on(SEJM + r"/term10/votings/69/(\d+)$",
                       lambda _url, match: reply(dict(answer(2 if short(int(match.group(1))) else 4), votingNumber=int(match.group(1)))))
        self.store.set_checkpoint("sejm-votings", "pending_details", [[69, number] for number in numbers], self.now_text())

    def asked(self) -> list[int]:
        return [int(url.rsplit("/", 1)[1]) for url in self.source.urls(r"/votings/69/\d+$")]

    def test_a_source_cutting_every_sheet_for_a_while_loses_no_voting(self) -> None:
        """R52-GI-92: the run stops at the first incomplete sheet on purpose. Going on would take one attempt from every
        voting in the queue in each run, and a fault of the source lasting three runs would empty the queue."""
        broken = [True]
        self.many(range(1, 31), lambda _number: broken[0])
        for _ in range(3):
            self.source.calls.clear()
            self.assertEqual(self.run_once().status, "PARTIAL")
            self.assertEqual(len(self.asked()), 1)
        broken[0] = False
        self.run_once()
        self.assertEqual(self.count("SELECT COUNT(*) FROM records WHERE record_type='sejm_voting_votes'"), 30)
        self.assertEqual(self.store.checkpoint("sejm-votings", "pending_details"), [])

    def test_a_run_asks_for_a_limited_number_of_votings_priority_first(self) -> None:
        self.many(range(1, 61), lambda _number: False)
        self.store.set_checkpoint("sejm-votings", "priority_details", [[69, 50], [69, 55]], self.now_text())
        self.assertEqual(self.run_once().status, "PARTIAL")
        asked = self.asked()
        self.assertEqual((asked[:4], len(asked), len(set(asked))), ([50, 55, 1, 2], SejmVotings.max_details_per_run, len(asked)))

    def test_absent_rows_do_not_make_up_for_the_missing_votes(self) -> None:
        cut = answer(1)
        cut["votes"] += [{"MP": number, "vote": "ABSENT", "firstName": "Jan", "lastName": "Nieobecny", "club": "K1"} for number in (6, 7, 8)]
        self.detail(cut)
        self.queue()
        self.assertEqual(self.run_once().status, "PARTIAL")
        self.assertIsNone(self.store.record(SHEET))

    def test_a_cut_reread_of_a_quorum_check_does_not_erase_the_stored_votes(self) -> None:
        def quorum(rows):
            data = dict(answer(0), yes=0, no=0, abstain=0, present=2, totalVoted=2)
            data["votes"] = [{"MP": number, "vote": vote, "firstName": "Jan", "lastName": "Testowy", "club": "K1"}
                             for number, vote in ((1, "PRESENT"), (2, "PRESENT"), (3, "ABSENT"))][:rows]
            return data
        self.detail(quorum(3), quorum(0), quorum(3))
        self.queue()
        self.assertIn(self.run_once().status, ("OK", "OK_NO_CHANGE"))
        self.assertEqual(self.votes(), 3)
        self.queue("priority_details")
        self.assertEqual(self.run_once().status, "PARTIAL")
        self.assertEqual(self.votes(), 3)
        self.assertIn(self.run_once().status, ("OK", "OK_NO_CHANGE"))
        self.assertEqual(self.store.checkpoint("sejm-votings", "pending_details"), [])

    def test_rows_beyond_the_result_and_other_kinds_are_stored_as_before(self) -> None:
        listed = answer(4)
        listed.update({"kind": "ON_LIST", "yes": 5, "no": 0, "abstain": 0})
        self.detail(listed)
        self.queue()
        self.assertIn(self.run_once().status, ("OK", "OK_NO_CHANGE"))
        self.assertEqual(self.votes(), 4)

    def test_a_malformed_row_is_one_rejected_row_not_a_failed_source(self) -> None:
        listed = answer(4)
        listed["votes"].append({"MP": 5, "vote": ["YES"], "firstName": "Zły", "lastName": "Wiersz", "club": "K2"})
        self.detail(listed)
        self.queue()
        self.assertIn(self.run_once().status, ("OK", "OK_NO_CHANGE", "PARTIAL"))
        self.assertEqual((self.votes(), self.store.checkpoint("sejm-votings", "pending_details")), (4, []))


if __name__ == "__main__":
    unittest.main()
