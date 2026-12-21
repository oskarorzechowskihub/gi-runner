"""V51 R42: czas w rejestrze praw źródeł (tools/gi_source_rights.py). Bez sieci, dane syntetyczne.
python -m unittest tests.test_claude_v51_rights_time_20261221 -v

GI-I03 (odtworzone niezależnie przez Codexa na 90d0d3f): rejestr przyjmował chwile spoza kalendarza
(2027-02-31T12:00:00Z, 2026-12-21T28:15:00Z) — walidacja czasu była samym wzorcem tekstu. Teraz zapis, odczyt
i import sprawdzają istniejącą chwilę UTC; odrzucenie nie zmienia poprzedniego stanu; starszy niespójny wpis daje
czytelny błąd z numerem wiersza.

GI-I01: termin użycia wynika z zatwierdzonych warunków — zgoda (także decyzja właściciela lub stan z katalogu) nie trwa
dłużej niż zweryfikowana licencja terminowa tych samych warunków; zapis poza termin odrzucony, zgoda sprzed weryfikacji
kończy się z licencją (dzień przed końcem, ostatni dzień, dzień po).

GI-I02: po zmianie warunków zgody sprzed zmiany wymagają ponownego potwierdzenia także wtedy, gdy wraca dawna treść
(A→B→A): użycie zewnętrzne stoi (TERMS_CHANGED), wewnętrzne trwa z alarmem przeglądu, aż do nowej decyzji.

GI-I04: raport z 21 XII zmieniał alarm z UNVERIFIED_TERMS na LICENSE_EXPIRING po dopisaniu zdarzenia z 23 XII — raport
liczył stan z całego pliku bez względu na czas zdarzeń. Teraz raport wydania D to wiedza na chwilę zamknięcia D
(20:45 Europe/Warsaw, granica włącznie jak okno treści); późniejsza wiedza tylko jako jawnie oznaczona rekonstrukcja,
a w dostawie może jedynie zawęzić zakres (nigdy go nie rozszerza wstecz).
"""
from contextlib import redirect_stdout
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import io
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tests'))
sys.path.insert(0, str(ROOT / 'tools'))
import gi_editorial_handoff as handoff  # noqa: E402
import gi_package_quality as quality  # noqa: E402
import gi_source_rights as rights  # noqa: E402
from test_claude_v51_rights_auto_20261221 import AT, TERMS_A, boot, catalog, grant, profile  # noqa: E402
import test_claude_v51_rights_ledger_20261220 as r39  # noqa: E402

DAY = date(2026, 12, 21)
CLOSE = '2026-12-21T19:45:00Z'          # 20:45 Europe/Warsaw (CET) = zamknięcie wydania 21 XII
PROVENANCE = ('sha256_read', 'events')  # pochodzenie: opisuje odczytany plik, nie wiedzę na chwilę raportu
INVALID = ('2027-02-31T12:00:00Z', '2026-12-21T28:15:00Z', '2026-12-21T23:60:00Z', '2026-12-21T23:59:60Z',
           '2026-13-01T00:00:00Z', '2026-00-10T00:00:00Z', '2026-12-00T00:00:00Z', '0000-01-01T00:00:00Z',
           '2027-02-29T00:00:00Z', '2026-12-21T12:00:00+00:00', '2026-12-21T12:00:00z', '2026-12-21 12:00:00Z',
           '2026-12-21T12:00:00.5Z', '2026-12-21T12:00Z', '\uff12\uff10\uff12\uff16-12-21T12:00:00Z', '', None, 20261221)


def terms_verified(valid_until='2026-12-31'):
    return {'kind': 'TERMS_VERIFIED', 'source_id': 'alpha', 'terms_sha256': TERMS_A, 'license': 'CC-BY-4.0',
            'perpetual': False, 'valid_until': valid_until, 'evidence': 'kontrola GI-I04'}


def revocation(use='storage'):
    return {'kind': 'REVOCATION', 'source_id': 'alpha', 'use': use, 'decision_ref': 'OD-TEST-R42', 'reason': 'test'}


