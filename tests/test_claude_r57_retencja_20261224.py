"""Retencja usuwa wiersze dopiero po archiwum, które na pewno je zawiera, a przywracanie przyjmuje tylko wiersze, które naprawdę
wróciły. Te sprawdzenia działały, ale żaden test ich nie pilnował. Bez sieci i produkcji, dane syntetyczne."""
import json
import lzma
from pathlib import Path
import sqlite3
import sys
from unittest import main, mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'tests')]
from runner import retention  # noqa: E402
import test_claude_retention_20261219 as older  # noqa: E402


def packed(*lines):
    return lzma.compress(('\n'.join(json.dumps(line) for line in lines) + '\n').encode(), format=lzma.FORMAT_XZ)


class Base(older.Fixture):
    def sql(self, text):
        con = sqlite3.connect(self.db)
        con.executescript(text)
        con.close()

    def archive(self):
        return retention.apply(self.db, older.NOW, put=self.kv.put, get=self.kv.get, generation=7, sleep=lambda _s: None)


class NothingIsDeletedWithoutItsCopy(Base):
    def refused(self, reason):
        before = self.snapshot()
        with self.assertRaisesRegex(retention.ArchiveNotVerified, reason):
            self.archive()
        self.assertEqual(self.snapshot(), before)

    def test_an_archive_missing_a_row_is_not_enough(self):
        build = retention.build_archive

        def short(con, cutoff, header):
            head, *rows = lzma.decompress(build(con, cutoff, header)).decode().splitlines()
            return lzma.compress(('\n'.join([head, *rows[:-1]]) + '\n').encode(), format=lzma.FORMAT_XZ)
        with mock.patch.object(retention, 'build_archive', short):
            self.refused('nieczytelne')

    def test_an_archive_of_an_unknown_kind_is_not_enough(self):
        for label, blob in (('bez nagłówka', packed([1])), ('inny rodzaj', packed({'schema': 'inny/1', 'rows': {}})), ('to nie xz', b'tekst'),
                            ('ucięte', packed({'schema': retention.ARCHIVE_SCHEMA, 'rows': {}})[:-8])):
            with self.subTest(label), mock.patch.object(retention, 'build_archive', return_value=blob):
                self.refused('nieczytelne')

    def test_a_different_number_of_deleted_rows_undoes_the_whole_step(self):
        self.sql("CREATE TRIGGER zostaje BEFORE DELETE ON event_log WHEN OLD.event_id = 'e60' BEGIN SELECT RAISE(IGNORE); END;")
        self.refused('event_log: usunięto 1, w archiwum 2')

    def test_a_compacted_database_with_other_contents_is_not_used(self):
        real, calls = retention.counts, []

        def lost_a_table(con):
            calls.append(1)
            return real(con) if len(calls) == 1 else {**real(con), 'runs': 0}
        with mock.patch.object(retention, 'counts', lost_a_table), self.assertRaisesRegex(ValueError, 'kompakcja'):
            retention.compact(self.db)


class OnlyRowsThatReallyCameBackCount(Base):
    def setUp(self):
        super().setUp()
        self.full = self.snapshot()
        self.blob = self.kv.get(self.archive()['archive'])
        self.left = self.snapshot()
        self.head, *self.rows = [json.loads(line) for line in lzma.decompress(self.blob).decode().splitlines()]

    def refused(self, blob, reason=''):
        with self.assertRaisesRegex(retention.RestoreFailed, reason):
            retention.restore(self.db, blob)
        self.assertEqual(self.snapshot(), self.left)

    def test_the_whole_archive_comes_back(self):
        self.assertEqual(retention.restore(self.db, self.blob)['status'], 'RESTORED')
        self.assertEqual(self.snapshot(), self.full)

    def test_a_row_changed_on_the_way_in_undoes_the_restore(self):
        self.sql("CREATE TRIGGER zmienia AFTER INSERT ON runs BEGIN UPDATE runs SET app_version = 'inna' WHERE run_id = NEW.run_id; END;")
        self.refused(self.blob, 'odczyt zwrotny')
        self.sql('DROP TRIGGER zmienia; CREATE TRIGGER gubi AFTER INSERT ON runs BEGIN DELETE FROM runs WHERE run_id = NEW.run_id; END;')
        self.refused(self.blob, 'odczyt zwrotny')

    def test_a_row_the_database_refuses_says_which_one(self):
        self.sql("CREATE TRIGGER odmawia BEFORE INSERT ON event_log BEGIN SELECT RAISE(ABORT, 'nie'); END;")
        self.refused(self.blob, 'event_log e')

    def test_keys_that_are_not_keys_are_refused(self):
        events = [row for row in self.rows if row['table'] == 'event_log']
        for value in ('', None, 1.5, True, ['e36']):
            changed = {'table': 'event_log', 'row': {**events[0]['row'], 'event_id': value}}
            with self.subTest(value=value):
                self.refused(packed({**self.head, 'rows': {**dict.fromkeys(self.head['rows'], 0), 'event_log': 1}}, changed), 'nieprawidłowy klucz')

    def test_a_damaged_archive_is_refused_before_the_database_is_opened(self):
        for label, blob in (('ucięte', self.blob[:-20]), ('dwa strumienie', self.blob * 2), ('to nie archiwum', b'x'), ('puste', b'')):
            with self.subTest(label), mock.patch.object(retention.sqlite3, 'connect', side_effect=AssertionError('baza otwarta')), \
                    self.assertRaisesRegex(retention.RestoreFailed, 'nieprawidłowe archiwum'):
                retention.restore(self.db, blob)
        self.assertEqual(self.snapshot(), self.left)


if __name__ == '__main__':
    main()
