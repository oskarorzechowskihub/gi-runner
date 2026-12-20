"""A reordered set is not a correction: EC policy areas in a stable order (GI-KOLEJNOSC-ZBIORU).

Found by searching the store for revisions that change only the order of a list (2026-12-20, copy of gen1739). On 1 XII
2026 the EC Press Corner feed gave ip_26_2617 as DIGAG,AI,TECH and then as AI,DIGAG,TECH, and statement_26_2618 in a new
order too. Stored in feed order, each became a REVISED change "payload.policy_areas", which the edition shows as an
update of a release from the day before. Of the 216 releases stored, 34 hold their areas unsorted, so any of them can do
the same again. The order carries nothing: the areas are kept as a sorted set. The parser version moves to ec-press/2, so
re-reading a stored release in the new order is a change in how GI reads it (BACKFILL), not news. A list past the limit of
8 is recorded in lists_cut (GI-PELNE-LISTY). The behaviour tests failed on ecd8de5 and pass with the fix. No network.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from gi_sources.adapters.press import EcPressCorner  # noqa: E402
from gi_sources.store import REREAD_SQL, Record  # noqa: E402
from gi_sources.transport import WireResponse  # noqa: E402
from test_claude_review_sources_20261218 import StoreCase  # noqa: E402

FEED = r"ec\.europa\.eu/commission/presscorner/api/rss"
SLUG = "ip_26_2617"


def feed(areas: str) -> WireResponse:
    body = ("<?xml version='1.0' encoding='UTF-8'?><rss version='2.0'><channel><title>EC</title><item>"
            "<title>Commission proposes digital rules</title>"
            "<link>https://ec.europa.eu/commission/presscorner/detail/en/%s</link>"
            "<category>POLICY_AREA=%s</category><pubDate>Mon, 24 Nov 2026 10:00:00 GMT</pubDate>"
            "<description>Text of the release.</description></item></channel></rss>") % (SLUG, areas)
    return WireResponse(200, {"content-type": "application/rss+xml"}, body.encode("utf-8"))


class PolicyAreasOrder(StoreCase):
    def areas(self) -> list[str]:
        return self.store.record("ec:press:" + SLUG)["payload"]["policy_areas"]

    def revised(self) -> int:
        return self.count("SELECT COUNT(*) FROM changes WHERE kind='REVISED' AND entity_id=?", "ec:press:" + SLUG)

    def test_the_same_areas_in_another_order_are_not_a_revision(self) -> None:
        self.source.on(FEED, feed("DIGAG,AI,TECH"))
        self.run_adapter(EcPressCorner())
        self.clock.advance(900)
        self.source.on(FEED, feed("AI,DIGAG,TECH"))
        self.run_adapter(EcPressCorner())
        self.assertEqual(self.revised(), 0)
        self.assertEqual(self.areas(), ["AI", "DIGAG", "TECH"])

    def test_a_real_change_of_areas_is_still_a_revision(self) -> None:
        self.source.on(FEED, feed("DIGAG,AI,TECH"))
        self.run_adapter(EcPressCorner())
        self.clock.advance(900)
        self.source.on(FEED, feed("AI,TECH"))
        self.run_adapter(EcPressCorner())
        self.assertEqual(self.revised(), 1)
        self.assertEqual(self.areas(), ["AI", "TECH"])

    def test_more_areas_than_the_limit_leave_a_trace(self) -> None:
        self.source.on(FEED, feed(",".join("A%02d" % index for index in range(10, 0, -1))))
        self.run_adapter(EcPressCorner())
        payload = self.store.record("ec:press:" + SLUG)["payload"]
        self.assertEqual(payload["policy_areas"], ["A%02d" % index for index in range(1, 9)])
        self.assertEqual(payload["lists_cut"], {"policy_areas": 10})

    def test_rereading_a_release_in_the_new_order_is_not_news(self) -> None:
        self.assertEqual(EcPressCorner.parser_version, "ec-press/2")
        self.source.on(FEED, feed("DIGAG,AI,TECH"))
        self.run_adapter(EcPressCorner())
        stored = self.store.record("ec:press:" + SLUG)
        old = Record(canonical_id=stored["canonical_id"], record_type=stored["record_type"], source_id=stored["source_id"],
                     source_record_id=SLUG, payload={**stored["payload"], "policy_areas": ["DIGAG", "AI", "TECH"]},
                     response_sha256=stored["response_sha256"], title=stored["title"], document_url=stored["document_url"],
                     api_url=stored["api_url"], published_at=stored["published_at"], occurred_at=stored["occurred_at"],
                     status=stored["status"])
        self.store.put_record(old, run_id="t", now="2026-11-25T08:30:00Z", parser_version="ec-press/1", rights_ref="t")
        self.clock.advance(3600)                                      # stored as ec-press/1 kept it: feed order
        self.run_adapter(EcPressCorner())
        rows = self.store.db.execute("SELECT kind, " + REREAD_SQL + " AS reread FROM changes c WHERE entity_id=? ORDER BY change_id",
                                     ("ec:press:" + SLUG,)).fetchall()
        self.assertEqual((rows[-1][0], rows[-1][1]), ("REVISED", 1))
        self.assertEqual(self.areas(), ["AI", "DIGAG", "TECH"])

if __name__ == "__main__":
    unittest.main()
