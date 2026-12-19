"""Odrzucone rekordy widoczne w podsumowaniu cyklu — regresje 19 XII 2026.

Przebieg źródła, który odrzuca rekordy (ctx.reject: brak daty, zły odsyłacz, zmiana schematu u źródła), kończy się OK
albo OK_NO_CHANGE: odrzucenie nie jest porażką i nie zmienia statusu. Liczba i kody odrzuceń były tylko w bazie
(runs.rejected, runs.notes_json → rejections). Podsumowanie cyklu (wiersz w logu i `summary` w meta) pokazywało liczniki
records_new/observations_new, porażki (`failed`, #28), przesunięcia (`deferred`, #43) i PARTIAL (`partial`, #44) — ale
nie odrzucenia. Źródło, które po zmianie formatu odrzuca każdy wiersz, wyglądało w logu jak dzień bez nowości;
osłonę ALL_ROWS_REJECTED ma tylko adapter GOV.UK. W chmurze nie było więc żadnego miejsca, w którym taka cicha utrata
danych byłaby widoczna (pakiet GI_PAKIET nie ma briefu z needs_verification).

Poprawka: `summary.rejected` = {źródło: {rejected, seen, codes}} — liczby z liczników przebiegu (RunResult.counters),
kody z notatek przebiegu (tylko odczyt, do 25 odrzuceń na przebieg). Tylko kody i liczby (logi publiczne): bez `where`,
bo to identyfikatory rekordów. Exit, `failed` i statusy bez zmian; błąd odczytu notatek nie zmienia wyniku cyklu
(zostają same liczby i `rejected_detail_error`).

Bez sieci.
"""
from __future__ import annotations

import contextlib
import io
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

from gi_sources.adapters.governments import GovUkPressReleases  # noqa: E402
from gi_sources.runner import RunResult  # noqa: E402
from gi_sources.store import SourceStore, utc_text  # noqa: E402
from runner import cycle  # noqa: E402
import test_claude_retry_allowance_20261218 as allowance  # noqa: E402
import test_claude_review_sources_20261218 as review  # noqa: E402
from test_dbstore import Base  # noqa: E402
from test_claude_review_sources_20261218 import reply  # noqa: E402


def counters(seen=0, new=0, rejected=0):
    return {'records_seen': seen, 'records_new': new, 'records_revised': 0, 'records_unchanged': seen - new,
            'observations_new': 0, 'observations_revised': 0, 'rejected': rejected, 'requests': 1, 'bytes_fetched': 100}


class RejectionsFromRealRuns(review.F11GovUkTimestamps):
    """Prawdziwy adapter i prawdziwy zapis przebiegu: odrzucone wiersze trafiają do liczników i notatek przebiegu,
    a rejection_codes czyta z nich same kody."""

    def test_a_run_with_rejected_rows_gives_counts_and_codes_only(self) -> None:
        rows = self.rows(["2026-11-25T07:19:35Z", "yesterday", "2026-11-25T06:00:00Z"])
        rows[2]["link"] = "https://example.invalid/elsewhere"
        self.source.on(r"/api/search\.json\?", reply({"results": rows, "total": 3}))
        result = self.run_adapter(GovUkPressReleases())
        self.assertEqual((result.status, result.counters["records_seen"], result.counters["rejected"]), ("OK", 1, 2))
        codes = cycle.rejection_codes(self.path, [("govuk-press-releases", result.run_id)])
        self.assertEqual(codes, {"govuk-press-releases": {"DATE": 1, "LINK": 1}})
        self.assertNotIn("results[", repr(codes))                 # `where` (pozycja/identyfikator) zostaje w bazie


# testy klasy bazowej należą do test_claude_review_sources_20261218 — tu tylko jej przypadek (bez podwójnego uruchomienia)
for _name in [name for name in vars(review.F11GovUkTimestamps) if name.startswith("test_")]:
    setattr(RejectionsFromRealRuns, _name, None)