def knowledge(report):
    return {key: value for key, value in report.items() if key not in PROVENANCE}


def alpha_alerts(report):
    return sorted(alert['code'] for alert in report['alerts'] if alert['source_id'] == 'alpha')


def hand_written(raw, at, kind_event=None):
    """Wiersz złożony z pominięciem zapisu — tak jak mógł powstać przed R42 (stary zapis przyjmował sam wzorzec)."""
    lines = raw[:-1].split(b'\n')
    event = {**(kind_event or revocation()), 'seq': len(lines), 'prev': sha256(lines[-1]).hexdigest(), 'at': at,
             'actor': 'owner'}
    return raw + rights.canonical(event).encode() + b'\n'


class InstantWriteTests(unittest.TestCase):
    def test_codex_dates_and_other_impossible_instants_are_refused_without_changing_the_ledger(self):
        raw = boot()
        before = bytes(raw)
        state = rights.load_ledger(raw)
        for bad in INVALID:
            with self.subTest(at=bad):
                with self.assertRaisesRegex(ValueError, 'Rejestr praw: at'):
                    rights.record_event(raw, revocation(), bad, 'owner')
                with self.assertRaisesRegex(ValueError, 'Rejestr praw: at'):
                    rights.append_event(raw, revocation(), bad, 'owner')
                with self.assertRaisesRegex(ValueError, 'Rejestr praw: at'):
                    rights.observe_terms(raw, 'alpha', 'https://example.invalid/terms/alpha', b'nowe', '2026-12-21', bad,
                                         'monitor')
        self.assertEqual(raw, before)                                        # poprzedni stan nietknięty
        self.assertEqual(rights.load_ledger(raw)['head'], state['head'])
        for bad in ('2027-02-31T12:00:00Z', '2026-12-21T28:15:00Z'):        # komunikat wskazuje wartość
            with self.assertRaisesRegex(ValueError, 'nie istnieje w kalendarzu UTC'):
                rights.record_event(raw, revocation(), bad, 'owner')

    def test_cli_append_with_impossible_instant_writes_nothing(self):
        with TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            raw = boot()
            (tmp / 'r0.jsonl').write_bytes(raw)
            (tmp / 'e.json').write_text(json.dumps(revocation()), encoding='utf-8')
            for bad in ('2027-02-31T12:00:00Z', '2026-12-21T28:15:00Z'):
                with self.subTest(at=bad), redirect_stdout(io.StringIO()), self.assertRaisesRegex(ValueError, 'kalendarzu'):
                    rights.main(['append', '--ledger', str(tmp / 'r0.jsonl'), '--sha256', sha256(raw).hexdigest(),
                                 '--event', str(tmp / 'e.json'), '--at', bad, '--actor', 'owner', '--out',
                                 str(tmp / 'r1.jsonl')])
            self.assertFalse((tmp / 'r1.jsonl').exists())
            self.assertEqual((tmp / 'r0.jsonl').read_bytes(), raw)

    def test_leap_day_day_boundaries_order_and_equal_instants(self):
        raw = boot()
        accepted = ['2026-12-21T00:00:00Z',            # równa chwila co bootstrap
                    '2026-12-21T23:59:59Z', '2026-12-22T00:00:00Z',  # granica doby UTC
                    '2026-12-22T00:00:00Z',            # dwie równe chwile pod rząd
                    '2026-12-31T23:59:59Z', '2027-01-01T00:00:00Z',  # granica roku
                    '2028-02-29T00:00:00Z', '2028-02-29T23:59:59Z']  # dzień przestępny
        uses = ['storage', 'history', 'processing', 'combining', 'derived_analysis', 'automatic_fetch', 'storage', 'history']
        for at, use in zip(accepted, uses):
            raw = rights.record_event(raw, grant('alpha', use, basis='OWNER_DECISION'), at, 'owner')
        state = rights.load_ledger(raw)
        self.assertEqual([t.strftime('%Y-%m-%dT%H:%M:%SZ') for t in state['times'][-len(accepted):]], accepted)
        before = bytes(raw)
        with self.assertRaisesRegex(ValueError, 'cofnięty'):             # o sekundę wstecz
            rights.record_event(raw, revocation(), '2028-02-29T23:59:58Z', 'owner')
        self.assertEqual(raw, before)
        leap = rights.record_event(boot(), grant('alpha', 'public_display', valid_until='2028-02-29'), '2026-12-21T08:00:00Z',
                                   'owner')
        self.assertTrue(rights.evaluate(rights.load_ledger(leap), 'alpha', 'public_display', date(2028, 2, 29))['allowed'])


