"""Odtwarzanie bazy GI: odmowy i porządki, których żaden test nie pilnował (usunięte z kodu przechodziły wszystkie testy).
Izolowane: magazyn to katalog tymczasowy, dane syntetyczne, bez sieci."""
import json
from pathlib import Path
import sqlite3
import sys
from unittest import main, mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'tests')]
from runner import dbstore  # noqa: E402
from runner.kv import KVError  # noqa: E402
import test_claude_v51_dbstore_20261220 as older  # noqa: E402

NOW = '2026-12-05T12:00:00Z'


def broken_inside(raw, folder):
    """Schemat się zgadza, a w pliku są strony, do których nic nie prowadzi: widzi to tylko PRAGMA integrity_check."""
    path = Path(folder) / 'zepsuta.sqlite3'
    path.write_bytes(raw)
    con = sqlite3.connect(path)
    con.execute('CREATE TABLE z (a TEXT)')
    con.executemany('INSERT INTO z VALUES (?)', [('x' * 200,)] * 200)
    con.commit()
    con.execute('PRAGMA writable_schema=ON')
    con.execute("DELETE FROM sqlite_master WHERE name='z'")
    con.commit()
    con.close()
    return path.read_bytes()


class Refusals(older.Base):
    def files(self):
        return {p.name: p.read_bytes() for p in self.kvdir.iterdir()}

    def command(self, *args):
        """(kod albo zdanie odmowy, wynik) prawdziwego polecenia."""
        with mock.patch.object(sys, 'argv', ['dbstore', *args]), mock.patch('builtins.print') as out:
            try:
                dbstore.cli()
            except SystemExit as end:
                return end.code, None
        return 0, json.loads(out.call_args.args[0])

    def restored_from(self, raw, *args, name='kopia.sqlite3'):
        path = Path(self.tmp.name) / name
        path.write_bytes(raw)
        return self.command('restore-file', str(path), '--apply', '--not-before', '2026-12-05T10:00:00Z', *args)

    def assert_nothing_written(self, before):
        self.assertEqual(self.files(), before)

    def test_a_copy_damaged_inside_is_refused(self):
        self.cycle('xz-ab')
        before = self.files()
        good = older.gi_db(Path(self.tmp.name) / 'gi.sqlite3')
        bad = broken_inside(good, self.tmp.name)
        with self.assertRaisesRegex(dbstore.Inconsistent, 'integrity_check'):
            dbstore.check_gi_db(bad)
        why, _ = self.restored_from(bad)
        self.assertIn('integrity_check', why)
        self.assert_nothing_written(before)
        self.assertEqual(dbstore.check_gi_db(good)['tables']['runs'], 1)

    def test_a_packed_copy_cut_short_is_refused_in_one_sentence(self):
        self.cycle('xz-ab')
        before = self.files()
        good = older.gi_db(Path(self.tmp.name) / 'gi.sqlite3')
        for name, packed in (('kopia.xz', dbstore.compress(good, 'xz')), ('kopia.gz', dbstore.compress(good, 'gzip'))):
            for label, raw in (('ucięta', packed[:-40]), ('nie ten format', b'to nie jest kopia'), ('pusta', b'')):
                with self.subTest(name, label=label):
                    why, _ = self.restored_from(raw, name=name)
                    self.assertIsInstance(why, str)
                    self.assertIn('nic nie zapisano', why)
                    self.assert_nothing_written(before)

    def test_an_unreadable_description_sends_to_the_right_command(self):
        self.cycle('xz-ab')
        whole = self.kv.get('gi/meta.json')
        for label, blob in (('urwana', whole[:-9]), ('lista', b'[]'), ('bez generacji', b'{"sha256": "x"}'), ('generacja 0', b'{"generation": 0}'),
                            ('generacja true', b'{"generation": true}'), ('generacja tekstem', b'{"generation": "3"}'),
                            ('za duża', b'{"generation": 1, "x": "' + b'a' * dbstore.META_READ_LIMIT + b'"}')):
            with self.subTest(label):
                with self.assertRaises(dbstore.Inconsistent):
                    dbstore.parse_meta(blob)
                self.kv.put('gi/meta.json', blob)
                before = self.files()
                why, _ = self.command('restore-prev', '--apply', '--allow-older')
                self.assertIn('restore-meta', why)
                self.assert_nothing_written(before)
        next(p for p in self.kvdir.iterdir() if p.read_bytes() == blob).unlink()
        before = self.files()
        for command in (['restore-prev', '--apply', '--allow-older'], ['check-all']):
            with self.subTest('brak mety', command=command):
                why, _ = self.command(*command)
                self.assertIn('brak gi/meta.json', why)
                self.assert_nothing_written(before)

    def test_a_legacy_store_without_its_data_says_what_is_missing(self):
        self.cycle('gzip-legacy')
        meta = self.kv.get('gi/meta.json')
        with self.assertRaisesRegex(dbstore.Inconsistent, r'gi/db\.sqlite3\.gz'):
            dbstore.load_consistent(lambda key: meta if key == 'gi/meta.json' else None, tries=1, wait=0)

    def test_a_description_that_keeps_changing_is_not_reported_as_checked(self):
        self.cycle('xz-ab')
        meta, asked = self.meta(), []

        def get(key):
            if key != 'gi/meta.json':
                return self.kv.get(key)
            asked.append(key)
            return json.dumps({**meta, 'at': f'2026-12-05T10:00:{len(asked):02d}Z'}).encode()
        with self.assertRaisesRegex(dbstore.Inconsistent, 'zmieniała się'):
            dbstore.check_all(get, tries=3)

    def test_an_unavailable_store_ends_in_one_sentence(self):
        with mock.patch.object(dbstore, 'main', side_effect=KVError('HTTP 503')):
            self.assertEqual(self.command('check')[0], 'magazyn KV: HTTP 503')


