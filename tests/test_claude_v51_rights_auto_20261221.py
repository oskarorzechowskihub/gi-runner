"""V51 R40: automatyczne zarządzanie prawami źródeł bez nadawania niezweryfikowanych zezwoleń. Bez sieci, dane syntetyczne.
python -m unittest tests.test_claude_v51_rights_auto_20261221 -v

Właściciel (R40): „Dokończ automatyczne zarządzanie prawami źródeł, bez nadawania niezweryfikowanych zezwoleń”.
- stan z katalogu (CATALOG_IN_FORCE) tylko w bloku bootstrapu, a blok bootstrapu sprawdzalny bajt w bajt z katalogiem;
- automatyczna obserwacja warunków (observe): idempotentna, niczego nie nadaje, zmiana warunków blokuje tylko użycia zewnętrzne;
- alarmy wygasania samej zweryfikowanej licencji terminowej;
- nowy kod alarmu nie wywraca budowy pakietu.
"""
from contextlib import redirect_stdout
from datetime import date
from hashlib import sha256
import io
import json
from pathlib import Path
import sys
import os
import subprocess
from tempfile import TemporaryDirectory
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
import gi_editorial_handoff as handoff  # noqa: E402
import gi_source_rights as rights  # noqa: E402

AT = '2026-12-21T00:00:00Z'
LATER = '2026-12-21T08:00:00Z'
TERMS_A = 'a' * 64
PRIVATE = ['automatic_fetch', 'storage', 'history', 'processing', 'combining', 'derived_analysis']


def profile(source_id, terms=TERMS_A, allowed=PRIVATE):
    return {'source_id': source_id, 'stage': 'PRODUCTION', 'basis': 'LICENCE_OR_TERMS', 'attribution': 'Źródło: ' + source_id,
            'obligations': 'Podać źródło.',
            'publisher_terms': {'url': 'https://example.invalid/terms/' + source_id, 'sha256': terms, 'checked_at': '2026-12-11',
                                'assessment': {'automatic_fetch': 'TAK'}},
            'in_force_today': {'allowed': allowed, 'blocked': [], 'environment': 'PRODUCTION'}}


def catalog():
    raw = json.dumps({'schema': 'sd-ecosystem-rights/1', 'version': '1.0-rc.2', 'active_owner_decisions': [],
                      'gi_profiles': [profile('alpha'), profile('beta', terms=None)]}, ensure_ascii=False).encode()
    return raw, sha256(raw).hexdigest()


def boot():
    raw, digest = catalog()
    return rights.bootstrap_ledger(raw, digest, AT, 'bootstrap')


def grant(source_id, use, basis='OWNER_DECISION', terms=TERMS_A, valid_until=None, allowed=True):
    return {'kind': 'PERMISSION', 'source_id': source_id, 'use': use, 'allowed': allowed, 'basis': basis,
            'decision_ref': 'OD-TEST-R40', 'terms_sha256': terms, 'valid_from': '2026-12-21', 'valid_until': valid_until,
            'conditions': 'Podać źródło.'}


