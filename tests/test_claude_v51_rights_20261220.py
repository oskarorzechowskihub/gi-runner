"""V51 INT-002: stan praw źródeł wydania czytelny w pakiecie GI (JSON i Markdown). Bez sieci, katalog syntetyczny.
python -m unittest tests.test_claude_v51_rights_20261220 -v

Przypięcia katalogu praw (tools/private_editorial_scope.py) obejmują wyłącznie wydania 13–22 XII 2026. Od 23 XII
dostawa nadal buduje pakiet do prywatnego przygotowania redakcji (filtr praw źródeł GI działa), ale bez przypiętego
katalogu i bez GI_SOURCE_RIGHTS.json — do tej pory pakiet nie mówił tego redakcji wprost. Teraz:

- 22 XII z przypiętym katalogiem: PINNED, zakres zatwierdzony, zgód publicznych 0, użycie publiczne HOLD, plik praw
  nadal pieczętuje dokładną treść pakietu (nowe pole nie psuje seal/verify_sidecar);
- 23 XII bez przypięć: OUT_OF_APPROVED_RANGE z czytelnym komunikatem blokady, bez katalogu i bez pliku praw;
- 22 XII bez przypięć: MISSING_PIN (wydanie z zakresu bez praw — nie publikować);
- widok z jakąkolwiek zgodą lub decyzją nie dostaje opisu (błąd) — stan nie tworzy praw;
- samokontrola jakości wykrywa stan niezgodny z przypięciem lub nieobecny w Markdownie.

Katalog jest syntetyczny: prawdziwy katalog praw leży w prywatnym repozytorium i nie trafia do tego repozytorium.
"""
from contextlib import closing, redirect_stdout
from datetime import date, timedelta, timezone
import importlib.util
import io
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tools'))
from CloudGiWindow import planned_window  # noqa: E402
import gi_package_quality as quality  # noqa: E402
from gi_source_rights import CATALOG_PIN, SIDECAR, from_catalog, rights_status, verify_sidecar  # noqa: E402
from gi_sources.store import SourceStore  # noqa: E402


