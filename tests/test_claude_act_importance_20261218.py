"""Sprostowanie błędu i tekst jednolity nie wypierają ustaw z Ekspresu.

Pakiet z 18 XII 2026: każdy akt prawny miał tę samą ważność +3, remis rozstrzygał numer pozycji, więc w Ekspresie były
dwa „Obwieszczenie … o sprostowaniu błędu” i jedno „… w sprawie ogłoszenia jednolitego tekstu”, a trzy ustawy i postanowienia
Prezydenta o użyciu Sił Zbrojnych zostały poza nim. Obwieszczenia, które poprawiają albo ponownie ogłaszają istniejące prawo,
dostają -2 (Koneser, nie Ekspres); ustawa +1. Każdy punkt ma swój powód dla redakcji. Testy padają na kodzie sprzed poprawki.
"""
from contextlib import closing
from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from gi_sources.newsroom import build_feed
from gi_sources.store import Record, SourceStore

NOW = datetime.fromisoformat('2026-12-18T19:50:00+00:00')
ACTS = {
    'eli:DU/2026/1714': ('Rozporządzenie', 'Rozporządzenie Ministra Zdrowia z dnia 10 grudnia 2026 r. zmieniające rozporządzenie w sprawie wykazu'),
    'eli:DU/2026/1715': ('Obwieszczenie', 'Obwieszczenie Ministra Spraw Zagranicznych z dnia 7 grudnia 2026 r. o sprostowaniu błędu'),
    'eli:DU/2026/1717': ('Obwieszczenie', 'Obwieszczenie Ministra Kultury i Dziedzictwa Narodowego z dnia 1 grudnia 2026 r. w sprawie '
                                          'ogłoszenia jednolitego tekstu rozporządzenia Ministra Kultury'),
    'eli:DU/2026/1730': ('Ustawa', 'Ustawa z dnia 6 listopada 2026 r. zmieniająca ustawę o zmianie ustawy - Prawo oświatowe'),
}


def feed_with_acts():
    with TemporaryDirectory() as temp, closing(SourceStore(Path(temp) / 'gi.sqlite', data_nature='TEST_FIXTURE')) as store:
        for cid, (kind, title) in ACTS.items():
            number = cid.rsplit('/', 1)[1]
            store.put_record(Record(cid, 'legal_act', 'fixture-source', cid, {'type': kind, 'display_address': 'Dz.U. 2026 poz. ' + number},
                                    'c' * 64, title=title, published_at='2026-12-18', occurred_at='2026-12-18',
                                    document_url='https://example.test/' + number),
                             run_id='r', now='2026-12-18T10:00:00Z', parser_version='t', rights_ref='fixture')
        return build_feed(store, {}, edition=date(2026, 12, 18), now=NOW)


class ActImportance(unittest.TestCase):
    def test_scores_and_their_reasons(self):
        events = {e['canonical_id']: (e['importance'], e['importance_reasons']) for e in feed_with_acts()['events']}
        self.assertEqual(events['eli:DU/2026/1730'], (4, ['+3 rodzaj: Akt prawny opublikowany', '+1 ustawa']))
        self.assertEqual(events['eli:DU/2026/1714'], (3, ['+3 rodzaj: Akt prawny opublikowany']))
        notice = ['+3 rodzaj: Akt prawny opublikowany', '-2 nie zmienia treści prawa (sprostowanie błędu albo tekst jednolity)']
        self.assertEqual(events['eli:DU/2026/1715'], (1, notice))
        self.assertEqual(events['eli:DU/2026/1717'], (1, notice))

    def test_notices_rank_after_statutes_and_regulations(self):
        cases = feed_with_acts()['cases']
        self.assertEqual([c['case_id'] for c in cases],
                         ['gi-case:eli:DU/2026/1730', 'gi-case:eli:DU/2026/1714', 'gi-case:eli:DU/2026/1715', 'gi-case:eli:DU/2026/1717'])


if __name__ == '__main__':
    unittest.main()