class CatalogGrantTests(unittest.TestCase):
    def test_catalog_grant_after_bootstrap_is_refused_but_a_denial_is_recorded(self):
        raw = boot()
        rights.load_ledger(raw)
        revoked = rights.record_event(raw, {'kind': 'REVOCATION', 'source_id': 'alpha', 'use': 'storage',
                                            'decision_ref': 'OD-TEST-R40', 'reason': 'test'}, LATER, 'owner')
        with self.assertRaisesRegex(ValueError, 'bloku bootstrapu'):     # przywrócenie „z katalogu” po odwołaniu
            rights.record_event(revoked, grant('alpha', 'storage', basis='CATALOG_IN_FORCE'), LATER, 'owner')
        with self.assertRaisesRegex(ValueError, 'bloku bootstrapu'):     # nowe użycie wewnętrzne „z katalogu”
            rights.record_event(raw, grant('beta', 'storage', basis='CATALOG_IN_FORCE', terms=None), LATER, 'owner')
        denied = rights.record_event(raw, grant('alpha', 'processing', basis='CATALOG_IN_FORCE', allowed=False), LATER, 'owner')
        self.assertFalse(rights.evaluate(rights.load_ledger(denied), 'alpha', 'processing', date(2026, 12, 22))['allowed'])

    def test_forged_catalog_grant_inside_the_bootstrap_window_is_caught_against_the_catalog(self):
        catalog_raw, digest = catalog()
        raw = boot()
        self.assertEqual(rights.verify_bootstrap(raw, catalog_raw, digest), raw.count(b'\n'))
        # ten sam czas i wykonawca co nagłówek — reguła bloku tego nie odróżni, porównanie z katalogiem tak
        forged = rights.append_event(raw, grant('beta', 'storage', basis='CATALOG_IN_FORCE', terms=None), AT, 'bootstrap')
        rights.load_ledger(forged)                                  # sam rejestr nie odróżni dopisku w oknie bootstrapu…
        with self.assertRaisesRegex(ValueError, 'bootstrapu'):     # …porównanie z przypiętym katalogiem tak
            rights.verify_bootstrap(forged, catalog_raw, digest)
        later = rights.append_event(raw, grant('beta', 'storage', basis='OWNER_DECISION', terms=None), LATER, 'owner')
        self.assertEqual(rights.verify_bootstrap(later, catalog_raw, digest), raw.count(b'\n'))
        tampered = raw.replace(b'"use":"storage"', b'"use":"redistributio"', 1)
        with self.assertRaises(ValueError):
            rights.verify_bootstrap(tampered, catalog_raw, digest)
        other_raw, other_digest = (lambda r: (r, sha256(r).hexdigest()))(catalog_raw.replace(b'1.0-rc.2', b'1.0-rc.3'))
        with self.assertRaisesRegex(ValueError, 'bootstrapu'):
            rights.verify_bootstrap(raw, other_raw, other_digest)

    def test_record_event_refuses_bookkeeping_fields_and_unknown_kinds(self):
        raw = boot()
        with self.assertRaisesRegex(ValueError, 'zapis tylko'):
            rights.record_event(raw, {'kind': 'LEDGER', 'schema': rights.LEDGER_SCHEMA, 'note': 'x'}, LATER, 'owner')
        with self.assertRaisesRegex(ValueError, 'nadaje zapis'):
            rights.record_event(raw, {**grant('alpha', 'public_display'), 'seq': 99}, LATER, 'owner')


class ObserveTests(unittest.TestCase):
    def test_observation_is_idempotent_and_blocks_only_outward_use(self):
        raw = rights.record_event(boot(), grant('alpha', 'public_display'), LATER, 'owner')
        url = 'https://example.invalid/terms/alpha'
        new, changed = rights.observe_terms(raw, 'alpha', url, b'Nowe warunki', '2026-12-22', '2026-12-22T06:00:00Z', 'monitor')
        self.assertTrue(changed)
        state, day = rights.load_ledger(new), date(2026, 12, 22)
        self.assertEqual(rights.evaluate(state, 'alpha', 'public_display', day)['reason'], 'TERMS_CHANGED')
        self.assertEqual(rights.evaluate(state, 'alpha', 'storage', day)['reason'], 'ALLOWED_TERMS_CHANGED_REVIEW')
        self.assertIn(('error', 'TERMS_CHANGED'), {(a['level'], a['code']) for a in rights.watch(state, day)})
        self.assertEqual(state['sources']['alpha']['terms']['assessment'], {'automatic_fetch': 'TAK'})
        again, changed_again = rights.observe_terms(new, 'alpha', url, b'Nowe warunki', '2026-12-23', '2026-12-23T06:00:00Z', 'monitor')
        self.assertFalse(changed_again)
        self.assertEqual(again, new)
        with self.assertRaisesRegex(ValueError, 'jawnie'):
            rights.observe_terms(new, 'gamma', url, b'x', '2026-12-22', '2026-12-22T06:00:00Z', 'monitor')

    def test_observation_never_grants(self):
        raw = boot()
        new, _ = rights.observe_terms(raw, 'beta', 'https://example.invalid/terms/beta', b'Warunki beta', '2026-12-22',
                                      '2026-12-22T06:00:00Z', 'monitor')
        before = rights.load_ledger(raw)['sources']['beta']['permissions']
        after = rights.load_ledger(new)['sources']['beta']['permissions']
        self.assertEqual(before, after)
        self.assertFalse(rights.evaluate(rights.load_ledger(new), 'beta', 'public_display', date(2026, 12, 22))['allowed'])


