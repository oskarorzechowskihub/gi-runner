#!/usr/bin/env python3
"""Niezależne stany każdego źródła GI, od rejestracji do przekazania redakcji, każdy z własnym dowodem i datą.

Użycie: python tools/gi_source_states.py --cycles <katalog> [--deliveries <katalog z folderami RRRR-MM-DD>] [--json PLIK] [--csv PLIK]

--cycles: pliki JSON z podsumowaniami przebiegów. Podsumowanie to wiersz {"exit": …}, który cykl wypisuje w logu; plik ma
{"started_at": "2026-12-31T23:52:12Z", "summary": {…}}. Narzędzie tylko czyta. Nie pyta źródeł, GitHuba ani bazy.

Etapy nie wynikają jeden z drugiego: zarejestrowane źródło może nie mieć zgody, a pobrane nie trafić do żadnego wydania. Stan
etapu to DONE, PARTIAL, MISSING, PRIVATE_ONLY (prawa nie pozwalają na użycie poza komputerem właściciela) albo NOT_MEASURED
(brak wejścia, z którego dałoby się to stwierdzić). Zapisany komplet plików nie jest potwierdzeniem odbioru przez redakcję.
"""
from argparse import ArgumentParser
import csv
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

STAGES = {
    'registered': 'zarejestrowane', 'rights': 'warunki użycia', 'reader': 'czytnik', 'result': 'prawdziwa odpowiedź',
    'validated': 'sprawdzony zapis', 'stored': 'zapis w bazie', 'assigned': 'kraj i temat', 'handoff': 'przekazanie redakcji',
    'receipt': 'komplet plików potwierdzony', 'recipient': 'odbiór przez redakcję',
}
WORLDWIDE = ('space-weather',)   # zjawisko obejmuje całą Ziemię, więc brak kraju nie jest brakiem
GOOD, SAVED = ('OK', 'OK_NO_CHANGE'), (0, 1, 6)   # kod 1: któreś źródło zawiodło, ale baza z wynikami pozostałych jest zapisana


def stage(state, when=None, evidence=None):
    return {'state': state, 'date': when, 'evidence': evidence}


def read_cycles(folder):
    cycles = []
    for path in sorted(folder.glob('*.json')):
        item = json.loads(path.read_text(encoding='utf-8'))
        if item.get('summary') and 'exit' in item['summary']:
            cycles.append((item['started_at'], item['summary']))
    return sorted(cycles, key=lambda cycle: cycle[0])


def read_deliveries(folder):
    """Dla każdego źródła: wydania z jego materiałem, liczby pozycji i pozycje bez kraju albo tematu."""
    found, editions = {}, []
    for path in sorted(folder.glob('????-??-??/GI_PAKIET.json')):
        package, day = json.loads(path.read_text(encoding='utf-8')), path.parent.name
        editions.append(day)
        for item in package['events'] + package['statistics']['releases']:
            row = found.setdefault(item['source_id'], {'editions': [], 'items': 0, 'no_country': 0, 'no_topic': 0, 'ready': {}})
            if day not in row['editions']:
                row['editions'].append(day)
                row['ready'][day] = (path.parent / 'REDAKCJA_READY.json').exists()
            row['items'] += 1
            row['no_country'] += not item.get('geo')
            row['no_topic'] += not (item.get('topic') or item.get('series_id'))
    return found, editions


