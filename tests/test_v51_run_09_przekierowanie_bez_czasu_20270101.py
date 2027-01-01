"""V51-RUN-09: przekierowanie, na które próbie nie zostało czasu, nie jest wysyłane, więc nie liczy się jako zapytanie.

Przyczyna: HttpClient._send_once pobierał zapytanie z limitu przebiegu, a dopiero potem sprawdzał, czy próbie został czas na kolejny
skok. Gdy pierwszy skok odpowiedział tuż przed końcem limitu, runs.requests był o jeden większy od liczby pokwitowań. Dziennik
(sd-audit) czyta taką różnicę jako brak dowodów: retry_count nieznany, VERIFY_RETRY_EVIDENCE i ostrzeżenie zamiast INFO.

Oczekiwanie (zapisane przed poprawką; atrapa nadawcy, zegar z testu, bez sieci): liczba zapytań równa liczbie pokwitowań, także
po ponowieniu; próba kończy się TIMEOUT jak dotąd; skok, na który czas jest, działa bez zmian i mieści się w limicie próby.
"""
from __future__ import annotations

import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from gi_sources.adapter import Limits, Rights, SchedulePolicy, SourceAdapter  # noqa: E402
from gi_sources.audit_export import audit_events  # noqa: E402
from gi_sources.runner import run_source  # noqa: E402
from gi_sources.store import SourceStore  # noqa: E402
from gi_sources.transport import HttpClient, RequestBudget, TransportError, WireResponse  # noqa: E402

START = datetime(2026, 12, 17, 10, 0, tzinfo=timezone.utc)


class Slow:
    """Serwer: /a odsyła do /b po `first` sekundach, /b odpowiada od razu."""

    def __init__(self, *first: float) -> None:
        self.first, self.at, self.sent, self.limits = list(first), 0.0, [], []

    def __call__(self, url: str, _headers: object, timeout: float, _cap: int) -> WireResponse:
        self.sent.append(url.rpartition("/")[2])
        self.limits.append(timeout)
        if url.endswith("/a"):
            self.at += self.first.pop(0)
            return WireResponse(302, {"location": "https://a.gov.pl/b"}, b"")
        return WireResponse(200, {}, b"[]")

    def sleep(self, seconds: float) -> None:
        self.at += seconds


class Hop(unittest.TestCase):
    def get(self, server: Slow, **options: object) -> tuple[str, int, int]:
        receipts: list[object] = []
        budget = RequestBudget(6, 10 ** 6, max_retries=4)
        client = HttpClient(allowed_hosts=["a.gov.pl"], sender=server, sleeper=server.sleep, monotonic=lambda: server.at,
                            clock=lambda: server.at, observer=receipts.append, budget=budget, **options)
        try:
            outcome = "HTTP_%d" % client.get("https://a.gov.pl/a").status
        except TransportError as error:
            outcome = error.code
        return outcome, budget.requests, len(receipts)

    def test_a_hop_without_time_is_not_charged(self) -> None:
        # 19,5 s z 20 s minęło, a między zapytaniami musi być 1 s przerwy
        self.assertEqual(self.get(Slow(19.5), max_attempts=1), ("TIMEOUT", 1, 1))

    def test_the_retry_counts_only_what_was_sent(self) -> None:
        server = Slow(19.5, 1.0)
        self.assertEqual(self.get(server), ("HTTP_200", 3, 3))
        self.assertEqual(server.sent, ["a", "a", "b"])

    def test_a_hop_with_time_left_keeps_the_limit_of_the_attempt(self) -> None:
        server = Slow(15.0)
        self.assertEqual(self.get(server), ("HTTP_200", 2, 2))
        self.assertEqual(server.limits, [20.0, 4.0])


class Journal(unittest.TestCase):
    def test_the_run_has_complete_evidence(self) -> None:
        class Small(SourceAdapter):
            source_id, title, homepage, allowed_hosts = "src-a", "src-a", "https://a.gov.pl/", ("a.gov.pl",)
            rights = Rights("fixture", "Źródło src-a", "https://a.gov.pl/terms", "ALLOW")
            schedule = SchedulePolicy(interval_seconds=900, freshness_seconds=3600)
            limits = Limits(minimum_interval_seconds=1.0, timeout_seconds=20.0, max_requests_per_run=6)

            def run(self, ctx: object) -> None:
                ctx.get_json("https://a.gov.pl/a")

        server = Slow(19.5, 1.0)
        with TemporaryDirectory() as temp, SourceStore(Path(temp) / "s.sqlite3", data_nature="TEST_FIXTURE") as store:
            result = run_source(store, Small(), trigger="schedule", sender=server, now=lambda: START + timedelta(seconds=server.at),
                                sleeper=server.sleep, monotonic=lambda: server.at)
            event = audit_events(store)[0]
            run = store.runs("src-a", 1)[0]
        self.assertEqual((run["requests"], result.status), (3, "OK_NO_CHANGE"))
        self.assertEqual((event["retry_count"], event["severity"], event.get("next_action")), (1, "INFO", None))


if __name__ == "__main__":
    unittest.main()
