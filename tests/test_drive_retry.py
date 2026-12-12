from datetime import date, datetime
import importlib.util
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

TOOLS = Path(__file__).resolve().parents[1] / 'tools'
sys.path.insert(0, str(TOOLS))
spec = importlib.util.spec_from_file_location('deliver_gi_drive', TOOLS / 'Deliver-GiDrive.py')
delivery = importlib.util.module_from_spec(spec)
spec.loader.exec_module(delivery)
from gi_source_rights import CATALOG_PIN, SIDECAR, from_catalog, seal


class FixtureDrive:
    def __init__(self):
        self.root_folder = 'root'
        self.files = {}
        self.writes = []

    def metadata(self, ident):
        return {'id': ident, 'mimeType': delivery.FOLDER_MIME, 'capabilities': {'canAddChildren': True}}

    def by_name(self, parent, name):
        if parent == self.root_folder:
            return {'id': 'day', 'mimeType': delivery.FOLDER_MIME, 'parents': [parent],
                    'appProperties': {'sd_writer': 'gi-delivery-v1'}}
        data = self.files.get(name)
        if data is None:
            return None
        return {'id': name, 'parents': [parent], 'appProperties': {'sd_sha256': delivery.sha(data)}}

    def media(self, ident):
        return self.files[ident]

    def put(self, parent, name, data):
        if name in self.files:
            raise AssertionError('The retry tried to replace data')
        self.files[name] = data
        self.writes.append(name)
        return self.by_name(parent, name)


