"""Tomy historii bazy GI (runner/volumes.py): podział kopii bez straty. Dane syntetyczne, bez sieci. python -m unittest tests.test_claude_r52_tomy_20261223 -v"""
from __future__ import annotations

from contextlib import ExitStack, chdir, closing, redirect_stdout
from datetime import date, datetime, timedelta, timezone
import io
import itertools
import json
import lzma
import os
from pathlib import Path
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for folder in (ROOT, ROOT / 'tests'):
    sys.path.insert(0, str(folder))

from gi_sources.api import PREFIX, Api  # noqa: E402
from gi_sources.runner import BACKOFF_RELEASE_ACTION, Scheduler  # noqa: E402
from gi_sources.store import Link, Observation, Record, Series, SourceStore, utc_text  # noqa: E402
from runner import dbstore, volumes, volumes_proof  # noqa: E402
from runner.dbstore import PART_BYTES, STORED_READ_LIMIT  # noqa: E402
from runner.kv import KV  # noqa: E402
from test_claude_backoff_host_20261219 import feed, timed_out  # noqa: E402
from test_claude_review_sources_20261218 import Clock, FakeSource, reply  # noqa: E402

FIRST = datetime(2026, 11, 20, 6, 0, tzinfo=timezone.utc)
TODAY = datetime(2027, 2, 8, 12, 0, tzinfo=timezone.utc)             # do zamknięcia: listopad i grudzień
WHEN = {'run_id': 'r', 'parser_version': 'p/1', 'rights_ref': 'rights:test'}


def voting(store, number, votes, now, topic='pierwsza', occurred=None):
    key, votes_key = 'sejm:10:voting:1:%d' % number, 'sejm:10:voting-votes:1:%d' % number
    common = {'source_id': 'sejm-votings', 'response_sha256': '%064x' % number, 'occurred_at': occurred or now, 'title': 'Głosowanie %d' % number}
    store.put_record(Record(key, 'sejm_voting', source_record_id=str(number),
                            payload={'term': 10, 'sitting': 1, 'voting_number': number, 'topic': topic, 'date_local': now[:10]}, **common),
                     now=now, **WHEN)
    clubs = {}
    for _mp, _name, club, vote in votes:
        clubs.setdefault(club or '-', {}).setdefault(vote, 0)
        clubs[club or '-'][vote] += 1
    store.put_record(Record(votes_key, 'sejm_voting_votes', source_record_id=str(number) + '/votes',
                            payload={'votes_count': len(votes), 'clubs': clubs}, **common), now=now, **WHEN)
    store.replace_votes(votes_key, votes)
    store.put_link(Link(key, 'HAS_INDIVIDUAL_VOTES', votes_key, {'basis': 'test'}), source_id='sejm-votings', now=now)


def ballot(number, size=6):
    return [(mp, 'Poseł Żółć %d' % mp, None if mp == 3 else 'Klub %d' % (mp % 2), ('YES', 'NO', 'ABSTAIN')[(mp + number) % 3])
            for mp in range(1, size + 1)]


def collect(path, first, days, start=0):
    """Dni zbierania: przebiegi, pobrania, zdarzenia, zmiany, rekordy z rewizjami, głosy, serie z korektami. Bez losowości."""
    with SourceStore(path, data_nature='TEST_FIXTURE') as store:
        for source in ('sejm-votings', 'nbp-exchange-rates'):
            store.ensure_source(source, 3600)
        store.put_series(Series('nbp:A:EUR', 'nbp-exchange-rates', 'A:EUR', 'EUR', 'PLN', 'D', 'PL', 'REFERENCE_RATE_MID',
                                'https://api.nbp.pl/x'), now=utc_text(first), parser_version='p/1', rights_ref='rights:test')
        for key, kind in (('sejm:10:process:7', 'sejm_process'), ('eli:DU/2026/7', 'legal_act'), ('rm:agenda:UD7', 'government_project')):
            store.put_record(Record(key, kind, source_id='sejm-votings', source_record_id=key, payload={'number': '7', 'stages': []}, response_sha256='7' * 64),
                             now=utc_text(first), **WHEN)
        for mp, name, club, _vote in ballot(0):
            store.put_record(Record('sejm:10:mp:%d' % mp, 'sejm_mp', source_id='sejm-members', source_record_id=str(mp), title=name,
                                    payload={'term': 10, 'club': club}, response_sha256='8' * 64), now=utc_text(first), **WHEN)
        for day in range(start, start + days):
            now = utc_text(first + timedelta(days=day))
            for source in ('sejm-votings', 'nbp-exchange-rates'):
                run = 'run-%s-%d' % (source, day)
                store.start_run(run_id=run, source_id=source, trigger='schedule', correlation_id=run, now=now, app_version='1',
                                parser_version='p/1')
                store.log_event(now=now, log_class='operational', component='gi.sources', action='source.run.started', status='OK',
                                correlation_id=run, subject=source, app_version='1', detail={'run_id': run})
                store.record_fetch(run_id=run, source_id=source, url='https://example.org/%d' % day, requested_at=now, attempt=1,
                                   status=200, outcome='HTTP_200', byte_length=10, elapsed_ms=5, response_sha256='%064x' % day,
                                   etag=None, last_modified=None)
                store.finish_run(run, now=now, status='OK', duration_ms=5, counters={'requests': 1}, error_code=None, error_detail=None,
                                 notes={'dzień': day})
                store.update_state_after_run(source, status='OK', now=now, success=True, changed=True, next_due_at=now, backoff_until=None)
            voting(store, day, ballot(day), now)
            if day >= 5:                                     # późniejsza poprawka starszego głosowania
                voting(store, day - 5, ballot(day - 5), now, topic='poprawka %d' % day)
            store.put_observation(Observation('nbp:A:EUR', now[:10], now[:10], now[:10], '4.%04d' % day, '%064x' % day), run_id=run, now=now)
            store.put_observation(Observation('nbp:A:EUR', (first + timedelta(days=day - 1)).strftime('%Y-%m-%d'), now[:10], now[:10],
                                              '4.%04d1' % day, '%064x' % day), run_id=run, now=now)
            store.add_series_changes(run_id=run, source_id=source, now=now)
        store.log_event(now=utc_text(first), log_class='audit', component='test', action='x', status='OK', correlation_id='a', app_version='1')


