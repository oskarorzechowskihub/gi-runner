"""One-page Treasury responses. Synthetic values, test transport, isolated SQLite."""
from test_claude_review_sources_20261218 import StoreCase, reply
from gi_sources.adapters.usa import UsTreasuryDebtToPenny


class TreasuryPagination(StoreCase):
    def send(self, pages, total, amount, **extra):
        adapter = UsTreasuryDebtToPenny()
        row = {"record_date": "2026-11-24", "tot_pub_debt_out_amt": amount}
        meta = {"total-pages": pages, "total-count": total, **extra}
        self.source.on(r"api\.fiscaldata\.treasury\.gov", reply({"data": [row], "meta": meta}))
        result = self.run_adapter(adapter)
        self.clock.advance(13 * 3600)
        return result.status, self.store.runs(adapter.source_id, 1)[0]["error_code"]

    def test_strict_page_and_total(self):
        for pages, total in ((0, 1), (False, 1), (True, 1), (1.0, 1), (1, True), (1, 1.0),
                             ("1", 1), (1, None), (1, 2), (2, 1)):
            with self.subTest(pages=pages, total=total):
                self.assertEqual(self.send(pages, total, "99.99"), ("FAILED_SOURCE_FORMAT", "PAGINATION"))

    def test_bad_metadata_never_replaces_current_amount(self):
        self.assertEqual(self.send(1, 1, "10.10")[0], "OK")
        self.assertEqual(self.send(0, 1, "99.99"), ("FAILED_SOURCE_FORMAT", "PAGINATION"))
        self.assertEqual(self.count("SELECT COUNT(*) FROM observations"), 1)
        self.assertEqual(self.count("SELECT value_text FROM observations WHERE is_current=1"), "10.10")
        self.assertEqual(self.send(1, 1, "10.11", count=1)[0], "OK")
        self.assertEqual(self.count("SELECT COUNT(*) FROM observations"), 2)
        self.assertEqual(self.count("SELECT value_text FROM observations WHERE is_current=1"), "10.11")

    def test_optional_page_count_must_match_raw_rows(self):
        for count in (0, 2, True, 1.0, "1", None):
            with self.subTest(count=count):
                self.assertEqual(self.send(1, 1, "99.99", count=count), ("FAILED_SOURCE_FORMAT", "PAGINATION"))
