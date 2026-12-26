"""V51 R61-01: Federal Register po przerwie dłuższej niż okno 2 dni czyta numery z przerwy, zamiast je pomijać.

FederalRegisterDocuments pyta o dokumenty z publication_date >= dziś − 2 dni. Na 07e1ac3 po przerwie aplikacji (komputer
wyłączony na kilka dni roboczych) numery z dni sprzed okna nie były czytane nigdy, a przebieg kończył się OK bez notatki —
w przeciwieństwie do kanałów RSS (FEED_WINDOW_GAP, R39-02). Punkt wznowienia z oknem starszym niż 4 dni był też porzucany
(resume_dropped), więc dłuższe nadrabianie zaczynało się od nowa i gubiło dalsze strony.
Oczekiwanie: okno zaczyna się od dnia ostatniego pełnego przejścia (read_through), najwyżej 14 dni wstecz; nadrabianie dłuższe
niż jeden przebieg jest wznawiane; przerwa dłuższa niż 14 dni czyta 14 dni i zgłasza resztę (PARTIAL FEED_WINDOW_GAP, notatka
feed_window_gap). Zwykłe kolejne przebiegi i pierwszy przebieg pytają jak dotąd od dziś − 2 dni. Dane TEST_FIXTURE, bez sieci.
"""
from __future__ import annotations

import json
import re
import sys
import unittest
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from gi_sources.adapters.governments import FederalRegisterDocuments  # noqa: E402
from test_claude_review_sources_20261218 import StoreCase, reply  # noqa: E402

SOURCE = "us-federal-register"


