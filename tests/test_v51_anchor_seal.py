"""GI-I07. Źródło kotwicy może być widoczne tylko w atrybucji."""
import json
from test_v51_package_case_scope import Fixture, catalog_view, rights


class AnchorOnly(Fixture):
    def link(self, a, relation, b):
        if relation != "PUBLISHED_AS":
            super().link(a, relation, b)

    def test_repin_cannot_keep_previous_anchor(self):
        first = self.deliver("PRODUCTION")
        self.assertIn(self.anchor, self.case(first)["case_id"])
        self.assertEqual([r["source_id"] for r in self.case(first)["related_earlier"]], ["src-a"])
        self.assertEqual([s["source_id"] for s in first["sources"]], ["src-a", "src-b"])
        second = self.deliver("LAB", generation=8)
        self.assertEqual(second["cases"], [])
        view = rights.from_catalog(*catalog_view(**{"src-a": "PRODUCTION", "src-b": "LAB"}))
        rights.seal(view, json.dumps(second).encode())
        stale = {**second, "cases": first["cases"], "sources": first["sources"]}
        with self.assertRaises(ValueError):
            rights.seal(view, json.dumps(stale).encode())