class InstantReadAndImportTests(unittest.TestCase):
    def test_older_inconsistent_entries_give_a_readable_error_with_the_line(self):
        raw = boot()
        line = raw.count(b'\n')
        for bad in ('2027-02-31T12:00:00Z', '2026-12-21T28:15:00Z'):
            with self.subTest(at=bad):
                old = hand_written(raw, bad)                                  # tak zapisał je 90d0d3f
                with self.assertRaisesRegex(ValueError, 'czas zdarzenia w wierszu %d %s nie istnieje' % (line, bad)):
                    rights.load_ledger(old)
                with self.assertRaisesRegex(ValueError, 'wierszu %d' % line):
                    rights.check_extension(raw, old)
                with self.assertRaisesRegex(ValueError, 'wierszu %d' % line):
                    rights.append_event(old, revocation('history'), '2027-03-01T00:00:00Z', 'owner')
        backward = hand_written(raw, '2026-12-20T23:59:59Z')
        with self.assertRaisesRegex(ValueError, r'wierszu %d \(2026-12-20T23:59:59Z\) cofnięty' % line):
            rights.load_ledger(backward)
        rights.load_ledger(hand_written(raw, AT))                            # równa chwila przy odczycie też dozwolona

    def test_import_refuses_impossible_instants_and_dates(self):
        catalog_raw, digest = catalog()
        for bad in ('2027-02-31T12:00:00Z', '2026-12-21T28:15:00Z'):
            with self.subTest(at=bad), self.assertRaisesRegex(ValueError, 'Rejestr praw: at %s nie istnieje' % bad):
                rights.bootstrap_ledger(catalog_raw, digest, bad, 'bootstrap')
        broken = profile('alpha')
        broken['publisher_terms']['checked_at'] = '2027-02-31'
        raw = json.dumps({'schema': 'sd-ecosystem-rights/1', 'version': '1.0-rc.2', 'active_owner_decisions': [],
                          'gi_profiles': [broken]}).encode()
        with self.assertRaisesRegex(ValueError, 'checked_at 2027-02-31 nie istnieje w kalendarzu'):
            rights.bootstrap_ledger(raw, sha256(raw).hexdigest(), AT, 'bootstrap')
        with self.assertRaisesRegex(ValueError, 'valid_until 2027-02-29 nie istnieje w kalendarzu'):
            rights.record_event(boot(), grant('alpha', 'public_display', valid_until='2027-02-29'), '2026-12-21T08:00:00Z',
                                'owner')


