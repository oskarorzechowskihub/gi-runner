"""Regresje przeglądu kodu 18 XII 2026 (runner/, tools/ pieczęci praw, gi.yml). KV = katalog tymczasowy; bez sieci i produkcji.
python -m unittest tests.test_claude_review_runner_20261218 -v

- pakiet dzienny zamyka się o 20:45 Europe/Warsaw także latem (wcześniej stałe 19:45 UTC = 21:45 CEST);
- przekroczony limit `run --due` (i pakietu) nie wyrzuca postępu cyklu, a limity mieszczą się w budżecie zadania;
- okna pakietów są ciągłe (since następnego = until poprzedniego);
- cykl poza GitHub Actions nie zapisuje do prawdziwego KV bez jawnej zgody operatora;
- przegrany CAS w gzip-legacy nie nadpisuje bazy, którą zatwierdził inny zapisujący;
- pieczęć praw sprawdza też korekty danych (revisions_not_news), a pakiet niesie ich atrybucję;
- keepalive nie dzieli grupy współbieżności z cyklem.
"""
import gzip, hashlib, json, os, sqlite3, subprocess, sys, unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tools'))
sys.path.insert(0, str(ROOT / 'tests'))
from runner import cycle, dbstore  # noqa: E402
from runner.kv import KV  # noqa: E402
from test_dbstore import Base, cli_run_output  # noqa: E402
from gi_sources.store import SourceStore  # noqa: E402

import gi_editorial_handoff  # noqa: E402
import gi_source_rights  # noqa: E402


def utc(text):
    return datetime.fromisoformat(text.replace('Z', '+00:00'))


class BriefClock(unittest.TestCase):
    def clock(self, at, **env):
        with mock.patch.dict(os.environ, env, clear=False):
            for name in ('GI_BRIEF_AFTER_UTC', 'GI_BRIEF_AFTER_LOCAL'):
                if name not in env:
                    os.environ.pop(name, None)
            return cycle.brief_clock(utc(at))

    def test_winter_cutoff_is_2045_warsaw(self):
        self.assertEqual(self.clock('2026-12-02T19:44:00Z'), ('2026-12-02', False))
        self.assertEqual(self.clock('2026-12-02T19:45:00Z'), ('2026-12-02', True))

    def test_summer_cutoff_is_2045_warsaw_not_2145(self):
        self.assertEqual(self.clock('2027-07-02T18:44:00Z'), ('2027-07-02', False))
        self.assertEqual(self.clock('2027-07-02T18:45:00Z'), ('2027-07-02', True))

    def test_dst_switch_days(self):
        self.assertEqual(self.clock('2027-03-28T18:45:00Z'), ('2027-03-28', True))     # pierwszy dzień CEST
        self.assertEqual(self.clock('2027-10-31T18:45:00Z'), ('2027-10-31', False))    # pierwszy dzień CET: 19:45 lokalnie
        self.assertEqual(self.clock('2027-10-31T19:45:00Z'), ('2027-10-31', True))

    def test_date_key_is_the_warsaw_date_used_by_the_24h_checker(self):
        self.assertEqual(self.clock('2026-12-02T23:30:00Z'), ('2026-12-03', False))    # po północy w Warszawie: nowy dzień

    def test_explicit_utc_override_keeps_the_old_clock(self):
        self.assertEqual(self.clock('2027-07-02T18:50:00Z', GI_BRIEF_AFTER_UTC='19:45'), ('2027-07-02', False))
        self.assertEqual(self.clock('2027-07-02T19:46:00Z', GI_BRIEF_AFTER_UTC='19:45'), ('2027-07-02', True))


