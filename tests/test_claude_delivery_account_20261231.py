"""Rozliczenie dostaw: całość plików, ciągłość okien, luki źródeł i brak udawanego potwierdzenia odbioru. Dane zmyślone."""
from contextlib import redirect_stdout
from hashlib import sha256
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest

SPEC = importlib.util.spec_from_file_location('gi_delivery_account', Path(__file__).parents[1] / 'tools' / 'gi_delivery_account.py')
tool = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(tool)


def deliver(root, day, since, until, generation=1, gaps=(), events=('a',), ready=True, published=False):
    folder = root / day
    folder.mkdir()
    package = json.dumps({'edition_date': day, 'window': {'since': since, 'until': until}, 'cases': [], 'statistics': {'releases': [{}, {}], 'revisions_not_news': [], 'older_periods_backfilled': 0},
                          'events': [{'canonical_id': item, 'title': 'TAJNY TYTUŁ'} for item in events],
                          'source_gaps': [{'source_id': item, 'last_status': 'FAILED_RATE_LIMITED', 'last_success_at': since} for item in gaps],
                          'rights_catalog_status': {'status': 'PINNED'}}).encode()
    listed = [{'name': 'GI_PAKIET.json', 'bytes': len(package), 'sha256': sha256(package).hexdigest()}]
    manifest = json.dumps({'edition_date': day, 'gi_generation': generation, 'published': published, 'approval_required': True, 'files': listed}).encode()
    (folder / 'GI_PAKIET.json').write_bytes(package)
    (folder / 'MANIFEST.json').write_bytes(manifest)
    if ready:
        (folder / 'REDAKCJA_READY.json').write_text(json.dumps({'edition_date': day, 'generation': generation, 'publication': 'HOLD',
                                                                'manifest_sha256': sha256(manifest).hexdigest(), 'files': listed}))
    return folder


def at(day, hour='19:45'):
    return f'2026-12-{day:02}T{hour}:00Z'


def run(root, *args):
    target = root.parent / 'wynik.json'
    code = tool.main(['--dir', str(root), '--json', str(target), *args])
    return code, json.loads(target.read_text(encoding='utf-8')) if target.exists() else None


class DeliveryAccount(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name) / 'dostawy'
        self.root.mkdir()

    def test_ciag_bez_przerwy_i_bez_udawanego_odbioru(self):
        root = self.root
        deliver(root, '2026-12-10', at(9), at(10), 1, gaps=['zrodlo-a'], events=('a', 'b'))
        deliver(root, '2026-12-11', at(10), at(11), 2, gaps=['zrodlo-a', 'zrodlo-b'], events=('b', 'c'))
        deliver(root, '2026-12-12', at(11), at(12), 3, gaps=['zrodlo-b'])
        (root / 'NAJNOWSZY').mkdir()
        code, result = run(root)
        assert code == 0 and result['problems'] == []
        assert (result['editions'], result['complete'], result['ready_receipts'], result['recipient_confirmation']) == (3, 3, 3, 'NOT_RECORDED')
        assert [(o['source_id'], o['editions'], o['recovered_in']) for o in result['source_outages']] == [('zrodlo-a', 2, '2026-12-12'), ('zrodlo-b', 2, None)]
        assert (result['open_outages'], result['source_gap_entries']) == (['zrodlo-b'], 4)
        assert (result['unique_events'], result['event_entries'], result['other_folders']) == (3, 5, ['NAJNOWSZY'])
        assert [row['statistics'] for row in result['rows']] == [2, 2, 2]
        assert 'TAJNY' not in json.dumps(result, ensure_ascii=False)

    def test_ta_sama_luka_po_powrocie_to_nowa_przerwa(self):
        root = self.root
        for day, gaps in ((10, ['x']), (11, []), (12, ['x'])):
            deliver(root, f'2026-12-{day}', at(day - 1), at(day), day, gaps=gaps)
        assert [(o['first'], o['recovered_in']) for o in run(root)[1]['source_outages']] == [('2026-12-10', '2026-12-11'), ('2026-12-12', None)]

    def test_przerwa_w_czasie_jest_bledem_a_pominiety_dzien_moze_byc_pokryty(self):
        root = self.root
        deliver(root, '2026-12-10', at(9), at(10), 1)
        deliver(root, '2026-12-12', at(10), at(12), 2)
        code, result = run(root)
        assert code == 0 and result['days_without_folder'] == [{'date': '2026-12-11', 'covered_by': '2026-12-12'}]
        deliver(root, '2026-12-14', at(13, '09:00'), at(14), 3)
        code, result = run(root)
        assert code == 1 and [(b['before'], b['hours']) for b in result['time_breaks']] == [('2026-12-14', 13.25)]
        assert result['days_without_folder'][1] == {'date': '2026-12-13', 'covered_by': None}
        assert run(root, '--since', '2026-12-14')[0] == 0

    def test_zmieniony_plik_jest_wykryty(self):
        root = self.root
        for name, problem in (('GI_PAKIET.json', 'FILE_CHANGED GI_PAKIET.json'), ('MANIFEST.json', 'READY_MISMATCH')):
            with self.subTest(plik=name):
                other = root / name.partition('.')[0]
                other.mkdir()
                changed = deliver(other, '2026-12-10', at(9), at(10)) / name
                changed.write_bytes(changed.read_bytes() + b' ')
                code, result = run(other)
                assert code == 1 and result['problems'] == ['2026-12-10 ' + problem]

    def test_publikacja_cofnieta_generacja_i_nieczytelny_folder(self):
        root = self.root
        deliver(root, '2026-12-10', at(9), at(10), 5)
        deliver(root, '2026-12-11', at(10), at(11), 4, published=True)
        assert run(root)[1]['problems'] == ['2026-12-11 NOT_PRIVATE_PROPOSAL', 'GENERATION_NOT_RISING']
        (root / '2026-12-11' / 'GI_PAKIET.json').write_text('{')
        with redirect_stdout(io.StringIO()) as out:
            assert tool.main(['--dir', str(root)]) == 1
        assert 'nie da się odczytać' in out.getvalue()
        assert tool.main(['--dir', str(root), '--since', '2027-01-01']) == 2


if __name__ == '__main__':
    unittest.main()
