"""V51 R39: rejestr praw źródeł sd-source-rights-ledger/1 (tools/gi_source_rights.py). Bez sieci, dane syntetyczne.
python -m unittest tests.test_claude_v51_rights_ledger_20261220 -v

Właściciel (R39): ewidencja licencji i warunków każdego źródła; rozróżnienie zbierania, prywatnego użycia, opracowania
redakcyjnego i publikacji; automatyczne wykrywanie wygasających zezwoleń; bez sztucznych terminów dla zweryfikowanych
licencji bezterminowych; blokada tylko niedozwolonego użycia; zachowana historia decyzji, dowodów i zmian warunków.

Prawdziwy rejestr i katalog leżą w prywatnym repozytorium; tu tylko syntetyczne źródła.
"""
from contextlib import closing, redirect_stdout
from datetime import date, timedelta, timezone
from hashlib import sha256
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
import gi_editorial_handoff as handoff  # noqa: E402
import gi_package_quality as quality  # noqa: E402
import gi_source_rights as rights  # noqa: E402
from gi_sources.store import SourceStore  # noqa: E402

AT = '2026-12-20T23:00:00Z'
TERMS_A = 'a' * 64
TERMS_A2 = 'b' * 64
PRIVATE = ['automatic_fetch', 'storage', 'history', 'processing', 'combining', 'derived_analysis']


def profile(source_id, stage='PRODUCTION', terms=TERMS_A, allowed=PRIVATE + ['public_display'], assessment=True):
    return {'source_id': source_id, 'stage': stage, 'basis': 'LICENCE_OR_TERMS', 'attribution': 'Źródło: ' + source_id,
            'obligations': 'Podać źródło.',
            'publisher_terms': {'url': 'https://example.invalid/terms/' + source_id, 'sha256': terms,
                                'checked_at': '2026-12-11',
                                'assessment': {'automatic_fetch': 'TAK', 'public_display': 'TAK, pod warunkami',
                                               'unknown_channel': 'pominąć'} if assessment else None},
            'in_force_today': {'allowed': allowed, 'blocked': [], 'environment': stage}}


def catalog(*profiles, **changes):
    data = {'schema': 'sd-ecosystem-rights/1', 'version': '1.0-rc.2', 'active_owner_decisions': [],
            'gi_profiles': list(profiles) or [profile('alpha'), profile('beta', terms=None, allowed=PRIVATE),
                                              profile('lab', stage='LAB', assessment=False)]}
    data.update(changes)
    raw = json.dumps(data, ensure_ascii=False).encode()
    return raw, sha256(raw).hexdigest()


def boot(*profiles):
    raw, digest = catalog(*profiles)
    return rights.bootstrap_ledger(raw, digest, AT, 'test')


def grant(source_id, use, valid_until=None, terms=TERMS_A, basis='OWNER_DECISION', allowed=True, valid_from='2026-12-20'):
    return {'kind': 'PERMISSION', 'source_id': source_id, 'use': use, 'allowed': allowed, 'basis': basis,
            'decision_ref': 'OD-TEST-1', 'terms_sha256': terms, 'valid_from': valid_from, 'valid_until': valid_until,
            'conditions': 'Podać źródło.'}


def observed(source_id, terms):
    return {'kind': 'TERMS_OBSERVED', 'source_id': source_id, 'url': 'https://example.invalid/terms/' + source_id,
            'terms_sha256': terms, 'checked_at': '2026-12-21', 'assessment': {}, 'attribution': 'Źródło',
            'obligations': '', 'basis_kind': 'LICENCE_OR_TERMS', 'evidence': 'test:' + source_id}


def verified(source_id, terms=TERMS_A, perpetual=True, valid_until=None):
    return {'kind': 'TERMS_VERIFIED', 'source_id': source_id, 'terms_sha256': terms, 'license': 'CC BY 4.0',
            'perpetual': perpetual, 'valid_until': valid_until, 'evidence': 'test:verified'}


def add(raw, *events):
    for event in events:
        raw = rights.append_event(raw, event, '2026-12-21T08:00:00Z', 'owner')
    return raw


