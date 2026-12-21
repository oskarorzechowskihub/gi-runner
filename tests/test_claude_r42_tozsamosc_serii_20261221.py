"""GI-I34: liczba innej serii nie jest zapisywana pod nazwą serii, o którą pytano.

Przyczyna (audyt Codexa, runda 4, 21 XII 2026): tożsamość obserwacji brała się z zapytania, nie z odpowiedzi.
WDI przyjmował wiersz bez pola indicator (sprawdzany był tylko jawnie inny kod), EBC czytał wyłącznie przedostatni
człon klucza SDMX (waluta, częstotliwość, obszar dowolne), Eurostat EU-27 sprawdzał geo/freq/time, ale nie pozostałe
wymiary zapytania (jednostka, płeć, wiek, korekta sezonowa) — dane innej grupy ludności dostawały metadane żądanej serii.

Oczekiwanie (zapisane przed poprawką; dane fikcyjne, zegar 25 XI 2026 09:00 w Warszawie, bez sieci):
- WDI (rdzeń i trzy adaptery zależne: energia, nauka, transport): wiersz z innym indicator.id, bez indicator albo
  z krajem sprzecznym z kodem ISO3 — odrzucony z powodem SERIES_IDENTITY:<pole>; prawidłowy wiersz zapisany;
- EBC: wiersz z kluczem FM.D.U2.USD… (waluta), FM.M… (częstotliwość), z kluczem prawidłowym, ale kolumną CURRENCY=USD,
  albo z dodatkowym członem przed kluczem — odrzucony (SERIES_IDENTITY:…); prawidłowy wiersz EUR zapisany;
  żadna z niezgodnych liczb nie pojawia się w serii ecb:KR:*;
- Eurostat EU-27: dodatkowa kategoria wymiaru (sex=F obok żądanego T) — wiersze F odrzucone, T zapisane;
  cała odpowiedź innej serii (PC_POP, Y15-24, F, NSA) — nic nie zapisane, przebieg FAILED_SOURCE_FORMAT, poprzednie
  wartości bez zmian; brak wymiaru zapytania w odpowiedzi — tożsamość nieustalona, nic nie zapisane;
- prawidłowe odpowiedzi wszystkich trzech źródeł — OK jak dotąd, rejected=0.
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from urllib.parse import parse_qsl

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import test_claude_review_sources_20261218 as review  # noqa: E402
from gi_sources.adapters.europe import EU27, EcbKeyInterestRates, EurostatEuCore  # noqa: E402
from gi_sources.adapters.worldbank import WorldBankCoreIndicators  # noqa: E402
from gi_sources.adapters.worldbank_sector_indicators import (WorldBankHistoricalLogistics,  # noqa: E402
                                                             WorldBankRenewableEnergy, WorldBankResearchActivity)
from gi_sources.transport import WireResponse  # noqa: E402

reply = review.reply

ECONOMIES = [{"page": 1, "pages": 1, "per_page": "400", "total": 161}, [
    {"id": "POL", "iso2Code": "PL", "name": "Poland", "region": {"id": "ECS", "value": "Europe & Central Asia"},
     "incomeLevel": {"value": "High income"}}] + [
    {"id": "Q%s%s" % (chr(65 + i // 26), chr(65 + i % 26)), "iso2Code": "Q%s" % chr(65 + i % 26), "name": "E%d" % i,
     "region": {"id": "ECS", "value": "r"}, "incomeLevel": {"value": "x"}} for i in range(160)]]

MISSING = object()


def wdi_row(code, year: str, value, *, country: str = "PL", indicator=MISSING) -> dict:
    row = {"country": {"id": country, "value": "Poland"}, "countryiso3code": "POL", "date": year, "value": value,
           "unit": "", "obs_status": "", "decimal": 0}
    row["indicator"] = {"id": code, "value": "x"} if indicator is MISSING else indicator
    return row


def wdi_page(rows: list) -> WireResponse:
    return reply([{"page": 1, "pages": 1, "per_page": 20000, "total": len(rows), "lastupdated": "2026-11-20"}, rows])


class WdiIdentity(review.StoreCase):
    def go(self, adapter, special: dict):
        self.source.on(r"/v2/country\?format=json", reply(ECONOMIES))
        for code in adapter.INDICATORS:
            rows = special.get(code) or [wdi_row(code, "2021", 1.0)]
            self.source.on(r"/indicator/" + code.replace(".", r"\.") + r"\?", wdi_page(rows))
        result = self.run_adapter(adapter)
        run = dict(self.store.runs(adapter.source_id, 1)[0])
        return result, run, json.loads(run["notes_json"] or "{}")

    def values(self, code: str) -> dict[str, str]:
        return {r[0]: r[1] for r in self.store.db.execute(
            "SELECT period, value_text FROM observations WHERE series_id=?", ("worldbank:%s:POL" % code,))}

    def check_adapter(self, adapter) -> None:
        code = list(adapter.INDICATORS)[0]
        other = "NY.GDP.MKTP.CD" if code != "NY.GDP.MKTP.CD" else "SP.POP.TOTL"
        # lata w zakresie każdego adaptera (transport: 2007–2022, pozostałe: ostatnie 6–10 lat)
        # prawidłowy wiersz: liczba dopuszczalna dla każdego z tych wskaźników (GI-I39: indeks LPI ma skalę 1–5)
        rows = [wdi_row(code, "2021", 3.5),                                         # prawidłowy
                wdi_row(code, "2020", 500, indicator={"id": other, "value": "x"}),   # jawnie inny wskaźnik
                wdi_row(code, "2022", 501),                                         # bez pola indicator (usunięte niżej)
                wdi_row(code, "2020", 502, indicator=code),                         # indicator nie jest obiektem
                wdi_row(code, "2022", 503, country="DE")]                           # kraj sprzeczny z ISO3
        del rows[2]["indicator"]
        result, run, notes = self.go(adapter, {code: rows})
        self.assertEqual(result.status, "OK", run)
        self.assertEqual(self.values(code), {"2021": "3.5"}, run)
        self.assertEqual(run["rejected"], 4, run)
        reasons = sorted(entry["code"] for entry in notes["rejections"])
        self.assertEqual(reasons, ["SERIES_IDENTITY:country", "SERIES_IDENTITY:indicator", "SERIES_IDENTITY:indicator",
                                   "SERIES_IDENTITY:indicator"], notes)
        self.assertEqual(self.count("SELECT COUNT(*) FROM observations WHERE value_text IN ('500','501','502','503')"), 0)

    def test_core_population_does_not_take_a_foreign_number(self) -> None:
        self.check_adapter(WorldBankCoreIndicators())

    def test_energy_science_transport_check_identity_too(self) -> None:
        for adapter in (WorldBankRenewableEnergy(), WorldBankResearchActivity(), WorldBankHistoricalLogistics()):
            with self.subTest(adapter=adapter.source_id):
                self.check_adapter(adapter)
                self.clock.advance(40 * 86400)

    def test_consistent_answer_stays_ok(self) -> None:
        result, run, _ = self.go(WorldBankCoreIndicators(), {})
        self.assertEqual(result.status, "OK", run)
        self.assertEqual(run["rejected"], 0, run)


ECB_HEAD = "KEY,FREQ,REF_AREA,CURRENCY,PROVIDER_FM,INSTRUMENT_FM,PROVIDER_FM_ID,DATA_TYPE_FM,TIME_PERIOD,OBS_VALUE,OBS_STATUS\n"


def ecb_line(key: str, day: str, value: str, *, columns: str | None = None) -> str:
    parts = key.split(".")
    dims = columns if columns is not None else ",".join(parts[1:8]) if len(parts) == 8 else ",".join([""] * 7)
    return "%s,%s,%s,%s,A\n" % (key, dims, day, value)


class EcbIdentity(review.StoreCase):
    def go(self, body: str):
        self.source.on(r"data-api\.ecb\.europa\.eu", WireResponse(200, {"content-type": "text/csv"}, body.encode("utf-8")))
        result = self.run_adapter(EcbKeyInterestRates())
        run = dict(self.store.runs("ecb-key-interest-rates", 1)[0])
        return result, run, json.loads(run["notes_json"] or "{}")

    def test_full_sdmx_key_and_dimension_columns_must_match(self) -> None:
        body = (ECB_HEAD
                + ecb_line("FM.D.U2.EUR.4F.KR.MRR_FR.LEV", "2026-11-24", "2.15")                       # prawidłowy
                + ecb_line("FM.D.U2.USD.4F.KR.MRR_FR.LEV", "2026-11-23", "4.0")                        # waluta USD
                + ecb_line("FM.M.U2.EUR.4F.KR.DFR.LEV", "2026-11-23", "4.1")                           # miesięczna
                + ecb_line("FM.D.U2.EUR.4F.KR.MRR_FR.LEV", "2026-11-20", "4.2",
                           columns="D,U2,USD,4F,KR,MRR_FR,LEV")                                        # kolumna sprzeczna
                + ecb_line("X.FM.D.U2.EUR.4F.KR.MLFR.LEV", "2026-11-23", "4.3",
                           columns="D,U2,EUR,4F,KR,MLFR,LEV"))                                         # obcy przedrostek
        result, run, notes = self.go(body)
        self.assertEqual(result.status, "OK", run)
        stored = [tuple(r) for r in self.store.db.execute("SELECT series_id, period, value_text FROM observations")]
        self.assertEqual(stored, [("ecb:KR:MRR_FR", "2026-11-24", "2.15")])
        self.assertEqual(run["rejected"], 4, run)
        reasons = sorted(entry["code"] for entry in notes["rejections"])
        self.assertEqual(reasons, ["SERIES_IDENTITY:CURRENCY", "SERIES_IDENTITY:KEY", "SERIES_IDENTITY:KEY",
                                   "SERIES_IDENTITY:KEY"], notes)

    def test_csv_without_dimension_columns_is_checked_by_the_key(self) -> None:
        body = ("KEY,TIME_PERIOD,OBS_VALUE\n" "FM.D.U2.EUR.4F.KR.DFR.LEV,2026-11-24,2.00\n"
                "FM.D.U2.USD.4F.KR.DFR.LEV,2026-11-24,5.00\n")
        result, run, _ = self.go(body)
        self.assertEqual(result.status, "OK", run)
        self.assertEqual([tuple(r) for r in self.store.db.execute("SELECT series_id, value_text FROM observations")],
                         [("ecb:KR:DFR", "2.00")])
        self.assertEqual(run["rejected"], 1, run)

    def test_consistent_answer_stays_ok(self) -> None:
        body = ECB_HEAD + "".join(ecb_line("FM.D.U2.EUR.4F.KR.%s.LEV" % code, "2026-11-24", "2.0") for code in ("MRR_FR", "DFR", "MLFR"))
        result, run, _ = self.go(body)
        self.assertEqual((result.status, run["rejected"], run["observations_new"]), ("OK", 0, 3), run)


GEOS = list(EU27) + ["EU27_2020"]
TIMES = {"prc_hicp_minr": "2026-09", "une_rt_m": "2026-10", "namq_10_gdp": "2026-Q2", "demo_pjan": "2025"}
FREQ = {"prc_hicp_minr": "M", "une_rt_m": "M", "namq_10_gdp": "Q", "demo_pjan": "A"}
QUERY = {dataset: dict(parse_qsl(query)) for dataset, query, *_ in EurostatEuCore.DATASETS.values()}


def cube(dims: list[tuple[str, list[str]]], cells: dict[tuple[str, ...], float]) -> dict:
    """JSON-stat 2.0 jak u Eurostatu: każdy wymiar zbioru zadeklarowany, także te zawężone zapytaniem (rozmiar 1)."""
    ids = [name for name, _ in dims]
    value = {}
    for coords, v in cells.items():
        flat = 0
        for (name, codes), code in zip(dims, coords):
            flat = flat * len(codes) + codes.index(code)
        value[str(flat)] = v
    return {"version": "2.0", "class": "dataset", "id": ids, "size": [len(codes) for _, codes in dims],
            "dimension": {name: {"category": {"index": {c: i for i, c in enumerate(codes)}}} for name, codes in dims},
            "value": value, "updated": "2026-11-20T11:00:00+0100"}


def dataset_answer(dataset: str, override: dict[str, list[str]] | None = None, drop: str | None = None,
                   value_of=lambda coords: 3.0) -> dict:
    asked = dict(QUERY[dataset], **(override or {}))
    dims = [("freq", [FREQ[dataset]])] + [(name, codes if isinstance(codes, list) else [codes]) for name, codes in asked.items()
                                          if name != drop] + [("geo", GEOS), ("time", [TIMES[dataset]])]
    cells = {}

    def walk(prefix: tuple, rest: list) -> None:
        if not rest:
            cells[prefix] = value_of(dict(zip([n for n, _ in dims], prefix)))
            return
        for code in rest[0][1]:
            walk(prefix + (code,), rest[1:])
    walk((), dims)
    return cube(dims, cells)


class EurostatIdentity(review.StoreCase):
    def go(self, special: dict):
        def answer(url, match):
            dataset = match.group(1)
            return reply(special[dataset]() if dataset in special else dataset_answer(dataset))
        self.source.on(r"eurostat/api/dissemination/statistics/1\.0/data/(\w+)\?", answer)
        result = self.run_adapter(EurostatEuCore())
        run = dict(self.store.runs("eurostat-eu-core", 1)[0])
        return result, run, json.loads(run["notes_json"] or "{}")

    def unemployment(self) -> dict[str, str]:
        return {r[0]: r[1] for r in self.store.db.execute(
            "SELECT series_id, value_text FROM observations WHERE series_id LIKE 'eurostat-eu:unemployment:%'")}

    def test_extra_category_of_a_queried_dimension_is_rejected(self) -> None:
        result, run, notes = self.go({"une_rt_m": lambda: dataset_answer(
            "une_rt_m", {"sex": ["T", "F"]}, value_of=lambda c: 3.0 if c["sex"] == "F" else 5.5)})
        self.assertEqual(result.status, "OK", run)
        values = self.unemployment()
        self.assertEqual(len(values), 28)
        self.assertEqual(set(values.values()), {"5.5"})                        # tylko sex=T
        self.assertEqual(run["rejected"], 28, run)
        self.assertEqual({entry["code"] for entry in notes["rejections"]}, {"SERIES_IDENTITY:sex"})

    def test_answer_for_another_series_stores_nothing(self) -> None:
        override = {"unit": ["PC_POP"], "age": ["Y15-24"], "sex": ["F"], "s_adj": ["NSA"]}
        for name, value in override.items():
            with self.subTest(dimension=name):
                result, run, _ = self.go({"une_rt_m": lambda: dataset_answer("une_rt_m", {name: value})})
                self.assertEqual((result.status, run["error_code"]), ("FAILED_SOURCE_FORMAT", "SERIES_IDENTITY"), run)
                self.assertIn(name, run["error_detail"])
                self.assertEqual(self.unemployment(), {})
                self.clock.advance(86400)
        # pełny wektor z audytu: wszystkie cztery wymiary naraz, po poprawnym odczycie — poprzednie wartości zostają
        self.go({})
        before = self.unemployment()
        self.assertEqual(set(before.values()), {"3.0"})
        self.clock.advance(86400)
        result, run, _ = self.go({"une_rt_m": lambda: dataset_answer("une_rt_m", override, value_of=lambda c: 9.0)})
        self.assertEqual(result.status, "FAILED_SOURCE_FORMAT", run)
        self.assertEqual(self.unemployment(), before)
        self.assertEqual(self.count("SELECT COUNT(*) FROM observations WHERE value_text='9.0'"), 0)

    def test_answer_without_a_queried_dimension_has_no_identity(self) -> None:
        result, run, _ = self.go({"une_rt_m": lambda: dataset_answer("une_rt_m", drop="unit")})
        self.assertEqual((result.status, run["error_code"]), ("FAILED_SOURCE_FORMAT", "SERIES_IDENTITY"), run)
        self.assertEqual(self.unemployment(), {})

    def test_consistent_answers_stay_ok(self) -> None:
        result, run, _ = self.go({})
        self.assertEqual((result.status, run["rejected"]), ("OK", 0), run)
        self.assertEqual(self.count("SELECT COUNT(*) FROM observations WHERE series_id LIKE 'eurostat-eu:%'"), 4 * 28)
        series = self.store.db.execute("SELECT unit, seasonal_adjustment FROM series WHERE series_id='eurostat-eu:unemployment:PL'").fetchone()
        self.assertEqual(tuple(series), ("% aktywnych zawodowo", "SA"))


if __name__ == "__main__":
    unittest.main()
