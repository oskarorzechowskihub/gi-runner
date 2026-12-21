"""V51 r42 GI-I13: trwały zapis obserwacji i wpis o zmianie tworzą jeden komplet — także po przerwaniu i ponowieniu.

Przyczyna: magazyn zatwierdza każdą obserwację osobno (put_observation), a wpis OBSERVATION_NEW powstawał dopiero na
końcu przebiegu (flush_series_changes) i tylko w ścieżkach sukcesu, TransportError i SchemaError. Gdy przebieg przerwano
po zapisie obserwacji (zabity proces, KeyboardInterrupt), adapter rzucił inny wyjątek (FAILED_INTERNAL) albo zawiódł sam
zapis wpisu, obserwacje zostawały w magazynie bez wpisu. Ponowienie widzi je jako znane (UNCHANGED), więc nowy odczyt
statystyki nie trafiał już do żadnego wydania (classify czyta tylko dziennik zmian), choć API podawało go jako bieżący.

Oczekiwanie (zapisane przed poprawką; dane fikcyjne, kontrolowany zegar, bez sieci):
- po każdym zakończeniu, przerwaniu i ponowieniu: każda para (przebieg, seria) z nową obserwacją ma dokładnie jeden wpis
  OBSERVATION_NEW z najnowszym okresem i wartością, jakie ten przebieg trwale zapisał; żadnego wpisu bez obserwacji;
- przerwany przebieg: następny start zamyka go (INTERRUPTED) i w tej samej transakcji dopisuje brakujące wpisy (z
  identyfikatorem przerwanego przebiegu, z chwilą odzyskania jako wykryciem), liczba trafia do wpisu zakończenia w
  dzienniku; nowy odczyt pojawia się w następnym wydaniu jako STAT_RELEASE;
- adapter rzuca błąd po zapisie (FAILED_INTERNAL, także błąd magazynu): wpisy powstają w tym samym przebiegu;
- zawiódł sam zapis wpisów: przebieg FAILED_INTERNAL z notatką series_changes_pending, następny start uzupełnia je raz;
- wpisy zapisane, a przerwanie dopiero przy zamknięciu: ponowienie nie dubluje wpisów;
- jednostka adaptera wycofana w całości: ani obserwacji, ani wpisu (jak dotąd).

python3 -m unittest discover -s tests -p test_claude_r42_obserwacje_zmiany_20261221.py -v
"""
from __future__ import annotations

import json
import sqlite3
import sys
import unittest
from collections import Counter
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_claude_review_sources_20261218 as review  # noqa: E402
from gi_sources import newsroom  # noqa: E402
from gi_sources.adapter import Limits, Rights, RunContext, SchedulePolicy, SchemaError, SourceAdapter  # noqa: E402
from gi_sources.store import Observation, Series  # noqa: E402

SOURCE = "fikcyjna-statystyka"
RATE, PRICES = "fikcyjna:stopa:PL", "fikcyjna:ceny:PL"
RIGHTS = Rights(ref="test", attribution="test", terms_url="https://example.gov.pl/", public_projection="ALLOW")
PERIODS = {"2026-09": ("2026-09-01", "2026-09-30"), "2026-10": ("2026-10-01", "2026-10-31"),
           "2026-11": ("2026-11-01", "2026-11-30")}
NEW_READING = {RATE: [("2026-10", "14"), ("2026-11", "15")], PRICES: [("2026-10", "4")]}
EXPECTED = {RATE: {"period_start": "2026-11-01", "value": "15"}, PRICES: {"period_start": "2026-10-01", "value": "4"}}


def stat(source_id: str) -> SourceAdapter:
    class Stat(SourceAdapter):
        """Serie bez zapytań sieciowych: każda obserwacja zatwierdzana osobno, jak w adapterach statystyk."""
        title = source_id
        allowed_hosts = ("api.example-stat.gov.pl",)
        rights = RIGHTS
        schedule = SchedulePolicy(interval_seconds=3600, freshness_seconds=86400, partial_retry_seconds=300)
        limits = Limits(minimum_interval_seconds=0.0, max_requests_per_run=1)

        def __init__(self) -> None:
            self.values: dict[str, list[tuple[str, str]]] = {}
            self.fail: BaseException | None = None      # rzucany po zapisie obserwacji
            self.in_unit = False                        # zapis i błąd w jednej jednostce adaptera

        def write(self, ctx: RunContext) -> None:
            for series_id, rows in sorted(self.values.items()):
                ctx.put_series(Series(series_id, source_id, series_id, "Seria " + series_id, "%", "M", "PL", "LEVEL",
                                      "https://api.example-stat.gov.pl/" + series_id))
                for period, value in rows:
                    start, end = PERIODS[period]
                    ctx.put_observation(Observation(series_id, period, start, end, value, "a" * 64))
            if self.fail is not None:
                raise self.fail

        def run(self, ctx: RunContext) -> None:
            if self.in_unit:
                with ctx.unit():
                    self.write(ctx)
            else:
                self.write(ctx)
    adapter = Stat()
    adapter.source_id = source_id
    return adapter


