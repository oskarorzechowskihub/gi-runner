"""Bramka pakietu dziennego: każdy jej warunek osobno. Dotąd żaden test nie sprawdzał odmowy, więc usunięcie warunku o prywatności,
sumach albo oknie wydania przechodziło wszystkie testy. Tu pakiet jest poprawny poza jedną zmianą, a reszta (manifest, sumy) się
zgadza, żeby odmówić mógł tylko sprawdzany warunek. Dane fikcyjne, bez sieci."""
import copy
from datetime import datetime
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_claude_r42_wznowienie_renderer_20261221 as fixture  # noqa: E402

from gi_source_rights import CATALOG_PIN, SIDECAR, seal  # noqa: E402

delivery, DAY = fixture.delivery, fixture.DAY
REFUSED = (ValueError, KeyError, TypeError)
PIN = {'schema': 'sd-ecosystem-rights/1', 'version': '2026-12-02', 'sha256_read': 'c' * 64}
VIEW = {'schema': 'gi-source-rights/1', 'status': 'PENDING_OWNER', 'grants': [], 'view_of': PIN, 'sources': [
    {'source_id': 'zrodlo', 'scope': 'GI_RECORDS_ONLY', 'stage': 'PRODUCTION', 'grants': [], 'owner_decision': None, 'rule_id': 'R', 'version': 1}]}


def dump(value):
    return (json.dumps(value, ensure_ascii=False, indent=1) + '\n').encode()


def set_in(tree, path, value):
    *way, last = path.split('.')
    for key in way:
        tree = tree[key]
    if value is None:
        del tree[last]
    else:
        tree[last] = value


