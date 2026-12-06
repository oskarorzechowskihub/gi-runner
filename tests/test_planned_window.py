"""sd-planned-window/1: jedna definicja okna (D−1 20:45, D 20:45] Europe/Warsaw, sprawdzana wektorami ze specyfikacji."""
from contextlib import closing, redirect_stdout
from datetime import date, datetime, time, timedelta, timezone
import io
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
import CloudGiWindow
from CloudGiWindow import planned_window
from gi_sources.newsroom import build_feed, edition_window
from gi_sources.store import SourceStore

VECTORS = json.loads((ROOT / 'tests/OKNO_PLANOWANE_WEKTORY.json').read_bytes())


def utc(moment):
    return moment.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


class PlannedWindowTests(unittest.TestCase):
    def test_vectors(self):
        self.assertEqual((VECTORS['definition_id'], VECTORS['since_source']), ('sd-planned-window/1', 'PLANNED_WINDOW'))
        self.assertTrue(VECTORS['vectors'])
        for vector in VECTORS['vectors']:
            day = date.fromisoformat(vector['edition_date'])
            with self.subTest(edition=vector['edition_date']):
                since, until = planned_window(day)
                self.assertEqual((since.isoformat(), until.isoformat()), (vector['since_local'], vector['until_local']))
                self.assertEqual((utc(since), utc(until)), (vector['since_utc'], vector['until_utc']))
                # Aware times in one zone subtract as wall-clock time, so the length is measured in UTC.
                length = until.astimezone(timezone.utc) - since.astimezone(timezone.utc)
                self.assertEqual(length.total_seconds() / 3600, vector['hours'])
                # gi_sources cannot import tools/; its default window must give the same boundaries.
                self.assertEqual(edition_window(day), (vector['since_utc'], vector['until_utc']))

    def test_feed_marks_the_planned_window(self):
        day = date(2026, 12, 2)
        start = planned_window(day)[0]
        now = datetime(2026, 12, 2, 20, 0, tzinfo=timezone.utc)
        with TemporaryDirectory() as temp, closing(SourceStore(Path(temp) / 'gi.sqlite')) as store:
            def source(**kwargs):
                return build_feed(store, {}, edition=day, now=now, **kwargs)['window']['since_source']

            self.assertEqual(source(), 'PLANNED_WINDOW')
            self.assertEqual(source(since_at=start), 'PLANNED_WINDOW')
            self.assertEqual(source(since_at=start.astimezone(timezone.utc)), 'PLANNED_WINDOW')
            # Explicit other inputs keep the former markers for local tools; the cloud delivery rejects them (I5).
            self.assertEqual(source(since_at=start - timedelta(days=2)), 'PREVIOUS_EDITION_CUTOFF')
            self.assertEqual(source(cutoff=time(18, 0)), 'ASSUMED_24H')

    def test_gate_needs_no_window_secret(self):
        class Fixed(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime(2026, 12, 3, 0, 6, tzinfo=tz)

        with TemporaryDirectory() as temp:
            payload = Path(temp) / 'event.json'
            payload.write_text(json.dumps({'inputs': {'edition_date': '2026-12-02'}}), encoding='utf-8')
            environment = {key: value for key, value in os.environ.items() if key != 'GI_DRIVE_WINDOW_START'}
            environment.update({'GITHUB_EVENT_NAME': 'workflow_dispatch', 'GITHUB_EVENT_PATH': str(payload),
                                'GI_DRIVE_FIRST_CLOUD_EDITION': '2026-12-02', 'GI_DELIVERY_CREATED_AT': '2026-12-02T23:05:00Z'})
            out = io.StringIO()
            with patch.dict(os.environ, environment, clear=True), patch.object(CloudGiWindow, 'datetime', Fixed), \
                    redirect_stdout(out):
                CloudGiWindow.main()
        self.assertEqual(out.getvalue(), 'ready=true\nedition=2026-12-02\n')
