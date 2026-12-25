"""V51 R39-07: FCDO — zmieniony adres albo tytuł strony komunikatu nie znika po cichu.

Adapter fcdo-advice-updates zapisuje aktualizacje komunikatów dla wybranych krajów, rozpoznając je po adresie
/foreign-travel-advice/<kraj> i tytule „<Kraj> travel advice”. Zmiana formatu daty ma osłonę (FCDO_NO_VALID_TIMESTAMPS), ale
gdy GOV.UK zmieni adres stron albo tytuł, każdy wiersz był pomijany bez odrzucenia: przebieg OK_NO_CHANGE (świeżość 24 h FRESH,
FULL) — mapa i Companion widzą „brak aktualizacji” w krajach, w których komunikat zmieniono. Na 8ecb2a5 test pada. Oczekiwanie:
żaden wiersz z adresem komunikatu = FAILED_SOURCE_FORMAT / FCDO_NO_ADVICE_LINKS; wiersz wybranego kraju z niepasującym tytułem
= odrzucenie TITLE (liczone i widoczne); kraje spoza wyboru — pomijane jak dotąd. Dane TEST_FIXTURE, bez sieci.
"""
from __future__ import annotations

from datetime import timedelta

from gi_sources.adapters.fcdo import FcdoAdviceUpdates
from tests.test_claude_review_sources_20261218 import StoreCase, reply

SOURCE = "fcdo-advice-updates"


class FcdoFormatChange(StoreCase):
    def run_fcdo(self, rows):
        self.source.on(r"/api/search\.json\?", reply({"results": rows, "total": len(rows)}))
        result = self.run_adapter(FcdoAdviceUpdates())
        return result, dict(self.store.runs(SOURCE, 1)[0])

    def stamp(self, hours: int) -> str:
        return (self.clock.now() - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def test_moved_pages_are_a_format_failure(self) -> None:
        rows = [{"title": "Kenya travel advice", "link": "/travel-advice/kenya", "public_timestamp": self.stamp(2)},
                {"title": "France travel advice", "link": "/travel-advice/france", "public_timestamp": self.stamp(3)}]
        result, run = self.run_fcdo(rows)
        self.assertEqual((result.status, run["error_code"]), ("FAILED_SOURCE_FORMAT", "FCDO_NO_ADVICE_LINKS"))

    def test_news_only_from_countries_that_are_not_selected_is_an_ordinary_run(self) -> None:
        result, _run = self.run_fcdo([{"title": "France travel advice", "link": "/foreign-travel-advice/france", "public_timestamp": self.stamp(3)}])
        self.assertEqual((result.status, result.counters["rejected"]), ("OK_NO_CHANGE", 0))

    def test_a_selected_country_with_another_title_is_rejected_not_skipped(self) -> None:
        rows = [{"title": "Kenya travel guidance", "link": "/foreign-travel-advice/kenya", "public_timestamp": self.stamp(2)},
                {"title": "France travel advice", "link": "/foreign-travel-advice/france", "public_timestamp": self.stamp(3)},
                {"title": "Ghana travel advice", "link": "/foreign-travel-advice/ghana", "public_timestamp": self.stamp(4)}]
        result, run = self.run_fcdo(rows)
        self.assertEqual((result.status, result.counters["records_new"], result.counters["rejected"]), ("OK", 1, 1))
        self.assertIn('"TITLE"', run["notes_json"])


if __name__ == "__main__":
    import unittest
    unittest.main()
