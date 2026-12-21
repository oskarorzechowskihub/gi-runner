"""GI-I26: zmiana między odczytami liczona dokładnie i bez nieskończoności; odpowiedź API zawsze jest ścisłym JSON.

Oczekiwanie (zapisane przed poprawką, dane fikcyjne, bez sieci):
- poziom 1e-300 → 1e300 (obie liczby skończone): procent = null (nie Infinity), różnica skończona, json.dumps(allow_nan=False) przechodzi;
- różnica, której nie da się zapisać jako skończonej liczby (1.7e308 → -1.7e308): brak zmiany (null), nie Infinity;
- liczby całkowite różniące się o 1 powyżej 2^53: value_changed = True, a karta /economy/poland (liczona z value_text)
  pokazuje różnicę 1 (dotąd False i 0); comparison.change przyjmuje też dokładny tekst wartości;
- „3.10” vs „3.1”: bez zmiany; mianownik zero: procent null;
- GET /economy/poland z serią panelu 1e-300 → 1e300: status 200 i treść zgodna ze ścisłym JSON;
- serwer koduje odpowiedzi z allow_nan=False: wartość NaN w danych daje kontrolowane 500, nie nieprawidłowy JSON.
"""
from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from gi_sources import comparison
from gi_sources.adapters.nbp import NbpGoldPrice
from gi_sources.api import PREFIX, Api
from gi_sources.store import Observation, Series, SourceStore

LEVEL = comparison.rule("LEVEL", "PLN")


class ExactChange(unittest.TestCase):
    def test_tiny_to_huge_level_has_no_infinite_percent(self) -> None:
        for latest, previous in ((1e300, 1e-300), ("1e300", "1e-300")):
            change = comparison.change(LEVEL, latest, previous)
            self.assertIsNone(change["percent"])
            self.assertEqual(change["absolute"], 1e300)
            json.dumps(change, allow_nan=False)

    def test_difference_out_of_range_is_not_infinite(self) -> None:
        self.assertIsNone(comparison.change(LEVEL, 1.7e308, -1.7e308))
        self.assertIsNone(comparison.change(LEVEL, "1.7e308", "-1.7e308"))

    def test_large_integers_differing_by_one(self) -> None:
        self.assertTrue(comparison.value_changed("9007199254740992", "9007199254740993"))
        self.assertEqual(comparison.change(LEVEL, "9007199254740993", "9007199254740992")["absolute"], 1.0)

    def test_equal_text_forms_and_zero_denominator(self) -> None:
        self.assertFalse(comparison.value_changed("3.10", "3.1"))
        self.assertTrue(comparison.value_changed("3.1", "3.2"))
        self.assertTrue(comparison.value_changed("abc", "abd"))
        self.assertIsNone(comparison.change(LEVEL, 5.0, 0.0)["percent"])
        self.assertEqual(comparison.change(LEVEL, 4.2, 4.0), {"absolute": 0.2, "absolute_unit": LEVEL["change_unit"], "percent": 5.0})


class StrictJsonApi(unittest.TestCase):
    def setUp(self) -> None:
        directory = Path(tempfile.mkdtemp(prefix="gi-r42-i26-"))
        self.addCleanup(shutil.rmtree, directory, True)
        self.path = directory / "store.sqlite3"
        store = SourceStore(self.path, data_nature="TEST_FIXTURE")
        store.put_series(Series("nbp:gold", "nbp-gold-price", "cenyzlota", "NBP: cena 1 g złota", "PLN za 1 g", "D", "PL",
                                "REFERENCE_PRICE", "https://api.nbp.pl/api/cenyzlota/"),
                         now="2026-12-01T00:00:00Z", parser_version="1", rights_ref="fixture")
        for day, value in (("2026-12-15", "1e-300"), ("2026-12-16", "1e300")):
            store.put_observation(Observation("nbp:gold", day, day, day, value, "f" * 64, published_at=day), run_id="fixture",
                                  now="2026-12-16T12:00:00Z")
        store.close()
        self.api = Api(self.path, {NbpGoldPrice.source_id: NbpGoldPrice()}, now=lambda: datetime(2026, 12, 17, 20, 0, tzinfo=timezone.utc))

    def test_economy_change_is_exact_for_large_integers(self) -> None:
        store = SourceStore(self.path)
        for day, value in (("2026-12-17", "9007199254740992"), ("2026-12-18", "9007199254740993")):
            store.put_observation(Observation("nbp:gold", day, day, day, value, "f" * 64, published_at=day), run_id="fixture",
                                  now="2026-12-18T12:00:00Z")
        store.close()
        _status, body = self.api.get(PREFIX + "/economy/poland", {})
        card = next(card for card in body["data"]["cards"] if card["series"]["series_id"] == "nbp:gold")
        self.assertEqual(card["change_from_previous"]["absolute"], 1.0)

    def test_economy_answer_is_strict_json(self) -> None:
        status, body = self.api.get(PREFIX + "/economy/poland", {})
        self.assertEqual(status, 200)
        json.dumps(body, allow_nan=False)

    def test_server_encodes_strictly(self) -> None:
        from gi_sources import server
        sent: dict = {}

        class Fake:
            close_connection = False
            command = "GET"

            def send_response(self, status): sent["status"] = status
            def send_header(self, *_args): pass
            def end_headers(self): pass

            class wfile:
                @staticmethod
                def write(body): sent["body"] = body
        handler = Fake()
        handler.respond = server.Handler.respond.__get__(handler)
        with self.assertRaises(ValueError):
            handler.respond(200, {"value": float("nan")})
        self.assertNotIn("status", sent)


if __name__ == "__main__":
    unittest.main()
