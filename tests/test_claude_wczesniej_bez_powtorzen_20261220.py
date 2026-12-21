"""„Wcześniej w tej sprawie” (cases[].related_earlier): jeden wpis na rekord.

Proces Sejmu i jego druk są połączone w obu kierunkach (proces → druk INITIATED_BY_PRINT, druk → proces PART_OF_PROCESS;
214 takich par w magazynie gen1739). Zapytanie DISTINCT po (rekord, relacja) dawało ten sam druk dwa razy: dostarczony
pakiet 18 XII — 15 z 25 spraw z historią (np. gi-case:sejm:10:process:3371: druk 3371 dwukrotnie), 17 XII — 12 z 19.
Powtórzenie zajmowało miejsce na liście (MD pokazuje 4 pierwsze): w sprawie 3087 wypadało głosowanie Sejmu 70/49.
Poprawka: jeden wpis na rekord, relacja w stałej kolejności CASE_RELATIONS (niezależnie od kolejności wierszy SQLite).
"""
from contextlib import closing
from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from gi_sources.newsroom import build_feed, render_markdown
from gi_sources.store import Link, Record, SourceStore
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_claude_v51_newsroom_20261220 import source  # noqa: E402

SOURCE = 'fixture-source'
# GI-I07: rekordy źródła bez adaptera nie dają treści sprawy (brak praw = nie pokazujemy) — fixture ma prawo ALLOW
ADAPTERS = {SOURCE: source(SOURCE)}
START = '2026-12-01T19:45:00Z'


class EarlierWithoutRepeatsTests(unittest.TestCase):
    def feed(self, links):
        process, print_, report, voting, today = ('sejm:10:process:3087', 'sejm:10:print:3087', 'sejm:10:print:3373',
                                                  'sejm:10:voting:70:49', 'sejm:10:print:3520')
        records = (
            Record(process, 'sejm_process', SOURCE, '3087', {}, 'a' * 64, title='Proces 3087', published_at='2026-09-15T08:00:00Z'),
            Record(print_, 'sejm_print', SOURCE, '3087', {}, 'b' * 64, title='Druk 3087', published_at='2026-09-15T09:00:00Z'),
            Record(report, 'sejm_print', SOURCE, '3373', {}, 'c' * 64, title='Sprawozdanie 3373', published_at='2026-11-18T09:00:00Z'),
            Record(voting, 'sejm_voting', SOURCE, '70:49', {'yes': 300, 'no': 100, 'abstain': 10}, 'd' * 64,
                   title='Głosowanie nad całością', occurred_at='2026-12-01T18:09:17Z'),
            Record(today, 'sejm_print', SOURCE, '3520', {}, 'e' * 64, title='Druk dzisiejszy', published_at='2026-12-02T10:00:00Z'),
        )
        with TemporaryDirectory() as temp, closing(SourceStore(Path(temp) / 'gi.sqlite', data_nature='TEST_FIXTURE')) as store:
            for record in records:
                store.put_record(record, run_id='fixture', now=record.published_at or record.occurred_at, parser_version='1',
                                 rights_ref='fixture')
            for from_id, relation, to_id in links(process, print_, report, voting, today):
                store.put_link(Link(from_id, relation, to_id, {}), source_id=SOURCE, now='2026-12-01T00:00:00Z')
            feed = build_feed(store, ADAPTERS, edition=date(2026, 12, 2), now=datetime.fromisoformat('2026-12-03T08:00:00Z'),
                              since_at=datetime.fromisoformat(START))
        return next(case for case in feed['cases'] if today in case['items']), feed

    @staticmethod
    def both_directions(process, print_, report, voting, today):
        return ((process, 'INITIATED_BY_PRINT', print_), (print_, 'PART_OF_PROCESS', process),
                (report, 'PART_OF_PROCESS', process), (process, 'DECIDED_IN_VOTING', voting), (today, 'PART_OF_PROCESS', process))

    def test_record_linked_both_ways_is_listed_once(self):
        case, _ = self.feed(self.both_directions)
        ids = [entry['id'] for entry in case['related_earlier']]
        self.assertEqual(ids, ['sejm:10:print:3087', 'sejm:10:print:3373', 'sejm:10:voting:70:49'])
        self.assertEqual(case['related_earlier'][0]['relation'], 'INITIATED_BY_PRINT')   # stała kolejność CASE_RELATIONS

    def test_relation_choice_does_not_depend_on_link_order(self):
        reversed_links = lambda *ids: tuple(reversed(self.both_directions(*ids)))   # noqa: E731
        first, _ = self.feed(self.both_directions)
        second, _ = self.feed(reversed_links)
        self.assertEqual(first['related_earlier'], second['related_earlier'])

    def test_markdown_line_names_each_earlier_record_once(self):
        case, feed = self.feed(self.both_directions)
        feed['edition_plan']['ekspres_candidates'] = [case['case_id']]
        line = next(line for line in render_markdown(feed).splitlines() if line.startswith('- *Wcześniej w tej sprawie:*'))
        self.assertEqual(line.count('Druk 3087'), 1)
        self.assertIn('Głosowanie nad całością', line)


if __name__ == '__main__':
    unittest.main()
