"""GI-I15: po retencji dowód utrwalonych rewizji pozostaje osiągalny; przywrócenie odtwarza dokładny stan sprzed retencji.

Przyczyna: `SourceStore.receipt_bound` (GI-057) uznaje skrót odpowiedzi rekordu lub odczytu za dowód tylko wtedy, gdy
potwierdzenie pobrania (`fetch_receipts`) tego źródła go zapisało. Korzystają z tego trzy miejsca w newsroom:
- `verify`: `evidence_sha256`, warunek VERIFIED;
- `confirmation`: potwierdzenie z innego źródła;
- `classify`: `evidence.receipt` rekordu i odczytu.

Retencja (DEC-17 krok 2) usuwa potwierdzenia starsze niż KEEP_DAYS razem z przebiegami. Rekord niezmieniony od
miesięcy i odczyt sprzed 35 dni tracą więc dowód: weryfikacja spada do NEEDS_CHECK, a potwierdzenie między źródłami
znika, choć dane się nie zmieniły. Pomiar na kopii prywatnej przy symulowanej retencji 31 I 2027 (tylko liczby):

| Dane | Przed retencją | Po retencji |
|---|---|---|
| Dowody utrwalonych danych (pary źródło + skrót) | 2050 | 61 |
| Bieżące rekordy z dowodem | 8354 | 365 |
| Bieżące odczyty z dowodem | 61742 | 6197 |

Oczekiwane (zapisane przed poprawką; prawdziwy SQLite, SourceStore, retention.plan/apply/restore; dane fikcyjne):
- dla każdej pary (źródło, skrót) użytej przez rekord, jego rewizję albo odczyt (także rewizję zastąpioną) retencja
  zostawia najwcześniejsze potwierdzenie. `receipt_bound` daje po retencji ten sam wynik co przed nią, dla każdej chwili
  `until`;
- potwierdzenia bez związku z utrwalonymi danymi, późniejsze duplikaty tego samego skrótu i przebiegi są archiwizowane
  i usuwane jak dotąd. Plan podaje liczbę chronionych potwierdzeń;
- porównanie stanu: odtworzenie archiwum przywraca dokładnie wiersze sprzed retencji (te same tabele, liczby i treść),
  z raportem RESTORED, inserted = liczba wierszy archiwum, conflict 0. Ponowienie daje identical.

python3 -m unittest discover -s tests -p test_claude_r42_retencja_dowod_20261221.py -v
"""
from __future__ import annotations

import shutil
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from gi_sources.store import Observation, Record, Series, SourceStore
from runner import retention

NOW = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)
SOURCE, OTHER = "fixture-source", "fixture-other"
A, B, C, D, E, F = ("a" * 64, "b" * 64, "c" * 64, "d" * 64, "e" * 64, "f" * 64)
EVIDENCE = (
    (SOURCE, A, "2026-10-01T10:00:00Z"),      # rekord R1, nigdy nie zmieniony
    (SOURCE, B, "2026-10-01T10:00:00Z"),      # odczyt serii
    (SOURCE, D, "2026-10-04T10:00:00Z"),      # rewizja 1 rekordu R2 (zastąpiona)
    (SOURCE, E, "2026-10-05T10:00:00Z"),      # rewizja 2 rekordu R2
    (OTHER, F, "2026-10-06T10:00:00Z"),       # rekord innego źródła
)
TABLES = ("runs", "fetch_receipts", "event_log")


