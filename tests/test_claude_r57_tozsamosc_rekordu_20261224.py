"""V51 R57: rekord jednego źródła nie zastępuje rekordu innego, a korekta zapisuje, co było i co jest.

Próba psucia kodu 24 XII 2026: usunięcie obu odmów CANONICAL_ID_CONFLICT i opisu zmian w treści przechodziło przez cały zestaw.
python -m unittest tests.test_claude_r57_tozsamosc_rekordu_20261224 -v"""
import json, sys, tempfile, unittest
from dataclasses import replace
from pathlib import Path

sys.path[:0] = [str(Path(__file__).resolve().parents[1])]
from gi_sources.store import Record, SourceStore, StoreError  # noqa: E402

WTEDY, POTEM = "2026-12-20T10:00:00Z", "2026-12-21T10:00:00Z"
AKT = Record("akt:1", "legal_act", "zrodlo-a", "1", {"kwota": 10, "opis": "stary", "bez zmian": 1}, "a" * 64, title="Ustawa")


class TozsamoscRekordu(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="gi-tozsamosc-")
        self.addCleanup(temp.cleanup)
        self.store = SourceStore(Path(temp.name) / "gi.sqlite3", data_nature="TEST_FIXTURE")
        self.addCleanup(self.store.close)
        self.assertEqual(self.zapisz(AKT, WTEDY), "NEW")

    def zapisz(self, rekord, kiedy=POTEM):
        return self.store.put_record(rekord, run_id="proba", now=kiedy, parser_version="1", rights_ref="proba")

    def stan(self):
        return [[tuple(row) for row in self.store.db.execute(f"SELECT * FROM {table} ORDER BY 1, 2")]
                for table in ("records", "record_revisions", "changes")]

    def test_cudzy_identyfikator_to_odmowa_bez_zmian(self):
        przed = self.stan()
        for nazwa, rekord in (("inne źródło", replace(AKT, source_id="zrodlo-b")),
                              ("inny rodzaj", replace(AKT, record_type="news_item")),
                              ("ten sam wpis źródła pod nowym identyfikatorem", replace(AKT, canonical_id="akt:2"))):
            with self.subTest(nazwa), self.assertRaisesRegex(StoreError, "CANONICAL_ID_CONFLICT"):
                self.zapisz(replace(rekord, title="Podmiana"))
            self.assertEqual(self.stan(), przed)

    def test_korekta_mowi_co_sie_zmienilo_i_zostawia_dawna_tresc(self):
        self.assertEqual(self.zapisz(replace(AKT, title="Ustawa po korekcie", payload={"kwota": 12, "bez zmian": 1, "nowe": [1, 2]})), "REVISED")
        wersje = [(r["revision"], r["title"], json.loads(r["payload_json"])) for r in
                  self.store.db.execute("SELECT * FROM record_revisions WHERE canonical_id='akt:1' ORDER BY revision")]
        self.assertEqual(wersje, [(1, "Ustawa", AKT.payload), (2, "Ustawa po korekcie", {"kwota": 12, "bez zmian": 1, "nowe": [1, 2]})])
        opis = json.loads(self.store.db.execute("SELECT detail_json FROM changes WHERE kind='REVISED'").fetchone()[0])
        self.assertEqual(opis["changed"], [
            {"field": "title", "before": "Ustawa", "after": "Ustawa po korekcie"},
            {"field": "payload.kwota", "before": 10, "after": 12},
            {"field": "payload.nowe", "before": None, "after": "[1,2]"},
            {"field": "payload.opis", "before": "stary", "after": None}])

    def test_ta_sama_tresc_nie_jest_korekta(self):
        self.assertEqual(self.zapisz(AKT), "UNCHANGED")
        rekord = self.store.db.execute("SELECT revision, last_changed_at, last_fetched_at FROM records").fetchone()
        self.assertEqual(tuple(rekord), (1, WTEDY, POTEM))


if __name__ == "__main__":
    unittest.main()
