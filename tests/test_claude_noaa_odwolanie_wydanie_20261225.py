"""V51 R48-01 (wydanie): odwołana prognoza NOAA nie jest nowym wydarzeniem w wydaniu ani w eksporcie dla portalu.

Pozycja nie znika po cichu, tylko ma podany powód. Gdy prognoza stała już przy poprzednim zamknięciu, redaktor następnego
wydania dostaje jej odwołanie jako poprawkę (uzgodnione z sesją portalu); czytelnik nie dostaje niczego nowego.
Wydanie zamknięte przed odwołaniem zostaje takie, jakie było. Dane TEST_FIXTURE, bez sieci.
"""
from __future__ import annotations

import json
import sys
import unittest
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_claude_noaa_correction_cancel_20261219 import FEED, SOURCE, cancel, watch  # noqa: E402
from test_claude_review_sources_20261218 import StoreCase, reply  # noqa: E402

from gi_sources.adapters.noaa_space_weather import NoaaSpaceWeather  # noqa: E402
from gi_sources.newsroom import build_feed, classify  # noqa: E402
from gi_sources.portal_export import build_export  # noqa: E402
from gi_sources.store import utc_text  # noqa: E402

ID = "noaa:swpc:WATA20:1143"
REASON = "prognoza odwołana przez NOAA przed zamknięciem wydania"
ISSUED, CANCEL, OTHER = watch(1143, 3.0, "G3"), cancel(1144, 1.0, 1143), watch(1145, 0.5, "G2")


class CancelledWatchInTheEdition(StoreCase):
    def setUp(self) -> None:
        super().setUp()
        self.adapters = {SOURCE: NoaaSpaceWeather()}
        self.start = utc_text(self.clock.now() - timedelta(hours=6))

    def read(self, *rows: dict) -> str:
        """Jeden odczyt; zwraca chwilę zamknięcia wydania tuż po nim."""
        self.source.on(FEED, reply(list(rows)))
        self.run_adapter(self.adapters[SOURCE])
        self.clock.advance(60)
        until = utc_text(self.clock.now())
        self.clock.advance(1740)
        return until

    def places(self, since: str, until: str, identifier: str = ID) -> list[tuple]:
        found = classify(self.store, self.adapters, since=since, until=until, now=self.clock.now())
        return [(lane, item.get("reason")) for lane, items in found.items() for item in items if item.get("canonical_id") == identifier]

    def exported(self) -> str:
        return json.dumps(build_export(self.store, self.adapters, now=self.clock.now(), permitted={SOURCE}), ensure_ascii=False)

    def test_issued_and_cancelled_in_one_window(self) -> None:
        self.read(ISSUED)
        until = self.read(CANCEL, ISSUED)
        self.assertEqual(self.places(self.start, until), [("BACKFILL", REASON)] * 2)       # the new version and its revision
        self.assertNotIn("burzy geomagnetycznej G3", self.exported())

    def test_first_read_already_cancelled(self) -> None:
        until = self.read(OTHER, CANCEL, ISSUED)
        self.assertEqual(self.places(self.start, until), [("BACKFILL", REASON)])
        self.assertEqual(self.places(self.start, until, "noaa:swpc:WATA20:1145"), [("EVENT", None)])
        text = self.exported()
        self.assertNotIn("burzy geomagnetycznej G3", text)
        self.assertIn("Prognoza burzy geomagnetycznej G2", text)

    def test_cancelled_in_the_next_window(self) -> None:
        first = self.read(ISSUED)
        before = self.places(self.start, first)
        second = self.read(CANCEL, ISSUED)
        self.assertEqual(before, [("EVENT", None)])
        self.assertEqual(self.places(self.start, first), [("EVENT", None)])              # an edition closed earlier stays
        self.assertEqual(self.places(first, second), [("EVENT_UPDATE", None)])           # the editors learn it was withdrawn
        third = self.read(CANCEL, ISSUED)
        self.assertEqual(self.places(second, third), [])

    def test_the_day_after_the_editors_see_it_and_readers_do_not(self) -> None:
        self.read(ISSUED)
        self.assertIn("burzy geomagnetycznej G3", self.exported())
        self.clock.advance(86400)
        self.read(CANCEL, ISSUED)
        feed = build_feed(self.store, self.adapters, edition=self.clock.now().date(), now=self.clock.now())
        self.assertEqual([(event["canonical_id"], event["change_kind"], event["status"]) for event in feed["events"]],
                         [(ID, "REVISED", "WATCH_CANCELLED")])
        self.assertNotIn("burzy geomagnetycznej G3", self.exported())

    def test_a_later_change_of_a_cancelled_forecast_is_not_an_update(self) -> None:
        self.read(ISSUED)
        second = self.read(CANCEL, ISSUED)
        third = self.read(CANCEL, watch(1143, 3.0, "G4"))
        self.assertEqual(self.store.record(ID)["revision"], 3)
        self.assertEqual(self.places(second, third), [("BACKFILL", REASON)])


if __name__ == "__main__":
    unittest.main()
