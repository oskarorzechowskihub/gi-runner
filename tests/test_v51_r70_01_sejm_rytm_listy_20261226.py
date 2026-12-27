"""V51 R70-01 i SEJM-UNIQ: niepełna lista posiedzenia ma własny rytm, a brak liczą numery głosowań, nie długość listy.

Głosowania Sejmu, na 9edd4c4a, harmonogram co minutę, indeks 2 głosowania, lista pełna po 20 minutach:
- lista [1] była czytana po 0, 6 i 12 minutach i porzucana (SITTING_LIST_SHORT:GIVEN_UP), zanim źródło ją uzupełniło;
- listy [1, 1], [1, null] i [1, głosowanie innego posiedzenia] uchodziły za pełne, bo liczyła się sama długość.
Drugie głosowanie nie wracało, dopóki indeks się nie zmienił. Samo retry_early=False nie wystarcza: gdy zostają szczegóły
głosowań (błąd 403 albo długa kolejka), VOTE_DETAILS_PENDING wraca po 5 minutach i zużywa próby listy.
Osobny termin musi obowiązywać w każdym przebiegu z harmonogramu, także po inne posiedzenie i przy pustej kolejce szczegółów.
Oczekiwanie: lista jest czytana najwyżej 3 razy co zwykły odstęp źródła, a szczegóły nadal szybko. Dane TEST_FIXTURE, bez sieci.
"""
from __future__ import annotations

import sys
import unittest
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from gi_sources.adapters.sejm import SejmVotings  # noqa: E402
from gi_sources.incomplete import unrecovered_details  # noqa: E402
from gi_sources.runner import Scheduler  # noqa: E402
from gi_sources.transport import WireResponse  # noqa: E402
from test_claude_review_sources_20261218 import SEJM, SejmCase, reply, voting  # noqa: E402

LIST, DETAILS = r"/votings/69$", r"/votings/\d+/\d+$"
FULL = [voting(69, 1), voting(69, 2)]