class BootstrapTests(unittest.TestCase):
    def test_bootstrap_records_terms_and_status_quo_without_any_outward_permission(self):
        state = rights.load_ledger(boot())
        alpha, beta, lab = (state['sources'][sid] for sid in ('alpha', 'beta', 'lab'))
        self.assertEqual(sorted(alpha['permissions']), sorted(PRIVATE))        # public_display z katalogu NIE jest zgodą
        self.assertEqual({p['basis'] for p in alpha['permissions'].values()}, {'CATALOG_IN_FORCE'})
        self.assertEqual(lab['permissions'], {})                               # LAB: tylko obserwacja warunków
        self.assertEqual(alpha['terms']['assessment'], {'automatic_fetch': 'TAK', 'public_display': 'TAK, pod warunkami'})
        self.assertIsNone(beta['terms']['terms_sha256'])
        self.assertIn('brak sumy warunków', beta['terms']['evidence'])
        day = date(2026, 12, 23)
        status = rights.class_status(state, 'alpha', day)
        self.assertEqual({name: s['state'] for name, s in status.items()},
                         {'collection': 'ALLOWED', 'private_use': 'ALLOWED', 'editorial': 'BLOCKED', 'public': 'BLOCKED'})
        self.assertEqual(status['public']['uses']['public_display'], 'NO_RECORD')
        self.assertEqual(rights.private_permitted(state, day), {'alpha', 'beta'})
        self.assertEqual(boot(), boot())                                       # deterministyczny zapis

    def test_bootstrap_refuses_catalog_with_owner_decisions_or_wrong_sum(self):
        raw, digest = catalog(active_owner_decisions=[{'id': 'OD-1'}])
        with self.assertRaisesRegex(ValueError, 'bez aktywnych decyzji'):
            rights.bootstrap_ledger(raw, digest, AT, 'test')
        raw, digest = catalog()
        with self.assertRaisesRegex(ValueError, 'przypiętą sumą'):
            rights.bootstrap_ledger(raw, '0' * 64, AT, 'test')

    def test_watch_reports_missing_evidence_and_unverified_terms_without_inventing_expiry(self):
        alerts = rights.watch(rights.load_ledger(boot()), date(2026, 12, 23))
        self.assertEqual([(a['level'], a['code'], a['source_id']) for a in alerts],
                         [('warning', 'TERMS_EVIDENCE_MISSING', 'beta'), ('info', 'UNVERIFIED_TERMS', 'alpha'),
                          ('info', 'UNVERIFIED_TERMS', 'beta')])
        self.assertFalse([a for a in alerts if a['code'] in ('EXPIRING', 'EXPIRED')])


class IntegrityTests(unittest.TestCase):
    def test_any_change_to_history_is_rejected(self):
        raw = boot()
        lines = raw.split(b'\n')[:-1]
        cases = {
            'zmieniony bajt': b'\n'.join(lines[:3] + [lines[3].replace(b'"allowed":true', b'"allowed":false')] + lines[4:]) + b'\n',
            'zamiana kolejności': b'\n'.join(lines[:2] + [lines[3], lines[2]] + lines[4:]) + b'\n',
            'usunięty wiersz': b'\n'.join(lines[:2] + lines[3:]) + b'\n',
            'spacja w zapisie': b'\n'.join(lines[:1] + [lines[1].replace(b'":', b'": ', 1)] + lines[2:]) + b'\n',
            # ostatni wiersz nie ma następnika w łańcuchu: tylko zapis kanoniczny chroni go przed dwuznacznością
            'spacja w ostatnim wierszu': b'\n'.join(lines[:-1] + [lines[-1].replace(b'":', b'": ', 1)]) + b'\n',
            'brak końca wiersza': raw[:-1],
            'powtórzony klucz': b'\n'.join(lines[:1] + [lines[1][:-1] + b',"seq":1}'] + lines[2:]) + b'\n',
            'NaN': b'\n'.join(lines[:1] + [lines[1].replace(b'"seq":1', b'"seq":NaN')] + lines[2:]) + b'\n',
        }
        for name, bad in cases.items():
            with self.subTest(name=name), self.assertRaises(ValueError):
                rights.load_ledger(bad)

    def test_new_version_must_extend_the_previous_one(self):
        old = boot()
        new = add(old, grant('alpha', 'public_display', '2026-12-30'))
        self.assertEqual(rights.check_extension(old, new)['events'], rights.load_ledger(old)['events'] + 1)
        rewritten = boot(profile('alpha'), profile('beta', terms=None, allowed=PRIVATE))   # inna historia, poprawna sama w sobie
        rights.load_ledger(rewritten)
        with self.assertRaisesRegex(ValueError, 'historii'):
            rights.check_extension(old, rewritten)
        with self.assertRaisesRegex(ValueError, 'historii'):
            rights.check_extension(new, old)                                  # cofnięcie = utrata zdarzenia

    def test_pinned_sum_is_enforced(self):
        raw = boot()
        self.assertEqual(rights.load_ledger(raw, sha256(raw).hexdigest())['sha256_read'], sha256(raw).hexdigest())
        with self.assertRaisesRegex(ValueError, 'przypiętą sumą'):
            rights.load_ledger(raw, '0' * 64)


