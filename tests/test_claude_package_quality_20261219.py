"""Samokontrola jakości pakietu redakcyjnego GI po każdej dostawie i jej alarm PACKAGE_QUALITY. Bez sieci.
python -m unittest tests.test_claude_package_quality_20261219 -v

Do 19 XII 2026 jakość pakietu sprawdzał wyłącznie ręczny odbiór (odbior_3bc v7.1): w pakietach 17–18 XII wykrył błędy
generatora, które dało się poprawić w kodzie (gi-runner #22–#34), ale tylko w dni, w które ktoś uruchomił odbiór.
tools/gi_package_quality.py robi te same kontrole automatycznie po każdej dostawie (krok w gi-drive-daily.yml, raport,
nie bramka), a tools/gi_dispatcher_watch.py otwiera zgłoszenie PACKAGE_QUALITY, gdy pakiet ma znaleziska.

- pakiet zbudowany obecnym generatorem (build_feed → gi_editorial_handoff.build → render → porównanie) przechodzi
  wszystkie kontrole bez znalezisk — samokontrola nie zgłasza fałszywych alarmów na poprawnym pakiecie;
- każda klasa błędów z 17–18 XII wstrzyknięta do takiego pakietu daje swój kod;
- wiersz wyniku niesie same liczby i kody (log repozytorium jest publiczny); kod wyjścia zawsze 0;
- krok w workflow: po dostawie, ten sam katalog pakietu i ten sam plik poprzedniego wydania, bez sekretów, nie blokuje;
- alarm: najnowsza dostawa z krokiem samokontroli w 30 h (przebiegi tylko potwierdzające są pomijane), zamknięcie tylko
  po faktycznym odczycie wyniku, brak wyniku = PACKAGE_QUALITY_UNCHECKED; bez zmiennej pierwszego wydania nic nie robi.
"""
import copy
import importlib.util
import io
import json
import os
import sys
import unittest
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tools'))
import gi_dispatcher_watch as watch  # noqa: E402
import gi_editorial_handoff as handoff  # noqa: E402
import gi_package_quality as quality  # noqa: E402
from gi_sources.country_names import PL  # noqa: E402
from gi_sources.newsroom import build_feed  # noqa: E402
from gi_sources.portal_contract_v2 import _https  # noqa: E402
from gi_sources.registry import build_adapters  # noqa: E402
from gi_sources.store import Observation, Record, Series, SourceStore  # noqa: E402

FEED_NOW = datetime.fromisoformat('2026-12-17T19:54:00+00:00')
_spec = importlib.util.spec_from_file_location('build_cloud_gi_package_pq', ROOT / 'tools' / 'Build-CloudGiPackage.py')
build_cloud = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(build_cloud)


def record(cid, rtype, source, title, payload, occurred='2026-12-17T09:00:00Z', status=None, effective_from=None):
    return Record(cid, rtype, source, cid.rsplit(':', 1)[1], payload, 'a' * 64, title=title,
                  document_url='https://example.test/' + cid.replace(':', '/'), occurred_at=occurred, status=status,
                  effective_from=effective_from)


