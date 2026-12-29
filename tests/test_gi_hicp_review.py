"""Private review of a single monthly HICP release. All data are synthetic."""
from copy import deepcopy
import unittest

from gi_sources.adapters.europe import EU27
from gi_sources.hicp_review import review


def sample(geo="PL"):
    return {
        "geo": geo, "series_id": "eurostat-eu:hicp:" + geo, "source_id": "eurostat-eu-core",
        "measure": "YOY_CHANGE_PCT", "unit": "% r/r", "frequency": "M", "status_flag": None,
        "previous_period": "2025-12", "period": "2026-01", "previous_value": "3.1", "value": "3.2",
        "validation_status": "VALID", "headline": geo == "PL",
        "verification": {"status": "VERIFIED_OFFICIAL_SOURCE", "missing": [],
                         "checks": dict.fromkeys(("rights_public", "official_link", "source_fresh",
                                                  "validation_valid", "evidence_sha256", "before_cutoff"), True)},
        "evidence": {"receipt": True, "response_sha256": "f" * 64}}


def feed(*rows):
    return {"contract": "gi-newsroom-feed/1", "statistics": {"releases": list(rows)}}


class MonthlyReview(unittest.TestCase):
    def test_all_members_including_non_headline_releases(self):
        plan = feed(*(sample(code) for code in EU27.values()), sample("EU"), sample("EA20"), sample("US"))
        original = deepcopy(plan)
        result = review(plan, "2026-01")
        self.assertEqual(plan, original)
        self.assertIs(result["publish"], False)
        self.assertEqual(result["previous_period"], "2025-12")
        self.assertEqual(result["groups"]["up"], sorted(EU27.values()))
        self.assertEqual(len(result["countries"]), 27)
        self.assertFalse(result["omitted"])
        self.assertEqual(result["countries"]["GR"]["delta_pp"], "0.1")

    def test_zero_flat_negative_and_absence(self):
        rows = [dict(sample("DE"), value="0"), dict(sample("PL"), value="3.10"), dict(sample("CY"), value="-0.1")]
        out = review(feed(*rows), "2026-01")
        self.assertEqual(out["groups"], {"up": [], "flat": ["PL"], "down": ["CY", "DE"]})
        self.assertEqual(out["omitted"]["FR"], "absent")
        self.assertEqual(len(out["omitted"]), 24)

    def test_duplicates_are_not_ranked(self):
        rows = [sample(), dict(sample(), value="4"), sample("CZ")]
        for batch in (rows, list(reversed(rows))):
            out = review(feed(*batch), "2026-01")
            self.assertEqual(out["omitted"]["PL"], "duplicate")
            self.assertEqual(list(out["countries"]), ["CZ"])

    def test_wrong_measure_source_month_or_missing_proof(self):
        for field, value in (("unit", "%"), ("frequency", "A"), ("period", "2025-01"),
                             ("previous_period", "2025-11"), ("source_id", "other"),
                             ("series_id", "eurostat-eu:hicp:BE"), ("measure", "LEVEL"),
                             ("value", None), ("value", True), ("previous_value", "NaN"),
                             ("value", "inf"), ("value", "1.1.1"), ("validation_status", "INVALID"),
                             ("status_flag", "p"), ("verification", None), ("evidence", {"receipt": True})):
            with self.subTest(field=field, value=value):
                out = review(feed({**sample(), field: value}, sample("LU")), "2026-01")
                self.assertEqual(list(out["countries"]), ["LU"])
                self.assertIn("PL", out["omitted"])

    def test_each_gate_required(self):
        for key in sample()["verification"]["checks"]:
            for value in (False, None, 1):
                row = sample()
                row["verification"]["checks"][key] = value
                with self.subTest(key=key, value=value):
                    self.assertEqual(review(feed(row), "2026-01")["omitted"]["PL"], "checks")

    def test_invalid_input(self):
        for period in ("0001-01", "2026-00", "2026-13", "26-1", None, 10):
            with self.subTest(period=period), self.assertRaises(ValueError):
                review(feed(), period)
        for plan in (None, {}, {"contract": "gi-newsroom-feed/1"}, feed(4)):
            with self.subTest(plan=plan), self.assertRaises(ValueError):
                review(plan, "2026-11")


if __name__ == "__main__":
    unittest.main()