def rows(path, sql):
    with closing(sqlite3.connect(path)) as con:
        return con.execute(sql).fetchall()


def vacuumed(path, out):
    with closing(sqlite3.connect(Path(path).as_uri() + '?mode=ro', uri=True)) as con:
        con.execute('VACUUM INTO ?', (str(out),))
    return Path(out).read_bytes()


def counted_uuid(start=1):
    counter = itertools.count(start)
    return mock.patch('uuid.uuid4', lambda: mock.Mock(hex='%032x' % next(counter)))


class Case(unittest.TestCase):
    DAYS = 70

    @classmethod
    def setUpClass(cls):
        cls.shared = Path(tempfile.mkdtemp(prefix='gi-tomy-'))
        cls.addClassCleanup(shutil.rmtree, cls.shared, True)
        cls.base = cls.shared / 'baza.sqlite3'
        with counted_uuid():
            collect(cls.base, FIRST, cls.DAYS)

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix='gi-tomy-'))
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.db = self.dir / 'gi_sources.sqlite3'
        shutil.copyfile(self.base, self.db)

    def parts(self, db=None, now=TODAY):
        """(plik części gorącej, pliki tomów, wpisy)."""
        folder = Path(tempfile.mkdtemp(dir=self.dir))
        hot, closed = volumes.split_all(db or self.db, folder, now)
        paths = []
        for blob, entry in closed:
            paths.append(folder / f'tom-{entry["until"][:10]}.sqlite3')
            paths[-1].write_bytes(volumes.unpack(blob, entry))
        return hot, paths, [entry for _blob, entry in closed]

    def same(self, one, other):
        self.assertEqual(volumes.differences(volumes.digest(one), volumes.digest(other)), [])


