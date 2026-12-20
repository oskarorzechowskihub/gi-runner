"""Kopia gi_sources w kolektorze ma te same poprawki co aplikacja GI (23aec6d, 3cccbc1, 76cf031 i poprawki api.py).

Przed synchronizacją 18 XII 2026 produkcja nie miała:
- REREAD_SQL — wersja zapisana po zmianie parsera trafiała do pakietu jako „korekta u źródła”;
- validate_v2 — v2 dla portalu, Sergio i Workera powstawało bez sprawdzenia tego, co odbiorcy przyjmują;
- cytatu WHO z dniem dostępu i aktualnego adresu licencji World Bank (stary adres przekierowuje na ogólne warunki).
Każdy test pada na kodzie sprzed synchronizacji.
"""
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from gi_sources.adapters.who_hale import WhoHealthyLifeExpectancy
from gi_sources.adapters.worldbank import WorldBankCoreIndicators
from gi_sources.adapters.worldbank_sector_indicators import WorldBankRenewableEnergy
from gi_sources.newsroom import build_feed
from gi_sources.portal_contract_v2 import upgrade
from gi_sources.store import Record, SourceStore

NOW = datetime.fromisoformat('2026-12-17T19:54:00+00:00')
ACT = Record('eli:DU/2026/1706', 'legal_act', 'fixture-source', '1706',
             {'display_address': 'Dz.U. 2026 poz. 1706', 'entry_into_force': '2027-01-01'}, 'a' * 64,
             title='Rozporządzenie 1706', document_url='https://example.test/1706', published_at='2026-12-17')


def put(store, record, when, parser):
    return store.put_record(record, run_id='fixture-' + when, now=when, parser_version=parser, rights_ref='fixture')


class RereadTests(unittest.TestCase):
    def test_parser_change_alone_is_not_a_correction_in_the_package(self):
        with TemporaryDirectory() as temp, closing(SourceStore(Path(temp) / 'gi.sqlite', data_nature='TEST_FIXTURE')) as store:
            put(store, ACT, '2026-12-17T10:00:00Z', 'p/1')
            # GI czyta więcej (nowy parser), źródło nie zmieniło dokumentu
            put(store, replace(ACT, payload={**ACT.payload, 'read_more': True}), '2026-12-17T11:00:00Z', 'p/2')
            self.assertEqual([(c['kind'], c['reader_changed']) for c in store.changes()], [('REVISED', True), ('NEW', False)])
            feed = build_feed(store, {}, edition=date(2026, 12, 17), now=NOW)
            self.assertEqual([e['change_kind'] for e in feed['events']], ['NEW'])
            self.assertEqual(feed['excluded']['backfill_first_import'], 1)
            # późniejsza prawdziwa zmiana u źródła tym samym parserem dalej się liczy
            put(store, replace(ACT, payload={**ACT.payload, 'read_more': True, 'entry_into_force': '2027-02-01'},
                               response_sha256='b' * 64), '2026-12-17T12:00:00Z', 'p/2')
            feed = build_feed(store, {}, edition=date(2026, 12, 17), now=NOW)
            self.assertEqual(sorted(e['change_kind'] for e in feed['events']), ['NEW', 'REVISED'])


class PortalV2Tests(unittest.TestCase):
    INDEX = {'contract': 'gi-portal-current/1', 'generated_at': '2026-12-18T19:52:07Z', 'generation': 1740, 'sources': {},
             'overview': [{'case_id': 'gi-case:x', 'title': 'Tytuł', 'links': ['https://isap.sejm.gov.pl/x'],
                           'sources': ['Źródło: Sejm RP'],
                           # V51 GI-064: pełny element przeglądu (temat, kraje, fakty), jak czyta go portal
                           'topic': 'prawo-polska', 'geo': ['PL'], 'facts': ['Fakt.']}]}

    def test_valid_index_upgrades(self):
        v2 = upgrade(self.INDEX)
        self.assertEqual((v2['contract'], v2['valid_until']), ('gi-portal-current/2', '2026-12-18T21:52:07Z'))

    def test_link_consumers_refuse_is_refused_before_publication(self):
        for link in ('http://isap.sejm.gov.pl/x', 'javascript:alert(1)', 'https://user:pass@isap.sejm.gov.pl/x',
                     'https://isap.sejm.gov.pl/a b', 'https://isap.sejm.gov.pl/' + 'x' * 800):
            with self.subTest(link=link[:40]):
                index = {**self.INDEX, 'overview': [{**self.INDEX['overview'][0], 'links': [link]}]}
                with self.assertRaises(ValueError):
                    upgrade(index)

    def test_non_canonical_timestamp_is_refused(self):
        with self.assertRaises(ValueError):
            upgrade({**self.INDEX, 'generated_at': '2026-12-18T19:52:07+00:00'})


class RightsTextTests(unittest.TestCase):
    def test_who_citation_names_the_day_of_access_only_when_known(self):
        adapter = WhoHealthyLifeExpectancy()
        self.assertEqual(adapter.cite(), adapter.rights.attribution)
        self.assertNotIn('Accessed', adapter.cite())
        self.assertIn('(Accessed on 18 December 2026)', adapter.cite('2026-12-18T07:15:00Z'))

    def test_world_bank_terms_point_at_the_licence_page(self):
        for adapter in (WorldBankCoreIndicators(), WorldBankRenewableEnergy()):
            with self.subTest(adapter=type(adapter).__name__):
                self.assertEqual(adapter.rights.terms_url, 'https://datacatalog.worldbank.org/public-licenses#cc-by')
                self.assertEqual(adapter.cite(), adapter.rights.attribution)


if __name__ == '__main__':
    unittest.main()
