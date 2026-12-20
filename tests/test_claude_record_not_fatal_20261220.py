"""One malformed record is rejected alone; a malformed declaration is the source's format error, never FAILED_INTERNAL.

Found by mutating real captured Sejm/ELI answers one field at a time (2026-12-20): a list entry that is not an object
(null), an enum field of another type (a list where a string was expected) or a number SQLite cannot hold raised an
AttributeError, TypeError or OverflowError past the adapters' `except SchemaError`, so ONE bad entry ended the whole
source as FAILED_INTERNAL / INTERNAL_ERROR (a red cycle blamed on our code) instead of one counted rejection. The
JSON-stat parser wrapped a value index past the declared cube round by the modulo onto another period (a silent false
"revision") and crashed on other declaration faults. Each test failed on 7cdb57b and passes with the fix. No network.
"""
from __future__ import annotations

import unittest

import test_claude_review_sources_20261218 as review
from gi_sources.adapter import SchemaError, optional
from gi_sources.adapters.eli import EliLegalActs
from gi_sources.adapters.europe import jsonstat_values
from gi_sources.adapters.sejm import SejmProceedings, SejmVotings, non_negative

SEJM, reply = review.SEJM, review.reply


def last_run(case: review.StoreCase, source_id: str) -> dict:
    return dict(case.store.runs(source_id, 1)[0])


class SejmEntryThatIsNotAnObject(review.SejmCase):
    def sitting(self) -> dict:
        return {"number": 70, "dates": ["2026-11-26", "2026-11-27"], "title": "70. Posiedzenie Sejmu", "current": True}

    def test_a_null_sitting_is_one_rejection_and_the_other_sittings_are_stored(self) -> None:
        self.source.on(SEJM + r"/term10/proceedings$", reply([None, self.sitting(), ["70"], "70"]))
        self.source.on(SEJM + r"/term10/committees$", reply([]))
        self.source.on(SEJM + r"/term10/committees/sittings/", reply([]))
        result = self.run_adapter(SejmProceedings())
        run = last_run(self, "sejm-proceedings")
        self.assertIn(result.status, ("OK", "OK_NO_CHANGE"), run)
        self.assertEqual(run["rejected"], 3)
        self.assertEqual(self.count("SELECT COUNT(*) FROM records WHERE record_type='sejm_sitting'"), 1)
        self.assertIn("FIELD_MISSING", run["notes_json"])

    def test_a_null_votings_index_entry_is_a_format_error_of_the_source_not_ours(self) -> None:
        self.source.on(SEJM + r"/term10/votings$", reply([None]))
        result = self.run_adapter(SejmVotings())
        run = last_run(self, "sejm-votings")
        self.assertEqual(result.status, "FAILED_SOURCE_FORMAT", run)
        self.assertEqual(run["error_code"], "FIELD_MISSING")

    def test_helpers_refuse_an_entry_that_is_not_an_object(self) -> None:
        for entry in (None, [], ["x"], "x", 7):
            with self.subTest(entry=entry):
                with self.assertRaises(SchemaError):
                    non_negative(entry, "number", "proceedings[0]")
                with self.assertRaises(SchemaError):
                    optional(entry, "changeDate", str, "search[0]")


class SejmVoteNumberSqliteCannotHold(review.SejmCase):
    def setUp(self) -> None:
        super().setUp()
        self.source.on(SEJM + r"/term10/votings$", reply([{"proceeding": 69, "date": "2026-11-21", "votingsNum": 1}]))

        def detail(_url, match):
            answer = review.voting(int(match.group(1)), int(match.group(2)))
            answer["votes"].append({"MP": 10 ** 20, "vote": "NO", "firstName": "Anna", "lastName": "Testowa", "club": "K2"})
            answer["votes"].append({"MP": -1, "vote": "NO", "firstName": "Ewa", "lastName": "Testowa", "club": "K2"})
            return reply(answer)

        self.source.on(SEJM + r"/term10/votings/(\d+)/(\d+)$", detail)
        self.store.set_checkpoint("sejm-votings", "day_counts", {"69|2026-11-21": 1}, self.now_text())
        self.store.set_checkpoint("sejm-votings", "pending_details", [[69, 1]], self.now_text())

    def test_the_bad_votes_are_rejected_and_the_sheet_is_stored(self) -> None:
        result = self.run_adapter(SejmVotings())
        run = last_run(self, "sejm-votings")
        self.assertEqual(result.status, "OK", run)
        self.assertEqual(run["rejected"], 2)
        self.assertIn("VALUE_RANGE", run["notes_json"])
        self.assertEqual(self.count("SELECT COUNT(*) FROM voting_votes"), 1)


