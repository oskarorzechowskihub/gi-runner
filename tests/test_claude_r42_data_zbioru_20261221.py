"""GI-I36: data aktualizacji całego zbioru nie jest datą publikacji każdej wartości.

Przyczyna (audyt Codexa, runda 4, 21 XII 2026): WDI (lastupdated w kopercie), GUS BDL (lastUpdate odpowiedzi) i Eurostat
(updated zbioru) kopiowały znacznik aktualizacji całej odpowiedzi do published_at każdej obserwacji, a
comparison.publication podawał go jako published_at_status=FROM_SOURCE — lata 2022 i 2024 wyglądały na opublikowane
tego samego dnia.

Oczekiwanie (zapisane przed poprawką; dane fikcyjne, zegar 25 XI 2026 09:00 w Warszawie, bez sieci):
- WDI i BDL (rzeczywiste adaptery), Eurostat EU-27 i HICP strefy euro: obserwacje z różnych okresów nie mają published_at;
  data zbioru jest zachowana osobno (metadane serii dataset_updated_at), API i eksport portalu podają
  published_at=None, published_at_status=DATASET_UPDATE_ONLY, dataset_updated_at i first_seen_by_gi_at;
- rekord zapisany dawniej z datą zbioru w published_at nie jest przepisywany: ponowny odczyt tej samej liczby
  (bez daty, z nowszą datą zbioru) = bez nowej wersji, bez rewizji i bez wpisu w feedzie; API nie podaje jego daty jako
  daty publikacji;
- jawna indywidualna data publikacji (NBP: dzień tabeli) dalej FROM_SOURCE.
"""
from __future__ import annotations

import json
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import test_claude_review_sources_20261218 as review  # noqa: E402
from gi_sources.adapters.europe import EU27, EurostatEuCore, EurostatHicpEuroArea  # noqa: E402
from gi_sources.adapters.gus_bdl import VOIVODESHIPS, GusBdlRegional  # noqa: E402
from gi_sources.adapters.nbp import NbpGoldPrice  # noqa: E402
from gi_sources.adapters.worldbank import WorldBankCoreIndicators  # noqa: E402
from gi_sources.api import PREFIX, Api  # noqa: E402
from gi_sources.portal_export import build_export  # noqa: E402
from gi_sources.store import Observation  # noqa: E402

