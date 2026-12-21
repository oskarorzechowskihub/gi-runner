"""Braki szczegółów po awariach źródeł widoczne dla redakcji; brief bez obcięcia do 60 przebiegów — regresje 19 XII 2026.

1. `briefing.build_brief` (needs_verification, „Niepełny przebieg źródła …”) czytał `store.runs(None, 60)`: ostatnie 60
   przebiegów wszystkich źródeł. Doba to ok. 340 przebiegów (98 cykli × ~3,45 źródła), więc przy okienku 24 h brief
   widział tylko ostatnie ~4 h; PARTIAL lub odrzucenia z wcześniejszych godzin okna znikały z listy do sprawdzenia.
   Teraz: zapytanie po całym oknie, jeden wpis na źródło z liczbami.
2. Odłożenie szczegółu (#42) i rezygnacja po ponowieniach (`<kod>:GIVEN_UP`) nie odzyskują jego danych. Gdy źródło
   kończy kolejne przebiegi jako OK, pakiet redakcyjny nie pokazywał tych braków nigdzie (`source_gaps` tylko dla źródeł
   nieaktualnych). Teraz `unrecovered_details` w GI_PAKIET.json i sekcja „Szczegóły niepobrane mimo ponowień” w
   GI_PAKIET.md: identyfikatory ze źródła, kody i liczby; dla źródeł bez prawa publicznej projekcji same liczby.
   Raport, nie bramka: błąd odczytu nie zatrzymuje pakietu i jest w nim podany.

Bez sieci.
"""
from __future__ import annotations

import ast
import copy
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tools'))
sys.path.insert(0, str(ROOT / 'tests'))

import gi_editorial_handoff as handoff  # noqa: E402
from gi_sources.briefing import build_brief  # noqa: E402
from gi_sources.incomplete import for_package, unrecovered_details  # noqa: E402
from gi_sources.registry import build_adapters  # noqa: E402
from gi_sources.store import SourceStore, utc_text  # noqa: E402
import test_claude_package_quality_20261219 as quality_case  # noqa: E402

START = datetime(2026, 12, 18, 19, 45, 0, tzinfo=timezone.utc)      # 20:45 w Warszawie: początek okna
ADAPTERS = build_adapters()
# GI-I11: reguła rekordów pakietu bez rejestru i katalogu (prawo kodu), jak w Build-CloudGiPackage.
CODE_RULE = {'policy': {sid: {'public': adapter.rights.public_projection == 'ALLOW'} for sid, adapter in ADAPTERS.items()},
             'production': None}
LEGISLATION, VOTINGS, NBP = 'sejm-legislative-processes', 'sejm-votings', 'nbp-exchange-rates'


class Runs(unittest.TestCase):
    def setUp(self) -> None:
        directory = Path(tempfile.mkdtemp(prefix='gi-runner-unrecovered-'))
        self.addCleanup(shutil.rmtree, directory, True)
        self.store = SourceStore(directory / 'store.sqlite3', data_nature='TEST_FIXTURE')
        self.addCleanup(self.store.close)
        self.serial = 0

    def run_at(self, source_id: str, at: datetime, status: str = 'OK', rejected: int = 0, rejections=None) -> None:
        self.serial += 1
        run_id = 'run-%04d' % self.serial
        self.store.start_run(run_id=run_id, source_id=source_id, trigger='schedule', correlation_id='c', now=utc_text(at),
                             app_version='test', parser_version='1')
        notes = {'rejections': rejections} if rejections is not None else {}
        self.store.finish_run(run_id, now=utc_text(at + timedelta(seconds=5)), status=status, duration_ms=5000,
                              counters={'rejected': rejected}, error_code=None if status == 'OK' else 'PARTIAL',
                              error_detail=None, notes=notes)

    def given_up(self, where: str, code: str = 'TIMEOUT') -> dict:
        return {'where': where, 'code': code + ':GIVEN_UP'}


class BriefSeesTheWholeWindow(Runs):
    def brief(self, now: datetime):
        return build_brief(self.store, ADAPTERS, since=utc_text(START), now=now)

    def incomplete(self, brief) -> dict:
        prefix = 'Niepełny przebieg źródła '
        return {entry['what'][len(prefix):]: entry for entry in brief['needs_verification'] if entry['what'].startswith(prefix)}

    def test_an_incomplete_run_early_in_the_window_is_still_listed_after_many_later_runs(self) -> None:
        self.run_at(VOTINGS, START + timedelta(hours=1), status='PARTIAL', rejected=1, rejections=[self.given_up('votings/48/12')])
        at = START + timedelta(hours=2)
        for _ in range(80):                                  # ok. 6 h produkcji; dawny limit 60 widział tylko ostatnie
            self.run_at(LEGISLATION, at)
            at += timedelta(minutes=4)
        listed = self.incomplete(self.brief(at + timedelta(minutes=1)))
        self.assertIn(VOTINGS, listed)
        self.assertEqual(listed[VOTINGS]['official_url'], ADAPTERS[VOTINGS].homepage)

    def test_one_entry_per_source_with_counts_for_the_window(self) -> None:
        self.run_at(VOTINGS, START + timedelta(hours=1), status='PARTIAL', rejected=2)
        self.run_at(VOTINGS, START + timedelta(hours=3), status='OK', rejected=3)
        self.run_at(VOTINGS, START + timedelta(hours=4), status='OK')
        self.run_at(LEGISLATION, START - timedelta(minutes=10), status='PARTIAL', rejected=7)     # przed oknem
        listed = self.incomplete(self.brief(START + timedelta(hours=5)))
        self.assertEqual(list(listed), [VOTINGS])
        self.assertIn('niepełnych przebiegów w oknie: 2 (PARTIAL: 1), odrzuconych rekordów: 5', listed[VOTINGS]['why'])

    def test_complete_runs_add_nothing(self) -> None:
        self.run_at(VOTINGS, START + timedelta(hours=1))
        self.assertEqual(self.incomplete(self.brief(START + timedelta(hours=2))), {})


