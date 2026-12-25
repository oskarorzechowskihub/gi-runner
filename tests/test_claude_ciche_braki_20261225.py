"""R52-GI-131: wskaźnik, który miał już wartości, a w tym przebiegu nie dał żadnej, nie jest „bez zmian”.

Przed poprawką (5d0f92f) Bank Światowy i GUS BDL kończyły przebieg jako OK, gdy tylko jeden z kilku wskaźników stracił
wszystkie wartości (odrzucone przez zmianę formatu) albo gdy źródło zmieniło nazwę pola i pozycje po cichu pominięto.
Oczekiwanie: PARTIAL z SERIES_WITHOUT_VALUES i nazwą wskaźnika, następny odczyt w zwykłym terminie, dawne wartości zostają.
Bez alarmu: wskaźnik, który nigdy nie miał wartości w badanym okresie, pojedynczy brak i zwykły przebieg bez zmian.
Dane TEST_FIXTURE, bez sieci.
"""
from __future__ import annotations

import json
import sys
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_claude_r42_data_zbioru_20261221 as base  # noqa: E402
import test_claude_r42_strony_wdi_20261221 as wdi  # noqa: E402
from gi_sources import audit_export  # noqa: E402
from gi_sources.adapter import SchemaError  # noqa: E402
from gi_sources.adapters.gus_bdl import VOIVODESHIPS, GusBdlRegional  # noqa: E402
from gi_sources.adapters.worldbank import WorldBankCoreIndicators  # noqa: E402
from gi_sources.adapters.worldbank_sector_indicators import WorldBankRenewableEnergy  # noqa: E402
from gi_sources.store import Observation  # noqa: E402

DAY = 86400


class Case(base.review.StoreCase):
    def go(self, adapter):
        result = self.run_adapter(adapter)
        self.last = dict(self.store.runs(adapter.source_id, 1)[0])
        self.clock.advance(2 * DAY)
        return result.status, json.loads(self.last["notes_json"] or "{}")

    def values(self) -> list:
        return [tuple(row) for row in self.store.db.execute(
            "SELECT series_id, period, revision, value_text, is_current FROM observations ORDER BY 1, 2, 3")]

    def wait(self, adapter) -> float:
        due = datetime.fromisoformat(self.store.source_state(adapter.source_id)["next_due_at"])
        return (due - self.clock.now()).total_seconds() + 2 * DAY


class WorldBank(Case):
    adapter = WorldBankCoreIndicators()
    code, rejected = "NY.GDP.MKTP.CD", "SERIES_WITHOUT_VALUES"

    def serve(self, special: dict | None = None) -> None:
        self.source.on(r"/v2/country\?format=json", wdi.reply(wdi.ECONOMIES))
        for code in self.adapter.INDICATORS:
            self.source.on(r"/indicator/" + code.replace(".", r"\.") + r"\?", (special or {}).get(code) or wdi.page(code, [wdi.row(code)]))

    def lost(self, change, reason: str = "SERIES_WITHOUT_VALUES") -> None:
        self.serve()
        self.assertEqual(self.go(self.adapter)[0], "OK")
        before = self.values()
        self.serve({self.code: wdi.page(self.code, [change(wdi.row(self.code))])})
        status, notes = self.go(self.adapter)
        self.assertEqual((status, notes.get("partial_reason"), notes.get("series_without_values")),
                         ("PARTIAL", reason, [self.code]), self.last)
        self.assertEqual(self.values(), before)
        self.assertGreater(self.wait(self.adapter), self.adapter.schedule.interval_seconds * 0.9)
        self.assertEqual(audit_export.next_action_of(status, self.last["error_code"], self.last["notes_json"]), "REVIEW_PARSER")
        self.serve()
        status, notes = self.go(self.adapter)
        self.assertEqual((status, "series_without_values" in notes), ("OK_NO_CHANGE", False), self.last)

    def test_all_values_of_one_indicator_rejected(self) -> None:
        self.lost(lambda row: dict(row, value="1.0"), self.rejected)

    def test_renamed_value(self) -> None:
        self.lost(lambda row: {("val" if key == "value" else key): value for key, value in row.items()})

    def test_renamed_country_code(self) -> None:
        self.lost(lambda row: {("iso3" if key == "countryiso3code" else key): value for key, value in row.items()})

    def test_empty_answer_for_one_indicator(self) -> None:
        self.serve()
        self.go(self.adapter)
        self.serve({self.code: wdi.page(self.code, [])})
        status, notes = self.go(self.adapter)
        self.assertEqual((status, notes.get("series_without_values")), ("PARTIAL", [self.code]), self.last)

    def test_missing_page_keeps_its_own_reason(self) -> None:
        self.serve()
        self.go(self.adapter)
        self.serve({self.code: wdi.page(self.code, [], total=3)})
        status, notes = self.go(self.adapter)
        self.assertEqual((status, notes["partial_reason"], notes["series_without_values"]), ("PARTIAL", "MORE_PAGES", [self.code]), self.last)

    def test_everything_rejected_keeps_its_own_reason(self) -> None:
        self.serve()
        self.go(self.adapter)
        self.serve({code: wdi.page(code, [dict(wdi.row(code), value="1.0")]) for code in self.adapter.INDICATORS})
        status, notes = self.go(self.adapter)
        self.assertEqual((status, notes["partial_reason"]), ("PARTIAL", "ALL_ROWS_REJECTED"), self.last)
        self.assertEqual(notes["series_without_values"], list(self.adapter.INDICATORS))

    def test_an_indicator_never_published_is_no_alarm(self) -> None:
        for _ in range(2):
            self.serve({self.code: wdi.page(self.code, [dict(wdi.row(self.code), value=None)])})
            status, notes = self.go(self.adapter)
            self.assertIn(status, ("OK", "OK_NO_CHANGE"), self.last)
            self.assertNotIn("partial_reason", notes)

    def test_values_older_than_the_window_are_no_alarm(self) -> None:
        self.serve({self.code: wdi.page(self.code, [wdi.row(self.code, "2020")])})
        self.assertEqual(self.go(self.adapter)[0], "OK")
        self.clock.advance(400 * DAY)                                       # the window has moved past 2020
        self.serve({self.code: wdi.page(self.code, [dict(wdi.row(self.code), value=None)])})
        status, notes = self.go(self.adapter)
        self.assertEqual((status, notes.get("series_without_values")), ("OK_NO_CHANGE", None), self.last)

    def test_a_value_undone_with_its_unit_was_not_read(self) -> None:
        self.serve()
        self.go(self.adapter)
        code = self.code

        class Undone(type(self.adapter)):
            def run(self, ctx) -> None:
                try:
                    with ctx.unit():
                        ctx.put_observation(Observation(series_id="worldbank:%s:POL" % code, period="2024", period_start="2024-01-01",
                                                        period_end="2024-12-31", value_text="2.0", response_sha256="0" * 64))
                        ctx._write_pending()
                        raise SchemaError("TEST")
                except SchemaError:
                    ctx.check_values({code: "worldbank:%s:*" % code}, "2020-01-01")

        status, notes = self.go(Undone())
        self.assertEqual((status, notes.get("series_without_values")), ("PARTIAL", [self.code]), self.last)

    def test_no_value_published_after_earlier_values(self) -> None:
        self.lost(lambda row: dict(row, value=None))


