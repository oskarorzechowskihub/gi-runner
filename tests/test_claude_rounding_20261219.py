"""Liczby w zdaniach pakietu zaokrąglone do 2 miejsc po przecinku (decyzja właściciela 19 XII 2026). Bez sieci.
python -m unittest tests.test_claude_rounding_20261219 -v

Do 19 XII newsroom._pl_number celowo nie zaokrąglał: zdania aneksu danych w GI_PAKIET.md i GI_PAKIET.json niosły pełny
zapis źródła, np. „224,496565614468 % PKB” (Bank Światowy). Właściciel zdecydował: 2 miejsca po przecinku.

- więcej niż 2 cyfry po przecinku → 2 miejsca, połówki od zera („2,345” → „2,35”, „-2,345” → „-2,35”); do 2 cyfr zapis
  źródła bez zmian („64,2”, „2,65”, „1234”); zero po zaokrągleniu bez minusa; grupowanie tysięcy po zaokrągleniu
  („99 999,999” → „100 000,00”); wartości niebędące zwykłą liczbą dziesiętną bez zmian;
- dotyczy wartości i „poprzednio” w zdaniu; pola value / previous_value w JSON pakietu zostają surowe;
- jednostka odmieniana pozostaje zgodna z zapisem w zdaniu (liczba z przecinkiem → forma dopełniacza: „2,00 roku”);
- samokontrola jakości (tools/gi_package_quality.py) liczy to samo niezależnie: zdanie z pełnym zapisem źródła jest
  znaleziskiem stat_sentence_not_polish_number, zdanie zaokrąglone nim nie jest.
"""
import importlib.util
import sys
import unittest
from contextlib import closing
from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tools'))
import gi_editorial_handoff as handoff  # noqa: E402
from gi_sources.country_names import PL  # noqa: E402
from gi_sources.newsroom import _pl_number, build_feed  # noqa: E402
from gi_sources.store import Observation, Series, SourceStore  # noqa: E402

_spec = importlib.util.spec_from_file_location('gi_package_quality_rounding', ROOT / 'tools' / 'gi_package_quality.py')
quality = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(quality)

NOW = datetime.fromisoformat('2026-12-17T19:54:00+00:00')
CASES = {
    '224.496565614468': '224,50',
    '2.345': '2,35',
    '-2.345': '-2,35',
    '2.344999': '2,34',
    '0.005': '0,01',
    '-0.004': '0,00',
    '1.995': '2,00',
    '5.000': '5,00',
    '99999.999': '100\u00a0000,00',
    '33092294742603.4449': '33\u00a0092\u00a0294\u00a0742\u00a0603,44',
    '12345678901234567890123456789.125': '12\u00a0345\u00a0678\u00a0901\u00a0234\u00a0567\u00a0890\u00a0123\u00a0456\u00a0789,13',
}
UNCHANGED = {'2.65': '2,65', '64.2': '64,2', '1234': '1234', '12345': '12\u00a0345', '-1234567.5': '-1\u00a0234\u00a0567,5',
             '0.07': '0,07'}


def feed_with(value, previous, unit):
    with TemporaryDirectory() as temp, closing(SourceStore(Path(temp) / 'gi.sqlite', data_nature='TEST_FIXTURE')) as store:
        series_id, source = 'worldbank:debt:GRC', 'worldbank-science-rd'
        store.put_series(Series(series_id, source, series_id, 'Dług sektora finansów publicznych — Greece', unit, 'A', 'GR', 'LEVEL',
                                'https://example.test/debt'), now='2026-12-16T19:45:00Z', parser_version='1', rights_ref='fixture')
        store.put_observation(Observation(series_id, '2024', '2024-01-01', '2024-12-31', previous, 'a' * 64), run_id='fixture',
                              now='2026-12-16T19:45:00Z')
        store.put_observation(Observation(series_id, '2025', '2025-01-01', '2025-12-31', value, 'b' * 64), run_id='fixture',
                              now='2026-12-17T10:00:00Z')
        store.add_change(now='2026-12-17T10:00:00Z', run_id='fixture', source_id=source, kind='OBSERVATION_NEW', entity_kind='series',
                         entity_id=series_id, record_type=None, title=None, detail={'period_start': '2025-01-01'})
        return build_feed(store, {}, edition=date(2026, 12, 17), now=NOW)


class Generator(unittest.TestCase):
    def test_more_than_two_decimals_rounds_half_away_from_zero(self):
        for raw, expected in CASES.items():
            self.assertEqual(_pl_number(raw), expected, raw)

    def test_up_to_two_decimals_and_non_numbers_keep_the_source_form(self):
        for raw, expected in UNCHANGED.items():
            self.assertEqual(_pl_number(raw), expected, raw)
        for raw in ('', 'abc', '1e-05', '1.2.3', ' 1.234', '1,234'):
            self.assertEqual(_pl_number(raw), raw, raw)

    def test_sentence_rounds_value_and_previous_json_keeps_raw(self):
        release = feed_with('224.496565614468', '209.3333', '% PKB')['statistics']['releases'][0]
        self.assertEqual(release['draft_sentence'],
                         'Dług sektora finansów publicznych — Grecja: 224,50 % PKB za 2025 (poprzednio 209,33 za 2024).')
        self.assertEqual((release['value'], release['previous_value']), ('224.496565614468', '209.3333'))

    def test_declined_unit_agrees_with_the_rounded_number(self):
        sentence = feed_with('1.996', '2.5', 'lata')['statistics']['releases'][0]['draft_sentence']
        self.assertIn(': 2,00 roku za 2025 (poprzednio 2,5 za 2024).', sentence)


class QualityCheck(unittest.TestCase):
    def test_independent_rule_matches_generator(self):
        for raw in list(CASES) + list(UNCHANGED) + ['-0.005', '-0.0049', '0.000', '007.125', '9.995', '-9.995']:
            self.assertEqual(quality.pl_number(raw), _pl_number(raw), raw)

    def test_unrounded_sentence_is_a_finding_rounded_is_not(self):
        feed = feed_with('224.496565614468', '209.3333', '% PKB')
        pkg = handoff.build(feed, {'worldbank-science-rd': {'public': True, 'attribution': 'CC BY 4.0'}})
        pkg['source_gaps'] = []
        rounded = quality.check(pkg, handoff.render(pkg), None, dict(PL), None)
        self.assertEqual({k: n for k, n in rounded['finding_counts'].items() if k.startswith('stat_sentence')}, {})
        pkg['statistics']['releases'][0]['draft_sentence'] = ('Dług sektora finansów publicznych — Grecja: 224,496565614468 % PKB '
                                                             'za 2025 (poprzednio 209,3333 za 2024).')
        unrounded = quality.check(pkg, handoff.render(pkg), None, dict(PL), None)
        self.assertEqual(unrounded['finding_counts'].get('stat_sentence_not_polish_number'), 2)

if __name__ == '__main__':
    unittest.main()