class EliFieldOfAnotherType(review.StoreCase):
    ACT = {"ELI": "DU/2026/1201", "address": "WDU20260001201", "title": "Rozporządzenie testowe",
           "promulgation": "2026-11-24", "inForce": ["IN_FORCE"],
           "texts": [{"fileName": "D20261201.pdf", "type": ["O"]}, {"fileName": "D20261201L.pdf", "type": "O"}]}

    def setUp(self) -> None:
        super().setUp()
        empty = {"count": 0, "items": [], "offset": 0, "totalCount": 0}
        self.source.on(r"/eli/acts/search\?publisher=MP", reply(empty))
        self.source.on(r"/eli/acts/search\?publisher=DU", reply({"count": 1, "items": [self.ACT], "offset": 0, "totalCount": 1}))
        self.source.on(r"/eli/changes/acts\?", reply(empty))

    def test_the_act_is_stored_with_unknown_status_and_only_the_valid_text(self) -> None:
        result = self.run_adapter(EliLegalActs())
        run = last_run(self, "sejm-eli-legal-acts")
        self.assertIn(result.status, ("OK", "PARTIAL"), run)
        row = self.store.db.execute("SELECT payload_json FROM records WHERE canonical_id='eli:DU/2026/1201'").fetchone()
        self.assertIsNotNone(row)
        self.assertIn('"in_force":"UNKNOWN"', row[0].replace(" ", ""))
        self.assertIn("D20261201L.pdf", row[0])
        self.assertNotIn('"D20261201.pdf"', row[0])


class JsonStatDeclarationIsChecked(unittest.TestCase):
    @staticmethod
    def cube(**changes) -> dict:
        data = {"id": ["unit", "time"], "size": [1, 2],
                "dimension": {"unit": {"category": {"index": {"I25": 0}}},
                              "time": {"category": {"index": {"2026-01": 0, "2026-02": 1}}}},
                "value": {"0": 1.0, "1": 2.0}, "status": {"1": "p"}}
        data.update(changes)
        return data

    def test_a_valid_cube_flattens_as_before(self) -> None:
        self.assertEqual(jsonstat_values(self.cube()), [({"unit": "I25", "time": "2026-01"}, 1.0, None),
                                                         ({"unit": "I25", "time": "2026-02"}, 2.0, "p")])
        self.assertEqual(jsonstat_values(self.cube(value=[1.0, None]))[1], ({"unit": "I25", "time": "2026-02"}, None, "p"))

    def test_a_value_index_past_the_cube_never_lands_on_another_period(self) -> None:
        with self.assertRaises(SchemaError) as caught:
            jsonstat_values(self.cube(value={"0": 1.0, "1": 2.0, "2": 99.0}))
        self.assertEqual(caught.exception.code, "JSONSTAT_SHAPE")

    def test_every_malformed_declaration_is_a_format_error(self) -> None:
        cases = {
            "key not a number": {"value": {"x": 1.0}},
            "negative key": {"value": {"-1": 1.0}},
            "size zero": {"size": [1, 0]},
            "index gap": {"dimension": {"unit": {"category": {"index": {"I25": 0}}},
                                        "time": {"category": {"index": {"2026-01": 0, "2026-02": 5}}}}},
            "index not numbers": {"dimension": {"unit": {"category": {"index": {"I25": "0"}}},
                                                "time": {"category": {"index": {"2026-01": 0, "2026-02": 1}}}}},
            "dimension a list": {"dimension": []},
            "dimension entry a list": {"dimension": {"unit": [], "time": {}}},
            "id not text": {"id": [["unit"], "time"]},
            "size not int": {"size": [1, "2"]},
            "value a string": {"value": "12"},
        }
        for name, change in cases.items():
            with self.subTest(name):
                with self.assertRaises(SchemaError) as caught:
                    jsonstat_values(self.cube(**change))
                self.assertEqual(caught.exception.code, "JSONSTAT_SHAPE")


if __name__ == "__main__":
    unittest.main()
