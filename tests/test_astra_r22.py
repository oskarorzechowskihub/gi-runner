"""Two manual runs within one UTC second, then a failed refresh and restart."""
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from gi_sources.adapter import Rights, SchedulePolicy, SchemaError, SourceAdapter
from gi_sources.api import Api, PREFIX
from gi_sources.runner import run_source
from gi_sources.store import SourceStore


class Fixture(SourceAdapter):
    source_id = title = "fixture"
    homepage = "https://example.invalid/"
    allowed_hosts = ("example.invalid",)
    rights = Rights("fixture", "fixture", homepage, "ALLOW")
    schedule = SchedulePolicy(interval_seconds=900, freshness_seconds=3600)


class Coverage(unittest.TestCase):
    def test_same_second_retry_and_restart(self):
        now = datetime(2026, 12, 25, tzinfo=timezone.utc)
        adapter = Fixture()
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "source.db"
            api = Api(path, {adapter.source_id: adapter}, now=lambda: now)

            def check(freshness, coverage, rejected):
                code, body = api.get(PREFIX + "/status", {})
                self.assertEqual(code, 200)
                for row in (body["sources"][0], body["data"]["sources"][0]):
                    self.assertEqual((row["freshness"], row["coverage"], row["last_success_rejected"]),
                                     (freshness, coverage, rejected))

            def cycle(fetch):
                adapter.run = fetch
                with SourceStore(path) as store:
                    return run_source(store, adapter, trigger="manual", now=lambda: now).status

            def partial(ctx):
                ctx.reject("row", "FIELD_TYPE")
                ctx.mark_partial("REQUEST_BUDGET")

            def fail(ctx):
                raise SchemaError("ROOT_TYPE", "fixture")

            with SourceStore(path, data_nature="TEST_FIXTURE"):
                pass
            check("NEVER_FETCHED", "NONE", None)
            self.assertEqual(cycle(lambda ctx: None), "OK_NO_CHANGE")
            self.assertEqual(cycle(partial), "PARTIAL")
            check("FRESH", "PARTIAL", 1)
            now += timedelta(days=1)
            check("STALE", "PARTIAL", 1)
            self.assertEqual(cycle(fail), "FAILED_SOURCE_FORMAT")
            check("UNAVAILABLE", "PARTIAL", 1)
            self.assertEqual(cycle(lambda ctx: None), "OK_NO_CHANGE")
            check("FRESH", "FULL", 0)
            self.assertEqual(cycle(partial), "PARTIAL")
            self.assertEqual(cycle(lambda ctx: None), "OK_NO_CHANGE")
            check("FRESH", "FULL", 0)
            with SourceStore(path, readonly=True) as store:
                self.assertEqual(len(store.runs(adapter.source_id)), 6)
                self.assertTrue(store.integrity())
