"""V51 R39-02: luka po przerwie — kanał pokazuje tylko najnowsze pozycje, a najstarsza z nich jest nowsza niż poprzedni sukces.

Komisja Europejska podaje w RSS 10 najnowszych pozycji, GOV.UK (zapytanie GI) 50, Fed 20, a Premier Japonii 25. Gdy GI nie
działało (wyłączony komputer, awaria źródła) dłużej, niż sięga kanał, pozycje z przerwy nie wracają w żadnym kolejnym odczycie,
a przebieg kończył się OK (pokrycie FULL): w API, stanie kanału i eksporcie wyglądało to na komplet. FCDO ma na to osłonę
(FCDO_RECENT_FEED_LIMIT). Na 8ecb2a5 + R39-01 cztery kanały jej nie mają (test pada). Oczekiwanie: gdy najstarsza przyjęta
pozycja jest nowsza niż last_success_at poprzedniego przebiegu — PARTIAL z FEED_WINDOW_GAP i notatką feed_window_gap (bez
wczesnego ponowienia: odczyt nie przywróci starszych pozycji); kanał sięgający przed poprzedni sukces i pierwszy przebieg —
jak dotąd. Dane TEST_FIXTURE, bez sieci.
"""
from __future__ import annotations

import json
from datetime import timedelta
from email.utils import format_datetime

from gi_sources.adapters.governments import GovUkPressReleases, JapanPmNews
from gi_sources.adapters.press import EcPressCorner, FedPressReleases
from gi_sources.store import utc_text
from gi_sources.transport import WireResponse
from tests.test_claude_review_sources_20261218 import StoreCase


def rfc(moment) -> str:
    return format_datetime(moment, usegmt=True)


def feed(adapter, moments) -> WireResponse:
    if adapter is GovUkPressReleases:
        rows = [{"title": "Release %s" % m.isoformat(), "link": "/government/news/release-%d" % int(m.timestamp()),
                 "public_timestamp": m.isoformat().replace("+00:00", "Z"), "organisations": [], "description": "d"} for m in moments]
        return WireResponse(200, {"content-type": "application/json"}, json.dumps({"results": rows, "total": len(rows)}).encode())
    links = {FedPressReleases: ("https://www.federalreserve.gov/newsevents/pressreleases/other%da.htm", rfc),
             EcPressCorner: ("https://ec.europa.eu/commission/presscorner/detail/en/ip_26_%d", rfc),
             JapanPmNews: ("https://japan.kantei.go.jp/105/actions/202611/x%d.html", lambda m: m.isoformat())}[adapter]
    body = "".join("<item><title>Pozycja %d</title><link>%s</link><pubDate>%s</pubDate></item>"
                   % (i, links[0] % int(m.timestamp()), links[1](m)) for i, m in enumerate(moments))
    return WireResponse(200, {"content-type": "application/rss+xml"},
                        ('<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel><title>t</title>%s</channel></rss>' % body).encode())


ROUTES = {FedPressReleases: r"federalreserve\.gov/feeds", EcPressCorner: r"presscorner/api/rss", JapanPmNews: r"kantei\.go\.jp/index-e2",
          GovUkPressReleases: r"/api/search\.json\?"}


class FeedWindowGap(StoreCase):
    def two_runs(self, adapter, hours_off: float, back_hours: tuple[float, ...]):
        self.source.on(ROUTES[adapter], feed(adapter, [self.clock.now() - timedelta(hours=h) for h in (1, 2, 3)]))
        first = self.run_adapter(adapter())
        self.clock.advance(hours_off * 3600)
        self.source.on(ROUTES[adapter], feed(adapter, [self.clock.now() - timedelta(hours=h) for h in back_hours]))
        return first, self.run_adapter(adapter())

    def test_a_feed_that_starts_after_the_previous_success_is_partial(self) -> None:
        for adapter in ROUTES:
            with self.subTest(source=adapter.source_id):
                first, second = self.two_runs(adapter, 72, (1, 5, 9))      # app off for 3 days; the feed reaches back 9 h
                self.assertEqual(first.status, "OK")                     # first run: nothing to compare with
                self.assertEqual(second.status, "PARTIAL")
                notes = self.notes(adapter.source_id)
                self.assertIn("FEED_WINDOW_GAP", notes)
                self.assertIn("feed_window_gap", notes)
                self.assertEqual(second.counters["records_new"], 3)       # what the feed holds is still stored
                due = self.store.source_state(adapter.source_id)["next_due_at"]
                self.assertGreaterEqual(due, utc_text(self.clock.now() + timedelta(seconds=adapter().schedule.interval_seconds - 60)))
                self.clock.advance(3600)
                self.assertEqual(self.run_adapter(adapter()).status, "OK_NO_CHANGE")   # the same feed again: the gap is reported once
                self.clock.advance(3600)

    def test_runs_that_read_nothing_do_not_hide_the_gap(self) -> None:
        for adapter in ROUTES:
            with self.subTest(source=adapter.source_id):
                self.source.on(ROUTES[adapter], feed(adapter, [self.clock.now() - timedelta(hours=h) for h in (1, 2, 3)]))
                self.assertEqual(self.run_adapter(adapter()).status, "OK")
                for _day in range(3):                                    # a changed format: every item is refused
                    self.clock.advance(24 * 3600)
                    good = feed(adapter, [self.clock.now() - timedelta(hours=h) for h in (1, 5, 9)])
                    moved = good.body.replace(b"https://", b"http://").replace(b"/government/news/", b"/news/")
                    self.source.on(ROUTES[adapter], WireResponse(200, good.headers, moved))
                    self.assertEqual(self.run_adapter(adapter()).status, "PARTIAL")
                    self.assertNotIn("FEED_WINDOW_GAP", self.notes(adapter.source_id))
                self.clock.advance(3600)
                self.source.on(ROUTES[adapter], feed(adapter, [self.clock.now() - timedelta(hours=h) for h in (1, 5, 9)]))
                self.assertEqual(self.run_adapter(adapter()).status, "PARTIAL")
                self.assertIn("FEED_WINDOW_GAP", self.notes(adapter.source_id))
                self.clock.advance(3600)

    def test_a_feed_reaching_back_before_the_previous_success_is_complete(self) -> None:
        for adapter in ROUTES:
            with self.subTest(source=adapter.source_id):
                _first, second = self.two_runs(adapter, 2, (1, 2, 30))     # the oldest item is older than the last success
                self.assertEqual(second.status, "OK")
                self.assertNotIn("FEED_WINDOW_GAP", self.notes(adapter.source_id))
                self.clock.advance(3600)


if __name__ == "__main__":
    import unittest
    unittest.main()
