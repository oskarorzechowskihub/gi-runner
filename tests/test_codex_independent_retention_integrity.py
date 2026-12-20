"""Local restore/regression tests. A malformed archive may never fabricate history."""
import json
import lzma
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from runner import retention
from gi_sources.store import SCHEMA

ROW={'event_id':'existing','occurred_at':'2026-10-01T00:00:00Z','log_class':'operational','component':'GI','action':'fetch','status':'OK','correlation_id':'c','subject':'original','duration_ms':42,'error_code':None,'app_version':'1','detail_json':'{}'}


def make_archive(rows, header=None, suffix=b''):
    header=header or {'schema':retention.ARCHIVE_SCHEMA,'rows':{'runs':0,'fetch_receipts':0,'event_log':len(rows)}}
    text='\n'.join([json.dumps(header),*(json.dumps({'table':'event_log','row':r}) for r in rows)])+'\n'
    return lzma.compress(text.encode())+suffix


class ArchiveIntegrity(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name)/'gi.sqlite3'
        con=sqlite3.connect(self.path);con.executescript(SCHEMA)
        con.execute('INSERT INTO event_log VALUES ('+','.join('?'*len(ROW))+')',tuple(ROW.values()));con.commit();con.close()
    def snapshot(self):
        con=sqlite3.connect(self.path);out=con.execute('SELECT * FROM event_log ORDER BY event_id').fetchall();con.close();return out
    def test_partial_existing_row_never_identical(self):
        before=self.snapshot();row=dict(ROW);row.pop('subject')
        with self.assertRaises(retention.RestoreFailed): retention.restore(self.path,make_archive([row]))
        self.assertEqual(self.snapshot(),before)
    def test_partial_new_row_never_fabricates_null(self):
        before=self.snapshot();row={**ROW,'event_id':'new'};row.pop('duration_ms')
        with self.assertRaises(retention.RestoreFailed): retention.restore(self.path,make_archive([row]))
        self.assertEqual(self.snapshot(),before)
    def test_duplicate_ids_in_same_archive_rejected(self):
        before=self.snapshot();row={**ROW,'event_id':'new'}
        with self.assertRaises(retention.RestoreFailed): retention.restore(self.path,make_archive([row,row]))
        self.assertEqual(self.snapshot(),before)
    def test_boolean_counts_not_integers(self):
        head={'schema':retention.ARCHIVE_SCHEMA,'rows':{'runs':False,'fetch_receipts':0,'event_log':True}}
        with self.assertRaises(ValueError): retention.read_archive(make_archive([ROW],head))
    def test_duplicate_inner_json_keys_refused(self):
        good=lzma.decompress(make_archive([ROW])).replace(b'"subject": "original"',b'"subject": "first", "subject": "original"')
        with self.assertRaises(ValueError): retention.read_archive(lzma.compress(good))
    def test_nonfinite_number_refused(self):
        invalid={**ROW,'duration_ms':float('nan')}
        with self.assertRaises(ValueError): retention.read_archive(make_archive([invalid]))
    def test_trailing_data_refused(self):
        with self.assertRaises(ValueError): retention.read_archive(make_archive([ROW],suffix=b'NOT_XZ'))
    def test_archive_uses_bounded_expansion(self):
        valid=make_archive([ROW])
        with mock.patch.object(retention.lzma,'decompress',side_effect=AssertionError('unbounded expansion')):
            self.assertEqual(retention.read_archive(valid)[1][0]['row'], ROW)
    def test_missing_target_never_created(self):
        missing=self.path.with_name('absent.sqlite3')
        with self.assertRaises(retention.RestoreFailed): retention.restore(missing,make_archive([ROW]))
        self.assertFalse(missing.exists())
    def test_valid_archive_and_replay(self):
        row={**ROW,'event_id':'new'}
        self.assertEqual(retention.restore(self.path,make_archive([row]))['inserted'],1)
        self.assertEqual(retention.restore(self.path,make_archive([row]))['identical'],1)
