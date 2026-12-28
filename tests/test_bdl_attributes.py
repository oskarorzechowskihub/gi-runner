"""Bank Danych Lokalnych. Przypadki syntetyczne, bez sieci."""
import unittest

import test_v51_r40_04_bdl_wszystkie_odrzucone_20261225 as bdl
from gi_sources.adapter import SchemaError
from gi_sources.adapters.gus_bdl import GusBdlRegional, value_attributes


class BdlAttributes(bdl.base.review.StoreCase):
    serve = bdl.AllBdlValuesRejected.serve

    def assert_rejected(self, attr):
        self.serve(103, attr=attr)
        result = self.run_adapter(GusBdlRegional())
        self.assertEqual(result.status, "PARTIAL")
        self.assertEqual(result.counters["rejected"], 68)
        self.assertEqual(result.counters["observations_new"], 0)
        self.assertEqual(self.count("SELECT COUNT(*) FROM observations"), 0)

    def test_boolean_is_not_one(self):
        self.assert_rejected(True)

    def test_float_is_not_an_id(self):
        self.assert_rejected(1.0)

    def test_list_does_not_break_the_run(self):
        self.assert_rejected([])

    def test_object_does_not_break_the_run(self):
        self.assert_rejected({})

    def test_missing_id_is_not_information_about_confidentiality(self):
        self.assert_rejected(None)

    def test_string_does_not_become_a_number(self):
        self.assert_rejected("1")

    def test_plain_zero_is_preserved(self):
        self.serve(0, attr=1)
        result = self.run_adapter(GusBdlRegional())
        self.assertEqual(result.status, "OK")
        self.assertEqual(result.counters["observations_new"], 68)

    def test_no_information_never_becomes_a_value(self):
        self.serve(103, attr=2)
        result = self.run_adapter(GusBdlRegional())
        self.assertEqual(result.counters["observations_new"], 0)
        self.assertEqual(result.counters["rejected"], 0)

    def test_dictionary_id_must_be_an_integer(self):
        for bad in [True, False, 1.0, "1", {}, None]:
            with self.subTest(bad=bad), self.assertRaises(SchemaError):
                value_attributes({"results": [{"id": bad, "name": "wartość"}]})

    def test_conflicting_dictionary_rows_in_both_orders(self):
        normal = {"id": 1, "name": "wartość"}
        hidden = {"id": 1, "name": "brak informacji"}
        for rows in [[normal, hidden], [hidden, normal]]:
            with self.subTest(rows=rows), self.assertRaises(SchemaError):
                value_attributes({"results": rows})

    def test_invalid_symbol_is_a_schema_error(self):
        with self.assertRaises(SchemaError):
            value_attributes({"results": [{"id": 1, "name": "wartość", "symbol": ["?"]}]})

    def test_symbols_and_non_values(self):
        rows = [{"id": 1, "name": "wartość"}, {"id": 2, "name": "brak informacji"},
                {"id": 3, "name": "wartość", "symbol": " * "}]
        self.assertEqual(value_attributes({"results": rows}), {1: None, 3: "*"})
