"""GI-I19: WDI — nagłówek paginacji jest sprawdzany; druga strona lub krótka lista nie dają pełnego sukcesu.

Oczekiwanie (zapisane przed poprawką, dane fikcyjne, zegar 25 XI 2026, bez sieci):
- odpowiedź wskaźnika z pages=2 → zapis strony 1, status PARTIAL, notatka o wskaźniku i liczbie stron (dotąd OK);
- pages=1, ale total=5 przy 1 wierszu → PARTIAL (lista krótsza niż zapowiedziana);
- wiersz z innym indicator.id → odrzucony, nie zapisany pod kodem zapytania;
- pełna, spójna odpowiedź → OK (bez zmian);
- lista gospodarek z pages=2 → PARTIAL (brakujące gospodarki nie znikają po cichu).
"""
from __future__ import annotations

import json

import test_claude_review_sources_20261218 as review
from gi_sources.adapters.worldbank import WorldBankCoreIndicators
from gi_sources.adapters.worldbank_sector_indicators import WorldBankRenewableEnergy

reply = review.reply
ECONOMIES = [{"page": 1, "pages": 1, "per_page": "400", "total": 161}, [
    {"id": "POL", "iso2Code": "PL", "name": "Poland", "region": {"id": "ECS", "value": "Europe & Central Asia"},
     "incomeLevel": {"value": "High income"}}] + [
    {"id": "Q%s%s" % (chr(65 + i // 26), chr(65 + i % 26)), "iso2Code": "Q%s" % chr(65 + i % 26), "name": "E%d" % i,
     "region": {"id": "ECS", "value": "r"}, "incomeLevel": {"value": "x"}} for i in range(160)]]


def row(code: str, year: str = "2024", value: float = 1.0) -> dict:
    return {"indicator": {"id": code}, "country": {"id": "PL"}, "countryiso3code": "POL", "date": year, "value": value,
            "unit": "", "obs_status": "", "decimal": 0}


def page(code: str, rows: list, pages: int = 1, total: int | None = None):
    return reply([{"page": 1, "pages": pages, "per_page": 20000, "total": len(rows) if total is None else total,
                   "lastupdated": "2026-11-20"}, rows])


class WdiPagination(review.StoreCase):
    def script(self, adapter, special: dict, economies=ECONOMIES) -> None:
        self.source.on(r"/v2/country\?format=json", reply(economies))
        for code in adapter.INDICATORS:
            self.source.on(r"/indicator/" + code.replace(".", r"\.") + r"\?", special.get(code) or page(code, [row(code)]))

    def go(self, adapter):
        result = self.run_adapter(adapter)
        run = dict(self.store.runs(adapter.source_id, 1)[0])
        return result, run, json.loads(run["notes_json"] or "{}")

    def test_second_page_is_not_a_full_success(self) -> None:
        adapter = WorldBankRenewableEnergy()
        code = list(adapter.INDICATORS)[0]
        self.script(adapter, {code: page(code, [row(code)], pages=2, total=2)})
        result, run, notes = self.go(adapter)
        self.assertEqual(result.status, "PARTIAL", run)
        self.assertEqual(notes["partial_reason"], "MORE_PAGES")
        self.assertEqual(notes["pages_not_read"], {code: {"pages": 2, "total": 2, "rows": 1}})
        self.assertEqual(self.count("SELECT COUNT(*) FROM observations WHERE series_id=?", "worldbank:%s:POL" % code), 1)

    def test_short_list_against_declared_total_is_partial(self) -> None:
        adapter = WorldBankCoreIndicators()
        code = "SP.POP.TOTL"
        self.script(adapter, {code: page(code, [row(code)], pages=1, total=5)})
        result, run, notes = self.go(adapter)
        self.assertEqual(result.status, "PARTIAL", run)
        self.assertIn(code, notes["pages_not_read"])

    def test_row_of_another_indicator_is_rejected(self) -> None:
        adapter = WorldBankCoreIndicators()
        code = "SP.POP.TOTL"
        self.script(adapter, {code: page(code, [row(code), row("NY.GDP.MKTP.CD", "2023", 9.0)])})
        result, run, _ = self.go(adapter)
        self.assertEqual(result.status, "OK", run)
        self.assertEqual(run["rejected"], 1)
        self.assertEqual(self.count("SELECT COUNT(*) FROM observations WHERE series_id=? AND period='2023'", "worldbank:%s:POL" % code), 0)

    def test_consistent_answer_stays_ok(self) -> None:
        adapter = WorldBankCoreIndicators()
        self.script(adapter, {})
        result, run, notes = self.go(adapter)
        self.assertEqual(result.status, "OK", run)
        self.assertNotIn("pages_not_read", notes)

    def test_paged_economy_list_is_partial(self) -> None:
        adapter = WorldBankCoreIndicators()
        economies = [dict(ECONOMIES[0], pages=2, total=300), ECONOMIES[1]]
        self.script(adapter, {}, economies)
        result, run, notes = self.go(adapter)
        self.assertEqual(result.status, "PARTIAL", run)
        self.assertIn("country", notes["pages_not_read"])