def source_state(source_id, adapter, cycles, deliveries):
    answered = good = stored = failed = None
    failures = 0
    for when, summary in cycles:
        status = (summary.get('ok') or {}).get(source_id)
        if source_id in (summary.get('failed') or {}):
            failed, failures = when, failures + 1
        elif status:
            answered, failures = when, 0
            if status in GOOD:
                good = when
            if summary['exit'] in SAVED and summary.get('generation'):
                stored = when
    telemetry = (cycles[-1][1].get('telemetry') or {}).get('sources', {}).get(source_id) if cycles else None
    first = (cycles[0][1].get('telemetry') or {}).get('sources', {}).get(source_id) if cycles else None
    in_window = bool(telemetry and telemetry['ok'] + telemetry['partial'])
    month = 'w 30 dniach telemetrii, przed najstarszym podanym logiem' if in_window else None

    def measured(when, seen):
        return stage('DONE', when) if when else stage('DONE', None, month) if seen else stage('MISSING' if cycles else 'NOT_MEASURED')

    allowed = adapter.rights.public_projection == 'ALLOW'
    stages = {
        'registered': stage('DONE', None, adapter.parser_version),
        'rights': stage('DONE' if allowed else 'PRIVATE_ONLY', None, adapter.rights.ref),
        'reader': stage('DONE', None, type(adapter).__name__),
        'result': measured(answered, in_window), 'validated': measured(good, bool(telemetry and telemetry['ok'])),
        'stored': measured(stored, in_window),
    }
    if stages['validated']['state'] == 'MISSING' and answered:
        stages['validated'] = stage('PARTIAL', answered)
    if deliveries is None:
        stages.update({key: stage('NOT_MEASURED') for key in ('assigned', 'handoff', 'receipt')})
    elif source_id not in deliveries:
        why = None if allowed else 'prawa nie pozwalają'
        stages.update({key: stage('MISSING' if allowed else 'PRIVATE_ONLY', None, why) for key in ('assigned', 'handoff', 'receipt')})
    else:
        row = deliveries[source_id]
        last, world = row['editions'][-1], adapter.domain in WORLDWIDE
        bare = max(0 if world else row['no_country'], row['no_topic'])
        stages['assigned'] = stage('DONE' if not bare else 'PARTIAL' if bare < row['items'] else 'MISSING', last,
                                   f"pozycji {row['items']}, " + ('zasięg: cała Ziemia' if world else f"bez kraju {row['no_country']}") + f", bez tematu {row['no_topic']}")
        stages['handoff'] = stage('DONE', last, f"wydań {len(row['editions'])}")
        stages['receipt'] = stage('DONE' if row['ready'][last] else 'MISSING', last)
    stages['recipient'] = stage('NOT_MEASURED', None, 'pakiet nie ma zapisu potwierdzenia odbioru')
    return {
        'source_id': source_id, 'title': adapter.title, 'publisher': adapter.publisher, 'domain': adapter.domain, 'stages': stages,
        'last_failure': failed, 'failures_in_a_row': failures, 'last_30_days': telemetry, 'first_log_30_days': first,
        'works_now': bool(telemetry) and failures == 0,
    }


def main(argv=None, adapters=None):
    parser = ArgumentParser(description='Stany źródeł GI')
    parser.add_argument('--cycles', type=Path, required=True)
    parser.add_argument('--deliveries', type=Path)
    parser.add_argument('--json', type=Path)
    parser.add_argument('--csv', type=Path)
    args = parser.parse_args(argv)
    if adapters is None:
        from gi_sources.registry import build_adapters
        adapters = build_adapters()
    cycles = read_cycles(args.cycles)
    deliveries, editions = read_deliveries(args.deliveries) if args.deliveries else (None, [])
    rows = [source_state(source_id, adapter, cycles, deliveries) for source_id, adapter in adapters.items()]
    result = {
        'schema': 'gi-source-states/1', 'sources': len(rows), 'cycles': len(cycles),
        'from': cycles[0][0] if cycles else None, 'to': cycles[-1][0] if cycles else None,
        'editions': [editions[0], editions[-1], len(editions)] if editions else None,
        'done': {key: sum(row['stages'][key]['state'] == 'DONE' for row in rows) for key in STAGES},
        'failing_now': [row['source_id'] for row in rows if row['failures_in_a_row']], 'rows': rows,
    }
    if args.json:
        args.json.write_text(json.dumps(result, ensure_ascii=False, indent=1) + '\n', encoding='utf-8')
    if args.csv:
        with args.csv.open('w', encoding='utf-8-sig', newline='') as target:
            writer = csv.writer(target, delimiter=';')
            writer.writerow(['źródło', 'tytuł', *[f'{label}{suffix}' for label in STAGES.values() for suffix in ('', ', data')],
                             'ostatni błąd', 'błędy z rzędu', 'próby w 30 dniach', 'udane', 'niepełne', 'błędy źródła', 'błędy własne', 'pokrycie %'])
            for row in rows:
                month = row['last_30_days'] or {}
                writer.writerow([row['source_id'], row['title'], *[value for key in STAGES for value in (row['stages'][key]['state'], row['stages'][key]['date'] or '')],
                                 row['last_failure'] or '', row['failures_in_a_row'], *[month.get(key, '') for key in ('tries', 'ok', 'partial', 'external', 'own', 'covered')]])
    print(json.dumps({key: value for key, value in result.items() if key != 'rows'}, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    sys.exit(main())