class KnowledgeAtCloseTests(unittest.TestCase):
    def test_codex_scenario_report_of_21_december_does_not_change_after_an_event_of_23_december(self):
        raw = boot()
        before = rights.ledger_report(rights.load_ledger(raw), DAY, ['alpha'])
        later = rights.record_event(raw, terms_verified(), '2026-12-23T09:00:00Z', 'owner')
        state = rights.load_ledger(later)
        after = rights.ledger_report(state, DAY, ['alpha'])
        self.assertEqual(alpha_alerts(before), ['UNVERIFIED_TERMS'])
        self.assertEqual(knowledge(after), knowledge(before))               # raport wiedzy na zamknięcie niezmienny
        self.assertEqual((after['events'], after['events_known']), (before['events'] + 1, before['events']))
        self.assertEqual((after['knowledge'], after['known_as_of'], after['edition_close']), ('AT_EDITION_CLOSE', CLOSE, CLOSE))
        self.assertEqual(after['head_known'], sha256(raw[:-1].split(b'\n')[-1]).hexdigest())
        # wydanie 23 XII zna już weryfikację (zamknięcie 23 XII 19:45Z > 09:00Z)
        self.assertEqual(alpha_alerts(rights.ledger_report(state, date(2026, 12, 23), ['alpha'])), ['LICENSE_EXPIRING'])
        # rekonstrukcja 21 XII z późniejszą wiedzą: ten sam alarm co 23 XII, ale jawnie oznaczona
        rebuilt = rights.ledger_report(state, DAY, ['alpha'], as_of='2026-12-23T09:00:00Z')
        self.assertEqual((rebuilt['knowledge'], alpha_alerts(rebuilt)), ('LATER_RECONSTRUCTION', ['LICENSE_EXPIRING']))
        md = '\n'.join(handoff.ledger_lines(rebuilt))
        self.assertIn('UWAGA — rekonstrukcja z wiedzą późniejszą niż zamknięcie wydania (%s UTC)' % CLOSE, md)
        self.assertIn('Wiedza rejestru: stan na zamknięcie wydania %s UTC (zdarzeń znanych %d z %d; zapisane później: 1'
                      % (CLOSE, before['events'], after['events']), '\n'.join(handoff.ledger_lines(after)))

    def test_before_exactly_at_and_after_the_close_within_one_day(self):
        cases = [('2026-12-21T08:00:00Z', True), ('2026-12-21T19:44:59Z', True), (CLOSE, True),   # granica włącznie
                 ('2026-12-21T19:45:01Z', False), ('2026-12-21T22:59:59Z', False),                # 23:59:59 w Warszawie
                 ('2026-12-21T23:00:00Z', False), ('2026-12-22T19:44:59Z', False)]                # w obrębie jednej doby
        for at, known in cases:
            with self.subTest(at=at):
                state = rights.load_ledger(rights.record_event(boot(), terms_verified(), at, 'owner'))
                report = rights.ledger_report(state, DAY, ['alpha'])
                self.assertEqual(alpha_alerts(report), ['LICENSE_EXPIRING'] if known else ['UNVERIFIED_TERMS'])
                self.assertEqual(report['events_known'], state['events'] if known else state['events'] - 1)
                nxt = rights.ledger_report(state, DAY + timedelta(days=1), ['alpha'])   # następne wydanie już wie
                self.assertEqual(alpha_alerts(nxt), ['LICENSE_EXPIRING'])
        early = rights.ledger_report(rights.load_ledger(boot()), DAY, ['alpha'], as_of='2026-12-21T12:00:00Z')
        self.assertEqual(early['knowledge'], 'BEFORE_EDITION_CLOSE')
        self.assertEqual(rights.ledger_report(rights.load_ledger(boot()), DAY, [], as_of=CLOSE)['knowledge'], 'AT_EDITION_CLOSE')
        warsaw = datetime(2026, 12, 21, 20, 45, tzinfo=timezone(timedelta(hours=1)))        # ta sama chwila w czasie lokalnym
        self.assertEqual(rights.ledger_report(rights.load_ledger(boot()), DAY, [], as_of=warsaw)['knowledge'], 'AT_EDITION_CLOSE')
        with self.assertRaisesRegex(ValueError, 'as_of 2027-02-31T12:00:00Z nie istnieje'):
            rights.ledger_report(rights.load_ledger(boot()), DAY, [], as_of='2027-02-31T12:00:00Z')
        with self.assertRaisesRegex(ValueError, 'bez strefy'):
            rights.ledger_report(rights.load_ledger(boot()), DAY, [], as_of=datetime(2026, 12, 21, 19, 45))

    def test_close_is_the_end_of_the_planned_window_also_around_dst(self):
        self.assertEqual(rights.edition_close(DAY).strftime('%Y-%m-%dT%H:%M:%SZ'), CLOSE)
        for day, utc in ((date(2027, 3, 27), '2027-03-27T19:45:00Z'), (date(2027, 3, 28), '2027-03-28T18:45:00Z'),
                         (date(2027, 7, 1), '2027-07-01T18:45:00Z'), (date(2027, 10, 31), '2027-10-31T19:45:00Z')):
            with self.subTest(day=day):
                self.assertEqual(rights.edition_close(day).strftime('%Y-%m-%dT%H:%M:%SZ'), utc)

    def test_older_version_and_newer_version_give_the_same_historical_result(self):
        v1 = rights.record_event(boot(), grant('alpha', 'public_display', valid_until='2027-01-02'), '2026-12-21T08:00:00Z',
                                 'owner')
        v2 = rights.record_event(v1, revocation('public_display'), '2026-12-22T08:00:00Z', 'owner')
        v3 = rights.record_event(v2, terms_verified('2027-01-05'), '2026-12-22T09:00:00Z', 'owner')
        rights.check_extension(v1, v3)                                        # starsza wersja = prefiks bajt w bajt
        reports = [rights.ledger_report(rights.load_ledger(raw), DAY, ['alpha', 'beta']) for raw in (v1, v2, v3)]
        self.assertEqual(knowledge(reports[1]), knowledge(reports[0]))
        self.assertEqual(knowledge(reports[2]), knowledge(reports[0]))
        self.assertIn('EXPIRING', alpha_alerts(reports[2]))                   # zgoda znana na zamknięcie 21 XII
        self.assertEqual(rights.private_permitted(rights.load_ledger(v3), DAY), rights.private_permitted(rights.load_ledger(v1), DAY))
        day22 = rights.ledger_report(rights.load_ledger(v3), DAY + timedelta(days=1), ['alpha'])
        self.assertEqual(alpha_alerts(day22), ['LICENSE_EXPIRING'])            # odwołanie i weryfikacja z 22 XII

    def test_delivery_later_knowledge_only_narrows(self):
        state = rights.load_ledger(rights.record_event(boot(), revocation(), '2026-12-21T21:00:00Z', 'owner'))
        self.assertEqual(rights.private_permitted(state, DAY), {'alpha', 'beta'})          # wiedza na zamknięcie
        self.assertEqual(rights.delivery_permitted(state, DAY), ({'beta'}, ['alpha']))     # odwołanie po zamknięciu
        self.assertEqual(rights.delivery_permitted(state, DAY + timedelta(days=1)), ({'beta'}, []))
        regrant = rights.record_event(rights.record_event(boot(), revocation(), '2026-12-21T10:00:00Z', 'owner'),
                                      grant('alpha', 'storage'), '2026-12-21T21:00:00Z', 'owner')
        state = rights.load_ledger(regrant)
        self.assertEqual(rights.delivery_permitted(state, DAY), ({'beta'}, []))            # zgoda nie działa wstecz
        self.assertEqual(rights.delivery_permitted(state, DAY + timedelta(days=1)), ({'alpha', 'beta'}, []))
        self.assertEqual(rights.private_permitted(rights.load_ledger(boot()), date(2026, 12, 20)), set())  # przed rejestrem

    def test_cli_watch_reports_knowledge_and_reconstruction(self):
        later = rights.record_event(boot(), terms_verified(), '2026-12-23T09:00:00Z', 'owner')
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / 'r.jsonl'
            path.write_bytes(later)
            base = ['watch', '--ledger', str(path), '--sha256', sha256(later).hexdigest(), '--date', DAY.isoformat()]
            for extra, expected in (([], ('AT_EDITION_CLOSE', CLOSE, ['UNVERIFIED_TERMS'])),
                                    (['--as-of', '2026-12-23T09:00:00Z'],
                                     ('LATER_RECONSTRUCTION', '2026-12-23T09:00:00Z', ['LICENSE_EXPIRING']))):
                with self.subTest(extra=extra), redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(rights.main(base + extra), 0)
                    result = json.loads(out.getvalue())
                    self.assertEqual((result['knowledge'], result['known_as_of'], alpha_alerts(result)), expected)
            with redirect_stdout(io.StringIO()), self.assertRaisesRegex(ValueError, 'nie istnieje'):
                rights.main(base + ['--as-of', '2026-12-21T28:15:00Z'])


