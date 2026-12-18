"""Zmiana samego oznaczenia u źródła nie jest korektą wartości.

Pakiet z 18 XII 2026: 13 z 416 „korekt danych” brzmiało „5.1 → 5.1” (HICP 2026-11 krajów strefy euro: wartość wstępna 'p'
z szybkiego szacunku stała się ostateczna bez zmiany liczby). put_observation słusznie zapisuje nową flagę jako rewizję, ale
szczegół zmiany niesie tylko teksty wartości, więc pakiet dla redakcji i brief nie odróżniały zmiany oznaczenia od korekty:
brief drukował „2026-11: 5.1 → 5.1” w „korektach u źródła” i oznaczał serię „KOREKTA w oknie”. Flagi czytamy z zachowanych
rewizji (r-1, r), więc wyjaśnione są też zmiany zapisane przed poprawką. Testy pakietu i briefu padają na kodzie sprzed niej.
"""
from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tools'))
from gi_sources.briefing import build_brief, render_markdown as render_brief  # noqa: E402
from gi_sources.newsroom import build_feed, render_markdown as render_feed  # noqa: E402
from gi_sources.store import Observation, Series, SourceStore  # noqa: E402
import gi_editorial_handoff  # noqa: E402

SOURCE = 'fixture-source'
BEFORE = '2026-12-03T10:00:00Z'        # szybki szacunek (wstępny) tydzień wcześniej
IN_WINDOW = '2026-12-18T10:00:00Z'     # wartości ostateczne: 11:00 w Warszawie, w oknie wydania 18 XII
SINCE = '2026-12-17T19:45:00Z'
NOW = datetime.fromisoformat('2026-12-18T19:50:00+00:00')


def observe(store, sid, period, value, flag, when):
    store.put_series(Series(series_id=sid, source_id=SOURCE, source_series_key=sid, name='Inflacja HICP r/r — ' + sid[-2:],
                            unit='% r/r', frequency='M', geo=sid[-2:], measure='YOY_CHANGE_PCT',
                            source_url='https://example.test/hicp', metadata={}),
                     now=when, parser_version='t', rights_ref='fixture')
    return store.put_observation(Observation(series_id=sid, period=period, period_start=period + '-01', period_end=period + '-28',
                                             value_text=value, response_sha256='b' * 64, status_flag=flag), run_id='r-' + when, now=when)


class StatusFlagRevisions(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = SourceStore(Path(self.temp.name) / 'gi.sqlite', data_nature='TEST_FIXTURE')
        self.addCleanup(self.store.close)
        for sid, flash, final in (('fx:hicp:BE', '5.1', '5.1'), ('fx:hicp:FR', '3.2', '3.1')):
            observe(self.store, sid, '2026-10', '3.0', None, BEFORE)
            self.assertEqual(observe(self.store, sid, '2026-11', flash, 'p', BEFORE), 'NEW')
            self.assertEqual(observe(self.store, sid, '2026-11', final, None, IN_WINDOW), 'REVISED')

    def test_kept_revisions_tell_which_flag_changed(self):
        self.assertEqual(self.store.revision_flags('fx:hicp:BE', '2026-11', 2), ('p', None))
        self.assertEqual(self.store.revision_flags('fx:hicp:BE', '2026-11', 1), (None, None))
        self.assertEqual(self.store.revision_flags('fx:hicp:BE', '2026-11', None), (None, None))

    def test_package_for_the_newsroom_says_the_value_did_not_change(self):
        feed = build_feed(self.store, {}, edition=date(2026, 12, 18), now=NOW)
        rows = {r['series_id']: r for r in feed['statistics']['revisions_not_news']}
        be, fr = rows['fx:hicp:BE'], rows['fx:hicp:FR']
        self.assertEqual((be['before'], be['after'], be['status_before'], be['status_after'], be['value_changed']), ('5.1', '5.1', 'p', None, False))
        self.assertEqual((fr['status_before'], fr['value_changed']), ('p', True))
        note = '(w tym 1 to tylko zmiana oznaczenia u źródła, wartość bez zmian)'
        self.assertIn('Korekty danych historycznych (nie są wiadomościami): 2 ' + note, render_feed(feed))
        # wejście redakcji (gazeta) niesie te pola i ten sam licznik
        built = gi_editorial_handoff.build(feed, {SOURCE: {'public': True, 'attribution': 'CC BY fixture'}}, {SOURCE})
        kept = {r['series_id']: r for r in built['statistics']['revisions_not_news']}
        self.assertEqual((kept['fx:hicp:BE']['status_before'], kept['fx:hicp:BE']['value_changed']), ('p', False))
        self.assertIn('Korekty danych historycznych (nie są wiadomościami): 2 ' + note + '. Uzupełnione starsze okresy: 0.',
                      gi_editorial_handoff.render(built))

    def test_brief_does_not_call_a_flag_change_a_correction(self):
        brief = build_brief(self.store, {}, since=SINCE, now=NOW)
        corrections = {c['canonical_id']: c for c in brief['corrections_since_previous_edition']}
        self.assertEqual((corrections['fx:hicp:BE']['value_unchanged'], corrections['fx:hicp:FR']['value_unchanged']), (True, False))
        indicators = {i['series_id']: i for i in brief['indicators']}
        self.assertNotIn('fx:hicp:BE', indicators)                     # bez korekty i nie nagłówkowa: tylko w liczniku
        self.assertTrue(indicators['fx:hicp:FR']['corrected_in_window'])
        text = render_brief(brief)
        self.assertNotIn('5.1 → 5.1', text)
        self.assertIn('Inflacja HICP r/r — BE — 2026-11: wartość bez zmian (5.1); 2026-11 — oznaczenie źródła: wstępna → bez oznaczenia', text)
        self.assertIn('Inflacja HICP r/r — FR — 2026-11: 3.2 → 3.1', text)


if __name__ == '__main__':
    unittest.main()