class Timeouts(Base):
    def gi_with(self, run=None, brief=None):
        """Zastępuje gi(): `run` dopisuje wiersze jak gi_sources, potem opcjonalnie zachowuje się jak `run`/`brief`."""
        calls = []

        def fake(*args, timeout=0):
            calls.append((args[0], timeout))
            if args[0] == 'run':
                if not cycle.DB.exists():   # prawdziwy schemat gi_sources (cykl sprawdza obraz bazy przed zapisem — GI-018)
                    SourceStore(cycle.DB).close()
                con = sqlite3.connect(cycle.DB)
                con.execute('CREATE TABLE IF NOT EXISTS t (i INTEGER PRIMARY KEY, txt TEXT)')
                con.execute('INSERT INTO t (txt) VALUES (?)', ('jednostka zatwierdzona przed przekroczeniem limitu',))
                con.commit(); con.close()
                if run:
                    return run(args, timeout)
                return subprocess.CompletedProcess(args, 0, stdout=cli_run_output(1), stderr='')
            return brief(args, timeout)
        return calls, mock.patch.object(cycle, 'gi', side_effect=fake)

    @staticmethod
    def expire(args, timeout):
        raise subprocess.TimeoutExpired(['python', '-m', 'gi_sources', *args], timeout)

    def test_run_timeout_saves_committed_progress(self):
        self.assertEqual(self.cycle('xz-ab'), 0)
        rows_before = self.rows_in_kv()
        calls, patch = self.gi_with(run=self.expire)
        with mock.patch.dict(os.environ, {'GI_DB_LAYOUT': 'xz-ab'}), patch:
            self.assertEqual(cycle.main(), 1)                      # czerwony przebieg = sygnał, ale dane zapisane
        meta = self.meta()
        self.assertEqual(meta['generation'], 2)
        self.assertEqual(meta['summary']['exit'], 124)
        self.assertIn('timeout_seconds', meta['summary'])
        self.assertEqual(self.rows_in_kv(), rows_before + 1)
        with mock.patch.dict(os.environ, {'GI_DB_LAYOUT': 'xz-ab'}), self.gi_with()[1]:
            self.assertEqual(cycle.main(), 0)                      # następny cykl startuje z zapisanego postępu
        self.assertEqual(self.rows_in_kv(), rows_before + 2)

    def rows_in_kv(self):
        meta, raw = self.snapshot()
        path = Path(self.tmp.name) / 'check.sqlite3'
        path.write_bytes(raw)
        con = sqlite3.connect(path)
        try:
            return con.execute("SELECT count(*) FROM sqlite_master WHERE name='t'").fetchone()[0] and \
                con.execute('SELECT count(*) FROM t').fetchone()[0]
        finally:
            con.close()

    def brief_env(self):
        return {'GI_DB_LAYOUT': 'xz-ab', 'GI_BRIEF': '1', 'GI_BRIEF_AFTER_UTC': '00:00', 'GI_BRIEF_SINCE': '2026-12-01T19:45:00Z'}

    def test_run_budget_leaves_room_for_brief_and_save(self):
        self.assertEqual(self.cycle('xz-ab'), 0)
        out = Path(self.tmp.name) / 'brief-out'

        def brief(args, timeout):
            out.mkdir(exist_ok=True)
            (out / 'b.json').write_text(json.dumps({'window': {'since': args[2], 'until': '2026-12-02T19:50:07Z'}}))
            (out / 'b.md').write_text('# pakiet')
            return subprocess.CompletedProcess(args, 0, stdout=json.dumps({'json': str(out / 'b.json'), 'markdown': str(out / 'b.md'),
                                                                          'counts': {'x': 1}}), stderr='')
        calls, patch = self.gi_with(brief=brief)
        with mock.patch.dict(os.environ, self.brief_env()), patch:
            self.assertEqual(cycle.main(), 0)
        timeouts = dict(calls)
        self.assertLessEqual(timeouts['run'] + timeouts['brief'] + cycle.SAVE_RESERVE, cycle.CYCLE_BUDGET)
        self.assertLessEqual(timeouts['run'], cycle.CYCLE_BUDGET - cycle.SAVE_RESERVE - cycle.BRIEF_TIMEOUT)
        # okna ciągłe: następny pakiet zaczyna się dokładnie w until tego pakietu, nie w chwili zapisu do KV
        self.assertEqual(self.meta()['last_brief_until'], '2026-12-02T19:50:07Z')
        self.assertEqual(self.meta()['summary']['brief'], {'x': 1})

    def test_without_brief_the_run_gets_the_whole_budget_minus_save(self):
        calls, patch = self.gi_with()
        with mock.patch.dict(os.environ, {'GI_DB_LAYOUT': 'xz-ab'}), patch:
            self.assertEqual(cycle.main(), 0)
        run_timeout = dict(calls)['run']
        self.assertGreater(run_timeout, cycle.CYCLE_BUDGET - cycle.SAVE_RESERVE - 30)
        self.assertLessEqual(run_timeout, cycle.CYCLE_BUDGET - cycle.SAVE_RESERVE)

    def test_brief_timeout_keeps_the_run(self):
        self.assertEqual(self.cycle('xz-ab'), 0)
        calls, patch = self.gi_with(brief=self.expire)
        with mock.patch.dict(os.environ, self.brief_env()), patch:
            self.assertEqual(cycle.main(), 0)
        meta = self.meta()
        self.assertEqual(meta['generation'], 2)
        self.assertEqual(meta['summary']['brief_error'], 'timeout')
        self.assertNotIn('last_brief_date', meta)                  # następny cykl spróbuje ponownie

    def test_brief_with_unreadable_output_keeps_the_run(self):
        self.assertEqual(self.cycle('xz-ab'), 0)
        calls, patch = self.gi_with(brief=lambda args, timeout: subprocess.CompletedProcess(args, 0, stdout='nie json', stderr=''))
        with mock.patch.dict(os.environ, self.brief_env()), patch:
            self.assertEqual(cycle.main(), 0)
        self.assertEqual(self.meta()['summary']['brief_error'], 'JSONDecodeError')
        self.assertEqual(self.meta()['generation'], 2)

    def test_brief_deferred_when_the_budget_is_spent(self):
        # Zamknięcie dnia mija w trakcie `run`, który zużywa cały swój limit (bez rezerwy na pakiet): pakiet nie startuje.
        # (Dawniej test dawał budżet SAVE_RESERVE + 30 s i polegał na wymuszonych 60 s dla `run` — ponad budżet; GI-019:
        # przy takim budżecie `run` w ogóle nie startuje — tests/test_claude_v51_cykl_20261220.py.)
        self.assertEqual(self.cycle('xz-ab'), 0)
        clock = [1000.0]

        def run(args, timeout):
            clock[0] += timeout
            return subprocess.CompletedProcess(args, 0, stdout=cli_run_output(1), stderr='')
        calls, patch = self.gi_with(run=run, brief=self.expire)
        due = iter([('2026-12-20', False), ('2026-12-20', True)])
        with mock.patch.dict(os.environ, self.brief_env()), patch, \
                mock.patch.object(cycle, 'brief_clock', side_effect=lambda: next(due)), \
                mock.patch.object(cycle.time, 'monotonic', side_effect=lambda: clock[0]):
            self.assertEqual(cycle.main(), 0)
        self.assertNotIn('brief', [name for name, _ in calls])
        self.assertIn('brief_deferred', self.meta()['summary'])
        self.assertLessEqual(dict(calls)['run'], cycle.CYCLE_BUDGET - cycle.SAVE_RESERVE)