class LicenceExpiryTests(unittest.TestCase):
    def test_term_licence_expiry_is_reported_ahead_and_after(self):
        raw = rights.record_event(boot(), {'kind': 'TERMS_VERIFIED', 'source_id': 'alpha', 'terms_sha256': TERMS_A,
                                           'license': 'Umowa terminowa', 'perpetual': False, 'valid_until': '2026-12-31',
                                           'evidence': 'test:umowa'}, LATER, 'owner')
        state = rights.load_ledger(raw)
        codes = lambda day: {(a['code'], a.get('days_left')) for a in rights.watch(state, day) if a['source_id'] == 'alpha'}
        self.assertIn(('LICENSE_EXPIRING', 10), codes(date(2026, 12, 21)))
        self.assertIn(('LICENSE_EXPIRED', None), codes(date(2027, 1, 1)))
        self.assertFalse({c for c, _ in codes(date(2026, 12, 1))} & {'LICENSE_EXPIRING', 'LICENSE_EXPIRED'})

    def test_perpetual_licence_never_gets_an_expiry_alert(self):
        raw = rights.record_event(boot(), {'kind': 'TERMS_VERIFIED', 'source_id': 'alpha', 'terms_sha256': TERMS_A,
                                           'license': 'CC BY 4.0', 'perpetual': True, 'valid_until': None,
                                           'evidence': 'test:cc'}, LATER, 'owner')
        state = rights.load_ledger(raw)
        for day in (date(2026, 12, 21), date(2030, 1, 1)):
            self.assertFalse({a['code'] for a in rights.watch(state, day)} & {'LICENSE_EXPIRING', 'LICENSE_EXPIRED'})

    def test_every_alert_code_renders_and_an_unknown_one_does_not_break_the_package(self):
        for alert in ({'level': 'warning', 'code': 'LICENSE_EXPIRING', 'source_id': 's', 'valid_until': '2026-12-31', 'days_left': 3},
                      {'level': 'warning', 'code': 'LICENSE_EXPIRED', 'source_id': 's', 'valid_until': '2026-12-01'},
                      {'level': 'warning', 'code': 'NEW_FUTURE_CODE', 'source_id': 's'}):
            line = handoff.ledger_alert_line(alert)
            self.assertTrue(line.startswith('- WARNING `s`') and alert['code'] in line or 'licencja' in line, line)


class CliTests(unittest.TestCase):
    def run_cli(self, *argv):
        out = io.StringIO()
        with redirect_stdout(out):
            code = rights.main(list(argv))
        return code, out.getvalue()

    def test_append_observe_and_check_against_catalog(self):
        with TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            catalog_raw, digest = catalog()
            (tmp / 'k.json').write_bytes(catalog_raw)
            raw = boot()
            (tmp / 'r0.jsonl').write_bytes(raw)
            (tmp / 'e.json').write_text(json.dumps(grant('alpha', 'public_display')), encoding='utf-8')
            code, out = self.run_cli('append', '--ledger', str(tmp / 'r0.jsonl'), '--sha256', sha256(raw).hexdigest(),
                                     '--event', str(tmp / 'e.json'), '--at', LATER, '--actor', 'owner', '--out', str(tmp / 'r1.jsonl'))
            r1 = (tmp / 'r1.jsonl').read_bytes()
            self.assertEqual((code, json.loads(out)['sha256']), (0, sha256(r1).hexdigest()))
            self.assertEqual((tmp / 'r0.jsonl').read_bytes(), raw)                # przypięta wersja nietknięta
            (tmp / 'terms.html').write_bytes(b'<p>warunki</p>')
            code, out = self.run_cli('observe', '--ledger', str(tmp / 'r1.jsonl'), '--sha256', sha256(r1).hexdigest(),
                                     '--source-id', 'alpha', '--url', 'https://example.invalid/terms/alpha',
                                     '--terms-file', str(tmp / 'terms.html'), '--checked-at', '2026-12-22',
                                     '--at', '2026-12-22T06:00:00Z', '--actor', 'monitor', '--out', str(tmp / 'r2.jsonl'))
            self.assertTrue(json.loads(out)['changed'])
            r2 = (tmp / 'r2.jsonl').read_bytes()
            code, out = self.run_cli('check', '--ledger', str(tmp / 'r2.jsonl'), '--sha256', sha256(r2).hexdigest(),
                                     '--previous', str(tmp / 'r1.jsonl'), '--catalog', str(tmp / 'k.json'), '--catalog-sha256', digest)
            self.assertEqual((code, json.loads(out)['bootstrap_events']), (0, raw.count(b'\n')))
            with self.assertRaises(SystemExit):                                   # nadpisanie przypiętej wersji
                self.run_cli('append', '--ledger', str(tmp / 'r2.jsonl'), '--sha256', sha256(r2).hexdigest(),
                             '--event', str(tmp / 'e.json'), '--at', LATER, '--actor', 'owner', '--out', str(tmp / 'r2.jsonl'))
            (tmp / 'bad.json').write_text(json.dumps(grant('beta', 'storage', basis='CATALOG_IN_FORCE', terms=None)), encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'bloku bootstrapu'):
                self.run_cli('append', '--ledger', str(tmp / 'r2.jsonl'), '--sha256', sha256(r2).hexdigest(),
                             '--event', str(tmp / 'bad.json'), '--at', '2026-12-22T07:00:00Z', '--actor', 'owner',
                             '--out', str(tmp / 'r3.jsonl'))
            self.assertFalse((tmp / 'r3.jsonl').exists())


