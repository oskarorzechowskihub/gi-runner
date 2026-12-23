"""Tomy historii bazy GI (runner/volumes.py): podział kopii bez straty. Dane syntetyczne, bez sieci. python -m unittest tests.test_claude_r52_tomy_20261223 -v"""
from __future__ import annotations

from contextlib import closing
from datetime import date, datetime, timedelta, timezone
import itertools
import json
import lzma
from pathlib import Path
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
from test_claude_backoff_host_20261219 import feed, timed_out  # noqa: E402
from test_claude_review_sources_20261218 import Clock, FakeSource, reply  # noqa: E402

FIRST = datetime(2026, 11, 20, 6, 0, tzinfo=timezone.utc)
TODAY = datetime(2027, 2, 8, 12, 0, tzinfo=timezone.utc)             # do zamknięcia: listopad i grudzień
WHEN = {'run_id': 'r', 'parser_version': 'p/1', 'rights_ref': 'rights:test'}


def voting(store, number, votes, now, topic='pierwsza', occurred=None):
    key = 'tst:voting:%d' % number
    common = {'source_id': 'sejm-votings', 'response_sha256': '%064x' % number, 'occurred_at': occurred or now, 'title': 'Głosowanie %d' % number}
    store.put_record(Record(key, 'sejm_voting', source_record_id=str(number),
                            payload={'sitting': 1, 'voting_number': number, 'topic': topic, 'date_local': now[:10]}, **common),
                     now=now, **WHEN)
    clubs = {}
    for _mp, _name, club, vote in votes:
        clubs.setdefault(club or '-', {}).setdefault(vote, 0)
        clubs[club or '-'][vote] += 1
    store.put_record(Record(key + ':votes', 'sejm_voting_votes', source_record_id=str(number) + '/votes',
                            payload={'votes_count': len(votes), 'clubs': clubs}, **common), now=now, **WHEN)
    store.replace_votes(key + ':votes', votes)
    store.put_link(Link(key, 'HAS_INDIVIDUAL_VOTES', key + ':votes', {'basis': 'test'}), source_id='sejm-votings', now=now)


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
            store.put_record(Record(key, kind, source_id='sejm-votings', source_record_id=key, payload={'n': 7}, response_sha256='7' * 64),
                             now=utc_text(first), **WHEN)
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
    @classmethod
    def setUpClass(cls):
        cls.shared = Path(tempfile.mkdtemp(prefix='gi-tomy-'))
        cls.addClassCleanup(shutil.rmtree, cls.shared, True)
        cls.base = cls.shared / 'baza.sqlite3'
        with counted_uuid():
            collect(cls.base, FIRST, 70)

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
        for sql, table in (("UPDATE voting_votes SET vote='NOT_VOTED' WHERE canonical_id='tst:voting:1:votes' AND mp_id=2", 'voting_votes'),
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
        votes, key = ballot(number), 'tst:voting:%d:votes' % number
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
        self.assertEqual(rows(hot, "SELECT COUNT(*) FROM voting_votes WHERE canonical_id='tst:voting:3:votes'"), [(0,)])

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
        self.assertIn(('tst:voting:1:votes',), rows(final, 'SELECT canonical_id FROM votes_of'))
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
    def run_tool(self, *args, code=0, module='runner.volumes'):
        done = subprocess.run([sys.executable, '-m', module, *map(str, args)], cwd=ROOT, capture_output=True, text=True, encoding='utf-8')
        self.assertEqual(done.returncode, code, done.stderr)
        return done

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
