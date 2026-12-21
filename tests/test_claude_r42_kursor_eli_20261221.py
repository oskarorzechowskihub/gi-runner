"""GI-I37: niepełna strona wykazu zmian ELI nie przesuwa trwałego kursora.

Przyczyna (audyt Codexa, runda 4, 21 XII 2026): EliLegalActs._changes kończył przebieg przy pierwszej pustej stronie
(`not items`) nawet przy offset < totalCount, a brak liczbowego totalCount traktował jak ostatnią stronę; potem zapisywał
changes_since = start przebiegu i usuwał changes_pass. Kolejny zwykły przebieg pytał już od nowego kursora — zmiana
śledzonego aktu sprzed tej chwili (także aktu spoza okna nowych publikacji) przepadała. To samo w strumieniu publikacji
(published_until.<wydawca>).

Oczekiwanie (zapisane przed poprawką; dane fikcyjne, zegar 25 XI 2026 09:00 w Warszawie, bez sieci):
- pusta strona przy totalCount=2: PARTIAL (CHANGES_INCOMPLETE), changes_since bez zmian, changes_pass zachowany; po
  godzinie poprawny wykaz z zaległą zmianą śledzonego aktu z 2025 r. (IN_FORCE → NOT_IN_FORCE z 08:30) — zmiana
  odzyskana, dopiero wtedy changes_since = start niedokończonego przebiegu (nie później niż brakująca strona);
- krótka strona, potem pusta przed końcem: zapis tego, co przyszło, pozycja zachowana, kolejny przebieg od niej;
- brak/nieliczbowy totalCount, offset odpowiedzi inny niż zapytany, count różny od liczby pozycji:
  FAILED_SOURCE_FORMAT, kursor i pozycja bez zmian;
- wyszukiwanie publikacji: pusta strona przed totalCount — published_until wydawcy nie przesuwa się, PARTIAL;
- spójny wykaz: OK i zatwierdzony kursor jak dotąd.
"""
from __future__ import annotations

import json
import re
import sys
import unittest
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import test_claude_review_sources_20261218 as review  # noqa: E402
from gi_sources.adapters.eli import EliLegalActs, act_record  # noqa: E402

reply = review.reply
SOURCE = "sejm-eli-legal-acts"
EMPTY = {"count": 0, "items": [], "offset": 0, "totalCount": 0}
TRACKED = {"ELI": "DU/2025/1", "address": "WDU20250000001", "title": "Ustawa śledzona", "promulgation": "2025-01-01",
           "inForce": "IN_FORCE", "changeDate": "2025-01-01T10:00:00"}
CHANGED = dict(TRACKED, inForce="NOT_IN_FORCE", changeDate="2026-11-25T08:30:00")


def page(items: list, offset: int, total, **extra) -> dict:
    body = {"count": len(items), "items": items, "offset": offset, "totalCount": total}
    body.update(extra)
    return {key: value for key, value in body.items() if value is not ...}


def since_of(url: str) -> str:
    return unquote(re.search(r"since=([^&]+)", url).group(1))


def offset_of(url: str) -> int:
    return int(re.search(r"offset=(\d+)", url).group(1))


