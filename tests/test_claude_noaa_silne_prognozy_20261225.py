"""V51: prognozy burz G2 i silniejszych. NOAA daje każdej kategorii własny kod komunikatu: WATA20 (G1), WATA30 (G2), WATA50 (G3),
WATA99 (G4 i więcej); czytnik znał tylko WATA20, więc silniejsza prognoza nie trafiała do GI ani jako wpis, ani jako odrzucony wiersz.

Kod jest w treści komunikatu i to on rozstrzyga; product_id tych komunikatów nie jest opisany przez NOAA, więc nie jest warunkiem.
Numery są osobne dla każdego kodu. Dane TEST_FIXTURE, bez sieci.
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_claude_noaa_correction_cancel_20261219 import FEED, cancel, watch  # noqa: E402
from test_claude_review_sources_20261218 import StoreCase, reply  # noqa: E402

from gi_sources.adapters.noaa_space_weather import NoaaSpaceWeather  # noqa: E402
from gi_sources.newsroom import build_feed  # noqa: E402
from gi_sources.portal_export import build_export  # noqa: E402

SOURCE = NoaaSpaceWeather.source_id


def strong(row: dict, code: str, scale: str, product: str) -> dict:
    """Ten sam komunikat pod innym kodem i z inną kategorią."""
    message = row["message"].replace("WATA20", code)
    for old in ("G1", "G2", "G3"):
        message = message.replace("Category %s Predicted" % old, "Category %s Predicted" % scale)
    return {**row, "product_id": product, "message": message}


def walk(value):
    """Wszystkie teksty z zagnieżdżonej odpowiedzi."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, (dict, list)):
        for item in value.values() if isinstance(value, dict) else value:
            yield from walk(item)


G2 = strong(watch(250, 3.0), "WATA30", "G2", "A30F")
G3 = strong(watch(90, 2.0), "WATA50", "G3", "A50F")
G4 = strong(watch(7, 1.0), "WATA99", "G4 or Greater", "A99F")


