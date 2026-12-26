"""Regressions of the gi_sources review of 2026-12-18 (F1-F11), ported from the GI app.

Each test failed on 51aeb72 and passes with the fix. Self-contained: a scripted sender, a controllable clock and small
synthetic API answers (shapes as the adapters read them; no real source data). No network.
"""
from __future__ import annotations

import json
import re
import shutil
import sqlite3
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import unquote

from gi_sources.adapters.eli import EliLegalActs
from gi_sources.adapters.governments import FederalRegisterDocuments, GovUkPressReleases
from gi_sources.adapters.gus_dbw import GusDbwIndicators
from gi_sources.adapters.sejm import SejmInterpellations, SejmVotings
from gi_sources.adapters.worldbank import economies
from gi_sources.briefing import build_brief, render_markdown
from gi_sources.portal_export import write_export
from gi_sources.runner import run_source
from gi_sources.store import Record, SourceStore, utc_text
from gi_sources.transport import WireResponse

START = datetime(2026, 11, 25, 8, 0, 0, tzinfo=timezone.utc)   # 09:00 in Warsaw


def reply(data, status: int = 200, headers: dict | None = None) -> WireResponse:
    body = data if isinstance(data, bytes) else json.dumps(data, ensure_ascii=False).encode("utf-8")
    return WireResponse(status, {"content-type": "application/json", **(headers or {})}, body)


class Clock:
    def __init__(self, start: datetime = START) -> None:
        self.moment, self.mono = start, 1000.0

    def now(self) -> datetime:
        return self.moment

    def monotonic(self) -> float:
        return self.mono

    def sleep(self, seconds: float) -> None:
        self.advance(seconds)

    def advance(self, seconds: float) -> None:
        self.moment += timedelta(seconds=seconds)
        self.mono += seconds


class FakeSource:
    """A scripted sender. Each route has a queue of answers; the last one repeats. Newer routes win."""

    def __init__(self, clock: Clock) -> None:
        self.clock, self.routes, self.calls = clock, [], []

    def on(self, pattern: str, *answers) -> "FakeSource":
        self.routes.insert(0, (re.compile(pattern), list(answers)))
        return self

    def urls(self, pattern: str = "") -> list[str]:
        return [url for url in self.calls if re.search(pattern, url)]

    def __call__(self, url, headers, timeout_seconds, max_response_bytes, **_ignored) -> WireResponse:
        self.calls.append(url)
        self.clock.advance(0.05)
        for pattern, answers in self.routes:
            match = pattern.search(url)
            if not match:
                continue
            answer = answers.pop(0) if len(answers) > 1 else answers[0]
            if callable(answer) and not isinstance(answer, WireResponse):
                answer = answer(url, match)
            return answer
        raise AssertionError("unscripted URL: " + url)


