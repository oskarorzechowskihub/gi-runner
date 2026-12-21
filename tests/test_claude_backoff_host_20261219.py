"""Backoff źródła zwalniany, gdy inne źródło z tego samego hostu znów działa — regresje 19 XII 2026 (naturalny cykl).

Wydanie 19 XII (zamknięcie 19:45Z) miało dwie luki Sejmu: `sejm-proceedings` (ostatnia porażka 17:52Z, TIMEOUT, backoff
6 h do ~23:52Z) i `sejm-votings` (porażka 17:37Z, backoff do 19:40Z, przebieg dopiero 19:52Z). Host api.sejm.gov.pl
odpowiadał już od 18:07Z: `sejm-legislative-processes` i `sejm-eli-legal-acts` przeszły w cyklu 18:07Z, pomiar
18:24–18:27Z 30/30. Każde źródło liczy backoff osobno, więc sukces sąsiada niczego nie zmieniał. Historia 25 XI – 17 XII
(baza gen1739): 45 porażek transportowych źródeł Sejmu, po których inne źródło z tego hostu przeszło przed ich własnym
następnym przebiegiem (41 z 45 następnych przebiegów udanych, zwykle 1–6 h później); luka w chwili zamknięcia wydania
także 25.11, 27.11, 6.12 i 12.12.

Poprawka (gi_sources.runner.Scheduler.release_host_backoffs): pełny sukces (OK, OK_NO_CHANGE) źródła zwalnia backoff
innych włączonych źródeł z tym samym hostem, których ostatni przebieg zawiódł transportowo (FAILED_SOURCE_UNAVAILABLE)
przed tym sukcesem — są należne od razu, czyli w następnym cyklu. Najwyżej raz na serię porażek (zdarzenie
`source.backoff.released` w dzienniku), bez 429, Retry-After, błędów formatu i polityki; licznik porażek zostaje, więc
kolejna porażka wydłuża backoff jak dotąd. Kod wyjścia, statusy i powiadomienia bez zmian. Podsumowanie cyklu:
`backoff_released`.

Bez sieci: skryptowany nadawca, kontrolowany zegar.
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
sys.path.insert(0, str(ROOT / 'tests'))

from gi_sources.adapter import Limits, Rights, RunContext, SchedulePolicy, SourceAdapter  # noqa: E402
from gi_sources.runner import BACKOFF_RELEASE_ACTION, Scheduler  # noqa: E402
from gi_sources.store import Record, utc_text  # noqa: E402
from gi_sources.transport import WireResponse  # noqa: E402
from runner import cycle  # noqa: E402
from test_claude_review_sources_20261218 import StoreCase, reply  # noqa: E402

RIGHTS = Rights(ref="test", attribution="test", terms_url="https://example.gov.pl/", public_projection="ALLOW")
SEJM = "api.example-sejm.gov.pl"
OTHER = "api.example-other.gov.pl"


def feed(source_id: str, host: str = SEJM, interval: int = 3600) -> SourceAdapter:
    class Feed(SourceAdapter):
        """Jedno zapytanie na przebieg, jak listy Sejmu: lista pozycji zapisana jako rekordy."""
        title = source_id
        allowed_hosts = (host,)
        rights = RIGHTS
        schedule = SchedulePolicy(interval_seconds=interval, freshness_seconds=86400, partial_retry_seconds=300)
        limits = Limits(minimum_interval_seconds=0.0, max_requests_per_run=1)
        partial = False

        def run(self, ctx: RunContext) -> None:
            data, response = ctx.get_json("https://%s/%s" % (host, source_id))
            with ctx.unit():
                for item in data["items"]:
                    ctx.put_record(Record(canonical_id="test:%s:%s" % (source_id, item), record_type="test_item",
                                          source_id=source_id, source_record_id=str(item), payload={"id": item},
                                          response_sha256=response.sha256, title="Pozycja %s" % item))
            if self.partial:
                ctx.mark_partial("TIME_BUDGET")
    adapter = Feed()
    adapter.source_id = source_id
    return adapter


def timed_out(_url, _match):
    raise TimeoutError("read timed out")


class HostRecovery(StoreCase):
    def setUp(self) -> None:
        super().setUp()
        # jak 19 XII: posiedzenia co 3 h, głosowania co 30 min, procesy legislacyjne co 1 h — ten sam host
        self.adapters = {a.source_id: a for a in (
            feed("proceedings", interval=3 * 3600), feed("votings", interval=1800), feed("legislative", interval=3600),
            feed("elsewhere", host=OTHER, interval=3600))}
        self.scheduler = Scheduler(self.path, self.adapters, sender=self.source, now=self.clock.now,
                                   sleeper=self.clock.sleep, monotonic=self.clock.monotonic)
        self.scheduler.register(self.store)
        for source_id in self.adapters:
            self.source.on(r"/%s$" % source_id, reply({"items": [1]}))

    def go(self, source_id: str, *answers):
        if answers:
            self.source.on(r"/%s$" % source_id, *answers)
        return self.scheduler.run_one(self.store, source_id, "schedule")

    def fail_source(self, source_id: str):
        result = self.go(source_id, timed_out)
        self.assertEqual((result.status, result.error_code), ("FAILED_SOURCE_UNAVAILABLE", "TIMEOUT"))
        self.source.on(r"/%s$" % source_id, reply({"items": [1]}))
        return result

    def state(self, source_id: str) -> dict:
        return self.store.source_state(source_id)

    def releases(self) -> list[tuple[str, dict]]:
        rows = self.store.db.execute("SELECT subject, detail_json FROM event_log WHERE action=? AND status='OK' ORDER BY occurred_at",
                                     (BACKOFF_RELEASE_ACTION,))
        return [(subject, json.loads(detail)) for subject, detail in rows]

    def later(self, minutes: float) -> None:
        self.clock.advance(minutes * 60)

    # ------------------------------------------------------------------ odtworzenie 19 XII

    def test_a_sibling_success_on_the_same_host_makes_the_failed_source_due_in_the_next_cycle(self) -> None:
        for source_id in self.adapters:
            self.go(source_id)
        self.later(180)
        self.fail_source("proceedings")                                    # 17:52Z: TIMEOUT ×3
        backoff = self.state("proceedings")["backoff_until"]
        self.assertGreater(backoff, utc_text(self.clock.now() + timedelta(hours=2)))
        self.later(15)
        self.assertNotIn("proceedings", self.scheduler.due(self.store))
        self.assertEqual(self.go("legislative").status, "OK_NO_CHANGE")   # 18:07Z: host znów odpowiada
        # przed poprawką: posiedzenia czekały do końca backoffu (19 XII: do ~23:52Z, po zamknięciu wydania)
        self.assertIn("proceedings", self.scheduler.due(self.store))
        self.assertEqual([(s, d["by"], d["hosts"], d["error_code"]) for s, d in self.releases()],
                         [("proceedings", "legislative", [SEJM], "TIMEOUT")])
        self.assertIsNone(self.state("proceedings")["backoff_until"])
        self.assertEqual(self.state("proceedings")["consecutive_failures"], 1)   # seria porażek się liczy dalej
        self.later(15)                                              # 18:22Z: następny cykl
        result = [r for r in self.scheduler.run_due(self.store) if r.source_id == "proceedings"]
        self.assertEqual([r.status for r in result], ["OK_NO_CHANGE"])
        self.assertEqual((self.state("proceedings")["consecutive_failures"], self.state("proceedings")["backoff_until"]), (0, None))

    def test_votings_waiting_for_an_exponential_backoff_come_back_too(self) -> None:
        for source_id in self.adapters:
            self.go(source_id)
        self.later(30)
        for wait in (31, 61, 0):                                    # trzy porażki z rzędu, backoff 30 → 60 → 120 min
            self.fail_source("votings")
            self.later(wait)
        self.assertEqual(self.state("votings")["consecutive_failures"], 3)
        self.assertGreater(self.state("votings")["backoff_until"], utc_text(self.clock.now() + timedelta(minutes=100)))
        self.later(30)
        self.go("legislative")
        self.assertIn("votings", self.scheduler.due(self.store))
        self.later(15)
        self.assertEqual(self.go("votings").status, "OK_NO_CHANGE")

    # ------------------------------------------------------------------ granice

    def test_released_at_most_once_per_failure_streak(self) -> None:
        for source_id in self.adapters:
            self.go(source_id)
        self.later(60)
        self.fail_source("proceedings")
        self.later(15)
        self.go("legislative")
        self.later(15)
        self.fail_source("proceedings")                                    # zwolniona próba znowu zawodzi: własna awaria źródła
        self.assertEqual(self.state("proceedings")["consecutive_failures"], 2)
        backoff = self.state("proceedings")["backoff_until"]
        self.assertEqual(backoff, utc_text(self.clock.now() + timedelta(hours=6)))   # backoff liczony dalej, nie od nowa
        for _ in range(4):                                          # sąsiad przechodzi co 30 min — bez kolejnych zwolnień
            self.later(30)
            self.go("votings")
            self.assertNotIn("proceedings", self.scheduler.due(self.store))
        self.assertEqual(self.state("proceedings")["backoff_until"], backoff)
        self.assertEqual(len(self.releases()), 1)
        self.later(6 * 60)                                          # koniec backoffu, źródło wraca, seria się kończy
        self.assertEqual(self.go("proceedings").status, "OK_NO_CHANGE")
        self.later(60)
        self.fail_source("proceedings")                                    # nowa seria porażek
        self.later(15)
        self.go("votings")
        self.assertIn("proceedings", self.scheduler.due(self.store))
        self.assertEqual(len(self.releases()), 2)

    def test_another_host_is_not_evidence(self) -> None:
        for source_id in self.adapters:
            self.go(source_id)
        self.later(60)
        self.fail_source("elsewhere")
        self.later(15)
        self.go("legislative")
        self.assertNotIn("elsewhere", self.scheduler.due(self.store))
        self.assertEqual(self.releases(), [])

    def test_rate_limit_retry_after_format_and_policy_failures_keep_their_wait(self) -> None:
        for source_id in self.adapters:
            self.go(source_id)
        self.later(60)
        limited = self.go("proceedings", WireResponse(429, {"retry-after": "1800"}, b""))
        self.assertEqual(limited.status, "FAILED_RATE_LIMITED")
        told = self.go("votings", WireResponse(503, {"retry-after": "3600", "content-type": "text/html"}, b"busy"))
        self.assertEqual(told.status, "FAILED_SOURCE_UNAVAILABLE")
        self.assertEqual(json.loads(self.store.runs("votings", 1)[0]["notes_json"])["retry_after_seconds"], 3600)
        self.later(15)
        self.assertEqual(self.go("legislative").status, "OK_NO_CHANGE")
        due = self.scheduler.due(self.store)
        self.assertNotIn("proceedings", due)
        self.assertNotIn("votings", due)
        self.assertEqual(self.releases(), [])

    def test_a_format_failure_is_not_released(self) -> None:
        for source_id in self.adapters:
            self.go(source_id)
        self.later(60)
        bad = self.go("proceedings", WireResponse(200, {"content-type": "application/json"}, b"{not json"))
        self.assertEqual(bad.status, "FAILED_SOURCE_FORMAT")
        self.later(15)
        self.go("legislative")
        self.assertNotIn("proceedings", self.scheduler.due(self.store))

    def test_a_partial_sibling_does_not_release(self) -> None:
        for source_id in self.adapters:
            self.go(source_id)
        self.later(60)
        self.fail_source("proceedings")
        self.later(15)
        self.adapters["legislative"].partial = True                 # PARTIAL (np. TIME_BUDGET) to wolny host, nie dowód
        self.assertEqual(self.go("legislative").status, "PARTIAL")
        self.assertNotIn("proceedings", self.scheduler.due(self.store))

    def test_only_a_success_that_started_after_the_failure_counts(self) -> None:
        for source_id in self.adapters:
            self.go(source_id)
        before = utc_text(self.clock.now())
        self.later(60)
        self.fail_source("proceedings")
        # GI-I33: wywołanie wprost podaje odpowiedź hosta (answered_hosts), której dowodem jest przebieg sąsiada
        released = self.scheduler.release_host_backoffs(self.store, self.adapters["legislative"], before, answered_hosts=(SEJM,))
        self.assertEqual(released, [])
        self.assertEqual(self.scheduler.release_host_backoffs(self.store, self.adapters["legislative"], utc_text(self.clock.now()),
                                                              answered_hosts=(SEJM,)),
                         ["proceedings"])

    def test_a_disabled_source_stays_untouched(self) -> None:
        for source_id in self.adapters:
            self.go(source_id)
        self.later(60)
        self.fail_source("proceedings")
        self.store.configure_source("proceedings", enabled=False)
        backoff = self.state("proceedings")["backoff_until"]
        self.later(15)
        self.go("legislative")
        self.assertEqual(self.state("proceedings")["backoff_until"], backoff)

    def test_a_state_changed_meanwhile_wins(self) -> None:
        for source_id in self.adapters:
            self.go(source_id)
        self.later(60)
        self.fail_source("proceedings")
        self.assertFalse(self.store.release_backoff("proceedings", expected_backoff_until="2000-01-01T00:00:00Z",
                                                    now=utc_text(self.clock.now())))
        self.assertIsNotNone(self.state("proceedings")["backoff_until"])

    def test_an_error_while_releasing_never_changes_the_run_result(self) -> None:
        for source_id in self.adapters:
            self.go(source_id)
        self.later(60)
        self.fail_source("proceedings")
        self.later(15)
        with mock.patch.object(type(self.store), "release_backoff", side_effect=sqlite3.OperationalError("database is locked")):
            result = self.go("legislative")
        self.assertEqual(result.status, "OK_NO_CHANGE")
        errors = self.store.db.execute("SELECT subject, error_code FROM event_log WHERE action=? AND status='ERROR'",
                                       (BACKOFF_RELEASE_ACTION,)).fetchall()
        self.assertEqual([tuple(row) for row in errors], [("legislative", "OperationalError")])
        self.assertNotIn("proceedings", self.scheduler.due(self.store))

    # ------------------------------------------------------------------ podsumowanie cyklu

    def test_the_cycle_summary_names_released_sources(self) -> None:
        for source_id in self.adapters:
            self.go(source_id)
        self.later(60)
        self.fail_source("proceedings")
        self.fail_source("votings")
        self.later(15)
        since = utc_text(self.clock.now())
        self.go("legislative")
        self.assertEqual(cycle.backoff_released(self.path, since), {"proceedings": "legislative", "votings": "legislative"})
        self.later(15)
        self.assertEqual(cycle.backoff_released(self.path, utc_text(self.clock.now())), {})


class SummaryWithoutJournal(unittest.TestCase):
    def test_a_database_without_the_journal_gives_nothing(self) -> None:
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "empty.sqlite3"
            sqlite3.connect(path).close()
            self.assertEqual(cycle.backoff_released(path, "2026-12-19T00:00:00Z"), {})


if __name__ == "__main__":
    unittest.main()