class Gate(unittest.TestCase):
    def setUp(self):
        self.parts = delivery.recover_package(json.dumps(fixture.bundle()).encode(), DAY)
        self.assertEqual(delivery.verify_parts(self.parts, DAY), self.parts)

    def manifest(self, change, parts=None):
        parts = dict(parts or self.parts)
        report = json.loads(parts['MANIFEST.json'])
        change(report)
        return {**parts, 'MANIFEST.json': dump(report)}

    def package(self, change):
        """Inna treść pakietu z manifestem policzonym do niej na nowo: sumy się zgadzają, zła jest tylko treść."""
        package = json.loads(self.parts['GI_PAKIET.json'])
        change(package)
        raw = json.dumps(package).encode()

        def follow(report):
            next(row for row in report['files'] if row['name'] == 'GI_PAKIET.json').update(bytes=len(raw), sha256=delivery.sha(raw))
        return {**self.manifest(follow), 'GI_PAKIET.json': raw}

    def refused(self, parts, reason=None):
        with self.assertRaisesRegex(REFUSED, reason or ''):
            delivery.verify_parts(parts, DAY)

    def test_the_manifest_must_promise_a_private_finished_edition_of_this_day(self):
        for path, value, reason in (
                ('contract', 'gi-editorial-handoff/2', 'kontrakt'), ('edition_date', '2026-12-03', 'data pakietu'),
                ('cutoff', '2026-12-02T20:44:00+01:00', 'prywatności'), ('edition_status', 'GI_PACKAGE_PARTIAL', 'prywatności'),
                ('edition_status', None, 'prywatności'), ('published', True, 'prywatności'), ('published', None, 'prywatności'),
                ('published', 0, 'prywatności'), ('approval_required', False, 'prywatności'), ('approval_required', None, 'prywatności'),
                ('approval_required', 1, 'prywatności')):
            with self.subTest(path, value=value):
                self.refused(self.manifest(lambda report: set_in(report, path, value)), reason)

    def test_no_package_before_the_edition_closes(self):
        for minute, good in ((44, False), (45, False), (46, True)):
            class Clock(datetime):
                @classmethod
                def now(cls, tz=None):
                    return datetime(2026, 12, 2, 20, minute, tzinfo=tz)
            with self.subTest(minute), patch.object(delivery, 'datetime', Clock):
                if good:
                    delivery.verify_parts(self.parts, DAY)
                else:
                    self.refused(self.parts, 'cutoffu')

    def test_the_content_must_agree_with_the_manifest(self):
        for path, value in (
                ('contract', 'gi-editorial-handoff/2'), ('edition_date', '2026-12-03'), ('approval.published', True), ('approval.published', 0),
                ('plan_status', 'OPEN'), ('window.until', '2026-12-02T19:44:00Z'), ('window.effective_until', '2026-12-02T19:44:00Z'),
                ('delivery_snapshot.gi_generation', 3), ('delivery_snapshot.feed_sha256', 'b' * 64), ('delivery_snapshot', None)):
            with self.subTest(path, value=value):
                self.refused(self.package(lambda package: set_in(package, path, value)))

    def test_the_generation_and_the_feed_sum_must_be_real(self):
        for field, both, value in (
                ('gi_generation', 'gi_generation', 0), ('gi_generation', 'gi_generation', -1), ('gi_generation', 'gi_generation', True),
                ('gi_generation', 'gi_generation', '2'), ('gi_generation', 'gi_generation', 2.0),
                ('feed_sha256', 'feed_sha256', 'A' * 64), ('feed_sha256', 'feed_sha256', 'a' * 63), ('feed_sha256', 'feed_sha256', 'a' * 65),
                ('feed_sha256', 'feed_sha256', 7), ('feed_sha256', 'feed_sha256', '')):
            with self.subTest(field, value=value):      # w obu plikach to samo, więc samo porównanie nie wystarczy
                parts = self.package(lambda package: set_in(package, 'delivery_snapshot.' + both, value))
                self.refused(self.manifest(lambda report: set_in(report, field, value), parts), 'Treść pakietu')

    def test_every_file_is_there_once_and_byte_for_byte(self):
        for name in self.parts:
            with self.subTest('brak ' + name):
                self.refused({k: v for k, v in self.parts.items() if k != name}, 'Niekompletny')
            with self.subTest('nie bajty ' + name):
                self.refused({**self.parts, name: None}, 'Niekompletny')
        self.refused({**self.parts, 'NOTATKI.txt': b'x'}, 'Niekompletny')
        for name in delivery.NAMES:
            for label, raw in (('ucięty', self.parts[name][:-1]), ('dłuższy', self.parts[name] + b'\n'),
                               ('ta sama długość', self.parts[name][:-2] + b'??')):
                with self.subTest(label + ' ' + name):
                    self.refused({**self.parts, name: raw}, 'nie zgadza się z manifestem')
        for label, change in (
                ('plik pominięty w spisie', lambda r: r['files'].pop()), ('plik dwa razy', lambda r: r['files'].append(r['files'][0])),
                ('obcy plik w spisie', lambda r: r['files'][0].update(name='NOTATKI.txt')),
                ('dwa razy ten sam zamiast drugiego', lambda r: r['files'].__setitem__(1, r['files'][0])),
                ('zła długość', lambda r: r['files'][0].update(bytes=r['files'][0]['bytes'] + 1))):
            with self.subTest(label):
                self.refused(self.manifest(change), 'anifest')

    def test_the_folder_and_the_command_go_through_the_same_gate(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            for name, raw in self.manifest(lambda report: report.update(published=True)).items():
                (folder / name).write_bytes(raw)
            for args in (['--dry-run'], ['--folder', temp]):
                with self.subTest(args), self.assertRaisesRegex(ValueError, 'prywatności'), \
                        patch.object(sys, 'argv', ['Deliver-GiDrive.py', '--date', DAY.isoformat(), '--package', temp, *args]):
                    delivery.main()
            self.assertEqual(sorted(p.name for p in folder.iterdir()), sorted(self.parts))

    def test_the_window_is_the_planned_day(self):
        for path, value in (('window.since_source', 'EXPLICIT'), ('window.since', '2026-12-01T19:44:00Z'),
                            ('window.until', '2026-12-02T19:44:00Z'), ('window.effective_until', '2026-12-02T19:44:00Z')):
            package = json.loads(self.parts['GI_PAKIET.json'])
            set_in(package, path, value)
            raw = json.dumps(package).encode()
            with self.subTest(path):
                with self.assertRaisesRegex(ValueError, 'Okno pakietu'):
                    delivery.validate_window({'GI_PAKIET.json': raw}, DAY)
                with self.assertRaisesRegex(ValueError, 'Okno pakietu'):        # odtworzenie i pokwitowanie pytają o to samo
                    delivery.recover_package(raw, DAY)
        early = self.package(lambda package: set_in(package, 'window.since', '2026-12-01T19:44:00Z'))
        delivery.verify_parts(early, DAY)                                       # początku okna pilnuje dopiero validate_window
        with self.assertRaisesRegex(ValueError, 'Okno pakietu'):
            delivery.editorial_ticket(early, DAY)

    def test_the_rights_view_belongs_to_exactly_this_package(self):
        raw = json.dumps({**fixture.bundle(), CATALOG_PIN: PIN}).encode()
        sidecar = json.dumps(VIEW).encode()
        parts = delivery.recover_package(raw, DAY, sidecar)
        self.assertEqual(sorted(parts), ['GI_PAKIET.json', 'GI_PAKIET.md', SIDECAR, 'MANIFEST.json'])
        with self.assertRaisesRegex(ValueError, 'bez jego danych'):
            delivery.recover_package(raw, DAY)
        with self.assertRaisesRegex(ValueError, 'nie zawiera przypięcia'):
            delivery.recover_package(self.parts['GI_PAKIET.json'], DAY, sidecar)

        def listed(view):
            def follow(report):
                next(row for row in report['files'] if row['name'] == SIDECAR).update(bytes=len(view), sha256=delivery.sha(view))
            return {**self.manifest(follow, parts), SIDECAR: view}
        granted = json.loads(parts[SIDECAR])
        granted['payload_sha256'] = 'd' * 64
        self.refused(listed((json.dumps(granted, ensure_ascii=False, sort_keys=True, indent=2) + '\n').encode()), 'Widok praw GI nie odpowiada')
        widened = copy.deepcopy(VIEW)
        widened['sources'][0]['grants'] = ['public_display']
        self.refused(listed(dump(widened)), 'zakres źródła')
        self.assertEqual(seal(VIEW, raw), parts[SIDECAR])

        def without(report):
            report['files'] = [row for row in report['files'] if row['name'] != SIDECAR]
        self.refused({k: v for k, v in self.manifest(without, parts).items() if k != SIDECAR}, 'Brak wymaganego widoku praw')
        with tempfile.TemporaryDirectory() as temp:
            for name, value in parts.items():
                (Path(temp) / name).write_bytes(value)
            self.assertEqual(delivery.verify_package(Path(temp), DAY), parts)
            (Path(temp) / SIDECAR).unlink()
            with self.assertRaisesRegex(ValueError, 'Manifest nie odpowiada'):
                delivery.verify_package(Path(temp), DAY)
            with self.assertRaisesRegex(SystemExit, 'przypiętego katalogu praw'):
                delivery.check_rights_pin(parts, 'e' * 64)
            with self.assertRaisesRegex(SystemExit, 'przypiętego katalogu praw'):
                delivery.check_rights_pin(self.parts, PIN['sha256_read'])
            delivery.check_rights_pin(parts, PIN['sha256_read'])


@unittest.skipUnless(sys.platform == 'linux', 'nazwę otwartego pliku podaje /proc')
class FolderSurvivesPowerLoss(unittest.TestCase):
    def test_every_file_is_on_the_disk_before_it_gets_its_name_and_the_name_too(self):
        """Zanik zasilania tuż po dostawie: plik pod właściwą nazwą nigdy nie może być pusty ani ucięty."""
        events, real = [], {name: getattr(os, name) for name in ('fsync', 'link', 'replace', 'rename')}

        def note(name):
            def call(first, *rest):
                if name == 'fsync':
                    path = os.readlink(f'/proc/self/fd/{first}')
                    events.append(('utrwalony', path, os.path.getsize(path) if os.path.isfile(path) else None))
                else:
                    events.append(('nazwany', str(first), str(rest[0])))
                return real[name](first, *rest)
            return call
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            drive = delivery.Folder(root)
            with patch.multiple(os, **{name: note(name) for name in real}):
                folder = delivery.destination(drive, DAY.isoformat(), create=True)
                drive.put(folder, 'GI_PAKIET.md', b'tresc')
            named = [i for i, event in enumerate(events) if event[0] == 'nazwany']
            self.assertEqual([Path(events[i][2]).name for i in named], ['.sd_writer', DAY.isoformat(), '.GI_PAKIET.md.sha256', 'GI_PAKIET.md'])
            for i in named:
                _, source, target = events[i]
                if Path(target).name != DAY.isoformat():
                    size = {'.sd_writer': 14, '.GI_PAKIET.md.sha256': 64, 'GI_PAKIET.md': 5}[Path(target).name]
                    self.assertIn(('utrwalony', source, size), events[:i], 'najpierw cała treść, potem nazwa')
                self.assertIn(('utrwalony', str(Path(target).parent), None), events[i:], 'nazwa też utrwalona')


if __name__ == '__main__':
    unittest.main()