class UnrecoveredDetails(Runs):
    def window(self, hours: int = 24) -> tuple[str, str]:
        return utc_text(START), utc_text(START + timedelta(hours=hours))

    def test_given_up_details_in_the_window_are_listed_once_with_the_last_reason(self) -> None:
        self.run_at(VOTINGS, START - timedelta(hours=1), rejected=1, rejections=[self.given_up('votings/47/1')])      # przed oknem
        self.run_at(VOTINGS, START + timedelta(hours=2), rejected=2,
                    rejections=[self.given_up('votings/48/12'), {'where': 'votings/48/13', 'code': 'MISSING_DATE'}])
        self.run_at(VOTINGS, START + timedelta(hours=5), rejected=1, rejections=[self.given_up('votings/48/12', 'HTTP_503')])
        self.run_at(LEGISLATION, START + timedelta(hours=6), rejected=1, rejections=[self.given_up('process/101', 'HTTP_502')])
        self.run_at(LEGISLATION, START + timedelta(hours=25), rejected=1, rejections=[self.given_up('process/102')])  # po cutoffie
        result = {entry['source_id']: entry for entry in unrecovered_details(self.store, *self.window())}
        self.assertEqual(list(result), [LEGISLATION, VOTINGS])
        self.assertEqual(result[VOTINGS]['given_up'], [{'where': 'votings/48/12', 'reason': 'HTTP_503',
                                                        'at': utc_text(START + timedelta(hours=5, seconds=5))}])
        self.assertEqual(result[VOTINGS]['given_up_total'], 1)              # odrzucenie walidacji to inna klasa
        self.assertEqual([item['where'] for item in result[LEGISLATION]['given_up']], ['process/101'])

    def test_details_still_deferred_are_listed_and_abandoned_ones_are_not(self) -> None:
        self.store.set_checkpoint(LEGISLATION, 'deferred_details', {
            '210': {'mark': 'm', 'attempts': 2, 'next': '2026-12-19T03:00:00Z', 'error': 'TIMEOUT'},
            '205': {'mark': 'm', 'attempts': 1, 'next': '2026-12-19T01:00:00Z', 'error': 'HTTP_503'},
            '199': {'mark': 'm', 'attempts': 4, 'next': None, 'error': 'TIMEOUT'},
        }, utc_text(START))
        [entry] = unrecovered_details(self.store, *self.window())
        self.assertEqual(entry['source_id'], LEGISLATION)
        self.assertEqual(entry['deferred'], [{'id': '205', 'reason': 'HTTP_503', 'attempts': 1, 'next': '2026-12-19T01:00:00Z'},
                                             {'id': '210', 'reason': 'TIMEOUT', 'attempts': 2, 'next': '2026-12-19T03:00:00Z'}])
        self.assertEqual((entry['deferred_total'], entry['given_up_total'], entry['given_up']), (2, 0, []))

    def test_long_lists_are_cut_but_totals_stay_exact(self) -> None:
        for number in range(40):
            self.run_at(VOTINGS, START + timedelta(minutes=10 + number), rejected=1,
                        rejections=[self.given_up('votings/48/%d' % number)])
        [entry] = unrecovered_details(self.store, *self.window(), limit=30)
        self.assertEqual(entry['given_up_total'], 40)
        self.assertEqual(len(entry['given_up']), 30)
        self.assertEqual(entry['given_up'][-1]['where'], 'votings/48/39')  # najnowsze zostają

    def test_damaged_notes_are_skipped(self) -> None:
        self.run_at(VOTINGS, START + timedelta(hours=1), rejected=1, rejections=['votings/1', None])
        self.store.db.execute("UPDATE runs SET notes_json='nie json' WHERE run_id='run-0001'")
        self.store.set_checkpoint(LEGISLATION, 'deferred_details', ['lista'], utc_text(START))
        self.assertEqual(unrecovered_details(self.store, *self.window()), [])

    def test_nothing_missing_gives_an_empty_list(self) -> None:
        self.run_at(VOTINGS, START + timedelta(hours=1))
        self.assertEqual(unrecovered_details(self.store, *self.window()), [])


