"""V51 R63-02: Federal Register — pierwsze przejście przerwane limitem stron, potem przerwa; koniec przejścia a read_through.

Po 0004 (R61-01) i 0006 (R63-01) okno po przerwie liczy się od read_through (dzień startu ostatniego pełnego przejścia).
Pierwsze w historii przejście ucięte limitem 5 stron nie ma read_through: gdy aplikacja wróciła po więcej niż 12 dniach, punkt
wznowienia był porzucany, a nowe przejście pytało od dziś − 2 — dni z przerwy znikały bez odrzucenia i bez FEED_WINDOW_GAP.
Do tego przejście kończyło się zapisem read_through także wtedy, gdy (a) link następnej strony był odrzucony (dalsze strony
nieprzeczytane), (b) wznawiane przejście nie miało pass_started (zaczęte przez wersję sprzed 0004) — wtedy read_through = dziś,
ponad dzień realnie przeczytany. Oczekiwanie: wznowienie po 1 i 3 dniach czyta wszystko; po 13 i 16 dniach to, czego nie da się
już przeczytać, jest zgłoszone (FEED_WINDOW_GAP), reszta przeczytana; read_through nigdy nie wyprzedza przeczytanych dni.
Limity zapytań i okno 14 dni bez zmian. Dane TEST_FIXTURE, bez sieci.
"""
from __future__ import annotations

import sys
import unittest
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

import test_v51_r61_01_federal_register_po_przerwie_20261225 as r61  # noqa: E402

SOURCE = r61.SOURCE


