"""V51 R39-01: kanał RSS, w którym każda pozycja została odrzucona, to nie „brak nowości”.

Fed (press_all.xml), Komisja Europejska (Press Corner RSS) i Premier Japonii (index-e2.rdf) zawsze podają ostatnie pozycje.
Gdy źródło zmieni format (np. link na innym hoście, inny zapis daty), adapter odrzuca każdą pozycję, a przebieg kończył się
OK_NO_CHANGE: świeżość FRESH i pokrycie FULL, czyli w API, stanie kanału i eksporcie „sprawdzono, nic nowego” — przez dowolnie
długi czas, bez żadnego zapisanego komunikatu. GOV.UK ma na to osłonę ALL_ROWS_REJECTED (PARTIAL; test
test_claude_review_sources_20261218 ...ALL_ROWS_REJECTED). Na 8ecb2a5 trzy pozostałe kanały jej nie mają (test pada).
Oczekiwanie: jak GOV.UK — przebieg PARTIAL z ALL_ROWS_REJECTED; jedna przyjęta pozycja = przebieg jak dotąd; pusty kanał
nadal FAILED_SOURCE_FORMAT (EMPTY_FEED). Dane TEST_FIXTURE, bez sieci.
"""
from __future__ import annotations

from datetime import timedelta

from gi_sources.adapters.governments import JapanPmNews
from gi_sources.adapters.press import EcPressCorner, FedPressReleases
from gi_sources.store import utc_text
from gi_sources.transport import WireResponse
from tests.test_claude_review_sources_20261218 import StoreCase

FED = ("https://www.federalreserve.gov/newsevents/pressreleases/monetary20261124a.htm", "Tue, 24 Nov 2026 19:00:00 GMT")
EC = ("https://ec.europa.eu/commission/presscorner/detail/en/ip_26_2617", "Tue, 24 Nov 2026 12:00:00 GMT")
JP = ("https://japan.kantei.go.jp/105/actions/202611/24kaigi.html", "2026-11-24T18:00:00+09:00")


def rss(*items) -> WireResponse:
    body = "".join("<item><title>Pozycja %d</title><link>%s</link><pubDate>%s</pubDate><category>X</category></item>" % (i, link, day)
                   for i, (link, day) in enumerate(items))
    return WireResponse(200, {"content-type": "application/rss+xml"},
                        ('<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel><title>t</title>%s</channel></rss>' % body).encode())


class EveryItemRejected(StoreCase):
    CASES = ((FedPressReleases, r"federalreserve\.gov/feeds", FED), (EcPressCorner, r"presscorner/api/rss", EC),
             (JapanPmNews, r"kantei\.go\.jp/index-e2", JP))

    def run_feed(self, adapter, pattern, *items):
        self.source.on(pattern, rss(*items))
        return self.run_adapter(adapter())

    def test_a_feed_of_only_rejected_items_is_not_no_news(self) -> None:
        for adapter, pattern, (link, day) in self.CASES:
            with self.subTest(source=adapter.source_id):
                moved = link.replace("https://", "http://")              # the source moved its links: every item refused
                result = self.run_feed(adapter, pattern, (moved, day), (moved.replace("2", "3", 1), day))
                self.assertEqual(result.status, "PARTIAL")
                self.assertEqual(result.counters["rejected"], 2)
                self.assertIn("ALL_ROWS_REJECTED", self.notes(adapter.source_id))
                self.assert_ordinary_interval(adapter())                 # a changed format is not asked about every 5 minutes
                self.clock.advance(3600)

    def assert_ordinary_interval(self, adapter) -> None:
        due = self.store.source_state(adapter.source_id)["next_due_at"]
        self.assertGreaterEqual(due, utc_text(self.clock.now() + timedelta(seconds=adapter.schedule.interval_seconds - 60)))

    def test_one_accepted_item_is_an_ordinary_run(self) -> None:
        for adapter, pattern, (link, day) in self.CASES:
            with self.subTest(source=adapter.source_id):
                result = self.run_feed(adapter, pattern, (link, day), (link.replace("https://", "http://"), day))
                self.assertEqual(result.status, "OK")
                self.assertEqual(result.counters["rejected"], 1)
                self.assertNotIn("ALL_ROWS_REJECTED", self.notes(adapter.source_id))
                self.clock.advance(3600)

    def test_an_empty_feed_still_fails(self) -> None:
        for adapter, pattern, _item in self.CASES:
            with self.subTest(source=adapter.source_id):
                self.assertEqual(self.run_feed(adapter, pattern).status, "FAILED_SOURCE_FORMAT")
                self.clock.advance(3600)


if __name__ == "__main__":
    import unittest
    unittest.main()
