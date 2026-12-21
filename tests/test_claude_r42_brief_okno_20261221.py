"""GI-I24: pakiet redakcyjny — głosowania w oknie (since, until], akt z samą datą ogłoszenia w dokładnie jednym wydaniu.

Oczekiwanie (zapisane przed poprawką, dane fikcyjne, wydania zamykane 16/17/18 XII 18:45 UTC, bez sieci):
- głosowanie dokładnie o 18:45 dnia zamknięcia należy do wydania, które się wtedy zamyka (jak zmiany, GI-051), nie do
  następnego; głosowanie na poprzedniej granicy należy do poprzedniego wydania; każde głosowanie liczone raz
  (dotąd okno [since, until): granica w następnym wydaniu);
- akt ogłoszony 17 XII i wczytany 17 XII 10:00 jest w wydaniu 17 XII i nie powtarza się w wydaniu 18 XII
  (dotąd był w obu: lista porównywała tylko dzień ogłoszenia z [dzień since, dzień until]);
- akt ogłoszony 17 XII, ale wczytany dopiero 17 XII 20:00 (po zamknięciu) nie jest w wydaniu 17 XII, tylko w 18 XII;
- brief_list (pełne listy) daje te same pozycje co pakiet.
"""
from __future__ import annotations

from datetime import timedelta

import test_claude_v51_brief_20261220 as base
from gi_sources.store import Record

NOW, SINCE, UNTIL = base.NOW, base.SINCE, base.UNTIL
EDITIONS = [("2026-12-15T18:45:00Z", NOW - timedelta(days=1)), (SINCE, NOW), (UNTIL, NOW + timedelta(days=1))]


def voting(n: int, at: str) -> Record:
    return Record("sejm:10:voting:%d" % n, "sejm_voting", "sejm-votings", "10/%d" % n,
                  {"topic": "głosowanie %d" % n, "yes": 1, "no": 0, "abstain": 0}, "c" * 64, title="Głosowanie %d" % n, occurred_at=at)


class BriefWindow(base.Base):
    def votings(self) -> list[int]:
        return [self.brief(since=since, now=now)["sejm"]["votings_total"] for since, now in EDITIONS]

    def acts(self) -> list[list[str]]:
        return [[item["canonical_id"] for item in self.brief(since=since, now=now)["legislation"]["acts_published"]]
                for since, now in EDITIONS]

    def test_voting_on_the_cutoff_belongs_to_the_closing_edition(self) -> None:
        self.put(voting(1, UNTIL), voting(2, SINCE), voting(3, "2026-12-17T12:00:00Z"))
        self.assertEqual(self.votings(), [1, 2, 0])

    def test_act_dated_on_the_boundary_day_is_in_one_edition(self) -> None:
        self.put(base.act(1, published="2026-12-17"), now="2026-12-17T10:00:00Z")
        self.assertEqual(self.acts(), [[], ["eli:DU/2026/5001"], []])

    def test_act_read_after_the_cutoff_is_in_the_next_edition(self) -> None:
        self.put(base.act(2, published="2026-12-17"), now="2026-12-17T20:00:00Z")
        self.assertEqual(self.acts(), [[], [], ["eli:DU/2026/5002"]])

    def test_full_list_matches_the_package(self) -> None:
        self.put(base.act(1, published="2026-12-17"), now="2026-12-17T10:00:00Z")
        self.put(base.act(2, published="2026-12-17"), now="2026-12-17T20:00:00Z")
        for since, now in EDITIONS[1:]:
            until = base.utc_text(now)
            package = [item["canonical_id"] for item in self.brief(since=since, now=now)["legislation"]["acts_published"]]
            pages = [item["canonical_id"] for item in self.pages("acts_published", since=since, until=until)]
            self.assertEqual(package, pages, since)
