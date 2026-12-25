"""Listy projekcji portalu: co zostaje po limicie i ile było przed nim — regresja 22 XII 2026.

portal_projection() brał na kraj 50 pierwszych identyfikatorów alfabetycznie, a do przeglądu 40 pierwszych spraw (przy równej
ważności też alfabetycznie), i nigdzie nie podawał, ile pominął. portal_export wybierał dopiero z tej uciętej listy, więc
korekta zajmowała miejsce nowemu zdarzeniu i znikała. Testy padają na 657c90d poza
`test_equal_items_keep_the_order_of_identifiers`, który pilnuje dotychczasowej kolejności. Tylko źródła i rekordy syntetyczne."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from gi_sources import newsroom, portal_contract_v2
from gi_sources.api import PREFIX, Api
from gi_sources.portal_export import build_export, write_export
from gi_sources.store import Record
from test_claude_r42_dowody_statystyk_20261221 import StatBase
from test_claude_v51_newsroom_20261220 import EDITION, GOOD, NOW

VERIFIED = {"status": "VERIFIED_OFFICIAL_SOURCE"}
# Wszystkie pola najwyższego poziomu umowy gi-portal-current/1. Starszy czytelnik może odrzucić plik z polem, którego nie zna,
# dlatego liczby przed limitem są wewnątrz `window`, a nie obok niego ani w pliku kraju.
INDEX_FIELDS = {"contract", "generated_at", "generation", "edition_date", "plan_status", "window", "notice", "sources", "overview",
                "topics", "legislation", "areas", "countries_available", "companies", "companies_note"}
COUNTRY_FIELDS = {"contract", "generated_at", "generation", "country", "events", "indicators", "regions"}


def event(number: int, when: str, importance: int = 0, **other) -> dict:
    return {"canonical_id": "fr:%03d" % number, "geo": "US", "verification": VERIFIED, "occurred_at": when,
            "importance": importance, **other}


def case(number: int, *items: str, importance: int = 1) -> dict:
    return {"case_id": "gi-case:%03d" % number, "title": "Sprawa", "topic": "prawo-usa", "geo": ["US"], "importance": importance,
            "verification": "VERIFIED", "items": list(items), "draft": {"facts": [], "links": [], "sources": []}}


class OrderBeforeTheLimit(unittest.TestCase):
    def test_a_country_keeps_the_most_important_and_then_the_newest_events(self) -> None:
        # Identyfikatory rosną z czasem, więc alfabetycznie zostawało 50 najstarszych, bez ważnego dokumentu z końca listy.
        events = [event(n, "2026-12-17T%02d:%02d:00Z" % divmod(n, 60)) for n in range(60)]
        events.append(event(900, "2026-12-16", importance=3))
        ids = newsroom.portal_projection([], events, [])["countries"]["US"]
        self.assertEqual(ids, ["fr:900"] + ["fr:%03d" % n for n in range(59, 10, -1)])

    def test_equal_items_keep_the_order_of_identifiers(self) -> None:
        events = [event(n, "2026-12-17") for n in (3, 1, 2)]
        self.assertEqual(newsroom.portal_projection([], events, [])["countries"]["US"], ["fr:001", "fr:002", "fr:003"])

    def test_the_overview_keeps_the_newest_of_equally_important_cases(self) -> None:
        events = [event(n, "2026-12-17T%02d:%02d:00Z" % divmod(n, 60)) for n in range(45)]
        release = {"series_id": "s:1", "geo": "US", "verification": VERIFIED, "detected_at": "2026-12-17T12:00:00Z"}
        cases = [case(n, "fr:%03d" % n) for n in range(45)] + [case(800, "s:1"), case(900, "fr:000", importance=3)]
        cases.append(case(850, "fr:000", "s:1"))                # o czasie sprawy decyduje jej najnowszy element
        shown = [c["case_id"] for c in newsroom.portal_projection(cases, events, [release])["overview"]]
        self.assertEqual(shown, ["gi-case:900", "gi-case:800", "gi-case:850"] + ["gi-case:%03d" % n for n in range(44, 7, -1)])

    def test_an_overview_item_carries_the_date_of_its_event(self) -> None:
        # Chwila, w której GI zobaczyło nową liczbę, nie jest datą danych: okres danych jest w treści, a `when` zostaje puste.
        release = {"series_id": "s:1", "geo": "US", "verification": VERIFIED, "detected_at": "2026-12-17T12:00:00Z"}
        cases = [case(1, "fr:001", "fr:002"), case(2, "s:1"), case(3, "fr:001", "s:1")]
        shown = newsroom.portal_projection(cases, [event(1, "2026-12-15"), event(2, "2026-12-16T08:00:00Z")], [release])["overview"]
        self.assertEqual({c["case_id"]: c["when"] for c in shown},
                         {"gi-case:001": "2026-12-16T08:00:00Z", "gi-case:002": None, "gi-case:003": "2026-12-15"})

    def test_totals_count_every_item_once(self) -> None:
        events = [event(n, "2026-12-17") for n in range(60)]
        releases = [{"series_id": "s:%03d" % n, "geo": "US", "verification": VERIFIED, "detected_at": "2026-12-17T10:00:00Z"} for n in range(51)]
        # Ten sam rekord nowy i poprawiony w oknie to jedna pozycja; bez weryfikacji nie liczy się wcale.
        events += [event(0, "2026-12-17", importance=-1), event(700, "2026-12-17", verification={"status": "NEEDS_CHECK"})]
        cases = [case(n, "fr:%03d" % n) for n in range(41)] + [dict(case(99, "fr:700"), verification="NEEDS_CHECK")]
        result = newsroom.portal_projection(cases, events, releases)
        self.assertEqual((len(result["countries"]["US"]), len(result["overview"])), (100, 40))
        self.assertEqual(result["totals"], {"overview": 41, "countries": {"US": {"events": 60, "releases": 51}}})


class ExportForThePortal(StatBase):
    def notice(self, name: str, geo: str = "US", title: str = "Dokument", minute: int = 0) -> Record:
        return Record("n:src-a:" + name, "press_release", "src-a", name, {"institution": "src-a", "geo": geo}, GOOD, title=title + " " + name,
                      occurred_at="2026-12-17T08:%02d:00Z" % minute, document_url="https://src-a.gov.pl/" + name, status="komunikat")

    def setUp(self) -> None:
        super().setUp()
        for n in range(55):
            self.put(self.notice("%03d" % n, "US-CA" if n % 2 else "US", minute=n))
        for n in range(5):                                      # znane wcześniej, w oknie tylko poprawione; alfabetycznie pierwsze
            self.put(self.notice("000-%d" % n), at="2026-12-10T10:00:00Z")
            self.put(self.notice("000-%d" % n, title="Poprawiony dokument"))
        self.put(self.notice("unia", "EU"))
        self.result = build_export(self.store, self.adapters, now=NOW, edition=EDITION, permitted={"src-a"})

    def test_limits_apply_to_what_the_export_shows(self) -> None:
        shown = [e["id"] for e in self.result["countries"]["US"]["events"]]
        self.assertEqual(shown, ["n:src-a:%03d" % n for n in range(54, 4, -1)])     # najnowsze 50, bez miejsc zajętych przez korekty
        window = self.result["window"]
        self.assertEqual((window["events_total"], window["cases_total"]), ({"EU": 1, "US": 55}, 56))
        self.assertEqual(len(self.result["overview"]), 40)
        self.assertEqual(sum(map(len, self.result["topics"].values())), 56)

    def test_events_link_the_terms_of_their_source(self) -> None:
        source = self.result["sources"]["src-a"]
        self.assertTrue(source["terms_url"])
        self.assertEqual({(e["attribution"], e["terms_url"]) for e in self.result["countries"]["US"]["events"]},
                         {(source["attribution"], source["terms_url"])})
        self.assertRegex(self.result["overview"][0]["when"], "^2026-12-17T08:")

    def test_new_data_are_not_counted_as_events(self) -> None:
        for geo in ("US", "PL"):
            self.series("fixture:rate:" + geo, geo=geo, sha=GOOD)
        releases = newsroom.build_feed(self.store, self.adapters, edition=EDITION, now=NOW)["statistics"]["releases"]
        self.assertEqual([release["verification"]["status"] for release in releases], ["VERIFIED_OFFICIAL_SOURCE"] * 2)
        result = build_export(self.store, self.adapters, now=NOW, edition=EDITION, permitted={"src-a"})
        self.assertEqual(result["window"]["events_total"], {"EU": 1, "US": 55})

    def test_older_readers_get_the_same_shape(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            write_export(self.result, Path(folder), generation=7)
            index = json.loads((Path(folder) / "index.json").read_text(encoding="utf-8"))
            country = json.loads((Path(folder) / "countries" / "US.json").read_text(encoding="utf-8"))
        self.assertEqual((set(index), set(country)), (INDEX_FIELDS, COUNTRY_FIELDS))
        feed = newsroom.build_feed(self.store, self.adapters, edition=EDITION, now=NOW)
        self.assertEqual({k: index["window"][k] for k in feed["window"]}, feed["window"])            # dotychczasowe pola bez zmian
        self.assertEqual(set(index["window"]) - set(feed["window"]), {"cases_total", "events_total"})
        self.assertEqual(portal_contract_v2.upgrade(index)["window"], index["window"])

    def test_the_read_api_gives_the_totals(self) -> None:
        status, body = Api(self.path, self.adapters, now=lambda: NOW).get(PREFIX + "/overview/current", {"date": EDITION.isoformat()})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["data"]["totals"]["overview"], 61)                    # plan redakcji obejmuje też 5 poprawionych
        self.assertEqual(len(body["data"]["overview"]), 40)


if __name__ == "__main__":
    unittest.main()