class SittingListRhythm(SejmCase):
    def setUp(self) -> None:
        super().setUp()
        self.start, self.minute, self.reads = self.clock.now(), 0, []
        self.source.on(SEJM + r"/term10/votings$", reply([{"proceeding": 69, "date": "2026-11-21", "votingsNum": 2}]))
        self.source.on(SEJM + r"/term10/votings/(\d+)/(\d+)$", lambda _url, match: reply(voting(int(match.group(1)), int(match.group(2)))))
        self.scheduler = Scheduler(self.path, {"sejm-votings": SejmVotings()}, sender=self.source, now=self.clock.now,
                                   sleeper=self.clock.sleep, monotonic=self.clock.monotonic)
        self.scheduler.register(self.store)

    def listing(self, first: list, late: int | None, full: list | None = None) -> None:
        """`first` do minuty `late`, potem pełna lista; late=None: nigdy."""
        def answer(_url, _match):
            self.reads.append(self.minute)
            ready = late is not None and self.clock.now() >= self.start + timedelta(minutes=late)
            return reply((full or FULL) if ready else first)
        self.source.on(SEJM + r"/term10/votings/69$", answer)

    def ticks(self, until: int) -> None:
        """Prawdziwy Scheduler.tick co 60 sekund, do minuty `until` włącznie."""
        while self.minute <= until:
            behind = (self.start + timedelta(minutes=self.minute) - self.clock.now()).total_seconds()
            self.clock.advance(max(0.0, behind))
            self.scheduler.tick(self.store)
            self.minute += 1

    def fresh(self, late: int | None, first: list) -> None:
        self.doCleanups()
        self.setUp()
        self.listing(first, late)

    def stored(self, number: int, sitting: int = 69) -> bool:
        return self.store.record("sejm:10:voting:%d:%d" % (sitting, number)) is not None

    def sheets(self) -> int:
        return self.count("SELECT COUNT(*) FROM records WHERE record_type='sejm_voting_votes'")

    def given_up(self) -> list[str]:
        lost = unrecovered_details(self.store, "2000-01-01T00:00:00Z", "2100-01-01T00:00:00Z")
        return [item["where"] for entry in lost for item in entry["given_up"]]

    def test_an_incomplete_list_is_recovered_when_the_source_completes_it(self) -> None:
        for name, first in {"short": [voting(69, 1)], "twice": [voting(69, 1), voting(69, 1)], "null": [voting(69, 1), None],
                            "other sitting": [voting(69, 1), voting(68, 2)]}.items():
            for late in (5, 20, 60):
                with self.subTest(name, late=late):
                    self.fresh(late, first)
                    self.ticks(70)
                    self.assertTrue(self.stored(2))
                    self.assertEqual(self.given_up(), [])
                    self.assertLessEqual(len(self.reads), SejmVotings.max_detail_attempts)
                    self.assertFalse(self.stored(2, sitting=68))            # nie z listy posiedzenia 69

    def test_a_failing_detail_does_not_use_up_the_attempts_of_the_list(self) -> None:
        forbidden = WireResponse(403, {}, b"Forbidden")
        self.source.on(SEJM + r"/term10/votings/69/1$", forbidden, forbidden, reply(voting(69, 1)))
        self.listing([voting(69, 1)], 20)
        self.ticks(15)
        self.assertEqual(self.sheets(), 1)                                  # szczegół ponawiany co 5 minut, jak dotąd
        self.assertEqual(self.reads, [0])
        self.ticks(40)
        self.assertTrue(self.stored(2))
        self.assertEqual(self.given_up(), [])
        self.assertEqual(len(self.reads), 2)

    def test_a_long_queue_of_details_does_not_use_up_the_attempts_of_the_list(self) -> None:
        self.store.set_checkpoint("sejm-votings", "pending_details", [[68, number] for number in range(1, 100)], self.now_text())
        self.listing([voting(69, 1)], 20)
        self.ticks(15)
        self.assertEqual(self.sheets(), 100)                                # 99 z kolejki i 69/1: trzy przebiegi w kwadrans
        self.assertEqual(self.reads, [0])
        self.ticks(40)
        self.assertTrue(self.stored(2))
        self.assertEqual(self.given_up(), [])
        self.assertEqual(len(self.reads), 2)

    def test_the_list_keeps_its_time_while_the_details_go_on(self) -> None:
        """Kolejka na ponad pół godziny: lista wraca w swoim terminie, nie dopiero po ostatnim szczególe."""
        self.store.set_checkpoint("sejm-votings", "pending_details", [[68, number] for number in range(1, 400)], self.now_text())
        self.listing([voting(69, 1)], 20)
        self.ticks(37)
        self.assertTrue(self.store.checkpoint("sejm-votings", "pending_details"))
        self.assertTrue(self.stored(2))
        self.assertEqual(len(self.reads), 2)

    def index(self, *counts: tuple[int, int]) -> None:
        """Liczby głosowań z indeksu od podanych minut: (od minuty, liczba), ..."""
        def answer(_url, _match):
            return reply([{"proceeding": 69, "date": "2026-11-21", "votingsNum": [n for start, n in counts if start <= self.minute][-1]}])
        self.source.on(SEJM + r"/term10/votings$", answer)

    def test_an_index_that_changes_meanwhile_does_not_wait_for_the_list(self) -> None:
        self.store.set_checkpoint("sejm-votings", "pending_details", [[68, number] for number in range(1, 100)], self.now_text())
        self.index((0, 2), (5, 3))
        self.listing([voting(69, 1)], 5, FULL + [voting(69, 3)])
        self.ticks(7)
        self.assertTrue(self.stored(2) and self.stored(3))
        self.assertEqual(self.reads, [0, 6])

    def test_every_state_of_the_index_gets_its_own_attempts(self) -> None:
        """Trwające posiedzenie: indeks rośnie co kwadrans, a lista jest zawsze o jedno głosowanie do tyłu."""
        self.index((0, 2), (15, 4), (30, 6), (45, 8))
        self.store.set_checkpoint("sejm-votings", "pending_details", [[68, number] for number in range(1, 600)], self.now_text())

        def answer(_url, _match):
            self.reads.append(self.minute)
            count = 8 if self.minute >= 60 else (self.minute // 15 + 1) * 2 - 1
            return reply([voting(69, number) for number in range(1, count + 1)])
        self.source.on(SEJM + r"/term10/votings/69$", answer)
        self.ticks(90)
        self.assertGreater(len(self.reads), SejmVotings.max_detail_attempts)
        self.assertTrue(self.stored(8))
        self.assertEqual(self.given_up(), [])

    def test_times_and_attempts_of_a_sitting_no_longer_awaited_are_removed(self) -> None:
        self.store.set_checkpoint("sejm-votings", "day_counts", {"69|2026-11-21": 1}, self.now_text())
        self.store.set_checkpoint("sejm-votings", "pending_details", [[68, number] for number in range(1, 100)], self.now_text())
        self.index((0, 2), (5, 1))                                          # źródło cofnęło liczbę do już przeczytanej
        self.listing([voting(69, 1)], None)
        self.ticks(0)
        self.assertEqual(self.store.checkpoint("sejm-votings", "short_listings"), {"69": 1})
        self.assertIn("69", self.store.checkpoint("sejm-votings", "short_listings_read"))
        self.ticks(12)
        self.assertEqual(self.reads, [0])
        for name in ("short_listings", "short_listings_read"):
            self.assertEqual(self.store.checkpoint("sejm-votings", name), {})

    def two_sittings(self, first: tuple[int, int], second: tuple[int, int]) -> dict[int, list[int]]:
        """Dwa posiedzenia po 2 głosowania; każde: (minuta wejścia do indeksu, minuta pełnej listy)."""
        plan, reads = {69: first, 70: second}, {69: [], 70: []}
        self.store.set_checkpoint("sejm-votings", "pending_details", [[68, number] for number in range(1, 100)], self.now_text())
        self.source.on(SEJM + r"/term10/votings$", lambda _url, _match: reply(
            [{"proceeding": sitting, "date": "2026-11-21", "votingsNum": 2} for sitting, (seen, _full) in plan.items() if self.minute >= seen]))

        def answer(_url, match):
            sitting = int(match.group(1))
            reads[sitting].append(self.minute)
            return reply([voting(sitting, number) for number in ((1, 2) if self.minute >= plan[sitting][1] else (1,))])
        self.source.on(SEJM + r"/term10/votings/(69|70)$", answer)
        return reads

    def test_each_sitting_keeps_its_own_time_when_the_details_are_done(self) -> None:
        """Zwrot 7e1dbedf: kolejka szczegółów pusta, a przebieg po listę 69 zużywał próby listy 70, i odwrotnie."""
        for name, first, second in (("70 later", (0, 20), (11, 67)), ("69 later", (11, 67), (0, 20))):
            with self.subTest(name):
                self.doCleanups()
                self.setUp()
                reads = self.two_sittings(first, second)
                self.ticks(100)
                self.assertTrue(all(self.stored(number, sitting) for sitting in (69, 70) for number in (1, 2)))
                self.assertEqual(self.given_up(), [])
                late, early = (70, 69) if first[0] == 0 else (69, 70)
                self.assertEqual((reads[early], reads[late]), ([0, 31], [12, 43, 74]))

    def test_attempts_of_the_former_program_do_not_count(self) -> None:
        """Baza sprzed tej zmiany: dwie próby zużyte w 6 minut, bez zapisu, kiedy i przy jakim indeksie."""
        self.store.set_checkpoint("sejm-votings", "short_listings", {"69": 2}, self.now_text())
        self.listing([voting(69, 1)], 20)
        self.ticks(40)
        self.assertTrue(self.stored(2))
        self.assertEqual(self.given_up(), [])

    def test_a_list_that_never_grows_is_read_three_times_and_reported(self) -> None:
        for name, first in {"short": [voting(69, 1)], "twice": [voting(69, 1), voting(69, 1)], "null": [voting(69, 1), None]}.items():
            for queue in (0, 99):
                with self.subTest(name, queue=queue):
                    self.fresh(None, first)
                    self.store.set_checkpoint("sejm-votings", "pending_details", [[68, n] for n in range(1, queue + 1)], self.now_text())
                    self.ticks(240)
                    self.assertEqual(len(self.reads), SejmVotings.max_detail_attempts)
                    self.assertGreaterEqual(self.reads[-1], 60)
                    self.assertEqual(self.given_up(), ["votings/69"])
                    for name_ in ("short_listings", "short_listings_read"):
                        self.assertEqual(self.store.checkpoint("sejm-votings", name_), {})

    def test_a_full_list_is_read_once_also_with_a_voting_listed_twice(self) -> None:
        for name, first in {"full": FULL, "one twice": FULL + [voting(69, 2)]}.items():
            with self.subTest(name):
                self.fresh(None, first)
                self.ticks(120)
                self.assertEqual(self.reads, [0])
                self.assertNotIn("SITTING_LIST_SHORT", self.notes("sejm-votings", 10))

    def test_a_voting_with_a_known_number_but_no_kind_is_on_the_list(self) -> None:
        broken = voting(69, 2)
        del broken["kind"]
        self.listing([voting(69, 1), broken], None)
        self.ticks(120)
        self.assertEqual(self.reads, [0])                                   # odrzucona pozycja jest na liście (R54-01)
        self.assertEqual(self.given_up(), [])

    def test_a_voting_of_another_sitting_is_reported_not_stored(self) -> None:
        self.listing(FULL + [voting(68, 7)], None)
        self.ticks(0)
        self.assertFalse(self.stored(7, sitting=68))
        self.assertFalse(self.source.urls(r"/votings/68/7$"))
        self.assertIn("OTHER_SITTING", self.notes("sejm-votings"))


if __name__ == "__main__":
    unittest.main()