class FirstPassBreak(r61.FederalRegisterBreak):
    def catch_up(self, runs=10):
        """Runs 300 s apart until a full run; returns the days a run reported as lost (strictly between the two marks)."""
        lost, reasons = set(), []
        for _ in range(runs):
            status, notes = self.run_once()
            reasons.append(notes.get("partial_reason"))
            gap = notes.get("feed_window_gap")
            if gap:
                d0, d1 = date.fromisoformat(gap["read_through"]), date.fromisoformat(gap["restarted_from"])
                lost |= {(d0 + timedelta(days=n)).isoformat() for n in range(1, (d1 - d0).days)}
            if status in ("OK", "OK_NO_CHANGE"):
                return lost, reasons
            self.clock.advance(300)
        self.fail("no full run: %s" % reasons)

    def first_pass_cut_then_off(self, days):
        self.per_day = 250                                                    # 3 issues x 250 = 750 > 5 pages x 100
        start = self.clock.now().date()
        status, _notes = self.run_once()
        self.assertEqual(status, "PARTIAL")
        self.clock.advance(days * 86400)
        lost, reasons = self.catch_up()
        self.clock.advance(2 * 3600)                                          # the next ordinary run: today's issue, read after
        more, later = self.catch_up()                                         # the resumed pass began, is read now
        lost |= more
        reasons += later
        today = self.clock.now().date()
        return self.weekdays(start - timedelta(days=2), today) - self.stored_days(), lost, reasons

    def test_impossible_resume_date_restarts_with_bounded_recovery(self):
        for bad in ("2026-02-31", "0001-01-01", "2099-12-01"):
            with self.subTest(bad=bad):
                now = self.clock.now().date()
                base = r61.FederalRegisterDocuments.API
                link = base + "?conditions%5Bpublication_date%5D%5Bgte%5D=" + bad + "&page=6"
                for key, value in (("read_through", None), ("next_page_url", link), ("pass_started", now.isoformat())):
                    self.store.set_checkpoint(SOURCE, key, value, self.now_text())
                status, notes = self.run_once()
                self.assertEqual(status, "PARTIAL", notes)
                self.assertTrue(notes.get("resume_dropped"))
                self.assertEqual(self.asked_from(), (now - timedelta(days=14)).isoformat())
                self.assertNotIn(link, self.source.calls)
                self.clock.advance(7200)

    def interrupt_and_retry(self, *, legacy=False, first=False):
        # A failed GET consumes the URL. It must not be the only durable copy
        # of the uncompleted lower bound. Check every ID, not just issue dates.
        self.per_day = 250
        start = self.clock.now().date() - timedelta(days=2)
        if not first:
            self.assertEqual(self.run_once()[0], "PARTIAL")
            if legacy:
                for key in ("pass_started", "pending_from"):
                    self.store.set_checkpoint(SOURCE, key, None, self.now_text())
            self.clock.advance(3 * 86400)
        pattern = r"federalregister\.gov/api/v1/documents"
        self.source.on(pattern, r61.reply({}, status=503))
        self.assertNotIn(self.run_once()[0], ("OK", "OK_NO_CHANGE"))
        self.assertIsNone(self.store.checkpoint(SOURCE, "read_through"))
        self.source.on(pattern, self.page)
        self.clock.advance(4 * 86400)
        self.catch_up()
        stored = {r[0] for r in self.store.db.execute("SELECT source_record_id FROM records WHERE source_id=?", (SOURCE,))}
        expected = {d["document_number"] for d in self.issues() if d["publication_date"] >= start.isoformat()}
        self.assertEqual(len(expected - stored), 0)
        self.assertIsNone(self.store.checkpoint(SOURCE, "pending_from"))
        self.clock.advance(7200)
        self.run_once()
        self.assertEqual(self.asked_from(), (self.clock.now().date() - timedelta(days=2)).isoformat())

    def test_failed_resume_preserves_first_window(self):
        self.interrupt_and_retry()

    def test_failed_legacy_resume_preserves_first_window(self):
        self.interrupt_and_retry(legacy=True)

    def test_failed_first_fetch_does_not_forget_requested_range(self):
        self.interrupt_and_retry(first=True)

    def test_bad_pass_mark_does_not_certify_an_unread_day(self):
        self.per_day = 250
        start = self.clock.now().date()
        self.assertEqual(self.run_once()[0], "PARTIAL")
        self.store.set_checkpoint(SOURCE, "pass_started", "2099-12-01", self.now_text())
        self.clock.advance(4 * 86400)
        self.catch_up()
        self.assertLessEqual(self.store.checkpoint(SOURCE, "read_through"), start.isoformat())
        self.clock.advance(2 * 86400)
        self.catch_up()
        self.assertLessEqual(self.weekdays(start, self.clock.now().date()), self.stored_days())

    def test_future_completed_mark_flags_unknown_history_for_one_run(self):
        self.store.set_checkpoint(SOURCE, "read_through", "2099-12-01", self.now_text())
        status, notes = self.run_once()
        self.assertEqual((status, notes.get("partial_reason")), ("PARTIAL", "INVALID_READ_THROUGH"))
        self.assertEqual(self.asked_from(), (self.clock.now().date() - timedelta(days=2)).isoformat())
        self.clock.advance(7200)
        self.assertIn(self.run_once()[0], ("OK", "OK_NO_CHANGE"))

    def test_resumed_after_one_day_reads_everything(self) -> None:
        missing, lost, reasons = self.first_pass_cut_then_off(1)
        self.assertEqual((missing, lost), (set(), set()), reasons)

    def test_resumed_after_three_days_reads_everything(self) -> None:
        missing, lost, reasons = self.first_pass_cut_then_off(3)
        self.assertEqual((missing, lost), (set(), set()), reasons)

    def test_after_thirteen_days_what_is_lost_is_reported(self) -> None:
        missing, lost, reasons = self.first_pass_cut_then_off(13)
        self.assertIn("FEED_WINDOW_GAP", reasons)
        self.assertLessEqual(missing, lost)

    def test_after_more_than_fourteen_days_the_gap_is_reported_and_14_days_read(self) -> None:
        missing, lost, reasons = self.first_pass_cut_then_off(16)
        self.assertEqual(reasons[0], "FEED_WINDOW_GAP")
        self.assertLessEqual(missing, lost)
        today = self.clock.now().date()
        self.assertLessEqual(self.weekdays(today - timedelta(days=14), today), self.stored_days())

    def test_a_rejected_next_link_does_not_close_the_pass(self) -> None:
        self.per_day = 60
        self.run_once()
        mark = self.store.checkpoint(SOURCE, "read_through")
        self.clock.advance(6 * 86400)                                         # 5 weekdays x 60 = 300 docs, 3 pages
        honest = self.page
        self.source.on(r"federalregister\.gov/api/v1/documents",
                       lambda url, match: self.broken_next(honest(url, match)))
        self.run_once()
        self.assertEqual(self.store.checkpoint(SOURCE, "read_through"), mark)  # pages after the bad link not read
        self.source.on(r"federalregister\.gov/api/v1/documents", honest)
        self.clock.advance(300)
        self.catch_up()
        start = date.fromisoformat(mark)
        self.assertLessEqual(self.weekdays(start, self.clock.now().date()), self.stored_days())

    def broken_next(self, response):
        import json
        body = json.loads(response.body)
        if body.get("next_page_url"):
            body["next_page_url"] = body["next_page_url"].replace("https://", "http://")
        return r61.reply(body)

    def test_a_pass_resumed_without_its_start_day_does_not_move_the_mark_to_today(self) -> None:
        self.per_day = 250
        start = self.clock.now().date()
        self.run_once()                                                       # cut by the page limit
        self.store.set_checkpoint(SOURCE, "pass_started", None, self.now_text())   # begun by a version before 0004
        self.clock.advance(3 * 86400)
        self.catch_up()
        self.assertLessEqual(self.store.checkpoint(SOURCE, "read_through"), (start - timedelta(days=2)).isoformat())
        self.clock.advance(3600)
        self.catch_up()
        self.assertLessEqual(self.weekdays(start - timedelta(days=2), self.clock.now().date()), self.stored_days())


for _name in [n for n in vars(r61.FederalRegisterBreak) if n.startswith("test")]:
    setattr(FirstPassBreak, _name, None)                                      # R61-01 cases run in their own module


if __name__ == "__main__":
    unittest.main()
