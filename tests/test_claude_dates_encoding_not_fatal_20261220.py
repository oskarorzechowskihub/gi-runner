"""One record dated at either end of the calendar, or a feed or CSV the parser cannot read, ended a whole source as
FAILED_INTERNAL (the class of #63/#64, found by probing every place that turns a source's time into UTC).

A time that states its zone is converted by subtracting the offset; 9999-12-31T23:59:59-01:00 and 0001-01-01T00:00+01:00
lie past the last or before the first UTC day, so the subtraction raised OverflowError — in the Fed/EC RSS date, the
Japan PM feed, GOV.UK, the EMSC time and the Warsaw wall time of Sejm/ELI — where the item should be rejected alone.
An XML declaration naming an unknown or multi-byte encoding (LookupError/ValueError from expat) and an ECB CSV that is
not UTF-8 or that the csv reader refuses ended the source as an internal error; they are the provider's malformed answer
(XML_PARSE, MALFORMED_RESPONSE as for the KPRM register). Each test failed on 3b5f4f7 and passes with the fix.
"""
from __future__ import annotations

import unittest

import test_claude_review_sources_20261218 as review
from gi_sources.adapter import SchemaError, warsaw_local_to_utc
from gi_sources.adapters import governments, hazards, press
from gi_sources.adapters.europe import EcbKeyInterestRates
from gi_sources.adapters.governments import GovUkPressReleases, JapanPmNews
from gi_sources.adapters.press import FedPressReleases
from gi_sources.transport import WireResponse

reply = review.reply
LATE, EARLY = "9999-12-31T23:59:59-01:00", "0001-01-01T00:00:00+01:00"


def last_run(case: review.StoreCase, source_id: str) -> dict:
    return dict(case.store.runs(source_id, 1)[0])


class EdgeOfCalendarHelpers(unittest.TestCase):
    def test_zoned_times_past_either_end_are_refused_not_raised(self) -> None:
        self.assertIsNone(press.rfc822_utc("Fri, 31 Dec 9999 23:59:59 -0100"))
        self.assertEqual(press.rfc822_utc("Tue, 24 Nov 2026 18:00:00 GMT"), "2026-11-24T18:00:00Z")
        for value in (LATE, EARLY):
            self.assertIsNone(governments._utc_timestamp(value))
            self.assertIsNone(hazards.parse_utc(value))
            with self.assertRaises(SchemaError) as raised:
                hazards.utc_text(value, "emsc[0].time")
            self.assertEqual(raised.exception.code, "FIELD_TYPE")
        self.assertEqual(governments._utc_timestamp("2026-11-24T10:00:00+01:00"), "2026-11-24T09:00:00Z")

    def test_warsaw_wall_time_before_utc_day_one_is_a_format_error(self) -> None:
        with self.assertRaises(SchemaError) as raised:
            warsaw_local_to_utc("0001-01-01T00:00:00", "votings[0].date")
        self.assertEqual(raised.exception.code, "DATETIME_FORMAT")
        self.assertEqual(warsaw_local_to_utc("2026-12-19T10:15:00", "x"), "2026-12-19T09:15:00Z")


def fed_feed(first_date: str, declaration: str = "<?xml version='1.0' encoding='utf-8'?>") -> bytes:
    def item(slug: str, when: str) -> str:
        return ("<item><title>%s</title><link>https://www.federalreserve.gov/newsevents/pressreleases/%s.htm</link>"
                "<pubDate>%s</pubDate><category>Monetary Policy</category></item>" % (slug, slug, when))
    return (declaration + "<rss version='2.0'><channel><title>Fed</title>" + item("a20261124a", first_date)
            + item("b20261124a", "Tue, 24 Nov 2026 18:00:00 GMT") + "</channel></rss>").encode("utf-8")