class RulesTests(unittest.TestCase):
    def test_outward_use_only_by_explicit_owner_decision_on_evidenced_terms(self):
        raw = boot()
        for basis in ('CATALOG_IN_FORCE', 'VERIFIED_TERMS'):
            for use in ('public_display', 'editorial_use', 'redistribution'):
                with self.subTest(basis=basis, use=use), self.assertRaisesRegex(ValueError, 'decyzją właściciela'):
                    add(raw, grant('alpha', use, basis=basis))
        with self.assertRaisesRegex(ValueError, 'z dowodem'):
            add(raw, grant('beta', 'public_display', terms=None))
        add(raw, grant('alpha', 'public_display', basis='CATALOG_IN_FORCE', allowed=False))   # zapis odmowy jest dozwolony

    def test_verified_perpetual_licence_has_no_artificial_expiry(self):
        raw = add(boot(), verified('alpha'))
        with self.assertRaisesRegex(ValueError, 'sztuczny termin'):
            add(raw, grant('alpha', 'processing', '2027-01-31', basis='VERIFIED_TERMS'))
        with self.assertRaisesRegex(ValueError, 'bezterminowa'):
            add(boot(), verified('alpha', valid_until='2027-12-31'))
        state = rights.load_ledger(add(raw, grant('alpha', 'processing', basis='VERIFIED_TERMS')))
        for day in (date(2026, 12, 23), date(2031, 1, 1)):
            self.assertEqual(rights.evaluate(state, 'alpha', 'processing', day)['reason'], 'ALLOWED')
        self.assertFalse([a for a in rights.watch(state, date(2031, 1, 1)) if a['code'] in ('EXPIRING', 'EXPIRED')])

    def test_term_licence_bounds_the_permission(self):
        raw = add(boot(), verified('alpha', perpetual=False, valid_until='2027-06-30'))
        for until in (None, '2027-07-01'):
            with self.subTest(until=until), self.assertRaisesRegex(ValueError, 'termin licencji'):
                add(raw, grant('alpha', 'processing', until, basis='VERIFIED_TERMS'))
        with self.assertRaisesRegex(ValueError, 'ostatnio zaobserwowanych'):
            add(boot(), verified('alpha', terms=TERMS_A2))
        with self.assertRaisesRegex(ValueError, 'ostatnio zaobserwowanych'):
            add(boot(), verified('beta', terms=TERMS_A))                     # warunki bez dowodu nie dają się zweryfikować
        with self.assertRaisesRegex(ValueError, 'przed początkiem'):
            add(boot(), grant('alpha', 'public_display', '2026-12-19'))


