"""Reject inconsistent WDI pages before writing their rows. No network."""
import unittest

import test_claude_r42_strony_wdi_20261221 as wdi
from gi_sources.adapter import SchemaError
from gi_sources.adapters.worldbank import page_gap
from gi_sources.adapters.worldbank_sector_indicators import WorldBankRenewableEnergy


class PageIdentity(unittest.TestCase):
    def test_inconsistent_metadata(self):
        for field in ("page", "pages", "total"):
            for bad in (None, True, 1.0, -1, 0, "a", "١", "0" * 5000):
                with self.subTest(field=field, bad=str(bad)[:12]), self.assertRaises(SchemaError):
                    page_gap(dict({"page": 1, "pages": 1, "total": 1}, **{field: bad}), [{}])
            with self.subTest(missing=field), self.assertRaises(SchemaError):
                page_gap({k: 1 for k in ("page", "pages", "total") if k != field}, [{}])

    def test_wrong_page_or_more_rows_than_total(self):
        for meta, rows in [((2, 2, 2), [{}]), ((2, 1, 1), [{}]), ((1, 1, 1), [{}, {}]),
                           ((1, 1, 0), {}), ((1, 1, 1), None)]:
            with self.subTest(meta=meta), self.assertRaises(SchemaError):
                page_gap(dict(zip(("page", "pages", "total"), meta)), rows)

    def test_supported_pages(self):
        self.assertIsNone(page_gap({"page": "1", "pages": "1", "total": "1"}, [{}]))
        self.assertIsNone(page_gap({"page": 1, "pages": 1, "total": 0}, []))
        for pages in (1, 2):
            self.assertEqual(page_gap({"page": 1, "pages": pages, "total": 2}, [{}]),
                             {"pages": pages, "total": 2, "rows": 1})


class RejectBeforeWrite(wdi.review.StoreCase):
    def test_bad_indicator_page_keeps_previous_revision_and_recovers(self):
        adapter = WorldBankRenewableEnergy()
        code = next(iter(adapter.INDICATORS))
        self.source.on(r"/v2/country\?", wdi.reply(wdi.ECONOMIES))
        def payload(number, value):
            return wdi.reply([{"page": number, "pages": 1, "total": 1}, [wdi.row(code, value=value)]])
        self.source.on("/indicator/", payload(1, 10), payload(2, 90), payload(1, 30))
        for status, value in (("OK", 10), ("FAILED_SOURCE_FORMAT", 10), ("OK", 30)):
            self.assertEqual(self.run_adapter(adapter).status, status)
            self.assertEqual(self.count("SELECT value FROM observations WHERE is_current=1"), value)
            self.clock.advance(8 * 86400)
        self.assertEqual(self.count("SELECT COUNT(*) FROM observations"), 2)

    def test_bad_country_page_stops_before_indicator(self):
        self.source.on(r"/v2/country\?", wdi.reply([dict(wdi.ECONOMIES[0], total=True), wdi.ECONOMIES[1]]))
        result = self.run_adapter(WorldBankRenewableEnergy())
        self.assertEqual(result.status, "FAILED_SOURCE_FORMAT")
        self.assertFalse(self.source.urls("/indicator/"))
        self.assertEqual(self.count("SELECT COUNT(*) FROM observations"), 0)