class StoreCase(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = Path(tempfile.mkdtemp(prefix="gi-runner-review-"))
        self.addCleanup(shutil.rmtree, self.directory, True)
        self.path = self.directory / "store.sqlite3"
        self.clock = Clock()
        self.source = FakeSource(self.clock)
        self.store = SourceStore(self.path, data_nature="TEST_FIXTURE")
        self.addCleanup(lambda: self.store.close())

    def run_adapter(self, adapter, **kwargs):
        return run_source(self.store, adapter, trigger="manual", sender=self.source, now=self.clock.now,
                          sleeper=self.clock.sleep, monotonic=self.clock.monotonic, **kwargs)

    def count(self, sql: str, *params) -> int:
        return self.store.db.execute(sql, params).fetchone()[0]

    def notes(self, source_id: str, runs: int = 1) -> str:
        return " ".join(run["notes_json"] or "" for run in self.store.runs(source_id, runs))

    def now_text(self) -> str:
        return utc_text(self.clock.now())


# ------------------------------------------------------------------ GUS DBW (F1, F2): illustrative numbers

PRESENTATIONS = {
    95: {"nazwa": "[%]", "nazwa-sposob-prezentacji": "relacja; szereg niewyrównany; nie dotyczy", "oznaczenie-jednostki": "%"},
    243: {"nazwa": "[zł]", "nazwa-sposob-prezentacji": "wartość; szereg niewyrównany; nie dotyczy", "oznaczenie-jednostki": "zł"},
    184: {"nazwa": "analogiczny okres roku poprzedniego=100; ujęcie nominalne [-]",
          "nazwa-sposob-prezentacji": "analogiczny okres roku poprzedniego=100; ujęcie nominalne; szereg niewyrównany; nie dotyczy",
          "oznaczenie-jednostki": "bezwymiarowy"},
}
VARIABLES = {875: ("Stopa bezrobocia rejestrowanego", 143, "Polska, województwa, powiaty"),
             376: ("Przeciętne miesięczne wynagrodzenie brutto w sektorze przedsiębiorstw", 16, "Polska - dane miesięczne i kwartalne")}
POLSKA = 33617
DATA_SECTION = r"/variable/variable-data-section\?id-zmienna=(\d+)&id-przekroj=(\d+)&id-rok=(\d+)&id-okres=(\d+)"
PRESENTATION = r"/dictionaries/way-of-presentation\?.*miara==(\d+)"


def dbw_row(variable: int, section: int, presentation: int, value, period: int, year: int = 2026) -> dict:
    return {"rownumber": 1, "id-zmienna": variable, "id-przekroj": section, "id-wymiar-1": 10 if section == 143 else 2,
            "id-pozycja-1": POLSKA, "id-okres": period, "id-sposob-prezentacji-miara": presentation, "id-daty": year,
            "id-brak-wartosci": 253, "id-tajnosci": 43, "id-flaga": 36, "wartosc": value, "precyzja": 2}


class DbwCase(StoreCase):
    """A scripted DBW: monthly data for January 2025 .. ``last_month`` of 2026."""

    last_month = 9

    def setUp(self) -> None:
        super().setUp()
        periods = [{"id-okres": 246 + month, "symbol": "M%02d" % month} for month in range(1, 13)] + \
                  [{"id-okres": 270 + quarter, "symbol": "Q%d" % quarter} for quarter in range(1, 5)]

        def meta(_url, match):
            variable = int(match.group(1))
            name, section, section_name = VARIABLES[variable]
            return reply({"id-zmienna": variable, "nazwa": name, "pojecia": [{"definicja": "<p>Definicja.</p>"}],
                          "przekroje": [{"id-przekroj": section, "nazwa-przekroj": section_name, "nazwa-czestotliwosc": "Miesiąc",
                                         "aktualizacja-ostatnia": "2026-10-23", "aktualizacja-kolejna": "2026-11-25"}]})

        def positions(_url, match):
            section = int(match.group(1))
            return reply([{"id-przekroj": section, "id-wymiar": 10 if section == 143 else 2, "nazwa-wymiar": "Polska",
                           "id-pozycja": POLSKA, "nazwa-pozycja": "POLSKA"}])

        self.source.on(r"/dictionaries/periods-dictionary", reply({"page-count": 1, "data": periods}))
        self.source.on(r"/variable/variable-meta\?id-zmiennej=(\d+)", meta)
        self.source.on(r"/variable/variable-section-position\?id-przekroj=(\d+)", positions)
        self.source.on(PRESENTATION, self.presentation)
        self.source.on(DATA_SECTION, self.data)

    @staticmethod
    def presentation(_url, match):
        number = int(match.group(1))
        return reply({"data": [{"id-sposob-prezentacji-miara": number, **PRESENTATIONS[number]}]})

    def data(self, _url, match):
        variable, section, year, period = (int(group) for group in match.groups())
        if year < 2025 or (year == 2026 and period - 246 > self.last_month):
            return WireResponse(404, {}, b"")
        if variable == 875:
            rows = [dbw_row(875, 143, 95, 5.8, period, year)]
        else:
            rows = [dbw_row(376, 16, 243, 9405.19, period, year), dbw_row(376, 16, 184, 106.1, period, year)]
        return reply({"page-number": 0, "page-size": 5000, "page-count": 0, "data": rows})

    def complete(self, adapter):
        result = None
        for _ in range(6):
            result = self.run_adapter(adapter)
            if result.status in ("OK", "OK_NO_CHANGE"):
                break
            self.clock.advance(1200)
        return result


class F1RolledBackUnit(DbwCase):
    def test_a_rolled_back_unit_leaves_no_change_row_and_no_counter(self) -> None:
        adapter = GusDbwIndicators()
        self.assertIn(self.complete(adapter).status, ("OK", "OK_NO_CHANGE"))
        self.last_month = 10
        self.clock.advance(12 * 3600)

        def data(url, match):
            variable, _section, year, period = (int(group) for group in match.groups())
            if variable == 376 and year == 2026 and period == 246 + 10:    # October wages: a valid row, then a doubled measure
                return reply({"page-number": 0, "page-count": 0, "data": [
                    dbw_row(376, 16, 243, 9500.01, period, year), dbw_row(376, 16, 184, 106.5, period, year),
                    dbw_row(376, 16, 184, 106.6, period, year)]})
            return self.data(url, match)

        self.source.on(DATA_SECTION, data)
        result = self.run_adapter(adapter)
        self.assertIn("AMBIGUOUS_ROW", self.notes(adapter.source_id))                  # the October wage unit rolled back
        new_rows = [change for change in self.store.changes(limit=500)
                    if change["run_id"] == result.run_id and change["kind"] == "OBSERVATION_NEW"]
        self.assertEqual([change["entity_id"] for change in new_rows], ["gus:dbw:875:143:95"])   # no phantom wage value
        self.assertEqual(result.counters["observations_new"], 1)
        self.assertEqual(self.count("SELECT COUNT(*) FROM observations WHERE period='2026-10'"), 1)


class F2NoNetworkInsideTheWriteTransaction(DbwCase):
    def test_presentation_lookups_run_without_the_write_lock(self) -> None:
        seen = []

        def presentation(url, match):
            other = sqlite3.connect(self.path, timeout=0.2, isolation_level=None)
            try:
                other.execute("BEGIN IMMEDIATE")
                other.execute("ROLLBACK")
                free = True
            except sqlite3.OperationalError:
                free = False
            finally:
                other.close()
            seen.append((self.store.db.in_transaction, free))
            return self.presentation(url, match)

        self.source.on(PRESENTATION, presentation)
        self.run_adapter(GusDbwIndicators())
        self.assertTrue(seen)
        self.assertEqual(set(seen), {(False, True)})

    def test_every_request_keeps_its_receipt_when_a_period_fails(self) -> None:
        self.source.on(PRESENTATION, WireResponse(503, {}, b"busy"))
        result = self.run_adapter(GusDbwIndicators())
        self.assertEqual(result.status, "FAILED_SOURCE_UNAVAILABLE")
        self.assertGreater(len(self.source.urls("way-of-presentation")), 0)
        self.assertEqual(self.count("SELECT COUNT(*) FROM fetch_receipts"), len(self.source.calls))   # the rolling quota sees all
        self.assertEqual(self.count("SELECT COUNT(*) FROM observations"), 0)


# ------------------------------------------------------------------ Sejm (F3, F4, F9)

SEJM = r"api\.sejm\.gov\.pl/sejm"


def voting(sitting: int, number: int) -> dict:
    return {"sitting": sitting, "votingNumber": number, "sittingDay": 1, "date": "2026-11-21T10:%02d:00" % (number % 60),
            "kind": "ELECTRONIC", "title": "Posiedzenie testowe", "topic": "Głosowanie %d" % number, "yes": 1, "no": 0,
            "abstain": 0, "present": 1, "notParticipating": 0, "totalVoted": 1, "majorityType": "SIMPLE_MAJORITY",
            "majorityVotes": 1, "votes": [{"MP": 1, "vote": "YES", "firstName": "Jan", "lastName": "Testowy", "club": "K1"}]}


class SejmCase(StoreCase):
    def setUp(self) -> None:
        super().setUp()
        self.source.on(SEJM + r"/term$", reply([{"num": 10, "current": True, "from": "2023-11-13"}]))


class F3F9SejmVoteQueue(SejmCase):
    """The votings listing is already known (no sitting to refresh): only the detail queue is worked."""

    def setUp(self) -> None:
        super().setUp()
        self.source.on(SEJM + r"/term10/votings$", reply([{"proceeding": 69, "date": "2026-11-21", "votingsNum": 3}]))
        self.source.on(SEJM + r"/term10/votings/(\d+)/(\d+)$", self.detail)
        self.queue([[69, 20], [69, 19], [69, 18]])

    @staticmethod
    def detail(_url, match):
        return reply(voting(int(match.group(1)), int(match.group(2))))

    def queue(self, pending) -> None:
        self.store.set_checkpoint("sejm-votings", "day_counts", {"69|2026-11-21": 3}, self.now_text())
        self.store.set_checkpoint("sejm-votings", "pending_details", pending, self.now_text())

    def sheets(self) -> int:
        return self.count("SELECT COUNT(*) FROM records WHERE record_type='sejm_voting_votes'")

    def test_a_detail_that_keeps_failing_is_parked_then_given_up(self) -> None:
        for answer, failing in ((WireResponse(403, {}, b"Forbidden"), 20), (WireResponse(500, {}, b"error"), 40)):
            with self.subTest(status=answer.status):
                sheets = self.sheets()
                self.queue([[69, failing], [69, failing - 1], [69, failing - 2]])
                self.source.on(SEJM + r"/term10/votings/69/%d$" % failing, answer)
                statuses = []
                for _ in range(4):
                    statuses.append(self.run_adapter(SejmVotings()).status)
                    self.clock.advance(300)
                self.assertFalse([status for status in statuses if status.startswith("FAILED")], statuses)
                self.assertEqual(self.sheets() - sheets, 2)                             # the other votings are not blocked
                self.assertEqual(self.store.checkpoint("sejm-votings", "pending_details"), [])
                self.assertEqual(self.store.checkpoint("sejm-votings", "detail_failures"), {})
                hits = len(self.source.urls(r"/votings/69/%d$" % failing))
                self.assertLessEqual(hits, 3 * SejmVotings.limits.max_attempts)         # three runs at most, then given up
                self.assertIn("GIVEN_UP", self.notes("sejm-votings", 4))
                self.assertIn("details_parked", self.notes("sejm-votings", 4))

    def test_a_200_without_an_object_is_rejected_and_removed(self) -> None:
        self.source.on(SEJM + r"/term10/votings/69/20$", WireResponse(200, {"content-type": "application/json"}, b"null"))
        self.assertEqual(self.run_adapter(SejmVotings()).status, "OK")
        self.assertEqual(self.sheets(), 2)
        self.assertEqual(len(self.source.urls(r"/votings/69/20$")), 1)
        self.assertIn("ROOT_TYPE", self.notes("sejm-votings"))
        self.assertEqual(self.store.checkpoint("sejm-votings", "pending_details"), [])

    def test_rate_limit_still_ends_the_run_and_keeps_the_entry_first(self) -> None:
        self.source.on(SEJM + r"/term10/votings/69/20$", WireResponse(429, {"retry-after": "3600"}, b""))
        result = self.run_adapter(SejmVotings())
        self.assertEqual(result.status, "FAILED_RATE_LIMITED")
        self.assertEqual(self.store.checkpoint("sejm-votings", "pending_details")[0], [69, 20])
        self.assertIsNone(self.store.checkpoint("sejm-votings", "detail_failures"))

    def test_f9_a_fetch_votes_request_made_during_a_detail_fetch_is_kept(self) -> None:
        self.queue([[69, 19]])
        state = {"done": False}

        def detail(url, match):
            if not state["done"]:                                    # "pobierz głosy" for 67/5 is queued meanwhile
                state["done"] = True
                with SourceStore(self.path) as other:
                    wanted = other.checkpoint("sejm-votings", "priority_details") or []
                    other.set_checkpoint("sejm-votings", "priority_details", ([[67, 5]] + wanted)[:20], self.now_text())
            return self.detail(url, match)

        self.source.on(SEJM + r"/term10/votings/(\d+)/(\d+)$", detail)
        self.run_adapter(SejmVotings())
        self.assertEqual(len(self.source.urls(r"/votings/67/5$")), 1)
        self.assertEqual(self.store.checkpoint("sejm-votings", "priority_details"), [])


def interpellation(number: int, modified: str) -> dict:
    return {"num": number, "title": "Interpelacja %d" % number, "lastModified": modified, "receiptDate": "2026-11-20",
            "sentDate": "2026-11-21", "from": ["1"], "to": ["minister"]}


class F4InterpellationsCursor(SejmCase):
    def setUp(self) -> None:
        super().setUp()
        self.items = [interpellation(1, "2026-11-22T10:00:00"), interpellation(2, "2026-11-23T15:55:53"),
                      interpellation(3, "2026-11-23T15:55:54")]

        def server(url, _match):
            query = dict(part.split("=", 1) for part in url.split("?", 1)[1].split("&"))
            chosen = sorted((item for item in self.items if item["lastModified"] >= unquote(query["modifiedSince"])),
                            key=lambda item: item["lastModified"])
            start = int(query["offset"])
            return reply(chosen[start: start + int(query["limit"])])

        self.source.on(SEJM + r"/term10/interpellations\?", server)

    def cursor(self) -> str:
        return self.store.checkpoint("sejm-interpellations", "modified_since")

    def test_a_future_mark_does_not_move_the_cursor_past_real_changes(self) -> None:
        self.items[2]["lastModified"] = "2062-11-23T15:55:54"                       # one item with a year typo
        self.run_adapter(SejmInterpellations())
        self.assertEqual(self.cursor(), "2026-11-23T15:55:53")
        self.assertIn("CURSOR_VALUE", self.notes("sejm-interpellations"))
        self.items.append(interpellation(30001, "2026-11-25T10:00:00"))
        self.clock.advance(6 * 3600)                                                # 15:00 in Warsaw: the change is in the past
        self.run_adapter(SejmInterpellations())
        self.assertIsNotNone(self.store.record("sejm:10:interpellation:30001"))
        self.assertEqual(self.cursor(), "2026-11-25T10:00:00")

    def test_a_malformed_mark_never_reaches_the_next_url(self) -> None:
        self.items[2]["lastModified"] = "2026-11-24 08:00:00"
        self.run_adapter(SejmInterpellations())
        self.assertEqual(self.cursor(), "2026-11-23T15:55:53")
        for _ in range(2):
            self.clock.advance(6 * 3600)
            self.assertNotEqual(self.run_adapter(SejmInterpellations()).status, "FAILED_BLOCKED_BY_POLICY")
        self.assertFalse([url for url in self.source.urls(r"/interpellations\?") if " " in url or "%20" in url])

    def test_a_cursor_stored_before_validation_is_reset(self) -> None:
        self.store.set_checkpoint("sejm-interpellations", "modified_since", "2062-11-23T15:55:54", self.now_text())
        result = self.run_adapter(SejmInterpellations())
        self.assertEqual(result.counters["records_new"], 3)
        self.assertIn("modifiedSince=2026-11-20T09:00:00", self.source.urls(r"/interpellations\?")[0])
        self.assertIn("cursor_reset", self.notes("sejm-interpellations"))


# ------------------------------------------------------------------ ELI change feed (F5)

class F5EliChangeFeedResumes(StoreCase):
    TOTAL = 900
    # an old act nobody tracks: valid, counted as out of scope, nothing stored
    ITEM = {"ELI": "DU/2020/100", "address": "WDU20200000100", "title": "Ustawa testowa", "promulgation": "2020-01-10"}

    def setUp(self) -> None:
        super().setUp()
        self.source.on(r"/eli/acts/search\?", reply({"count": 0, "items": [], "offset": 0, "totalCount": 0}))

        def feed(url, _match):
            offset = int(re.search(r"offset=(\d+)", url).group(1))
            limit = int(re.search(r"limit=(\d+)", url).group(1))
            items = [dict(self.ITEM) for _ in range(offset, min(offset + limit, self.TOTAL))]
            return reply({"count": len(items), "items": items, "offset": offset, "totalCount": self.TOTAL})

        self.source.on(r"/eli/changes/acts\?", feed)

    def offsets(self, start: int) -> list[int]:
        return [int(re.search(r"offset=(\d+)", url).group(1)) for url in self.source.calls[start:] if "/changes/acts" in url]

    def test_an_unfinished_pass_continues_where_the_budget_stopped_it(self) -> None:
        first = self.run_adapter(EliLegalActs())
        self.assertEqual(first.status, "PARTIAL")
        stopped = self.store.checkpoint("sejm-eli-legal-acts", "changes_pass")
        self.assertGreater(stopped["offset"], 0)
        self.assertIsNone(self.store.checkpoint("sejm-eli-legal-acts", "changes_since"))
        self.clock.advance(600)
        calls = len(self.source.calls)
        second = self.run_adapter(EliLegalActs())
        self.assertIn(second.status, ("OK", "OK_NO_CHANGE"))
        self.assertEqual(self.offsets(calls)[0], stopped["offset"])                  # not offset 0 again
        self.assertEqual(max(self.offsets(calls)), self.TOTAL - EliLegalActs.change_page_size)
        self.assertEqual(self.store.checkpoint("sejm-eli-legal-acts", "changes_since"), stopped["pass_started"])
        self.assertIsNone(self.store.checkpoint("sejm-eli-legal-acts", "changes_pass"))

    def test_a_pass_the_floor_overtook_restarts_with_a_noted_gap(self) -> None:
        self.store.set_checkpoint("sejm-eli-legal-acts", "changes_pass", {"pass_since": "2026-11-10T09:00:00",
                                  "pass_started": "2026-11-11T09:00:00", "offset": 100}, self.now_text())
        self.run_adapter(EliLegalActs())
        self.assertEqual(self.offsets(0)[0], 0)
        self.assertRegex(self.source.urls("/changes/acts")[0], r"since=2026-11-22T09:00:\d\d&")   # the 3-day floor
        notes = self.notes("sejm-eli-legal-acts")
        self.assertIn('"changes_gap"', notes)
        self.assertIn("2026-11-10T09:00:00", notes)


# ------------------------------------------------------------------ Federal Register (F6) and the source lease (F8)

class F6FederalRegisterResumes(StoreCase):
    def setUp(self) -> None:
        super().setUp()
        days = ["2026-11-25"] * 200 + ["2026-11-24"] * 250 + ["2026-11-23"] * 200    # 650 documents, newest first
        docs = [{"document_number": "2026-%05d" % i, "type": "Notice", "title": "Doc %d" % i, "publication_date": day,
                 "html_url": "https://www.federalregister.gov/documents/x/2026-%05d/x" % i, "agencies": [], "abstract": ""}
                for i, day in enumerate(days)]

        def page(url, _match):
            found = re.search(r"[?&]page=(\d+)", url)
            number = int(found.group(1)) if found else 1
            following = re.sub(r"&page=\d+$", "", url) + "&page=%d" % (number + 1) if number * 100 < len(docs) else None
            return reply({"count": len(docs), "results": docs[(number - 1) * 100: number * 100], "next_page_url": following})

        self.source.on(r"federalregister\.gov/api/v1/documents", page)

    def test_more_pages_continue_on_the_partial_retry_until_the_window_is_read(self) -> None:
        first = self.run_adapter(FederalRegisterDocuments())
        self.assertEqual(first.status, "PARTIAL")
        self.assertTrue(self.store.checkpoint("us-federal-register", "next_page_url").endswith("page=6"))
        self.clock.advance(300)
        second = self.run_adapter(FederalRegisterDocuments())
        self.assertNotEqual(second.status, "PARTIAL")
        self.assertEqual(self.count("SELECT COUNT(*) FROM records WHERE source_id='us-federal-register'"), 650)
        self.assertEqual(self.count("SELECT COUNT(*) FROM records WHERE source_id='us-federal-register' AND published_at='2026-11-23'"), 200)
        self.assertIsNone(self.store.checkpoint("us-federal-register", "next_page_url"))            # cleared: the pass is complete

    def test_a_resume_point_off_the_api_host_is_never_followed(self) -> None:
        self.store.set_checkpoint("us-federal-register", "next_page_url", "https://evil.example/api/v1/documents?page=6",
                                  self.now_text())
        self.run_adapter(FederalRegisterDocuments())
        self.assertTrue(self.source.calls[0].startswith(FederalRegisterDocuments.API + "?"))

    def test_a_resume_point_from_a_window_long_gone_starts_a_new_pass(self) -> None:
        stale = FederalRegisterDocuments.API + "?conditions%5Bpublication_date%5D%5Bgte%5D=2026-11-01&order=newest&page=6"
        self.store.set_checkpoint("us-federal-register", "next_page_url", stale, self.now_text())
        self.run_adapter(FederalRegisterDocuments())
        self.assertIsNone(re.search(r"[?&]page=", self.source.calls[0]))
        # A stale cursor still establishes the need for the full catch-up window.
        self.assertIn("gte%5D=2026-11-11&", self.source.calls[0])
        self.assertIn('"feed_window_gap"', self.notes("us-federal-register"))
        self.assertIn('"resume_dropped"', self.notes("us-federal-register"))


class _LongFederalRegister(FederalRegisterDocuments):
    """Run time budget (Limits.max_fetch_seconds, 240 s) raised past the lease TTL: since 19 XII 2026 a default run stops
    starting requests long before 900 s, so only a source that may run that long exercises the lease renewal."""
    limits = replace(FederalRegisterDocuments.limits, max_fetch_seconds=3600)


class F8SourceLease(StoreCase):
    def script(self, on_page) -> None:
        def page(url, _match):
            found = re.search(r"[?&]page=(\d+)", url)
            number = int(found.group(1)) if found else 1
            on_page(number)
            following = "https://www.federalregister.gov/api/v1/documents?page=%d" % (number + 1)
            return reply({"results": [], "next_page_url": following})

        self.source.on(r"federalregister\.gov/api/v1/documents", page)

    def test_a_long_run_keeps_its_lease(self) -> None:
        second = {}

        def on_page(number: int) -> None:
            self.clock.advance(250)                                   # five pages: the run outlives max_run_seconds (900 s)
            if number == 5:
                with SourceStore(self.path, data_nature="TEST_FIXTURE") as other_store:
                    other = FakeSource(self.clock).on(r"federalregister", reply({"results": [], "next_page_url": None}))
                    second["result"] = run_source(other_store, _LongFederalRegister(), trigger="manual", sender=other,
                                                  now=self.clock.now, sleeper=self.clock.sleep, monotonic=self.clock.monotonic)

        self.script(on_page)
        first = self.run_adapter(_LongFederalRegister())
        self.assertGreater(self.clock.now(), START + timedelta(seconds=FederalRegisterDocuments.limits.max_run_seconds))
        self.assertEqual(second["result"].status, "SKIPPED_ALREADY_RUNNING")
        self.assertEqual(first.status, "PARTIAL")

    def test_a_lease_taken_over_stops_the_run(self) -> None:
        def on_page(number: int) -> None:
            if number == 2:
                self.clock.advance(901)
                with SourceStore(self.path, data_nature="TEST_FIXTURE") as other_store:
                    self.assertTrue(other_store.acquire_lease("source:us-federal-register", "intruder", self.clock.now(), 900))

        self.script(on_page)
        result = self.run_adapter(FederalRegisterDocuments())
        self.assertEqual((result.status, result.error_code), ("FAILED_INTERNAL", "LEASE_LOST"))
        self.assertEqual(len(self.source.urls("federalregister")), 2)                   # nothing after the lease was lost
        self.assertEqual(self.store.lease("source:us-federal-register")["holder"], "intruder")


# ------------------------------------------------------------------ country codes name files (F7)

class F7CountryCodesNameFiles(StoreCase):
    def test_worldbank_economies_need_iso_alpha2_letters(self) -> None:
        rows = [{"id": iso3, "iso2Code": iso2, "region": {"id": "ECS"}, "name": iso3}
                for iso3, iso2 in (("POL", "PL"), ("ZZZ", "/z"), ("YYY", "pl"), ("XXX", "C:"), ("WWW", "..."), ("VVV", "1W"))]
        self.assertEqual(sorted(economies([{}, rows])), ["POL"])

    def test_the_export_refuses_a_code_that_is_not_a_plain_file_name(self) -> None:
        out = Path(tempfile.mkdtemp(prefix="gi-export-test-", dir=self.directory))
        page = {"indicators": [], "regions": {}, "events": []}
        result = {"contract": "gi-portal-current/1", "generated_at": "2026-11-25T20:00:00Z", "overview": [], "sources": {},
                  "countries": {"PL": page, "../escaped": page, "pl": page, "": page}, "areas": {}}
        summary = write_export(result, out)
        self.assertEqual(sorted(path.name for path in (out / "countries").iterdir()), ["PL.json"])
        self.assertFalse((out / "escaped.json").exists())
        self.assertEqual(sorted(summary["countries_refused"]), ["", "../escaped", "pl"])
        self.assertEqual(summary["countries"], 1)
        self.assertEqual(json.loads((out / "index.json").read_text(encoding="utf-8"))["countries_available"], ["PL"])


# ------------------------------------------------------------------ editorial brief (F10)

class F10BriefStatesItsCut(StoreCase):
    SINCE = "2026-11-25T07:00:00Z"

    def test_a_window_with_more_changes_than_read_is_marked_truncated(self) -> None:
        record = Record(canonical_id="eli:DU/2026/1509", record_type="legal_act", source_id="sejm-eli-legal-acts",
                        source_record_id="DU/2026/1509", payload={"status": "IN_FORCE"}, response_sha256="0" * 64,
                        title="Ustawa", document_url="https://isap.sejm.gov.pl/x", status="IN_FORCE")
        self.store.put_record(record, run_id="eli", now="2026-11-25T07:10:00Z", parser_version="eli-acts/1", rights_ref="t")
        complete = build_brief(self.store, {}, since=self.SINCE, now=self.clock.now())
        self.assertFalse(complete["truncated"])
        self.assertIsNone(complete["oldest_change_read"])
        self.assertEqual(complete["counts"]["changes_in_window_total"], complete["counts"]["changes_in_window"])
        with self.store.unit():                                                       # then a large statistics refresh
            for number in range(3001):                                        # one more than the series cap
                self.store.add_change(now="2026-11-25T07:30:00Z", run_id="wb", source_id="worldbank-wdi-core", kind="OBSERVATION_NEW",
                                      entity_kind="series", entity_id="worldbank:X:%04d" % number, record_type=None, title=None,
                                      detail={"period_start": "2025-01-01", "value": "1"})
        brief = build_brief(self.store, {}, since=self.SINCE, now=self.clock.now())
        self.assertTrue(brief["truncated"])
        self.assertEqual(brief["oldest_change_read"], "2026-11-25T07:30:00Z")
        self.assertEqual(brief["counts"]["changes_in_window_total"], 3002)
        # records and series have separate caps: the act read before the refresh is still in the package
        self.assertEqual(brief["counts"]["changes_in_window"], 3001)
        self.assertEqual(brief["counts"]["new_records"], 1)
        self.assertTrue(brief["needs_verification"][0]["what"].startswith("Pakiet niepełny"))
        self.assertIn("Pakiet niepełny", render_markdown(brief))


# ------------------------------------------------------------------ GOV.UK timestamps (F11)

class F11GovUkTimestamps(StoreCase):
    @staticmethod
    def rows(stamps: list[str]) -> list[dict]:
        return [{"title": "Release %d" % index, "link": "/government/news/release-%d" % index, "public_timestamp": stamp,
                 "organisations": [{"acronym": "HMT"}], "description": "d"} for index, stamp in enumerate(stamps)]

    def test_offset_timestamps_are_accepted_and_stored_as_utc(self) -> None:
        stamps = ["2026-11-25T07:19:35.000+00:00", "2026-11-25T07:19:35+00:00", "2026-06-25T09:00:00.000+01:00", "2026-11-25T06:00:00Z"]
        self.source.on(r"/api/search\.json\?", reply({"results": self.rows(stamps), "total": 4}))
        result = self.run_adapter(GovUkPressReleases())
        self.assertEqual((result.status, result.counters["records_new"], result.counters["rejected"]), ("OK", 4, 0))
        self.assertEqual(self.store.record("govuk:news:release-2")["published_at"], "2026-06-25T08:00:00Z")
        self.assertEqual(self.store.record("govuk:news:release-0")["published_at"], "2026-11-25T07:19:35Z")

    def test_a_page_with_every_row_rejected_is_not_reported_as_no_news(self) -> None:
        self.source.on(r"/api/search\.json\?", reply({"results": self.rows(["2026-11-25T07:19:35", "yesterday"]), "total": 2}))
        result = self.run_adapter(GovUkPressReleases())
        self.assertEqual(result.status, "PARTIAL")
        self.assertIn("ALL_ROWS_REJECTED", self.notes("govuk-press-releases"))


if __name__ == "__main__":
    unittest.main()
