import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from gi_sources.api import Api, PREFIX
from gi_sources.store import SourceStore


class Pages(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "test.db"
        SourceStore(self.path, data_nature="TEST_FIXTURE").close()
        self.api = Api(self.path, {})

    def seed(self, size):
        with SourceStore(self.path) as store:
            store.db.execute("BEGIN")
            store.db.executemany(
                """INSERT INTO records VALUES(?, 'legal_act','test',?,?,NULL,NULL,NULL,?,NULL,NULL,NULL,NULL,
                'OK',1,'hash','{"private":"hidden"}','test','1','fixture','2026','2026','2026')""",
                ((f"id{i:06}", str(i), "Straße ŁÓDŹ 東京", str(i % 2)) for i in reversed(range(size))))
            store.db.commit()

    def page(self, **query):
        status, body = self.api.get(PREFIX + "/search", {"q": "strasse", **query})
        self.assertEqual(status, 200)
        self.assertNotIn("hidden", str(body))
        return body["data"]

    def test_boundary(self):
        self.seed(100201)
        self.assertEqual(self.page(limit="1", offset="0")["next_offset"], 1)
        before = self.page(offset="99800", limit="200")
        self.assertEqual(before["next_offset"], 100000)
        last = self.page(offset="100000", limit="200")
        self.assertEqual(len(last["results"]), 200)
        self.assertFalse({r["canonical_id"] for r in before["results"]} &
                         {r["canonical_id"] for r in last["results"]})
        self.assertEqual(last, self.page(offset="100000", limit="200"))
        invalid = self.api.get(PREFIX + "/search", {"q": "strasse", "offset": "100200"})
        self.assertEqual(invalid[0], 400)
        self.assertIsNone(last["next_offset"])
        self.assertTrue(last["truncated"])
        crossing = self.page(offset="99999", limit="2")
        self.assertIsNone(crossing["next_offset"])
        self.assertTrue(crossing["truncated"])
        with SourceStore(self.path) as store:
            for i in range(2):
                store.db.execute("UPDATE records SET title='other' WHERE canonical_id=?", (f"id{i:06}",))
                tail = self.page(offset="100000", limit="200")
                self.assertEqual(len(tail["results"]), 200-i)
                self.assertIsNone(tail["next_offset"])
                self.assertFalse(tail.get("truncated"))

    def test_validation_and_empty(self):
        self.assertIsNone(self.page()["next_offset"])
        for key, value in (("limit", "0"), ("offset", "-1"), ("limit", "201"), ("offset", "100001"),
                           ("offset", "a"), ("limit", "1.2")):
            self.assertEqual(self.api.get(PREFIX + "/search", {"q": "ab", key: value})[0], 400)

    def test_filtered_events_changes(self):
        for route, query in (("events", {"class": "audit"}), ("changes", {"all": "1"})):
            with self.subTest(route=route), patch.object(SourceStore, route, return_value=[{}, {}]):
                if route == "changes":
                    SourceStore.changes.return_value = [dict(entity_kind="series", entity_id="x"), {}]
                code, body = self.api.get(PREFIX + "/" + route, dict(query, offset="100000", limit="1"))
                self.assertEqual(code, 200)
                self.assertIsNone(body["data"]["next_offset"])
                self.assertTrue(body["data"]["truncated"])

    def test_counted_routes_keep_totals_at_their_own_caps(self):
        criteria = {"list": "acts_published", "since": "2026-12-21T00:00:00Z", "until": "2026-12-22T00:00:00Z"}
        for route, target, cap, extra in (
                ("/editorial/brief/list", "gi_sources.briefing.brief_list", 100000, criteria),
                ("/ecosystem/audit", "gi_sources.audit_export.audit_page", 1000000, {})):
            for offset in (cap-1, cap):
                data = {"next_offset": offset+1, "offset": offset, "total": cap+3}
                with self.subTest(route=route, offset=offset), patch(target, return_value=data):
                    status, body = self.api.get(PREFIX + route, dict(extra, offset=str(offset), limit="1"))
                    self.assertEqual(status, 200)
                    self.assertEqual(body["data"]["total"], cap+3)
                    self.assertEqual(body["data"]["next_offset"], cap if offset < cap else None)
                    self.assertEqual(self.api.get(PREFIX + route, dict(extra, offset=str(cap+1)))[0], 400)
