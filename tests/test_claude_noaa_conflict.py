"""NOAA: jedna sprzeczna tożsamość komunikatu (jak WATA20:1143, gen1739, 17 XII 2026) nie blokuje całego źródła.

Przed poprawką: SchemaError NOAA_ALERT_CONFLICT → FAILED_SOURCE_FORMAT w każdym przebiegu, dopóki oba komunikaty są w oknie
21 dni. Po poprawce: sprzeczna tożsamość jest odrzucona (żadna wersja nie trafia do magazynu, poprzednia zostaje nietknięta),
pozostałe komunikaty są zapisywane, odrzucenia są jawne. Więcej niż MAX_CONFLICTS sprzecznych tożsamości = nadal porażka całego
przebiegu (zmiana formatu kanału)."""
import contextlib
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace

from gi_sources.adapter import SchemaError
from gi_sources.adapters import noaa_space_weather
from gi_sources.adapters.noaa_space_weather import NoaaSpaceWeather

MAX_CONFLICTS = getattr(noaa_space_weather, "MAX_CONFLICTS", 3)


def bulletin(product, code, serial, summary, issued):
    return {"product_id": product, "issue_datetime": issued,
            "message": f"Space Weather Message Code: {code}\r\nSerial Number: {serial}\r\n\r\n{summary}\r\nFull text stays out."}


class Receipt:
    sha256 = "0" * 64


class Ctx:
    def __init__(self, rows):
        self.rows, self.stored, self.rejections, self.notes = rows, [], [], {}
        self.store = SimpleNamespace(record=lambda _id: None)      # an empty store: the watch's kept state is read (R48-01)

    def get_json(self, url):
        return self.rows, Receipt()

    def now(self):
        return datetime(2026, 12, 17, 9, 8, 4, tzinfo=timezone.utc)

    def reject(self, where, code):
        self.rejections.append((where, code))

    def unit(self):
        return contextlib.nullcontext()

    def put_record(self, record):
        self.stored.append(record)


WATCH_1143 = bulletin("A20F", "WATA20", "1143", "WATCH: Geomagnetic Storm Category G1 Predicted", "2026-12-17 08:36:08.000")
WATCH_1143_OTHER = bulletin("A20F", "WATA20", "1143", "WATCH: Geomagnetic Storm Category G2 Predicted", "2026-12-17 08:59:41.000")
ALERT_2065 = bulletin("K05A", "ALTK05", "2065", "ALERT: Geomagnetic K-index of 5\nNOAA Scale: G1 - Minor", "2026-12-17 07:10:00.000")


class NoaaConflictTests(unittest.TestCase):
    def test_conflicting_identity_is_withheld_and_others_still_stored(self):
        ctx = Ctx([WATCH_1143, ALERT_2065, WATCH_1143_OTHER, WATCH_1143])
        NoaaSpaceWeather().run(ctx)
        self.assertEqual([r.canonical_id for r in ctx.stored], ["noaa:swpc:ALTK05:2065"])
        self.assertEqual({c for _, c in ctx.rejections}, {"NOAA_ALERT_CONFLICT"})
        self.assertEqual(len(ctx.rejections), 3)          # obie sprzeczne wersje + późniejsze powtórzenie

    def test_identical_duplicate_is_not_a_conflict(self):
        ctx = Ctx([WATCH_1143, ALERT_2065, WATCH_1143])
        NoaaSpaceWeather().run(ctx)
        self.assertEqual(sorted(r.canonical_id for r in ctx.stored), ["noaa:swpc:ALTK05:2065", "noaa:swpc:WATA20:1143"])
        self.assertEqual(ctx.rejections, [])

    def test_many_conflicts_still_fail_the_whole_run(self):
        rows = []
        for serial in range(1150, 1151 + MAX_CONFLICTS):
            rows += [bulletin("A20F", "WATA20", str(serial), "WATCH: Geomagnetic Storm Category G1 Predicted", "2026-12-17 08:00:00"),
                     bulletin("A20F", "WATA20", str(serial), "WATCH: Geomagnetic Storm Category G2 Predicted", "2026-12-17 08:00:00")]
        ctx = Ctx(rows)
        with self.assertRaises(SchemaError):
            NoaaSpaceWeather().run(ctx)
        self.assertEqual(ctx.stored, [])


if __name__ == "__main__":
    unittest.main()