def generator_feed():
    """Wejście z przypadkami, na których generator mylił się 17–18 XII: temat głosowania zakończony kropką, ten sam rekord
    NOWY i POPRAWIONY w oknie, termin poprawiony w oknie, obwieszczenie tekstu jednolitego obok ustawy, dwie serie LEI o tej
    samej nazwie, nazwa gospodarki z Banku Światowego, kod kraju z Eurostatu, jednostki odmieniane i duża liczba."""
    with TemporaryDirectory() as temp, closing(SourceStore(Path(temp) / 'gi.sqlite', data_nature='TEST_FIXTURE')) as store:
        def put(item, at):
            store.put_record(item, run_id='fixture', now=at, parser_version='1', rights_ref='fixture')
        voting = 'Pkt. 8 Sprawozdanie Komisji — głosowanie nad całością projektu.'
        put(record('sejm:voting:10:50:1', 'sejm_voting', 'sejm-votings', voting,
                   {'yes': 419, 'no': 0, 'abstain': 8, 'topic': 'głosowanie nad całością projektu'}), '2026-12-17T12:00:00Z')
        put(record('sejm:voting:10:50:1', 'sejm_voting', 'sejm-votings', voting,
                   {'yes': 420, 'no': 0, 'abstain': 7, 'topic': 'głosowanie nad całością projektu'}), '2026-12-17T13:00:00Z')
        put(record('eli:DU:2026:1700', 'legal_act', 'sejm-eli-legal-acts', 'Ustawa z dnia 5 grudnia 2026 r. o zmianie ustawy o podatku',
                   {'display_address': 'Dz.U. 2026 poz. 1700', 'entry_into_force': '2027-01-01'}), '2026-12-17T08:00:00Z')
        put(record('eli:DU:2026:1701', 'legal_act', 'sejm-eli-legal-acts',
                   'Obwieszczenie Marszałka Sejmu w sprawie ogłoszenia jednolitego tekstu ustawy o drogach',
                   {'display_address': 'Dz.U. 2026 poz. 1701'}), '2026-12-17T08:10:00Z')
        put(record('fed:press:1', 'press_release', 'fed-press-releases', 'Federal Reserve issues FOMC statement',
                   {'institution': 'Fed'}, status='monetary policy'), '2026-12-17T15:00:00Z')
        put(record('sejm:sitting:10:51', 'sejm_sitting', 'sejm-proceedings', 'Posiedzenie Sejmu nr 51', {},
                   occurred='2026-12-20T09:00:00Z'), '2026-12-17T12:00:00Z')
        put(record('sejm:sitting:10:51', 'sejm_sitting', 'sejm-proceedings', 'Posiedzenie Sejmu nr 51 (zmiana)', {},
                   occurred='2026-12-20T09:00:00Z'), '2026-12-17T13:00:00Z')
        # Posiedzenia komisji jak z adaptera sejm.py: occurred_at = godzina rozpoczęcia w UTC, effective_from = dzień lokalny.
        # Generator porządkuje terminy po dniu, a w obrębie dnia po canonical_id — nie po godzinie (newsroom.classify).
        put(record('sejm:10:committee-sitting:ASW:12', 'sejm_committee_sitting', 'sejm-proceedings', 'Komisja ASW', {},
                   occurred='2026-12-20T13:00:00Z', effective_from='2026-12-20'), '2026-12-17T12:30:00Z')
        put(record('sejm:10:committee-sitting:ENM:5', 'sejm_committee_sitting', 'sejm-proceedings', 'Komisja ENM', {},
                   occurred='2026-12-20T07:30:00Z', effective_from='2026-12-20'), '2026-12-17T12:30:00Z')
        put(record('sejm:10:committee-sitting:FPB:3', 'sejm_committee_sitting', 'sejm-proceedings', 'Komisja FPB', {},
                   occurred='2026-12-20T23:30:00Z', effective_from='2026-12-21'), '2026-12-17T12:30:00Z')
        start, at = '2026-12-16T19:45:00Z', '2026-12-17T10:00:00Z'
        specs = (('eurostat-eu:hicp:CZ', 'eurostat-eu-core', 'CZ', 'Inflacja HICP r/r — CZ', '% r/r', '2.1', '2.0'),
                 ('worldbank:rd:TTO', 'worldbank-science-rd', 'TT', 'Nakłady na badania i rozwój — Trinidad and Tobago', '% PKB',
                  '0.07303', '0.0857'),
                 ('gleif:lei:BD', 'gleif-issued-lei-counts', 'BD', 'Aktywne podmioty z ważnym LEI', 'identyfikatory', '96', '97'),
                 ('gleif:lei:PL', 'gleif-issued-lei-counts', 'PL', 'Aktywne podmioty z ważnym LEI', 'identyfikatory', '123456', '123460'),
                 ('gus:life:PL', 'gus-bdl-statistics', 'PL', 'Przeciętne dalsze trwanie życia', 'lata', '64.1', '64.2'),
                 ('ecb:dfr:EA', 'ecb-key-interest-rates', 'EA', 'EBC: stopa depozytu na koniec dnia', '%', '2.0', '1.75'))
        for series_id, source, geo, name, unit, old, new in specs:
            store.put_series(Series(series_id, source, series_id, name, unit, 'M', geo, 'LEVEL',
                                    'https://example.test/' + series_id.replace(':', '/')),
                             now=start, parser_version='1', rights_ref='fixture')
            store.put_observation(Observation(series_id, '2026-10', '2026-10-01', '2026-10-31', old, 'a' * 64), run_id='fixture', now=start)
            store.put_observation(Observation(series_id, '2026-11', '2026-11-01', '2026-11-30', new, 'b' * 64), run_id='fixture', now=at)
            store.add_change(now=at, run_id='fixture', source_id=source, kind='OBSERVATION_NEW', entity_kind='series',
                             entity_id=series_id, record_type=None, title=None, detail={'period_start': '2026-11-01'})
        return build_feed(store, build_adapters(), edition=date(2026, 12, 17), now=FEED_NOW)


def generator_package():
    """(pakiet, Markdown, poprzedni pakiet) z obecnego generatora, tak jak buduje je Build-CloudGiPackage."""
    feed = generator_feed()
    sources = ({e['source_id'] for e in feed['events']} | {s['source_id'] for s in feed['statistics']['releases']}
               | {a['source_id'] for a in feed['dates_ahead']})
    pkg = handoff.build(feed, {s: {'public': True, 'attribution': 'CC BY ' + s} for s in sources})
    pkg['source_gaps'] = []
    previous = {'edition_date': '2026-12-16',
                'cases': copy.deepcopy(pkg['cases'][:1]) + [{'case_id': 'gi-case:old:1', 'title': 'Sprawa z wczoraj', 'topic': 'inny',
                                                              'geo': ['DE'], 'importance': 1}]}
    pkg['changes_vs_previous'] = handoff.compare_packages(pkg, previous, '2026-12-16', ended_titles=False)
    pkg['delivery_snapshot'] = {'feed_sha256': 'c' * 64, 'gi_generation': 1867}
    return pkg, handoff.render(pkg), previous


PACKAGE = generator_package()


def fresh():
    pkg, md, previous = copy.deepcopy(PACKAGE)
    return pkg, md, previous


def run_check(pkg, md, previous=None, module=_https):
    return quality.check(pkg, md, module, dict(PL), previous)