reply = review.reply
DATASET_DAY = "2026-11-25"
ECONOMIES = [{"page": 1, "pages": 1, "per_page": "400", "total": 161}, [
    {"id": "POL", "iso2Code": "PL", "name": "Poland", "region": {"id": "ECS", "value": "Europe & Central Asia"},
     "incomeLevel": {"value": "High income"}}] + [
    {"id": "Q%s%s" % (chr(65 + i // 26), chr(65 + i % 26)), "iso2Code": "Q%s" % chr(65 + i % 26), "name": "E%d" % i,
     "region": {"id": "ECS", "value": "r"}, "incomeLevel": {"value": "x"}} for i in range(160)]]


def wdi(code: str, values: dict[str, float], updated: str = DATASET_DAY):
    rows = [{"indicator": {"id": code, "value": "x"}, "country": {"id": "PL", "value": "Poland"}, "countryiso3code": "POL",
             "date": year, "value": value, "unit": "", "obs_status": "", "decimal": 0} for year, value in values.items()]
    return reply([{"page": 1, "pages": 1, "per_page": 20000, "total": len(rows), "lastupdated": updated}, rows])


class Case(review.StoreCase):
    def api(self, *adapters):
        return Api(self.path, {adapter.source_id: adapter for adapter in adapters},
                   now=lambda: datetime(2026, 11, 25, 12, 0, tzinfo=timezone.utc))

    def api_observations(self, adapter, series_id: str) -> dict[str, dict]:
        status, body = self.api(adapter).get(PREFIX + "/economy/observations", {"id": series_id})
        self.assertEqual(status, 200, body)
        return {item["period"]: item for item in body["data"]["observations"]}

    def stored(self, series_id: str) -> dict[str, dict]:
        return {row["period"]: dict(row) for row in self.store.db.execute(
            "SELECT * FROM observations WHERE series_id=? AND is_current=1", (series_id,))}

    def assert_dataset_dated(self, adapter, series_id: str, periods: set[str], dataset: str) -> None:
        stored = self.stored(series_id)
        self.assertEqual(set(stored), periods)
        self.assertEqual({row["published_at"] for row in stored.values()}, {None}, stored)
        metadata = json.loads(self.store.db.execute("SELECT metadata_json FROM series WHERE series_id=?", (series_id,)).fetchone()[0])
        self.assertEqual(metadata.get("dataset_updated_at"), dataset)
        items = self.api_observations(adapter, series_id)
        for period in periods:
            item = items[period]
            self.assertEqual((item["published_at"], item["published_at_status"], item["dataset_updated_at"]),
                             (None, "DATASET_UPDATE_ONLY", dataset), item)
            self.assertEqual(item["first_seen_by_gi_at"], stored[period]["recorded_at"])


class WorldBank(Case):
    def script(self, adapter, values: dict[str, float], updated: str = DATASET_DAY) -> None:
        self.source.on(r"/v2/country\?format=json", reply(ECONOMIES))
        for code in adapter.INDICATORS:
            self.source.on(r"/indicator/" + code.replace(".", r"\.") + r"\?", wdi(code, values, updated))

    def test_two_years_with_one_envelope_date(self) -> None:
        adapter = WorldBankCoreIndicators()
        self.script(adapter, {"2022": 100.0, "2024": 120.0})
        self.assertEqual(self.run_adapter(adapter).status, "OK")
        self.assert_dataset_dated(adapter, "worldbank:SP.POP.TOTL:POL", {"2022", "2024"}, DATASET_DAY)

    def test_portal_export_does_not_call_it_a_publication_date(self) -> None:
        adapter = WorldBankCoreIndicators()
        self.script(adapter, {"2022": 100.0, "2024": 120.0})
        self.run_adapter(adapter)
        export = build_export(self.store, {adapter.source_id: adapter}, permitted={adapter.source_id},
                              now=datetime(2026, 11, 25, 12, 0, tzinfo=timezone.utc))
        entry = next(item for item in export["countries"]["PL"]["indicators"] if item["series_id"] == "worldbank:SP.POP.TOTL:POL")
        self.assertEqual((entry["published_at"], entry["published_at_status"], entry["dataset_updated_at"]),
                         (None, "DATASET_UPDATE_ONLY", DATASET_DAY), entry)

    def test_value_stored_earlier_with_the_dataset_date_is_not_rewritten(self) -> None:
        adapter = WorldBankCoreIndicators()
        self.script(adapter, {"2024": 120.0}, "2026-11-20")
        self.run_adapter(adapter)
        series_id = "worldbank:SP.POP.TOTL:POL"
        # stan sprzed poprawki: data zbioru zapisana jako published_at (jak w magazynie produkcyjnym)
        self.store.db.execute("UPDATE observations SET published_at='2026-11-20' WHERE series_id=?", (series_id,))
        changes = self.count("SELECT COUNT(*) FROM changes")
        self.clock.advance(86400)
        self.script(adapter, {"2024": 120.0}, DATASET_DAY)                 # ta sama liczba, nowsza data zbioru
        result = self.run_adapter(adapter)
        run = dict(self.store.runs(adapter.source_id, 1)[0])
        self.assertEqual((result.status, run["observations_new"], run["observations_revised"]), ("OK_NO_CHANGE", 0, 0), run)
        self.assertNotIn("observations_metadata_updated", run["notes_json"])
        rows = [tuple(r) for r in self.store.db.execute(
            "SELECT revision, published_at FROM observations WHERE series_id=? AND period='2024'", (series_id,))]
        self.assertEqual(rows, [(1, "2026-11-20")])                        # rekord nieprzepisany
        self.assertEqual(self.count("SELECT COUNT(*) FROM changes"), changes)  # bez rewizji i feedu
        item = self.api_observations(adapter, series_id)["2024"]
        self.assertEqual((item["published_at"], item["published_at_status"], item["dataset_updated_at"]),
                         (None, "DATASET_UPDATE_ONLY", DATASET_DAY), item)


def bdl_unit(unit_id: str, name: str, values: dict[str, float]) -> dict:
    return {"id": unit_id, "name": name, "values": [{"year": year, "val": value, "attrId": 1} for year, value in values.items()]}


class GusBdl(Case):
    def test_two_years_with_one_answer_date(self) -> None:
        values = {"2022": 10.5, "2024": 11.5}
        self.source.on(r"/attributes\?", reply({"results": [{"id": 1, "name": "wartość", "symbol": ""}]}))

        def data(url, match):
            variable, level = int(match.group(1)), int(match.group(2))
            units = [bdl_unit("000000000000", "POLSKA", values)] if level == 0 else \
                [bdl_unit("01%s00000000" % code, "WOJ. %s" % code, values) for code in sorted(VOIVODESHIPS)]
            return reply({"variableId": variable, "totalRecords": len(units), "lastUpdate": DATASET_DAY + "T07:15:00",
                          "results": units})
        self.source.on(r"/data/by-variable/(\d+)\?.*unit-level=(\d)", data)
        adapter = GusBdlRegional()
        self.assertEqual(self.run_adapter(adapter).status, "OK")
        self.assert_dataset_dated(adapter, "gus-bdl:72305:PL", {"2022", "2024"}, DATASET_DAY + "T07:15:00")
        self.assert_dataset_dated(adapter, "gus-bdl:60270:PL-12", {"2022", "2024"}, DATASET_DAY + "T07:15:00")


def cube(dims: list[tuple[str, list[str]]], cells: dict[tuple[str, ...], float], updated: str) -> dict:
    ids = [name for name, _ in dims]
    value = {}
    for coords, v in cells.items():
        flat = 0
        for (name, codes), code in zip(dims, coords):
            flat = flat * len(codes) + codes.index(code)
        value[str(flat)] = v
    return {"version": "2.0", "class": "dataset", "id": ids, "size": [len(codes) for _, codes in dims],
            "dimension": {name: {"category": {"index": {c: i for i, c in enumerate(codes)}}} for name, codes in dims},
            "value": value, "updated": updated}


class Eurostat(Case):
    UPDATED = DATASET_DAY + "T11:00:00+0100"

    def test_eu_core_two_periods_one_dataset_date(self) -> None:
        geos = list(EU27) + ["EU27_2020"]
        periods = {"prc_hicp_minr": ["2026-08", "2026-09"], "une_rt_m": ["2026-08", "2026-09"],
                   "namq_10_gdp": ["2026-Q1", "2026-Q2"], "demo_pjan": ["2024", "2025"]}
        queries = {dataset: dict(item.split("=") for item in query.split("&")) for dataset, query, *_ in EurostatEuCore.DATASETS.values()}

        def answer(url, match):
            dataset = match.group(1)
            dims = [(name, [code]) for name, code in queries[dataset].items()] + [("geo", geos), ("time", periods[dataset])]
            cells = {tuple(code for _, (code,) in dims[:-2]) + (g, t): 1.5 for g in geos for t in periods[dataset]}
            return reply(cube(dims, cells, self.UPDATED))
        self.source.on(r"eurostat/api/dissemination/statistics/1\.0/data/(\w+)\?", answer)
        adapter = EurostatEuCore()
        self.assertEqual(self.run_adapter(adapter).status, "OK")
        self.assert_dataset_dated(adapter, "eurostat-eu:unemployment:PL", {"2026-08", "2026-09"}, DATASET_DAY)

    def test_hicp_euro_area_two_months_one_dataset_date(self) -> None:
        dims = [("unit", ["I25", "RCH_A", "RCH_M"]), ("coicop18", ["TOTAL"]), ("geo", ["EA20"]), ("time", ["2026-08", "2026-09"])]
        cells = {(u, "TOTAL", "EA20", t): 2.0 for u in dims[0][1] for t in dims[3][1]}
        self.source.on(r"data/prc_hicp_minr\?", reply(cube(dims, cells, self.UPDATED)))
        adapter = EurostatHicpEuroArea()
        self.assertEqual(self.run_adapter(adapter).status, "OK")
        self.assert_dataset_dated(adapter, "eurostat:prc_hicp_minr:EA20:TOTAL:RCH_A", {"2026-08", "2026-09"}, DATASET_DAY)


class PublicationReading(unittest.TestCase):
    def test_dataset_dated_source_without_any_date_is_not_provided(self) -> None:
        from gi_sources import comparison
        row = {"published_at": None, "recorded_at": "2026-11-25T08:00:00Z"}
        self.assertEqual(comparison.publication(row, dataset_dated=True, dataset_updated_at=None),
                         {"published_at": None, "published_at_status": "NOT_PROVIDED_BY_SOURCE",
                          "first_seen_by_gi_at": "2026-11-25T08:00:00Z"})
        legacy = {"published_at": "2026-11-20", "recorded_at": "2026-11-21T08:00:00Z"}
        self.assertEqual(comparison.publication(legacy, dataset_dated=True)["dataset_updated_at"], "2026-11-20")
        self.assertEqual(comparison.publication(legacy)["published_at_status"], "FROM_SOURCE")


class IndividualDate(Case):
    def test_documented_publication_date_stays_from_source(self) -> None:
        adapter = NbpGoldPrice()
        self.source.on(r"/cenyzlota/", reply([{"data": "2026-11-24", "cena": 500.12}, {"data": "2026-11-25", "cena": 501.0}]))
        self.run_adapter(adapter)
        items = self.api_observations(adapter, "nbp:gold")
        self.assertEqual((items["2026-11-24"]["published_at"], items["2026-11-24"]["published_at_status"]),
                         ("2026-11-24", "FROM_SOURCE"))
        self.assertNotIn("dataset_updated_at", items["2026-11-24"])


if __name__ == "__main__":
    unittest.main()
