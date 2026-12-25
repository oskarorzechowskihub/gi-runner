"""V51 R40-01: niezależna recenzja R39-02 (FEED_WINDOW_GAP) — czy oznaczenie odróżnia realną utratę okna od ciszy źródła,
krótkiego/niepełnego kanału, pustej lub zmienionej odpowiedzi, wznowienia po awarii, powtarzalnej rewizji i stref czasu.
Wykrycie luki niczego nie odzyskuje: testy sprawdzają tylko oznaczenie przebiegu. Dane TEST_FIXTURE, bez sieci.
"""
from __future__ import annotations

import json
import unittest
from datetime import timedelta

from gi_sources.adapters.governments import GovUkPressReleases, JapanPmNews
from gi_sources.adapters.press import EcPressCorner, FedPressReleases
from gi_sources.transport import WireResponse
from tests.test_claude_review_sources_20261218 import StoreCase
from tests.test_v51_r39_02_luka_okna_kanalu_20261225 import ROUTES, feed


def broken_ec_feed(count: int) -> WireResponse:
    """The same feed after a change at the source: every item has an unreadable date (all rows rejected)."""
    body = "".join("<item><title>P %d</title><link>https://ec.europa.eu/commission/presscorner/detail/en/ip_26_9%d</link>"
                   "<pubDate>25/11/2026</pubDate></item>" % (i, i) for i in range(count))
    return WireResponse(200, {"content-type": "application/rss+xml"},
                        ('<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel><title>t</title>%s</channel></rss>' % body).encode())