class RejectionNotes(unittest.TestCase):
    """rejection_codes na prawdziwym schemacie SourceStore: odporność na brak przebiegu i zły zapis notatek."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "store.sqlite3"

    def finished(self, source_id: str, run_id: str, notes) -> None:
        store = SourceStore(self.path, data_nature="TEST_FIXTURE")
        try:
            now = utc_text(datetime(2026, 12, 19, 16, 0, tzinfo=timezone.utc))
            store.ensure_source(source_id, 1800)
            store.start_run(run_id=run_id, source_id=source_id, trigger="schedule", correlation_id="c", now=now,
                            app_version="t", parser_version="t")
            store.finish_run(run_id, now=now, status="OK_NO_CHANGE", duration_ms=900, counters={"rejected": 3},
                             error_code=None, error_detail=None, notes=notes)
        finally:
            store.close()

    def test_codes_are_counted_per_source(self) -> None:
        self.finished("ecb-press", "r1", {"rejections": [{"where": "item[0]", "code": "DATE"},
                                                          {"where": "item[1]", "code": "DATE"},
                                                          {"where": "item[2]", "code": "IDENTITY"}]})
        self.assertEqual(cycle.rejection_codes(self.path, [("ecb-press", "r1")]), {"ecb-press": {"DATE": 2, "IDENTITY": 1}})

    def test_missing_run_or_odd_notes_give_no_codes(self) -> None:
        self.finished("nbp-gold-price", "r2", ["nie", "słownik"])
        self.finished("who-hale", "r3", {"rejections": ["tekst", {"where": "x"}, {"code": ""}]})
        self.assertEqual(cycle.rejection_codes(self.path, [("nbp-gold-price", "r2"), ("who-hale", "r3"),
                                                           ("sejm-proceedings", "brak")]), {})

    def test_a_store_without_runs_gives_no_codes(self) -> None:
        import sqlite3
        sqlite3.connect(self.path).close()
        self.assertEqual(cycle.rejection_codes(self.path, [("ecb-press", "r1")]), {})


class CycleReportsRejected(Base):
    run_cycle = allowance.CycleSummary.run_cycle          # ten sam cykl z prawdziwym wyjściem `run --due`

    def test_rejections_are_named_but_change_nothing_else(self) -> None:
        results = [RunResult('fed-press-releases', 'OK_NO_CHANGE', 'r1', None, counters(rejected=20), 400),
                   RunResult('sejm-votings', 'OK', 'r2', None, counters(seen=5, new=5, rejected=1), 900),
                   RunResult('nbp-gold-price', 'OK_NO_CHANGE', 'r3', None, counters(seen=2), 5)]
        with contextlib.redirect_stdout(io.StringIO()):
            code, summary = self.run_cycle(results, 0)
        # przed poprawką: brak klucza — przebieg z samymi odrzuceniami wyglądał jak OK_NO_CHANGE bez nowości
        self.assertEqual(summary['rejected'], {'fed-press-releases': {'rejected': 20, 'seen': 0},
                                               'sejm-votings': {'rejected': 1, 'seen': 5}})
        self.assertEqual(code, 0)
        self.assertNotIn('failed', summary)
        self.assertEqual(summary['statuses'], {'OK_NO_CHANGE': 2, 'OK': 1})
        self.assertNotIn('rejected_detail_error', summary)

    def test_a_cycle_without_rejections_has_no_key(self) -> None:
        with contextlib.redirect_stdout(io.StringIO()):
            _code, summary = self.run_cycle([RunResult('sejm-votings', 'OK_NO_CHANGE', 'r1', None, counters(seen=3), 5),
                                             RunResult('gus-dbw-indicators', 'SKIPPED_REQUEST_WINDOW')], 1)
        self.assertNotIn('rejected', summary)

    def test_a_failure_next_to_rejections_still_fails_the_cycle(self) -> None:
        results = [RunResult('sejm-votings', 'FAILED_SOURCE_UNAVAILABLE', 'r1', 'TIMEOUT', counters(), 130000),
                   RunResult('govuk-press-releases', 'PARTIAL', 'r2', None, counters(rejected=2), 900)]
        with contextlib.redirect_stdout(io.StringIO()):
            code, summary = self.run_cycle(results, 1)
        self.assertEqual(code, 1)
        self.assertEqual(summary['failed'], {'sejm-votings': 'TIMEOUT'})
        self.assertEqual(summary['rejected'], {'govuk-press-releases': {'rejected': 2, 'seen': 0}})

    def test_a_broken_notes_read_keeps_the_counts_and_the_cycle_result(self) -> None:
        results = [RunResult('fed-press-releases', 'OK_NO_CHANGE', 'r1', None, counters(rejected=4), 400)]
        with mock.patch.object(cycle, 'rejection_codes', side_effect=RuntimeError('x')), \
                contextlib.redirect_stdout(io.StringIO()):
            code, summary = self.run_cycle(results, 0)
        self.assertEqual(code, 0)
        self.assertEqual(summary['rejected'], {'fed-press-releases': {'rejected': 4, 'seen': 0}})
        self.assertEqual(summary['rejected_detail_error'], 'RuntimeError')

    def test_odd_counters_do_not_hide_the_failure_detail(self) -> None:
        results = [RunResult('sejm-votings', 'FAILED_SOURCE_UNAVAILABLE', 'r1', 'TIMEOUT', counters(), 130000),
                   RunResult('fed-press-releases', 'OK_NO_CHANGE', 'r2', None, {**counters(), 'rejected': 'dużo'}, 400)]
        with mock.patch.object(cycle, 'failure_detail', return_value={'sejm-votings': {'last_attempts': []}}), \
                contextlib.redirect_stdout(io.StringIO()):
            code, summary = self.run_cycle(results, 1)
        self.assertEqual(code, 1)
        self.assertEqual(summary['failed_detail'], {'sejm-votings': {'last_attempts': []}})
        self.assertEqual(summary['rejected_detail_error'], 'ValueError')
        self.assertNotIn('stdout_bytes', summary)


if __name__ == "__main__":
    unittest.main()