class SplitAndBuild(Case):
    def test_every_row_comes_back_and_the_source_is_untouched(self):
        with closing(sqlite3.connect(self.db)) as con:
            con.execute('PRAGMA schema_version = 77')
        before = self.db.read_bytes()
        hot, tomes, entries = self.parts()
        self.assertEqual([e['until'] for e in entries], ['2026-12-01T00:00:00Z', '2027-01-01T00:00:00Z'])
        for table in volumes.MOVED:
            moved = [entry['rows'][table] for entry in entries]
            self.assertTrue(all(moved), (table, moved))
            self.assertEqual(sum(moved) + rows(hot, f'SELECT COUNT(*) FROM {table}')[0][0], rows(self.db, f'SELECT COUNT(*) FROM {table}')[0][0])
        full = volumes.build(hot, tomes, self.dir / 'pelna.sqlite3')
        self.same(self.db, full)
        self.assertEqual(self.db.read_bytes(), before)
        dbstore.check_gi_db(hot.read_bytes(), 'TEST_FIXTURE')       # część gorąca sama jest poprawną bazą schematu 1
        dbstore.check_gi_db(full.read_bytes(), 'TEST_FIXTURE')
        # układ stron zależy od kolejności zapisów; po VACUUM obie bazy to te same bajty, z licznikiem zmian schematu włącznie
        self.assertEqual(vacuumed(self.db, self.dir / 'a'), vacuumed(full, self.dir / 'b'))

    def test_the_proof_sees_any_difference(self):
        reference = volumes.digest(self.db)
        for sql, table in (("UPDATE voting_votes SET vote='NOT_VOTED' WHERE canonical_id='sejm:10:voting-votes:1:1' AND mp_id=2", 'voting_votes'),
                           ("UPDATE runs SET rowid=rowid+1000 WHERE run_id='run-sejm-votings-3'", 'runs'),
                           ("DELETE FROM fetch_receipts WHERE fetch_id=5", 'fetch_receipts'),
                           ("UPDATE observations SET value=value+1e-9 WHERE period='2026-12-01'", 'observations'),
                           ('DROP INDEX changes_time', 'schema'), ('PRAGMA user_version=2', 'user_version')):
            with self.subTest(sql):
                shutil.copyfile(self.base, self.db)
                with closing(sqlite3.connect(self.db)) as con:
                    con.execute(sql)
                    con.commit()
                self.assertEqual(volumes.differences(reference, volumes.digest(self.db)), [table])

    def test_readers_answer_the_same(self):
        hot, tomes, _ = self.parts()
        full = volumes.build(hot, tomes, self.dir / 'pelna.sqlite3')
        editions = [date(2026, 11, 28), date(2026, 12, 20), date(2027, 1, 20)]
        before, after = (volumes_proof.answers(path, editions, 0) for path in (self.db, full))
        self.assertGreater(len(before), 40)
        self.assertEqual(after, before)
        # kontrola: sama część gorąca bez tomów daje czytelnikom co innego, więc porównanie coś mierzy
        self.assertNotEqual(volumes_proof.answers(hot, editions, 0), before)

    def test_the_proof_asks_every_private_api_route(self):
        asked, real = [], Api.get
        with mock.patch.object(Api, 'get', lambda api, path, query: asked.append(path) or real(api, path, query)):
            volumes_proof.answers(self.db, [date(2026, 11, 28)], 2)
        routes = [pattern for pattern, _handler, _allowed in Api(self.db, {}).routes]
        self.assertEqual([p.pattern for p in routes if not any(p.match(path.removeprefix(PREFIX)) for path in asked)], [])

    def test_a_base_that_cannot_be_read_is_not_equal_to_itself(self):
        with closing(sqlite3.connect(self.db)) as con:              # uszkodzony indeks: tabele się czytają, pytanie API już nie
            page, size = con.execute("SELECT rootpage, (SELECT page_size FROM pragma_page_size) FROM sqlite_schema WHERE name='event_log_time'").fetchone()
        with self.db.open('r+b') as file:
            file.seek((page - 1) * size)
            file.write(bytes(size))
        with self.assertRaisesRegex(RuntimeError, 'STORE_ERROR'):
            volumes_proof.answers(self.db, [date(2026, 11, 28)], 2)

    def test_what_collection_asks_about_stays_hot(self):
        old = utc_text(FIRST - timedelta(days=9))
        with SourceStore(self.db) as store:
            with counted_uuid(10**6):
                for run, source, status, end in (('wisi', 'cicho', 'RUNNING', None), ('ok', 'cicho', 'OK', old), ('zle', 'cicho', 'FAILED_HTTP', old)):
                    store.db.execute("INSERT INTO runs(run_id,source_id,trigger,correlation_id,started_at,finished_at,status,app_version,parser_version) "
                                     "VALUES(?,?,'t','c',?,?,?,'1','1')", (run, source, old, end, status))
                    store.add_change(now=old, run_id=run, source_id=source, kind='OBSERVATION_NEW', entity_kind='series', entity_id=run,
                                     record_type=None, title=None, detail={})
                for action in (BACKOFF_RELEASE_ACTION, 'source.run.started'):       # zwolnienie nie jest najwyższym wierszem
                    store.log_event(now=old, log_class='operational', component='c', action=action, status='OK', correlation_id='c',
                                    subject='cicho', app_version='1')
        hot, tomes, _ = self.parts()
        self.assertEqual({r for r, in rows(hot, "SELECT run_id FROM runs WHERE source_id='cicho'")}, {'wisi', 'ok', 'zle'})
        self.assertEqual(rows(hot, "SELECT COUNT(*) FROM changes WHERE source_id='cicho'"), [(3,)])
        self.assertEqual(rows(hot, f"SELECT COUNT(*) FROM event_log WHERE action='{BACKOFF_RELEASE_ACTION}' OR log_class='audit'"), [(2,)])
        for table in ('runs', 'event_log', 'changes', 'fetch_receipts', 'record_revisions'):    # najwyższy numer nigdy nie wraca do obiegu
            self.assertEqual(rows(hot, f'SELECT MAX(rowid) FROM {table}'), rows(self.db, f'SELECT MAX(rowid) FROM {table}'))
        self.same(self.db, volumes.build(hot, tomes, self.dir / 'pelna.sqlite3'))

    def test_highest_row_stays_hot_when_everything_is_old(self):
        hot, tomes, _ = self.parts(now=TODAY + timedelta(days=400))
        for table in ('runs', 'event_log', 'changes', 'fetch_receipts', 'record_revisions'):
            self.assertEqual(rows(hot, f'SELECT MAX(rowid) FROM {table}'), rows(self.db, f'SELECT MAX(rowid) FROM {table}'))
        self.same(self.db, volumes.build(hot, tomes, self.dir / 'pelna.sqlite3'))

    def test_a_missing_or_foreign_part_is_an_error_not_a_smaller_base(self):
        hot, tomes, _ = self.parts()
        full = volumes.build(hot, tomes[:1], self.dir / 'pelna.sqlite3')
        self.assertTrue(volumes.differences(volumes.digest(self.db), volumes.digest(full)))
        with self.assertRaises(sqlite3.IntegrityError):         # ten sam tom dwa razy: kolizja kluczy, nic cicho pominięte
            volumes.build(hot, [tomes[0], *tomes], self.dir / 'pelna.sqlite3')


