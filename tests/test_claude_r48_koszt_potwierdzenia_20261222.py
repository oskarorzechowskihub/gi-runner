"""R48 (wydajność, 22 XII 2026): pytanie o potwierdzenie pobrania nie czyta całej historii pobrań źródła.

`SourceStore.receipt_bound` (GI-057) mówi, czy źródło ma potwierdzenie pobrania o danym skrócie najpóźniej w chwili `until`.
Redakcja pyta o to dla każdego zdarzenia, prawie zawsze o świeży skrót, a indeks (source_id, requested_at) był czytany od
najstarszego potwierdzenia. Pomiar na syntetycznie powiększonej kopii bazy (344 MB, 4×): 531 pytań zajmowało 0,84 s z 1,03 s
budowy pakietu i koszt rósł z każdym cyklem, także bez zmian u źródła.
Test liczy kroki maszyny SQLite, nie czas, więc nie zależy od szybkości komputera.
python -m unittest tests.test_claude_r48_koszt_potwierdzenia_20261222 -v"""
from __future__ import annotations

import hashlib
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from gi_sources.store import SourceStore

START = datetime(2026, 1, 1, tzinfo=timezone.utc)
SOURCE, OTHER = "fixture-source", "fixture-other"


def at(hour: int) -> str:
    return (START + timedelta(hours=hour)).strftime("%Y-%m-%dT%H:%M:%SZ")


def digest(name: object) -> str:
    return hashlib.sha256(str(name).encode("utf-8")).hexdigest()


class ReceiptCost(unittest.TestCase):
    def setUp(self) -> None:
        directory = Path(tempfile.mkdtemp(prefix="gi-r48-"))
        self.addCleanup(shutil.rmtree, directory, True)
        self.store = SourceStore(directory / "gi.sqlite3", data_nature="TEST_FIXTURE")
        self.addCleanup(self.store.close)

    def fetched(self, rows: list[tuple[str, str, int]]) -> None:
        with self.store.unit():
            for source, sha, hour in rows:
                self.store.record_fetch(run_id="r", source_id=source, url="https://fixture.invalid/", requested_at=at(hour), attempt=1,
                                        status=200, outcome="OK", byte_length=1, elapsed_ms=1, response_sha256=sha, etag=None,
                                        last_modified=None)

    def steps(self, sha: str, until: str) -> int:
        """Ile razy SQLite zgłosił postęp podczas jednego pytania; rośnie z liczbą przeczytanych wierszy."""
        calls: list[int] = []
        self.store.db.set_progress_handler(lambda: calls.append(1), 1)
        try:
            self.assertTrue(self.store.receipt_bound(SOURCE, sha, until))
        finally:
            self.store.db.set_progress_handler(None, 0)
        return len(calls)

    def test_a_recent_digest_costs_the_same_after_a_long_history(self) -> None:
        self.fetched([(SOURCE, digest(hour), hour) for hour in range(10)])
        short = self.steps(digest(9), at(9))
        self.fetched([(SOURCE, digest(hour), hour) for hour in range(10, 2000)])
        self.assertLessEqual(self.steps(digest(1999), at(1999)), short + 5)
        self.assertLessEqual(self.steps(digest(1000), at(1000)), short + 5, "odczyt na dawną chwilę zaczyna się od niej")

    def test_the_answer_is_the_same_as_reading_every_receipt(self) -> None:
        rows = [(SOURCE, digest(hour % 7), hour) for hour in range(40)] + [(OTHER, digest("other"), 5), (SOURCE, digest("late"), 39),
                (SOURCE, digest("same hour"), 12), (SOURCE, digest("once"), 0)]
        self.fetched(rows)
        for sha in {row[1] for row in rows} | {digest("never")}:
            for source in (SOURCE, OTHER):
                for hour in (-1, 0, 5, 11, 12, 38, 39, 60):
                    expected = any(row[0] == source and row[1] == sha and row[2] <= hour for row in rows)
                    self.assertIs(self.store.receipt_bound(source, sha, at(hour)), expected, (source, sha[:6], hour))


if __name__ == "__main__":
    unittest.main()
