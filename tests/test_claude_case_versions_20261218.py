"""Sprawa w pakiecie redakcyjnym liczy każdy rekord raz, niezależnie od liczby jego wersji w oknie.

Pakiet z 17 XII 2026 (generacja 1739): wszystkie 8 kandydatów do Ekspresu to akty prawne z ważnością 5, bo wersja
NOWY (3) i POPRAWIONY (3 − 1 = 2) tego samego aktu sumowały się, a każdy fakt i odsyłacz występował dwa razy.
"""
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from gi_sources.newsroom import build_feed
from gi_sources.store import Record, SourceStore

NOW = datetime.fromisoformat('2026-12-17T19:54:00+00:00')
SOURCE = 'fixture-source'


def act(number):
    return Record(f'eli:DU/2026/{number}', 'legal_act', SOURCE, str(number),
                  {'display_address': f'Dz.U. 2026 poz. {number}', 'entry_into_force': '2027-01-01'}, 'a' * 64,
                  title=f'Rozporządzenie {number}', document_url=f'https://example.test/{number}', published_at='2026-12-17')


class CaseVersionsTests(unittest.TestCase):
    def test_new_and_revised_versions_of_one_act_count_once(self):
        revised, plain = act(1706), act(1709)
        with TemporaryDirectory() as temp, closing(SourceStore(Path(temp) / 'gi.sqlite', data_nature='TEST_FIXTURE')) as store:
            store.put_record(revised, run_id='fixture', now='2026-12-17T10:37:33Z', parser_version='1', rights_ref='fixture')
            store.put_record(plain, run_id='fixture', now='2026-12-17T10:37:33Z', parser_version='1', rights_ref='fixture')
            store.put_record(replace(revised, payload={**revised.payload, 'position': 2}, response_sha256='b' * 64),
                             run_id='fixture', now='2026-12-17T12:52:34Z', parser_version='1', rights_ref='fixture')
            feed = build_feed(store, {}, edition=date(2026, 12, 17), now=NOW)
        kinds = sorted(e['change_kind'] for e in feed['events'] if e['canonical_id'] == revised.canonical_id)
        self.assertEqual(kinds, ['NEW', 'REVISED'])                    # obie wersje nadal są w zdarzeniach (dziennik zmian)
        cases = {c['case_id']: c for c in feed['cases']}
        twice, once = cases['gi-case:' + revised.canonical_id], cases['gi-case:' + plain.canonical_id]
        self.assertEqual(twice['importance'], once['importance'])        # korekta nie podnosi sprawy w rankingu
        self.assertEqual(twice['items'], [revised.canonical_id])
        self.assertEqual(twice['why']['items_in_window'], 1)
        self.assertEqual(len(twice['draft']['facts']), 1)
        self.assertEqual(twice['draft']['links'], ['https://example.test/1706'])


if __name__ == '__main__':
    unittest.main()
