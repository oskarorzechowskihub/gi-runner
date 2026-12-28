"""Spójność odpowiedzi BDL przed zapisem. Dane wyłącznie syntetyczne."""
import unittest

import test_v51_r40_04_bdl_wszystkie_odrzucone_20261225 as bdl
from gi_sources.adapters.gus_bdl import GusBdlRegional, VOIVODESHIPS


class BdlRows(bdl.base.review.StoreCase):
    def respond(self, last_values):
        self.source.on(r"/attributes\?", bdl.base.reply({"results": [{"id": 1, "name": "wartość", "symbol": ""}]}))
        last = list(GusBdlRegional.VARIABLES)[-1]

        def data(_url, match):
            variable, level = map(int, match.groups())
            ids = ["01%s00000000" % code for code in sorted(VOIVODESHIPS)] if level else ["000000000000"]
            units = [{"id": code, "name": "Test", "values": [{"year": "2024", "val": 42, "attrId": 1}]} for code in ids]
            if variable == last and level:
                if last_values is ...:
                    del units[-1]["values"]
                else:
                    units[-1]["values"] = last_values
            return bdl.base.reply({"variableId": variable, "totalRecords": len(units),
                                   "lastUpdate": "2026-11-20T07:15:00", "results": units})

        self.source.on(r"/data/by-variable/(\d+)\?.*unit-level=(\d)", data)
        return self.run_adapter(GusBdlRegional())

    def invalid_shape(self, values):
        result = self.respond(values)
        self.assertEqual(result.status, "FAILED_SOURCE_FORMAT")
        self.assertEqual(self.count("SELECT COUNT(*) FROM observations"), 0)

    def test_missing_values(self):
        self.invalid_shape(...)

    def test_false_not_empty(self):
        self.invalid_shape(False)

    def test_explicit_null(self):
        self.invalid_shape(None)

    def test_number(self):
        self.invalid_shape(17)

    def test_object(self):
        self.invalid_shape({})

    def test_empty_list_is_allowed(self):
        result = self.respond([])
        self.assertEqual(result.counters["observations_new"], 67)
        self.assertEqual(result.counters["rejected"], 0)

    def bad_year(self, year):
        result = self.respond([{"year": year, "val": 20, "attrId": 1}, {"year": "2023", "val": 12, "attrId": 1}])
        self.assertEqual(result.counters["rejected"], 1)
        self.assertEqual(result.counters["observations_new"], 68)
        self.assertEqual(self.count("SELECT COUNT(*) FROM observations WHERE period='2023'"), 1)

    def test_non_decimal_digit(self):
        self.bad_year("²024")

    def test_non_ascii_digits(self):
        self.bad_year("２０２４")

    def test_future_year(self):
        self.bad_year("2028")
