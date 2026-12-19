"""Pakiet redakcyjny GI: kraje po polsku w zdaniach aneksu danych (decyzja właściciela 19 XII 2026).

W pakiecie z 18 XII 2026 aneks mieszał trzy zapisy kraju: kod ISO z Eurostatu („Inflacja HICP r/r — CZ”), angielską
nazwę gospodarki z Banku Światowego („Nakłady na badania i rozwój — Trinidad and Tobago”) i kod w nawiasie z GLEIF
(„Aktywne podmioty z ważnym LEI (BD)”). Zamieniany jest tylko człon, który z budowy nazwy oznacza kraj serii;
pole `name` w JSON zostaje surowe, a agregaty (UE-27, strefa euro „EA”) i kody bez polskiej nazwy zostają jak u źródła.
"""
from contextlib import closing
from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from gi_sources import country_names
from gi_sources.newsroom import _display_name, build_feed
from gi_sources.store import Observation, Series, SourceStore

NOW = datetime.fromisoformat('2026-12-17T19:54:00+00:00')

# Nazwy, kody i źródła dokładnie jak w pakiecie GI z 18 XII 2026 (oryginał dostawy).
REAL_18XII = [
    ({'name': 'Inflacja HICP r/r — CZ', 'geo': 'CZ', 'source_id': 'eurostat-eu-core'}, 'Inflacja HICP r/r — Czechy'),
    ({'name': 'Inflacja HICP r/r — UE-27', 'geo': 'EU', 'source_id': 'eurostat-eu-core'}, 'Inflacja HICP r/r — UE-27'),
    ({'name': 'Stopa bezrobocia — NL', 'geo': 'NL', 'source_id': 'eurostat-eu-core'}, 'Stopa bezrobocia — Holandia'),
    ({'name': 'Nakłady na badania i rozwój — Trinidad and Tobago', 'geo': 'TT', 'source_id': 'worldbank-science-rd'},
     'Nakłady na badania i rozwój — Trynidad i Tobago'),
    ({'name': 'Nakłady na badania i rozwój — Andorra', 'geo': 'AD', 'source_id': 'worldbank-science-rd'},
     'Nakłady na badania i rozwój — Andora'),
    ({'name': 'Badacze w działalności B+R — Philippines', 'geo': 'PH', 'source_id': 'worldbank-science-rd'},
     'Badacze w działalności B+R — Filipiny'),
    ({'name': 'PKB — United Arab Emirates', 'geo': 'AE', 'source_id': 'worldbank-wdi-core'}, 'PKB — Zjednoczone Emiraty Arabskie'),
    ({'name': 'EBC: stopa depozytu na koniec dnia', 'geo': 'EA', 'source_id': 'ecb-key-interest-rates'},
     'EBC: stopa depozytu na koniec dnia'),
    ({'name': 'Dług publiczny USA ogółem', 'geo': 'US', 'source_id': 'us-treasury-debt-to-penny'}, 'Dług publiczny USA ogółem'),
]


class DisplayName(unittest.TestCase):
    def test_real_names_from_18_december_package(self):
        for item, expected in REAL_18XII:
            with self.subTest(item['name']):
                self.assertEqual(_display_name(item), expected)

    def test_same_named_series_get_polish_country_in_brackets(self):
        item = {'name': 'Aktywne podmioty z ważnym LEI', 'geo': 'BD', 'source_id': 'gleif-issued-lei-counts'}
        self.assertEqual(_display_name(item, with_geo=True), 'Aktywne podmioty z ważnym LEI (Bangladesz)')
        self.assertEqual(_display_name(item), 'Aktywne podmioty z ważnym LEI')

    def test_code_without_polish_name_keeps_the_source_label(self):
        # Bank Światowy: Wyspy Normandzkie mają kod JG (spoza ISO) — zostaje nazwa źródła, nie kod ani zgadywanie.
        item = {'name': 'PKB — Channel Islands', 'geo': 'JG', 'source_id': 'worldbank-wdi-core'}
        self.assertEqual(_display_name(item), 'PKB — Channel Islands')
        self.assertEqual(_display_name({'name': 'Wskaźnik', 'geo': 'EA20', 'source_id': 'x'}, with_geo=True), 'Wskaźnik (EA20)')

    def test_other_suffixes_are_not_treated_as_country(self):
        for item in ({'name': 'GUS: Przeciętne wynagrodzenie — sektor przedsiębiorstw', 'geo': 'PL', 'source_id': 'gus-dbw-indicators'},
                     {'name': 'Ludność — mazowieckie', 'geo': 'PL', 'source_id': 'gus-bdl'}):
            with self.subTest(item['name']):
                self.assertEqual(_display_name(item), item['name'])

    def test_euro_area_code_is_never_a_country(self):
        # W CLDR „EA” to Ceuta i Melilla; w danych EBC i Eurostatu to strefa euro.
        for code in ('EA', 'EU', 'EZ', 'UN', 'IC', 'AC', 'CP', 'DG', 'TA'):
            self.assertIsNone(country_names.pl_name(code))
        self.assertEqual(_display_name({'name': 'Stopa — EA', 'geo': 'EA', 'source_id': 'eurostat-eu-core'}, with_geo=True),
                         'Stopa — EA (EA)')


