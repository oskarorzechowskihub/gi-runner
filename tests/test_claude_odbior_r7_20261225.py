"""Odbiór Astra R7: szybsze zapytania mają dawać te same odpowiedzi co dotąd. Testy przechodzą także na kodzie sprzed R7."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import tests.test_astra_r7_pages as r7  # noqa: E402
from gi_sources.newsroom import classify  # noqa: E402
from gi_sources.store import Record  # noqa: E402

NOW, STAMP = r7.NOW, r7.STAMP


class SameAnswers(unittest.TestCase):
    setUp, data, change = r7.Pages.setUp, r7.Pages.data, r7.Pages.change

    def put(self, key: str, *, updated: str | None = None, at: str = STAMP) -> None:
        self.s.put_record(Record(key, "sejm_interpellation", "test", key, {"private": "SECRET"}, "a" * 64, title="Plan " + key,
                                 source_updated_at=updated, document_url="https://example.invalid/" + key),
                          run_id="r", now=at, parser_version="1", rights_ref="test")

    def test_search_lists_the_newest_first_whatever_the_identifier(self) -> None:
        for key, day in (("a", "18"), ("b", "20"), ("c", "19")):
            self.put(key, updated="2026-12-%sT10:00:00Z" % day)
        self.assertEqual([row["canonical_id"] for row in self.data("/search", q="plan")["results"]], ["b", "c", "a"])

    def test_every_change_keeps_the_address_of_its_own_record(self) -> None:
        for key in "abc":
            self.put(key)
        rows = self.data("/changes")["changes"]
        self.assertEqual([(row["entity_id"], row["document_url"]) for row in rows],
                         [(key, "https://example.invalid/" + key) for key in "cba"])

    def test_a_damaged_record_or_series_is_still_not_passed_over(self) -> None:
        self.put("a")
        self.s.db.execute("INSERT INTO series VALUES ('s','test','k','NAME',NULL,'USD','M','PL','NA','level','NA','url','test','{}','1',?,?)",
                          (STAMP, STAMP))
        self.change("s", kind="series")
        self.assertEqual(len(self.data("/changes")["changes"]), 2)
        for table, column, key in (("records", "payload_json", "canonical_id='a'"), ("series", "metadata_json", "series_id='s'")):
            with self.subTest(table):
                self.s.db.execute("UPDATE %s SET %s='{' WHERE %s" % (table, column, key))
                with self.assertRaises(ValueError):
                    self.api.changes(self.s, {})
                self.s.db.execute("UPDATE %s SET %s='{}' WHERE %s" % (table, column, key))

    def test_the_edition_window_is_open_at_its_start_and_keeps_the_order_of_detection(self) -> None:
        self.put("na-granicy")
        for key, at in (("z", "20:20:00"), ("m", "20:10:00"), ("a", "20:15:00")):     # change_id does not follow the time
            self.put(key, at="2026-12-20T%sZ" % at)
        groups = classify(self.s, {}, since=STAMP, until="2026-12-20T20:30:00Z", now=NOW)
        listed = [row["canonical_id"] for rows in groups.values() for row in rows]
        self.assertEqual(listed, ["z", "m", "a"])


if __name__ == "__main__":
    unittest.main()