class ExpiryAndScopeTests(unittest.TestCase):
    def setUp(self):
        self.raw = add(boot(), grant('alpha', 'public_display', '2026-12-30'))
        self.state = rights.load_ledger(self.raw)

    def test_expiring_permission_is_detected_ahead_and_blocks_only_that_use(self):
        alerts = rights.watch(self.state, date(2026, 12, 20))
        self.assertIn({'level': 'warning', 'code': 'EXPIRING', 'source_id': 'alpha', 'use': 'public_display',
                       'valid_until': '2026-12-30', 'days_left': 10}, alerts)
        self.assertFalse([a for a in rights.watch(self.state, date(2026, 12, 20), horizon_days=9) if a['code'] == 'EXPIRING'])
        self.assertTrue(rights.evaluate(self.state, 'alpha', 'public_display', date(2026, 12, 30))['allowed'])
        after = date(2026, 12, 31)
        check = rights.evaluate(self.state, 'alpha', 'public_display', after)
        self.assertEqual((check['allowed'], check['reason']), (False, 'EXPIRED'))
        self.assertIn({'level': 'warning', 'code': 'EXPIRED', 'source_id': 'alpha', 'use': 'public_display',
                       'valid_until': '2026-12-30'}, rights.watch(self.state, after))
        status = rights.class_status(self.state, 'alpha', after)
        self.assertEqual((status['collection']['state'], status['private_use']['state'], status['public']['state']),
                         ('ALLOWED', 'ALLOWED', 'BLOCKED'))
        self.assertIn('alpha', rights.private_permitted(self.state, after))   # proces redakcyjny nie staje
        before = rights.evaluate(rights.load_ledger(add(boot(), grant('alpha', 'public_display', valid_from='2027-01-01'))),
                                 'alpha', 'public_display', date(2026, 12, 31))
        self.assertEqual(before['reason'], 'NOT_YET_VALID')

    def test_changed_terms_block_outward_use_but_not_private_use(self):
        state = rights.load_ledger(add(self.raw, observed('alpha', TERMS_A2)))
        day = date(2026, 12, 22)
        self.assertEqual(rights.evaluate(state, 'alpha', 'public_display', day)['reason'], 'TERMS_CHANGED')
        check = rights.evaluate(state, 'alpha', 'processing', day)
        self.assertEqual((check['allowed'], check['reason']), (True, 'ALLOWED_TERMS_CHANGED_REVIEW'))
        codes = [(a['level'], a['code']) for a in rights.watch(state, day) if a['source_id'] == 'alpha']
        # zewnętrzne użycie stoi (error), prywatne trwa z przeglądem warunków (jeden warning na źródło)
        self.assertEqual(codes, [('error', 'TERMS_CHANGED'), ('warning', 'TERMS_CHANGED_REVIEW'), ('info', 'UNVERIFIED_TERMS')])
        self.assertIn('alpha', rights.private_permitted(state, day))
        history = state['sources']['alpha']['history']
        self.assertEqual(history, sorted(history))
        self.assertEqual(len(history), 1 + 6 + 1 + 1)                          # warunki, 6 zgód, decyzja, nowe warunki

    def test_revocation_removes_only_that_source_and_keeps_history(self):
        revoke = {'kind': 'REVOCATION', 'source_id': 'beta', 'use': 'processing', 'decision_ref': 'OD-TEST-2',
                  'reason': 'Wydawca wycofał zgodę.'}
        state = rights.load_ledger(add(self.raw, revoke))
        day = date(2026, 12, 23)
        self.assertEqual(rights.evaluate(state, 'beta', 'processing', day)['reason'], 'REVOKED')
        self.assertEqual(rights.private_permitted(state, day), {'alpha'})
        with self.assertRaisesRegex(ValueError, 'bez wcześniejszego wpisu'):
            add(self.raw, {**revoke, 'use': 'public_display'})
        self.assertEqual(state['events'], rights.load_ledger(self.raw)['events'] + 1)

    def test_cli_watch_exit_code_marks_only_errors(self):
        with TemporaryDirectory() as temp:
            for raw, expected in ((self.raw, 0), (add(self.raw, observed('alpha', TERMS_A2)), 1)):
                path = Path(temp) / 'ledger.jsonl'
                path.write_bytes(raw)
                with redirect_stdout(io.StringIO()) as out:
                    code = rights.main(['watch', '--ledger', str(path), '--sha256', sha256(raw).hexdigest(),
                                        '--date', '2026-12-22'])
                self.assertEqual(code, expected)
                self.assertEqual(json.loads(out.getvalue())['date'], '2026-12-22')
            with self.assertRaisesRegex(SystemExit, 'przypiętą sumą'):
                rights.main(['check', '--ledger', str(path), '--sha256', '0' * 64])