class Readers(Case):
    """Dowód o czytelnikach (runner/volumes_proof.py): każde pytanie jest zadane, a każda odpowiedź rozstrzyga o wyniku."""
    DAYS = 5
    NOW = datetime(2026, 11, 24, 6, 0, tzinfo=timezone.utc)                      # koniec danych: okno drugiego wydania jeszcze trwa
    WINDOWS = {date(2026, 11, 23): ('2026-11-22T19:45:00Z', '2026-11-23T19:45:00Z', datetime(2026, 11, 23, 19, 45, tzinfo=timezone.utc)),
               date(2026, 11, 24): ('2026-11-23T19:45:00Z', '2026-11-24T19:45:00Z', NOW)}

    def proof(self, editions=tuple(WINDOWS), history=0, spoil=None):
        """(wyniki dowodu, [(czytelnik, pytanie, odpowiedź)]). Odpowiedź numer `spoil` jest podmieniona na inną."""
        calls = []

        def watched(reader, real, spoiled):
            def call(*args, **options):
                if sys._getframe(1).f_globals['__name__'] != volumes_proof.__name__:
                    return real(*args, **options)                                # czytelnicy pytają też siebie nawzajem
                if reader == 'get':
                    asked = (args[1].removeprefix(PREFIX), *sorted((key, value) for key, value in args[2].items()
                                                                   if key != 'offset' and (key, value) != ('limit', '7')))
                else:
                    asked = (*(a for a in args if isinstance(a, (str, date))),
                             *sorted((key, value) for key, value in options.items() if isinstance(value, (str, date, type(None)))))
                number = len(calls)
                calls.append(None)
                answer = real(*args, **options)
                calls[number] = reader, asked, answer
                return spoiled(answer) if number == spoil else answer
            return call
        more_items, more_keys = lambda answer: [*answer, 'x'], lambda answer: {**answer, 'x': 1}  # noqa: E731
        with ExitStack() as patches:
            for place, reader, spoiled in (
                    (volumes_proof.briefing, 'build_brief', more_keys), (volumes_proof.briefing, 'render_markdown', lambda text: text + 'x'),
                    (volumes_proof, 'build_feed', more_keys), (SourceStore, 'source_states_at', more_items),
                    (volumes_proof, 'unrecovered_details', more_items), (volumes_proof, 'build_export', more_keys),
                    (volumes_proof.portal_contract_v2, 'upgrade', more_keys), (volumes_proof, 'coverage_matrix', more_keys),
                    (volumes_proof, 'export_rows', more_items), (Api, 'get', lambda answer: (answer[0], more_keys(answer[1])))):
                patches.enter_context(mock.patch.object(place, reader, watched(reader, getattr(place, reader), spoiled)))
            patches.enter_context(mock.patch.object(volumes_proof, 'PAGE', 7))
            return volumes_proof.answers(self.db, list(editions), history), calls

    def test_every_reader_is_asked_about_everything(self):
        _, calls = self.proof()
        expected = [('coverage_matrix', (self.NOW,)), *(('export_rows', (('schema', schema), ('since', None))) for schema in ('sd-audit/1', 'sd-audit/2'))]
        for day, (since, until, seen) in self.WINDOWS.items():
            expected += [('build_brief', (('now', seen), ('since', since))), ('render_markdown', ()), ('source_states_at', (until,)),
                         ('build_feed', (('edition', day), ('now', seen))), ('build_feed', (('edition', day), ('now', self.NOW))),
                         ('unrecovered_details', (since, until)), ('build_export', (('edition', day), ('now', seen))), ('upgrade', (('now', seen),))]
        self.assertCountEqual([call[:2] for call in calls if call[0] != 'get'], expected)
        self.assertTrue(all('countries_available' in answer for reader, _, answer in calls if reader == 'upgrade'))

        ids = {one for one, in rows(self.db, 'SELECT canonical_id FROM records')}
        expected = {(path,) for path in ('/status', '/coverage', '/ecosystem/module-status', '/poland/sejm/overview', '/poland/sejm/sittings',
                                         '/poland/sejm/mps', '/economy/poland', '/economy/series', '/changes', '/events', '/ecosystem/audit',
                                         '/poland/government/projects', '/poland/sejm/votings', '/poland/sejm/processes', '/poland/law/acts',
                                         '/poland/legislation/lifecycle', '/poland/sejm/interpellations', '/poland/sejm/processes/7',
                                         '/poland/law/acts/DU/2026/7')}
        expected |= {('/changes', ('all', '1')), ('/search', ('q', 'ustaw')), ('/poland/government/project', ('id', 'rm:agenda:UD7')),
                     ('/economy/observations', ('id', 'nbp:A:EUR'), ('revisions', '1'))}
        expected |= {('/records/history', ('id', one)) for one in ids} | {('/poland/sejm/mps/%d' % mp, ('limit', '200')) for mp in range(1, 7)}
        expected |= {('/poland/sejm/votings/1/%d' % number,) for number in range(self.DAYS)}
        for day, (since, until, _seen) in self.WINDOWS.items():
            expected |= {(path, ('date', str(day))) for path in ('/editorial/newsroom', '/overview/current', '/poland/sejm/overview')}
            expected |= {('/editorial/brief', ('since', since)), ('/calendar', ('from', str(day)), ('to', str(day + timedelta(days=30))))}
            expected |= {('/editorial/brief/list', ('list', name), ('since', since), ('until', until)) for name in
                         ('process_steps', 'sejm_sittings', 'acts_published', 'acts_ahead', 'sittings_ahead', 'committee_sittings_ahead', 'needs_validation')}
        answered = {}                                                            # na każde pytanie: ostatnia strona
        for reader, asked, answer in calls:
            if reader == 'get':
                self.assertEqual(answer[0], 200, asked)                          # dwie takie same odmowy niczego by nie dowodziły
                answered[asked] = answer[1]
        self.assertEqual(answered.keys(), expected)
        self.assertEqual([asked for asked, body in answered.items() if (body['data'] or {}).get('next_offset') is not None], [])
        pages = [asked for reader, asked, _ in calls if reader == 'get'].count(('/changes', ('all', '1')))
        self.assertGreater(pages, 2)

    def test_every_single_answer_counts(self):
        day = date(2026, 11, 23)
        reference, calls = self.proof([day])
        self.assertEqual(self.proof([day])[0], reference)
        named = {'build_brief': {'pakiet dnia'}, 'render_markdown': {'pakiet dnia (md)'}, 'source_states_at': {'stan źródeł'},
                 'build_feed': {'plan 23.11 19:45', 'plan 24.11 06:00'}, 'unrecovered_details': {'porzucone szczegóły'},
                 'build_export': {'portal v1', 'portal v2'}, 'upgrade': {'portal v2'}, 'coverage_matrix': {'pokrycie'},
                 'export_rows': {'sd-audit/1', 'sd-audit/2'}}
        touched = {}
        for number, (reader, asked, _answer) in enumerate(calls):
            spoiled = self.proof([day], spoil=number)[0]
            self.assertEqual(spoiled.keys(), reference.keys())
            changed = {name for name in reference if spoiled[name] != reference[name]}
            self.assertTrue(changed, (reader, asked))
            if reader == 'get':
                self.assertEqual((len(changed), min(changed)[:4]), (1, 'API '), asked)
            touched.setdefault(reader, set()).update(name.removeprefix(f'{day} ') for name in changed)
        api = touched.pop('get')
        self.assertEqual(touched, named)
        self.assertEqual({name.removeprefix(f'{day} ') for name in reference}, api.union(*named.values()))

    def test_a_sample_is_smaller_and_never_empty(self):
        whole, sample = ([asked[0] for reader, asked, _ in self.proof(history=history)[1] if reader == 'get'] for history in (0, 2))
        self.assertEqual(set(whole), {*sample, *(path for path in whole if path.startswith(('/poland/sejm/mps/', '/poland/sejm/votings/')))})
        for path in ('/records/history', '/poland/sejm/mps/', '/poland/sejm/votings/'):
            asked = [sum(one.startswith(path) for one in all_of) for all_of in (sample, whole)]
            self.assertTrue(2 <= asked[0] < asked[1], (path, asked))
        self.assertEqual(self.proof(history=10**6)[0], self.proof()[0])

    def tell(self, *args, answers):
        out = io.StringIO()
        with mock.patch.object(volumes_proof, 'answers', side_effect=answers) as asked, redirect_stdout(out):
            code = volumes_proof.main([str(arg) for arg in args])
        return code, json.loads(out.getvalue()), asked

    def test_one_difference_anywhere_is_code_1_and_has_a_name(self):
        other = self.dir / 'inna.sqlite3'
        shutil.copyfile(self.db, other)
        days = ('--edition', '2026-11-23', '--edition', '2026-11-24')
        good = {'pokrycie': 'a', 'API /status': 'b'}
        code, told, asked = self.tell(self.db, other, *days, answers=[good, good])
        counted = sum(rows(self.db, f'SELECT COUNT(*) FROM {table}')[0][0] for table in volumes.digest(self.db)['tables'])
        self.assertEqual((code, told), (0, {'identical': True, 'rows': counted, 'tables': len(volumes.digest(self.db)['tables']),
                                            'different_tables': [], 'answers': 2, 'different_answers': []}))
        self.assertEqual([call.args for call in asked.call_args_list], [(path, list(self.WINDOWS), 200) for path in (self.db, other)])
        self.assertEqual([call.args[2] for call in self.tell(self.db, other, *days, '--history', 0, answers=[good, good])[2].call_args_list], [0, 0])
        for wrong, names in (({**good, 'pokrycie': 'c'}, ['pokrycie']), ({'pokrycie': 'a'}, ['API /status']), ({**good, 'nowa': 'd'}, ['nowa'])):
            code, told, _ = self.tell(self.db, other, *days, answers=[good, wrong])
            self.assertEqual((code, told['identical'], told['different_tables'], told['different_answers']), (1, False, [], names))
        with closing(sqlite3.connect(other)) as con, con:
            con.execute('DELETE FROM fetch_receipts WHERE fetch_id=2')
        code, told, _ = self.tell(self.db, other, *days, answers=[good, good])
        self.assertEqual((code, told['identical'], told['different_tables'], told['different_answers']), (1, False, ['fetch_receipts'], []))


