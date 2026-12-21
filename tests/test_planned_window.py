"""sd-planned-window/1: jedna definicja okna (D−1 20:45, D 20:45] Europe/Warsaw, sprawdzana wektorami ze specyfikacji."""
from contextlib import closing, redirect_stdout
from datetime import date, datetime, time, timedelta, timezone
import hashlib
import importlib.util
import inspect
import io
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
import CloudGiWindow
from CloudGiWindow import planned_window
# portal_export importuje build_feed przy pierwszym imporcie; tu, zanim test E2E podmieni newsroom.build_feed.
from gi_sources import newsroom, portal_export
from gi_sources.newsroom import build_feed, edition_window
from gi_sources.store import SourceStore
from gi_sources.registry import build_adapters
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_claude_v51_rights_ledger_20261220 import catalog, grant, profile, rights  # noqa: E402

# GI-I10: projekcja publiczna powstaje tylko z decyzją właściciela w rejestrze praw (public_display i użycie prywatne
# ważne w dniu wydania). Fikcyjny rejestr: jedno źródło z prawem projekcji, zgody od 1 I 2026 (przed każdym wektorem).
PUBLIC_SOURCE = sorted(sid for sid, adapter in build_adapters().items() if adapter.rights.public_projection == 'ALLOW')[0]
# GI-I04: rejestr i syntetyczna decyzja muszą powstać przed zamknięciem
# najstarszego testowanego wydania. Sama data valid_from nie wystarcza.
def planned_ledger():
    fixture = profile(PUBLIC_SOURCE)
    fixture['publisher_terms']['checked_at'] = '2026-01-01'
    raw, checksum = catalog(fixture)
    ledger = rights.bootstrap_ledger(raw, checksum, '2026-01-01T00:00:00Z', 'fixture')
    decision = grant(PUBLIC_SOURCE, 'public_display', valid_from='2026-01-01')
    return rights.append_event(ledger, decision, '2026-01-01T00:00:01Z', 'fixture')


LEDGER = planned_ledger()
VECTORS = json.loads((ROOT / 'tests/OKNO_PLANOWANE_WEKTORY.json').read_bytes())