class Bookkeeping(older.Base):
    """Po przywróceniu meta mówi o danych, które naprawdę wróciły, a nie o wycofanych."""

    def two_generations(self):
        self.cycle('xz-ab')
        self.cycle('xz-ab')
        return self.meta()

    def test_nothing_of_the_replaced_generation_is_said_about_the_restored_one(self):
        meta = {**self.two_generations(), 'summary': {'db_bytes': 1}, 'size_state': 'ALARM', 'last_retention_date': '2026-12-05',
                'restored_from': 'file', 'restored_generation': 77}
        meta['prev_store'].pop('cursors', None)
        back = dbstore.restore_prev_meta(meta, NOW)
        for field in ('summary', 'size_state', 'last_retention_date', 'restored_from'):
            self.assertNotIn(field, back)
        self.assertEqual((back['restored_generation'], back['generation']), (meta['prev_store']['generation'], meta['generation'] + 1))
        self.assertEqual(back['restored_replaced_summary'], {'db_bytes': 1})
        good = older.gi_db(Path(self.tmp.name) / 'gi.sqlite3')
        new, _, _ = dbstore.restore_file_plan(good, meta, NOW)
        self.assertNotIn('restored_generation', new)
        self.assertNotIn('last_retention_date', new)
        self.assertEqual((new['restored_from'], new['summary']['db_bytes']), ('file', len(good)))

    def test_a_replaced_generation_nobody_could_read_is_not_offered_as_the_previous_one(self):
        meta = self.two_generations()
        self.assertEqual(dbstore.restore_prev_meta(meta, NOW)['prev_store']['generation'], meta['generation'])
        for label, change in (('bez sumy', {'sha256': None}), ('zła suma', {'sha256': 'x'}), ('bez rozmiaru', {'bytes': 0}),
                              ('rozmiar tekstem', {'bytes': '9'})):
            with self.subTest(label):
                self.assertNotIn('prev_store', dbstore.restore_prev_meta({**meta, **change}, NOW))
        legacy = {k: v for k, v in meta.items() if k != 'store'}
        self.assertIsNone(dbstore._current_as_prev(legacy))

    def test_a_previous_generation_with_a_wrong_description_is_not_used(self):
        meta = self.two_generations()
        prev = meta['prev_store']
        for label, change in (('suma części', {'stored_bytes': prev['stored_bytes'] + 1}), ('obcy klucz', {'parts': [{**prev['parts'][0], 'key': 'gi/db/A/7'}]}),
                              ('bez części', {'parts': []}), ('obcy slot', {'slot': 'C'})):
            with self.subTest(label), self.assertRaises(dbstore.Inconsistent):
                dbstore.pointed({**meta, 'prev_store': {**prev, **change}}, 'prev')

    def test_the_check_says_what_time_the_data_is_from(self):
        meta = self.two_generations()
        for stored, expected in (({'data_at': '2026-12-04T10:00:00Z'}, '2026-12-04T10:00:00Z'), ({}, meta['at'])):
            self.kv.put('gi/meta.json', json.dumps({**{k: v for k, v in meta.items() if k != 'data_at'}, **stored}).encode())
            with mock.patch('builtins.print') as out:
                dbstore.main(['check'])
            report = json.loads(out.call_args.args[0])
            self.assertEqual((report['data_at'], report['parts'], report['consistent']), (expected, len(meta['store']['parts']), True))


if __name__ == '__main__':
    main()