class CollectionGoesOn(Case):
    """Ta sama praca na pełnej bazie i na części gorącej daje po złożeniu tę samą bazę."""

    def after(self, work):
        hot, tomes, _ = self.parts()
        for path in (self.db, hot):
            with counted_uuid(10**6), mock.patch('os.getpid', lambda: 1):
                work(path)
        self.same(self.db, volumes.build(hot, tomes, self.dir / 'pelna.sqlite3'))
        return hot, tomes

    def swap(self, store, number, now):
        """Zamiana głosów dwóch posłów tego samego klubu: podsumowanie klubów i skrót rekordu zostają te same."""
        votes, key = ballot(number), 'sejm:10:voting-votes:1:%d' % number
        votes[0], votes[4] = (*votes[0][:3], votes[4][3]), (*votes[4][:3], votes[0][3])
        self.assertEqual(votes[0][2], votes[4][2])
        content = lambda: tuple(store.db.execute('SELECT content_sha256, occurred_at FROM records WHERE canonical_id=?', (key,)).fetchone())  # noqa: E731
        before = content()
        voting(store, number, votes, now, topic='zamiana', occurred=before[1])
        self.assertEqual(content(), before)

    def test_more_days(self):
        self.after(lambda path: collect(path, FIRST, 20, start=70))

    def test_votes_changed_after_their_month_was_closed(self):
        now = utc_text(TODAY)

        def work(path):
            with SourceStore(path) as store:
                voting(store, 1, ballot(1), now)                         # te same głosy przeczytane jeszcze raz
                voting(store, 2, ballot(2, size=5), now)                 # inna treść
                voting(store, 3, [], now)                                # już bez głosów imiennych
                self.swap(store, 4, now)
        hot, _ = self.after(work)
        self.assertEqual(rows(hot, "SELECT COUNT(*) FROM voting_votes WHERE canonical_id='sejm:10:voting-votes:1:3'"), [(0,)])

    def test_votes_closed_twice(self):
        hot, tomes, entries = self.parts()
        now = utc_text(TODAY)
        for path in (self.db, hot):
            with counted_uuid(10**6), SourceStore(path) as store:
                voting(store, 1, ballot(2), now, topic='ponownie')
                self.swap(store, 4, now)                        # skrót rekordu bez zmian: rozstrzyga nowszy tom
        month = volumes.due(hot, TODAY + timedelta(days=80), entries[-1]['until'])
        later, blob, entry = volumes.close(hot, *month, Path(tempfile.mkdtemp(dir=self.dir)))
        again = later.parent / 'tom-3.sqlite3'
        again.write_bytes(volumes.unpack(blob, entry))
        month = volumes.due(later, TODAY + timedelta(days=80), entry['until'])
        last, blob, entry = volumes.close(later, *month, Path(tempfile.mkdtemp(dir=self.dir)))
        final = last.parent / 'tom-4.sqlite3'
        final.write_bytes(volumes.unpack(blob, entry))
        self.assertIn(('sejm:10:voting-votes:1:1',), rows(final, 'SELECT canonical_id FROM votes_of'))
        self.same(self.db, volumes.build(last, [*tomes, again, final], self.dir / 'pelna.sqlite3'))

    def test_the_real_scheduler(self):
        """Prawdziwy Scheduler: awaria sprzed miesięcy, zwolnienie z backoffu, domknięcie przerwanego przebiegu, nowe pobrania."""
        adapters = {a.source_id: a for a in (feed('jeden'), feed('dwa'), feed('trzy', interval=1800))}

        def run(path, start, script):
            clock = Clock(start)
            source = FakeSource(clock)
            with SourceStore(path, data_nature='TEST_FIXTURE') as store:
                scheduler = Scheduler(path, adapters, sender=source, now=clock.now, sleeper=clock.sleep, monotonic=clock.monotonic)
                scheduler.register(store)
                for step, broken in enumerate(script):
                    for name in adapters:
                        source.on(rf'/{name}$', timed_out if name == broken else reply({'items': [step, step + 1]}))
                    scheduler.run_due(store)
                    clock.advance(1900)
                return clock.now()
        with counted_uuid(10**5):
            run(self.db, FIRST + timedelta(days=1), ['dwa', 'jeden', None, 'dwa'])
        with closing(sqlite3.connect(self.db)) as con:          # przebieg przerwany w listopadzie; źródło ruszy dopiero teraz
            con.execute("UPDATE runs SET status='RUNNING', finished_at=NULL WHERE run_id=(SELECT last_run_id FROM source_state WHERE source_id='jeden')")
            con.commit()
        self.after(lambda path: run(path, TODAY, ['dwa', None, 'trzy', None]))
        new = rows(self.db, f"SELECT COUNT(DISTINCT source_id) FROM runs WHERE started_at>='{utc_text(TODAY)}'")
        self.assertEqual(new, [(3,)])                           # po podziale naprawdę zbierano ze wszystkich źródeł


