"""V51-RUN-07 (GIA-12): nazwa liczby mówi, których państw dotyczy: HICP „strefy euro” z kodem EA20 to 20 państw, bez Bułgarii.

Przyczyna: od 1 stycznia 2026 r. strefa euro ma 21 państw, a zgoda z katalogu praw i zapytanie dotyczą agregatu EA20 (skład z lat
2023–2025). Nazwa serii „HICP strefy euro, zmiana r/r” szła bez tej informacji do zdań pakietu redakcyjnego, przeglądu i tabel Portalu.

Oczekiwanie (zapisane przed poprawką; dane fikcyjne, bez sieci): zakres w nazwie i definicji każdej z trzech miar, w zdaniu pakietu
i w eksporcie; zapytanie, identyfikatory serii i wartości bez zmian; baza ze starą nazwą dostaje nową przy następnym odczycie,
bez korekt i bez wydarzeń; czytnik Portalu (kontrakt v2) przyjmuje eksport.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

import test_claude_review_sources_20261218 as review  # noqa: E402
from gi_sources import portal_contract_v2, portal_export  # noqa: E402
from gi_sources.adapters.europe import EurostatHicpEuroArea  # noqa: E402
from gi_sources.newsroom import build_feed  # noqa: E402
from test_v51_r62_01_eurostat_hicp_miara_bez_wartosci_20261225 import dataset  # noqa: E402

SERIES = "eurostat:prc_hicp_minr:EA20:TOTAL:"
SCOPE = "HICP strefy euro (20 państw, bez Bułgarii)"
OLD = {"I25": ("INDEX", "indeks, 2025=100", "HICP strefy euro, indeks (2025=100)"),
       "RCH_A": ("YOY_CHANGE_PCT", "% r/r", "HICP strefy euro, zmiana r/r"),
       "RCH_M": ("MOM_CHANGE_PCT", "% m/m", "HICP strefy euro, zmiana m/m")}


class EuroAreaComposition(review.StoreCase):
    def read(self, months: list[str]) -> str:
        self.source.on(r"ec\.europa\.eu/eurostat/api/dissemination/statistics/1\.0/data/prc_hicp_minr",
                       review.reply(dataset(months=months)))
        status = self.run_adapter(EurostatHicpEuroArea()).status
        self.clock.advance(12 * 3600)
        return status

    def names(self) -> list[str]:
        return [row[0] for row in self.store.db.execute("SELECT name FROM series WHERE series_id LIKE ? ORDER BY series_id", (SERIES + "%",))]

    def test_every_measure_says_which_countries_it_covers(self) -> None:
        adapter = EurostatHicpEuroArea()
        for unit in ("I25", "RCH_A", "RCH_M"):
            with self.subTest(unit=unit):
                series = adapter.series(unit)
                self.assertTrue(series.name.startswith(SCOPE + ", "), series.name)
                self.assertIn("z lat 2023–2025 (EA20)", series.definition)
                self.assertEqual((series.series_id, series.geo, series.source_series_key),
                                 (SERIES + unit, "EA20", "prc_hicp_minr/M.%s.TOTAL.EA20" % unit))
        self.assertIn("20 państw", adapter.title)

    def test_the_request_is_still_for_the_aggregate_with_consent(self) -> None:
        self.read(["2026-08", "2026-09"])
        urls = [row[0] for row in self.store.db.execute("SELECT url FROM fetch_receipts WHERE source_id='eurostat-hicp-euro-area'")]
        self.assertTrue(urls and all("geo=EA20&" in url for url in urls), urls)

    def test_an_old_store_gets_the_label_without_corrections_or_events(self) -> None:
        months = ["2026-08", "2026-09"]
        with mock.patch.object(EurostatHicpEuroArea, "UNITS", OLD):
            self.read(months)
        self.assertEqual(self.names(), [OLD[unit][2] for unit in ("I25", "RCH_A", "RCH_M")])
        values = [tuple(row) for row in self.store.db.execute("SELECT * FROM observations ORDER BY series_id, period")]
        changes = self.count("SELECT COUNT(*) FROM changes")
        self.assertEqual(self.read(months), "OK_NO_CHANGE")
        self.assertTrue(all(name.startswith(SCOPE) for name in self.names()), self.names())
        self.assertEqual([tuple(row) for row in self.store.db.execute("SELECT * FROM observations ORDER BY series_id, period")], values)
        self.assertEqual(self.count("SELECT COUNT(*) FROM changes"), changes)

    def test_the_label_reaches_the_brief_and_the_portal(self) -> None:
        adapter = EurostatHicpEuroArea()
        adapters = {adapter.source_id: adapter}
        self.read(["2026-08", "2026-09"])
        self.read(["2026-08", "2026-09", "2026-10"])                # nowy okres, a nie pierwszy import
        now = self.clock.now()
        day = now.date()
        feed = build_feed(self.store, adapters, edition=day, now=now)
        facts = [item["draft_sentence"] for item in feed["statistics"]["releases"] if item["series_id"] == SERIES + "RCH_A"]
        self.assertEqual(len(facts), 1)
        # Portal czyta okres ze zdania: „nazwa: liczba za OKRES (poprzednio …)”.
        self.assertRegex(facts[0].split(" (poprzednio ")[0], r"^HICP strefy euro \(20 państw, bez Bułgarii\), zmiana r/r: 1,5 .* za 2026-10$")
        export = portal_export.build_export(self.store, adapters, now=now, edition=day, permitted=set(adapters))
        shown = {entry["series_id"]: entry["name"] for entry in export["areas"]["EA20"]["indicators"]}
        self.assertEqual(len(shown), 3)
        self.assertTrue(all(name.startswith(SCOPE) for name in shown.values()), shown)
        index = {key: value for key, value in export.items() if key not in ("countries", "areas")}
        index |= {"generation": 7, "countries_available": [], "areas_available": ["EA20"]}
        self.assertEqual(portal_contract_v2.upgrade(index, now=now)["contract"], "gi-portal-current/2")


if __name__ == "__main__":
    unittest.main()