class FeedWindowGapReview(StoreCase):
    def ec(self, hours_back):
        return feed(EcPressCorner, [self.clock.now() - timedelta(hours=h) for h in hours_back])

    def run_ec(self, response):
        self.source.on(ROUTES[EcPressCorner], response)
        return self.run_adapter(EcPressCorner())

    # --- realna utrata okna: kanał ograniczony wielkością (EC 10) wypełniony pozycjami z przerwy
    def test_size_limited_feed_full_of_items_from_the_break_is_a_gap(self) -> None:
        self.run_ec(self.ec(range(1, 11)))
        self.clock.advance(72 * 3600)
        second = self.run_ec(self.ec([0.5 * k for k in range(1, 11)]))
        self.assertEqual(second.status, "PARTIAL")
        self.assertIn("FEED_WINDOW_GAP", self.notes("ec-press-corner"))
        self.assertEqual(second.counters["records_new"], 10)          # stored what the feed holds, nothing invented

    # --- cisza źródła: po przerwie kanał podaje te same (stare) pozycje — brak luki
    def test_source_silence_is_not_a_gap(self) -> None:
        start = self.clock.now()
        moments = [start - timedelta(hours=h) for h in range(1, 11)]
        self.run_ec(feed(EcPressCorner, moments))
        self.clock.advance(72 * 3600)
        second = self.run_ec(feed(EcPressCorner, moments))
        self.assertEqual(second.status, "OK_NO_CHANGE")
        self.assertNotIn("FEED_WINDOW_GAP", self.notes("ec-press-corner"))

    # --- wznowienie po awarii: przebiegi nieudane nie przesuwają punktu odniesienia; po luce kolejny przebieg znów pełny
    def test_resume_after_failures_flags_once_then_full(self) -> None:
        self.run_ec(self.ec(range(1, 11)))
        for _ in range(3):
            self.clock.advance(24 * 3600)
            failed = self.run_ec(WireResponse(503, {}, b""))
            self.assertNotIn(failed.status, ("OK", "OK_NO_CHANGE", "PARTIAL"))
        self.clock.advance(3600)
        gap = self.run_ec(self.ec([0.5 * k for k in range(1, 11)]))
        self.assertEqual(gap.status, "PARTIAL")
        self.clock.advance(900)
        after = self.run_ec(self.ec([0.1] + [0.25 + 0.5 * k for k in range(1, 10)]))
        self.assertEqual(after.status, "OK")
        self.assertNotIn("FEED_WINDOW_GAP", self.notes("ec-press-corner"))

    # --- powtarzalna rewizja: ta sama treść dwa razy i zmiana tytułu jednej pozycji — bez luki, bez fałszywego PARTIAL
    def test_repeated_reads_and_a_revision_are_not_a_gap(self) -> None:
        start = self.clock.now()
        moments = [start - timedelta(hours=h) for h in range(1, 11)]
        body = feed(EcPressCorner, moments).body
        self.run_ec(WireResponse(200, {"content-type": "application/rss+xml"}, body))
        self.clock.advance(900)
        same = self.run_ec(WireResponse(200, {"content-type": "application/rss+xml"}, body))
        self.assertEqual(same.status, "OK_NO_CHANGE")
        self.clock.advance(900)
        revised = self.run_ec(WireResponse(200, {"content-type": "application/rss+xml"}, body.replace(b"Pozycja 3<", b"Pozycja 3 (sprostowanie)<")))
        self.assertEqual(revised.status, "OK")
        self.assertEqual(revised.counters["records_revised"], 1)
        self.assertNotIn("FEED_WINDOW_GAP", self.notes("ec-press-corner", 3))

    # --- UTC: Japonia podaje +09:00, GOV.UK +01:00; porównanie musi być po przeliczeniu na UTC, nie na tekście lokalnym
    def test_offsets_are_compared_in_utc(self) -> None:
        for adapter in (JapanPmNews, GovUkPressReleases):
            with self.subTest(source=adapter.source_id):
                self.source.on(ROUTES[adapter], feed(adapter, [self.clock.now() - timedelta(hours=h) for h in (1, 2, 3)]))
                self.run_adapter(adapter())
                self.clock.advance(2 * 3600)
                local = [(self.clock.now() - timedelta(hours=h)) for h in (1, 6)]   # 6 h back = before the previous success
                if adapter is JapanPmNews:
                    from datetime import timezone as tz
                    zone = tz(timedelta(hours=9))
                    response = feed(adapter, [m.astimezone(zone) for m in local])
                else:
                    rows = [{"title": "R %d" % i, "link": "/government/news/r-%d" % int(m.timestamp()),
                             "public_timestamp": (m + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S+01:00"),
                             "organisations": [], "description": "d"} for i, m in enumerate(local)]
                    response = WireResponse(200, {"content-type": "application/json"}, json.dumps({"results": rows}).encode())
                self.source.on(ROUTES[adapter], response)
                second = self.run_adapter(adapter())
                self.assertEqual(second.status, "OK")
                self.assertNotIn("FEED_WINDOW_GAP", self.notes(adapter.source_id))
                self.clock.advance(3600)

    # --- pusta odpowiedź: EMPTY_FEED to błąd przebiegu (nie sukces), nie przesuwa punktu odniesienia
    def test_empty_feed_does_not_move_the_reference(self) -> None:
        self.run_ec(self.ec(range(1, 11)))
        self.clock.advance(72 * 3600)
        empty = self.run_ec(WireResponse(200, {"content-type": "application/rss+xml"},
                                         b'<?xml version="1.0"?><rss version="2.0"><channel><title>t</title></channel></rss>'))
        self.assertNotIn(empty.status, ("OK", "OK_NO_CHANGE", "PARTIAL"))
        self.clock.advance(900)
        after = self.run_ec(self.ec([0.5 * k for k in range(1, 11)]))
        self.assertEqual(after.status, "PARTIAL")
        self.assertIn("FEED_WINDOW_GAP", self.notes("ec-press-corner"))

    # --- zmieniona odpowiedź: przebieg, w którym wszystkie pozycje odrzucono (PARTIAL ALL_ROWS_REJECTED), nic z kanału nie
    # przeczytał; nie może zastąpić poprzedniego odczytu jako punkt odniesienia. Inaczej utrata okna z przerwy znika.
    def test_a_run_that_read_nothing_does_not_hide_the_gap(self) -> None:
        self.run_ec(self.ec(range(1, 11)))
        self.clock.advance(72 * 3600)
        rejected = self.run_ec(broken_ec_feed(10))
        self.assertEqual(rejected.status, "PARTIAL")                   # R39-01: ALL_ROWS_REJECTED
        self.clock.advance(1800)
        after = self.run_ec(self.ec([0.5 * k for k in range(1, 11)]))   # the feed reaches back 5 h of a 72.5 h break
        self.assertEqual(after.status, "PARTIAL")
        self.assertIn("FEED_WINDOW_GAP", self.notes("ec-press-corner"))


if __name__ == "__main__":
    unittest.main()
