"""R42 ED-D02–05 (audyt A–D Codexa): lokalne narzędzie tools/gi_editorial_handoff.py jak w portalu. Bez sieci, bez Drive, dane fikcyjne.
python -m unittest tests.test_claude_r42_editions_20261221 -v

* ED-D02/03: ponowienie zapieczętowanej daty zachowuje bajty folderu lokalnego, datowanego i pokwitowanie; inna treść tej daty = odmowa (3);
  NAJNOWSZY nie cofa się po ponownym przekazaniu starszego wydania (także przez granicę roku).
* ED-D04: zła data, niezamknięte okno (BEFORE_CUTOFF) i okno innego wydania są odrzucane przed pierwszym zapisem (2).
* ED-D05: statusy sprzed R42 (EDITION_READY_HOLD, PLAN_READY_HOLD_BUILD_FAILED) = materiał GI gotowy + wynik budowy gazety;
  manifest nowego pakietu nosi stan materiału (GI_PACKAGE_READY), nie wynik budowy.
"""
import contextlib
import hashlib
import io
import json
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
import gi_editorial_handoff as h  # noqa: E402

RIGHTS = {'sejm-votings': {'public': True, 'attribution': 'Sejm RP'}}
CUTOFFS = {'2026-11-24': '2026-11-24T19:45:00Z', '2026-11-25': '2026-11-25T19:45:00Z', '2026-11-26': '2026-11-26T19:45:00Z',
           '2026-12-31': '2026-12-31T19:45:00Z', '2027-01-01': '2027-01-01T19:45:00Z'}
PREVIOUS = {'2026-11-25': '2026-11-24', '2026-11-26': '2026-11-25', '2027-01-01': '2026-12-31', '2026-12-31': '2026-11-26'}


def feed(day, generated=None, **extra):
    since, until = CUTOFFS[PREVIOUS[day]], CUTOFFS[day]
    event = {'canonical_id': 'sejm:1', 'source_id': 'sejm-votings', 'title': 'Głosowanie nad ustawą', 'record_type': 'sejm_voting',
             'event_kind': 'głosowanie', 'topic': 'polityka-polska', 'geo': 'PL', 'importance': 4, 'official_url': 'https://www.sejm.gov.pl/x',
             'source': 'Sejm RP', 'change_kind': 'NEW', 'draft_sentence': 'Sejm przyjął ustawę.', 'payload': {},
             'verification': {'status': 'VERIFIED_OFFICIAL_SOURCE', 'checks': {}, 'confirmations': 0, 'missing': []}}
    case = {'case_id': 'gi-case:sejm:1', 'anchor': 'sejm:1', 'title': 'Ustawa', 'topic': 'polityka-polska', 'geo': ['PL'], 'importance': 6,
            'verification': 'VERIFIED', 'items': ['sejm:1'], 'linked_records': [],
            'draft': {'status': 'DRAFT_FOR_EDITOR', 'headline_suggestion': 'Ustawa', 'facts': ['f'], 'sources': ['s'],
                      'links': ['https://www.sejm.gov.pl/x'], 'format_hint': 'Ekspres + Koneser'}}
    out = {'contract': 'gi-newsroom-feed/1', 'generated_at': generated or until.replace('19:45', '19:46'), 'edition_date': day,
           'window': {'since': since, 'until': until, 'effective_until': until, 'since_source': 'PREVIOUS_EDITION_CUTOFF',
                      'cutoff_local': '20:45 Europe/Warsaw'},
           'plan_status': 'CUTOFF_REACHED', 'approval': {},
           'edition_plan': {'ekspres_candidates': ['gi-case:sejm:1'], 'koneser_candidates': ['gi-case:sejm:1'], 'app_only': [], 'held_for_check': []},
           'cases': [case], 'events': [event],
           'statistics': {'releases': [], 'releases_for_data_appendix': [], 'revisions_not_news': [], 'older_periods_backfilled': 0},
           'dates_ahead': [], 'excluded': {}, 'portal_projection': {}}
    out.update(extra)
    return out