class FeedItemsAtTheEdge(review.StoreCase):
    def test_fed_item_past_the_last_day_is_rejected_alone(self) -> None:
        self.source.on(r"federalreserve\.gov/feeds/press_all\.xml",
                       WireResponse(200, {"content-type": "application/rss+xml"}, fed_feed("Fri, 31 Dec 9999 23:59:59 -0100")))
        result = self.run_adapter(FedPressReleases())
        run = last_run(self, "fed-press-releases")
        self.assertEqual(result.status, "OK", run)
        self.assertEqual(run["rejected"], 1)

    def test_japan_items_at_either_end_are_rejected_alone(self) -> None:
        def item(page: str, when: str) -> str:
            return ("<item><title>%s</title><link>https://japan.kantei.go.jp/104/actions/202611/%s.html</link>"
                    "<pubDate>%s</pubDate></item>" % (page, page, when))
        body = ("<?xml version='1.0' encoding='utf-8'?><rss version='2.0'><channel><title>JP</title>" + item("24a", LATE)
                + item("24b", EARLY) + item("24c", "2026-11-24T10:00:00+09:00") + "</channel></rss>").encode("utf-8")
        self.source.on(r"japan\.kantei\.go\.jp", WireResponse(200, {"content-type": "application/rss+xml"}, body))
        result = self.run_adapter(JapanPmNews())
        run = last_run(self, "jp-pm-news")
        self.assertEqual(result.status, "OK", run)
        self.assertEqual(run["rejected"], 2)

    def test_govuk_entry_past_the_last_day_is_rejected_alone(self) -> None:
        def row(slug: str, when: str) -> dict:
            return {"link": "/government/news/" + slug, "public_timestamp": when, "title": "Release " + slug,
                    "description": "", "organisations": [], "display_type": "Press release"}
        self.source.on(r"gov\.uk/api/search\.json",
                       reply({"results": [row("late", LATE), row("ok", "2026-11-24T10:00:00+00:00")], "total": 2}))
        result = self.run_adapter(GovUkPressReleases())
        run = last_run(self, "govuk-press-releases")
        self.assertEqual(result.status, "OK", run)
        self.assertEqual((run["rejected"], run["records_new"]), (1, 1))


class FeedEncodingTheParserCannotRead(review.StoreCase):
    def test_unknown_and_multibyte_declarations_are_the_feeds_format_error(self) -> None:
        for encoding in ("x-unknown-charset", "shift_jis"):
            with self.subTest(encoding=encoding):
                body = fed_feed("Tue, 24 Nov 2026 18:00:00 GMT", "<?xml version='1.0' encoding='%s'?>" % encoding)
                self.source.on(r"federalreserve\.gov/feeds/press_all\.xml",
                               WireResponse(200, {"content-type": "application/rss+xml"}, body))
                result = self.run_adapter(FedPressReleases())
                run = last_run(self, "fed-press-releases")
                self.assertEqual((result.status, run["error_code"]), ("FAILED_SOURCE_FORMAT", "XML_PARSE"), run)


ECB_HEAD = "KEY,FREQ,TIME_PERIOD,OBS_VALUE,OBS_STATUS\n"
ECB_ROW = "FM.D.U2.EUR.4F.KR.MRR_FR.LEV,D,2026-11-20,2.15,A\n"


class EcbCsvTheReaderRefuses(review.StoreCase):
    def ecb(self, body: bytes) -> tuple[str, dict]:
        self.source.on(r"data-api\.ecb\.europa\.eu", WireResponse(200, {"content-type": "text/csv"}, body))
        result = self.run_adapter(EcbKeyInterestRates())
        return result.status, last_run(self, "ecb-key-interest-rates")

    def test_bytes_that_are_not_utf8_are_a_malformed_answer(self) -> None:
        status, run = self.ecb((ECB_HEAD + ECB_ROW + "FM.D.U2.EUR.4F.KR.DFR.LEV,D,2026-11-20,2.00,\xe9\n").encode("latin-1"))
        self.assertEqual((status, run["error_code"]), ("FAILED_SOURCE_FORMAT", "MALFORMED_RESPONSE"), run)

    def test_a_field_the_csv_reader_refuses_is_a_malformed_answer(self) -> None:
        status, run = self.ecb((ECB_HEAD + ECB_ROW + '"' + "x" * 700_000 + '",D,2026-11-20,1,A\n').encode("utf-8"))
        self.assertEqual((status, run["error_code"]), ("FAILED_SOURCE_FORMAT", "MALFORMED_RESPONSE"), run)

    def test_a_byte_order_mark_does_not_hide_the_header(self) -> None:
        status, run = self.ecb(("\ufeff" + ECB_HEAD + ECB_ROW).encode("utf-8"))
        self.assertEqual(status, "OK", run)
        self.assertEqual(run["rejected"], 0)


if __name__ == "__main__":
    unittest.main()
