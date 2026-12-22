"""R46: baza w schemacie 1 nie zmienia po cichu znaczenia zapisanych wartości serii (parytet z APP-R3-01 w aplikacji GI).

Przyczyna (22 XII 2026): put_series w Runnerze nadpisywał jednostkę, częstotliwość, obszar, wyrównanie, miarę i bazę cenową
serii bez warunku. Gdy źródło zmieniło np. jednostkę (cechy GUS DBW pochodzą ze słownika źródła, kody krajów z odpowiedzi
Banku Światowego), wszystkie wcześniejsze wartości dostawały nową etykietę: „8500 zł” czytało się jako „8500 tys. zł”, bez
wpisu w dzienniku. Aplikacja GI na tej samej bazie odmawia (LEGACY_SERIES_REDEFINITION), więc oba programy czytały te same
dane różnie. Schemat 1 nie ma gdzie zachować dawnego znaczenia, a baza w chmurze nie jest migrowana — dlatego odmowa.

Oczekiwanie (zapisane przed poprawką; dane fikcyjne, bez sieci):
- zmiana którejkolwiek cechy porównywalności jest odrzucona, a zapisana seria i jej wartości zostają bez zmian;
- ten sam identyfikator z innym kluczem źródłowym albo innym źródłem jest odrzucony;
- nowa nazwa, opis, adres, metadane, wersja parsera i data zbioru zapisują się jak dotąd;
- przebieg źródła kończy się jawną porażką z tym kodem, a wartości zapisane wcześniej w przebiegu zostają.
python -m unittest discover -s tests -p test_claude_r46_znaczenie_serii_20261222.py -v"""
from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gi_sources.adapter import Rights, SchedulePolicy, SourceAdapter  # noqa: E402
from gi_sources.runner import run_source  # noqa: E402
from gi_sources.store import Observation, Series, SourceStore, StoreError  # noqa: E402

SOURCE = "gus-dbw-indicators"
FIRST, LATER = "2026-12-01T00:00:00Z", "2026-12-02T00:00:00Z"
SERIES = Series("gus:probe", SOURCE, "376/16/243", "Wynagrodzenie", "zł", "M", "PL", "LEVEL", "https://example.invalid/376",
                definition="Przeciętne wynagrodzenie", seasonal_adjustment="NSA", price_basis="NOMINAL",
                metadata={"last_update": "2026-11-20"})
CHANGES = {"unit": "tys. zł", "frequency": "Q", "geo": "PL-14", "measure": "YOY_CHANGE_PCT", "seasonal_adjustment": "SA",
           "price_basis": "REAL"}


class StoreCase(unittest.TestCase):
    def setUp(self) -> None:
        directory = Path(tempfile.mkdtemp(prefix="gi-r46-serie-"))
        self.addCleanup(shutil.rmtree, directory, True)
        self.store = SourceStore(directory / "store.sqlite3", data_nature="TEST_FIXTURE")
        self.addCleanup(self.store.close)
        for source_id in (SOURCE, "ecb-key-interest-rates"):
            self.store.ensure_source(source_id, 3600)

    def put(self, series: Series, now: str = LATER) -> None:
        self.store.put_series(series, now=now, parser_version="2", rights_ref="fixture")


class MeaningIsKept(StoreCase):
    def setUp(self) -> None:
        super().setUp()
        self.store.start_run(run_id="r1", source_id=SOURCE, trigger="manual", correlation_id="c", now=FIRST, app_version="t",
                             parser_version="1")
        self.store.put_series(SERIES, now=FIRST, parser_version="1", rights_ref="fixture")
        self.store.put_observation(Observation(SERIES.series_id, "2026-10", "2026-10-01", "2026-10-31", "8500", "a" * 64),
                                   run_id="r1", now=FIRST)

    def stored(self) -> tuple:
        rows = lambda sql: [tuple(row) for row in self.store.db.execute(sql)]  # noqa: E731
        return rows("SELECT * FROM series"), rows("SELECT * FROM observations"), rows("SELECT * FROM changes")

    def test_a_change_of_any_comparability_trait_is_refused(self) -> None:
        before = self.stored()
        for field, value in CHANGES.items():
            with self.subTest(field=field), self.assertRaisesRegex(StoreError, "LEGACY_SERIES_REDEFINITION"):
                self.put(replace(SERIES, **{field: value}))
            self.assertEqual(self.stored(), before, field)

    def test_the_identifier_cannot_move_to_another_source_series(self) -> None:
        before = self.stored()
        for other in (replace(SERIES, source_series_key="376/16/999"), replace(SERIES, source_id="ecb-key-interest-rates")):
            with self.assertRaisesRegex(StoreError, "SERIES_IDENTITY_CONFLICT"):
                self.put(other)
        self.assertEqual(self.stored(), before)

    def test_descriptive_changes_are_written_as_before(self) -> None:
        self.put(replace(SERIES, name="Wynagrodzenie brutto", definition="Nowy opis", source_url="https://example.invalid/new",
                         metadata={"last_update": "2026-12-01"}))
        row = self.store.series(SERIES.series_id)
        self.assertEqual((row["name"], row["definition"], row["source_url"], row["metadata"], row["parser_version"]),
                         ("Wynagrodzenie brutto", "Nowy opis", "https://example.invalid/new", {"last_update": "2026-12-01"}, "2"))
        self.assertEqual((row["first_fetched_at"], row["last_fetched_at"], row["unit"]), (FIRST, LATER, "zł"))


class Relabelling(SourceAdapter):
    """Źródło, które po pierwszej poprawnej serii podaje inną jednostkę znanej serii."""
    source_id = SOURCE
    title = homepage = "https://example.invalid/"
    allowed_hosts = ("example.invalid",)
    parser_version = "fixture/1"
    rights = Rights("fixture", "Źródło", "https://example.invalid/terms", "ALLOW")
    schedule = SchedulePolicy(interval_seconds=900, freshness_seconds=6 * 3600)
    unit = "zł"

    def run(self, ctx) -> None:
        with ctx.unit():
            other = replace(SERIES, series_id="gus:other", source_series_key="1/1/1")
            ctx.put_series(other)
            ctx.put_observation(Observation(other.series_id, "2026-11", "2026-11-01", "2026-11-30", "7" if self.unit == "zł" else "9", "b" * 64))
        with ctx.unit():
            ctx.put_series(replace(SERIES, unit=self.unit))
            ctx.put_observation(Observation(SERIES.series_id, "2026-10", "2026-10-01", "2026-10-31", "8500", "a" * 64))


class RunReportsTheRefusal(StoreCase):
    def run_at(self, hour: int, unit: str):
        adapter = Relabelling()
        adapter.unit = unit
        moment = datetime(2026, 12, 1, hour, tzinfo=timezone.utc)
        return run_source(self.store, adapter, trigger="manual", now=lambda: moment, sleeper=lambda _s: None)

    def test_the_run_fails_openly_and_keeps_what_was_correct(self) -> None:
        self.assertEqual(self.run_at(8, "zł").status, "OK")
        result = self.run_at(9, "tys. zł")
        self.assertEqual((result.status, result.error_code), ("FAILED_INTERNAL", "LEGACY_SERIES_REDEFINITION"))
        self.assertEqual(self.store.series(SERIES.series_id)["unit"], "zł")
        self.assertEqual(self.store.latest_observations("gus:other", 1)[0]["value_text"], "9")   # poprawna część zostaje
        self.assertTrue(self.store.source_state(SOURCE)["last_status"].startswith("FAILED"))


if __name__ == "__main__":
    unittest.main()