class OneMonth(Case):
    def test_only_whole_months_older_than_the_window(self):
        month = lambda now, last=None: [volumes._day(m)[:10] for m in volumes.due(self.db, now, last) or ()]  # noqa: E731
        at = lambda *day: datetime(*day, tzinfo=timezone.utc)  # noqa: E731
        self.assertEqual(month(at(2027, 1, 4, 23)), [])
        self.assertEqual(month(at(2027, 1, 5)), ['2026-11-20', '2026-12-01'])
        self.assertEqual(month(at(2027, 2, 4), '2026-12-01T00:00:00Z'), [])
        self.assertEqual(month(at(2027, 2, 5), '2026-12-01T00:00:00Z'), ['2026-12-01', '2027-01-01'])
        empty = self.dir / 'pusta.sqlite3'
        SourceStore(empty).close()
        self.assertIsNone(volumes.due(empty, TODAY))

    def test_a_month_too_big_for_one_value_is_closed_in_pieces(self):
        whole = volumes.close(self.db, *volumes.due(self.db, TODAY), Path(tempfile.mkdtemp(dir=self.dir)))[2]
        with mock.patch.object(volumes, 'PART_BYTES', whole['bytes'] - 1):
            hot, tomes, entries = self.parts()
        self.assertEqual(entries[0]['until'], '2026-11-25T00:00:00Z')
        self.assertGreater(len(entries), 2)
        self.same(self.db, volumes.build(hot, tomes, self.dir / 'pelna.sqlite3'))
        with mock.patch.object(volumes, 'PART_BYTES', 10), self.assertRaises(volumes.VolumeError):
            self.parts()

    def test_a_lossy_split_never_leaves(self):
        lossy = {**volumes.MOVED, 'runs': volumes.MOVED['runs'] + " AND run_id<>'run-sejm-votings-2'"}
        real = volumes._fill

        def forget(con, source, table, target='main', where='1'):      # wiersz nie trafia ani do tomu, ani do części gorącej
            return real(con, source, table, target, where.replace('IS NOT TRUE', "IS NOT TRUE AND run_id<>'run-sejm-votings-2'")
                        if table == 'runs' else where)
        before = self.db.read_bytes()
        with mock.patch.object(volumes, 'MOVED', lossy), mock.patch.object(volumes, '_fill', forget), \
                self.assertRaisesRegex(volumes.VolumeError, 'runs'):
            self.parts()
        self.assertEqual(self.db.read_bytes(), before)


