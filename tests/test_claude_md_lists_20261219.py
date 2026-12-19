"""Listy w GI_PAKIET.md nie są obcinane po cichu — regresje 19 XII 2026.

Markdown pakietu pokazuje początek długich list (odczyty statystyk 40, terminy 30, kandydaci do Konesera 80), a pełna lista
jest w GI_PAKIET.json. Tylko Koneser mówił o reszcie. Rzeczywiste dostawy: 17 XII MD pokazał 40 z 65 odczytów i 30 z 42
terminów, 18 XII 40 z 47 odczytów — bez słowa, że coś pominięto; redakcja czyta MD (README pakietu).

Poprawka: pod każdą obciętą listą wiersz „- … pominięto tu: N z M (pełna lista w GI_PAKIET.json: <pole>)” — forma
niezależna od liczebnika (dawne „oraz 1 kolejnych” było niepoprawne dla 1–4); ten sam wzorzec w newsroom.render_markdown.
Samokontrola jakości (gi_package_quality) liczy pozycje list w MD i zgłasza `md_list_incomplete_without_note`, gdy
wypisane + podane jako pominięte ≠ długość listy w JSON — obcięcie nie wróci niezauważone.

Bez sieci.
"""
from __future__ import annotations

import copy
import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tools'))
sys.path.insert(0, str(ROOT / 'tests'))

import gi_editorial_handoff as handoff  # noqa: E402
import gi_package_quality as quality  # noqa: E402
from gi_sources.newsroom import render_markdown as render_feed  # noqa: E402
import test_claude_package_quality_20261219 as quality_case  # noqa: E402


def padded(releases: int = 0, dates: int = 0, koneser: int = 0):
    """Pakiet z generatora z listami wydłużonymi kopiami istniejących pozycji (inne identyfikatory, ta sama treść)."""
    pkg, _, previous = copy.deepcopy(quality_case.PACKAGE)
    base = pkg['statistics']['releases'][0]
    pkg['statistics']['releases'] += [dict(base, series_id='%s:pad%d' % (base['series_id'], i)) for i in range(releases)]
    last = pkg['dates_ahead'][-1]
    start = datetime.fromisoformat(last['occurred_at'].replace('Z', '+00:00')) if 'T' in last['occurred_at'] \
        else datetime.fromisoformat(last['occurred_at'] + 'T12:00:00+00:00')
    pkg['dates_ahead'] += [dict(last, canonical_id='%s:pad%d' % (last['canonical_id'], i),
                                occurred_at=(start + timedelta(days=1 + i)).strftime('%Y-%m-%dT%H:%M:%SZ')) for i in range(dates)]
    case = next(c for c in pkg['cases'] if c['case_id'] not in pkg['edition_plan']['ekspres_candidates'])
    for i in range(koneser):
        extra = dict(case, case_id='%s:pad%d' % (case['case_id'], i))
        pkg['cases'].append(extra)
        pkg['edition_plan']['koneser_candidates'].append(extra['case_id'])
    if koneser:
        pkg['changes_vs_previous'] = handoff.compare_packages(pkg, previous, '2026-12-16', ended_titles=False)
    return pkg, handoff.render(pkg), previous


def section(md: str, heading: str) -> list[str]:
    return quality.md_list(md, heading)


