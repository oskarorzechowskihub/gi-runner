"""GI-I17: Eurostat — okres sprawdzany kalendarzowo; jedna niemożliwa komórka jest odrzucana, nie wywraca całego źródła.

Oczekiwanie (zapisane przed poprawką, dane fikcyjne, zegar 25 XI 2026, bez sieci):
- period_ok odrzuca miesiąc 00 i 13, rok 0000, kwartał Q0/Q5, znaki spoza ASCII i tekst — bez wyjątku;
- HICP strefy euro: „2026-00” obok „2026-03” → OK, zapisany tylko 2026-03, rejected=1 (dotąd zapis 2026-00);
- HICP: „2026-0x” obok „2026-03” → OK, 2026-03 zapisany (dotąd FAILED_INTERNAL i 0 obserwacji);
- EU-27: „2026-Q5” w PKB obok poprawnego „2026-Q2” → OK, 2026-Q2 zapisany, komórka odrzucona (dotąd ValueError).
"""
from __future__ import annotations

import re
import unittest
from datetime import date
from urllib.parse import parse_qsl

import test_claude_review_sources_20261218 as review
from gi_sources.adapters.europe import EU27, EurostatEuCore, EurostatHicpEuroArea, period_bounds, period_ok

reply = review.reply
TODAY = date(2026, 11, 25)


def declared(dataset: str, data: dict) -> dict:
    """GI-I34 (rozszerzenie fikstury): Eurostat deklaruje każdy wymiar zbioru, także zawężone zapytaniem (jedna kategoria).
    Wymiary rozmiaru 1 dodane z przodu nie zmieniają numerów komórek."""
    asked = dict(parse_qsl(next(query for name, query, *_ in EurostatEuCore.DATASETS.values() if name == dataset)))
    return dict(data, id=list(asked) + data["id"], size=[1] * len(asked) + data["size"],
                dimension={**{name: {"category": {"index": {code: 0}}} for name, code in asked.items()}, **data["dimension"]})


def cube(dims: list[tuple[str, list[str]]], cells: dict[tuple[str, ...], float]) -> dict:
    ids = [name for name, _ in dims]
    sizes = [len(codes) for _, codes in dims]
    dimension = {name: {"category": {"index": {code: i for i, code in enumerate(codes)}}} for name, codes in dims}
    value = {}
    for coords, v in cells.items():
        flat = 0
        for (name, codes), code in zip(dims, coords):
            flat = flat * len(codes) + codes.index(code)
        value[str(flat)] = v
    return {"class": "dataset", "id": ids, "size": sizes, "dimension": dimension, "value": value, "updated": "2026-11-20T11:00:00+0100"}


class PeriodIsACalendarPeriod(unittest.TestCase):
    def test_impossible_periods_are_refused_without_an_exception(self) -> None:
        for period, frequency in (("2026-00", "M"), ("2026-13", "M"), ("2026-0x", "M"), ("0000-05", "M"), ("２０２６-03", "M"),
                                  ("2026-3", "M"), (" 2026-03", "M"), ("0000", "A"), ("2026-Q0", "Q"), ("2026-Q5", "Q"),
                                  ("2026-QX", "Q"), ("0000-Q1", "Q"), ("2026", "M"), ("", "A"), (None, "M"), (2026, "A")):
            with self.subTest(period=period, frequency=frequency):
                self.assertFalse(period_ok(period, frequency, TODAY))

    def test_real_periods_and_their_bounds(self) -> None:
        self.assertTrue(period_ok("2026-03", "M", TODAY))
        self.assertTrue(period_ok("2026-Q2", "Q", TODAY))
        self.assertTrue(period_ok("2025", "A", TODAY))
        self.assertFalse(period_ok("2026-12", "M", TODAY))           # przyszły miesiąc
        self.assertEqual(period_bounds("2024-02", "M"), ("2024-02-01", "2024-02-29"))
        self.assertEqual(period_bounds("2026-Q4", "Q"), ("2026-10-01", "2026-12-31"))


class HicpEuroAreaKeepsTheGoodNeighbour(review.StoreCase):
    def run_hicp(self, bad: str):
        data = cube([("unit", ["I25"]), ("geo", ["EA20"]), ("coicop18", ["TOTAL"]), ("time", [bad, "2026-03"])],
                    {("I25", "EA20", "TOTAL", bad): 10.0, ("I25", "EA20", "TOTAL", "2026-03"): 11.0})
        self.source.on(r"ec\.europa\.eu/eurostat/api/dissemination/statistics/1\.0/data/prc_hicp_minr", reply(data))
        return self.run_adapter(EurostatHicpEuroArea())

    def test_month_zero_is_rejected_not_stored(self) -> None:
        result = self.run_hicp("2026-00")
        run = dict(self.store.runs("eurostat-hicp-euro-area", 1)[0])
        self.assertEqual(result.status, "OK", run)
        self.assertEqual(run["rejected"], 1)
        periods = [r[0] for r in self.store.db.execute("SELECT period FROM observations WHERE series_id LIKE 'eurostat:prc_hicp_minr:%'")]
        self.assertEqual(periods, ["2026-03"])

    def test_text_month_does_not_end_the_run(self) -> None:
        result = self.run_hicp("2026-0x")
        run = dict(self.store.runs("eurostat-hicp-euro-area", 1)[0])
        self.assertEqual(result.status, "OK", run)
        self.assertEqual(run["rejected"], 1)
        self.assertEqual(self.count("SELECT COUNT(*) FROM observations WHERE period='2026-03'"), 1)


class EuCoreKeepsTheGoodNeighbour(review.StoreCase):
    TIMES = {"prc_hicp_minr": ["2026-09", "2026-00"], "une_rt_m": ["2026-09", "2026-13"], "namq_10_gdp": ["2026-Q2", "2026-Q5"],
             "demo_pjan": ["2025", "0000"]}

    def answer(self, url: str, match: re.Match):
        dataset = match.group(1)
        geos = list(EU27) + ["EU27_2020"]
        good, bad = self.TIMES[dataset]
        cells = {(geo, good): 1.5 for geo in geos}
        cells[("PL", bad)] = 9.9
        return reply(declared(dataset, cube([("geo", geos), ("time", [good, bad])], cells)))

    def test_one_impossible_period_per_dataset_is_rejected_alone(self) -> None:
        self.source.on(r"eurostat/api/dissemination/statistics/1\.0/data/(\w+)\?", self.answer)
        result = self.run_adapter(EurostatEuCore())
        run = dict(self.store.runs("eurostat-eu-core", 1)[0])
        self.assertEqual(result.status, "OK", run)
        self.assertEqual(run["rejected"], 4)
        stored = {r[0] for r in self.store.db.execute("SELECT DISTINCT period FROM observations WHERE series_id LIKE 'eurostat-eu:%'")}
        self.assertEqual(stored, {"2026-09", "2026-Q2", "2025"})
        self.assertEqual(self.count("SELECT COUNT(*) FROM observations WHERE series_id='eurostat-eu:gdp:PL' AND period='2026-Q2'"), 1)


if __name__ == "__main__":
    unittest.main()