class GeneratorOutputPasses(unittest.TestCase):
    def test_fixture_contains_every_case_that_failed_on_17_and_18_december(self):
        pkg, md, _ = fresh()
        sentences = [e['draft_sentence'] for e in pkg['events']]
        self.assertTrue(any('głosowanie nad całością projektu. Wynik: za 420' in s for s in sentences))
        self.assertEqual(len([e for e in pkg['events'] if e['canonical_id'] == 'sejm:voting:10:50:1']), 2)   # NOWY i POPRAWIONY
        self.assertEqual([a['canonical_id'] for a in pkg['dates_ahead']],
                         ['sejm:10:committee-sitting:ASW:12', 'sejm:10:committee-sitting:ENM:5', 'sejm:sitting:10:51',
                          'sejm:10:committee-sitting:FPB:3'])
        # tego samego dnia godziny UTC nie rosną (13:00, 07:30, 09:00), a ostatni termin to 00:30 czasu warszawskiego 21 XII
        self.assertEqual([a['occurred_at'] for a in pkg['dates_ahead']],
                         ['2026-12-20T13:00:00Z', '2026-12-20T07:30:00Z', '2026-12-20T09:00:00Z', '2026-12-20T23:30:00Z'])
        annex = [r['draft_sentence'] for r in pkg['statistics']['releases']]
        for expected in ('Inflacja HICP r/r — Czechy: 2,0 %', 'Nakłady na badania i rozwój — Trynidad i Tobago: 0,09 % PKB za 2026-11 (poprzednio 0,07 za',
                         'Aktywne podmioty z ważnym LEI (Bangladesz): 97 identyfikatorów',
                         'Aktywne podmioty z ważnym LEI (Polska): 123\u00a0460 identyfikatorów', 'Przeciętne dalsze trwanie życia: 64,2 roku',
                         'EBC: stopa depozytu na koniec dnia: 1,75 %'):
            self.assertTrue(any(s.startswith(expected) for s in annex), expected)
        titles = {c['case_id']: c['title'] for c in pkg['cases']}
        self.assertIn('gi-case:eli:DU:2026:1701', titles)
        self.assertNotIn('gi-case:eli:DU:2026:1701', pkg['edition_plan']['ekspres_candidates'])
        self.assertIn('## Zmiany względem poprzedniego pakietu (2026-12-16)', md)

    def test_current_generator_package_has_no_findings(self):
        pkg, md, previous = fresh()
        result = run_check(pkg, md, previous)
        self.assertEqual(result['finding_counts'], {})
        self.assertEqual(result['status'], 'PASS')
        self.assertTrue(result['comparison']['verified_against_previous_original'])
        self.assertTrue(result['links']['checked_against_module'])
        self.assertEqual(result['links']['failing'], 0)
        self.assertGreater(result['links']['total'], 10)
        self.assertTrue(result['countries_checked'])
        self.assertEqual(result['sizes']['cases_importance_checked'], len(pkg['cases']))

    def test_unavailable_comparison_is_reported_once_with_its_reason_in_markdown(self):
        pkg, _, _ = fresh()
        for status in ('NO_PREVIOUS_DELIVERY', 'PREVIOUS_UNAVAILABLE'):
            with self.subTest(status):
                pkg['changes_vs_previous'] = build_cloud.previous_changes(pkg, None, date(2026, 12, 17), handoff.compare_packages, status)
                result = run_check(pkg, handoff.render(pkg))
                self.assertEqual(result['finding_counts'], {'changes_vs_previous_unavailable': 1})


