"""Jeden zawieszony szczegół procesu legislacyjnego nie wywraca źródła — regresje 19 XII 2026.

Porażki cyklu 19 XII 09:22Z (gen1891) i 12:46Z (gen1905): sejm-legislative-processes FAILED_SOURCE_UNAVAILABLE
TIMEOUT; w obu ostatnie zapytania przebiegu to lista zmian 200 po 2,9–3,9 s, a potem trzy TIMEOUT-y 20/40/60 s na
pierwszym szczególe procesu (najnowsza zmiana idzie pierwsza). Jeden wyjątek kończył cały przebieg: pozostałe procesy
czekały, kursor modifiedSince stał, druki (_prints) nie były pobierane, a następny przebieg zaczynał od tego samego
szczegółu — ta sama porażka i ten sam e-mail co godzinę (po backoffie). Głosowania miały na to odkładanie pozycji,
procesy nie.

Poprawka: szczegół, którego serwer nie oddaje (błąd transportu inny niż budżet przebiegu lub limit zapytań), jest
odkładany z licznikiem prób i rosnącą przerwą (15 min, 30 min, 1 h... do 6 h), osobno od kursora; przebieg idzie dalej.
Po max_detail_attempts porażkach — rezygnacja zgłoszona jako odrzucenie (GIVEN_UP), aż proces zmieni się ponownie.
Awaria nie jest ukrywana: padnięcie listy to nadal FAILED, a gdy w przebiegu padły co najmniej dwa różne szczegóły i
żaden nie odpowiedział — źródło też FAILED (to nie jedna zła pozycja, tylko szczegóły w ogóle).

Bez sieci: skryptowany nadawca, kontrolowany zegar.
"""
from __future__ import annotations

import json
import re
import socket
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

from gi_sources.adapters.sejm import SejmLegislation  # noqa: E402
from gi_sources.runner import run_source  # noqa: E402
from gi_sources.transport import WireResponse  # noqa: E402
from test_claude_review_sources_20261218 import SEJM, SejmCase, reply  # noqa: E402

SOURCE = "sejm-legislative-processes"
LIST = SEJM + r"/term10/processes\?modifiedSince=([^&]+)&limit=200&offset=(\d+)$"
DETAIL = SEJM + r"/term10/processes/([0-9A-Za-z-]+)$"


def process(number: str, mark: str) -> dict:
    return {"number": number, "title": "Rządowy projekt ustawy nr %s" % number, "changeDate": mark,
            "documentType": "projekt ustawy", "processStartDate": "2026-11-20", "documentDate": "2026-11-20"}


