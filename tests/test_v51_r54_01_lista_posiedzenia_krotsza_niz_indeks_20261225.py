"""V51 R54-01: lista głosowań posiedzenia krótsza niż indeks nie jest całym posiedzeniem.

Głosowania Sejmu: przebieg czyta indeks /term10/votings (liczba głosowań votingsNum dla każdego dnia posiedzenia), a dla
posiedzeń, których liczby różnią się od zapamiętanych (punkt kontrolny day_counts), listę /term10/votings/{posiedzenie}.
Na 886cec3 (i 6c673f2) po odczycie listy day_counts przyjmowało liczby z indeksu bez porównania z długością listy: lista
opóźniona względem indeksu (np. 2 z 3 głosowań dnia) dawała przebieg OK, a brakujące głosowanie nie było już nigdy czytane
(liczby zgodne, posiedzenie nie wraca do odczytu) — najczęściej ostatnie głosowania dnia, po których liczba się nie zmienia.
Oczekiwanie: lista krótsza niż suma liczb indeksu dla posiedzenia nie zalicza jego liczb (posiedzenie wraca w następnym
przebiegu, PARTIAL SITTING_LIST_SHORT, notatka sitting_list_short); po max_detail_attempts kolejnych krótkich listach
posiedzenie jest porzucone z odrzuceniem SITTING_LIST_SHORT:GIVEN_UP (widocznym w incomplete.unrecovered_details), jak
szczegół głosowania (R37). Lista pełna albo dłuższa (świeższa niż indeks) działa jak dotąd; pozycja odrzucona przy
walidacji jest na liście, więc nie jest brakiem. Dane TEST_FIXTURE, bez sieci.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from gi_sources.adapters.sejm import SejmVotings  # noqa: E402
from gi_sources.incomplete import unrecovered_details  # noqa: E402
from test_claude_review_sources_20261218 import SEJM, SejmCase, reply, voting  # noqa: E402


class SittingListShorterThanIndex(SejmCase):
    def setUp(self) -> None:
        super().setUp()
        self.index(3)
        self.source.on(SEJM + r"/term10/votings/68$", reply([dict(voting(68, 1), date="2026-11-07T10:01:00")]))
        self.source.on(SEJM + r"/term10/votings/(\d+)/(\d+)$", lambda _url, match: reply(voting(int(match.group(1)), int(match.group(2)))))

    def index(self, count: int) -> None:
        self.source.on(SEJM + r"/term10/votings$", reply([{"proceeding": 68, "date": "2026-11-07", "votingsNum": 1},
                                                          {"proceeding": 69, "date": "2026-11-21", "votingsNum": count}]))

    def lists(self, *lengths: int) -> None:
        self.source.on(SEJM + r"/term10/votings/69$", *[reply([voting(69, n) for n in range(1, length + 1)]) for length in lengths])

    def run_once(self):
        result = self.run_adapter(SejmVotings())
        self.clock.advance(300)
        return result

    def stored(self, number: int) -> bool:
        return self.store.record("sejm:10:voting:69:%d" % number) is not None

    def counts(self) -> dict:
        return self.store.checkpoint("sejm-votings", "day_counts") or {}

    def fetches(self) -> int:
        return len(self.source.urls(r"/votings/69$"))

    def test_a_late_list_is_read_again_and_the_missing_voting_arrives(self) -> None:
        self.lists(2, 3)
        self.assertEqual(self.run_once().status, "PARTIAL")
        self.assertFalse(self.stored(3))
        self.assertNotIn("69|2026-11-21", self.counts())
        notes = self.notes("sejm-votings")
        self.assertIn("SITTING_LIST_SHORT", notes)
        self.assertIn("sitting_list_short", notes)
        self.assertEqual(self.run_once().status, "OK")
        self.assertTrue(self.stored(3))
        self.assertEqual(self.counts()["69|2026-11-21"], 3)
        self.assertEqual(self.store.checkpoint("sejm-votings", "short_listings"), {})
        self.run_once()
        self.assertEqual(self.fetches(), 2)                                     # nothing read a third time

    def test_a_count_that_grew_keeps_the_old_count_until_the_list_catches_up(self) -> None:
        self.lists(2, 2, 3)
        self.index(2)
        self.run_once()
        self.assertEqual(self.counts()["69|2026-11-21"], 2)
        self.index(3)                                                           # one more voting on the same day
        self.assertEqual(self.run_once().status, "PARTIAL")
        self.assertEqual(self.counts()["69|2026-11-21"], 2)
        self.run_once()
        self.assertTrue(self.stored(3))
        self.assertEqual(self.counts()["69|2026-11-21"], 3)

    def test_a_list_that_stays_short_is_given_up_and_reported(self) -> None:
        self.lists(2)
        statuses = [self.run_once().status for _ in range(SejmVotings.max_detail_attempts)]
        self.assertEqual(statuses[:-1], ["PARTIAL"] * (SejmVotings.max_detail_attempts - 1))
        self.assertEqual(self.counts()["69|2026-11-21"], 3)
        self.assertEqual(self.store.checkpoint("sejm-votings", "short_listings"), {})
        self.assertIn("SITTING_LIST_SHORT:GIVEN_UP", self.notes("sejm-votings"))
        lost = unrecovered_details(self.store, "2000-01-01T00:00:00Z", "2100-01-01T00:00:00Z")
        self.assertEqual([(entry["source_id"], [item["where"] for item in entry["given_up"]]) for entry in lost],
                         [("sejm-votings", ["votings/69"])])
        before = self.fetches()
        self.run_once()
        self.assertEqual(self.fetches(), before)                                # given up: not read in every run

    def test_a_new_short_episode_gets_all_its_attempts(self) -> None:
        self.lists(2, 3, 3, 4)
        self.run_once()
        self.run_once()
        self.index(5)
        self.lists(4, 5)
        self.assertEqual(self.run_once().status, "PARTIAL")
        self.assertEqual(self.store.checkpoint("sejm-votings", "short_listings"), {"69": 1})

    def test_a_full_or_fresher_list_is_read_once_as_before(self) -> None:
        for length in (3, 4):
            with self.subTest(listed=length):
                self.store.set_checkpoint("sejm-votings", "day_counts", {}, self.now_text())
                self.source.calls.clear()
                self.lists(length)
                self.assertIn(self.run_once().status, ("OK", "OK_NO_CHANGE"))
                self.assertEqual(self.counts()["69|2026-11-21"], 3)
                self.assertIsNone(self.store.checkpoint("sejm-votings", "short_listings"))
                self.assertNotIn("SITTING_LIST_SHORT", self.notes("sejm-votings"))

    def test_a_rejected_item_is_on_the_list_not_missing(self) -> None:
        bad = dict(voting(69, 3))
        del bad["kind"]
        self.source.on(SEJM + r"/term10/votings/69$", reply([voting(69, 1), voting(69, 2), bad]))
        self.assertEqual(self.run_once().status, "OK")
        self.assertEqual(self.counts()["69|2026-11-21"], 3)
        self.assertNotIn("SITTING_LIST_SHORT", self.notes("sejm-votings"))

    def test_a_full_sitting_is_counted_while_a_short_one_waits(self) -> None:
        self.source.on(SEJM + r"/term10/votings/68$", reply([dict(voting(68, 1), date="2026-11-07T10:01:00")]))
        self.lists(2)
        self.run_once()
        self.assertEqual(self.counts().get("68|2026-11-07"), 1)
        self.assertNotIn("69|2026-11-21", self.counts())


if __name__ == "__main__":
    unittest.main()
