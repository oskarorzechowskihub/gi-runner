"""Źródło PARTIAL widoczne w podsumowaniu cyklu: które, dlaczego, ile odłożono — regresje 19 XII 2026.

Podsumowanie cyklu (wiersz w logu i `summary` w meta) nazywało źródła tylko przy porażce (`failed`, #28) i przesunięciu
(`deferred`, #43). PARTIAL był tylko liczbą w `statuses` — np. cykl 18 XII 16:52Z: {"PARTIAL": 1, "OK_NO_CHANGE": 1}
bez źródła i powodu. Po #41 (PARTIAL TIME_BUDGET: źródło nadrabia w kolejnych cyklach) i #42 (szczegół procesu
odłożony zamiast porażki źródła) to PARTIAL niesie informację, czy poprawki działają: bez niej skuteczności nie da się
potwierdzić na przebiegach produkcyjnych, a rezygnacja z pobrania szczegółu (GIVEN_UP) nie byłaby nigdzie widoczna.

Poprawka: `summary.partial` = {źródło: {reason, time_budget_seconds?, details_deferred?, details_given_up?}} z notatek
przebiegu (runs.notes_json, tylko odczyt). Tylko kody i liczby (logi publiczne). PARTIAL dalej nie jest porażką: exit
i `failed` bez zmian; błąd odczytu notatek nie zmienia wyniku cyklu (zostaje sam kod).

Bez sieci.
"""
from __future__ import annotations

import contextlib
import io
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

from gi_sources.runner import RunResult  # noqa: E402
from gi_sources.store import SourceStore, utc_text  # noqa: E402
from runner import cycle  # noqa: E402
import test_claude_retry_allowance_20261218 as allowance  # noqa: E402
from gi_sources.adapters.sejm import SejmLegislation  # noqa: E402
import test_claude_process_defer_20261219 as defer  # noqa: E402
from test_dbstore import Base  # noqa: E402

SOURCE = defer.SOURCE


class PartialFromRealRuns(defer.ProcessDetails):
    """Prawdziwy adapter procesów legislacyjnych i prawdziwy zapis notatek przebiegu (jak w produkcji po #42)."""

    def detail_of(self, result) -> dict:
        self.assertEqual(result.status, "PARTIAL", result)
        return cycle.partial_detail(self.path, [(SOURCE, result.run_id, result.error_code or "PARTIAL")])

    def test_a_deferred_detail_is_named_with_its_reason_and_count(self) -> None:
        detail = self.detail_of(self.run_once())
        self.assertEqual(detail, {SOURCE: {"reason": "PROCESS_DETAILS_DEFERRED", "details_deferred": 1}})

    def test_giving_up_a_detail_is_visible(self) -> None:
        for _ in range(SejmLegislation.max_detail_attempts - 1):
            self.run_once()
            self.clock.advance(6 * 3600)
        detail = self.detail_of(self.run_once())
        self.assertEqual(detail[SOURCE]["details_given_up"], 1)
        self.assertEqual(detail[SOURCE]["reason"], "PROCESS_DETAILS_DEFERRED")

    def test_only_codes_and_numbers_reach_the_public_log(self) -> None:
        detail = self.detail_of(self.run_once())
        self.assertNotIn("100", repr(detail))                  # numer procesu, tytuły i adresy zostają w bazie


# testy klasy bazowej należą do test_claude_process_defer_20261219 — tu tylko jej przypadek (bez podwójnego uruchomienia)
for _name in [name for name in vars(defer.ProcessDetails) if name.startswith("test_")]:
    setattr(PartialFromRealRuns, _name, None)


class PartialNotes(unittest.TestCase):
    """partial_detail na prawdziwym schemacie SourceStore: TIME_BUDGET (#41) i odporność na brak lub zły zapis notatek."""

    def setUp(self) -> None:
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "store.sqlite3"

    def finished(self, source_id: str, run_id: str, notes) -> None:
        store = SourceStore(self.path, data_nature="TEST_FIXTURE")
        try:
            now = utc_text(datetime(2026, 12, 19, 13, 0, tzinfo=timezone.utc))
            store.ensure_source(source_id, 1800)
            store.start_run(run_id=run_id, source_id=source_id, trigger="schedule", correlation_id="c", now=now,
                            app_version="t", parser_version="t")
            store.finish_run(run_id, now=now, status="PARTIAL", duration_ms=240000, counters={}, error_code=None,
                             error_detail=None, notes=notes)
        finally:
            store.close()

    def test_time_budget_partial_names_the_budget(self) -> None:
        self.finished("sejm-votings", "r1", {"partial_reason": "TIME_BUDGET", "time_budget_seconds": 240})
        self.assertEqual(cycle.partial_detail(self.path, [("sejm-votings", "r1", "PARTIAL")]),
                         {"sejm-votings": {"reason": "TIME_BUDGET", "time_budget_seconds": 240}})

    def test_missing_run_or_odd_notes_keep_the_code(self) -> None:
        self.finished("nbp-gold-price", "r2", ["nie", "słownik"])
        detail = cycle.partial_detail(self.path, [("nbp-gold-price", "r2", "REQUEST_BUDGET_EXHAUSTED"),
                                                  ("sejm-proceedings", "brak", "PARTIAL")])
        self.assertEqual(detail, {"nbp-gold-price": {"reason": "REQUEST_BUDGET_EXHAUSTED"},
                                  "sejm-proceedings": {"reason": "PARTIAL"}})


class CycleReportsPartial(Base):
    run_cycle = allowance.CycleSummary.run_cycle          # ten sam cykl z prawdziwym wyjściem `run --due`
    counters = staticmethod(allowance.CycleSummary.counters)

    def test_partial_sources_are_named_but_not_failures(self) -> None:
        results = [RunResult('sejm-votings', 'PARTIAL', 'r1', 'TIME_BUDGET_EXHAUSTED', self.counters(records_new=2), 250000),
                   RunResult('nbp-gold-price', 'OK_NO_CHANGE', 'r2', None, self.counters(), 5)]
        with contextlib.redirect_stdout(io.StringIO()):
            code, summary = self.run_cycle(results, 0)
        # przed poprawką: tylko {"PARTIAL": 1} w statuses, bez źródła i powodu
        self.assertEqual(summary['partial'], {'sejm-votings': {'reason': 'TIME_BUDGET_EXHAUSTED'}})
        self.assertEqual(code, 0)
        self.assertNotIn('failed', summary)
        self.assertNotIn('partial_detail_error', summary)

    def test_a_clean_cycle_has_no_partial_key(self) -> None:
        with contextlib.redirect_stdout(io.StringIO()):
            _code, summary = self.run_cycle([RunResult('sejm-votings', 'OK_NO_CHANGE', 'r1', None, self.counters(), 5)], 0)
        self.assertNotIn('partial', summary)

    def test_a_failure_next_to_partial_still_fails_the_cycle(self) -> None:
        results = [RunResult('sejm-votings', 'FAILED_SOURCE_UNAVAILABLE', 'r1', 'TIMEOUT', self.counters(), 130000),
                   RunResult('sejm-legislative-processes', 'PARTIAL', 'r2', None, self.counters(records_new=5), 90000)]
        with contextlib.redirect_stdout(io.StringIO()):
            code, summary = self.run_cycle(results, 1)
        self.assertEqual(code, 1)
        self.assertEqual(summary['failed'], {'sejm-votings': 'TIMEOUT'})
        self.assertEqual(summary['partial'], {'sejm-legislative-processes': {'reason': 'PARTIAL'}})


if __name__ == "__main__":
    unittest.main()
