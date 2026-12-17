"""Proweniencja poprzedniej generacji (gzip-legacy). Przypadek gen1739 (17 XII 2026): w meta brak opisu `prev`, więc kopii
gi/db.prev.sqlite3.gz nie dało się dokładnie przypisać do gen1738 (OPEN_HOLD). Dodatkowo cykl zapisywał jako prev wynik
DRUGIEGO, niesprawdzonego odczytu gi/db.sqlite3.gz — przy spójności ostatecznej KV mógł to być starszy obiekt.
python -m unittest tests.test_claude_prev_provenance -v"""
import gzip, hashlib, sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_dbstore import Base  # noqa: E402
from runner.kv import KV  # noqa: E402


def sha(b):
    return hashlib.sha256(b).hexdigest()


class PrevProvenance(Base):
    def test_meta_describes_exact_previous_generation(self):
        self.assertEqual(self.cycle(), 0)
        first = self.meta()
        self.assertEqual(self.cycle(), 0)
        m = self.meta()
        prev = self.kv.get('gi/db.prev.sqlite3.gz')
        self.assertIn('prev', m, 'meta musi opisywać poprzednią generację')
        self.assertEqual((m['prev']['generation'], m['prev']['sha256'], m['prev']['bytes']),
                         (first['generation'], first['sha256'], first['bytes']))
        self.assertEqual((m['prev']['gzip_sha256'], m['prev']['gzip_bytes']), (sha(prev), len(prev)))
        self.assertEqual(sha(gzip.decompress(prev)), m['prev']['sha256'])

    def test_stale_second_read_never_becomes_prev(self):
        for _ in range(2):
            self.assertEqual(self.cycle(), 0)
        stale = self.kv.get('gi/db.prev.sqlite3.gz')        # generacja 1
        current = self.meta()                                # generacja 2
        real_get, reads = KV.get, {'n': 0}

        def get(kv, key):
            if key == 'gi/db.sqlite3.gz':
                reads['n'] += 1
                if reads['n'] == 2:                          # odczyt poza load_consistent: KV zwraca starszy obiekt
                    return stale
            return real_get(kv, key)
        with mock.patch.object(KV, 'get', get):
            self.assertEqual(self.cycle(), 0)
        prev = self.kv.get('gi/db.prev.sqlite3.gz')
        self.assertEqual(sha(gzip.decompress(prev)), current['sha256'], 'prev = dokładnie generacja 2, nie starszy obiekt')

    def test_xz_ab_uses_prev_store_not_prev(self):
        self.assertEqual(self.cycle(), 0)
        self.assertEqual(self.cycle(), 0)
        self.assertIn('prev', self.meta())
        self.assertEqual(self.cycle('xz-ab'), 0)
        self.assertEqual(self.cycle('xz-ab'), 0)
        m = self.meta()
        self.assertNotIn('prev', m)
        self.assertEqual(m['prev_store']['generation'], m['generation'] - 1)