def observed(sha, at):
    return {'kind': 'TERMS_OBSERVED', 'source_id': 'alpha', 'url': 'https://example.invalid/terms/alpha', 'terms_sha256': sha,
            'checked_at': at[:10], 'assessment': {}, 'attribution': 'Źródło: alpha', 'obligations': '',
            'basis_kind': 'LICENCE_OR_TERMS', 'evidence': 'test:' + str(sha)}


class LicenceTermTests(unittest.TestCase):
    """GI-I01: koniec licencji 31 XII — 30 XII i 31 XII dozwolone, 1 I zablokowane, niezależnie od podstawy zgody."""

    DAYS = ((date(2026, 12, 30), True), (date(2026, 12, 31), True), (date(2027, 1, 1), False))

    def test_a_grant_beyond_the_licence_term_is_refused_whatever_its_basis(self):
        raw = rights.record_event(boot(), terms_verified(), '2026-12-21T08:00:00Z', 'owner')
        before = bytes(raw)
        for basis, use in (('OWNER_DECISION', 'public_display'), ('OWNER_DECISION', 'processing'), ('VERIFIED_TERMS', 'processing')):
            for until in (None, '2027-01-01', '2027-06-30'):
                with self.subTest(basis=basis, use=use, until=until), self.assertRaisesRegex(ValueError, 'termin licencji'):
                    rights.record_event(raw, grant('alpha', use, basis=basis, valid_until=until), '2026-12-21T09:00:00Z', 'owner')
        self.assertEqual(raw, before)
        ok = rights.record_event(raw, grant('alpha', 'public_display', valid_until='2026-12-31'), '2026-12-21T09:00:00Z', 'owner')
        state = rights.load_ledger(ok)
        for day, allowed in self.DAYS:
            with self.subTest(day=day):
                check = rights.evaluate(state, 'alpha', 'public_display', day)
                self.assertEqual((check['allowed'], check['reason']), (allowed, 'ALLOWED' if allowed else 'EXPIRED'))
        denial = rights.record_event(raw, grant('alpha', 'redistribution', allowed=False), '2026-12-21T09:00:00Z', 'owner')
        self.assertEqual(rights.evaluate(rights.load_ledger(denial), 'alpha', 'redistribution', DAY)['reason'], 'DENIED')

    def test_grants_recorded_before_the_verification_end_with_the_licence(self):
        raw = rights.record_event(boot(), grant('alpha', 'public_display'), '2026-12-21T08:00:00Z', 'owner')
        raw = rights.record_event(raw, terms_verified(), '2026-12-21T09:00:00Z', 'owner')
        state = rights.load_ledger(raw)
        for use in ('public_display', 'storage', 'processing'):          # decyzja właściciela i stan z katalogu
            for day, allowed in self.DAYS:
                with self.subTest(use=use, day=day):
                    check = rights.evaluate(state, 'alpha', use, day)
                    self.assertEqual((check['allowed'], check['reason']), (allowed, 'ALLOWED' if allowed else 'LICENSE_EXPIRED'))
                    self.assertEqual(check['licence_until'], '2026-12-31')
        self.assertIn('alpha', rights.private_permitted(state, date(2026, 12, 31)))
        self.assertNotIn('alpha', rights.private_permitted(state, date(2027, 1, 1)))     # tylko to źródło
        self.assertIn('beta', rights.private_permitted(state, date(2027, 1, 1)))
        codes = lambda day: sorted(a['code'] for a in rights.watch(state, day) if a['source_id'] == 'alpha')  # noqa: E731
        self.assertEqual(codes(date(2026, 12, 30)), ['LICENSE_EXPIRING'])
        self.assertEqual(codes(date(2027, 1, 1)), ['LICENSE_EXPIRED'])
        md = '\n'.join(handoff.ledger_lines(rights.ledger_report(state, date(2027, 1, 1), ['alpha'])))
        self.assertIn('zgody oparte na niej nie obowiązują', md)

    def test_a_grant_with_its_own_earlier_end_reports_that_end(self):
        raw = rights.record_event(boot(), terms_verified('2027-01-05'), '2026-12-21T08:00:00Z', 'owner')
        raw = rights.record_event(raw, grant('alpha', 'public_display', valid_until='2027-01-02'), '2026-12-21T09:00:00Z', 'owner')
        alerts = rights.watch(rights.load_ledger(raw), date(2026, 12, 23))
        self.assertIn({'level': 'warning', 'code': 'EXPIRING', 'source_id': 'alpha', 'use': 'public_display',
                       'valid_until': '2027-01-02', 'days_left': 10}, alerts)
        self.assertIn({'level': 'warning', 'code': 'LICENSE_EXPIRING', 'source_id': 'alpha', 'valid_until': '2027-01-05',
                       'days_left': 13}, alerts)


