"""Historia daty odczytu jest potrzebna tylko dla ostatniej liczby na karcie."""
import tempfile
import unittest
from pathlib import Path

from gi_sources.api import Api
from gi_sources.store import Series, SourceStore


class CountryCards(unittest.TestCase):
    def test_last_numeric_keeps_its_first_seen_and_limit_precedes_gaps(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "fx.db"
            key = "nbp:A:EUR"
            first = "2026-12-01T00:00:00Z"
            with SourceStore(path, data_nature="TEST_FIXTURE") as store, store.unit():
                store.put_series(Series(key, "fx", key, "Test", "PLN", "M", "PL", "LEVEL", "https://example.invalid"),
                                 now=first, parser_version="1", rights_ref="fx")
                for i in range(61):
                    period = f"{2020+i//12}-{1+i%12:02}"
                    for revision in (1, 2):
                        store.db.execute("INSERT INTO observations VALUES(?,?,?,?,?,?,?,NULL,NULL,NULL,?,?,?,?)",
                                         (key, period, revision, period+"-01", period+"-28", i if i<60 else None,
                                          str(i), "a"*64, first if revision==1 else "2026-12-02T00:00:00Z", "r", revision-1))
                statements = []
                store.db.set_trace_callback(statements.append)
                data, _ = Api(path, {}).economy_poland(store, {})
                card, = data["cards"]
                self.assertEqual([p["value"] for p in card["points"]], list(range(1, 60)))
                self.assertEqual(card["latest"]["first_seen_by_gi_at"], first)
                self.assertEqual(card["latest"]["revision"], 2)
                self.assertLessEqual(sum("FROM observations" in sql for sql in statements), 3)
