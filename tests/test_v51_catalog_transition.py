"""GI-I07. Zmiana produkcyjnego profilu między generacjami tego samego wydania."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import gi_package_quality as quality
from test_v51_package_case_scope import Fixture, rights, catalog_view
from gi_editorial_handoff import build


class Transition(Fixture):
    ANCHOR_SOURCE = "src-a"

    def test_second_generation_keeps_only_permitted_event(self):
        key = "p:src-b:2"
        self.put(self.press(key, source_id="src-b", title="Tekst z drugiego źródła"))
        first = self.deliver("PRODUCTION")
        self.assertIn(key, json.dumps(first))
        self.assertIn("Tekst z drugiego źródła", self.md)

        second = self.deliver("LAB", generation=8)
        self.assertEqual(second["delivery_snapshot"]["gi_generation"], 8)
        self.assertEqual([e["source_id"] for e in second["events"]], ["src-a"])
        self.assertEqual([s["source_id"] for s in second["sources"]], ["src-a"])
        self.assertEqual(second["excluded"]["events_without_rights"], 1)
        self.assertNotIn(key, json.dumps(second))
        self.assertNotIn("Tekst z drugiego źródła", self.md)
        self.assertEqual(second["excluded"]["sources_without_production_profile"], ["src-b"])
        self.assertIn("katalog praw nie ma dla nich profilu produkcyjnego: src-b.", self.md)
        self.assertIn("- bez prawa publicznej projekcji albo profilu w katalogu praw: zdarzenia 1,", self.md)
        self.assertNotIn("sources_without_production_profile", first["excluded"])
        findings = [quality.check(package, self.md)["findings"].get("sources_without_production_profile") for package in (first, second)]
        self.assertEqual(findings, [None, ["src-b"]])
        view = rights.from_catalog(*catalog_view(**{"src-a": "PRODUCTION", "src-b": "LAB"}))
        with self.assertRaises(ValueError):
            rights.seal(view, json.dumps({**first, rights.CATALOG_PIN: view["view_of"]}).encode())

    def test_catalog_without_any_usable_source_stops_the_package(self):
        with self.assertRaisesRegex(ValueError, "pakiet byłby pusty"):
            self.deliver("LAB", first="LAB")

    def test_day_with_records_only_from_a_withdrawn_source_stops_the_package(self):
        self.adapters["src-c"] = self.adapters["src-a"]          # źródło z profilem, które tego dnia nic nie ma
        with self.assertRaisesRegex(ValueError, "pakiet byłby pusty"):
            self.deliver("LAB", first="LAB", others={"src-c": "PRODUCTION"})

    def test_every_record_type_names_the_withdrawn_source(self):
        policy = {sid: {"public": sid != "src-c", "attribution": sid} for sid in ("src-a", "src-b", "src-c")}
        rows = lambda sid: [{"series_id": "s", "source_id": sid}]          # noqa: E731
        case = {"case_id": "gi-case:x", "items": [], "verification": "X", "anchor": "x", "_record_sources": {"x": ["src-b", "src-c"]}}
        for name, put in (("releases", lambda feed, sid: feed["statistics"].update(releases=rows(sid))),
                          ("revisions", lambda feed, sid: feed["statistics"].update(revisions_not_news=rows(sid))),
                          ("dates", lambda feed, sid: feed.update(dates_ahead=[{"source_id": sid}])),
                          ("anchor", lambda feed, sid: feed.update(cases=[case]))):
            for sid in ("src-b", "src-c"):                       # src-c bez prawa publicznego: jego nazwy tu nie ma, tak jak dotąd
                with self.subTest(name=name, source=sid):
                    feed = self.feed()
                    feed["events"], feed["cases"] = [], []
                    put(feed, sid)
                    named = build(feed, policy, {"src-a"})["excluded"].get("sources_without_production_profile")
                    self.assertEqual(named, ["src-b"] if sid == "src-b" or name == "anchor" else None)

    def test_empty_production_set_excludes_all_record_types(self):
        feed = self.feed()
        feed["statistics"]["releases"] = [{"series_id": "s", "source_id": "src-a"}]
        feed["dates_ahead"] = [{"source_id": "src-a"}]
        policy = {sid: {"public": True, "attribution": sid} for sid in self.adapters}
        pkg = build(feed, policy, set())
        self.assertEqual({k: len(pkg[k]) for k in ("events", "cases", "dates_ahead", "sources")},
                         dict(events=0, cases=0, dates_ahead=0, sources=0))
        self.assertEqual(pkg["statistics"]["releases"], [])
        self.assertEqual(pkg["excluded"]["statistics_without_rights"], 1)
        self.assertEqual(pkg["excluded"]["dates_ahead_without_rights"], 1)
