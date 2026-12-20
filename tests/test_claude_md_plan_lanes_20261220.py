"""Każda sprawa pakietu jest widoczna w GI_PAKIET.md — regresja z dostawy 20 XII 2026 (gen 2035).

Plan wydania dzieli sprawy na pasy: Ekspres, Koneser, „tylko aplikacja” (ważność poniżej progu Konesera) i „wstrzymane
do sprawdzenia” (weryfikacja inna niż VERIFIED). Markdown pakietu — który redakcja czyta — pokazywał tylko Ekspres
i Konesera. Wydanie 20 XII: „Sprawy: nowe 12”, „Nowe kraje w pakiecie: … PL …”, a wypisanych 11 — jedyna sprawa z Polski
(rządowy projekt ustawy o funduszach inwestycyjnych, pas app_only, ważność 0) nie pojawiła się nigdzie, bez słowa
o pominięciu. Sprawa wstrzymana do sprawdzenia znikałaby tak samo. Pusty Ekspres był samym nagłówkiem.

Poprawka (gi_editorial_handoff.render): sekcje „Poza kandydatami — tylko w aplikacji (N)” i „Wstrzymane do sprawdzenia
(N)”, gdy pas nie jest pusty, z limitem i wierszem „pominięto tu” jak Koneser; pusty Ekspres mówi „- brak”.
Samokontrola (gi_package_quality.md_list_findings) liczy też te pasy: sprawa z planu nieobecna w MD bez podanej liczby
pominiętych = md_list_incomplete_without_note.

Bez sieci.
"""
from __future__ import annotations

import copy
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tools'))
sys.path.insert(0, str(ROOT / 'tests'))

import gi_editorial_handoff as handoff  # noqa: E402
import gi_package_quality as quality  # noqa: E402
import test_claude_package_quality_20261219 as quality_case  # noqa: E402

APP_HEADING = '## Poza kandydatami — tylko w aplikacji'
HELD_HEADING = '## Wstrzymane do sprawdzenia'


def with_lanes(app_only: int = 1, held: int = 1, ekspres: bool = True):
    """Pakiet z generatora z dodatkowymi sprawami w pasie app_only i wstrzymanymi (jak 20 XII: projekt ustawy).
    Ważność zostaje z kopiowanej sprawy (samokontrola przelicza ją z rekordów); render przydziela pas wyłącznie z planu."""
    pkg, _, previous = copy.deepcopy(quality_case.PACKAGE)
    plan = pkg['edition_plan']
    base = pkg['cases'][0]   # fixture generatora: 4 sprawy NEEDS_CHECK (wszystkie w held_for_check), brak Konesera
    for i in range(app_only):
        case = dict(base, case_id='gi-case:sejm:10:process:%d' % (3521 + i), geo=['PL'], topic='prawo-polska',
                    verification='VERIFIED',
                    title='Rządowy projekt ustawy o zmianie ustawy o funduszach inwestycyjnych %d' % i)
        pkg['cases'].append(case)
        plan['app_only'].append(case['case_id'])
    for i in range(held):
        case = dict(base, case_id='gi-case:held:%d' % i, verification='NEEDS_SECOND_SOURCE', title='Sprawa do sprawdzenia %d' % i)
        pkg['cases'].append(case)
        plan['held_for_check'].append({'case_id': case['case_id'], 'verification': case['verification']})
    if not ekspres:
        plan['ekspres_candidates'] = []
    pkg['changes_vs_previous'] = handoff.compare_packages(pkg, previous, '2026-12-16', ended_titles=False)
    return pkg, handoff.render(pkg), previous