class DetectsGeneratorDefects(unittest.TestCase):
    """Każda klasa błędu z pakietów 17–18 XII, wstrzyknięta do poprawnego pakietu, daje swój kod (i tylko ten, gdzie to możliwe)."""

    def assertFinds(self, code, pkg, md, previous=None, count=1, only=True, module=_https):
        result = run_check(pkg, md, previous, module)
        self.assertEqual(result['status'], 'FINDINGS')
        self.assertEqual(result['finding_counts'].get(code), count, result['finding_counts'])
        if only:
            self.assertEqual(set(result['finding_counts']), {code}, result['finding_counts'])
        return result

    def event(self, pkg, record_type):
        return next(e for e in pkg['events'] if e['record_type'] == record_type)

    def test_double_period_but_not_ellipsis(self):
        pkg, md, prev = fresh()
        act = self.event(pkg, 'legal_act')
        act['draft_sentence'] = act['draft_sentence'].rstrip('.') + ' z dnia 5 grudnia 2026 r..'
        self.assertFinds('event_sentence_double_period', pkg, md, prev)
        act['draft_sentence'] = act['draft_sentence'][:-2] + '...'
        self.assertEqual(run_check(pkg, md, prev)['finding_counts'], {})

    def test_voting_sentence_with_period_before_dash(self):
        pkg, md, prev = fresh()
        for e in pkg['events']:
            if e['record_type'] == 'sejm_voting':
                e['draft_sentence'] = 'Sejm głosował: Pkt. 8 — głosowanie nad całością projektu. — za 419, przeciw 0, wstrzymało się 8.'
        self.assertFinds('voting_sentence_period_before_dash', pkg, md, prev, count=2)

    def test_confirmation_reason_with_hedged_plural(self):
        pkg, md, prev = fresh()
        self.event(pkg, 'legal_act').setdefault('importance_reasons', []).append('potwierdzone przez 1 inne źródło/źródła')
        self.assertFinds('confirmation_reason_hedged_plural', pkg, md, prev)

    def test_dates_ahead_duplicate_past_and_out_of_order(self):
        pkg, md, prev = fresh()
        ahead = pkg['dates_ahead']
        ahead.append(dict(ahead[-1]))          # ten sam rekord drugi raz, kolejność dni zachowana
        md = handoff.render(pkg)               # generator renderuje Markdown z tego samego pakietu (listy zgodne, #47)
        self.assertFinds('dates_ahead_duplicate_record', pkg, md, prev)
        pkg, md, prev = fresh()
        pkg['dates_ahead'][0]['occurred_at'] = pkg['window']['until']
        self.assertFinds('dates_ahead_not_after_until', pkg, md, prev)
        pkg, md, prev = fresh()
        pkg['dates_ahead'].insert(0, {**pkg['dates_ahead'][0], 'canonical_id': 'sejm:sitting:10:52', 'occurred_at': '2026-12-22T09:00:00Z'})
        md = handoff.render(pkg)
        self.assertFinds('dates_ahead_not_chronological', pkg, md, prev)

    def test_chronology_is_by_local_day_like_the_generator(self):
        # Ten sam dzień: godziny w dowolnym porządku (generator ustawia komisje według canonical_id), bez znaleziska.
        pkg, md, prev = fresh()
        days = [quality.ahead_day(a['occurred_at']) for a in pkg['dates_ahead']]
        self.assertEqual(days, ['2026-12-20', '2026-12-20', '2026-12-20', '2026-12-21'])   # 23:30Z = 00:30 w Warszawie
        self.assertEqual(run_check(pkg, md, prev)['finding_counts'], {})
        # Dzień wcześniejszy po późniejszym: znalezisko z indeksem pozycji.
        pkg['dates_ahead'][1], pkg['dates_ahead'][3] = pkg['dates_ahead'][3], pkg['dates_ahead'][1]
        result = self.assertFinds('dates_ahead_not_chronological', pkg, md, prev)
        self.assertEqual(result['findings']['dates_ahead_not_chronological'], [2])
        self.assertEqual(quality.ahead_day('2027-01-13'), '2027-01-13')
        self.assertEqual(quality.ahead_day('2026-06-20T22:30:00Z'), '2026-06-21')      # czas letni: +2 h
        self.assertEqual(quality.ahead_day('nie-data-i-godzina'), 'nie-data-i-godzina')
        self.assertEqual(quality.ahead_day(None), '')

    def test_notice_without_new_law_in_ekspres(self):
        pkg, md, prev = fresh()
        pkg['edition_plan']['ekspres_candidates'].append('gi-case:eli:DU:2026:1701')
        self.assertFinds('ekspres_notice_without_new_law', pkg, md, prev, only=False)

    def test_revision_with_same_value_needs_the_value_changed_flag(self):
        pkg, md, prev = fresh()
        row = {'series_id': 'eurostat-eu:hicp:CZ', 'source_id': 'eurostat-eu-core', 'name': 'Inflacja', 'period': '2026-09',
               'before': '5.1', 'after': '5.1'}
        pkg['statistics']['revisions_not_news'].append(dict(row))
        self.assertFinds('revision_same_value_without_flag_info', pkg, md, prev)
        pkg['statistics']['revisions_not_news'][-1]['value_changed'] = False
        self.assertEqual(run_check(pkg, md, prev)['finding_counts'], {})

    def test_case_duplicates_and_importance(self):
        for key in ('items', 'facts', 'links'):
            with self.subTest(key):
                pkg, md, prev = fresh()
                case = next(c for c in pkg['cases'] if c['draft']['links'])
                target = case['items'] if key == 'items' else case['draft'][key]
                target.append(target[0])
                self.assertFinds('case_duplicate_' + key, pkg, md, prev, only=False)
        pkg, md, prev = fresh()
        pkg['cases'][0]['importance'] += 1
        result = self.assertFinds('case_importance_not_sum_of_distinct_records', pkg, md, prev)
        self.assertIn('distinct_sum', result['findings']['case_importance_not_sum_of_distinct_records'][0])
        pkg, md, prev = fresh()
        pkg['cases'][0]['why']['items_in_window'] = len(pkg['cases'][0]['items']) + 1
        self.assertFinds('case_items_in_window_counts_versions', pkg, md, prev)

    def test_annex_label_country_number_and_unit(self):
        pkg, md, prev = fresh()
        releases = {r['series_id']: r for r in pkg['statistics']['releases']}
        releases['eurostat-eu:hicp:CZ']['draft_sentence'] = 'Inflacja HICP r/r — CZ: 2,0 % r/r za 2026-11 (poprzednio 2,1 za 2026-10).'
        result = run_check(pkg, md, prev)
        self.assertEqual(result['finding_counts'], {'stat_sentence_label': 1, 'stat_country_not_polish': 1})
        pkg, md, prev = fresh()
        releases = {r['series_id']: r for r in pkg['statistics']['releases']}
        releases['worldbank:rd:TTO']['draft_sentence'] = releases['worldbank:rd:TTO']['draft_sentence'].replace(
            'Trynidad i Tobago', 'Trinidad and Tobago')
        self.assertEqual(run_check(pkg, md, prev)['finding_counts'], {'stat_sentence_label': 1, 'stat_country_not_polish': 1})
        pkg, md, prev = fresh()
        releases = {r['series_id']: r for r in pkg['statistics']['releases']}
        releases['gleif:lei:BD']['draft_sentence'] = releases['gleif:lei:BD']['draft_sentence'].replace(' (Bangladesz)', '')
        self.assertFinds('stat_sentence_label', pkg, md, prev)
        pkg, md, prev = fresh()
        releases = {r['series_id']: r for r in pkg['statistics']['releases']}
        releases['gleif:lei:PL']['draft_sentence'] = releases['gleif:lei:PL']['draft_sentence'].replace('123\u00a0460', '123460')
        self.assertEqual(run_check(pkg, md, prev)['finding_counts'],
                         {'stat_sentence_not_polish_number': 1, 'stat_sentence_unit_not_agreeing': 1})
        pkg, md, prev = fresh()
        releases = {r['series_id']: r for r in pkg['statistics']['releases']}
        releases['gleif:lei:BD']['draft_sentence'] = releases['gleif:lei:BD']['draft_sentence'].replace('97 identyfikatorów', '97 identyfikatory')
        self.assertFinds('stat_sentence_unit_not_agreeing', pkg, md, prev)

    def test_duplicated_source_prefix_in_markdown(self):
        pkg, md, prev = fresh()
        self.assertFinds('md_duplicated_source_prefix', pkg, md.replace('## Zasady', '- Źródła: Źródło: x\n\n## Zasady', 1), prev)

    def test_links_failing_the_portal_rule(self):
        pkg, md, prev = fresh()
        self.event(pkg, 'press_release')['official_url'] = 'http://example.test/fed/press/1'
        pkg['dates_ahead'][0]['official_url'] = None
        self.assertFinds('links_failing_https_rule', pkg, md, prev, count=2)
        result = run_check(pkg, md, prev, module=lambda value: True)   # moduł niezgodny z niezależną regułą
        self.assertEqual(result['finding_counts']['https_rule_differs_from_module'], 2)

    def test_comparison_with_previous_package(self):
        pkg, md, prev = fresh()
        pkg.pop('changes_vs_previous')
        self.assertFinds('changes_vs_previous_missing', pkg, md, prev)
        pkg, md, prev = fresh()
        pkg['changes_vs_previous']['new_cases'] += 1
        self.assertEqual(set(run_check(pkg, md, prev)['finding_counts']),
                         {'changes_vs_previous_counts_disagree', 'changes_vs_previous_differs_from_previous_original'})
        pkg, md, prev = fresh()
        prev['cases'].append({'case_id': 'gi-case:old:2', 'title': 'Inna', 'topic': 'zdrowie', 'geo': ['FR'], 'importance': 1})
        result = self.assertFinds('changes_vs_previous_differs_from_previous_original', pkg, md, prev)
        self.assertFalse(result['comparison']['verified_against_previous_original'])
        pkg, md, prev = fresh()
        self.assertFinds('changes_vs_previous_section_missing_in_md', pkg,
                         md.replace('## Zmiany względem poprzedniego pakietu (2026-12-16)', '## Zmiany'), prev)
        pkg, md, prev = fresh()
        pkg['changes_vs_previous']['ended_top'] = ['Sprawa z wczoraj']
        self.assertFinds('changes_vs_previous_carries_previous_titles', pkg, md, prev)
        pkg, md, prev = fresh()
        pkg['changes_vs_previous']['note'] = 'brak poprzedniej dostawy w ostatnich 7 dniach'
        pkg['changes_vs_previous']['previous_date'] = None
        self.assertEqual(set(run_check(pkg, md)['finding_counts']),
                         {'changes_vs_previous_unavailable', 'changes_vs_previous_missing_reason_in_md'})


