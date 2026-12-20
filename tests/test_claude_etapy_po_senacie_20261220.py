"""Oś etapów ustawy (gi-legislative-lifecycle/1): praca Sejmu po stanowisku Senatu nie jest pracą przed głosowaniem.

Etap „Praca w komisjach nad stanowiskiem Senatu” ma w API Sejmu typ CommitteeWork, więc trafiał do fazy SEJM_WORK
(„Przebieg prac w Sejmie”): proces 2415 miał SEJM_WORK 2026-12-17, SEJM_VOTE 2026-11-19, SENATE 2026-12-08 — faza
przed głosowaniem z datą po nim. Dotyczyło 43 z 206 procesów w magazynie (14 z 40 w eksporcie portalu 17 XII).
Rozpatrzenie stanowiska Senatu (SenatePositionConsideration) było już wyłączone; ten sam etap pod innym typem nie.
"""
import unittest

from gi_sources.lifecycle import build_lifecycle

STAGES_2415 = [
    ('2026-03-26', 'Start', 'Projekt wpłynął do Sejmu'),
    ('2026-04-02', 'Opinion', 'Opinia organizacji samorządowej'),
    ('2026-04-27', 'ReadingReferral', 'Skierowano do I czytania w komisjach'),
    ('2026-10-07', 'Reading', 'I czytanie w komisjach'),
    ('2026-10-07', 'CommitteeWork', 'Praca w komisjach po I czytaniu'),
    ('2026-11-19', 'SejmReading', 'II czytanie na posiedzeniu Sejmu'),
    ('2026-11-19', 'SejmReading', 'III czytanie na posiedzeniu Sejmu'),
    ('2026-12-08', 'SenatePosition', 'Stanowisko Senatu'),
    ('2026-12-17', 'CommitteeWork', 'Praca w komisjach nad stanowiskiem Senatu'),
    (None, 'End', 'Uchwalono'),
]


def process(stages):
    return {'canonical_id': 'sejm:10:process:2415', 'document_url': 'https://api.sejm.gov.pl/sejm/term10/prints/2415',
            'payload': {'number': '2415', 'document_type': 'projekt ustawy', 'document_date': '2026-03-26',
                        'stages': [{'date': d, 'type': t, 'name': n, 'depth': 0} for d, t, n in stages]}}


class StagesAfterSenateTests(unittest.TestCase):
    def phases(self, stages):
        return {p['phase']: p for p in build_lifecycle(process(stages))['phases']}

    def test_committee_work_on_senate_position_is_not_sejm_work_before_the_vote(self):
        phases = self.phases(STAGES_2415)
        self.assertEqual(phases['SEJM_WORK']['date'], '2026-11-19')
        self.assertEqual(phases['SEJM_WORK']['evidence']['last_stage'], 'III czytanie na posiedzeniu Sejmu')
        self.assertEqual(phases['SEJM_WORK']['evidence']['stages'], 6)
        self.assertEqual(phases['SEJM_VOTE']['date'], '2026-11-19')

    def test_sejm_stages_after_the_senate_position_stay_visible_in_the_senate_phase(self):
        phases = self.phases(STAGES_2415 + [('2026-12-18', 'SenatePositionConsideration', 'Rozpatrywanie na forum Sejmu stanowiska Senatu')])
        self.assertEqual(phases['SENATE']['date'], '2026-12-08')
        self.assertEqual(phases['SENATE']['evidence']['sejm_after_senate'],
                         [{'name': 'Praca w komisjach nad stanowiskiem Senatu', 'date': '2026-12-17'},
                          {'name': 'Rozpatrywanie na forum Sejmu stanowiska Senatu', 'date': '2026-12-18'}])

    def test_dated_phases_follow_the_axis_order(self):
        dated = [p['date'] for p in build_lifecycle(process(STAGES_2415))['phases'] if p['date']]
        self.assertEqual(dated, sorted(dated))

    def test_process_without_senate_position_is_unchanged(self):
        stages = [s for s in STAGES_2415 if s[0] is None or s[0] < '2026-12-01']
        phases = self.phases(stages)
        self.assertEqual(phases['SEJM_WORK']['date'], '2026-11-19')
        self.assertEqual(phases['SENATE']['state'], 'NOT_REACHED')
        self.assertNotIn('sejm_after_senate', phases['SENATE']['evidence'])


if __name__ == '__main__':
    unittest.main()