class EvidenceSurvivesRetention(unittest.TestCase):
    def setUp(self) -> None:
        directory = Path(tempfile.mkdtemp(prefix="gi-r42-i15-"))
        self.addCleanup(shutil.rmtree, directory, True)
        self.db = directory / "gi.sqlite3"
        self.objects: dict[str, bytes] = {}
        store = SourceStore(self.db, data_nature="TEST_FIXTURE")
        for source in (SOURCE, OTHER):
            store.ensure_source(source, 3600)
        self.one_run(store, SOURCE, "old", "2026-10-01T10:00:00Z", [A, B])
        store.put_record(self.record("r1", A), run_id="old", now="2026-10-01T10:00:01Z", parser_version="1",
                         rights_ref="fixture")
        store.put_series(Series("fx:S", SOURCE, "S", "Seria", "%", "M", "PL", "LEVEL", "https://example.test/s"),
                         now="2026-10-01T10:00:01Z", parser_version="1", rights_ref="fixture")
        store.put_observation(Observation("fx:S", "2026-09", "2026-09-01", "2026-09-30", "7", B), run_id="old",
                              now="2026-10-01T10:00:01Z")
        self.one_run(store, SOURCE, "old-again", "2026-10-02T10:00:00Z", [A])        # ten sam skrót drugi raz: duplikat
        self.one_run(store, SOURCE, "noise", "2026-10-03T10:00:00Z", [C])            # skrót bez utrwalonych danych
        self.one_run(store, SOURCE, "rev1", "2026-10-04T10:00:00Z", [D])
        store.put_record(self.record("r2", D, title="Pierwsza"), run_id="rev1", now="2026-10-04T10:00:01Z",
                         parser_version="1", rights_ref="fixture")
        self.one_run(store, SOURCE, "rev2", "2026-10-05T10:00:00Z", [E])
        store.put_record(self.record("r2", E, title="Druga"), run_id="rev2", now="2026-10-05T10:00:01Z",
                         parser_version="1", rights_ref="fixture")
        self.one_run(store, OTHER, "other", "2026-10-06T10:00:00Z", [F])
        store.put_record(self.record("o1", F, source=OTHER), run_id="other", now="2026-10-06T10:00:01Z",
                         parser_version="1", rights_ref="fixture")
        for source in (SOURCE, OTHER):                                           # nowsze przebiegi chronione
            self.one_run(store, source, "recent-" + source, "2026-12-20T10:00:00Z", [])
        store.close()

    @staticmethod
    def record(key: str, digest: str, *, title: str = "Rekord", source: str = SOURCE) -> Record:
        return Record(canonical_id="fx:" + key, record_type="fixture", source_id=source, source_record_id=key,
                      payload={"title": title}, response_sha256=digest, title=title)

    @staticmethod
    def one_run(store: SourceStore, source: str, run_id: str, at: str, digests: list[str]) -> None:
        store.start_run(run_id=run_id, source_id=source, trigger="manual", correlation_id=run_id, now=at, app_version="t",
                        parser_version="1")
        for digest in digests:
            store.record_fetch(run_id=run_id, source_id=source, url="https://example.test/" + digest[:4], requested_at=at,
                               attempt=1, status=200, outcome="OK", byte_length=1, elapsed_ms=1, response_sha256=digest,
                               etag=None, last_modified=None)
        store.finish_run(run_id, now=at, status="OK", duration_ms=1, counters={}, error_code=None, error_detail=None, notes={})
        store.update_state_after_run(source, status="OK", now=at, success=True, changed=True, next_due_at=at,
                                     backoff_until=None)

    def bound(self) -> dict[tuple[str, str, str], bool]:
        """receipt_bound dla każdego dowodu w chwili zapisu, dzień później i dziś; skrót C jako kontrola."""
        store = SourceStore(self.db, readonly=True)
        try:
            out = {}
            for source, digest, at in EVIDENCE + ((SOURCE, C, "2026-10-03T10:00:00Z"),):
                for until in (at, "2026-10-07T00:00:00Z", "2026-12-21T12:00:00Z"):
                    out[(source, digest[:1], until)] = store.receipt_bound(source, digest, until)
            return out
        finally:
            store.close()

    def rows(self) -> dict[str, list[tuple]]:
        con = sqlite3.connect(self.db)
        try:
            return {name: con.execute(f'SELECT * FROM "{name}" ORDER BY 1').fetchall() for name in TABLES}
        finally:
            con.close()

    def retain(self) -> dict:
        return retention.apply(self.db, NOW, put=self.objects.__setitem__, get=self.objects.get, generation=7,
                               sleep=lambda _s: None)

    def test_every_persisted_revision_keeps_its_earliest_receipt(self) -> None:
        before = self.bound()
        self.assertTrue(all(value for (source, digest, _), value in before.items() if digest != "c"))
        result = self.retain()
        self.assertEqual(result["status"], "ARCHIVED")
        self.assertEqual(self.bound(), {key: value and key[1] != "c" for key, value in before.items()})
        con = sqlite3.connect(self.db)
        try:
            kept = con.execute("SELECT source_id, response_sha256, run_id FROM fetch_receipts ORDER BY fetch_id").fetchall()
        finally:
            con.close()
        self.assertEqual(kept, [(SOURCE, A, "old"), (SOURCE, B, "old"), (SOURCE, D, "rev1"), (SOURCE, E, "rev2"),
                                (OTHER, F, "other")])
        # przebiegi, duplikat skrótu A i potwierdzenie C są w archiwum i zniknęły z bazy
        self.assertEqual(result["rows"]["fetch_receipts"], 2)
        # przebiegi: rev2 i other zostają jako ostatnie udane przebiegi źródeł starsze niż PROTECT_SUCCESS_BEFORE (reguła
        # sprzed GI-I15); archiwum dostaje old, old-again, noise i rev1
        self.assertEqual(result["rows"]["runs"], 4)

    def test_plan_reports_protected_receipts_and_matches_apply(self) -> None:
        con = sqlite3.connect(self.db, isolation_level=None)
        try:
            planned = retention.plan(con, NOW)
        finally:
            con.close()
        self.assertEqual(planned["protected_receipts"], 5)
        self.assertEqual(planned["rows"], self.retain()["rows"])

    def test_restore_returns_exactly_the_state_before_retention(self) -> None:
        state = self.rows()
        result = self.retain()
        blob = self.objects[result["archive"]]
        report = retention.restore(self.db, blob)
        self.assertEqual((report["status"], report["inserted"], report["conflict"]),
                         ("RESTORED", sum(result["rows"].values()), 0))
        self.assertEqual(self.rows(), state)
        again = retention.restore(self.db, blob)
        self.assertEqual((again["status"], again["inserted"], again["identical"]), ("RESTORED", 0, report["inserted"]))
        self.assertEqual(self.rows(), state)


if __name__ == "__main__":
    unittest.main()