def write_package(folder, pkg, md):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / 'GI_PAKIET.json').write_text(json.dumps(pkg, ensure_ascii=False, indent=1) + '\n', encoding='utf-8')
    (folder / 'GI_PAKIET.md').write_text(md, encoding='utf-8')


class CommandLine(unittest.TestCase):

    def run_main(self, *argv):
        out = io.StringIO()
        self.assertEqual(quality.main(list(argv), out=out), 0)
        lines = out.getvalue().splitlines()
        return json.loads(lines[0])['package_quality'], lines[1:]

    def test_clean_package_prints_one_line_without_warnings(self):
        pkg, md, prev = fresh()
        with TemporaryDirectory() as temp:
            write_package(Path(temp) / 'pakiet', pkg, md)
            (Path(temp) / 'prev.json').write_text(json.dumps(prev, ensure_ascii=False), encoding='utf-8')
            summary, rest = self.run_main('--dir', str(Path(temp) / 'pakiet'), '--previous', str(Path(temp) / 'prev.json'))
        self.assertEqual(rest, [])
        self.assertEqual(summary['status'], 'PASS')
        self.assertEqual(summary['finding_counts'], {})
        self.assertEqual((summary['edition_date'], summary['gi_generation']), ('2026-12-17', 1867))
        self.assertTrue(summary['comparison_verified'])
        self.assertEqual(set(summary), {'edition_date', 'gi_generation', 'status', 'finding_counts', 'sizes', 'links',
                                        'countries_checked', 'comparison_verified'})

    def test_findings_are_counts_only_because_the_log_is_public(self):
        pkg, md, prev = fresh()
        for e in pkg['events']:
            e['draft_sentence'] = e['draft_sentence'].rstrip('.') + ' 2026 r..'
        pkg['dates_ahead'].append(dict(pkg['dates_ahead'][-1]))
        pkg['cases'][0]['draft']['links'].append(pkg['cases'][0]['draft']['links'][0])
        md = handoff.render(pkg)               # jak generator: Markdown z tego samego pakietu (#47)
        with TemporaryDirectory() as temp:
            write_package(Path(temp), pkg, md)
            out = io.StringIO()
            self.assertEqual(quality.main(['--dir', temp], out=out), 0)
        text = out.getvalue()
        summary = json.loads(text.splitlines()[0])['package_quality']
        self.assertEqual(summary['finding_counts'], {'event_sentence_double_period': 5, 'dates_ahead_duplicate_record': 1,
                                                     'case_duplicate_links': 1})
        self.assertIn('::warning::Jakość pakietu 2026-12-17: event_sentence_double_period × 5', text)
        self.assertEqual(text.count('::warning::'), 3)
        private = ([c['case_id'] for c in pkg['cases']] + [c['title'] for c in pkg['cases']]
                   + [e['canonical_id'] for e in pkg['events']] + [r['series_id'] for r in pkg['statistics']['releases']]
                   + ['https://', 'example.test', 'Sejm', 'Fed'])
        for value in private:
            self.assertNotIn(value, text)

    def test_previous_file_missing_or_empty_is_ignored(self):
        pkg, md, _ = fresh()
        with TemporaryDirectory() as temp:
            write_package(Path(temp) / 'pakiet', pkg, md)
            (Path(temp) / 'empty.json').write_bytes(b'')
            for previous in ('missing.json', 'empty.json'):
                with self.subTest(previous):
                    summary, rest = self.run_main('--dir', str(Path(temp) / 'pakiet'), '--previous', str(Path(temp) / previous))
                    self.assertEqual((summary['status'], summary['comparison_verified'], rest), ('PASS', None, []))

    def test_any_error_is_reported_by_type_and_never_fails_the_delivery(self):
        with TemporaryDirectory() as temp:
            out = io.StringIO()
            self.assertEqual(quality.main(['--dir', str(Path(temp) / 'brak')], out=out), 0)
            self.assertEqual(json.loads(out.getvalue().splitlines()[0]), {'package_quality': {'error': 'FileNotFoundError'}})
            self.assertIn('::warning::Samokontrola pakietu nie wykonała sprawdzenia: FileNotFoundError', out.getvalue())
            (Path(temp) / 'GI_PAKIET.json').write_text('{"nie":', encoding='utf-8')
            (Path(temp) / 'GI_PAKIET.md').write_text('', encoding='utf-8')
            out = io.StringIO()
            self.assertEqual(quality.main(['--dir', temp], out=out), 0)
            self.assertEqual(json.loads(out.getvalue().splitlines()[0]), {'package_quality': {'error': 'JSONDecodeError'}})
            (Path(temp) / 'GI_PAKIET.json').write_text('{"cases": []}', encoding='utf-8')
            out = io.StringIO()
            self.assertEqual(quality.main(['--dir', temp], out=out), 0)
            self.assertEqual(json.loads(out.getvalue().splitlines()[0]), {'package_quality': {'error': 'KeyError'}})

    def test_independent_https_rule_matches_the_portal_contract(self):
        samples = ['https://example.test/a', 'http://example.test/a', 'https://', 'https://user:pw@example.test/', 'https://example.test:99999/',
                   'https://exa mple.test/', 'https://example.test/\\x', 'ftp://example.test/', '', None, 7, 'https://' + 'a' * 800,
                   'https://example.test/' + 'a' * 700, 'HTTPS://example.test/', 'https://[::1]/', 'https://example.test/\x7f']
        for value in samples:
            with self.subTest(value=value):
                self.assertEqual(bool(_https(value)), quality.https_ok(value))


