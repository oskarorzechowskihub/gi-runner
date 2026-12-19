"""„Terminy w najbliższych dniach”: lista w GI_PAKIET.json jest pełna, bez cichego limitu 60.

newsroom.build_feed brał do `dates_ahead` tylko 60 najbliższych terminów ogłoszonych albo zmienionych w oknie wydania. Dalsze
ogłoszone posiedzenia (np. plan komisji na tydzień obrad) wypadały z pakietu po cichu i nie wracały w kolejnych wydaniach,
bo termin trafia do pakietu tylko w oknie, w którym rekord zmienił się NOWY albo POPRAWIONY. GI_PAKIET.md pokazuje 30
terminów i pisze „pominięto tu: N z M (pełna lista w GI_PAKIET.json: dates_ahead)” — przy obcięciu M byłoby 60, a zdanie
o pełnej liście nieprawdziwe; samokontrola (md_list_incomplete_without_note) porównuje z długością listy w JSON, więc nie
mogła tego wykryć. Historia kopii bazy (gen1739, okna 20 XI–17 XII 2026): do 50 terminów w jednym oknie (27 XI), czyli
blisko limitu. Pozycja terminu w pakiecie ma ok. 300 B — limit nie chronił rozmiaru.

Poprawka: `dates_ahead` = wszystkie terminy z okna, chronologicznie; MD nadal pokazuje 30 najbliższych z prawdziwą notką.
Bez sieci.
"""
from __future__ import annotations

import sys
import unittest
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tools'))

import gi_editorial_handoff as handoff  # noqa: E402
from gi_sources.newsroom import build_feed  # noqa: E402
from gi_sources.store import Record, SourceStore  # noqa: E402

NOW = datetime.fromisoformat('2026-12-18T19:53:00+00:00')
SOURCE = 'fixture-source'
RIGHTS = {SOURCE: {'public': True, 'attribution': 'Fixture'}}
COUNT = 75


def committee_sitting(n: int) -> Record:
    day = (date(2027, 1, 7) + timedelta(days=n // 10)).isoformat()
    return Record(f'sejm:10:committee-sitting:{n}', 'sejm_committee_sitting', SOURCE, str(n), {'committee_code': 'K%02d' % (n % 30)},
                  'a' * 64, title=f'Posiedzenie komisji nr {n}', occurred_at=day, status='PLANNED')


class AllDatesAheadTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = SourceStore(Path(temp.name) / 'gi.sqlite', data_nature='TEST_FIXTURE')
        self.addCleanup(self.store.close)
        for n in range(COUNT):
            self.store.put_record(committee_sitting(n), run_id='a', now='2026-12-18T08:00:00Z', parser_version='1',
                                  rights_ref='fixture')
        self.feed = build_feed(self.store, {}, edition=date(2026, 12, 18), now=NOW)

    def test_feed_keeps_every_date_ahead_announced_in_the_window(self):
        ahead = self.feed['dates_ahead']
        self.assertEqual(len(ahead), COUNT)
        days = [a['occurred_at'] for a in ahead]
        self.assertEqual(days, sorted(days))
        self.assertEqual(len({a['canonical_id'] for a in ahead}), COUNT)

    def test_markdown_note_states_the_true_total(self):
        pkg = handoff.build(self.feed, RIGHTS)
        self.assertEqual(len(pkg['dates_ahead']), COUNT)
        markdown = handoff.render(pkg)
        section = markdown.split('## Terminy w najbliższych dniach', 1)[1].split('\n## ', 1)[0]
        listed = [line for line in section.splitlines() if line.startswith('- 2027-')]
        self.assertEqual(len(listed), handoff.MD_DATES_AHEAD)
        self.assertIn('- … pominięto tu: %d z %d (pełna lista w GI_PAKIET.json: dates_ahead)'
                      % (COUNT - handoff.MD_DATES_AHEAD, COUNT), section)


if __name__ == '__main__':
    unittest.main()