class EveryCaseIsVisibleInMarkdown(unittest.TestCase):
    def test_app_only_case_is_listed_with_its_title(self) -> None:
        pkg, md, _ = with_lanes(app_only=1, held=0)
        items = quality.md_list(md, APP_HEADING)
        self.assertIsNotNone(items, 'brak sekcji pasa „tylko w aplikacji” w MD')
        self.assertIn('%s (1)' % APP_HEADING, md)
        self.assertEqual(len(items), 1)
        self.assertIn('Rządowy projekt ustawy o zmianie ustawy o funduszach inwestycyjnych 0', items[0])
        self.assertIn('prawo-polska, PL', items[0])

    def test_held_case_is_listed_with_its_verification_state(self) -> None:
        pkg, md, _ = with_lanes(app_only=0, held=2)
        items = quality.md_list(md, HELD_HEADING)
        self.assertIsNotNone(items, 'brak sekcji wstrzymanych spraw w MD')
        held = pkg['edition_plan']['held_for_check']
        self.assertEqual(len(items), len(held))   # 4 z generatora (NEEDS_CHECK) + 2 dodane
        self.assertIn('%s (%d)' % (HELD_HEADING, len(held)), md)
        self.assertEqual(sum('NEEDS_SECOND_SOURCE' in item for item in items), 2)
        self.assertEqual(sum('NEEDS_CHECK' in item for item in items), 4)

    def test_every_case_title_appears_in_markdown(self) -> None:
        pkg, md, _ = with_lanes(app_only=2, held=1)
        missing = [c['title'] for c in pkg['cases'] if c['title'] not in md]
        self.assertEqual(missing, [])

    def test_long_app_only_lane_states_how_many_were_left_out(self) -> None:
        pkg, md, _ = with_lanes(app_only=handoff.MD_KONESER + 3, held=0)
        items = quality.md_list(md, APP_HEADING)
        total = len(pkg['edition_plan']['app_only'])
        self.assertEqual(len(items), handoff.MD_KONESER + 1)
        self.assertEqual(items[-1], '- … pominięto tu: %d z %d (pełna lista w GI_PAKIET.json: edition_plan.app_only)'
                         % (total - handoff.MD_KONESER, total))

    def test_empty_lanes_add_no_sections(self) -> None:
        pkg, _, _ = copy.deepcopy(quality_case.PACKAGE)
        self.assertEqual(pkg['edition_plan']['app_only'], [])
        pkg['edition_plan']['held_for_check'] = []
        md = handoff.render(pkg)
        self.assertNotIn(APP_HEADING, md)
        self.assertNotIn(HELD_HEADING, md)

    def test_empty_ekspres_says_so(self) -> None:
        _, md, _ = with_lanes(app_only=1, held=0, ekspres=False)
        self.assertEqual(quality.md_list(md, '## Kandydaci do Ekspresu'), ['- brak'])


class SelfCheckCatchesInvisibleCases(unittest.TestCase):
    def test_package_with_all_lanes_is_clean(self) -> None:
        pkg, md, previous = with_lanes(app_only=2, held=1, ekspres=False)
        result = quality_case.run_check(pkg, md, previous)
        self.assertEqual(result['finding_counts'], {})
        self.assertEqual(result['status'], 'PASS')

    def test_markdown_without_lane_sections_is_a_finding(self) -> None:
        pkg, md, previous = with_lanes(app_only=1, held=1)
        old = md.replace(APP_HEADING, '## Inne').replace(HELD_HEADING, '## Inne2')   # jak przed poprawką: pasów nie ma w MD
        result = quality_case.run_check(pkg, old, previous)
        self.assertEqual(result['finding_counts'], {'md_list_incomplete_without_note': 2})
        self.assertIn({'list': 'edition_plan.app_only', 'total': 1, 'section': 'missing'},
                      result['findings']['md_list_incomplete_without_note'])
        self.assertIn({'list': 'edition_plan.held_for_check', 'total': len(pkg['edition_plan']['held_for_check']), 'section': 'missing'},
                      result['findings']['md_list_incomplete_without_note'])

    def test_delivered_20_december_shape_is_a_finding_on_old_markdown(self) -> None:
        """Kształt dostawy 20 XII: 1 sprawa app_only, brak sekcji w MD — samokontrola nie może dać PASS."""
        pkg, _, previous = with_lanes(app_only=1, held=0)
        pkg['edition_plan']['held_for_check'] = []   # 20 XII: brak spraw wstrzymanych
        md = handoff.render(pkg)
        start = md.index(APP_HEADING)
        end = md.index('## Dane (aneks')
        old = md[:start] + md[end:]
        result = quality_case.run_check(pkg, old, previous)
        self.assertNotEqual(result['status'], 'PASS')
        self.assertEqual(result['finding_counts'], {'md_list_incomplete_without_note': 1})


if __name__ == '__main__':
    unittest.main()