class Workflow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import yaml
        flow = yaml.safe_load((ROOT / '.github' / 'workflows' / 'gi-drive-daily.yml').read_text(encoding='utf-8'))
        cls.steps = flow['jobs']['drive']['steps']
        cls.names = [step.get('name') for step in cls.steps]

    def step(self, prefix):
        return next(step for step in self.steps if str(step.get('name') or '').startswith(prefix))

    def test_self_check_runs_last_after_a_built_package_and_never_blocks(self):
        check = self.step(watch.QUALITY_STEP)
        delivery = self.step('Odbierz bazę i dostarcz pakiet redakcyjny')
        self.assertEqual(self.names.index(check['name']), len(self.steps) - 1)
        self.assertEqual(self.names.index(delivery['name']), len(self.steps) - 2)
        self.assertEqual(check['if'], delivery['if'])          # tylko gdy ten przebieg zbudował pakiet (domyślnie także po sukcesie)
        self.assertIs(check['continue-on-error'], True)
        self.assertLessEqual(check['timeout-minutes'], 2)
        self.assertNotIn('env', check)                          # bez sekretów: pakiet jest już na dysku runnera
        self.assertNotIn('secrets.', json.dumps(check))
        self.assertEqual([name for name in self.names if str(name or '').startswith(watch.QUALITY_STEP)], [check['name']])

    def test_self_check_reads_the_same_package_and_previous_file_as_the_delivery(self):
        check, delivery = self.step(watch.QUALITY_STEP)['run'], self.step('Odbierz bazę i dostarcz pakiet redakcyjny')['run']
        self.assertIn('python tools/gi_package_quality.py --dir "$RUNNER_TEMP/gi-drive-package"', check)
        self.assertIn('--out "$RUNNER_TEMP/gi-drive-package"', delivery)
        self.assertIn('--package "$RUNNER_TEMP/gi-drive-package"', delivery)
        self.assertIn('--previous "$RUNNER_TEMP/gi-previous/GI_PAKIET.json"', check)
        self.assertIn('--fetch-previous "$RUNNER_TEMP/gi-previous/GI_PAKIET.json"', delivery)

    def test_tool_changes_run_the_delivery_tests(self):
        import yaml
        flow = yaml.safe_load((ROOT / '.github' / 'workflows' / 'gi-drive-tests.yml').read_text(encoding='utf-8'))
        triggers = flow.get('on') or flow.get(True)
        for event in ('push', 'pull_request'):
            self.assertIn('tools/gi_package_quality.py', triggers[event]['paths'])


# --- alarm PACKAGE_QUALITY (tools/gi_dispatcher_watch.py)

NOW = datetime(2026, 12, 20, 3, 0, tzinfo=timezone.utc)


def z(stamp):
    return stamp.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')


def run(run_id, hours_ago, conclusion='success', status='completed', event='schedule'):
    return {'id': run_id, 'event': event, 'status': status, 'conclusion': conclusion, 'created_at': z(NOW - timedelta(hours=hours_ago))}


def drive(job_id, check='skipped', delivery='skipped', conclusion='success'):
    return {'id': job_id, 'name': 'drive', 'conclusion': conclusion,
            'steps': [{'name': 'Potwierdź gotowy pakiet GI', 'conclusion': 'success'},
                      {'name': 'Odbierz bazę i dostarcz pakiet redakcyjny', 'conclusion': delivery},
                      {'name': 'Samokontrola jakości pakietu (raport po dostawie)', 'conclusion': check}]}


def log_of(summary):
    """Log joba drive jak z API: znacznik czasu przed każdym wierszem, inne kroki przed i po."""
    return ('2026-12-19T19:52:10.1234567Z ##[group]Run python tools/gi_package_quality.py --dir "$RUNNER_TEMP/gi-drive-package"\n'
            '2026-12-19T19:52:11.2345678Z {"status": "DELIVERED"}\n'
            f'2026-12-19T19:52:12.3456789Z {json.dumps({"package_quality": summary}, ensure_ascii=False)}\n'
            '2026-12-19T19:52:13.0000000Z Post job cleanup.\n')