class TermsReconfirmationTests(unittest.TestCase):
    """GI-I02: A → B → A nie przywraca automatycznie zgód sprzed zmiany."""

    def ledger(self):
        raw = rights.record_event(boot(), grant('alpha', 'public_display'), '2026-12-21T08:00:00Z', 'owner')
        raw = rights.record_event(raw, observed('b' * 64, '2026-12-22T08:00:00Z'), '2026-12-22T08:00:00Z', 'monitor')
        return rights.record_event(raw, observed(TERMS_A, '2026-12-23T08:00:00Z'), '2026-12-23T08:00:00Z', 'monitor')

    def test_restored_old_terms_still_need_a_new_decision(self):
        state = rights.load_ledger(self.ledger())
        day = date(2026, 12, 23)
        self.assertEqual(rights.evaluate(state, 'alpha', 'public_display', day)['reason'], 'TERMS_CHANGED')
        check = rights.evaluate(state, 'alpha', 'storage', day)
        self.assertEqual((check['allowed'], check['reason']), (True, 'ALLOWED_TERMS_CHANGED_REVIEW'))
        codes = sorted(a['code'] for a in rights.watch(state, day) if a['source_id'] == 'alpha')
        self.assertEqual(codes, ['TERMS_CHANGED', 'TERMS_CHANGED_REVIEW', 'UNVERIFIED_TERMS'])
        self.assertIn('alpha', rights.private_permitted(state, day))              # proces prywatny nie staje
        # wiedza na zamknięcie 22 XII (warunki B) i 21 XII (przed zmianą) — historia czytelna
        self.assertEqual(alpha_alerts(rights.ledger_report(state, DAY, ['alpha'])), ['UNVERIFIED_TERMS'])

    def test_a_new_decision_on_the_restored_terms_reconfirms_only_that_use(self):
        raw = rights.record_event(self.ledger(), grant('alpha', 'public_display'), '2026-12-23T09:00:00Z', 'owner')
        raw = rights.record_event(raw, grant('alpha', 'storage'), '2026-12-23T09:00:00Z', 'owner')
        state = rights.load_ledger(raw)
        day = date(2026, 12, 23)
        self.assertEqual(rights.evaluate(state, 'alpha', 'public_display', day)['reason'], 'ALLOWED')
        self.assertEqual(rights.evaluate(state, 'alpha', 'storage', day)['reason'], 'ALLOWED')
        self.assertEqual(rights.evaluate(state, 'alpha', 'history', day)['reason'], 'ALLOWED_TERMS_CHANGED_REVIEW')

    def test_the_same_terms_observed_again_do_not_start_a_new_epoch(self):
        raw = rights.record_event(boot(), grant('alpha', 'public_display'), '2026-12-21T08:00:00Z', 'owner')
        raw = rights.record_event(raw, observed(TERMS_A, '2026-12-22T08:00:00Z'), '2026-12-22T08:00:00Z', 'monitor')
        state = rights.load_ledger(raw)
        self.assertEqual(rights.evaluate(state, 'alpha', 'public_display', date(2026, 12, 22))['reason'], 'ALLOWED')
        same, changed = rights.observe_terms(raw, 'alpha', 'https://example.invalid/terms/alpha', b'x', '2026-12-22',
                                             '2026-12-22T09:00:00Z', 'monitor')
        self.assertTrue(changed)                                                   # inna treść = nowa suma = nowa epoka
        self.assertEqual(rights.evaluate(rights.load_ledger(same), 'alpha', 'public_display', date(2026, 12, 22))['reason'],
                         'TERMS_CHANGED')


