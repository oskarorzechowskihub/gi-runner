"""Stany źródeł: każdy etap ma własny dowód, a brak pomiaru nie jest sukcesem. Dane zmyślone, bez sieci."""
import csv
import importlib.util
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

SPEC = importlib.util.spec_from_file_location('gi_source_states', Path(__file__).parents[1] / 'tools' / 'gi_source_states.py')
tool = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(tool)


def adapter(projection='ALLOW', domain='economy'):
    return SimpleNamespace(title='Źródło', publisher='Urząd', domain=domain, parser_version='x/1',
                           rights=SimpleNamespace(public_projection=projection, ref='zapis#x'))


def month(ok=1, partial=0, external=0):
    return {'tries': ok + partial + external, 'ok': ok, 'partial': partial, 'external': external, 'own': 0, 'covered': 100.0}


def workspace(tmp_path):
    (tmp_path / 'cykle').mkdir()
    (tmp_path / 'dostawy').mkdir()

    def cycle(hour, ok=None, failed=(), sources=None, code=0, generation=7):
        summary = {'exit': code, 'generation': generation, 'ok': ok or {}, 'failed': {item: 'TIMEOUT' for item in failed}, 'telemetry': {'sources': sources or {}}}
        (tmp_path / 'cykle' / f'{hour}.json').write_text(json.dumps({'started_at': f'2026-12-31T{hour}:00:00Z', 'summary': summary}))

    def delivery(day, events=(), releases=(), ready=True):
        folder = tmp_path / 'dostawy' / day
        folder.mkdir()
        (folder / 'GI_PAKIET.json').write_text(json.dumps({'events': list(events), 'statistics': {'releases': list(releases)}}))
        if ready:
            (folder / 'REDAKCJA_READY.json').write_text('{}')

    def run(adapters, deliveries=True):
        target, table = tmp_path / 'stany.json', tmp_path / 'stany.csv'
        args = ['--cycles', str(tmp_path / 'cykle'), '--json', str(target), '--csv', str(table)]
        assert tool.main(args + (['--deliveries', str(tmp_path / 'dostawy')] if deliveries else []), adapters) == 0
        result = json.loads(target.read_text(encoding='utf-8'))
        assert len(list(csv.reader(table.open(encoding='utf-8-sig'), delimiter=';'))) == 1 + len(adapters)
        return result, {row['source_id']: row for row in result['rows']}
    return SimpleNamespace(cycle=cycle, delivery=delivery, run=run)


def states(row):
    return {key: value['state'] for key, value in row['stages'].items()}


class SourceStates(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def test_daty_etapow_sa_osobne_i_blad_ich_nie_kasuje(self):
        work = workspace(self.folder)
        work.cycle('08', ok={'a': 'OK'}, sources={'a': month()})
        work.cycle('09', ok={'a': 'PARTIAL'}, sources={'a': month(1, 1)}, code=1)
        work.cycle('10', failed=['a'], sources={'a': month(1, 1, 1)}, code=1)
        work.cycle('11', failed=['a'], sources={'a': month(1, 1, 2)}, code=1)
        work.delivery('2026-12-30', events=[{'source_id': 'a', 'geo': 'PL', 'topic': 'x'}])
        work.delivery('2026-12-31', events=[{'source_id': 'a', 'geo': None, 'topic': 'x'}, {'source_id': 'a', 'geo': 'PL', 'topic': 'x'}], ready=False)
        result, rows = work.run({'a': adapter()})
        stages = rows['a']['stages']
        assert [stages[key]['date'][11:13] for key in ('result', 'validated', 'stored')] == ['09', '08', '09']
        assert (rows['a']['last_failure'][11:13], rows['a']['failures_in_a_row'], rows['a']['works_now']) == ('11', 2, False)
        assert (stages['assigned']['state'], stages['handoff']['state'], stages['receipt']['state']) == ('PARTIAL', 'DONE', 'MISSING')
        assert stages['recipient']['state'] == 'NOT_MEASURED' and result['failing_now'] == ['a'] and result['done']['recipient'] == 0

    def test_rejestracja_i_czytnik_nie_sa_dowodem_dzialania(self):
        work = workspace(self.folder)
        work.cycle('08', ok={'inne': 'OK'}, sources={'inne': month()})
        work.delivery('2026-12-31')
        result, rows = work.run({'nowe': adapter()})
        assert states(rows['nowe']) == {'registered': 'DONE', 'rights': 'DONE', 'reader': 'DONE', 'result': 'MISSING', 'validated': 'MISSING',
                                        'stored': 'MISSING', 'assigned': 'MISSING', 'handoff': 'MISSING', 'receipt': 'MISSING', 'recipient': 'NOT_MEASURED'}
        assert rows['nowe']['works_now'] is False

    def test_brak_wejscia_to_brak_pomiaru(self):
        work = workspace(self.folder)
        _, rows = work.run({'a': adapter()}, deliveries=False)
        assert {key for key, state in states(rows['a']).items() if state == 'NOT_MEASURED'} == {
            'result', 'validated', 'stored', 'assigned', 'handoff', 'receipt', 'recipient'}

    def test_rzadkie_zrodlo_ma_dowod_z_telemetrii_ale_bez_zmyslonej_daty(self):
        work = workspace(self.folder)
        work.cycle('08', ok={'inne': 'OK'}, sources={'rzadkie': month(), 'niepelne': month(0, 2)})
        _, rows = work.run({'rzadkie': adapter(), 'niepelne': adapter()})
        assert rows['rzadkie']['stages']['result'] == {'state': 'DONE', 'date': None, 'evidence': 'w 30 dniach telemetrii, przed najstarszym podanym logiem'}
        assert states(rows['niepelne'])['result'] == 'DONE' and states(rows['niepelne'])['validated'] == 'MISSING'

    def test_prawa_zasieg_swiatowy_i_zapis_nieudany(self):
        work = workspace(self.folder)
        work.cycle('08', ok={'nbp': 'OK', 'noaa': 'OK'}, sources={}, code=3, generation=None)
        work.delivery('2026-12-31', events=[{'source_id': 'noaa', 'geo': None, 'topic': 'burza'}], releases=[{'source_id': 'dane', 'geo': 'PL', 'series_id': 's'}])
        _, rows = work.run({'nbp': adapter('DENY_PENDING_REVIEW'), 'noaa': adapter(domain='space-weather'), 'dane': adapter()})
        assert states(rows['nbp'])['handoff'] == states(rows['nbp'])['rights'] == 'PRIVATE_ONLY'
        assert rows['nbp']['stages']['stored']['state'] == 'MISSING'
        assert rows['noaa']['stages']['assigned']['state'] == 'DONE' and 'cała Ziemia' in rows['noaa']['stages']['assigned']['evidence']
        assert states(rows['dane'])['assigned'] == 'DONE'

    def test_prawdziwy_rejestr_ma_komplet_etapow(self):
        tmp_path = self.folder
        (tmp_path / 'cykle').mkdir()
        target = tmp_path / 'stany.json'
        assert tool.main(['--cycles', str(tmp_path / 'cykle'), '--json', str(target)]) == 0
        result = json.loads(target.read_text(encoding='utf-8'))
        assert result['sources'] == len(result['rows']) > 0 and result['done']['result'] == 0
        assert all(list(row['stages']) == list(tool.STAGES) for row in result['rows'])


if __name__ == '__main__':
    unittest.main()