CLEAN = {'edition_date': '2026-12-19', 'gi_generation': 1900, 'status': 'PASS', 'finding_counts': {}}
DIRTY = {'edition_date': '2026-12-19', 'gi_generation': 1900, 'status': 'FINDINGS',
         'finding_counts': {'event_sentence_double_period': 20, 'stat_sentence_label': 3}}


class FakeGitHub:
    def __init__(self, delivery=(), jobs=None, logs=None, open_issues=None, broken=()):
        self._delivery, self._jobs, self._logs = list(delivery), jobs or {}, logs or {}
        self._open = open_issues or {}
        self.broken = set(broken)
        self.calls = []

    def runs(self):
        self.calls.append(('runs',))
        return []

    def delivery_runs(self, since, until):
        self.calls.append(('delivery_runs', since, until))
        return self._delivery            # bez filtrowania: kod nie może polegać na filtrze API

    def jobs(self, run_id):
        self.calls.append(('jobs', run_id))
        return self._jobs.get(run_id, [])

    def job_log(self, job_id):
        self.calls.append(('job_log', job_id))
        if 'log' in self.broken:
            raise OSError('log')
        return self._logs.get(job_id, '')

    def open_alarm(self, title=watch.TITLE):
        self.calls.append(('open_alarm', title))
        return self._open.get(title)

    def create(self, body, title=watch.TITLE):
        self.calls.append(('create', title, body))

    def update(self, number, body):
        self.calls.append(('update', number, body))

    def resolve(self, number, text):
        self.calls.append(('resolve', number, text))


class QualitySummary(unittest.TestCase):
    def test_last_valid_line_is_used(self):
        text = log_of(DIRTY) + log_of(CLEAN) + '2026-12-19T19:52:14Z {"package_quality": nie-json\n'
        self.assertEqual(watch.quality_summary(text), CLEAN)
        self.assertIsNone(watch.quality_summary('2026-12-19T19:52:14Z {"status": "DELIVERED"}\n'))
        self.assertIsNone(watch.quality_summary('2026-12-19T19:52:14Z {"package_quality": 5}\n'))

    def test_round_trip_with_the_tool_output(self):
        pkg, md, prev = fresh()
        pkg['cases'][0]['draft']['links'].append(pkg['cases'][0]['draft']['links'][0])
        with TemporaryDirectory() as temp:
            write_package(Path(temp), pkg, md)
            out = io.StringIO()
            quality.main(['--dir', temp], out=out)
        logged = ''.join(f'2026-12-19T19:52:{i:02d}.0000000Z {line}\n' for i, line in enumerate(out.getvalue().splitlines()))
        summary = watch.quality_summary(logged)
        self.assertEqual(summary, json.loads(out.getvalue().splitlines()[0])['package_quality'])
        self.assertEqual(summary['finding_counts'], {'case_duplicate_links': 1})