class PackageKnowledgeTests(unittest.TestCase):
    """Build-CloudGiPackage + GI_PAKIET.md + samokontrola: chwila wiedzy i zawężenie po zamknięciu są jawne."""

    build = r39.PackageLedgerTests.build

    def test_revocation_after_close_is_withheld_and_marked_while_the_close_report_stays(self):
        _, _, baseline = self.build()
        public = sorted(sid for sid, rule in baseline.items() if rule['public'])
        keep, revoked = public[0], public[1]
        raw = r39.boot(r39.profile(keep), r39.profile(revoked))
        close_raw = raw
        raw = rights.append_event(raw, {**revocation(), 'source_id': revoked}, '2026-12-23T19:50:00Z', 'owner')
        package, md, policy = self.build(raw, sha256(raw).hexdigest())
        ledger = package['source_rights_ledger']
        self.assertEqual(sorted(sid for sid, rule in policy.items() if rule['public']), [keep])
        self.assertEqual((ledger['knowledge'], ledger['known_as_of']), ('AT_EDITION_CLOSE', '2026-12-23T19:45:00Z'))
        self.assertIn(revoked, ledger['withheld_sources'])
        self.assertEqual(ledger['withheld_after_close'], [revoked])
        self.assertNotIn(revoked, [row['source_id'] for row in ledger['sources']])          # nie ma go w pakiecie
        at_close = rights.ledger_report(rights.load_ledger(raw), date(2026, 12, 23), [revoked])
        self.assertEqual(at_close['sources'][0]['classes']['collection'], 'ALLOWED')        # stan na zamknięcie bez zmian
        self.assertIn('- W tym wstrzymane wyłącznie na podstawie wiedzy późniejszej niż zamknięcie wydania '
                      '(rekonstrukcja, np. odwołanie): ' + revoked + '.', md)
        knowledge_line = handoff.ledger_knowledge_line(ledger)
        self.assertIn(knowledge_line, md)
        self.assertFalse([code for code in quality.check(package, md)['findings'] if code.startswith('rights')])
        self.assertIn('rights_ledger_knowledge_missing_in_md',
                      quality.check(package, md.replace(knowledge_line, ''))['findings'])
        package_close, _, policy_close = self.build(close_raw, sha256(close_raw).hexdigest())
        self.assertEqual(package_close['source_rights_ledger']['withheld_after_close'], [])
        fields = ('edition_close', 'known_as_of', 'knowledge', 'events_known', 'head_known', 'alerts')
        self.assertEqual({key: package_close['source_rights_ledger'][key] for key in fields}, {key: ledger[key] for key in fields})

    def test_grant_after_close_does_not_widen_the_delivery(self):
        _, _, baseline = self.build()
        public = sorted(sid for sid, rule in baseline.items() if rule['public'])
        source = public[0]
        raw = r39.boot(r39.profile(source))
        raw = rights.append_event(raw, {**revocation(), 'source_id': source}, '2026-12-23T10:00:00Z', 'owner')
        raw = rights.append_event(raw, {**grant(source, 'storage'), 'terms_sha256': r39.TERMS_A}, '2026-12-23T19:50:00Z',
                                  'owner')
        package, _, policy = self.build(raw, sha256(raw).hexdigest())
        self.assertFalse(policy[source]['public'])
        self.assertEqual(package['source_rights_ledger']['withheld_after_close'], [])

    def test_packages_from_before_r42_still_render_without_a_knowledge_line(self):
        state = rights.load_ledger(boot())
        old = {key: value for key, value in rights.ledger_report(state, DAY, ['alpha']).items()
               if key not in ('edition_close', 'known_as_of', 'knowledge', 'events_known', 'head_known')}
        lines = handoff.ledger_lines(old)
        self.assertTrue(lines and not any('Wiedza rejestru' in line or 'rekonstrukcja' in line for line in lines))
        self.assertIsNone(handoff.ledger_knowledge_line(old))


if __name__ == '__main__':
    unittest.main()