class FederalRegisterBreak(StoreCase):
    def setUp(self) -> None:
        super().setUp()
        self.per_day = 30
        self.source.on(r"federalregister\.gov/api/v1/documents", self.page)

    def issues(self):
        """Weekday issues from 1 XI to today, newest first, self.per_day documents each."""
        today = self.clock.now().date()
        day, docs = today, []
        while day >= date(2026, 11, 1):
            if day.weekday() < 5:
                docs += [{"document_number": "%s-%03d" % (day.isoformat(), n), "type": "Notice", "title": "Doc %s %d" % (day, n),
                          "publication_date": day.isoformat(), "agencies": [], "abstract": "",
                          "html_url": "https://www.federalregister.gov/documents/%s/%03d/x" % (day, n)} for n in range(self.per_day)]
            day -= timedelta(days=1)
        return docs

    def page(self, url, _match):
        gte = unquote(re.search(r"gte%5D=([0-9-]+)|gte\]=([0-9-]+)", url).group(1) or "")
        found = re.search(r"[?&]page=(\d+)", url)
        number = int(found.group(1)) if found else 1
        docs = [d for d in self.issues() if d["publication_date"] >= gte]
        following = re.sub(r"&page=\d+$", "", url) + "&page=%d" % (number + 1) if number * 100 < len(docs) else None
        return reply({"count": len(docs), "results": docs[(number - 1) * 100: number * 100], "next_page_url": following})

    def run_once(self):
        result = self.run_adapter(FederalRegisterDocuments())
        return result.status, json.loads(self.store.runs(SOURCE, 1)[0]["notes_json"] or "{}")

    def stored_days(self) -> set[str]:
        return {row[0] for row in self.store.db.execute("SELECT DISTINCT published_at FROM records WHERE source_id=?", (SOURCE,))}

    def weekdays(self, first: date, last: date) -> set[str]:
        return {(first + timedelta(days=n)).isoformat() for n in range((last - first).days + 1) if (first + timedelta(days=n)).weekday() < 5}

    def asked_from(self) -> str:
        return unquote(re.search(r"gte%5D=([0-9-]+)", self.source.calls[-1]).group(1))

    def test_a_break_of_a_week_reads_the_issues_of_the_break(self) -> None:
        start = self.clock.now().date()
        self.assertIn(self.run_once()[0], ("OK", "OK_NO_CHANGE"))
        self.clock.advance(7 * 86400)                                         # one week off
        status, notes = self.run_once()
        self.assertEqual(status, "OK", notes)
        today = self.clock.now().date()
        self.assertLessEqual(self.weekdays(start, today), self.stored_days())
        self.assertNotIn("feed_window_gap", notes)

    def test_a_catch_up_longer_than_one_run_is_resumed_not_dropped(self) -> None:
        self.per_day = 60                                                     # 10 weekdays x 60 = 600 documents > 5 pages
        start = self.clock.now().date()
        self.run_once()
        self.clock.advance(12 * 86400)
        self.assertEqual(self.run_once()[0], "PARTIAL")
        self.clock.advance(300)
        status, notes = self.run_once()
        self.assertNotIn("resume_dropped", notes)
        self.assertIn(status, ("OK", "OK_NO_CHANGE"))
        self.assertLessEqual(self.weekdays(start, self.clock.now().date()), self.stored_days())

    def test_a_pass_resumed_days_later_still_covers_the_days_it_did_not_see(self) -> None:
        self.per_day = 80                                                     # 7 weekdays x 80 = 560 documents > 5 pages
        start = self.clock.now().date()
        self.run_once()
        self.clock.advance(8 * 86400)                                         # Wed 25 XI -> Thu 3 XII
        self.assertEqual(self.run_once()[0], "PARTIAL")                       # pass started, cut by the page limit
        self.clock.advance(4 * 86400)                                         # off again until Mon 7 XII, the pass waits
        self.assertTrue(self.run_once()[1].get("resumed"))                    # resumed (its window is within 14 days)
        self.clock.advance(300)
        for _ in range(4):
            if self.run_once()[0] in ("OK", "OK_NO_CHANGE"):
                break
            self.clock.advance(300)
        self.assertLessEqual(self.weekdays(start, self.clock.now().date()), self.stored_days())

    def test_a_break_longer_than_the_catch_up_is_reported(self) -> None:
        self.run_once()
        self.clock.advance(20 * 86400)
        status, notes = self.run_once()
        today = self.clock.now().date()
        self.assertEqual((status, notes.get("partial_reason")), ("PARTIAL", "FEED_WINDOW_GAP"))
        self.assertEqual(notes["feed_window_gap"]["restarted_from"], (today - timedelta(days=14)).isoformat())
        self.assertLessEqual(self.weekdays(today - timedelta(days=14), today), self.stored_days())
        self.clock.advance(7200)
        self.assertNotEqual(self.run_once()[1].get("partial_reason"), "FEED_WINDOW_GAP")   # reported once, not every run

    def test_an_expired_legacy_cursor_recovers_all_available_issues(self) -> None:
        # R52-GI-175. Older clients stored page six but no pass dates. After
        # 13 days the original two-day lookback puts the cursor outside the cap.
        self.per_day = 170
        self.assertEqual(self.run_once()[0], "PARTIAL")
        self.assertTrue(self.store.checkpoint(SOURCE, "next_page_url").endswith("page=6"))
        for key in ("pending_from", "pass_started"):
            self.store.set_checkpoint(SOURCE, key, None, self.now_text())
        self.clock.advance(13 * 86400)
        today = self.clock.now().date()
        floor = today - timedelta(days=14)
        status, notes = self.run_once()
        self.assertEqual((status, notes.get("partial_reason")), ("PARTIAL", "FEED_WINDOW_GAP"))
        self.assertTrue(notes.get("resume_dropped"))
        gap = notes["feed_window_gap"]
        for _ in range(5):
            if status != "PARTIAL":
                break
            self.clock.advance(300)
            status, notes = self.run_once()
            self.assertNotIn("feed_window_gap", notes)
        self.assertIn(status, ("OK", "OK_NO_CHANGE"))
        self.assertLessEqual(self.weekdays(floor, today), self.stored_days())
        self.assertEqual(gap["restarted_from"], floor.isoformat())
        self.assertEqual(self.asked_from(), floor.isoformat())
        self.clock.advance(7200)
        self.assertNotIn("feed_window_gap", self.run_once()[1])
        self.assertEqual(self.asked_from(), (today - timedelta(days=2)).isoformat())

    def test_ordinary_runs_and_the_first_run_ask_from_today_minus_two_days(self) -> None:
        self.run_once()
        self.assertEqual(self.asked_from(), (self.clock.now().date() - timedelta(days=2)).isoformat())
        for _ in range(3):
            self.clock.advance(2 * 3600)
            status, notes = self.run_once()
            self.assertIn(status, ("OK", "OK_NO_CHANGE"))
            self.assertEqual(self.asked_from(), (self.clock.now().date() - timedelta(days=2)).isoformat())

    def test_a_mark_that_is_not_a_date_or_lies_ahead_is_ignored(self) -> None:
        for mark in ("2026-13-45x", "2027-01-01", 7):
            with self.subTest(mark=mark):
                self.store.set_checkpoint(SOURCE, "read_through", mark, self.now_text())
                self.store.set_checkpoint(SOURCE, "next_page_url", None, self.now_text())
                self.run_once()
                self.assertEqual(self.asked_from(), (self.clock.now().date() - timedelta(days=2)).isoformat())


if __name__ == "__main__":
    unittest.main()