class RenewableEnergy(WorldBank):
    """The same reader with a single indicator: when it is all rejected, so is the whole source (ALL_ROWS_REJECTED)."""
    adapter = WorldBankRenewableEnergy()
    code, rejected = "EG.FEC.RNEW.ZS", "ALL_ROWS_REJECTED"


class Bdl(Case):
    adapter = GusBdlRegional()

    def serve(self, change=None, where=(60270, 2)) -> None:
        self.source.on(r"/attributes\?", base.reply({"results": [{"id": 1, "name": "wartość", "symbol": ""}]}))

        def data(_url, match):
            variable, level = int(match.group(1)), int(match.group(2))
            units = [("000000000000", "POLSKA")] if level == 0 else [("01%s00000000" % code, "WOJ. %s" % code) for code in sorted(VOIVODESHIPS)]
            rows = [{"id": number, "name": name, "values": [{"year": "2024", "val": 10.5, "attrId": 1}]} for number, name in units]
            if change and (variable, level) == where:
                rows = [change(row) for row in rows]
            return base.reply({"variableId": variable, "totalRecords": len(rows), "lastUpdate": "2026-11-20T07:15:00", "results": rows})
        self.source.on(r"/data/by-variable/(\d+)\?.*unit-level=(\d)", data)

    def lost(self, change, where, name) -> None:
        self.serve()
        self.assertEqual(self.go(self.adapter)[0], "OK")
        before = self.values()
        self.serve(change, where)
        status, notes = self.go(self.adapter)
        self.assertEqual((status, notes.get("partial_reason"), notes.get("series_without_values")),
                         ("PARTIAL", "SERIES_WITHOUT_VALUES", [name]), self.last)
        self.assertEqual(self.values(), before)
        self.assertGreater(self.wait(self.adapter), self.adapter.schedule.interval_seconds * 0.9)

    def test_all_regions_of_one_variable_rejected(self) -> None:
        self.lost(lambda row: dict(row, values=[dict(item, val="10.5") for item in row["values"]]), (60270, 2), "60270.L2")

    def test_renamed_attribute(self) -> None:
        self.lost(lambda row: dict(row, values=[{"year": "2024", "val": 10.5, "attributeId": 1}]), (60270, 2), "60270.L2")

    def test_national_figure_alone(self) -> None:
        self.lost(lambda row: {"id": row["id"], "name": row["name"], "data": row["values"]}, (72305, 0), "72305.L0")

    def test_one_region_without_values_is_no_alarm(self) -> None:
        self.serve()
        self.go(self.adapter)
        self.serve(lambda row: dict(row, values=[]) if row["id"].startswith("0102") else row, (60270, 2))
        status, notes = self.go(self.adapter)
        self.assertEqual((status, notes.get("partial_reason")), ("OK_NO_CHANGE", None), self.last)


if __name__ == "__main__":
    unittest.main()
