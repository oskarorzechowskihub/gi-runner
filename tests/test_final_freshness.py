import tempfile, unittest
from datetime import datetime, timezone, timedelta
from pathlib import Path
from gi_sources.adapter import Limits
from gi_sources.runner import run_source, freshness
from gi_sources.store import SourceStore
from gi_sources.transport import WireResponse, TransportError
from test_retry_after_and_v2 import OneItem

class Freshness(unittest.TestCase):
    def test_no_data_after_recent_success_cannot_mark_fresh(self):
        for code in (429, 502, 503, 301, 'BYTE'):
            with self.subTest(code=code), tempfile.TemporaryDirectory() as tmp:
                with SourceStore(Path(tmp)/'test.sqlite3') as store:
                    a = OneItem()
                    a.limits = Limits(minimum_interval_seconds=0,max_requests_per_run=1)
                    now = datetime(2026,12,16,8,tzinfo=timezone.utc)
                    def run(sender, moment):
                        return run_source(store,a,trigger='manual',sender=sender,now=lambda:moment,
                                          sleeper=lambda _: None,monotonic=lambda:0.)
                    self.assertTrue(run(lambda *a,**k:WireResponse(200,{},b'{}'),now).ok)
                    prior=store.source_state(a.source_id)['last_success_at']
                    def fail(*a,**k):
                        if code=='BYTE': raise TransportError('BYTE_BUDGET_EXHAUSTED')
                        return WireResponse(code,{'location':'https://api.example.gov.pl/moved'} if code==301 else {},b'')
                    later=now+timedelta(seconds=30)
                    outcome=run(fail,later)
                    state=store.source_state(a.source_id)
                    self.assertFalse(outcome.ok)
                    self.assertEqual(state['last_success_at'],prior)
                    self.assertEqual(freshness(state,a,later),'UNAVAILABLE')
                    self.assertIsNotNone(store.runs(a.source_id,1)[0]['finished_at'])