def load_tool(name):
    spec = importlib.util.spec_from_file_location(name.replace('-', '_') + '_v51_prawa', ROOT / 'tools' / f'{name}.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


build_cloud = load_tool('Build-CloudGiPackage')
delivery = load_tool('Deliver-GiDrive')
SOURCE = {'source_id': 'example', 'scope': 'GI_RECORDS_ONLY', 'stage': 'PRODUCTION',
          'rule_id': 'gi:example', 'version': 1, 'grants': [], 'owner_decision': None}


def synthetic_catalog(**changes):
    catalog = {'schema': 'sd-ecosystem-rights/1', 'version': '1.0-rc.2',
               'active_owner_decisions': [], 'gi_profiles': [dict(SOURCE)]}
    catalog.update(changes)
    return json.dumps(catalog).encode()


def clock(moment):
    class Clock(build_cloud.datetime):
        @classmethod
        def now(cls, tz=None):
            return moment.astimezone(tz)

    return Clock


class RightsStatusTests(unittest.TestCase):
    def view(self):
        raw = synthetic_catalog()
        return from_catalog(raw, delivery.sha(raw))

    def test_pinned_edition_in_range(self):
        view = self.view()
        status = rights_status(view, date(2026, 12, 22))
        self.assertEqual((status['status'], status['edition_in_approved_range'], status['public_grants'],
                          status['public_use'], status['catalog']), ('PINNED', True, 0, 'HOLD', view['view_of']))
        self.assertEqual(status['approved_private_range'], {'first': '2026-12-13', 'last': '2026-12-22'})
        self.assertIn('Brak aktywnych decyzji właściciela', status['note'])
        self.assertNotIn('poza zatwierdzonym', status['note'])

    def test_after_the_approved_range_the_status_blocks_public_use_with_a_readable_note(self):
        for day in (date(2026, 12, 23), date(2026, 12, 24), date(2026, 12, 12)):
            with self.subTest(day=day):
                status = rights_status(None, day)
                self.assertEqual((status['status'], status['edition_in_approved_range'], status['catalog'],
                                  status['public_grants'], status['public_use']),
                                 ('OUT_OF_APPROVED_RANGE', False, None, 0, 'HOLD'))
                for part in ('poza zatwierdzonym zakresem', '2026-12-13–2026-12-22', SIDECAR,
                             'wyłącznie do prywatnego przygotowania redakcji', 'nowej decyzji właściciela'):
                    self.assertIn(part, status['note'])

    def test_edition_in_range_without_pins_is_missing_pin(self):
        status = rights_status(None, date(2026, 12, 22))
        self.assertEqual((status['status'], status['edition_in_approved_range'], status['public_use']),
                         ('MISSING_PIN', True, 'HOLD'))
        self.assertIn('nie publikować', status['note'])

    def test_a_pinned_view_outside_the_range_says_so(self):
        status = rights_status(self.view(), date(2026, 12, 23))
        self.assertEqual((status['status'], status['edition_in_approved_range']), ('PINNED', False))
        self.assertIn('poza zatwierdzonym zakresem 2026-12-13–2026-12-22', status['note'])

    def test_status_never_describes_a_view_with_grants_or_decisions(self):
        for change in ({'grants': ['editorial_use']}, {'owner_decision': 'OD-1'}):
            with self.subTest(change=change):
                view = self.view()
                view['sources'][0].update(change)
                with self.assertRaisesRegex(ValueError, 'zakres źródła'):
                    rights_status(view, date(2026, 12, 22))
        view = self.view()
        view['grants'] = ['public_display']
        with self.assertRaisesRegex(ValueError, 'bez zgód'):
            rights_status(view, date(2026, 12, 22))


class CloudPackageRightsTests(unittest.TestCase):
    """Build-CloudGiPackage.main od argumentów do plików pakietu; odczyt KV i zegar podmienione jak w test_planned_window."""

    def build(self, day, catalog=None):
        start, cutoff = planned_window(day)
        now = (cutoff + timedelta(minutes=9)).astimezone(timezone.utc)
        with TemporaryDirectory() as temp:
            temp = Path(temp)
            with closing(SourceStore(temp / 'kv.sqlite3')):
                pass
            load = Mock(return_value=({'generation': 7, 'at': now.strftime('%Y-%m-%dT%H:%M:%SZ')},
                                      (temp / 'kv.sqlite3').read_bytes()))
            out = temp / 'out'
            argv = ['Build-CloudGiPackage.py', '--date', day.isoformat(), '--planned-window', '--out', str(out),
                    '--repo', str(ROOT), '--tools', str(ROOT / 'tools')]
            if catalog is not None:
                (temp / 'catalog.json').write_bytes(catalog)
                argv += ['--rights-catalog', str(temp / 'catalog.json'), '--rights-catalog-sha256', delivery.sha(catalog)]
            with patch.object(sys, 'argv', argv), patch.object(sys, 'path', list(sys.path)), \
                    patch.object(build_cloud, 'datetime', clock(now)), patch.object(build_cloud, 'load_consistent', load), \
                    patch('runner.kv.KV.from_env', return_value='kv'), redirect_stdout(io.StringIO()):
                build_cloud.main()
            parts = {path.name: path.read_bytes() for path in out.iterdir()}
        return parts, now

    def test_pinned_edition_22_december(self):
        catalog = synthetic_catalog()
        day = date(2026, 12, 22)
        parts, now = self.build(day, catalog)
        self.assertEqual(sorted(parts), ['GI_PAKIET.json', 'GI_PAKIET.md', SIDECAR, 'MANIFEST.json'])
        package = json.loads(parts['GI_PAKIET.json'])
        status = package['rights_catalog_status']
        self.assertEqual((status['status'], status['catalog']), ('PINNED', package[CATALOG_PIN]))
        self.assertIn('- Stan: **PINNED** — ' + status['note'], parts['GI_PAKIET.md'].decode())
        # Plik praw pieczętuje dokładną treść pakietu razem z nowym polem; dostawa przyjmuje komplet.
        verify_sidecar(parts[SIDECAR], parts['GI_PAKIET.json'])
        with patch.object(delivery, 'datetime', clock(now)):
            ticket = json.loads(delivery.editorial_ticket(parts, day))
        self.assertIn(SIDECAR, [entry['name'] for entry in ticket['files']])
        self.assertFalse([code for code in quality.check(package, parts['GI_PAKIET.md'].decode())['findings']
                          if code.startswith('rights_status')])

    def test_edition_23_december_has_no_rights_projection_and_a_readable_block(self):
        day = date(2026, 12, 23)
        parts, now = self.build(day)
        self.assertEqual(sorted(parts), ['GI_PAKIET.json', 'GI_PAKIET.md', 'MANIFEST.json'])
        package = json.loads(parts['GI_PAKIET.json'])
        self.assertNotIn(CATALOG_PIN, package)
        status = package['rights_catalog_status']
        self.assertEqual((status['status'], status['public_use'], status['catalog']), ('OUT_OF_APPROVED_RANGE', 'HOLD', None))
        md = parts['GI_PAKIET.md'].decode()
        self.assertIn('## Prawa źródeł', md)
        self.assertIn('- Stan: **OUT_OF_APPROVED_RANGE** — ' + status['note'], md)
        # Prywatne przygotowanie pozostaje możliwe: dostawa przyjmuje pakiet bez pliku praw.
        with patch.object(delivery, 'datetime', clock(now)):
            ticket = json.loads(delivery.editorial_ticket(parts, day))
            recovered = delivery.recover_package(parts['GI_PAKIET.json'], day)
        self.assertNotIn(SIDECAR, [entry['name'] for entry in ticket['files']])
        self.assertEqual({name: recovered[name] for name in delivery.NAMES}, {name: parts[name] for name in delivery.NAMES})
        self.assertFalse([code for code in quality.check(package, md)['findings'] if code.startswith('rights_status')])


WINDOW = {'since': '2026-12-22T19:45:00Z', 'until': '2026-12-23T19:45:00Z'}


class QualityRightsTests(unittest.TestCase):
    def package(self, pinned):
        raw = synthetic_catalog()
        view = from_catalog(raw, delivery.sha(raw))
        package = {'edition_date': '2026-12-23', 'window': WINDOW, 'rights_catalog_status': rights_status(view if pinned else None,
                                                                                     date(2026, 12, 23))}
        if pinned:
            package[CATALOG_PIN] = view['view_of']
        status = package['rights_catalog_status']
        return package, '## Prawa źródeł\n\n- Stan: **%s** — %s\n' % (status['status'], status['note'])

    def codes(self, package, md):
        return sorted(code for code in quality.check(package, md)['findings'] if code.startswith('rights_status'))

    def test_consistent_status_has_no_findings(self):
        for pinned in (True, False):
            with self.subTest(pinned=pinned):
                self.assertEqual(self.codes(*self.package(pinned)), [])

    def test_inconsistent_or_hidden_status_is_reported(self):
        package, md = self.package(False)
        self.assertEqual(self.codes(package, ''), ['rights_status_missing_in_md'])
        pinned, _ = self.package(True)
        package[CATALOG_PIN] = pinned[CATALOG_PIN]       # przypięty katalog, a stan mówi, że go nie ma
        self.assertEqual(self.codes(package, md), ['rights_status_disagrees_with_pin'])
        package, md = self.package(False)
        package['rights_catalog_status']['public_use'] = 'ALLOWED'
        self.assertEqual(self.codes(package, md), ['rights_status_claims_public_use'])
        package['rights_catalog_status']['status'] = 'APPROVED'
        self.assertEqual(self.codes(package, md), ['rights_status_unknown'])
        # Pakiet sprzed tej zmiany (bez pola) nie dostaje znaleziska.
        self.assertEqual(self.codes({'edition_date': '2026-12-19', 'window': WINDOW}, ''), [])


if __name__ == '__main__':
    unittest.main()
