"""GI-I30: porównanie z poprzednim wydaniem bierze tylko dostawę zakończoną dokładnym pokwitowaniem redakcyjnym.

Przyczyna (audyt Codexa A–D, 21 XII 2026): `verify_existing_delivery` uznaje dostawę za zakończoną dopiero z manifestem,
kompletem plików i dokładnym REDAKCJA_READY.json (deliver zapisuje je na końcu). `fetch_previous` miał własną, słabszą
definicję (pliki + manifest), więc porównanie „z ostatnim dostarczonym pakietem” mogło użyć dostawy przerwanej przed
pokwitowaniem. Na Drive pokwitowanie jest przy każdej dostawie od 7 XII 2026 (pierwsze wydania chmurowe), więc granica
wsteczna kontraktu nie jest potrzebna w oknie 7 dni.

Oczekiwanie (zapisane przed poprawką; dane fikcyjne, bez sieci):
- N−1 (20 XII) z plikami i manifestem, bez pokwitowania; N−2 (19 XII) pełna → wybrane 19 XII;
- N−1 ze zmienionym pokwitowaniem (inna generacja albo inne bajty) → nie jest dowodem ukończenia, wybrane 19 XII;
- N−1 pełna → wybrane 20 XII (bez regresji);
- brak żadnej zakończonej dostawy w oknie → (None, None): porównanie niedostępne, dostawa nie staje;
- każda dostawa, którą fetch_previous przyjmuje, przechodzi verify_existing_delivery, a odrzucona z braku pokwitowania
  daje tam „Niekompletna dostawa” — jedna definicja;
- pakiet niezgodny z manifestem nadal zatrzymuje szukanie (jak dotąd).
"""
from datetime import date
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_claude_previous_package_20261219 as prev  # noqa: E402

delivery = prev.delivery
EDITION = date(2026, 12, 21)
FIRST = date(2026, 12, 7)
N1, N2 = date(2026, 12, 20), date(2026, 12, 19)
OLD = [prev.case('c-old', 'Sprawa starsza')]
NEW = [prev.case('c-new', 'Sprawa nowsza')]


def complete(day, cases):
    """Zakończona dostawa: pliki, manifest i dokładne pokwitowanie (prev.delivered dopisuje je jak deliver)."""
    parts = dict(prev.delivered(day, cases))
    assert delivery.EDITORIAL_READY in parts
    return parts


def without_ticket(day, cases):
    parts = complete(day, cases)
    del parts[delivery.EDITORIAL_READY]
    return parts


def changed_ticket(day, cases, change):
    parts = complete(day, cases)
    ticket = json.loads(parts[delivery.EDITORIAL_READY])
    change(ticket)
    parts[delivery.EDITORIAL_READY] = (json.dumps(ticket, ensure_ascii=False, sort_keys=True, indent=2) + '\n').encode()
    return parts


class PreviousNeedsTheTicket(unittest.TestCase):
    def fetch(self, days):
        self.drive = prev.DaysDrive({day.isoformat(): parts for day, parts in days.items()})
        return delivery.fetch_previous(self.drive, EDITION, FIRST)

    def test_a_delivery_without_the_ticket_is_not_the_previous_one(self) -> None:
        day, raw = self.fetch({N1: without_ticket(N1, NEW), N2: complete(N2, OLD)})
        self.assertEqual(day, N2)
        self.assertEqual(json.loads(raw)['cases'], OLD)

    def test_a_changed_ticket_is_no_proof_of_completion(self) -> None:
        for name, change in (('generacja', lambda t: t.update(generation=6)),
                             ('status', lambda t: t.update(status='DRAFT')),
                             ('suma manifestu', lambda t: t.update(manifest_sha256='0' * 64))):
            with self.subTest(name):
                day, _ = self.fetch({N1: changed_ticket(N1, NEW, change), N2: complete(N2, OLD)})
                self.assertEqual(day, N2)
        parts = complete(N1, NEW)
        parts[delivery.EDITORIAL_READY] += b' '
        day, _ = self.fetch({N1: parts, N2: complete(N2, OLD)})
        self.assertEqual(day, N2)

    def test_a_complete_previous_day_is_still_taken(self) -> None:
        day, raw = self.fetch({N1: complete(N1, NEW), N2: complete(N2, OLD)})
        self.assertEqual(day, N1)
        self.assertEqual(json.loads(raw)['cases'], NEW)

    def test_no_completed_delivery_means_no_comparison(self) -> None:
        self.assertEqual(self.fetch({N1: without_ticket(N1, NEW), N2: without_ticket(N2, OLD)}), (None, None))

    def test_one_definition_with_verify_existing_delivery(self) -> None:
        days = {N1: without_ticket(N1, NEW), N2: complete(N2, OLD)}
        day, _ = self.fetch(days)
        status = delivery.verify_existing_delivery(self.drive, day.isoformat(), day, 5)
        self.assertEqual(status['status'], 'VERIFIED_EXISTING_DELIVERY')
        with self.assertRaisesRegex(ValueError, 'Niekompletna dostawa'):
            delivery.verify_existing_delivery(self.drive, N1.isoformat(), N1, 5)

    def test_a_package_that_disagrees_with_its_manifest_still_stops_the_search(self) -> None:
        tampered = complete(N1, NEW)
        tampered['GI_PAKIET.json'] = json.dumps(prev.package(N1, OLD)).encode()
        with self.assertRaises(ValueError):
            self.fetch({N1: tampered, N2: complete(N2, OLD)})


if __name__ == '__main__':
    unittest.main()
