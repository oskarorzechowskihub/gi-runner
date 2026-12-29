"""Offline regression tests. All payloads in this file are synthetic."""
from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from gi_sources import statbel_review as be
from gi_sources.registry import build_adapters
from gi_sources.store import SourceStore

DAY = "2026-03-29"
DAY2 = "2026-03-30"
NOW = datetime.fromisoformat("2026-03-30T12:00:00+00:00")


def sample(label="29mrt26"):
    rows = []
    for group, count in be.GROUPS.items():
        for i in range(count):
            if group == "Benzines" and i < 2:
                product = "Benzine 95 RON " + ("E5" if i == 0 else "E10") + " (€/L)"
            else:
                product = "Próba " + str(len(rows)) + (" (€/T)" if group == "Stookolie" else " (€/L)")
            rows.append({"Dag": label, "Productgroep": group, "Product": product, be.NET: 1.5,
                         be.GROSS: 1.815 if i == 0 else 1.808, be.CHANGE: None})
    return {"facts": rows}


def encode(doc):
    return json.dumps(doc, ensure_ascii=False).encode()


class StatbelReview(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.store = be.open_private(self.directory, True)
        self.addCleanup(self.store.close)

    def send(self, doc=None, seq=1, day=DAY, **kw):
        raw = doc if isinstance(doc, bytes) else encode(sample() if doc is None else doc)
        return be.ingest(self.store, raw, day, seq, simulated=True, now=lambda: NOW, **kw)

    def view(self):
        return be.review(self.store, simulated=True)

    def state(self):
        c = self.store.counts()
        return [c[k] for k in ("records", "record_revisions", "series", "observations", "changes")]

    def test_isolated(self):
        self.assertNotIn(be.SOURCE, build_adapters())
        self.assertEqual(self.store.source_state(be.SOURCE)["enabled"], 0)
        self.assertEqual(be.StatbelReplay.rights.public_projection, "DENY_PENDING_REVIEW")
        with self.assertRaisesRegex(be.SchemaError, "PRIVATE_ONLY"):
            be.ingest(self.store, encode(sample()), DAY, 1)
        self.assertEqual(self.store.counts()["runs"], 0)
        with self.assertRaisesRegex(be.SchemaError, "NO_DATA"):
            self.view()

    def test_non_pilot_database_refused(self):
        with SourceStore(self.directory / "statbel-replay.sqlite") as other:
            with self.assertRaisesRegex(be.SchemaError, "PRIVATE_ONLY"):
                be.open_private(self.directory)
            self.assertEqual(other.counts()["records"], 0)
            self.assertIsNone(other.source_state(be.SOURCE))

    def test_nothing_sent_and_no_automatic_activation(self):
        with patch("socket.getaddrinfo", side_effect=AssertionError("network")):
            self.assertEqual(self.send().status, "OK")
        result = self.view()
        self.assertTrue(result["simulated"])
        self.assertFalse(any(result[k] for k in ("notify", "publish", "public_projection")))
        self.assertEqual(self.store.counts()["fetch_receipts"], 1)
        self.assertEqual(self.store.source_state(be.SOURCE)["enabled"], 0)
        self.assertEqual(self.state(), [1, 1, 4, 4, 5])

    def test_complete_table_and_fuel_selection(self):
        doc = sample()
        rows = doc["facts"]
        rows[2]["Product"] = "Benzine 98 RON E5 (€/L)"
        rows[2][be.GROSS] = 4.2
        rows.reverse()
        self.assertTrue(self.send(doc).ok)
        result = self.view()
        self.assertEqual(result["prices"]["E5"]["gross_50l_eur"], "90.75")
        self.assertEqual(result["e5_minus_e10_gross_50l_eur"], "0.35")
        self.assertIsNone(result["prices"]["E5"]["net_change_eur_l"])

    def test_synthetic_product_names_refused_in_captured_mode(self):
        with be.open_private(self.directory) as captured:
            result = be.ingest(captured, encode(sample()), DAY, 1, now=lambda: NOW)
            self.assertEqual(result.error_code, "CATALOG")
            self.assertEqual(captured.counts()["observations"], 0)

    def test_missing_and_duplicate_anywhere(self):
        for i in [0, 1, 12, 30]:
            for duplicate in [True, False]:
                with self.subTest(i=i, duplicate=duplicate):
                    doc = sample()
                    if duplicate:
                        doc["facts"].append(doc["facts"][i])
                    else:
                        doc["facts"].pop(i)
                    self.assertEqual(self.send(doc).error_code, "DUPLICATE_PRODUCT" if duplicate else "INCOMPLETE")
                    self.assertEqual(self.state(), [0]*5)

    def test_malformed_fields(self):
        for key, value in [(be.GROSS, True), (be.NET, "1.5"), (be.NET, None), (be.GROSS, -2),
                           (be.NET, 0), (be.GROSS, 1), (be.CHANGE, "0"), ("Dag", "29mar26"),
                           ("Productgroep", "Propaan"), ("Product", "Benzine 95 RON E5 (€/T)"),
                           ("other", 2), (be.GROSS, float("nan")), (be.NET, float("inf")),
                           (be.NET, 1.12345), (be.CHANGE, 1e90), ("Product", [])]:
            with self.subTest(key=key, value=value):
                doc = sample()
                doc["facts"][0][key] = value
                self.assertEqual(self.send(doc).status, "FAILED_SOURCE_FORMAT")
                self.assertEqual(self.state(), [0]*5)

    def test_wrong_date_in_unselected_record(self):
        doc = sample()
        doc["facts"][-1]["Dag"] = "28mrt26"
        self.assertEqual(self.send(doc).error_code, "DAY")

    def test_wrong_shape_and_duplicate_json_fields(self):
        for doc in (b'{', b'{"facts":[],"facts":[]}', b'{"facts":[null]}', b'[]', b'{}',
                    encode(sample()).replace(b'"Dag":', b'"Dag":"29mrt26","Dag":', 1)):
            self.assertEqual(self.send(doc).status, "FAILED_SOURCE_FORMAT")
        self.assertEqual(self.state(), [0]*5)

    def test_sequence_and_different_bytes(self):
        self.assertTrue(self.send(seq=3).ok)
        for seq, code in [(2, "LATE"), (None, "SEQUENCE"), (True, "SEQUENCE"), (0, "SEQUENCE")]:
            self.assertEqual(self.send(seq=seq).error_code, code)
        doc = sample()
        doc["facts"][0][be.GROSS] = 1.89
        self.assertEqual(self.send(doc, 3).error_code, "SEQUENCE_CONFLICT")
        self.assertEqual(self.state(), [1, 1, 4, 4, 5])

    def test_same_day_correction_replay_and_reopen(self):
        self.assertTrue(self.send().ok)
        first = self.view()
        self.assertEqual(self.send().status, "OK_NO_CHANGE")
        self.assertEqual(self.send(seq=2).status, "OK_NO_CHANGE")
        doc = sample()
        doc["facts"][0][be.GROSS] = 1.82
        self.assertEqual(self.send(doc, 3).error_code, "CORRECTION_BASE")
        self.assertTrue(self.send(doc, 4, replaces=first["response_sha256"]).ok)
        self.assertEqual(self.send(doc, 4, replaces=first["response_sha256"]).status, "OK_NO_CHANGE")
        self.assertEqual(self.send(seq=1).error_code, "LATE")
        self.assertEqual(self.send(seq=5).error_code, "CORRECTION_BASE")
        self.assertEqual(self.send(seq=6, replaces=first["response_sha256"]).error_code, "CORRECTION_BASE")
        with be.open_private(self.directory, True) as again:
            result = be.review(again, simulated=True)
            self.assertEqual(result["revision"], 2)
            hist = again.observations(be.SOURCE + ":E5:gross_eur_l", include_superseded=True)
            self.assertEqual([r["value_text"] for r in hist], ["1.815", "1.820"])
            self.assertEqual([r["is_current"] for r in hist], [0, 1])
            self.assertEqual(len(again.record_history(be.SOURCE + ":" + DAY)), 2)
        self.assertEqual(self.state()[:4], [1, 2, 4, 5])

    def test_zero_and_empty_are_different(self):
        self.assertTrue(self.send().ok)
        doc = sample()
        doc["facts"][0][be.CHANGE] = 0
        self.assertTrue(self.send(doc, 2, replaces=self.view()["response_sha256"]).ok)
        self.assertEqual(self.view()["prices"]["E5"]["net_change_eur_l"], "0.0000")
        self.assertEqual(self.state()[:4], [1, 2, 4, 4])

    def test_later_day_rejects_late_day_even_with_larger_sequence(self):
        self.assertTrue(self.send().ok)
        self.assertTrue(self.send(sample("30mrt26"), 2, DAY2).ok)
        self.assertEqual(self.send(seq=3).error_code, "LATE")
        self.assertEqual(self.view()["day"], DAY2)
        self.assertEqual(self.state()[:4], [2, 2, 4, 8])

    def test_belgian_midnight_and_dst(self):
        raw = encode(sample("30mrt26"))
        for instant, ok in [("2026-03-29T21:59:59+00:00", False), ("2026-03-29T22:00:00+00:00", True)]:
            now = datetime.fromisoformat(instant)
            result = be.ingest(self.store, raw, DAY2, 1, simulated=True, now=lambda: now)
            self.assertEqual(result.ok, ok)
            if not ok:
                self.assertEqual(result.error_code, "FUTURE")

    def test_historical_rounding_and_leap_day(self):
        doc = sample("29feb24")
        doc["facts"][0][be.GROSS] = 1.8150000000000064
        self.assertTrue(self.send(doc, 1, "2024-02-29").ok)
        self.assertEqual(self.view()["prices"]["E5"]["gross_eur_l"], "1.815")
        with self.assertRaises(ValueError):
            self.send(doc, 2, "2026-02-29")

    def test_rollback_in_middle_of_write(self):
        write = self.store.put_observation
        calls = []
        def fail(row, **kw):
            calls.append(row.series_id)
            if len(calls) == 3:
                raise RuntimeError("interrupted")
            return write(row, **kw)
        with patch.object(self.store, "put_observation", side_effect=fail):
            self.assertEqual(self.send().status, "FAILED_INTERNAL")
        self.assertEqual(len(calls), 3)
        self.assertEqual(self.state(), [0]*5)
        self.assertIsNone(self.store.checkpoint(be.SOURCE, "accepted"))
        self.assertTrue(self.send().ok)
        self.assertTrue(self.store.integrity())

    def test_no_review_without_evidence(self):
        self.assertTrue(self.send().ok)
        with patch.object(self.store, "receipt_bound", return_value=False):
            with self.assertRaisesRegex(be.SchemaError, "RECEIPT"):
                self.view()
        with patch.object(self.store, "observations", return_value=[]):
            with self.assertRaisesRegex(be.SchemaError, "INCONSISTENT_SERIES"):
                self.view()
