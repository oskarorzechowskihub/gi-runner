"""V51 R40-02: ten sam identyfikator dwa razy w jednej odpowiedzi, z inną treścią, nie może dawać dwóch rewizji w każdym przebiegu.

Przed poprawką (83a767d + R39, recenzja R39-02, przypadek „powtarzalna rewizja”, H-R39-b): kanał z jednym odnośnikiem
podanym dwa razy (inny tytuł) zapisywał przy każdym przebiegu dwie rewizje i dwie zmiany REVISED — bez końca (EC co 15 min
to 192 rewizje na dobę), a każda trafiała do planu redakcji jako zmiana dokumentu. Obserwacje mają osłonę GI-I35; rekordy nie
miały. Oczekiwanie: pierwsza wersja zostaje, sprzeczna jest odrzucona (CONFLICTING_DUPLICATE, widoczna w liczniku odrzuceń);
ta sama treść dwa razy = jeden rekord, bez odrzucenia. Dane TEST_FIXTURE, bez sieci.
"""
from __future__ import annotations

import json
import unittest
from datetime import timedelta
from email.utils import format_datetime

from gi_sources.adapters.governments import GovUkPressReleases
from gi_sources.adapters.press import EcPressCorner
from gi_sources.transport import WireResponse
from tests.test_claude_review_sources_20261218 import StoreCase

ROUTES = {EcPressCorner: r"presscorner/api/rss", GovUkPressReleases: r"/api/search\.json\?"}


class DuplicateIdentifierInOneAnswer(StoreCase):
    def ec(self, *titles: str) -> WireResponse:
        when = format_datetime(self.clock.now() - timedelta(hours=1), usegmt=True)
        items = "".join("<item><title>%s</title><link>https://ec.europa.eu/commission/presscorner/detail/en/ip_26_100</link>"
                        "<pubDate>%s</pubDate></item>" % (title, when) for title in titles)
        return WireResponse(200, {"content-type": "application/rss+xml"},
                            ('<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>%s</channel></rss>' % items).encode())

    def test_conflicting_duplicate_is_not_a_revision_in_every_run(self) -> None:
        self.source.on(ROUTES[EcPressCorner], self.ec("Wersja A", "Wersja B"))
        results = []
        for _ in range(3):
            results.append(self.run_adapter(EcPressCorner()))
            self.clock.advance(900)
        self.assertEqual(self.count("SELECT COUNT(*) FROM record_revisions"), 1)
        self.assertEqual(self.count("SELECT COUNT(*) FROM changes"), 1)
        self.assertEqual([r.counters["records_revised"] for r in results], [0, 0, 0])
        self.assertEqual(self.store.record("ec:press:ip_26_100")["title"], "Wersja A")
        self.assertEqual(results[-1].counters["rejected"], 1)
        self.assertIn("CONFLICTING_DUPLICATE", self.notes("ec-press-corner"))

    def test_the_same_content_twice_is_one_record_without_rejection(self) -> None:
        self.source.on(ROUTES[EcPressCorner], self.ec("Wersja A", "Wersja A"))
        first = self.run_adapter(EcPressCorner())
        self.assertEqual(first.counters["records_new"], 1)
        self.assertEqual(first.counters["rejected"], 0)
        self.assertEqual(self.count("SELECT COUNT(*) FROM record_revisions"), 1)

    def test_govuk_duplicate_slug(self) -> None:
        moment = (self.clock.now() - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        rows = [{"title": t, "link": "/government/news/same", "public_timestamp": moment, "organisations": [], "description": "d"}
                for t in ("A", "B")]
        self.source.on(ROUTES[GovUkPressReleases], WireResponse(200, {"content-type": "application/json"},
                                                                json.dumps({"results": rows}).encode()))
        for _ in range(2):
            self.run_adapter(GovUkPressReleases())
            self.clock.advance(1800)
        self.assertEqual(self.count("SELECT COUNT(*) FROM record_revisions"), 1)


if __name__ == "__main__":
    unittest.main()