def edition_status(day, status='GI_PACKAGE_READY', **extra):
    since, until = CUTOFFS[PREVIOUS[day]], CUTOFFS[day]
    return {'status': status, 'published': False, 'edition_date': day, 'cutoff': until,
            'window': {'since_utc': since, 'until_utc': until, 'since_source': 'PREVIOUS_EDITION_CUTOFF', 'applied_in_gi': 'SINCE_PREVIOUS_EDITION'},
            **extra}


def tree(path):
    return {str(p.relative_to(path)): p.read_bytes() for p in sorted(path.rglob('*')) if p.is_file()} if path.exists() else {}


class Editions(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.drive = self.root / 'drive'
        self.drive.mkdir()
        for name, value in (('public_rights', lambda: RIGHTS), ('source_gaps', lambda when: [])):
            patcher = patch.object(h, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def tearDown(self):
        self.tmp.cleanup()

    def run_day(self, day, feed_doc=None, status_doc=None, drive=True, preview=False):
        work = self.root / 'editions' / day
        work.mkdir(parents=True, exist_ok=True)
        (work / f'newsroom_{day}.json').write_text(json.dumps(feed_doc or feed(day)), encoding='utf-8')
        (work / 'EDITION_STATUS.json').write_text(json.dumps(status_doc or edition_status(day)), encoding='utf-8')
        argv = ['--date', day, '--source-dir', str(work), '--local-dir', str(self.root / 'handoff' / day),
                '--result-file', str(work / 'result.json')]
        if drive:
            argv += ['--drive-dir', str(self.drive)]
        if preview:
            argv.append('--allow-preview')
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = h.main(argv)
        return code, json.loads(out.getvalue().strip().splitlines()[-1])

    def alias_day(self):
        return json.loads((self.drive / 'NAJNOWSZY' / 'MANIFEST.json').read_text(encoding='utf-8'))['edition_date']

    def test_steps_1_to_3_archive_and_identical_retry_keep_bytes_and_alias(self):
        self.assertEqual(self.run_day('2026-11-25')[0], 0)
        first = (tree(self.drive / '2026-11-25'), tree(self.root / 'handoff' / '2026-11-25'))
        self.assertEqual(self.run_day('2026-11-26')[1]['status'], 'DELIVERED_TO_DRIVE')
        self.assertEqual(self.alias_day(), '2026-11-26')
        alias = tree(self.drive / 'NAJNOWSZY')
        for _ in range(2):   # identyczne 25 XI dwa razy
            code, result = self.run_day('2026-11-25')
            self.assertEqual((code, result['status']), (0, 'DELIVERED_TO_DRIVE'))
            self.assertEqual((tree(self.drive / '2026-11-25'), tree(self.root / 'handoff' / '2026-11-25')), first)
            self.assertEqual(tree(self.drive / 'NAJNOWSZY'), alias)   # bez cofnięcia aliasu

    def test_step_4_changed_content_is_refused_and_original_stays(self):
        self.assertEqual(self.run_day('2026-11-25')[0], 0)
        receipt = (self.root / 'editions' / '2026-11-25' / 'result.json').read_bytes()
        before = (tree(self.drive / '2026-11-25'), tree(self.root / 'handoff' / '2026-11-25'), tree(self.drive / 'NAJNOWSZY'))
        code, result = self.run_day('2026-11-25', feed('2026-11-25', generated='2026-11-25T20:01:00Z'))
        self.assertEqual((code, result['status'], result['error']), (3, 'REFUSED_PACKAGE_WRITE', 'different_sealed_delivery'))
        self.assertEqual((tree(self.drive / '2026-11-25'), tree(self.root / 'handoff' / '2026-11-25'), tree(self.drive / 'NAJNOWSZY')), before)
        self.assertEqual((self.root / 'editions' / '2026-11-25' / 'result.json').read_bytes(), receipt)

    def test_step_4_another_version_is_refused_by_the_drive_alone(self):
        """ED-D03: folder lokalny przepadł (albo dostarcza inny komputer), więc odmówić może tylko paczka leżąca już na Dysku."""
        self.assertEqual(self.run_day('2026-11-25')[0], 0)
        delivered = tree(self.drive / '2026-11-25')
        other = feed('2026-11-25', generated='2026-11-25T20:01:00Z')
        shutil.rmtree(self.root / 'handoff' / '2026-11-25')
        self.assertEqual(self.run_day('2026-11-25', other)[1]['status'], 'LOCAL_ONLY_DRIVE_WRITE_FAILED')
        self.assertEqual((tree(self.drive / '2026-11-25'), tree(self.drive / 'NAJNOWSZY')), (delivered, delivered))
        shutil.rmtree(self.drive / '2026-11-25')   # sam NAJNOWSZY też nie przyjmuje innej wersji swojego dnia
        self.assertEqual(self.run_day('2026-11-25', other)[1]['status'], 'LOCAL_ONLY_DRIVE_WRITE_FAILED')
        self.assertEqual(tree(self.drive / 'NAJNOWSZY'), delivered)

    def test_step_5_invalid_input_is_refused_before_any_write(self):
        cases = {
            'feed_date_mismatch': (feed('2026-11-25', edition_date='2026-11-24'), None),
            'feed_plan_not_closed': (feed('2026-11-25', plan_status='BEFORE_CUTOFF'), None),
            'feed_window_cutoff_mismatch': (feed('2026-11-26'), edition_status('2026-11-25')),   # pakiet 25 XI z oknem 26 XI
            'feed_window_invalid': (feed('2026-11-25', window={'since': '2026-11-25T19:45:00Z', 'until': '2026-11-25T19:45:00Z'}), None),
            'status_date_mismatch': (None, edition_status('2026-11-25', edition_date='2026-11-24')),
        }
        for expected, (feed_doc, status_doc) in cases.items():
            with self.subTest(expected):
                fd = feed_doc if feed_doc is not None else feed('2026-11-25')
                if expected == 'feed_window_cutoff_mismatch':
                    fd = {**fd, 'edition_date': '2026-11-25'}
                code, result = self.run_day('2026-11-25', fd, status_doc)
                self.assertEqual((code, result), (2, {'status': 'REFUSED_INVALID_INPUT', 'error': expected}))
                self.assertEqual(tree(self.drive), {})
                self.assertEqual(tree(self.root / 'handoff'), {})
                self.assertFalse((self.root / 'editions' / '2026-11-25' / 'result.json').exists())

    def test_planned_window_must_match_feed_window(self):
        status_doc = edition_status('2026-11-25')
        status_doc['window']['since_utc'] = '2026-11-23T19:45:00Z'
        self.assertEqual(self.run_day('2026-11-25', status_doc=status_doc), (2, {'status': 'REFUSED_INVALID_INPUT', 'error': 'feed_window_mismatch'}))

    def test_broken_planned_window_is_refused_before_any_write(self):
        day = '2026-11-25'
        planned = edition_status(day)['window']
        for invalid in ({'since_utc': planned['since_utc']}, {'until_utc': planned['until_utc']},
                        {**planned, 'until_utc': 'bad-date'}, [], {}, None):
            with self.subTest(window=invalid):
                self.assertEqual(self.run_day(day, status_doc=edition_status(day, window=invalid)),
                                 (2, {'status': 'REFUSED_INVALID_INPUT', 'error': 'feed_window_invalid'}))
                self.assertEqual(tree(self.drive), {})
                self.assertEqual(tree(self.root / 'handoff'), {})
                self.assertFalse((self.root / 'editions' / day / 'result.json').exists())

    def test_legacy_status_without_planned_window_is_supported(self):
        day = '2026-11-25'
        status = edition_status(day)
        del status['window']
        self.assertEqual(self.run_day(day, status_doc=status)[0], 0)

    def test_preview_stays_local_and_is_only_date_checked(self):
        status_doc = edition_status('2026-11-25', status='PREVIEW_LOCAL_ONLY')
        code, result = self.run_day('2026-11-25', feed('2026-11-25', plan_status='BEFORE_CUTOFF'), status_doc, preview=True)
        self.assertEqual((code, result['status']), (0, 'LOCAL_ONLY_PREVIEW'))
        self.assertEqual(tree(self.drive), {})
        self.assertEqual(self.run_day('2026-11-25')[1]['status'], 'DELIVERED_TO_DRIVE')   # podgląd nie blokuje zapieczętowania

    def test_step_6_legacy_build_statuses_are_material_ready(self):
        for legacy, build in (('EDITION_READY_HOLD', 'BUILT_HOLD'), ('PLAN_READY_HOLD_BUILD_FAILED', 'BUILD_FAILED')):
            self.assertEqual(h.split_status({'status': legacy}), ('GI_PACKAGE_READY', build))
        self.assertEqual(h.split_status({'status': 'GI_PACKAGE_READY', 'edition_build': {'status': 'BUILD_FAILED'}}),
                         ('GI_PACKAGE_READY', 'BUILD_FAILED'))
        self.assertEqual(h.split_status({'status': 'GI_PACKAGE_READY'}), ('GI_PACKAGE_READY', 'NOT_REQUESTED'))
        code, result = self.run_day('2026-11-25', status_doc=edition_status('2026-11-25', status='PLAN_READY_HOLD_BUILD_FAILED'))
        self.assertEqual((code, result['status']), (0, 'DELIVERED_TO_DRIVE'))
        manifest = json.loads((self.drive / '2026-11-25' / 'MANIFEST.json').read_text(encoding='utf-8'))
        self.assertEqual((manifest['edition_status'], manifest['published']), ('GI_PACKAGE_READY', False))

    def test_year_boundary_alias_does_not_go_back(self):
        self.assertEqual(self.run_day('2026-12-31')[0], 0)
        self.assertEqual(self.run_day('2027-01-01')[0], 0)
        self.assertEqual(self.run_day('2026-12-31')[0], 0)
        self.assertEqual(self.alias_day(), '2027-01-01')

    def test_step_7_partially_written_alias_is_completed(self):
        self.assertEqual(self.run_day('2026-11-25')[0], 0)
        self.assertEqual(self.run_day('2026-11-26')[0], 0)
        dated = tree(self.drive / '2026-11-26')
        # przerwanie po zapisie plików nowego pakietu, przed MANIFEST (manifest NAJNOWSZY wciąż z 25 XI)
        old_manifest = (self.drive / '2026-11-25' / 'MANIFEST.json').read_bytes()
        (self.drive / 'NAJNOWSZY' / 'MANIFEST.json').write_bytes(old_manifest)
        self.assertEqual(self.run_day('2026-11-26')[0], 0)
        self.assertEqual(tree(self.drive / 'NAJNOWSZY'), dated)

    def test_damaged_sealed_local_copy_is_not_silently_replaced(self):
        self.assertEqual(self.run_day('2026-11-25')[0], 0)
        target = self.root / 'handoff' / '2026-11-25' / 'GI_PAKIET.md'
        target.write_bytes(target.read_bytes() + b'x')
        code, result = self.run_day('2026-11-25')
        self.assertEqual((code, result['error']), (3, 'invalid_sealed_payload'))
        manifest = json.loads((self.root / 'handoff' / '2026-11-25' / 'MANIFEST.json').read_text(encoding='utf-8'))
        self.assertNotEqual(hashlib.sha256(target.read_bytes()).hexdigest(),
                            next(row['sha256'] for row in manifest['files'] if row['name'] == 'GI_PAKIET.md'))


if __name__ == '__main__':
    unittest.main()
