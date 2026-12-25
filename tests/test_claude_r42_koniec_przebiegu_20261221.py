"""V51 r42 GI-I09: zakończenie przebiegu zostawia zgodny wynik, stan źródła i dziennik — także po przerwaniu.

Przyczyna: run_source zamykał przebieg trzema osobnymi transakcjami — wynik (runs), stan źródła (source_state) i wpis
„source.run.finished” w dzienniku (event_log). Przerwanie między nimi (awaria zapisu, zabity proces) zostawiało przebieg
zapisany jako OK przy starym stanie źródła (last_success_at, next_due_at, licznik porażek) albo bez wpisu w dzienniku.
Przebieg przerwany w trakcie (RUNNING) następny start oznaczał INTERRUPTED w runs, ale dziennik nigdy nie dostawał
jego zakończenia: wynik i dziennik rozchodziły się na stałe.

Oczekiwanie (zapisane przed poprawką; dane fikcyjne, kontrolowany zegar, bez sieci):
- awaria w którymkolwiek kroku zamknięcia nie zostawia połowy: przebieg pozostaje RUNNING, stan źródła i dziennik bez
  zmian; wyjątek wychodzi do wywołującego, dzierżawa jest zwolniona;
- następny przebieg zamyka przerwany: runs = INTERRUPTED, dziennik dostaje jego zakończenie (INTERRUPTED) w tej samej
  transakcji; dalej zwykły przebieg;
- po wszystkim: każdy zakończony przebieg ma dokładnie jeden wpis zakończenia z tym samym statusem, stan źródła odpowiada
  ostatniemu przebiegowi.
"""
from __future__ import annotations

import json
import sqlite3
import sys
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import test_claude_review_sources_20261218 as review  # noqa: E402
from test_claude_backoff_host_20261219 import feed  # noqa: E402

SOURCE = "fikcyjna-lista"


class RunEnd(review.StoreCase):
    def setUp(self) -> None:
        super().setUp()
        self.adapter = feed(SOURCE)
        self.source.on(r"/" + SOURCE + "$", review.reply({"items": [1, 2]}))

    def finished_events(self) -> dict[str, list[str]]:
        found: dict[str, list[str]] = {}
        for row in self.store.db.execute("SELECT status, detail_json FROM event_log WHERE action='source.run.finished' AND subject=?",
                                         (SOURCE,)):
            found.setdefault(json.loads(row["detail_json"])["run_id"], []).append(row["status"])
        return found

    def runs(self) -> dict[str, str]:
        return {row["run_id"]: row["status"] for row in self.store.db.execute("SELECT run_id, status FROM runs WHERE source_id=?", (SOURCE,))}

    def state(self) -> dict:
        return dict(self.store.source_state(SOURCE) or {})

    def end_state(self) -> dict:
        """Pola stanu, które ustawia zakończenie przebiegu (start ustawia tylko last_attempt_at i last_run_id)."""
        state = self.state()
        return {k: state.get(k) for k in ("last_status", "last_success_at", "consecutive_failures", "next_due_at",
                                          "backoff_until", "last_change_at")}

    def assert_consistent(self) -> None:
        """Każdy zakończony przebieg: dokładnie jeden wpis zakończenia w dzienniku, z jego statusem; trwający: żadnego."""
        runs, events = self.runs(), self.finished_events()
        for run_id, status in runs.items():
            self.assertEqual(events.get(run_id, []), [] if status == "RUNNING" else [status], run_id)
        self.assertEqual(set(events) - set(runs), set())

    def interrupted_close(self, **patch) -> str:
        self.store.ensure_source(SOURCE, self.adapter.schedule.interval_seconds)
        before = self.end_state()
        with mock.patch.object(self.store, **patch):
            with self.assertRaises(sqlite3.OperationalError):
                self.run_adapter(self.adapter)
        (run_id, status), = self.runs().items()
        self.assertEqual(status, "RUNNING", "przebieg zapisany jako zakończony bez stanu źródła lub dziennika")
        self.assertEqual(self.end_state(), before)
        self.assertIsNone(self.store.lease("source:" + SOURCE))
        self.assert_consistent()
        return run_id


class FailureWhileClosing(RunEnd):
    def test_failure_while_saving_the_source_state(self) -> None:
        self.interrupted_close(attribute="update_state_after_run", side_effect=sqlite3.OperationalError("disk I/O error"))

    def test_failure_while_writing_the_end_to_the_journal(self) -> None:
        real = self.store.log_event

        def journal(**kwargs):
            if kwargs["action"] == "source.run.finished":
                raise sqlite3.OperationalError("disk I/O error")
            return real(**kwargs)
        self.interrupted_close(attribute="log_event", side_effect=journal)

    def test_next_run_closes_the_interrupted_one_once(self) -> None:
        old = self.interrupted_close(attribute="update_state_after_run", side_effect=sqlite3.OperationalError("disk I/O error"))
        self.clock.moment += timedelta(minutes=5)
        records = self.count("SELECT COUNT(*) FROM records WHERE source_id=?", SOURCE)
        result = self.run_adapter(self.adapter)
        # dane przerwanego przebiegu zostały zapisane (z jego run_id): wznowienie ich nie dubluje
        self.assertEqual(result.status, "OK_NO_CHANGE")
        self.assertEqual(self.count("SELECT COUNT(*) FROM records WHERE source_id=?", SOURCE), records)
        self.assertEqual(self.runs(), {old: "INTERRUPTED", result.run_id: "OK_NO_CHANGE"})
        self.assertEqual(self.finished_events(), {old: ["INTERRUPTED"], result.run_id: ["OK_NO_CHANGE"]})
        state = self.state()
        self.assertEqual((state["last_status"], state["last_run_id"], state["consecutive_failures"]),
                         ("OK_NO_CHANGE", result.run_id, 0))
        self.assertIsNotNone(state["last_success_at"])
        self.assert_consistent()


class NormalRunsStayConsistent(RunEnd):
    def test_ok_then_source_failure_then_ok(self) -> None:
        self.assertEqual(self.run_adapter(self.adapter).status, "OK")
        self.source.on(r"/" + SOURCE + "$", review.reply({"error": "x"}, status=503))
        self.clock.moment += timedelta(hours=2)
        self.assertTrue(self.run_adapter(self.adapter).status.startswith("FAILED"))
        self.assertEqual(self.state()["consecutive_failures"], 1)
        self.source.on(r"/" + SOURCE + "$", review.reply({"items": [1, 2, 3]}))
        self.clock.moment += timedelta(hours=6)
        self.assertEqual(self.run_adapter(self.adapter).status, "OK")
        self.assertEqual(len(self.runs()), 3)
        self.assert_consistent()


if __name__ == "__main__":
    unittest.main()
