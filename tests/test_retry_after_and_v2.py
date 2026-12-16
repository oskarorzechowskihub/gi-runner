"""Collector safety carried from the GI app: Retry-After cap and gi-portal-current/2 validation before projection."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from gi_sources.adapter import Limits, Rights, SchedulePolicy, SourceAdapter   # noqa: E402
from gi_sources.runner import MAX_RETRY_AFTER_SECONDS, run_source              # noqa: E402
from gi_sources.store import SourceStore, utc_text                             # noqa: E402
from gi_sources.transport import TransportError, WireResponse, _read_capped, parse_retry_after  # noqa: E402
import gzip                                                                    # noqa: E402

START = datetime(2026, 12, 16, 8, 0, tzinfo=timezone.utc)


class OneItem(SourceAdapter):
    source_id = "test-one"
    title = "Test"
    allowed_hosts = ("api.example.gov.pl",)
    rights = Rights(ref="test", attribution="test", terms_url="https://example.gov.pl/", public_projection="ALLOW")
    schedule = SchedulePolicy(interval_seconds=600, freshness_seconds=1800, partial_retry_seconds=120)
    limits = Limits(minimum_interval_seconds=0.0, max_requests_per_run=2)

    def run(self, ctx):
        ctx.get_json("https://api.example.gov.pl/item")


class RetryAfter(unittest.TestCase):
    def run_with(self, header):
        with TemporaryDirectory() as tmp:
            store = SourceStore(Path(tmp) / "s.sqlite3")
            try:
                sender = lambda *_a, **_k: WireResponse(429, {"retry-after": header}, b"")   # noqa: E731
                result = run_source(store, OneItem(), trigger="manual", sender=sender, now=lambda: START,
                                    sleeper=lambda _s: None, monotonic=lambda: 0.0)
                return result, store.source_state("test-one"), store.runs("test-one", 1)[0]
            finally:
                store.close()

    def test_years_are_capped_and_a_week_is_kept(self):
        _result, state, _run = self.run_with(str(10 * 365 * 86400))
        self.assertLessEqual(state["backoff_until"], utc_text(START + timedelta(seconds=MAX_RETRY_AFTER_SECONDS)))
        _result, state, _run = self.run_with(str(7 * 86400))
        self.assertGreaterEqual(state["backoff_until"], utc_text(START + timedelta(days=7)))

    def test_absurd_value_closes_the_journal(self):
        result, _state, run = self.run_with("99999999999999999999")
        self.assertEqual((result.status, run["status"]), ("FAILED_RATE_LIMITED", "FAILED_RATE_LIMITED"))
        self.assertIsNotNone(run["finished_at"])


class SingleRequestSources(unittest.TestCase):
    """Many collectors have max_requests_per_run=1-2 (FCDO, NOAA, press, hazards, USA, governments, europe).
    On 9576483 a 429/502/503 there spent the budget on a retry and was booked as PARTIAL success (FRESH, no data)."""

    def run_with(self, status, budget):
        class Small(OneItem):
            limits = Limits(minimum_interval_seconds=0.0, max_requests_per_run=budget)
        with TemporaryDirectory() as tmp:
            store = SourceStore(Path(tmp) / "s.sqlite3")
            try:
                result = run_source(store, Small(), trigger="manual", sender=lambda *_a, **_k: WireResponse(status, {}, b""),
                                    now=lambda: START, sleeper=lambda _s: None, monotonic=lambda: 0.0)
                return result.status, store.source_state("test-one")["last_success_at"]
            finally:
                store.close()

    def test_failure_is_a_failure_whatever_the_budget(self):
        for status, expected in ((429, "FAILED_RATE_LIMITED"), (503, "FAILED_SOURCE_UNAVAILABLE"), (502, "FAILED_SOURCE_UNAVAILABLE")):
            for budget in (1, 2, 5):
                with self.subTest(status=status, budget=budget):
                    self.assertEqual(self.run_with(status, budget), (expected, None))


class _Wire:
    def __init__(self, body, headers):
        self.body, self.headers = body, headers

    def getheader(self, name):
        return self.headers.get(name)

    def read(self, size):
        chunk, self.body = self.body[:size], self.body[size:]
        return chunk


class WireEdges(unittest.TestCase):
    def test_non_ascii_digits_are_not_numbers(self):
        self.assertIsNone(parse_retry_after("²", 0.0))          # latin-1 byte 0xB2; isdigit() is True, float() fails
        _result, _state, run = RetryAfter().run_with("²")
        self.assertEqual(run["status"], "FAILED_RATE_LIMITED")
        with self.assertRaises(TransportError) as caught:
            _read_capped(_Wire(b"{}", {"Content-Length": "²"}), 1000, float("inf"))
        self.assertEqual(caught.exception.code, "INVALID_CONTENT_LENGTH")

    def test_truncated_gzip_is_malformed(self):
        packed = gzip.compress(b"2025;1\n" * 2000)
        with self.assertRaises(TransportError) as caught:
            _read_capped(_Wire(packed[: len(packed) // 2], {"Content-Encoding": "gzip"}), 10**6, float("inf"))
        self.assertEqual(caught.exception.code, "MALFORMED_RESPONSE")



if __name__ == '__main__':
    unittest.main()