class PackageSection(unittest.TestCase):
    ENTRY = {'source_id': VOTINGS, 'given_up': [{'where': 'votings/48/12', 'reason': 'HTTP_503', 'at': '2026-12-19T01:00:05Z'}],
             'given_up_total': 3, 'deferred': [], 'deferred_total': 0}

    def test_rights_rule_of_the_package_keeps_only_counts_for_private_sources(self) -> None:
        private = dict(self.ENTRY, source_id=NBP)
        unknown = dict(self.ENTRY, source_id='retired-source')
        public, withheld, gone = for_package([self.ENTRY, private, unknown], ADAPTERS, **CODE_RULE)
        self.assertEqual(public['title'], ADAPTERS[VOTINGS].title)
        self.assertEqual(public['given_up'], self.ENTRY['given_up'])
        self.assertNotIn('withheld', public)
        for entry in (withheld, gone):
            self.assertEqual((entry['given_up'], entry['deferred'], entry['withheld'], entry['given_up_total']), ([], [], True, 3))
        text = '\n'.join(handoff.unrecovered_lines({'unrecovered_details': [withheld]}))
        self.assertNotIn('votings/48/12', text)
        self.assertIn('porzucone w oknie: 3; odłożone, czekają na ponowienie: 0 (bez identyfikatorów', text)

    def test_markdown_names_source_ids_reasons_and_what_was_cut(self) -> None:
        entry = dict(for_package([self.ENTRY], ADAPTERS, **CODE_RULE)[0],
                     deferred=[{'id': '205', 'reason': 'TIMEOUT', 'attempts': 2, 'next': '2026-12-19T03:00:00Z'}], deferred_total=1)
        text = '\n'.join(handoff.unrecovered_lines({'unrecovered_details': [entry]}))
        self.assertIn('## Szczegóły niepobrane mimo ponowień (uzupełnić researchem)', text)
        self.assertIn('(`%s`): porzucone w oknie: 3 — votings/48/12 (HTTP_503) (pominięto tu: 2)' % VOTINGS, text)
        self.assertIn('odłożone, czekają na ponowienie: 1 — 205 (TIMEOUT, próba 2)', text)
        self.assertIn(ADAPTERS[VOTINGS].title, text)

    def test_section_absent_when_nothing_is_missing_or_the_package_predates_it(self) -> None:
        self.assertEqual(handoff.unrecovered_lines({'unrecovered_details': []}), [])
        self.assertEqual(handoff.unrecovered_lines({}), [])

    def test_unknown_state_is_stated_not_hidden(self) -> None:
        text = '\n'.join(handoff.unrecovered_lines({'unrecovered_details': None, 'unrecovered_details_error': 'OperationalError'}))
        self.assertIn('Stan nieznany (błąd odczytu: OperationalError)', text)

    def test_full_package_has_the_section_and_the_quality_self_check_stays_clean(self) -> None:
        pkg, _, previous = copy.deepcopy(quality_case.PACKAGE)
        pkg['unrecovered_details'] = for_package([self.ENTRY], ADAPTERS, **CODE_RULE)
        md = handoff.render(pkg)
        self.assertLess(md.index('## Szczegóły niepobrane mimo ponowień'), md.index('## Kandydaci do Ekspresu'))
        self.assertIsNone(handoff._LOCAL_PATH.search(md))
        result = quality_case.run_check(pkg, md, previous)
        self.assertEqual(result['finding_counts'], {})
        self.assertEqual(result['status'], 'PASS')


class CloudBuilderWiring(unittest.TestCase):
    """Build-CloudGiPackage: raport w bloku try (błąd nie zatrzymuje pakietu), na tym samym magazynie i oknie co feed."""

    def setUp(self) -> None:
        self.source = (ROOT / 'tools' / 'Build-CloudGiPackage.py').read_text(encoding='utf-8')
        self.tree = ast.parse(self.source)

    def test_report_is_built_inside_a_try_that_records_the_error(self) -> None:
        tries = [node for node in ast.walk(self.tree) if isinstance(node, ast.Try)
                 and 'unrecovered_details(store, since_utc, cutoff_utc)' in ast.get_source_segment(self.source, node)]
        self.assertEqual(len(tries), 1)
        handler = ast.get_source_segment(self.source, tries[0].handlers[0])
        self.assertIn('except Exception', handler)
        self.assertIn('unrecovered, unrecovered_error = None, type(error).__name__', handler)
        self.assertIn('for_package(', ast.get_source_segment(self.source, tries[0]))

    def test_package_always_carries_the_key(self) -> None:
        self.assertIn("package['unrecovered_details'] = unrecovered", self.source)
        self.assertIn("package['unrecovered_details_error'] = unrecovered_error", self.source)


if __name__ == '__main__':
    unittest.main()