class ObservationChanges(review.StoreCase):
    def setUp(self) -> None:
        super().setUp()
        self.adapter = stat(SOURCE)
        self.adapter.values = {RATE: [("2026-09", "12")], PRICES: [("2026-09", "3")]}
        self.assertEqual(self.run_adapter(self.adapter).status, "OK")        # znane przed oknem wydania
        self.clock.advance(3600)
        self.since = self.now_text()
        self.clock.advance(60)
        self.adapter.values = dict(NEW_READING)

    # ---------------------------------------------------------------- odczyty

    def runs(self) -> list[tuple[str, str]]:
        return [(row["run_id"], row["status"]) for row in self.store.db.execute(
            "SELECT run_id, status FROM runs WHERE source_id=? ORDER BY started_at, rowid", (SOURCE,))]

    def window_changes(self) -> list[tuple[str, str, dict]]:
        return [(row["run_id"], row["entity_id"], json.loads(row["detail_json"])) for row in self.store.db.execute(
            "SELECT run_id, entity_id, detail_json FROM changes WHERE kind='OBSERVATION_NEW' AND detected_at>? ORDER BY change_id",
            (self.since,))]

    def assert_one_set(self, run_id: str) -> None:
        """Dokładnie jeden wpis na serię w oknie, z przebiegu, który zapisał nowe obserwacje."""
        found = self.window_changes()
        self.assertEqual(sorted((run, entity) for run, entity, _ in found), sorted((run_id, s) for s in EXPECTED))
        self.assertEqual({entity: detail for _, entity, detail in found}, EXPECTED)

    def assert_consistent(self) -> None:
        """Cały magazyn: para (przebieg, seria) z nową obserwacją ⇔ dokładnie jeden wpis z jej najnowszym okresem."""
        newest: dict[tuple[str, str], tuple[str, str]] = {}
        for row in self.store.db.execute("SELECT run_id, series_id, period_start, value_text FROM observations WHERE revision=1"):
            key = (row["run_id"], row["series_id"])
            if key not in newest or row["period_start"] > newest[key][0]:
                newest[key] = (row["period_start"], row["value_text"])
        entries = Counter()
        for row in self.store.db.execute("SELECT run_id, entity_id, detail_json FROM changes WHERE kind='OBSERVATION_NEW'"):
            key = (row["run_id"], row["entity_id"])
            entries[key] += 1
            detail = json.loads(row["detail_json"])
            self.assertEqual((detail["period_start"], detail["value"]), newest.get(key), key)
        self.assertEqual(set(entries), set(newest))
        self.assertEqual({key for key, count in entries.items() if count != 1}, set())

    def releases(self) -> dict[str, tuple[str, str]]:
        found = newsroom.classify(self.store, {SOURCE: self.adapter}, since=self.since, until=self.now_text(),
                                  now=self.clock.now())
        return {item["series_id"]: (item["period"], item["value"]) for item in found["STAT_RELEASE"]}

    def assert_release(self) -> None:
        self.assertEqual(self.releases(), {RATE: ("2026-11", "15"), PRICES: ("2026-10", "4")})

    def retry(self) -> str:
        self.adapter.fail = None
        self.clock.advance(60)
        result = self.run_adapter(self.adapter)
        self.assertEqual(result.status, "OK_NO_CHANGE")      # obserwacje już są; ponowienie nie zapisuje nic nowego
        return result.run_id

    # ---------------------------------------------------------------- przypadki

    def test_plain_run_gives_one_entry_per_series(self) -> None:
        result = self.run_adapter(self.adapter)
        self.assertEqual(result.status, "OK")
        self.assert_one_set(result.run_id)
        self.assert_consistent()
        self.assert_release()

    def test_interrupted_run_is_completed_by_the_next_start(self) -> None:
        self.adapter.fail = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            self.run_adapter(self.adapter)
        (_, _), (interrupted, status) = self.runs()
        self.assertEqual(status, "RUNNING")
        self.assertEqual(self.count("SELECT COUNT(*) FROM observations WHERE run_id=?", interrupted), 3)
        retried = self.retry()
        self.assertEqual(dict(self.runs())[interrupted], "INTERRUPTED")
        self.assert_one_set(interrupted)
        self.assert_consistent()
        self.assert_release()
        closing = [json.loads(row[0]) for row in self.store.db.execute(
            "SELECT detail_json FROM event_log WHERE action='source.run.finished' AND status='INTERRUPTED'")]
        self.assertEqual([(d["run_id"], d["closed_by_run_id"], d.get("series_changes_recovered")) for d in closing],
                         [(interrupted, retried, 2)])
        self.retry()                                          # kolejne ponowienie niczego nie dubluje
        self.assert_one_set(interrupted)
        self.assert_consistent()

    def test_adapter_error_after_storing(self) -> None:
        self.adapter.fail = KeyError("pole")
        result = self.run_adapter(self.adapter)
        self.assertEqual((result.status, result.error_code), ("FAILED_INTERNAL", "INTERNAL_ERROR"))
        self.assert_one_set(result.run_id)
        self.assert_consistent()
        self.assert_release()
        self.retry()
        self.assert_one_set(result.run_id)

    def test_store_error_after_storing(self) -> None:
        self.adapter.fail = sqlite3.OperationalError("disk I/O error")
        result = self.run_adapter(self.adapter)
        self.assertEqual(result.status, "FAILED_INTERNAL")
        self.assert_one_set(result.run_id)
        self.assert_consistent()
        self.assert_release()

    def test_failed_entry_write_is_completed_by_the_next_start(self) -> None:
        original = self.store.add_change

        def failing(**kwargs):
            if kwargs["kind"] == "OBSERVATION_NEW":
                raise sqlite3.OperationalError("database is locked")
            return original(**kwargs)

        with mock.patch.object(self.store, "add_change", side_effect=failing):
            result = self.run_adapter(self.adapter)
        self.assertEqual(result.status, "FAILED_INTERNAL")
        self.assertEqual(self.window_changes(), [])
        notes = json.loads(self.store.db.execute("SELECT notes_json FROM runs WHERE run_id=?", (result.run_id,)).fetchone()[0])
        self.assertTrue(notes.get("series_changes_pending"))
        retried = self.retry()
        self.assert_one_set(result.run_id)
        self.assert_consistent()
        self.assert_release()
        recovered = [(json.loads(row[0]), row[1]) for row in self.store.db.execute(
            "SELECT detail_json, status FROM event_log WHERE action='source.run.series_changes_recovered'")]
        self.assertEqual([(d["run_id"], d["recovered_by_run_id"], d["series"], status) for d, status in recovered],
                         [(result.run_id, retried, 2, "RECOVERED")])
        self.retry()                                          # flaga poprzednika nie powtarza odzyskania
        self.assertEqual(len(self.store.db.execute(
            "SELECT 1 FROM event_log WHERE action='source.run.series_changes_recovered'").fetchall()), 1)
        self.assert_one_set(result.run_id)

    def test_interruption_after_entries_does_not_duplicate_them(self) -> None:
        with mock.patch.object(self.store, "finish_run", side_effect=sqlite3.OperationalError("disk I/O error")):
            with self.assertRaises(sqlite3.OperationalError):
                self.run_adapter(self.adapter)
        (_, _), (interrupted, status) = self.runs()
        self.assertEqual(status, "RUNNING")
        self.assert_one_set(interrupted)
        self.retry()
        self.assertEqual(dict(self.runs())[interrupted], "INTERRUPTED")
        self.assert_one_set(interrupted)
        self.assert_consistent()

    def test_rolled_back_unit_leaves_neither_observation_nor_entry(self) -> None:
        self.adapter.in_unit = True
        self.adapter.fail = SchemaError("FIELD_MISSING", "fikcja")
        result = self.run_adapter(self.adapter)
        self.assertEqual(result.status, "FAILED_SOURCE_FORMAT")
        self.assertEqual(self.count("SELECT COUNT(*) FROM observations WHERE run_id=?", result.run_id), 0)
        self.assertEqual(self.window_changes(), [])
        self.assert_consistent()
        self.adapter.fail = None
        self.clock.advance(60)
        again = self.run_adapter(self.adapter)
        self.assertEqual(again.status, "OK")
        self.assert_one_set(again.run_id)
        self.assert_consistent()


if __name__ == "__main__":
    unittest.main()
