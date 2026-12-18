"""Review 2026-12-18: an RSS feed declaring a DTD is refused in any encoding and position.

Same fix as global-intelligence#34 (gi_sources is shared code). rss_items() searched for "<!DOCTYPE" only in the
first 2000 bytes and only as ASCII bytes, so a UTF-16 feed or a DOCTYPE after a long comment passed and
ElementTree expanded its internal entities. rss_items() serves the Fed press feed and the Australian and
Japanese prime-minister feeds in the production cycle.
"""
from __future__ import annotations

import unittest

from gi_sources.adapter import SchemaError
from gi_sources.adapters.press import rss_items


class RssDtd(unittest.TestCase):
    def test_dtd_is_refused_in_any_encoding_and_position(self) -> None:
        doc = ('<?xml version="1.0" encoding="UTF-16"?><!DOCTYPE rss [<!ENTITY a "AAAAAAAA"><!ENTITY b "&a;&a;&a;&a;">]>'
               '<rss version="2.0"><channel><item><title>&b;</title></item></channel></rss>')
        late = ('<?xml version="1.0"?><!--' + "x" * 3000 + '--><!DOCTYPE rss SYSTEM "rss.dtd">'
                '<rss version="2.0"><channel/></rss>').encode("utf-8")
        for body in (doc.encode("utf-16"), doc.encode("utf-16-be"), late,
                     b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "b">]><rss><channel/></rss>'):
            with self.subTest(prefix=body[:4]):
                with self.assertRaises(SchemaError) as raised:
                    rss_items(body, "t")
                self.assertEqual(raised.exception.code, "XML_DTD_REFUSED")

    def test_plain_feeds_still_parse(self) -> None:
        plain = '<?xml version="1.0" encoding="UTF-16"?><rss version="2.0"><channel><item><title>T</title></item></channel></rss>'
        self.assertEqual(rss_items(plain.encode("utf-16"), "t")[0]["title"], "T")
        utf8 = ('\ufeff<?xml version="1.0" encoding="utf-8" ?><rss version="2.0"><channel><title>FRB</title>'
                '<item><title>Release</title><link>https://www.federalreserve.gov/x.htm</link></item></channel></rss>').encode("utf-8")
        self.assertEqual(rss_items(utf8, "t")[0]["link"], "https://www.federalreserve.gov/x.htm")
        with self.assertRaises(SchemaError) as raised:
            rss_items(b"<rss><channel>", "t")
        self.assertEqual(raised.exception.code, "XML_PARSE")


if __name__ == "__main__":
    unittest.main()