def load_tool(name):
    spec = importlib.util.spec_from_file_location(name.replace('-', '_') + '_r39_rejestr', ROOT / 'tools' / f'{name}.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


build_cloud = load_tool('Build-CloudGiPackage')


def clock(moment):
    class Clock(build_cloud.datetime):
        @classmethod
        def now(cls, tz=None):
            return moment.astimezone(tz)

    return Clock


class PackageLedgerTests(unittest.TestCase):
    """Build-CloudGiPackage: rejestr tylko zawęża prywatną dostawę i podaje alarmy; bez rejestru nic się nie zmienia."""

    def build(self, ledger=None, digest=None, day=date(2026, 12, 23)):
        start, cutoff = planned_window(day)
        now = (cutoff + timedelta(minutes=9)).astimezone(timezone.utc)
        seen = {}
        real_build = handoff.build

        def spy(feed, policy, production=None):
            seen['policy'] = policy
            return real_build(feed, policy, production)

        with TemporaryDirectory() as temp:
            temp = Path(temp)
            with closing(SourceStore(temp / 'kv.sqlite3')):
                pass
            load = Mock(return_value=({'generation': 7, 'at': now.strftime('%Y-%m-%dT%H:%M:%SZ')},
                                      (temp / 'kv.sqlite3').read_bytes()))
            argv = ['Build-CloudGiPackage.py', '--date', day.isoformat(), '--planned-window', '--out', str(temp / 'out'),
                    '--repo', str(ROOT), '--tools', str(ROOT / 'tools')]
            if ledger is not None:
                (temp / 'ledger.jsonl').write_bytes(ledger)
                argv += ['--rights-ledger', str(temp / 'ledger.jsonl')]
            if digest is not None:
                argv += ['--rights-ledger-sha256', digest]
            with patch.object(sys, 'argv', argv), patch.object(sys, 'path', list(sys.path)), \
                    patch.object(build_cloud, 'datetime', clock(now)), patch.object(build_cloud, 'load_consistent', load), \
                    patch('runner.kv.KV.from_env', return_value='kv'), patch.object(handoff, 'build', spy), \
                    redirect_stdout(io.StringIO()):
                build_cloud.main()
            parts = {path.name: path.read_bytes() for path in (temp / 'out').iterdir()}
        return json.loads(parts['GI_PAKIET.json']), parts['GI_PAKIET.md'].decode(), seen['policy']

    def test_ledger_narrows_private_delivery_to_permitted_sources_and_reports(self):
        _, _, baseline = self.build()
        public = sorted(sid for sid, rule in baseline.items() if rule['public'])
        keep, revoked = public[0], public[1]
        raw = boot(profile(keep), profile(revoked))
        raw = add(raw, {'kind': 'REVOCATION', 'source_id': revoked, 'use': 'storage', 'decision_ref': 'OD-TEST-3',
                        'reason': 'test'}, grant(keep, 'public_display', '2027-01-02'))
        package, md, policy = self.build(raw, sha256(raw).hexdigest())
        self.assertEqual(sorted(sid for sid, rule in policy.items() if rule['public']), [keep])
        self.assertEqual({sid for sid, rule in policy.items() if rule['public']} - set(public), set())   # nigdy szerzej
        ledger = package['source_rights_ledger']
        self.assertEqual(ledger['withheld_sources'], [sid for sid in public if sid != keep])
        self.assertEqual(ledger['sha256_read'], sha256(raw).hexdigest())
        alert = {'level': 'warning', 'code': 'EXPIRING', 'source_id': keep, 'use': 'public_display',
                 'valid_until': '2027-01-02', 'days_left': 10}
        self.assertIn(alert, ledger['alerts'])
        self.assertIn(handoff.ledger_alert_line(alert), md)
        self.assertIn('- Wstrzymane w tej dostawie (brak zgody na zbieranie lub prywatne użycie): ' + revoked, md)
        self.assertEqual(package['rights_catalog_status']['public_use'], 'HOLD')   # stan katalogu bez zmian
        findings = quality.check(package, md)['findings']
        self.assertFalse([code for code in findings if code.startswith('rights')])
        broken = md.replace(handoff.ledger_alert_line(alert), '')
        self.assertIn('rights_ledger_alert_missing_in_md', quality.check(package, broken)['findings'])

    def test_without_ledger_the_package_is_unchanged(self):
        package, md, policy = self.build()
        self.assertNotIn('source_rights_ledger', package)
        self.assertNotIn('## Rejestr praw źródeł', md)

    def test_ledger_needs_exact_sum(self):
        raw = boot()
        with self.assertRaisesRegex(ValueError, 'przypiętą sumą'):
            self.build(raw, '0' * 64)
        with redirect_stdout(io.StringIO()), patch('sys.stderr', io.StringIO()), self.assertRaises(SystemExit):
            self.build(raw, None)


if __name__ == '__main__':
    unittest.main()
