"""Nazwy źródeł zakończonych OK / OK_NO_CHANGE w podsumowaniu cyklu — regresje 19 XII 2026.

Podsumowanie cyklu (wiersz w logu i `summary` w meta) nazywało źródła tylko przy porażce (`failed`, #28), przesunięciu
(`deferred`, #43), PARTIAL (`partial`, #44) i odrzuceniach (`rejected`, #48). Przebiegi bez wady były wyłącznie liczbą
(`sources`, `statuses`). Kontrole po scaleniu opierały się więc na nieobecności źródła, która nie odróżnia poprawnego
przebiegu od takiego, który się w cyklu nie odbył:
- cykl 16:52Z (run 50513598398): 7 źródeł, OK 1 i OK_NO_CHANGE 6 — nie dało się potwierdzić z nazwy, że
  sejm-legislative-processes po trzech porażkach i backoffie przebiegł pierwszy raz na kodzie #42;
- #49 (Federal Register) i #51 (Bank Światowy) sprawdzane brakiem źródła w `rejected` — ten sam brak daje cykl, w którym
  źródło nie było należne.

Poprawka: `summary.ok` = {źródło: status} dla OK i OK_NO_CHANGE (same identyfikatory źródeł i statusy, jak pozostałe pola;
bez treści rekordów). Exit, `statuses`, `failed`, `partial`, `deferred` i `rejected` bez zmian; brak przebiegów bez wady =
brak klucza.

Bez sieci.
"""
from __future__ import annotations

import contextlib
import io
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

from gi_sources.runner import DEFERRED_STATUS, RunResult  # noqa: E402
import test_claude_retry_allowance_20261218 as allowance  # noqa: E402
from test_dbstore import Base  # noqa: E402
from test_claude_cycle_rejected_20261219 import counters  # noqa: E402


class CycleNamesCleanRuns(Base):
    run_cycle = allowance.CycleSummary.run_cycle          # prawdziwy cycle.main z wyjściem `run --due`

    def test_clean_runs_are_named_with_their_status(self) -> None:
        results = [RunResult('noaa-swpc-geomagnetic', 'OK', 'r1', None, counters(seen=4, new=1), 300),
                   RunResult('sejm-legislative-processes', 'OK_NO_CHANGE', 'r2', None, counters(seen=20), 2900),
                   RunResult('worldbank-projects', 'OK_NO_CHANGE', 'r3', None, counters(seen=41), 800)]
        with contextlib.redirect_stdout(io.StringIO()):
            code, summary = self.run_cycle(results, 0)
        # przed poprawką: tylko sources 3 i statuses {OK: 1, OK_NO_CHANGE: 2} — bez nazw
        self.assertEqual(summary['ok'], {'noaa-swpc-geomagnetic': 'OK', 'sejm-legislative-processes': 'OK_NO_CHANGE',
                                         'worldbank-projects': 'OK_NO_CHANGE'})
        self.assertEqual(code, 0)
        self.assertEqual((summary['sources'], summary['statuses']), (3, {'OK': 1, 'OK_NO_CHANGE': 2}))
        self.assertNotIn('failed', summary)

    def test_failed_partial_and_deferred_stay_out_of_ok(self) -> None:
        results = [RunResult('sejm-votings', 'FAILED_SOURCE_UNAVAILABLE', 'r1', 'TIMEOUT', counters(), 130000),
                   RunResult('sejm-legislative-processes', 'PARTIAL', 'r2', 'PROCESS_DETAILS_DEFERRED', counters(seen=3), 9000),
                   RunResult('who-hale', DEFERRED_STATUS),
                   RunResult('ecb-press', 'OK_NO_CHANGE', 'r4', None, counters(seen=2), 400)]
        with contextlib.redirect_stdout(io.StringIO()):
            code, summary = self.run_cycle(results, 1)
        self.assertEqual(code, 1)                           # prawdziwa porażka nadal daje exit 1 (decyzja właściciela)
        self.assertEqual(summary['ok'], {'ecb-press': 'OK_NO_CHANGE'})
        self.assertEqual(summary['failed'], {'sejm-votings': 'TIMEOUT'})
        self.assertEqual(summary['deferred'], ['who-hale'])
        self.assertIn('sejm-legislative-processes', summary['partial'])
        # każde źródło cyklu jest nazwane dokładnie raz w jednym z pól
        named = [*summary['ok'], *summary['failed'], *summary['partial'], *summary['deferred']]
        self.assertEqual(sorted(named), sorted(x.source_id for x in results))

    def test_a_cycle_without_clean_runs_has_no_key(self) -> None:
        with contextlib.redirect_stdout(io.StringIO()):
            _code, summary = self.run_cycle([RunResult('sejm-votings', 'FAILED_SOURCE_UNAVAILABLE', 'r1', 'TIMEOUT',
                                                       counters(), 130000)], 1)
        self.assertNotIn('ok', summary)

    def test_an_empty_cycle_has_no_key(self) -> None:
        with contextlib.redirect_stdout(io.StringIO()):
            code, summary = self.run_cycle([], 0)
        self.assertEqual((code, summary['sources']), (0, 0))
        self.assertNotIn('ok', summary)


if __name__ == "__main__":
    unittest.main()
