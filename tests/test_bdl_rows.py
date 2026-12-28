"""Spójność odpowiedzi BDL przed zapisem. Dane wyłącznie syntetyczne."""
import json
import unittest
from datetime import datetime

import test_v51_r40_04_bdl_wszystkie_odrzucone_20261225 as bdl
from gi_sources.adapters.gus_bdl import GusBdlRegional, VOIVODESHIPS


class BdlRows(bdl.base.review.StoreCase):
    def respond(self, last_values, *, omit_all=False, amount=42, mixed=False, count_override=None):
        self.source.on(r"/attributes\?", bdl.base.reply({"results": [{"id": 1, "name": "wartość", "symbol": ""}]}))
        last = list(GusBdlRegional.VARIABLES)[-1]

        def data(_url, match):
            variable, level = map(int, match.groups())
            ids = ["01%s00000000" % code for code in sorted(VOIVODESHIPS)] if level else ["000000000000"]
            units = [{"id": code, "name": "Test", "values": [{"year": "2024", "val": amount, "attrId": 1}]} for code in ids]
            if mixed and not level and variable == 72305:
                units[0]["values"] = []
            if mixed and level and variable == 60270:
                for row in units:
                    row["values"][0]["val"] = "invalid"
            if variable == last and level:
                if last_values is ...:
                    for row in units if omit_all else units[-1:]:
                        del row["values"]
                else:
                    units[-1]["values"] = last_values
            count = len(units)
            if count_override is not None and (variable, level) == count_override[:2]:
                count = count_override[2]
            return bdl.base.reply({"variableId": variable, "totalRecords": count,
                                   "lastUpdate": "2026-11-20T07:15:00", "results": units})

        self.source.on(r"/data/by-variable/(\d+)\?.*unit-level=(\d)", data)
        return self.run_adapter(GusBdlRegional())

    def invalid_count(self, level, count):
        last = list(GusBdlRegional.VARIABLES)[-1]
        good = [{"year": "2024", "val": 42, "attrId": 1}]
        result = self.respond(good, count_override=(last, level, count))
        self.assertEqual(result.status, "FAILED_SOURCE_FORMAT")
        self.assertEqual(self.count("SELECT COUNT(*) FROM observations"), 0)

    def test_true_is_not_a_national_record_count(self):
        self.invalid_count(0, True)

    def test_float_is_not_a_national_record_count(self):
        self.invalid_count(0, 1.0)

    def test_float_is_not_a_regional_record_count(self):
        self.invalid_count(2, 16.0)

    def test_truncated_last_page_is_still_refused(self):
        self.invalid_count(2, 17)

    def test_invalid_last_count_keeps_previous_snapshot_and_allows_recovery(self):
        last = list(GusBdlRegional.VARIABLES)[-1]
        good = [{"year": "2024", "val": 42, "attrId": 1}]
        self.assertEqual(self.respond(good).status, "OK")
        self.clock.advance(2 * 86400)
        changed = [{"year": "2024", "val": 99, "attrId": 1}]
        result = self.respond(changed, amount=99, count_override=(last, 2, 16.0))
        self.assertEqual(result.status, "FAILED_SOURCE_FORMAT")
        self.assertEqual(self.count("SELECT COUNT(*) FROM observations"), 68)
        self.assertEqual(self.count("SELECT COUNT(*) FROM observations WHERE value_text='42' AND is_current=1"), 68)
        self.clock.advance(2 * 86400)
        self.assertEqual(self.respond(changed, amount=99).status, "OK")
        self.assertEqual(self.count("SELECT COUNT(*) FROM observations WHERE value_text='99' AND is_current=1"), 68)

    def invalid_shape(self, values):
        result = self.respond(values)
        self.assertEqual(result.status, "FAILED_SOURCE_FORMAT")
        self.assertEqual(self.count("SELECT COUNT(*) FROM observations"), 0)

    def test_missing_values(self):
        self.invalid_shape(...)

    def test_first_read_missing_entire_region_set(self):
        result = self.respond(..., omit_all=True)
        self.assertEqual(result.status, "FAILED_SOURCE_FORMAT")
        self.assertEqual(self.count("SELECT COUNT(*) FROM observations"), 0)

    def test_known_region_set_lost_keeps_prior_snapshot_and_daily_retry(self):
        good = [{"year": "2024", "val": 42, "attrId": 1}]
        self.assertEqual(self.respond(good).status, "OK")
        self.clock.advance(2 * 86400)
        result = self.respond(..., omit_all=True, amount=99)
        self.assertEqual(result.status, "PARTIAL")
        src = GusBdlRegional.source_id
        run = self.store.runs(src, 1)[0]
        notes = json.loads(run["notes_json"])
        self.assertEqual(notes["partial_reason"], "SERIES_WITHOUT_VALUES")
        self.assertEqual(notes["series_without_values"], ["%d.L2" % list(GusBdlRegional.VARIABLES)[-1]])
        delay = datetime.fromisoformat(self.store.source_state(src)["next_due_at"]) - datetime.fromisoformat(run["finished_at"])
        self.assertEqual(delay.total_seconds(), 86400)
        self.assertEqual(self.count("SELECT COUNT(*) FROM observations"), 68)
        self.assertEqual(self.count("SELECT COUNT(*) FROM observations WHERE value_text='42' AND is_current=1"), 68)
        self.clock.advance(2 * 86400)
        self.assertEqual(self.respond(good, amount=99).status, "OK")
        self.assertEqual(self.count("SELECT COUNT(*) FROM observations WHERE value_text='99' AND is_current=1"), 67)

    def test_mixed_losses_are_all_named_without_writes(self):
        self.assertEqual(self.respond([]).status, "OK")
        self.clock.advance(2 * 86400)
        result = self.respond(..., omit_all=True, amount=99, mixed=True)
        self.assertEqual(result.status, "PARTIAL")
        run = self.store.runs(GusBdlRegional.source_id, 1)[0]
        notes = json.loads(run["notes_json"])
        self.assertEqual(notes["series_without_values"], ["72305.L0", "60270.L2", "458271.L2"])
        self.assertEqual(notes["partial_reason"], "SERIES_WITHOUT_VALUES")
        self.assertEqual(self.count("SELECT COUNT(*) FROM observations"), 67)
        self.assertEqual(result.counters["rejected"], 16)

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
