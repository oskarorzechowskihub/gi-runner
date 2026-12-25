"""R7: kontrakt stron, odczyt zmian i okno eksportu bez progów czasu."""
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from gi_sources.api import Api, PREFIX
from gi_sources.newsroom import classify
from gi_sources.portal_export import build_export
from gi_sources.store import Record, SourceStore

NOW = datetime(2026, 12, 20, 21, tzinfo=timezone.utc)
STAMP = "2026-12-20T20:00:00Z"
LIST = "/poland/sejm/interpellations"


class Pages(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "fixture.db"
        self.s = SourceStore(path, data_nature="TEST_FIXTURE")
        self.addCleanup(self.s.close)
        self.api = Api(path, {}, now=lambda: NOW)

    def put(self, key, title="ŁÓDŹ Straße %_", status="ANSWERED"):
        self.s.put_record(Record(key, "sejm_interpellation", "test", key, {"private": "SECRET"},
                                 "a" * 64, title=title, status=status, document_url="https://example.invalid/" + key),
                          run_id="r", now=STAMP, parser_version="1", rights_ref="test")

    def data(self, route, **params):
        code, body = self.api.get(PREFIX + route, params)
        self.assertEqual(code, 200)
        self.assertNotIn("SECRET", json.dumps(body))
        return body["data"]

    def test_tied_pages(self):
        for key in ("d", "c", "b", "a"):
            self.put(key)
        self.put("z", status="PROLONGED")
        for q in ({}, {"q": "łódź"}):
            def page(offset):
                data = self.data(LIST, limit="2", offset=str(offset), status="ANSWERED", **q)
                self.assertEqual(data["total"], 4)
                return [x["canonical_id"] for x in data["interpellations"]]
            self.assertEqual(page(0) + page(2), list("abcd"))
            self.assertEqual(page(4), [])
            self.assertEqual(page(1), ["b", "c"])

    def test_literal_search(self):
        for key in ("d", "c", "b", "a"):
            self.put(key)
        self.put("e", "no wildcard")
        self.put("f", None)
        for query in ("łódź", "STRASSE", "%_"):
            def page(offset):
                data = self.data("/search", q=query, limit="2", offset=str(offset))
                self.assertEqual(data["next_offset"], 2 if offset == 0 else None)
                return [r["canonical_id"] for r in data["results"]]
            self.assertEqual(page(0) + page(2), list("abcd"))
            self.assertEqual(page(4), [])
        self.assertEqual(self.data("/search", q="zz")["results"], [])

    def change(self, key, stamp=STAMP, kind="record"):
        self.s.add_change(now=stamp, run_id="r", source_id="test", kind="NEW", entity_kind=kind,
                          entity_id=key, record_type=None, title=key, detail={})

    def test_change_batch(self):
        self.assertEqual(self.data("/changes")["changes"], [])
        for key in "abcd":
            self.put(key)
        self.put("a", "revision")
        self.change("absent")
        self.change("a", kind="series")
        self.change("missing", kind="series")
        self.s.db.execute("""INSERT INTO series VALUES ('a','test','k','NAME',NULL,'USD','M','PL',
                           'NA','level','NA','url','test','{}','1',?,?)""", (STAMP, STAMP))
        sql = []
        self.s.db.set_trace_callback(sql.append)
        rows = self.api.changes(self.s, {})[0]["changes"]
        self.assertLessEqual(len(sql), 3)
        self.assertEqual([r["change_id"] for r in rows], list(range(8, 0, -1)))
        self.assertEqual([(r["title"], r["document_url"]) for r in rows[:3]],
                         [("missing", None), ("NAME", "url"), ("absent", None)])
        self.assertEqual(rows[3]["document_url"], rows[-1]["document_url"])
        self.assertEqual(rows, sum((self.data("/changes", offset=str(i), limit="3")["changes"]
                                    for i in (0, 3, 6)), []))
        self.assertEqual(self.data("/search", q="revision")["results"][0]["canonical_id"], "a")
        self.assertEqual(self.data(LIST, q="revision")["interpellations"][0]["revision"], 2)

    def test_window(self):
        def window():
            return classify(self.s, {}, since=STAMP, until="2026-12-20T20:30:00Z", now=NOW)
        self.change("boundary")
        self.assertFalse(any(window().values()))
        self.change("b", "2026-12-20T20:42:00Z")
        self.change("a", "2026-12-20T20:41:00Z")
        self.change("b", "2026-12-20T20:43:00Z")
        sql = []
        self.s.db.set_trace_callback(sql.append)
        self.assertEqual([r["entity_id"] for r in window()["AFTER_CUTOFF"]], ["b", "a"])
        plan = list(self.s.db.execute("EXPLAIN QUERY PLAN " + sql[0]))
        self.assertTrue(any("changes_time" in r[-1] for r in plan), plan)
        with self.assertRaisesRegex(ValueError, "PUBLIC_RIGHTS_MISSING"):
            build_export(self.s, {}, now=NOW, permitted=set())

    def test_invalid(self):
        for route, params in [(LIST, dict(status="bad")), (LIST, dict(offset="100001")),
                              ("/changes", dict(since="2026-02-29")), ("/changes", dict(source="bad")),
                              ("/search", dict(q="x")), ("/search", dict(q="test", limit="201")),
                              ("/editorial/newsroom", dict(date="2026-02-29"))]:
            self.assertEqual(self.api.get(PREFIX + route, params)[0], 400, (route, params))
