"""Zdanie szkicu w pakiecie redakcyjnym kończy się jedną kropką.

Pakiet z 18 XII 2026 (generacja 1837): ponad 40 zdarzeń miało w zdaniu szkicu podwójną kropkę, np. „Druk sejmowy: Uchwała Senatu
w sprawie ustawy budżetowej na rok 2027..” albo „…w dniu 14 grudnia 2026 r..”. Tytuły ze źródła (druki Sejmu, Federal Register,
interpelacje) często same kończą się kropką, a zdanie zawsze dopisywało własną.
"""
import unittest

from gi_sources.newsroom import _sentence


class SentencePeriodTests(unittest.TestCase):
    def test_title_ending_with_period_gets_no_second_period(self):
        for title in ('Uchwała Senatu w sprawie ustawy budżetowej na rok 2027.',
                      'Interpelacja w sprawie spotkania w dniu 14 grudnia 2026 r.',
                      'Generic Clearance for NASA Citizen Science and Crowdsourcing Projects; Correction.'):
            for record_type in ('sejm_print', 'sejm_interpellation', 'us_federal_register'):
                sentence = _sentence({'record_type': record_type, 'title': title, 'payload': {}})
                self.assertTrue(sentence.endswith(title), sentence)
                self.assertFalse(sentence.endswith('..'), sentence)

    def test_title_without_final_punctuation_still_ends_the_sentence(self):
        self.assertEqual(_sentence({'record_type': 'sejm_print', 'title': 'Projekt ustawy o zmianie ustawy', 'payload': {}}),
                         'Druk sejmowy: Projekt ustawy o zmianie ustawy.')
        for title in ('Czy rząd zmieni przepisy?', 'Alarm!', 'Tytuł skrócony…'):
            self.assertTrue(_sentence({'record_type': 'sejm_print', 'title': title, 'payload': {}}).endswith(title))

    def test_noaa_and_world_bank_sentences(self):
        noaa = _sentence({'record_type': 'noaa_geomagnetic_bulletin', 'title': 'Geomagnetic K-index of 5 reached.',
                          'occurred_at': '2026-12-18T10:00:00Z', 'payload': {'code': 'WARK05', 'serial': '123'}})
        self.assertEqual(noaa, 'Geomagnetic K-index of 5 reached. NOAA SWPC, biuletyn WARK05 nr 123, 2026-12-18 10:00 UTC.')
        bank = _sentence({'record_type': 'worldbank_project_approval', 'title': 'Energy Access Project.',
                          'occurred_at': '2026-12-17', 'payload': {'project_id': 'P123456'}})
        self.assertFalse(bank.endswith('..'), bank)


if __name__ == '__main__':
    unittest.main()