WORKFLOW = yaml.load((ROOT / '.github/workflows/gi-drive-daily.yml').read_bytes(), Loader=yaml.BaseLoader)
STEPS = WORKFLOW['jobs']['drive']['steps']
LEDGER_STEP = next(step for step in STEPS if step.get('id') == 'ledger')
DELIVERY = next(step for step in STEPS if step.get('name') == 'Odbierz bazę i dostarcz pakiet redakcyjny')


class DeliveryWiringTests(unittest.TestCase):
    STUB = ('python() { printf "%s\\n" "$*"; }\n'
            'gh() { if [[ "$*" == *"--jq .private"* ]]; then printf "%s\\n" "$HARNESS_PRIVATE"; '
            'else [[ "$*" == *"private-gi-rights/REJESTR_PRAW_ZRODEL.jsonl?ref=$RIGHTS_LEDGER_COMMIT"* ]] && '
            'printf "%s" "$HARNESS_LEDGER"; fi; }\n')

    def shell(self, source, environment):
        return subprocess.run(['bash', '-e', '-o', 'pipefail', '-c', source], cwd=ROOT, text=True, capture_output=True,
                              env={**os.environ, **environment}, check=False)

    def test_ledger_step_runs_only_when_the_owner_pins_it_and_only_after_the_existing_check(self):
        self.assertIn("steps.existing_delivery.outputs.needs_package == 'true'", LEDGER_STEP['if'])
        self.assertIn("vars.GI_DRIVE_RIGHTS_LEDGER_COMMIT != ''", LEDGER_STEP['if'])
        self.assertIn("vars.GI_DRIVE_RIGHTS_LEDGER_SHA256 != ''", LEDGER_STEP['if'])
        self.assertLess(STEPS.index(LEDGER_STEP), STEPS.index(DELIVERY))
        self.assertEqual(DELIVERY['env']['RIGHTS_LEDGER_SHA256'], '${{ steps.ledger.outputs.sha256 }}')

    def test_pinned_ledger_is_verified_and_passed_to_the_build_never_to_delivery(self):
        with TemporaryDirectory() as folder:
            raw = boot().decode()
            digest = sha256(raw.encode()).hexdigest()
            output = Path(folder) / 'output'
            env = {'SD_GI_EDITION': '2026-12-23', 'RUNNER_TEMP': Path(folder).as_posix(), 'GITHUB_OUTPUT': output.as_posix(),
                   'RIGHTS_LEDGER_COMMIT': 'a' * 40, 'RIGHTS_LEDGER_SHA256': digest, 'RIGHTS_CATALOG_SHA256': '',
                   'SD_PUBLISHER_REPOSITORY': 'oskarorzechowskihub/swiat-dzisiaj-portal', 'HARNESS_PRIVATE': 'true',
                   'HARNESS_LEDGER': raw}
            for override in ({'RIGHTS_LEDGER_COMMIT': ''}, {'RIGHTS_LEDGER_SHA256': ''}, {'RIGHTS_LEDGER_SHA256': 'wrong'},
                             {'HARNESS_PRIVATE': 'false'}, {'HARNESS_LEDGER': raw + 'x'},
                             {'SD_PUBLISHER_REPOSITORY': 'owner/other-private-repo'}):
                with self.subTest(override=list(override)):
                    self.assertNotEqual(self.shell(self.STUB + LEDGER_STEP['run'], {**env, **override}).returncode, 0)
            fetched = self.shell(self.STUB + LEDGER_STEP['run'], env)
            self.assertEqual(fetched.returncode, 0, fetched.stderr)
            self.assertEqual((Path(folder) / 'gi-rights-ledger.jsonl').read_text(), raw)
            self.assertIn('sha256=' + digest, output.read_text())
            delivered = self.shell(self.STUB + DELIVERY['run'], env)
            self.assertEqual(delivered.returncode, 0, delivered.stderr)
            build = next(line for line in delivered.stdout.splitlines() if 'Build-CloudGiPackage.py' in line)
            deliver = next(line for line in delivered.stdout.splitlines() if '--package' in line)
            self.assertIn('--rights-ledger %s/gi-rights-ledger.jsonl --rights-ledger-sha256 %s' % (Path(folder).as_posix(), digest), build)
            self.assertNotIn('ledger', deliver)
            unpinned = self.shell(self.STUB + DELIVERY['run'], {**env, 'RIGHTS_LEDGER_SHA256': ''})
            self.assertEqual(unpinned.returncode, 0, unpinned.stderr)
            self.assertNotIn('--rights-ledger', unpinned.stdout)                 # bez przypięcia dostawa jak dotąd


if __name__ == '__main__':
    unittest.main()