def utc(moment):
    return moment.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def load_tool(name):
    spec = importlib.util.spec_from_file_location(name.replace('-', '_') + '_okno', ROOT / 'tools' / f'{name}.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def clock(moment):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return moment.astimezone(tz)

    return Clock


build_cloud = load_tool('Build-CloudGiPackage')
delivery = load_tool('Deliver-GiDrive')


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
            # Okno przesunięte do innego cutoffu nigdy nie jest oknem planowanym (stały cutoff 20:45).
            shifted = datetime.combine(day - timedelta(days=1), time(19, 30), CloudGiWindow.WARSAW)
            self.assertEqual(source(cutoff=time(19, 30), since_at=shifted), 'PREVIOUS_EDITION_CUTOFF')

    def test_planned_window_has_a_fixed_cutoff(self):
        # sd-planned-window/1 zależy tylko od daty D: funkcja nie przyjmuje cutoffu, więc nie da się nią policzyć okna przesuniętego.
        self.assertEqual(list(inspect.signature(planned_window).parameters), ['edition'])
        with self.assertRaises(TypeError):
            planned_window(date(2026, 12, 5), time(19, 30))
        self.assertEqual({moment.time() for moment in planned_window(date(2026, 12, 5))}, {time(20, 45)})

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


class CloudPackageEndToEndTests(unittest.TestCase):
    """Build-CloudGiPackage.main --planned-window: od argumentów do plików pakietu i wyniku projekcji publicznej.

    Podmienione są: odczyt KV (runner.kv.KV.from_env i load_consistent; zwracają pustą, prawdziwą bazę SourceStore),
    generator newsroom.build_feed (opakowanie prawdziwego generatora, które zapisuje argumenty i w teście odmowy zmienia
    znacznik), portal_export.build_export (opakowanie prawdziwego eksportu, które zapisuje argumenty) oraz
    portal_export.write_export (atrapa bez zapisu projekcji; sprawdzany jest przekazany jej wynik eksportu) i zegar.
    """

    def build(self, day, marker=None):
        start, cutoff = planned_window(day)
        now = (cutoff + timedelta(minutes=9)).astimezone(timezone.utc)
        real_feed, real_export, feeds, exports = newsroom.build_feed, portal_export.build_export, [], []

        def feed(store, adapters, **kwargs):
            feeds.append(kwargs)
            result = real_feed(store, adapters, **kwargs)
            if marker is not None:
                result['window']['since_source'] = marker  # generator, który nie potwierdza okna planowanego
            return result

        def export(store, adapters, **kwargs):
            exports.append(kwargs)
            return real_export(store, adapters, **kwargs)

        with TemporaryDirectory() as temp:
            temp = Path(temp)
            with closing(SourceStore(temp / 'kv.sqlite3')):
                pass
            load = Mock(return_value=({'generation': 7, 'at': utc(now)}, (temp / 'kv.sqlite3').read_bytes()))
            out, public = temp / 'out', temp / 'public'
            (temp / 'ledger.jsonl').write_bytes(LEDGER)
            argv = ['Build-CloudGiPackage.py', '--date', day.isoformat(), '--planned-window', '--out', str(out),
                    '--repo', str(ROOT), '--tools', str(ROOT / 'tools'), '--public-out', str(public),
                    '--rights-ledger', str(temp / 'ledger.jsonl'),
                    '--rights-ledger-sha256', hashlib.sha256(LEDGER).hexdigest()]
            error = None
            with patch.object(sys, 'argv', argv), patch.object(sys, 'path', list(sys.path)), \
                    patch.object(build_cloud, 'datetime', clock(now)), patch.object(build_cloud, 'load_consistent', load), \
                    patch('runner.kv.KV.from_env', return_value='kv'), patch.object(newsroom, 'build_feed', feed), \
                    patch('gi_sources.portal_export.build_export', export), \
                    patch('gi_sources.portal_export.write_export', return_value={'files': 0}) as write, \
                    redirect_stdout(io.StringIO()):
                try:
                    build_cloud.main()
                except ValueError as caught:
                    error = caught
            parts = {path.name: path.read_bytes() for path in out.iterdir()} if out.exists() else {}
            public_created = public.exists()
        load.assert_called_once_with('kv', cutoff)
        self.assertEqual([(call['edition'], call['cutoff'], call['since_at']) for call in feeds], [(day, time(20, 45), start)])
        self.assertEqual([call['since_at'] for call in exports], [start])
        self.assertEqual([set(call['permitted']) for call in exports], [{PUBLIC_SOURCE}])
        return {'error': error, 'parts': parts, 'public_created': public_created, 'write': write, 'now': now}

    def test_planned_window_never_yields_assumed_or_previous_marker(self):
        for vector in VECTORS['vectors']:
            day = date.fromisoformat(vector['edition_date'])
            with self.subTest(edition=vector['edition_date']):
                result = self.build(day)
                self.assertIsNone(result['error'])
                parts = result['parts']
                self.assertEqual(sorted(parts), ['GI_PAKIET.json', 'GI_PAKIET.md', 'MANIFEST.json'])
                window = json.loads(parts['GI_PAKIET.json'])['window']
                self.assertEqual(window['since_source'], 'PLANNED_WINDOW')
                self.assertEqual((window['since'], window['until'], window['effective_until']),
                                 (vector['since_utc'], vector['until_utc'], vector['until_utc']))
                result['write'].assert_called_once()
                # Projekcja publiczna z tej samej generacji też ma okno planowane z granicami wektora.
                public = result['write'].call_args.args[0]
                self.assertEqual(public['contract'], 'gi-portal-current/1')
                self.assertEqual((public['window']['since_source'], public['window']['since'], public['window']['until'],
                                  public['window']['effective_until'], public['plan_status']),
                                 ('PLANNED_WINDOW', vector['since_utc'], vector['until_utc'], vector['until_utc'],
                                  'CUTOFF_REACHED'))
                self.assertEqual(result['write'].call_args.kwargs, {'generation': 7})
                # Dostawa na Dysk przyjmuje ten pakiet (I1): bilet redakcyjny i odtworzenie z samego GI_PAKIET.json.
                with patch.object(delivery, 'datetime', clock(result['now'])):
                    ticket = json.loads(delivery.editorial_ticket(parts, day))
                    recovered = delivery.recover_package(parts['GI_PAKIET.json'], day)
                self.assertEqual(ticket['window'], window)
                self.assertEqual({name: recovered[name] for name in delivery.NAMES},
                                 {name: parts[name] for name in delivery.NAMES})

    def test_package_is_refused_when_the_generator_does_not_confirm_the_planned_window(self):
        for marker in ('PREVIOUS_EDITION_CUTOFF', 'ASSUMED_24H'):
            with self.subTest(marker=marker):
                result = self.build(date(2026, 12, 5), marker)
                self.assertIsInstance(result['error'], ValueError)
                self.assertEqual(str(result['error']), 'Generator nie potwierdził okna planowanego.')
                # Nic nie zapisano: ani pakietu, ani projekcji publicznej.
                self.assertEqual(result['parts'], {})
                self.assertFalse(result['public_created'])
                result['write'].assert_not_called()