class EvaluateQuality(unittest.TestCase):
    def test_findings_raise_package_quality_with_counts_only(self):
        gh = FakeGitHub([run(10, 7)], {10: [drive(100, check='success', delivery='success')]}, {100: log_of(DIRTY)})
        state = watch.evaluate_quality(gh, NOW)
        self.assertEqual((state['checked'], state['run'], state['edition'], state['generation']), (True, 10, '2026-12-19', 1900))
        self.assertEqual([a['code'] for a in state['alarms']], ['PACKAGE_QUALITY'])
        self.assertIn('event_sentence_double_period × 20, stat_sentence_label × 3', state['alarms'][0]['detail'])
        body = watch.quality_issue_body(state)
        self.assertIn('PACKAGE_QUALITY', body)
        self.assertIn('nie ręczna poprawka wydania', body)

    def test_clean_package_resolves_the_open_issue(self):
        gh = FakeGitHub([run(10, 7)], {10: [drive(100, check='success', delivery='success')]}, {100: log_of(CLEAN)},
                        {watch.QUALITY_TITLE: {'number': 44}})
        state = watch.evaluate_quality(gh, NOW)
        self.assertEqual((state['checked'], state['alarms'], state['finding_counts']), (True, [], {}))
        self.assertEqual(watch.act(state, gh, title=watch.QUALITY_TITLE), 'resolved')
        text = [c for c in gh.calls if c[0] == 'resolve'][0][2]
        self.assertIn('Pakiet wydania 2026-12-19 bez znalezisk', text)
        self.assertIn('generacja 1900', text)

    def test_confirmation_only_runs_are_passed_over_like_on_18_and_19_december(self):
        # Rzeczywisty układ: przebieg budujący pakiet był 7. od końca już o 02:00 UTC (po nim 2 z cykli i 4 z harmonogramu).
        later = [run(20 + i, hours) for i, hours in enumerate((0.9, 2.4, 3.3, 3.8, 6.7, 6.9))]
        runs = later + [run(10, 7.1, event='workflow_run'), run(9, 7.6, event='workflow_run'), run(8, 7.9, event='workflow_run')]
        runs += [run(1000 + i, 1 + i * 0.25, conclusion='skipped', event='workflow_run') for i in range(80)]
        jobs = {item['id']: [drive(item['id'] * 10)] for item in runs}
        jobs[10] = [drive(100, check='success', delivery='success')]
        gh = FakeGitHub(runs, jobs, {100: log_of(DIRTY)})
        state = watch.evaluate_quality(gh, NOW)
        self.assertEqual((state['checked'], state['run']), (True, 10))
        consulted = [c[1] for c in gh.calls if c[0] == 'jobs']
        self.assertEqual(consulted, [20, 21, 22, 23, 24, 25, 10])          # najnowsze najpierw, pominięte bez zapytań
        self.assertEqual([c for c in gh.calls if c[0] == 'job_log'], [('job_log', 100)])
        self.assertGreaterEqual(watch.MAX_QUALITY_LOOKUPS, 14)               # 14 niepominiętych przebiegów w 30 h (18–19 XII)

    def test_newest_built_package_wins(self):
        runs = [run(11, 2), run(10, 26)]
        jobs = {11: [drive(110, check='success', delivery='success')], 10: [drive(100, check='success', delivery='success')]}
        gh = FakeGitHub(runs, jobs, {110: log_of(CLEAN), 100: log_of(DIRTY)})
        state = watch.evaluate_quality(gh, NOW)
        self.assertEqual((state['run'], state['alarms']), (11, []))

    def test_runs_outside_30_hours_unfinished_or_skipped_are_not_evidence(self):
        jobs = {i: [drive(i * 10, check='success', delivery='success')] for i in (1, 2, 3)}
        gh = FakeGitHub([run(1, 31), run(2, 1, status='in_progress', conclusion=None), run(3, 1, conclusion='skipped')], jobs,
                        {10: log_of(DIRTY), 20: log_of(DIRTY), 30: log_of(DIRTY)}, {watch.QUALITY_TITLE: {'number': 44}})
        state = watch.evaluate_quality(gh, NOW)
        self.assertEqual((state['checked'], state['alarms']), (False, []))
        self.assertFalse([c for c in gh.calls if c[0] in ('jobs', 'job_log')])

    def test_missing_or_failed_result_is_unchecked_not_clean(self):
        for log, reason in (('', 'brak wiersza wyniku'), (log_of({'error': 'KeyError'}), 'błąd KeyError')):
            with self.subTest(reason):
                gh = FakeGitHub([run(10, 7)], {10: [drive(100, check='failure', delivery='success')]}, {100: log})
                state = watch.evaluate_quality(gh, NOW)
                self.assertTrue(state['checked'])
                self.assertEqual([a['code'] for a in state['alarms']], ['PACKAGE_QUALITY_UNCHECKED'])
                self.assertIn(reason, state['alarms'][0]['detail'])

    def test_lookup_limit_bounds_api_calls(self):
        runs = [run(100 + i, 0.1 + i * 0.01) for i in range(watch.MAX_QUALITY_LOOKUPS + 5)]
        jobs = {item['id']: [drive(item['id'] * 10)] for item in runs}
        jobs[runs[-1]['id']] = [drive(9990, check='success', delivery='success')]
        gh = FakeGitHub(runs, jobs, {9990: log_of(DIRTY)}, {watch.QUALITY_TITLE: {'number': 44}})
        state = watch.evaluate_quality(gh, NOW)
        self.assertFalse(state['checked'])
        self.assertEqual(len([c for c in gh.calls if c[0] == 'jobs']), watch.MAX_QUALITY_LOOKUPS)


class Main(unittest.TestCase):
    def run_main(self, gh, first='2026-12-09'):
        out = io.StringIO()
        with mock.patch.dict(os.environ, {'GI_DRIVE_FIRST_CLOUD_EDITION': first}):
            os.environ.pop('GITHUB_STEP_SUMMARY', None)
            self.assertEqual(watch.main([], now=NOW, github=gh, out=out), 0)
        return out.getvalue()

    def quality_line(self, text):
        return next(json.loads(line)['quality'] for line in text.splitlines() if line.startswith('{"quality"'))

    def test_findings_open_one_issue_with_its_own_title(self):
        gh = FakeGitHub([run(10, 7)], {10: [drive(100, check='success', delivery='success')]}, {100: log_of(DIRTY)})
        text = self.run_main(gh)
        self.assertEqual(self.quality_line(text)['action'], 'opened')
        self.assertIn('::warning::PACKAGE_QUALITY: pakiet wydania 2026-12-19', text)
        created = [c for c in gh.calls if c[0] == 'create' and c[1] == watch.QUALITY_TITLE]
        self.assertEqual(len(created), 1)
        self.assertEqual(len({watch.TITLE, watch.DELIVERY_TITLE, watch.STORAGE_TITLE, watch.QUALITY_TITLE}), 4)

    def test_no_result_never_closes_an_open_issue(self):
        gh = FakeGitHub([run(10, 7)], {10: [drive(100)]}, {}, {watch.QUALITY_TITLE: {'number': 44}})
        quality_state = self.quality_line(self.run_main(gh))
        self.assertEqual((quality_state['checked'], quality_state['action']), (False, 'none'))
        self.assertFalse([c for c in gh.calls if c[0] == 'resolve' and c[1] == 44])

    def test_disabled_delivery_means_no_quality_check(self):
        gh = FakeGitHub([run(10, 7)], {10: [drive(100, check='success', delivery='success')]}, {100: log_of(DIRTY)})
        text = self.run_main(gh, first='')
        self.assertNotIn('"quality"', text)
        self.assertNotIn(('open_alarm', watch.QUALITY_TITLE), gh.calls)
        self.assertFalse([c for c in gh.calls if c[0] == 'job_log'])

    def test_error_in_the_quality_check_is_contained(self):
        gh = FakeGitHub([run(10, 7)], {10: [drive(100, check='success', delivery='success')]}, {}, broken={'log'})
        text = self.run_main(gh)
        self.assertIn('::warning::Alarm jakości pakietu nie wykonał sprawdzenia: OSError', text)
        self.assertIn('"quality_error": "OSError"', text)
        self.assertIn('"delivery"', text)                  # pozostałe sekcje działają


if __name__ == '__main__':
    unittest.main()
