"""V51 R57: klient magazynu (runner.kv) po terminie i przy zbyt dużej wartości.

Próba psucia kodu 24 XII 2026: usunięcie tych odmów przechodziło przez cały zestaw testów. Każda z nich pilnuje, żeby zapis,
o którym nic nie wiadomo, nie uchodził za wykonany. Zegar i sieć podstawione.
python -m unittest tests.test_claude_r57_magazyn_kv_20261224 -v"""
import socket, unittest

from runner.kv import KV, KVError, KVTimeout

LIMIT = 25 * 1024 * 1024


class Magazyn:
    """Kolejne próby: wyjątek albo kod odpowiedzi; każda trwa `trwa` sekund podstawionego zegara."""

    def __init__(self, *proby, trwa=0, termin=100):
        self.proby, self.trwa, self.teraz, self.zadania, self.przerwy = list(proby), trwa, 0.0, [], []
        self.kv = KV('https://magazyn.test', 'fixture', deadline=termin, monotonic=lambda: self.teraz, sleep=self.czekaj,
                     opener=self.otworz)

    def czekaj(self, sekundy):
        self.przerwy.append(sekundy)
        self.teraz += sekundy

    def otworz(self, zadanie, timeout):
        self.zadania.append((zadanie.get_method(), timeout))
        self.teraz += self.trwa
        proba = self.proby.pop(0)
        if isinstance(proba, Exception):
            raise proba
        return proba


class Odpowiedz:
    def __init__(self, status):
        self.status, self.headers = status, {}

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


class PoTerminie(unittest.TestCase):
    def test_bez_zadania_gdy_termin_minal(self):
        magazyn = Magazyn(termin=0)
        with self.assertRaisesRegex(KVTimeout, 'przed próbą 1'):
            magazyn.kv.put('gi/meta.json', b'{}')
        self.assertEqual(magazyn.zadania, [])

    def test_przekroczony_czas_i_zerwane_polaczenie(self):
        for blad in (TimeoutError('powoli'), socket.timeout('powoli'), ConnectionResetError('zerwane')):
            with self.subTest(blad=type(blad).__name__):
                magazyn = Magazyn(blad, Odpowiedz(204), trwa=101)
                with self.assertRaises(KVTimeout):
                    magazyn.kv.put('gi/meta.json', b'{}')
                self.assertEqual((len(magazyn.zadania), magazyn.przerwy), (1, []))

    def test_spozniona_odpowiedz_to_nie_potwierdzenie(self):
        magazyn = Magazyn(Odpowiedz(204), trwa=101)
        with self.assertRaises(KVTimeout):
            magazyn.kv.put('gi/meta.json', b'{}')

    def test_powtarza_w_terminie(self):
        """Bez końca terminu te same błędy są chwilowe: następna próba potwierdza zapis."""
        for blad in (TimeoutError('powoli'), ConnectionResetError('zerwane')):
            with self.subTest(blad=type(blad).__name__):
                magazyn = Magazyn(blad, Odpowiedz(204), trwa=1)
                magazyn.kv.put('gi/meta.json', b'{}')
                self.assertEqual((len(magazyn.zadania), magazyn.przerwy), (2, [5.0]))


class ZbytDuzaWartosc(unittest.TestCase):
    def test_odmowa_przed_wyslaniem(self):
        magazyn = Magazyn(Odpowiedz(204))
        with self.assertRaisesRegex(KVError, '25 MiB'):
            magazyn.kv.put('gi/db/A/0.xz', bytes(LIMIT + 1))
        self.assertEqual(magazyn.zadania, [])
        magazyn.kv.put('gi/db/A/0.xz', bytes(LIMIT))
        self.assertEqual(len(magazyn.zadania), 1)


if __name__ == '__main__':
    unittest.main()