class ProcessDetails(SejmCase):
    """Lista zmian: trzy procesy; najnowszy (A) ma szczegół, którego serwer nie oddaje."""

    def setUp(self) -> None:
        super().setUp()
        self.marks = {"100": "2026-11-25T08:50:00", "99": "2026-11-25T08:40:00", "98": "2026-11-25T08:30:00"}
        self.hanging: set[str] = {"100"}
        self.source.on(LIST, self.listing)
        self.source.on(DETAIL, self.detail)
        self.source.on(SEJM + r"/term10/prints$", reply([]))

    def listing(self, _url, match):
        since = match.group(1)
        return reply([{"number": number, "changeDate": mark} for number, mark in sorted(self.marks.items())
                      if mark >= since])

    def detail(self, _url, match):
        number = match.group(1)
        return reply(process(number, self.marks[number]))

    def sender(self, url, headers, timeout_seconds, max_response_bytes, **kwargs):
        found = re.search(DETAIL, url)
        if found and found.group(1) in self.hanging:            # serwer nie oddaje: klient czeka swój limit
            self.source.calls.append(url)
            self.clock.advance(timeout_seconds)
            raise socket.timeout("timed out")
        return self.source(url, headers, timeout_seconds, max_response_bytes, **kwargs)

    def test_a_detail_older_than_the_listing_is_asked_for_again(self) -> None:
        """V51 R36: świeża lista, szczegół z nieaktualnej kopii: prawdziwa zmiana nie ginie pod znacznikiem z listy."""
        self.hanging = set()
        old = {"100": ["2026-11-25T08:20:00"]}
        fresh = self.detail

        def stale(url, match):
            marks = old.get(match.group(1))
            return reply(dict(process(match.group(1), marks[0]), title="Dawny tytuł")) if marks else fresh(url, match)
        self.source.on(DETAIL, stale)
        self.assertEqual(self.run_once().status, "PARTIAL")
        kept = self.store.record("sejm:10:process:100")
        self.assertEqual((kept["title"], kept["payload"]["source_change_local"]), ("Dawny tytuł", "2026-11-25T08:20:00"))
        self.assertEqual(self.store.checkpoint(SOURCE, "deferred_details")["100"]["error"], "DETAIL_OLDER_THAN_LIST")
        old.clear()
        self.clock.advance(1800)
        self.assertEqual(self.run_once().status, "OK")
        kept = self.store.record("sejm:10:process:100")
        self.assertEqual((kept["title"], kept["payload"]["source_change_local"]), ("Rządowy projekt ustawy nr 100", self.marks["100"]))
        self.assertEqual(self.store.checkpoint(SOURCE, "deferred_details"), {})

    def test_a_detail_that_stays_older_is_given_up_and_not_fetched_again(self) -> None:
        self.hanging, self.marks = set(), {"100": self.marks["100"]}
        self.source.on(DETAIL, lambda _url, match: reply(process(match.group(1), "2026-11-25T08:20:00")))
        statuses = []
        for _ in range(60):
            statuses.append(self.run_once().status)
            self.clock.advance(900)
        fetched = sum(1 for call in self.source.calls if re.search(DETAIL, call if isinstance(call, str) else call[0]))
        self.assertEqual((fetched, statuses.count("PARTIAL")), (SejmLegislation.max_detail_attempts,) * 2)
        self.assertIn(statuses[-1], ("OK", "OK_NO_CHANGE"))
        self.assertEqual(self.store.record("sejm:10:process:100")["payload"]["source_change_local"], "2026-11-25T08:20:00")

    def test_only_a_complete_earlier_time_marks_a_detail_as_older(self) -> None:
        """Pusta chwila zmiany, sama data albo ułamek sekundy tylko na liście to nie starszy szczegół: znacznik daje lista."""
        self.hanging = set()
        for mark, own in (("2026-11-25T08:50:00", ""), ("2026-11-25T09:20:00", "2026-11-25"), ("2026-11-25T09:50:00.123", "2026-11-25T09:50:00")):
            with self.subTest(own=own):
                self.marks = {"100": mark}
                self.source.on(DETAIL, lambda _url, match, own=own: reply(process(match.group(1), own)))
                self.assertIn(self.run_once().status, ("OK", "OK_NO_CHANGE"))
                self.assertEqual(self.store.record("sejm:10:process:100")["payload"]["source_change_local"], mark)
                self.clock.advance(1800)

    def run_once(self):
        return run_source(self.store, SejmLegislation(), trigger="schedule", sender=self.sender, now=self.clock.now,
                          sleeper=self.clock.sleep, monotonic=self.clock.monotonic)

    def stored(self) -> list[str]:
        rows = self.store.db.execute("SELECT source_record_id FROM records WHERE record_type='sejm_process' "
                                     "ORDER BY source_record_id").fetchall()
        return [row[0] for row in rows]

    def deferred(self) -> dict:
        return self.store.checkpoint(SOURCE, "deferred_details") or {}

    def last_notes(self) -> dict:
        return json.loads(self.store.runs(SOURCE, 1)[0]["notes_json"] or "{}")

    def detail_hits(self, number: str) -> int:
        return len(self.source.urls(r"/term10/processes/%s$" % number))

    # ------------------------------------------------------------------ odtworzenie 12:46Z

    def test_one_hanging_detail_no_longer_fails_the_source(self) -> None:
        result = self.run_once()
        # przed poprawką: FAILED_SOURCE_UNAVAILABLE / TIMEOUT, nic nie zapisane, kursor stoi
        self.assertEqual(result.status, "PARTIAL", result)
        self.assertEqual(self.stored(), ["10/98", "10/99"])                  # pozostałe procesy nie czekają
        self.assertEqual(self.detail_hits("100"), 3)                         # trzy próby 20/40/60 s, nie więcej
        entry = self.deferred()["100"]
        self.assertEqual((entry["attempts"], entry["error"], entry["mark"]), (1, "TIMEOUT", self.marks["100"]))
        self.assertIsNotNone(self.store.checkpoint(SOURCE, "modified_since"))   # kursor idzie dalej
        self.assertIsNotNone(self.store.checkpoint(SOURCE, "prints_fetched_at"))  # druki pobrane
        notes = self.last_notes()
        self.assertEqual(notes["partial_reason"], "PROCESS_DETAILS_DEFERRED")
        self.assertEqual(notes["details_deferred"], [{"process": "100", "error": "TIMEOUT", "attempt": 1}])

    def test_the_deferred_detail_is_fetched_when_due_even_after_the_cursor_moved(self) -> None:
        self.run_once()
        self.clock.advance(300)                       # ponowienie po PARTIAL: szczegół jeszcze czeka (15 min)
        waiting = self.run_once()
        self.assertEqual(self.detail_hits("100"), 3)
        self.assertEqual(self.last_notes().get("details_deferred_waiting"), 1)
        self.assertNotEqual(waiting.status, "PARTIAL")  # czekanie to nie nowa porażka: bez ponowienia co 5 min
        self.hanging.clear()                          # serwer znów oddaje szczegół
        self.clock.advance(900)
        result = self.run_once()
        self.assertEqual(result.status, "OK", result)
        self.assertEqual(self.stored(), ["10/100", "10/98", "10/99"])
        self.assertEqual(self.deferred(), {})
        # lista po przesunięciu kursora już nie zawiera procesu 100 — pobrany z listy odłożonych
        self.assertEqual(self.detail_hits("100"), 4)

    def test_a_detail_that_never_answers_is_given_up_and_reported_then_back_on_change(self) -> None:
        statuses = []
        for _ in range(12):
            statuses.append(self.run_once().status)
            self.clock.advance(6 * 3600)
        self.assertFalse([status for status in statuses if status.startswith("FAILED")], statuses)
        self.assertEqual(self.detail_hits("100"), 3 * SejmLegislation.max_detail_attempts)   # potem ani jednej próby
        self.assertIn("TIMEOUT:GIVEN_UP", " ".join(run["notes_json"] or "" for run in self.store.runs(SOURCE, 12)))
        # rezygnacja dotyczy tej wersji procesu: kolejna zmiana daje mu nową szansę
        self.hanging.clear()
        self.marks["100"] = "2026-11-28T09:00:00"
        self.run_once()
        self.assertIn("10/100", self.stored())
        self.assertEqual(self.deferred(), {})

    # ------------------------------------------------------------------ awaria nie jest ukrywana

    def test_listing_failure_still_fails_the_source(self) -> None:
        self.hanging.clear()
        self.source.on(LIST, WireResponse(502, {}, b"Bad Gateway"))
        result = self.run_once()
        self.assertEqual((result.status, result.error_code), ("FAILED_SOURCE_UNAVAILABLE", "UPSTREAM_UNAVAILABLE"))

    def test_details_failing_as_a_whole_still_fail_the_source_and_keep_the_deferrals(self) -> None:
        self.hanging.clear()
        self.source.on(DETAIL, WireResponse(502, {}, b"Bad Gateway"))      # bramka: 502 dla każdego szczegółu
        result = self.run_once()
        self.assertEqual((result.status, result.error_code), ("FAILED_SOURCE_UNAVAILABLE", "UPSTREAM_UNAVAILABLE"))
        self.assertEqual(sorted(self.deferred()), ["100", "98", "99"])
        self.assertEqual(self.stored(), [])
        self.assertIsNone(self.store.checkpoint(SOURCE, "modified_since"))

    def test_rate_limit_on_a_detail_still_ends_the_run_and_defers_nothing(self) -> None:
        self.hanging.clear()
        self.source.on(SEJM + r"/term10/processes/100$", WireResponse(429, {"retry-after": "3600"}, b""))
        result = self.run_once()
        self.assertEqual(result.status, "FAILED_RATE_LIMITED")
        self.assertEqual(self.deferred(), {})

    def test_two_hanging_details_use_up_the_run_time_and_fail_honestly(self) -> None:
        # dwa szczegóły po ~2 min (3 próby 20/40/60 s) — budżet czasu przebiegu (240 s) się kończy, nic nie odpowiedziało
        self.hanging.add("99")
        result = self.run_once()
        self.assertEqual((result.status, result.error_code), ("FAILED_SOURCE_UNAVAILABLE", "TIMEOUT"))
        self.assertEqual(sorted(self.deferred()), ["100", "99"])
        # następny przebieg nie zaczyna od tych samych szczegółów: proces 98 idzie pierwszy
        self.clock.advance(3600)
        self.hanging.clear()
        self.run_once()
        detail_calls = [url for url in self.source.calls if re.search(DETAIL, url)]
        self.assertTrue(detail_calls[6].endswith("/processes/98"), detail_calls)


if __name__ == "__main__":
    unittest.main()
