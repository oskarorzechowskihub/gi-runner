"""The rest of the class of #63, found by mutating every JSON answer of the adapter tests one field at a time.

One entry that is not an object, a link that urlsplit refuses (an unclosed "[" host), a field of another type or a
geometry that is not an object raised past the adapters' checks, so ONE bad entry ended the whole source as
FAILED_INTERNAL (Federal Register, the RSS feeds, EMSC); a dictionary entry or a declaration of another type did the same
where a rejection or the source's format error was due (GUS DBW, Eurostat). The JSON-stat check of #63 built list(range(size)) before
comparing the count with the answer, so a declared size of 10**20 raised OverflowError (and a large one allocated a list
of that length); a cell status that is not text reached SQLite. Each test failed on fee712a and passes with the fix.
"""
from __future__ import annotations

import time
import unittest

import test_claude_review_sources_20261218 as review
from gi_sources.adapter import link_parts
from gi_sources.adapters.europe import EurostatEuCore, jsonstat_values
from gi_sources.adapters.governments import FederalRegisterDocuments
from gi_sources.adapters.gus_dbw import GusDbwIndicators
from gi_sources.adapters.hazards import EmscFeltEarthquakes
from gi_sources.adapters.press import FedPressReleases
from gi_sources.adapter import SchemaError
from gi_sources.transport import WireResponse

reply = review.reply


def last_run(case: review.StoreCase, source_id: str) -> dict:
    return dict(case.store.runs(source_id, 1)[0])


class FederalRegisterBadEntry(review.StoreCase):
    def test_bad_entries_are_rejected_alone(self) -> None:
        good = {"document_number": "2026-00001", "type": "Notice", "title": "Doc", "publication_date": "2026-11-24",
                "html_url": "https://www.federalregister.gov/documents/x/2026-00001/x", "agencies": [], "abstract": ""}
        rows = [None, "x", dict(good, document_number="2026-00002", html_url="https://[www.federalregister.gov/documents/x"),
                dict(good, document_number="2026-00003", html_url=7), dict(good, document_number="2026-00004", type=["Notice"]),
                good]
        self.source.on(r"federalregister\.gov/api/v1/documents", reply({"count": len(rows), "results": rows, "next_page_url": None}))
        result = self.run_adapter(FederalRegisterDocuments())
        run = last_run(self, "us-federal-register")
        self.assertEqual(result.status, "OK", run)
        self.assertEqual(run["rejected"], 5)
        self.assertEqual(self.count("SELECT COUNT(*) FROM records WHERE source_id='us-federal-register'"), 1)


class RssLinkUrlsplitRefuses(review.StoreCase):
    def test_the_item_is_rejected_and_the_feed_is_read(self) -> None:
        def item(link: str, title: str) -> str:
            return ("<item><title>%s</title><link>%s</link><pubDate>Tue, 24 Nov 2026 18:00:00 GMT</pubDate>"
                    "<category>Monetary Policy</category></item>" % (title, link))
        body = ("<?xml version='1.0' encoding='utf-8'?><rss version='2.0'><channel><title>Fed</title>"
                + item("https://[www.federalreserve.gov/newsevents/pressreleases/a.htm", "Broken")
                + item("https://www.federalreserve.gov/newsevents/pressreleases/monetary20261124a.htm", "Statement")
                + "</channel></rss>").encode("utf-8")
        self.source.on(r"federalreserve\.gov/feeds/press_all\.xml", WireResponse(200, {"content-type": "application/rss+xml"}, body))
        result = self.run_adapter(FedPressReleases())
        run = last_run(self, "fed-press-releases")
        self.assertEqual(result.status, "OK", run)
        self.assertEqual(run["rejected"], 1)
        self.assertIn("LINK", run["notes_json"])

    def test_link_parts_never_raises(self) -> None:
        for value in (None, 7, ["https://x"], "https://[x/a", "https://a.b:x/", ""):
            with self.subTest(value=value):
                self.assertEqual(link_parts(value).hostname if value != "https://a.b:x/" else None, None)
        self.assertEqual(link_parts("https://www.federalreserve.gov/newsevents/a.htm").hostname, "www.federalreserve.gov")


class EmscGeometryOfAnotherType(review.StoreCase):
    def test_the_feature_is_rejected_alone(self) -> None:
        def feature(evid: str, geometry) -> dict:
            return {"type": "Feature", "geometry": geometry,
                    "properties": {"evid": evid, "mag": 3.1, "time": "2026-11-25T07:00:00Z", "name": "POLAND"}}
        features = [feature("1", "x"), feature("2", {"type": "Point", "coordinates": {"a": 1, "b": 2}}),
                    feature("3", {"type": "Point", "coordinates": [19.9, 50.1, 10]})]
        self.source.on(r"emsc-csem\.org", reply({"type": "FeatureCollection", "features": features}))
        result = self.run_adapter(EmscFeltEarthquakes())
        run = last_run(self, "emsc-felt-earthquakes")
        self.assertEqual(result.status, "OK", run)
        self.assertEqual(run["rejected"], 2)


class GusDictionaryEntryNotAnObject(review.DbwCase):
    def test_the_indicator_is_rejected_not_the_run(self) -> None:
        self.source.on(review.PRESENTATION, reply({"data": [None]}))
        result = self.run_adapter(GusDbwIndicators())
        run = last_run(self, "gus-dbw-indicators")
        self.assertFalse(result.status.startswith("FAILED"), run)
        self.assertEqual(run["rejected"], 2)
        self.assertIn("PRESENTATION_UNKNOWN", run["notes_json"])


class EurostatDeclarationOfAnotherType(review.StoreCase):
    def test_a_dimension_that_is_not_an_object_is_a_format_error(self) -> None:
        for dimension in ("x", {"geo": "x"}, {"geo": {"category": "x"}}):
            with self.subTest(dimension=dimension):
                self.source.on(r"ec\.europa\.eu/eurostat/api", reply({"class": "dataset", "id": ["geo"], "size": [1],
                                                                       "dimension": dimension, "value": {}}))
                result = self.run_adapter(EurostatEuCore())
                run = last_run(self, "eurostat-eu-core")
                self.assertEqual(result.status, "FAILED_SOURCE_FORMAT", run)
                self.clock.advance(7 * 86400)


class JsonStatChecksBoundedByTheAnswer(unittest.TestCase):
    CUBE = {"id": ["unit", "time"], "size": [1, 2],
            "dimension": {"unit": {"category": {"index": {"I25": 0}}},
                          "time": {"category": {"index": {"2026-01": 0, "2026-02": 1}}}},
            "value": {"0": 1.0, "1": 2.0}}

    def test_a_huge_declared_size_is_refused_without_building_it(self) -> None:
        for size in (10 ** 20, 10 ** 9):
            with self.subTest(size=size):
                started = time.monotonic()
                with self.assertRaises(SchemaError) as caught:
                    jsonstat_values(dict(self.CUBE, size=[1, size]))
                self.assertEqual(caught.exception.code, "JSONSTAT_SHAPE")
                self.assertLess(time.monotonic() - started, 1.0)

    def test_a_cell_status_that_is_not_text_is_a_format_error(self) -> None:
        for status in (["p"], {"x": 1}, 7):
            with self.subTest(status=status):
                with self.assertRaises(SchemaError) as caught:
                    jsonstat_values(dict(self.CUBE, status={"1": status}))
                self.assertEqual(caught.exception.code, "JSONSTAT_SHAPE")
        self.assertEqual(jsonstat_values(dict(self.CUBE, status={"1": "p"}))[1][2], "p")


if __name__ == "__main__":
    unittest.main()