class EliCursor(review.StoreCase):
    def setUp(self) -> None:
        super().setUp()
        record, _links = act_record(TRACKED, "a" * 64, "fixture")
        self.store.put_record(record, run_id="fixture", now="2025-01-02T00:00:00Z", parser_version=EliLegalActs.parser_version,
                              rights_ref="fixture")
        self.source.on(r"/eli/acts/search\?", reply(EMPTY))

    def go(self):
        result = self.run_adapter(EliLegalActs())
        run = dict(self.store.runs(SOURCE, 1)[0])
        return result, run, json.loads(run["notes_json"] or "{}")

    def cursor(self):
        return self.store.checkpoint(SOURCE, "changes_since"), self.store.checkpoint(SOURCE, "changes_pass")

    def status(self) -> str:
        return self.store.record("eli:DU/2025/1")["status"]

    def complete_feed(self, url, _match):
        """The change of the tracked act at 08:30 is listed for every `since` up to 08:30."""
        items = [CHANGED] if since_of(url) <= "2026-11-25T08:30:00" else []
        offset = offset_of(url)
        return reply(page(items[offset:], offset, len(items)))

    def test_empty_page_before_the_declared_end_keeps_the_cursor(self) -> None:
        self.source.on(r"/eli/changes/acts\?", reply(page([], 0, 2)))
        result, run, notes = self.go()
        self.assertEqual(result.status, "PARTIAL", run)
        self.assertEqual(notes.get("partial_reason"), "CHANGES_INCOMPLETE", notes)
        since, unfinished = self.cursor()
        self.assertIsNone(since)                                        # nic nie zatwierdzone
        self.assertEqual(unfinished["offset"], 0)
        started = unfinished["pass_started"]
        self.assertEqual(self.status(), "IN_FORCE")
        # godzina później: poprawny wykaz z zaległą zmianą
        self.clock.advance(3600)
        self.source.on(r"/eli/changes/acts\?", self.complete_feed)
        result, run, _notes = self.go()
        self.assertEqual(result.status, "OK", run)
        self.assertEqual(self.status(), "NOT_IN_FORCE")                 # zmiana odzyskana
        since, unfinished = self.cursor()
        self.assertEqual((since, unfinished), (started, None))
        self.assertLessEqual(since, "2026-11-25T09:00:59")              # nie później niż brakująca strona
        self.assertLessEqual(since_of(self.source.urls("/changes/acts")[-1]), "2026-11-25T08:30:00")

    def test_short_page_then_empty_page_keeps_the_position(self) -> None:
        other = dict(TRACKED, ELI="DU/2025/2", address="WDU20250000002")
        record, _ = act_record(other, "a" * 64, "fixture")
        self.store.put_record(record, run_id="fixture", now="2025-01-02T00:00:00Z", parser_version=EliLegalActs.parser_version,
                              rights_ref="fixture")

        def feed(url, _match):
            offset = offset_of(url)
            return reply(page([dict(other, inForce="NOT_IN_FORCE", changeDate="2026-11-25T08:00:00")] if offset == 0 else [], offset, 3))
        self.source.on(r"/eli/changes/acts\?", feed)
        result, run, _ = self.go()
        self.assertEqual(result.status, "PARTIAL", run)
        self.assertEqual(self.store.record("eli:DU/2025/2")["status"], "NOT_IN_FORCE")
        since, unfinished = self.cursor()
        self.assertIsNone(since)
        self.assertEqual(unfinished["offset"], 1)
        self.clock.advance(600)
        calls = len(self.source.calls)
        self.go()
        resumed = [url for url in self.source.calls[calls:] if "/changes/acts" in url]
        self.assertEqual(offset_of(resumed[0]), 1)                      # nie od zera

    def test_inconsistent_page_is_a_format_failure_and_moves_nothing(self) -> None:
        self.store.set_checkpoint(SOURCE, "changes_since", "2026-11-24T09:00:00", self.now_text())
        variants = {"no total": page([CHANGED], 0, ...), "text total": page([CHANGED], 0, "1"),
                    "other offset": page([CHANGED], 25, 30), "count differs": page([CHANGED], 0, 1, count=2)}
        for name, body in variants.items():
            with self.subTest(variant=name):
                self.source.on(r"/eli/changes/acts\?", reply(body))
                result, run, _ = self.go()
                self.assertEqual(result.status, "FAILED_SOURCE_FORMAT", run)
                self.assertEqual(self.cursor()[0], "2026-11-24T09:00:00")
                self.assertEqual(self.status(), "IN_FORCE")
                self.clock.advance(7200)

    def test_publication_search_does_not_skip_an_incomplete_listing(self) -> None:
        self.source.on(r"/eli/changes/acts\?", reply(EMPTY))
        self.source.on(r"/eli/acts/search\?publisher=DU", reply(page([], 0, 2)))
        result, run, notes = self.go()
        self.assertEqual(result.status, "PARTIAL", run)
        self.assertIsNone(self.store.checkpoint(SOURCE, "published_until.DU"))
        self.assertEqual(self.store.checkpoint(SOURCE, "published_until.MP"), "2026-11-25")

    def test_consistent_feed_commits_as_before(self) -> None:
        self.source.on(r"/eli/changes/acts\?", self.complete_feed)
        result, run, _ = self.go()
        self.assertEqual(result.status, "OK", run)
        since, unfinished = self.cursor()
        self.assertTrue(since.startswith("2026-11-25T09:00:"), since)
        self.assertIsNone(unfinished)
        self.assertEqual(self.status(), "NOT_IN_FORCE")


if __name__ == "__main__":
    unittest.main()