class Pack(Case):
    def test_only_the_very_bytes_from_the_manifest(self):
        _hot, blob, entry = volumes.close(self.db, *volumes.due(self.db, TODAY), Path(tempfile.mkdtemp(dir=self.dir)))
        raw = volumes.unpack(blob, entry)
        other = lzma.compress(raw, preset=0)
        for bad in (blob[:-1], blob + b'x', other):
            with self.subTest(len(bad)), self.assertRaises(volumes.VolumeError):
                volumes.unpack(bad, entry)
        for change in ({'raw_bytes': len(raw) - 1}, {'raw_sha256': '0' * 64}):           # bomba albo obca treść
            with self.subTest(change), self.assertRaises(volumes.VolumeError):
                volumes.unpack(blob, {**entry, **change})


class Unused(unittest.TestCase):
    def test_nothing_in_the_runner_uses_it(self):
        """Propozycja czeka na decyzję właściciela: włączenie wymaga osobnej, odebranej zmiany."""
        users = [str(path.relative_to(ROOT)) for folder in ('runner', 'gi_sources', 'tools', '.github') for path in (ROOT / folder).rglob('*')
                 if path.suffix in ('.py', '.yml') and path.name not in ('volumes.py', 'volumes_proof.py')
                 and 'volumes' in path.read_text(encoding='utf-8')]
        self.assertEqual(users, [])