class LocalWriterGuard(unittest.TestCase):
    def test_real_kv_outside_actions_needs_explicit_operator_flag(self):
        env = {'GI_STORE_URL': 'https://kv.invalid', 'GI_STORE_TOKEN': 'x'}
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(KV, '_req', side_effect=AssertionError('żadnego żądania do KV')):
            for name in ('KV_MOCK_DIR', 'GITHUB_ACTIONS', 'GI_CYCLE_LOCAL_WRITER'):
                os.environ.pop(name, None)
            self.assertEqual(cycle.main(), 2)


class LegacyConflict(Base):
    def test_lost_cas_never_overwrites_a_database_another_writer_committed(self):
        self.assertEqual(self.cycle(), 0)
        foreign_raw = b'baza drugiego zapisujacego' * 100
        real_put = KV.put

        def racer(kv, key, data, if_generation=None):
            if key == 'gi/meta.json' and if_generation is not None:
                # drugi zapisujący zatwierdza własną generację po naszym zapisie gi/db.sqlite3.gz, a przed naszą meta
                current = json.loads(kv.get('gi/meta.json'))
                real_put(kv, 'gi/db.sqlite3.gz', gzip.compress(foreign_raw))
                real_put(kv, 'gi/meta.json', json.dumps({**current, 'generation': current['generation'] + 1,
                                                         'sha256': hashlib.sha256(foreign_raw).hexdigest(),
                                                         'bytes': len(foreign_raw), 'run': 'W2'}).encode())
            return real_put(kv, key, data, if_generation)
        with mock.patch.object(KV, 'put', racer):
            self.assertEqual(self.cycle(), 4)
        meta, raw = self.snapshot()                                 # KV nadal spójne: baza = ta, którą wskazuje meta
        self.assertEqual(meta['run'], 'W2')
        self.assertEqual(raw, foreign_raw)

    def test_meta_only_foreign_update_still_restores_our_starting_database(self):
        self.assertEqual(self.cycle(), 0)
        real_put = KV.put

        def racer(kv, key, data, if_generation=None):
            if key == 'gi/meta.json' and if_generation is not None:
                current = json.loads(kv.get('gi/meta.json'))
                real_put(kv, 'gi/meta.json', json.dumps({**current, 'generation': current['generation'] + 1}).encode())
            return real_put(kv, key, data, if_generation)
        with mock.patch.object(KV, 'put', racer):
            self.assertEqual(self.cycle(), 4)
        meta, raw = self.snapshot()
        self.assertEqual(meta['generation'], 2)
        self.assertEqual(hashlib.sha256(raw).hexdigest(), meta['sha256'])