class StrongWatches(StoreCase):
    def read(self, *rows: dict):
        self.source.on(FEED, reply(list(rows)))
        result = self.run_adapter(NoaaSpaceWeather())
        self.clock.advance(1800)
        return result

    def state(self, identifier: str) -> tuple:
        record = self.store.record("noaa:swpc:" + identifier)
        return (record["status"], record["title"], record["payload"]["scale"], record["revision"])

    def test_every_category_is_read_under_its_own_code(self) -> None:
        result = self.read(G4, G3, G2, watch(1143, 4.0))
        self.assertEqual((result.status, result.counters["rejected"]), ("OK", 0))
        self.assertEqual([self.state(name) for name in ("WATA20:1143", "WATA30:250", "WATA50:90", "WATA99:7")],
                         [("WATCH_SUPERSEDED", "Prognoza burzy geomagnetycznej G1 — zastąpiona nowszą", "G1", 1),    # GI-154: podwyższana
                          ("WATCH_SUPERSEDED", "Prognoza burzy geomagnetycznej G2 — zastąpiona nowszą", "G2", 1),    # trzy razy
                          ("WATCH_SUPERSEDED", "Prognoza burzy geomagnetycznej G3 — zastąpiona nowszą", "G3", 1),
                          ("WATCH", "Prognoza burzy geomagnetycznej G4 lub silniejszej", "G4", 1)])
        self.assertEqual(self.read(G4, G3, G2, watch(1143, 4.0)).status, "OK_NO_CHANGE")

    def test_the_code_in_the_message_decides_not_the_product_id(self) -> None:
        for product in ("WATA50", None):
            with self.subTest(product=product):
                self.assertEqual(self.read({**G3, "product_id": product}).counters["rejected"], 0)
                self.assertEqual(self.state("WATA50:90")[0], "WATCH")

    def test_readers_get_the_strong_forecast(self) -> None:
        self.read(G4)
        overview = build_export(self.store, {SOURCE: NoaaSpaceWeather()}, now=self.clock.now(), permitted={SOURCE})["overview"]
        self.assertEqual([item["title"] for item in overview], ["Prognoza burzy geomagnetycznej G4 lub silniejszej"])

    def test_a_cancellation_names_a_serial_of_its_own_code(self) -> None:
        same_number = watch(90, 4.0)                                              # WATA20:90, inny komunikat niż WATA50:90
        self.read(G4, G3, same_number)
        gone = [strong(cancel(91, 0.5, 90), "WATA50", "G3", "A50F"), strong(cancel(8, 0.4, 7), "WATA99", "G4 or Greater", "A99F")]
        self.assertEqual(self.read(*gone, G4, G3, same_number).counters["rejected"], 0)
        after = [("WATCH_CANCELLED", "Prognoza burzy geomagnetycznej G3 — odwołana", "G3", 2),
                 ("WATCH_CANCELLED", "Prognoza burzy geomagnetycznej G4 lub silniejszej — odwołana", "G4", 2), "WATCH_SUPERSEDED"]
        self.assertEqual([self.state("WATA50:90"), self.state("WATA99:7"), self.state("WATA20:90")[0]], after)
        for rows in (gone, [G4, G3], [same_number]):                              # the feed drops them in any order
            self.read(*rows)
            self.assertEqual([self.state("WATA50:90"), self.state("WATA99:7"), self.state("WATA20:90")[0]], after)

    def test_two_cancellations_with_one_number_under_two_codes(self) -> None:
        watches = [G3, watch(1143, 4.0)]
        gone = [strong(cancel(95, 0.5, 90), "WATA50", "G3", "A50F"), cancel(95, 0.4, 1143)]
        self.read(*watches)
        self.read(*gone, *watches)
        self.assertEqual((self.state("WATA50:90")[0], self.state("WATA20:1143")[0]), ("WATCH_CANCELLED", "WATCH_CANCELLED"))
        self.assertEqual(json.loads(self.store.runs(SOURCE, 1)[0]["notes_json"])["watch_cancellations"],
                         [{"code": "WATA50", "serial": "95", "cancels": "90"}, {"code": "WATA20", "serial": "95", "cancels": "1143"}])

    def test_a_forecast_code_gi_does_not_know_is_rejected_not_skipped(self) -> None:
        for code in ("WATA70", " WATA50"):
            with self.subTest(code=code):
                unknown = {**G3, "product_id": "A70F", "message": G3["message"].replace("WATA50", code)}
                self.assertEqual(self.read(unknown, watch(1143, 4.0)).counters["rejected"], 1)

    def test_the_editors_sentence_gives_the_time_of_the_cancellation(self) -> None:
        self.read(G3)
        self.clock.advance(86400)
        self.read(strong(cancel(91, 0.5, 90), "WATA50", "G3", "A50F"), G3)
        feed = build_feed(self.store, {SOURCE: NoaaSpaceWeather()}, edition=self.clock.now().date(), now=self.clock.now())
        sentences = [text for text in walk(feed) if "biuletyn WATA50" in text]
        self.assertTrue(sentences)
        for text in sentences:
            self.assertIn("G3 — odwołana. NOAA SWPC, biuletyn WATA50 nr 90, 2026-11-25 06:00 UTC; odwołany 2026-11-25 07:30 UTC.", text)

    def test_a_strong_watch_without_a_category_is_rejected_not_skipped(self) -> None:
        broken = {**G3, "message": G3["message"].replace("Category G3 Predicted", "Category to be determined")}
        self.assertEqual(self.read(broken, watch(1143, 4.0)).counters["rejected"], 1)

    def test_a_forecast_under_the_code_of_an_observation_is_rejected(self) -> None:
        mixed = {**G3, "product_id": "A20F", "message": G3["message"].replace("WATA50", "ALTK05")}
        self.assertEqual(self.read(mixed).counters["rejected"], 1)
        self.assertIsNone(self.store.record("noaa:swpc:ALTK05:90"))

    def test_other_products_are_still_none_of_this_source(self) -> None:
        warning = {**G3, "product_id": "K05W", "message": G3["message"].replace("WATA50", "WARK05")}
        proton = {**G3, "product_id": "PX1W", "message": G3["message"].replace("WATA50", "WATPX1")}
        result = self.read(warning, proton)
        self.assertEqual((result.counters["rejected"], self.count("SELECT COUNT(*) FROM records")), (0, 0))


if __name__ == "__main__":
    unittest.main()
