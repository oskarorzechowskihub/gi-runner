"""GI-I29: wznowienie przerwanej dostawy po zmianie renderera kończy ją na oryginalnych bajtach.

Przyczyna (audyt Codexa A–D, 21 XII 2026): deliver zapisuje kolejno GI_PAKIET.json, GI_PAKIET.md, (widok praw), MANIFEST.json
i REDAKCJA_READY.json. Gdy przebieg przerwano po JSON i MD, resume_delivery brał zamrożony JSON, ale Markdown renderował
na nowo bieżącym rendererem. Po zmianie renderera deliver słusznie odmawiał zastąpienia istniejącego MD („Odczyt po
zapisie jest niezgodny”), więc dostawa tego dnia nie mogła się już zakończyć (brak manifestu i pokwitowania).

Oczekiwanie (zapisane przed poprawką; dane fikcyjne, atrapa Drive, kontrolowany zegar, bez sieci):
- JSON i MD z renderera v1, potem renderer v2: wznowienie zapisuje tylko MANIFEST.json i pokwitowanie; MD zostaje
  w bajtach v1, manifest i pokwitowanie wskazują dokładnie te bajty; verify_existing_delivery przyjmuje dostawę;
- kolejne wznowienie niczego nie dopisuje i nie zmienia;
- uszkodzony MD (suma zapisującego niezgodna) nadal blokuje: bez manifestu i bez pokwitowania;
- bez zapisanego MD wznowienie renderuje go jak dotąd (bieżący renderer).
"""
from datetime import date, datetime
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_drive_retry as retry  # noqa: E402

delivery = retry.delivery
DAY = date(2026, 12, 2)


def bundle() -> dict:
    previous, cutoff = '2026-12-01T19:45:00Z', '2026-12-02T19:45:00Z'
    return {
        'contract': 'gi-editorial-handoff/1', 'edition_date': DAY.isoformat(),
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


class FixedClock(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime(2026, 12, 2, 20, 54, tzinfo=tz)


class DamagedDrive(retry.FixtureDrive):
    """Zapisana suma zapisującego (appProperties.sd_sha256) nie odpowiada bajtom jednego pliku."""

    def __init__(self, damaged):
        super().__init__()
        self.damaged = damaged

    def by_name(self, parent, name):
        item = super().by_name(parent, name)
        if item is not None and name == self.damaged:
            item['appProperties'] = {'sd_sha256': '0' * 64}
        return item


class ResumeAfterRendererChange(unittest.TestCase):
    def setUp(self) -> None:
        self.frozen = json.dumps(bundle()).encode()
        with patch('gi_editorial_handoff.render', return_value='# Pakiet GI\nrenderer-v1\n'):
            self.v1_md = delivery.recover_package(self.frozen, DAY)['GI_PAKIET.md']

    def interrupted(self, drive):
        drive.files['GI_PAKIET.json'] = self.frozen
        drive.files['GI_PAKIET.md'] = self.v1_md
        return drive

    def resume(self, drive, renderer='# Pakiet GI\nrenderer-v2\n'):
        with (
            patch('gi_editorial_handoff.render', return_value=renderer),
            patch.object(delivery, 'Drive', return_value=drive),
            patch.object(delivery, 'datetime', FixedClock),
            patch.dict(os.environ, {'GI_DRIVE_FIRST_CLOUD_EDITION': DAY.isoformat(),
                                    'GI_DRIVE_OAUTH': '{}', 'GITHUB_ACTIONS': 'true'}),
            patch.object(sys, 'argv', ['Deliver-GiDrive.py', '--date', DAY.isoformat(), '--check-existing']),
        ):
            delivery.main()

    def test_the_delivery_finishes_on_the_original_markdown(self) -> None:
        drive = self.interrupted(retry.FixtureDrive())
        self.resume(drive)
        self.assertEqual(drive.writes, ['MANIFEST.json', delivery.EDITORIAL_READY])
        self.assertEqual(drive.files['GI_PAKIET.md'], self.v1_md)
        manifest = json.loads(drive.files['MANIFEST.json'])
        rows = {row['name']: row for row in manifest['files']}
        self.assertEqual(rows['GI_PAKIET.md']['sha256'], delivery.sha(self.v1_md))
        self.assertEqual(rows['GI_PAKIET.json']['sha256'], delivery.sha(self.frozen))
        ticket = json.loads(drive.files[delivery.EDITORIAL_READY])
        self.assertEqual(ticket['manifest_sha256'], delivery.sha(drive.files['MANIFEST.json']))
        with patch.object(delivery, 'datetime', FixedClock):
            proof = delivery.verify_existing_delivery(drive, 'day', DAY, 2)
        self.assertEqual(proof['status'], 'VERIFIED_EXISTING_DELIVERY')

    def test_a_second_resume_changes_nothing(self) -> None:
        drive = self.interrupted(retry.FixtureDrive())
        self.resume(drive)
        first = dict(drive.files)
        self.resume(drive, renderer='# Pakiet GI\nrenderer-v3\n')
        self.assertEqual(drive.files, first)
        self.assertEqual(drive.writes, ['MANIFEST.json', delivery.EDITORIAL_READY])

    def test_a_damaged_ticket_checksum_blocks_retry_without_writing(self) -> None:
        drive = self.interrupted(DamagedDrive(delivery.EDITORIAL_READY))
        drive.files.update(delivery.recover_package(self.frozen, DAY, markdown=self.v1_md))
        drive.files[delivery.EDITORIAL_READY] = delivery.editorial_ticket(dict(drive.files), DAY)
        before = dict(drive.files)
        with self.assertRaisesRegex(ValueError, 'suma kontrolna'):
            self.resume(drive)
        self.assertEqual(drive.files, before)
        self.assertEqual(drive.writes, [])

    def test_a_damaged_markdown_still_blocks(self) -> None:
        drive = self.interrupted(DamagedDrive('GI_PAKIET.md'))
        with self.assertRaisesRegex(ValueError, 'suma kontrolna'):
            self.resume(drive)
        self.assertEqual(drive.writes, [])
        self.assertNotIn('MANIFEST.json', drive.files)
        self.assertNotIn(delivery.EDITORIAL_READY, drive.files)

    def test_without_a_written_markdown_the_current_renderer_is_used(self) -> None:
        drive = retry.FixtureDrive()
        drive.files['GI_PAKIET.json'] = self.frozen
        self.resume(drive)
        self.assertEqual(drive.writes, ['GI_PAKIET.md', 'MANIFEST.json', delivery.EDITORIAL_READY])
        self.assertEqual(drive.files['GI_PAKIET.md'], '# Pakiet GI\nrenderer-v2\n'.encode())


if __name__ == '__main__':
    unittest.main()