VIEW = {
    'schema': gi_source_rights.VIEW_SCHEMA, 'status': 'PENDING_OWNER', 'grants': [],
    'view_of': {'schema': gi_source_rights.CATALOG_SCHEMA, 'version': 'v1', 'sha256_read': 'a' * 64},
    'sources': [{'source_id': 'prod-src', 'scope': 'GI_RECORDS_ONLY', 'stage': 'PRODUCTION', 'rule_id': 'r', 'version': 1,
                 'owner_decision': None, 'grants': []},
                {'source_id': 'lab-src', 'scope': 'GI_RECORDS_ONLY', 'stage': 'LAB', 'rule_id': 'r', 'version': 1,
                 'owner_decision': None, 'grants': []}],
}


def package(revisions):
    return json.dumps({gi_source_rights.CATALOG_PIN: VIEW['view_of'], 'delivery_snapshot': {'gi_generation': 1, 'feed_sha256': 'b' * 64},
                       'events': [], 'dates_ahead': [], 'statistics': {'releases': [], 'revisions_not_news': revisions}}).encode()


def feed(revisions):
    return {'events': [], 'cases': [], 'dates_ahead': [], 'edition_date': '2026-12-02', 'generated_at': '2026-12-02T19:54:00Z',
            'window': {'since': '2026-12-01T19:45:00Z', 'until': '2026-12-02T19:45:00Z', 'cutoff_local': '20:45'},
            'plan_status': 'CUTOFF_REACHED', 'excluded': {},
            'edition_plan': {'ekspres_candidates': [], 'koneser_candidates': [], 'app_only': [], 'held_for_check': []},
            'statistics': {'releases': [], 'revisions_not_news': revisions, 'older_periods_backfilled': 0}}


class RightsSealRevisions(unittest.TestCase):
    def row(self, source):
        return {'series_id': source + ':s', 'source_id': source, 'name': 'seria', 'before': 1, 'after': 2}

    def test_seal_refuses_a_revision_from_a_source_without_production_profile(self):
        with self.assertRaisesRegex(ValueError, 'bez zgodnego produkcyjnego profilu'):
            gi_source_rights.seal(VIEW, package([self.row('lab-src')]))
        with self.assertRaisesRegex(ValueError, 'bez zgodnego produkcyjnego profilu'):
            gi_source_rights.seal(VIEW, package([self.row('missing-src')]))
        self.assertTrue(gi_source_rights.seal(VIEW, package([self.row('prod-src')])))

    def test_build_ships_only_catalog_cleared_revisions_with_their_attribution(self):
        rights = {sid: {'public': True, 'attribution': 'CC BY ' + sid} for sid in ('prod-src', 'lab-src')}
        rows = [self.row('prod-src'), self.row('lab-src')]
        built = gi_editorial_handoff.build(feed(rows), rights, {'prod-src'})
        self.assertEqual([r['source_id'] for r in built['statistics']['revisions_not_news']], ['prod-src'])
        self.assertEqual(built['excluded']['revisions_without_production_profile'], 1)
        self.assertEqual(built['sources'], [{'source_id': 'prod-src', 'attribution': 'CC BY prod-src'}])
        self.assertIn('korekty danych bez profilu produkcyjnego w katalogu praw 1', gi_editorial_handoff.render(built))
        sealed = gi_source_rights.seal(VIEW, json.dumps({**built, gi_source_rights.CATALOG_PIN: VIEW['view_of'],
                                                         'delivery_snapshot': {'gi_generation': 1, 'feed_sha256': 'b' * 64}}).encode())
        self.assertTrue(sealed)

    def test_build_without_catalog_keeps_the_previous_shape(self):
        rights = {'prod-src': {'public': True, 'attribution': 'CC BY prod-src'}}
        built = gi_editorial_handoff.build(feed([self.row('prod-src')]), rights)
        self.assertNotIn('revisions_without_production_profile', built['excluded'])
        self.assertEqual(built['sources'], [{'source_id': 'prod-src', 'attribution': 'CC BY prod-src'}])


class Workflow(unittest.TestCase):
    def test_keepalive_is_outside_the_cycle_concurrency_group(self):
        import yaml
        flow = yaml.safe_load((ROOT / '.github' / 'workflows' / 'gi.yml').read_text(encoding='utf-8'))
        self.assertNotIn('concurrency', flow)
        self.assertEqual(flow['jobs']['cycle']['concurrency'], {'group': 'gi-cycle', 'cancel-in-progress': False})
        self.assertNotIn('concurrency', flow['jobs']['keepalive'])
        self.assertEqual(flow['jobs']['cycle']['timeout-minutes'], 30)
        self.assertLessEqual(cycle.CYCLE_BUDGET + 120, flow['jobs']['cycle']['timeout-minutes'] * 60)


if __name__ == '__main__':
    unittest.main()
