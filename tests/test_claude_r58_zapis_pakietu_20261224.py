"""V51 r58: pakiet dnia w magazynie, który zapis pokazuje z opóźnieniem.

Magazyn (Cloudflare KV) przez chwilę po zapisie oddaje poprzednią treść. `publish_brief` ma na nią poczekać, a nie tylko
zapytać kilka razy z rzędu: bez czekania każda próba trafia w to samo opóźnienie, a pakiet dnia przepada do następnego cyklu.
Dotychczasowy test podstawiał puste `sleep` i oddawał właściwą treść po drugim pytaniu, więc przechodził także bez czekania.

python -B -m unittest tests.test_claude_r58_zapis_pakietu_20261224 -v
"""
import unittest

from runner import cycle

PAKIET = {'json': b'{"a":1}', 'md': b'# a\n', 'since': 's', 'until': 'u'}


class Magazyn:
    """Nowa treść klucza jest widoczna dopiero `opoznienie` sekund po zapisie; czas płynie tylko w `sleep`."""

    def __init__(self, opoznienie):
        self.opoznienie, self.teraz, self.zapisy, self.przerwy = opoznienie, 0.0, {}, []

    def put(self, key, data):
        self.zapisy[key] = (self.teraz, data)

    def get(self, key):
        kiedy, data = self.zapisy[key]
        return data if self.teraz - kiedy >= self.opoznienie else b'poprzedni pakiet'

    def sleep(self, seconds):
        self.przerwy.append(seconds)
        self.teraz += seconds


class PakietDnia(unittest.TestCase):
    def opublikuj(self, opoznienie):
        magazyn = Magazyn(opoznienie)
        return magazyn, lambda: cycle.publish_brief(magazyn.put, magazyn.get, '2026-12-24', 7, PAKIET, sleep=magazyn.sleep)

    def test_czeka_na_spozniony_zapis(self):
        magazyn, zapisz = self.opublikuj(cycle.BRIEF_READBACK_WAIT * 1.5)
        self.assertEqual(zapisz()['generation'], 7)
        self.assertEqual(magazyn.przerwy, [cycle.BRIEF_READBACK_WAIT] * 2)      # drugi plik był już wtedy widoczny

    def test_widoczny_od_razu_nie_czeka(self):
        magazyn, zapisz = self.opublikuj(0)
        zapisz()
        self.assertEqual(magazyn.przerwy, [])

    def test_po_ostatniej_probie_odmawia_bez_dalszego_czekania(self):
        magazyn, zapisz = self.opublikuj(3600)
        with self.assertRaises(cycle.BriefNotPublished):
            zapisz()
        self.assertEqual(magazyn.przerwy, [cycle.BRIEF_READBACK_WAIT] * (cycle.BRIEF_READBACK_TRIES - 1))


if __name__ == '__main__':
    unittest.main()