class Tool(Case):
    def run_tool(self, *args, code=0, module='runner.volumes', cwd=ROOT):
        done = subprocess.run([sys.executable, '-m', module, *map(str, args)], cwd=cwd, env={**os.environ, 'PYTHONPATH': str(ROOT), 'PYTHONUTF8': '1'},
                              capture_output=True, text=True, encoding='utf-8')
        self.assertEqual(done.returncode, code, done.stderr)
        return done

    def test_the_commands_from_the_readme_work_as_written(self):
        """Ścieżki w README są względne. Dopisana jest tylko data: bez niej podział zależałby od dnia testu. Cofnięcie zapisuje
        złożoną bazę w magazynie (tu: katalog), w którym leży już inna."""
        commands = [shlex.split(line, comments=True)[2:] for line in re.findall(r'^python -m runner.*$', self.chapter(), re.M)]
        self.assertEqual([command[:2] for command in commands],
                         [['runner.volumes', 'split'], ['runner.volumes', 'merge'], ['runner.volumes_proof', 'kopia.sqlite3'],
                          ['runner.dbstore', 'restore-file'], ['runner.dbstore', 'check-all']])
        shutil.copyfile(self.base, self.dir / 'kopia.sqlite3')
        collect(self.dir / 'inna.sqlite3', FIRST, 20)
        for name in ('kopia.sqlite3', 'inna.sqlite3'):                           # magazyn przyjmuje tylko bazy z tą nazwą danych
            with closing(sqlite3.connect(self.dir / name)) as con, con:
                con.execute("UPDATE meta SET value='REAL_PUBLIC_SOURCES' WHERE key='data_nature'")
        for module, *args in commands[:3]:
            told = self.run_tool(*args, *(('--today', '2027-02-08') if args[0] == 'split' else ()), module=module, cwd=self.dir).stdout
        self.assertTrue(json.loads(told)['identical'])
        store = {'KV_MOCK_DIR': str(self.dir / 'magazyn'), 'GI_CYCLE_PAUSED': '1'}
        out = io.StringIO()
        with mock.patch.dict(os.environ, store), chdir(self.dir), redirect_stdout(out), \
                mock.patch.object(dbstore, 'writers_stopped', return_value=(True, {})):
            dbstore.main(['restore-file', 'inna.sqlite3', '--empty-store', '--apply'])
            for _module, *args in commands[3:]:
                dbstore.main(args)
            _meta, raw = dbstore.load_consistent(KV.from_env().get)
        (self.dir / 'z magazynu.sqlite3').write_bytes(raw)
        self.same(self.dir / 'kopia.sqlite3', self.dir / 'z magazynu.sqlite3')

    def chapter(self):
        return (ROOT / 'README.md').read_text(encoding='utf-8').split('\n#### Pojemność na lata')[1].split('\n### ')[0]

    def test_the_readme_says_from_which_day_a_split_is_possible(self):
        told = re.search(r'przed \*\*(\d+) I (\d{4})\*\* `split` odmówi \(„(.+?)”', self.chapter().replace('\n', ' '))
        first = date(int(told[2]), 1, int(told[1]))
        args = ('split', '--db', self.db, '--out', self.dir / 'podzial', '--today')
        self.assertIn(told[3], self.run_tool(*args, first - timedelta(days=1), code=1).stderr)
        self.assertFalse((self.dir / 'podzial').exists())
        self.assertEqual(len(json.loads(self.run_tool(*args, first).stdout)['volumes']), 1)

    def test_the_sizes_in_the_readme_follow_from_what_was_measured(self):
        """Rozmiar po xz to zmierzony początek i zmierzony stan po 360 dniach przyrostu, dalej w linii prostej; zapisy KV to
        (części po PART_BYTES + 2) w każdym z 96 cykli, jak przy MAX_PARTS w dbstore.py."""
        text = self.chapter().replace('\n', ' ')
        start, end = (float(x.replace(',', '.')) for x in re.search(r'po xz ([\d,]+) MB na początku i ([\d,]+) MB po 360 dniach', text).groups())
        whole = [int(x) for x in re.findall(r'/ (\d+) MB', re.search(r'\| cała baza: rozpakowana / po xz \|(.+)', self.chapter())[1])]
        for size, years in zip(whole, (1, 3, 5), strict=True):
            self.assertAlmostEqual(size, start + (end - start) / 360 * 365.25 * years, delta=1)
        writes = [int(x) for x in re.findall(r'(\d+) / \d+', re.search(r'\| zapisy KV na dobę .+?\|(.+)', self.chapter())[1])]
        self.assertEqual(writes, [96 * (-(-size * 10**6 // PART_BYTES) + 2) for size in whole])
        full = date(2026, 12, 10) + timedelta(days=(STORED_READ_LIMIT / 10**6 - start) / (end - start) * 360)
        self.assertEqual((full.month, full.year), (9, 2027))
        self.assertIn('limit 60 MiB po kompresji ok. IX 2027', text)

    def test_there_and_back(self):
        out, back = self.dir / 'podzial', self.dir / 'z powrotem.sqlite3'
        made = json.loads(self.run_tool('split', '--db', self.db, '--out', out, '--today', '2027-02-08').stdout)
        self.assertEqual(len(made['volumes']), 2)
        self.assertEqual(sorted(p.name for p in out.iterdir()),
                         ['goraca.sqlite3', 'tom-2026-12-01.sqlite3.xz', 'tom-2027-01-01.sqlite3.xz', 'tomy.json'])
        self.run_tool('split', '--db', self.db, '--out', out, code=1)            # nic nie nadpisuje
        self.run_tool('merge', '--from', out, '--out', back)
        self.assertTrue(json.loads(self.run_tool('prove', self.db, back).stdout)['identical'])
        self.run_tool('prove', self.db, out / 'goraca.sqlite3', code=1)
        readers = ('--edition', '2026-12-20', '--history', '3')
        self.assertTrue(json.loads(self.run_tool(self.db, back, *readers, module='runner.volumes_proof').stdout)['identical'])
        self.run_tool(self.db, out / 'goraca.sqlite3', *readers, code=1, module='runner.volumes_proof')
        kept = self.db.read_bytes()
        self.run_tool('merge', '--from', out, '--out', self.db, code=1)
        self.assertEqual(self.db.read_bytes(), kept)
        tome = out / 'tom-2026-12-01.sqlite3.xz'
        tome.write_bytes(tome.read_bytes()[:-3])
        self.run_tool('merge', '--from', out, '--out', self.dir / 'inna.sqlite3', code=1)
        self.assertFalse((self.dir / 'inna.sqlite3').exists())

    def test_a_manifest_without_a_volume_does_not_make_a_smaller_database(self):
        """Wpis tomu usunięty ze spisu, brak skrótu całości albo inny skrót: kod 1, powód na wyjściu i żadnego pliku."""
        out, back = self.dir / 'podzial', self.dir / 'zlozona.sqlite3'
        self.run_tool('split', '--db', self.db, '--out', out, '--today', '2027-02-08')
        manifest = json.loads((out / 'tomy.json').read_text(encoding='utf-8'))
        self.assertEqual(manifest['whole'], volumes.digest(self.db))
        less = {**manifest['whole'], 'tables': {**manifest['whole']['tables'], 'series': [0, volumes.sha(b'')]}}
        for changed, reason in (({'volumes': manifest['volumes'][:1]}, 'changes, event_log, fetch_receipts'),
                                ({'volumes': manifest['volumes'][1:]}, 'changes, event_log, fetch_receipts'),
                                ({'volumes': []}, 'changes, event_log, fetch_receipts'), ({'whole': less}, ': series;'),
                                *(({'whole': bad}, 'brak skrótu całości') for bad in (
                                    None, 'napis', {}, {'tables': {}}, {**manifest['whole'], 'tables': []}))):
            wrong = {key: value for key, value in {**manifest, **changed}.items() if value is not None}
            (out / 'tomy.json').write_text(json.dumps(wrong), encoding='utf-8')
            said = self.run_tool('merge', '--from', out, '--out', back, code=1).stderr
            self.assertIn(reason, said)
            self.assertEqual(len(said.splitlines()), 1, said)                    # zdanie, a nie ślad Pythona
            self.assertFalse(back.exists())
        (out / 'tomy.json').write_text(json.dumps(manifest), encoding='utf-8')
        self.run_tool('merge', '--from', out, '--out', back)
        self.same(self.db, back)

    def test_killed_half_way(self):
        """Proces zabity w trakcie podziału: kopia źródłowa cała, wyniku nie ma, ponowienie działa."""
        before, out = self.db.read_bytes(), self.dir / 'podzial'
        script = ('import os, sys\nfrom runner import volumes\nreal = volumes._fill\ndef fill(con, source, table, *a, **k):\n'
                  '    if table == "records": os._exit(9)\n    return real(con, source, table, *a, **k)\nvolumes._fill = fill\n'
                  'volumes.main(sys.argv[1:])\n')
        args = ['split', '--db', str(self.db), '--out', str(out), '--today', '2027-02-08']
        done = subprocess.run([sys.executable, '-c', script, *args], cwd=ROOT, capture_output=True)
        self.assertEqual(done.returncode, 9, done.stderr)
        self.assertFalse(out.exists())
        self.assertEqual(self.db.read_bytes(), before)
        self.run_tool(*args)
        self.run_tool('merge', '--from', out, '--out', self.dir / 'pelna.sqlite3')
        self.same(self.db, self.dir / 'pelna.sqlite3')


if __name__ == '__main__':
    unittest.main()
