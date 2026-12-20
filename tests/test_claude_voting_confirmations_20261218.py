"""Pakiet redakcyjny GI: zdanie o głosowaniu bez „projektu. — za”, potwierdzenia liczone raz na źródło.

Pakiet z 18 XII 2026 (generacja 1837): 17 ze 124 zdań o głosowaniach Sejmu miało kropkę przed myślnikiem w środku zdania
(„… — głosowanie nad całością projektu. — za 419, przeciw 0, wstrzymało się 8.”), bo temat głosowania ze źródła kończy się
kropką. Potwierdzenia z innych źródeł (SAME_EVENT_AS) były liczone w pętli po zdarzeniach, a lista zdarzeń ma ten sam rekord
dwa razy, gdy w oknie jest NOWY i POPRAWIONY — jedno potwierdzenie liczyło się podwójnie; kilku kandydatów z jednego źródła
liczyło się jako kilka źródeł, a powód brzmiał „potwierdzone przez 1 inne źródło/źródła”.
"""
from contextlib import closing
from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from gi_sources.adapter import Rights, SchedulePolicy, SourceAdapter
from gi_sources.newsroom import _sentence, build_feed
from gi_sources.store import Link, Record, SourceStore

NOW = datetime.fromisoformat('2026-12-17T19:54:00+00:00')


class VotingSentenceTests(unittest.TestCase):
    def vote(self, title):
        return _sentence({'record_type': 'sejm_voting', 'title': title, 'payload': {'yes': 419, 'no': 0, 'abstain': 8}})

    def test_topic_ending_with_period_is_one_sentence_and_the_result_another(self):
        sentence = self.vote('Pkt. 8 Sprawozdanie Komisji (druki nr 2697, 3440) — głosowanie nad całością projektu.')
        self.assertEqual(sentence, 'Sejm głosował: Pkt. 8 Sprawozdanie Komisji (druki nr 2697, 3440) — głosowanie nad całością projektu. '
                                   'Wynik: za 419, przeciw 0, wstrzymało się 8.')
        self.assertNotIn('. —', sentence)

    def test_topic_without_period_and_abbreviation_at_the_end(self):
        self.assertEqual(self.vote('Pkt. 3 Wniosek — głosowanie nad przyjęciem wniosku z druku 3506'),
                         'Sejm głosował: Pkt. 3 Wniosek — głosowanie nad przyjęciem wniosku z druku 3506. Wynik: za 419, przeciw 0, wstrzymało się 8.')
        self.assertEqual(self.vote('Pkt. 4 Uchwała z dnia 10 grudnia 2026 r.'),
                         'Sejm głosował: Pkt. 4 Uchwała z dnia 10 grudnia 2026 r. Wynik: za 419, przeciw 0, wstrzymało się 8.')


def quake(canonical_id, source_id, mag=4.0):
    return Record(canonical_id, 'earthquake', source_id, canonical_id.rsplit(':', 1)[1], {'mag': mag, 'lat': 50.0, 'lon': 20.0},
                  'a' * 64, title='Trzęsienie ' + canonical_id, occurred_at='2026-12-17T09:00:00Z', status='FELT')


def source(source_id):
    """Niezależne źródło z kompletem dowodów (V51 GI-062: potwierdzenie liczy się tylko od sprawdzonego rekordu)."""
    return type('Fixture', (SourceAdapter,), {
        'source_id': source_id, 'title': source_id, 'allowed_hosts': (source_id + '.example.gov.pl',),
        'rights': Rights('fixture', source_id, 'https://example.gov.pl/terms', 'ALLOW'),
        'schedule': SchedulePolicy(interval_seconds=900, freshness_seconds=86400)})()


ADAPTERS = {source_id: source(source_id) for source_id in ('src-a', 'src-b', 'src-c')}


class ConfirmationTests(unittest.TestCase):
    def feed(self, links):
        with TemporaryDirectory() as temp, closing(SourceStore(Path(temp) / 'gi.sqlite', data_nature='TEST_FIXTURE')) as store:
            put = lambda record, at: store.put_record(record, run_id='fixture', now=at, parser_version='1', rights_ref='fixture')
            for source_id in ADAPTERS:
                store.ensure_source(source_id, 900)
                store.update_state_after_run(source_id, status='OK', now='2026-12-17T19:00:00Z', success=True, changed=True,
                                             next_due_at='2026-12-17T19:15:00Z', backoff_until=None)
                store.record_fetch(run_id='fixture', source_id=source_id, url='https://%s.example.gov.pl/' % source_id,
                                   requested_at='2026-12-17T09:30:00Z', attempt=1, status=200, outcome='OK', byte_length=1,
                                   elapsed_ms=1, response_sha256='a' * 64, etag=None, last_modified=None)
            put(quake('q:a:1', 'src-a'), '2026-12-17T10:00:00Z')
            put(quake('q:a:1', 'src-a', mag=4.2), '2026-12-17T11:00:00Z')          # ten sam rekord: NOWY i POPRAWIONY w oknie
            for record in (quake('q:b:1', 'src-b'), quake('q:b:2', 'src-b'), quake('q:c:1', 'src-c')):
                put(record, '2026-12-17T10:30:00Z')
            for source, target in links:
                store.put_link(Link(source, 'SAME_EVENT_AS', target, {'rule': 'fixture'}, status='CANDIDATE_BY_PROXIMITY'),
                               source_id='fixture', now='2026-12-17T10:30:00Z')
            return build_feed(store, ADAPTERS, edition=date(2026, 12, 17), now=NOW)

    def reasons(self, feed, canonical_id):
        found = [e for e in feed['events'] if e['canonical_id'] == canonical_id]
        self.assertTrue(found, canonical_id)
        return found

    def test_new_and_revised_record_counts_each_confirming_source_once(self):
        feed = self.feed([('q:b:1', 'q:a:1'), ('q:b:2', 'q:a:1'), ('q:c:1', 'q:a:1')])
        events = self.reasons(feed, 'q:a:1')
        self.assertEqual(len(events), 2)                                          # NOWY i POPRAWIONY zostają osobno
        for event in events:
            self.assertEqual(event['verification']['confirmations'], 2)          # src-b (dwa kandydaty) i src-c
            self.assertIn('+1 potwierdzone przez 2 inne źródła', event['importance_reasons'])
        for event in self.reasons(feed, 'q:b:1') + self.reasons(feed, 'q:c:1'):
            self.assertEqual(event['verification']['confirmations'], 1)
            self.assertIn('+1 potwierdzone przez 1 inne źródło', event['importance_reasons'])

    def test_no_link_means_no_confirmation_reason(self):
        for event in self.reasons(self.feed([]), 'q:a:1'):
            self.assertEqual(event['verification']['confirmations'], 0)
            self.assertFalse([r for r in event['importance_reasons'] if 'potwierdzone' in r])


if __name__ == '__main__':
    unittest.main()
