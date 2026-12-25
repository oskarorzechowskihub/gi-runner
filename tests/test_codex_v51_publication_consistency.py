"""One read snapshot for the public index and article references, even if a cycle commits in between."""
from contextlib import redirect_stdout
from datetime import datetime, timezone
from hashlib import sha256
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from gi_sources import portal_export as pe
from gi_sources.store import Record, SourceStore
from test_v51_projection_contract import GOOD, adapters, add, boot, clock, grant, profile
from test_v51_r18_czytelnik_eksportu_20261224 import A, NOW, tags


class PublicationConsistency(unittest.TestCase):
    def test_newer_timestamp_on_damaged_copy_cannot_displace_same_generation(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            pe.write_export(A(), out, snapshot=True)
            index = out / 'index.json'
            old = index.read_bytes()
            index.write_bytes(old.replace(b'10:00:00Z', b'10:03:00Z'))
            self.assertNotEqual(index.read_bytes(), old)
            loaded = pe.read_export(out, now=NOW, attempts=1)
            self.assertEqual((loaded['state'], loaded.get('mode'), tags(loaded)), ('OK', 'snapshot', {'A'}))
            (out / 'generations/1/index.json').unlink()
            self.assertEqual(pe.read_export(out, now=NOW, attempts=1)['state'], 'NIEPELNY')

    def test_v2_only_links_records_committed_before_the_v1_read(self):
        raw = add(boot(profile('alpha')), grant('alpha', 'public_display'))
        now = datetime(2026, 12, 21, 20, 42, tzinfo=timezone.utc)
        public = '2026-12-20/r1'
        link = dict(kind='REPORTED_IN', gi_id='alpha:1', edition_revision=public,
                    article_id='a03', evidence_url='https://example.invalid/report')
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'ledger').write_bytes(raw)
            (root / 'links.json').write_text(json.dumps([link]), encoding='utf-8')
            argv = ['--data-dir', tmp, '--out', str(root / 'v1'), '--v2-out', str(root / 'v2'),
                    '--date', '2026-12-21', '--rights-ledger', str(root / 'ledger'),
                    '--rights-ledger-sha256', sha256(raw).hexdigest(), '--relations', str(root / 'links.json'),
                    '--public-revision', public]
            original = pe.build_export

            def concurrent_commit(*args, **kwargs):
                result = original(*args, **kwargs)
                writer.put_record(Record('alpha:1', 'press_release', 'alpha', '1', {}, GOOD, title='Fixture',
                                         document_url=link['evidence_url']), run_id='fx', now='2026-12-21T20:42:00Z',
                                  parser_version='1', rights_ref='fixture')
                return result

            def export():
                self.assertEqual(pe.main(argv), 0)
                data = json.loads((root / 'v2' / 'current.json').read_bytes())
                return data['relations']['items']

            with SourceStore(root / 'gi_sources.sqlite3', data_nature='TEST_FIXTURE') as writer, \
                    patch.object(pe, 'datetime', clock(now)), redirect_stdout(io.StringIO()), \
                    patch('gi_sources.registry.build_adapters', return_value=adapters(alpha='ALLOW')):
                with patch.object(pe, 'build_export', concurrent_commit):
                    self.assertEqual(export(), [])
                self.assertEqual(export(), [link])