class DriveRetryTest(unittest.TestCase):
    def test_planned_rights_refuses_existing_legacy_or_different_catalog_before_ticket(self):
        day = date(2026, 12, 2)
        expected = 'a' * 64
        different = json.dumps({'view_of': {'sha256_read': 'b' * 64}}).encode()
        matching = json.dumps({'view_of': {'sha256_read': expected}}).encode()
        drive = FixtureDrive()
        with (
            patch.object(delivery, 'Drive', return_value=drive),
            patch.object(delivery, 'editorial_ticket', return_value=b'ticket') as ticket,
            patch.object(delivery, 'deliver', return_value={'pinned_parent_verified': True}) as write,
            patch.dict(os.environ, {'GI_DRIVE_FIRST_CLOUD_EDITION': day.isoformat(),
                                    'GI_DRIVE_OAUTH': '{}', 'GITHUB_ACTIONS': 'true'}),
            patch.object(sys, 'argv', ['Deliver-GiDrive.py', '--date', day.isoformat(), '--check-existing',
                                       '--expected-rights-catalog-sha256', expected]),
        ):
            for parts in ({}, {SIDECAR: different}):
                with patch.object(delivery, 'resume_delivery', return_value=parts):
                    with self.assertRaisesRegex(SystemExit, 'przypiętego katalogu'):
                        delivery.main()
            ticket.assert_not_called()
            write.assert_not_called()
            with patch.object(delivery, 'resume_delivery', return_value={SIDECAR: matching}):
                delivery.main()
            ticket.assert_called_once()
            write.assert_called_once()

    def test_rights_transport_recovers_frozen_package_before_issuing_ticket(self):
        day = date(2026, 12, 2)
        bundle = {
            'contract': 'gi-editorial-handoff/1', 'edition_date': day.isoformat(),
            'plan_status': 'CUTOFF_REACHED', 'feed_generated_at': '2026-12-02T19:54:00Z',
            'approval': {'published': False},
            'window': {'since': '2026-12-01T19:45:00Z', 'until': '2026-12-02T19:45:00Z',
                       'effective_until': '2026-12-02T19:45:00Z', 'since_source': 'PLANNED_WINDOW'},
            'delivery_snapshot': {'gi_generation': 2, 'feed_sha256': 'a' * 64},
        }
        source = {'source_id': 'example', 'scope': 'GI_RECORDS_ONLY', 'stage': 'PRODUCTION',
                  'rule_id': 'gi:example', 'version': 1, 'grants': [], 'owner_decision': None}
        catalog = {'schema': 'sd-ecosystem-rights/1', 'version': '1.0-rc.2',
                   'active_owner_decisions': [], 'gi_profiles': [source]}
        raw_catalog = json.dumps(catalog).encode()
        view = from_catalog(raw_catalog, delivery.sha(raw_catalog))
        bundle[CATALOG_PIN] = view['view_of']
        frozen_json = json.dumps(bundle).encode()
        frozen_sidecar = seal(view, frozen_json)
        newer = {**bundle, 'delivery_snapshot': {'gi_generation': 3, 'feed_sha256': 'b' * 64}}
        newer_json = json.dumps(newer).encode()
        newer_sidecar = seal(view, newer_json)
        drive = FixtureDrive()
        drive.files['GI_PAKIET.json'] = frozen_json
        self.assertIsNone(delivery.resume_delivery(drive, 'day', day, None))
        self.assertNotIn(delivery.EDITORIAL_READY, drive.files)
        with patch('gi_editorial_handoff.render', return_value='Markdown'):
            parts = delivery.resume_delivery(drive, 'day', day, {SIDECAR: newer_sidecar})
            self.assertEqual(parts['GI_PAKIET.json'], frozen_json)
            self.assertEqual(parts[SIDECAR], frozen_sidecar)
            ticket = delivery.editorial_ticket(parts, day)
            expected = {'name': SIDECAR, 'bytes': len(frozen_sidecar), 'sha256': delivery.sha(frozen_sidecar)}
            self.assertIn(expected, json.loads(ticket)['files'])
            delivery.deliver(drive, 'day', parts, ticket=ticket)
            self.assertEqual(drive.writes, ['GI_PAKIET.md', SIDECAR, 'MANIFEST.json', delivery.EDITORIAL_READY])
            self.assertEqual(delivery.resume_delivery(drive, 'day', day, None), parts)
        drive.files[SIDECAR] = newer_sidecar
        with self.assertRaisesRegex(ValueError, 'nie zgadza się z manifestem'):
            delivery.resume_delivery(drive, 'day', day, None)

    def test_pending_view_rejects_catalog_tampering_grants_and_lab_records(self):
        profile = {'source_id': 'test-lab', 'scope': 'GI_RECORDS_ONLY', 'stage': 'LAB',
                   'rule_id': 'gi:test-lab', 'version': 1, 'grants': [], 'owner_decision': None}
        catalog = {'schema': 'sd-ecosystem-rights/1', 'version': '1.0-rc.2',
                   'active_owner_decisions': [], 'gi_profiles': [profile]}
        raw_catalog = json.dumps(catalog).encode()
        with self.assertRaisesRegex(ValueError, 'przypiętą sumą'):
            from_catalog(raw_catalog, '0' * 64)
        view = from_catalog(raw_catalog, delivery.sha(raw_catalog))
        packaged_lab = {'events': [{'source_id': 'test-lab'}], CATALOG_PIN: view['view_of'],
                        'delivery_snapshot': {'gi_generation': 2, 'feed_sha256': 'a' * 64}}
        with self.assertRaisesRegex(ValueError, 'produkcyjnego profilu'):
            seal(view, json.dumps(packaged_lab).encode())
        profile['grants'] = ['editorial_use']
        raw_granted = json.dumps(catalog).encode()
        with self.assertRaisesRegex(ValueError, 'zakres źródła'):
            from_catalog(raw_granted, delivery.sha(raw_granted))

    def test_delivery_does_not_create_ticket_until_all_files_read_back(self):
        drive = FixtureDrive()
        parts = {'GI_PAKIET.json': b'json', 'GI_PAKIET.md': b'markdown', 'MANIFEST.json': b'manifest'}
        ticket = b'ticket'
        original_media = drive.media

        def partial_read(ident):
            return b'partial' if ident == 'MANIFEST.json' else original_media(ident)

        with patch.object(drive, 'media', side_effect=partial_read):
            with self.assertRaisesRegex(ValueError, 'Odczyt po zapisie'):
                delivery.deliver(drive, 'day', parts, ticket=ticket)

        self.assertNotIn(delivery.EDITORIAL_READY, drive.files)
        delivery.deliver(drive, 'day', parts, ticket=ticket)
        self.assertEqual(drive.writes, [*parts, delivery.EDITORIAL_READY])

    def test_window_must_be_the_planned_window_of_the_edition(self):
        def parts(since, until, source='PLANNED_WINDOW', effective=None):
            window = {'since': since, 'until': until, 'effective_until': effective or until, 'since_source': source}
            return {'GI_PAKIET.json': json.dumps({'window': window}).encode()}

        december, autumn, spring = date(2026, 12, 2), date(2026, 10, 25), date(2027, 3, 28)
        delivery.validate_window(parts('2026-12-01T19:45:00Z', '2026-12-02T19:45:00Z'), december)
        delivery.validate_window(parts('2026-10-24T18:45:00Z', '2026-10-25T19:45:00Z'), autumn)  # 25 h
        delivery.validate_window(parts('2027-03-27T19:45:00Z', '2027-03-28T18:45:00Z'), spring)  # 23 h
        for day, rejected in (
            (december, parts('2026-12-01T19:45:00Z', '2026-12-02T19:45:00Z', source='PREVIOUS_EDITION_CUTOFF')),
            (december, parts('2026-12-01T19:45:00Z', '2026-12-02T19:45:00Z', source='ASSUMED_24H')),
            (december, parts('2026-11-30T19:45:00Z', '2026-12-02T19:45:00Z')),  # okno rosnące od dawnego cutoffu
            (december, parts('2026-12-01T19:45:00Z', '2026-12-02T19:45:00Z', effective='2026-12-02T19:00:00Z')),
            # Sam koniec okna (until) inny niż planowany, przy poprawnych since i effective_until.
            (december, parts('2026-12-01T19:45:00Z', '2026-12-02T20:45:00Z', effective='2026-12-02T19:45:00Z')),
            (spring, parts('2027-03-27T19:45:00Z', '2027-03-28T19:45:00Z', effective='2027-03-28T18:45:00Z')),
            (autumn, parts('2026-10-24T19:45:00Z', '2026-10-25T19:45:00Z')),  # 24 h w UTC zamiast granic lokalnych
            (spring, parts('2027-03-27T18:45:00Z', '2027-03-28T18:45:00Z')),  # 24 h w UTC przed planowanym końcem
            (spring, parts('2027-03-27T19:45:00Z', '2027-03-28T19:45:00Z')),  # 24 h w UTC od planowanego początku
        ):
            with self.subTest(day=day, window=rejected), self.assertRaisesRegex(ValueError, 'planowanego okna'):
                delivery.validate_window(rejected, day)

    def test_partial_json_is_completed_and_second_retry_does_not_duplicate(self):
        day = date(2026, 12, 2)
        previous = '2026-12-01T19:45:00Z'
        cutoff = '2026-12-02T19:45:00Z'
        bundle = {
            'contract': 'gi-editorial-handoff/1', 'edition_date': day.isoformat(),
            'plan_status': 'CUTOFF_REACHED', 'feed_generated_at': '2026-12-02T19:54:00Z',
            'approval': {'published': False},
            'window': {'since': previous, 'until': cutoff, 'effective_until': cutoff,
                       'since_source': 'PLANNED_WINDOW', 'cutoff_local': '20:45'},
            'delivery_snapshot': {'gi_generation': 2, 'feed_sha256': 'a' * 64},
            'cases': [], 'rules': [], 'sources': [], 'source_gaps': [], 'dates_ahead': [],
            'edition_plan': {'ekspres_candidates': [], 'koneser_candidates': []},
            'statistics': {'releases': [], 'revisions_not_news': [], 'older_periods_backfilled': 0},
            'excluded': dict.fromkeys(('events_without_rights', 'cases_with_restricted_items',
                                       'statistics_without_rights', 'dates_ahead_without_rights'), 0),
        }
        frozen_json = json.dumps(bundle).encode()
        drive = FixtureDrive()
        drive.files['GI_PAKIET.json'] = frozen_json

        class FixedClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime(2026, 12, 2, 20, 54, tzinfo=tz)

        with (
            patch.object(delivery, 'Drive', return_value=drive),
            patch.object(delivery, 'datetime', FixedClock),
            patch.dict(os.environ, {'GI_DRIVE_FIRST_CLOUD_EDITION': day.isoformat(),
                                    'GI_DRIVE_OAUTH': '{}', 'GITHUB_ACTIONS': 'true'}),
            patch.object(sys, 'argv', ['Deliver-GiDrive.py', '--date', day.isoformat(), '--check-existing']),
        ):
            delivery.main()
            first = drive.files.copy()
            delivery.main()

        self.assertEqual(drive.writes, ['GI_PAKIET.md', 'MANIFEST.json', delivery.EDITORIAL_READY])
        self.assertEqual(first, drive.files)
        self.assertEqual(drive.files['GI_PAKIET.json'], frozen_json)
        ticket = json.loads(drive.files[delivery.EDITORIAL_READY])
        self.assertEqual(ticket['window'], bundle['window'])
        self.assertEqual(ticket['manifest_sha256'], delivery.sha(drive.files['MANIFEST.json']))
        self.assertEqual(ticket['generation'], bundle['delivery_snapshot']['gi_generation'])
        self.assertEqual(ticket['publication'], 'HOLD')

        with patch.object(delivery, 'datetime', FixedClock):
            proof = delivery.verify_existing_delivery(drive, 'day', day, 2)
            self.assertEqual(proof['manifest_sha256'], ticket['manifest_sha256'])
            with self.assertRaisesRegex(ValueError, 'różni się od przypięcia'):
                delivery.verify_existing_delivery(drive, 'day', day, 3)
            with self.assertRaisesRegex(SystemExit, 'przypiętego katalogu'):
                delivery.verify_existing_delivery(drive, 'day', day, 2, '0' * 64)
            incomplete = {name: data for name, data in drive.files.items() if name != delivery.EDITORIAL_READY}
            with patch.dict(drive.files, incomplete, clear=True), self.assertRaisesRegex(ValueError, 'brak dokładnego'):
                delivery.verify_existing_delivery(drive, 'day', day, 2)
        self.assertEqual(drive.writes, ['GI_PAKIET.md', 'MANIFEST.json', delivery.EDITORIAL_READY])