class MarkdownStatesWhatItLeavesOut(unittest.TestCase):
    def test_long_data_and_dates_lists_say_how_many_were_left_out(self) -> None:
        pkg, md, _ = padded(releases=65, dates=42)
        releases, dates = len(pkg['statistics']['releases']), len(pkg['dates_ahead'])
        data = section(md, '## Dane (aneks')
        self.assertEqual(len(data), 41)
        self.assertEqual(data[-1], '- … pominięto tu: %d z %d (pełna lista w GI_PAKIET.json: statistics.releases)' % (releases - 40, releases))
        ahead = section(md, '## Terminy w najbliższych dniach')
        self.assertEqual(len(ahead), 31)
        self.assertEqual(ahead[-1], '- … pominięto tu: %d z %d (pełna lista w GI_PAKIET.json: dates_ahead)' % (dates - 30, dates))

    def test_complete_lists_have_no_note(self) -> None:
        pkg, md, _ = copy.deepcopy(quality_case.PACKAGE)
        self.assertLessEqual(len(pkg['statistics']['releases']), 40)
        self.assertNotIn('pominięto tu', md)
        pkg['statistics']['releases'] = []
        pkg['dates_ahead'] = []
        md = handoff.render(pkg)
        self.assertIn('- brak nowych odczytów', section(md, '## Dane (aneks'))
        self.assertEqual(section(md, '## Terminy w najbliższych dniach'), ['- brak'])

    def test_one_left_out_reads_correctly(self) -> None:
        pkg, md, _ = copy.deepcopy(quality_case.PACKAGE)
        others = [i for i in pkg['edition_plan']['koneser_candidates'] if i not in pkg['edition_plan']['ekspres_candidates']]
        pkg, md, _ = padded(koneser=81 - len(others))
        listed = section(md, '## Pozostali kandydaci do Konesera')
        self.assertEqual(listed[-1], '- … pominięto tu: 1 z 81 (pełna lista w GI_PAKIET.json: edition_plan.koneser_candidates)')
        self.assertNotIn('kolejnych', md)

    def test_newsroom_markdown_states_it_too(self) -> None:
        feed = quality_case.generator_feed()
        base = feed['statistics']['releases'][0]
        feed['statistics']['releases_for_data_appendix'] = [dict(base, series_id='s%d' % i) for i in range(45)]
        text = render_feed(feed)
        self.assertIn('- … pominięto tu: 5 z 45 (pełna lista w pliku JSON: statistics.releases_for_data_appendix)', text)
        feed['statistics']['releases_for_data_appendix'] = feed['statistics']['releases_for_data_appendix'][:40]
        self.assertNotIn('pominięto tu', render_feed(feed))


class SelfCheckCatchesSilentTruncation(unittest.TestCase):
    def test_package_with_long_lists_is_clean(self) -> None:
        pkg, md, previous = padded(releases=65, dates=42)
        result = quality_case.run_check(pkg, md, previous)
        self.assertEqual(result['finding_counts'], {})
        self.assertEqual(result['status'], 'PASS')

    def test_markdown_cut_without_a_note_is_a_finding(self) -> None:
        pkg, md, previous = padded(releases=65, dates=42)
        old = '\n'.join(line for line in md.split('\n') if not line.startswith('- … pominięto tu:'))   # jak przed #47
        result = quality_case.run_check(pkg, old, previous)
        self.assertEqual(result['finding_counts'], {'md_list_incomplete_without_note': 2})
        total = len(pkg['statistics']['releases'])
        self.assertIn({'list': 'statistics.releases', 'total': total, 'listed': 40, 'omitted_stated': 0},
                      result['findings']['md_list_incomplete_without_note'])

    def test_wrong_count_in_the_note_is_a_finding(self) -> None:
        pkg, md, previous = padded(releases=65)
        total = len(pkg['statistics']['releases'])
        wrong = md.replace('pominięto tu: %d z %d' % (total - 40, total), 'pominięto tu: %d z %d' % (total - 41, total))
        result = quality_case.run_check(pkg, wrong, previous)
        self.assertEqual(result['finding_counts'], {'md_list_incomplete_without_note': 1})

    def test_missing_section_is_a_finding(self) -> None:
        pkg, md, previous = copy.deepcopy(quality_case.PACKAGE)
        broken = md.replace('## Terminy w najbliższych dniach', '## Terminy')
        result = quality_case.run_check(pkg, broken, previous)
        self.assertEqual(result['findings']['md_list_incomplete_without_note'],
                         [{'list': 'dates_ahead', 'total': len(pkg['dates_ahead']), 'section': 'missing'}])

    def test_counts_and_codes_only(self) -> None:
        pkg, md, previous = padded(releases=65)
        old = '\n'.join(line for line in md.split('\n') if not line.startswith('- … pominięto tu:'))
        problem = quality_case.run_check(pkg, old, previous)['findings']['md_list_incomplete_without_note'][0]
        self.assertEqual(set(problem), {'list', 'total', 'listed', 'omitted_stated'})
        self.assertTrue(all(isinstance(problem[key], int) for key in ('total', 'listed', 'omitted_stated')))


if __name__ == '__main__':
    unittest.main()
