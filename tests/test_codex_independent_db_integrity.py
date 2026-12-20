"""Independent release audit: synthetic local fixtures; no network or production data."""
import gzip
import json
import lzma
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from gi_sources.store import SCHEMA, SCHEMA_VERSION
from runner import dbstore


def meta(raw):
    return {'generation': 1, 'bytes': len(raw), 'sha256': dbstore.sha(raw)}


def db_bytes(schema=SCHEMA, after=''):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp)/'db.sqlite'
        con=sqlite3.connect(path)
        con.executescript(schema)
        con.execute(f'PRAGMA user_version={SCHEMA_VERSION}')
        con.execute('INSERT INTO meta VALUES (?,?)',('data_nature', dbstore.GI_NATURE))
        con.executescript(after)
        con.commit(); con.close()
        return path.read_bytes()


class StrictManifest(unittest.TestCase):
    def test_duplicate_generation(self):
        with self.assertRaises(dbstore.Inconsistent): dbstore.parse_meta(b'{"generation":1,"generation":2}')
    def test_duplicate_nested_hash(self):
        with self.assertRaises(dbstore.Inconsistent): dbstore.parse_meta(b'{"generation":1,"store":{"sha256":"a","sha256":"b"}}')
    def test_non_json_numbers(self):
        for value in (b'NaN',b'Infinity',b'-Infinity'):
            with self.subTest(value=value), self.assertRaises(dbstore.Inconsistent): dbstore.parse_meta(b'{"generation":1,"summary":'+value+b'}')
    def test_meta_resource_limit(self):
        with self.assertRaises(dbstore.Inconsistent): dbstore.parse_meta(b'{"generation":1,"pad":"'+b'x'*(1024*1024)+b'"}')
    def test_xz_over_budget_declared_count(self):
        parts=[{'key':dbstore.part_key('A',i),'bytes':1,'sha256':'a'*64} for i in range(65)]
        with self.assertRaises(dbstore.Inconsistent): dbstore.check_store({'format':dbstore.FORMAT,'encoding':'xz','slot':'A','parts':parts,'stored_bytes':len(parts)})
    def test_xz_over_budget_declared_part_size(self):
        n=25*1024*1024+1
        parts=[{'key':dbstore.part_key('A',0),'bytes':n,'sha256':'a'*64}]
        with self.assertRaises(dbstore.Inconsistent): dbstore.check_store({'format':dbstore.FORMAT,'encoding':'xz','slot':'A','parts':parts,'stored_bytes':n})
    def test_xz_over_budget_declared_total(self):
        n=20*1024*1024
        parts=[{'key':dbstore.part_key('A',i),'bytes':n,'sha256':'a'*64} for i in range(4)]
        with self.assertRaises(dbstore.Inconsistent): dbstore.check_store({'format':dbstore.FORMAT,'encoding':'xz','slot':'A','parts':parts,'stored_bytes':4*n})
    def test_excessive_declared_raw_rejected_before_fetch(self):
        get=mock.Mock(return_value=b'invalid')
        with self.assertRaises(dbstore.Inconsistent): dbstore.read_db(get,{'generation':1,'bytes':512*1024*1024+1,'sha256':'a'*64})
        get.assert_not_called()
    def test_gzip_enforces_declaration_without_full_decompress(self):
        raw=b'a'*4096; zipped=gzip.compress(raw)
        with mock.patch.object(dbstore.gzip,'decompress',side_effect=AssertionError('unbounded decompress')):
            with self.assertRaises(dbstore.Inconsistent): dbstore.read_db(lambda k:zipped,{**meta(raw),'bytes':1})
            self.assertEqual(dbstore.read_db(lambda k:zipped,meta(raw)),raw)
    def test_xz_enforces_declaration_without_full_decompress(self):
        raw=b'a'*4096; md=meta(raw); store,parts=dbstore.stage_xz(raw,md); md['store']=store
        get=dict(parts).get
        with mock.patch.object(dbstore.lzma,'decompress',side_effect=AssertionError('unbounded decompress')):
            with self.assertRaises(dbstore.Inconsistent): dbstore.read_db(get,{**md,'bytes':1})
            self.assertEqual(dbstore.read_db(get,md),raw)
    def test_xz_trailing_garbage_not_a_valid_complete_stream(self):
        raw=b'a'*4096; blob=lzma.compress(raw)+b'NOT_AN_XZ_STREAM'; md=meta(raw)
        md['store']={'format':dbstore.FORMAT,'encoding':'xz','slot':'A','parts':[{'key':dbstore.part_key('A',0),'bytes':len(blob),'sha256':dbstore.sha(blob)}],'stored_bytes':len(blob)}
        with self.assertRaises(dbstore.Inconsistent): dbstore.read_db(lambda k:blob,md)
    def test_valid_gzip_members_and_xz(self):
        raw=b'firstsecond'; md=meta(raw)
        self.assertEqual(dbstore.read_db(lambda k:gzip.compress(b'first')+gzip.compress(b'second'),md),raw)
        st,parts=dbstore.stage_xz(raw,md,preset=9); self.assertEqual(dbstore.read_db(dict(parts).get,{**md,'store':st}),raw)


class RestoreSchema(unittest.TestCase):
    def test_same_name_inert_trigger(self):
        bad=SCHEMA.replace("SELECT RAISE(ABORT,'APPEND_ONLY'); END;", "SELECT 1; END;",1)
        with self.assertRaises(dbstore.Inconsistent): dbstore.check_gi_db(db_bytes(bad))
    def test_same_named_wrong_index(self):
        bad=SCHEMA.replace('fetch_receipts(source_id, requested_at)','fetch_receipts(requested_at, source_id)')
        with self.assertRaises(dbstore.Inconsistent): dbstore.check_gi_db(db_bytes(bad))
    def test_missing_fk_with_same_columns(self):
        bad=SCHEMA.replace('REFERENCES series(series_id)','')
        with self.assertRaises(dbstore.Inconsistent): dbstore.check_gi_db(db_bytes(bad))
    def test_missing_check_with_same_columns(self):
        bad=SCHEMA.replace('CHECK(is_current IN (0,1))','')
        with self.assertRaises(dbstore.Inconsistent): dbstore.check_gi_db(db_bytes(bad))
    def test_strict_removed(self):
        bad=SCHEMA.replace('value TEXT NOT NULL) STRICT;','value TEXT NOT NULL);',1)
        with self.assertRaises(dbstore.Inconsistent): dbstore.check_gi_db(db_bytes(bad))
    def test_hidden_extra_trigger_on_known_table(self):
        with self.assertRaises(dbstore.Inconsistent): dbstore.check_gi_db(db_bytes(after='CREATE TRIGGER unexpected AFTER INSERT ON runs BEGIN DELETE FROM checkpoints; END;'))
    def test_unused_extra_table_preserved_and_valid(self):
        report=dbstore.check_gi_db(db_bytes(after='CREATE TABLE extra(value TEXT) STRICT;'))
        self.assertEqual(report['extra_tables'],['extra'])
        report=dbstore.check_gi_db(db_bytes(SCHEMA.replace('CREATE TABLE meta','CREATE TABLE   meta')))
        self.assertEqual(report['user_version'],SCHEMA_VERSION)
