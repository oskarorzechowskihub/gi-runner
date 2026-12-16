"""Claude (TEST, dane syntetyczne): skutek D1 na exact V28 dla R/D — źródło bez danych liczone jako FRESH
i pomijane w liście brakujących źródeł (freshness() używana przez briefing, newsroom, eksport portalu)."""
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from gi_sources.runner import freshness, run_source          # noqa: E402
from gi_sources.store import SourceStore                     # noqa: E402
from gi_sources.transport import WireResponse                # noqa: E402
from test_retry_after_and_v2 import OneItem, START           # noqa: E402


class FalseFreshness(unittest.TestCase):
    def test_source_that_returned_nothing_is_not_reported_fresh(self):
        class OneShot(OneItem):
            limits = OneItem.limits.__class__(minimum_interval_seconds=0.0, max_requests_per_run=1)
        with TemporaryDirectory() as tmp:
            store = SourceStore(Path(tmp) / "s.sqlite3")
            try:
                sender = lambda *_a, **_k: WireResponse(503, {}, b"")   # noqa: E731
                run_source(store, OneShot(), trigger="manual", sender=sender, now=lambda: START,
                           sleeper=lambda _s: None, monotonic=lambda: 0.0)
                state = store.source_state("test-one")
                self.assertEqual(store.db.execute("SELECT COUNT(*) FROM records").fetchone()[0], 0)
                self.assertNotEqual(freshness(state, OneShot(), START), "FRESH",
                                    f"no data, status {state.get('last_status')}, last_success_at {state.get('last_success_at')}")
            finally:
                store.close()