class CountryNameTable(unittest.TestCase):
    def test_all_eu_members_and_main_partners_are_named(self):
        expected = {'PL': 'Polska', 'CZ': 'Czechy', 'DE': 'Niemcy', 'GR': 'Grecja', 'GB': 'Wielka Brytania', 'US': 'Stany Zjednoczone',
                    'CN': 'Chiny', 'ZA': 'Republika Południowej Afryki', 'CI': 'Wybrzeże Kości Słoniowej', 'HK': 'Hongkong',
                    'XK': 'Kosowo', 'KR': 'Korea Południowa', 'MK': 'Macedonia Północna', 'CD': 'Demokratyczna Republika Konga'}
        for code, name in expected.items():
            self.assertEqual(country_names.pl_name(code), name)
        eu27 = 'AT BE BG CY CZ DE DK EE ES FI FR GR HR HU IE IT LT LU LV MT NL PL PT RO SE SI SK'.split()
        self.assertEqual([c for c in eu27 if not country_names.pl_name(c)], [])

    def test_names_are_plain_text(self):
        for code, name in country_names.PL.items():
            self.assertRegex(code, r'^[A-Z]{2}$')
            self.assertTrue(name and name == name.strip())
            for odd in ('(', ')', '–', 'SRA'):
                self.assertNotIn(odd, name, code)
        self.assertIsNone(country_names.pl_name(None))
        self.assertIsNone(country_names.pl_name(7))


class FeedSentences(unittest.TestCase):
    def test_annex_sentences_use_polish_names_and_json_keeps_raw_names(self):
        start, at = '2026-12-16T19:45:00Z', '2026-12-17T10:00:00Z'
        specs = (('eurostat-eu:hicp:CZ', 'eurostat-eu-core', 'CZ', 'Inflacja HICP r/r — CZ', '% r/r', '2.1', '2.0'),
                 ('worldbank:rd:TTO', 'worldbank-science-rd', 'TT', 'Nakłady na badania i rozwój — Trinidad and Tobago', '% PKB',
                  '0.07303', '0.0857'))
        with TemporaryDirectory() as temp, closing(SourceStore(Path(temp) / 'gi.sqlite', data_nature='TEST_FIXTURE')) as store:
            for series_id, source, geo, name, unit, old, new in specs:
                store.put_series(Series(series_id, source, series_id, name, unit, 'M', geo, 'LEVEL', 'https://example.test/' + geo),
                                 now=start, parser_version='1', rights_ref='fixture')
                store.put_observation(Observation(series_id, '2026-10', '2026-10-01', '2026-10-31', old, 'a' * 64),
                                      run_id='fixture', now=start)
                store.put_observation(Observation(series_id, '2026-11', '2026-11-01', '2026-11-30', new, 'b' * 64),
                                      run_id='fixture', now=at)
                store.add_change(now=at, run_id='fixture', source_id=source, kind='OBSERVATION_NEW', entity_kind='series',
                                 entity_id=series_id, record_type=None, title=None, detail={'period_start': '2026-11-01'})
            feed = build_feed(store, {}, edition=date(2026, 12, 17), now=NOW)
        releases = {s['series_id']: s for s in feed['statistics']['releases']}
        self.assertEqual(releases['eurostat-eu:hicp:CZ']['draft_sentence'],
                         'Inflacja HICP r/r — Czechy: 2,0 % r/r za 2026-11 (poprzednio 2,1 za 2026-10).')
        self.assertTrue(releases['worldbank:rd:TTO']['draft_sentence'].startswith('Nakłady na badania i rozwój — Trynidad i Tobago: 0,09 '))  # 0.0857 → 2 miejsca (19 XII)
        self.assertEqual(releases['eurostat-eu:hicp:CZ']['name'], 'Inflacja HICP r/r — CZ')   # surowa nazwa źródła w JSON


if __name__ == '__main__':
    unittest.main()
