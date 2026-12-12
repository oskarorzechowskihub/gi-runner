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
            incomplete = {name: data for name, data in drive.files.items() if name != delivery.EDITORIAL_READY}
            with patch.dict(drive.files, incomplete, clear=True), self.assertRaisesRegex(ValueError, 'brak dokładnego'):
                delivery.verify_existing_delivery(drive, 'day', day, 2)
        self.assertEqual(drive.writes, ['GI_PAKIET.md', 'MANIFEST.json', delivery.EDITORIAL_READY])
