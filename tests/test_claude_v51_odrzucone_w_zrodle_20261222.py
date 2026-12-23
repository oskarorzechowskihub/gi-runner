"""Liczba odrzuconych rekordów przy źródle w odpowiedzi API — regresja 22 XII 2026.

source_block() podawał przy źródle samo pokrycie PARTIAL. Ekran „Skąd są te dane” nie mógł więc odróżnić rekordów, których GI
nie przyjęło, od reszty odłożonej na kolejny przebieg, a przy pełnym przebiegu z odrzuconymi nie było śladu wcale.
Każdy test pada na 657c90d. Bez sieci, źródło-atrapa."""
from __future__ import annotations

import sys
import unittest
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from gi_sources.adapter import SchemaError
from gi_sources.api import PREFIX, Api
from gi_sources.runner import run_source
from test_claude_v51_newsroom_20261220 import NOW, Base


class RejectedInTheSourceBlock(Base):
    SOURCES = ("src-a", "src-b")

    def run_with(self, minutes: int, rejected: int, *, partial: bool = False, error: Exception | None = None,
                 source_id: str = "src-a") -> str:
        adapter = self.adapters[source_id]

        def fetch(ctx) -> None:
            for number in range(rejected):
                ctx.reject("lista[%d]" % number, "FIELD_TYPE")
            if partial:
                ctx.mark_partial("REQUEST_BUDGET")
            if error:
                raise error

        adapter.run = fetch
        return run_source(self.store, adapter, trigger="manual", now=lambda: NOW + timedelta(minutes=minutes)).status

    def block(self, source_id: str = "src-a") -> dict:
        status, body = Api(self.path, self.adapters, now=lambda: NOW + timedelta(hours=1)).get(PREFIX + "/status", {})
        self.assertEqual(status, 200, body)
        block, row = (next(one for one in part if one["source_id"] == source_id) for part in (body["sources"], body["data"]["sources"]))
        # Tabela źródeł w Centrum mówi to samo co „Skąd są te dane”, także po nieudanej próbie z własną liczbą.
        self.assertEqual(row["last_success_rejected"], block["last_success_rejected"])
        return block

    def test_the_number_belongs_to_the_last_successful_run(self) -> None:
        self.assertEqual(self.run_with(1, 3, partial=True), "PARTIAL")
        block = self.block()
        self.assertEqual((block["coverage"], block["last_success_rejected"]), ("PARTIAL", 3))
        # Nieudana próba nie zmienia danych na ekranie, więc nie zmienia też liczby przy ostatnim udanym pobraniu.
        self.assertEqual(self.run_with(2, 1, error=SchemaError("ROOT_TYPE", "lista")), "FAILED_SOURCE_FORMAT")
        block = self.block()
        self.assertEqual((block["freshness"], block["last_success_rejected"]), ("UNAVAILABLE", 3))
        self.assertEqual(self.run_with(3, 0), "OK_NO_CHANGE")
        self.assertEqual((self.block()["coverage"], self.block()["last_success_rejected"]), ("FULL", 0))

    def test_a_partial_run_without_rejections_says_zero(self) -> None:
        self.run_with(1, 0, partial=True)
        self.assertEqual((self.block()["coverage"], self.block()["last_success_rejected"]), ("PARTIAL", 0))

    def test_a_complete_run_may_reject_as_well(self) -> None:
        self.run_with(1, 2)
        self.assertEqual((self.block()["coverage"], self.block()["last_success_rejected"]), ("FULL", 2))

    def test_no_kept_run_is_unknown_not_zero(self) -> None:
        self.assertIsNone(self.block()["last_success_rejected"])                    # stan źródła jest, przebiegu w bazie nie ma

    def test_an_older_kept_run_does_not_speak_for_a_removed_one(self) -> None:
        # Retencja usuwa stary przebieg PARTIAL, a wcześniejszy pełny zostawia: jego zero dotyczy innych danych niż te na ekranie.
        self.run_with(1, 0)
        self.run_with(2, 7, partial=True)
        self.run_with(3, 0, error=SchemaError("ROOT_TYPE", "lista"))
        self.assertEqual(self.block()["last_success_rejected"], 7)
        self.store.db.execute("DELETE FROM runs WHERE status='PARTIAL'")
        self.assertEqual((self.block()["coverage"], self.block()["last_success_rejected"]), ("PARTIAL", None))

    def test_runs_ending_in_the_same_second_keep_their_numbers(self) -> None:
        self.run_with(1, 3)
        self.run_with(1, 5, source_id="src-b")
        for earlier in self.SOURCES:                          # to, który zaczął wcześniej, nie decyduje o liczbie drugiego
            self.store.db.execute("UPDATE runs SET started_at=CASE source_id WHEN ? THEN ? ELSE finished_at END",
                                  (earlier, "2026-12-17T19:00:00Z"))
            self.assertEqual([self.block(source_id)["last_success_rejected"] for source_id in self.SOURCES], [3, 5], earlier)
        # Nieudana próba zakończona w tej samej sekundzie co ostatni udany przebieg też nie podaje swojej liczby.
        self.store.db.execute("UPDATE runs SET started_at=?", ("2026-12-17T19:00:00Z",))
        self.assertEqual(self.run_with(1, 1, error=SchemaError("ROOT_TYPE", "lista")), "FAILED_SOURCE_FORMAT")
        self.assertEqual(self.block()["last_success_rejected"], 3)


if __name__ == "__main__":
    unittest.main()
