#!/usr/bin/env python3
"""Rozliczenie ciągu dostaw redakcyjnych GI: czy każda jest cała, czy okna stykają się bez przerwy i co stało się z każdą luką źródła.

Użycie: python tools/gi_delivery_account.py --dir <katalog z folderami RRRR-MM-DD> [--since RRRR-MM-DD] [--until RRRR-MM-DD] [--json PLIK]

Folder dostawy ma GI_PAKIET.json, MANIFEST.json i, od 6 XII 2026, REDAKCJA_READY.json. Foldery o innych nazwach (NAJNOWSZY, próby)
są tylko wypisane. Narzędzie niczego nie zmienia, nie pobiera i nie publikuje. Wynik nie zawiera tytułów ani adresów spraw.

Rozróżniamy trzy rzeczy: GI zapisało komplet plików (READY), czytelnik-redakcja potwierdził odbiór (takiego potwierdzenia
pakiet nie ma, więc zawsze NOT_RECORDED) i publikację (zawsze HOLD). Kod 0 = bez zastrzeżeń, 1 = znaleziono problemy, 2 = brak dostaw.
"""
from argparse import ArgumentParser
from collections import Counter
from datetime import date, datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path
import re
import sys

DAY = re.compile(r'\d{4}-\d{2}-\d{2}')


def instant(text):
    stamp = datetime.fromisoformat(text.replace('Z', '+00:00'))
    if stamp.utcoffset() is None:
        raise ValueError('Czas bez strefy')
    return stamp


def read_edition(folder):
    """Jedna dostawa: skrót pakietu i lista zastrzeżeń do jej całości."""
    raw = {name: (folder / name).read_bytes() for name in ('GI_PAKIET.json', 'MANIFEST.json')}
    package, manifest, problems = json.loads(raw['GI_PAKIET.json']), json.loads(raw['MANIFEST.json']), []
    listed = {item['name']: item for item in manifest['files']}
    for name, item in listed.items():
        path = folder / name
        if not path.exists():
            if name == 'GI_PAKIET.json':
                problems.append('FILE_MISSING ' + name)
            continue
        data = path.read_bytes()
        if (len(data), sha256(data).hexdigest()) != (item['bytes'], item['sha256']):
            problems.append('FILE_CHANGED ' + name)
    if 'GI_PAKIET.json' not in listed:
        problems.append('FILE_NOT_LISTED GI_PAKIET.json')
    if {package['edition_date'], manifest['edition_date']} != {folder.name}:
        problems.append('WRONG_DATE')
    if manifest.get('published') is not False or manifest.get('approval_required') is not True:
        problems.append('NOT_PRIVATE_PROPOSAL')
    ready_path, ready = folder / 'REDAKCJA_READY.json', None
    if ready_path.exists():
        ready = json.loads(ready_path.read_bytes())
        same = (ready.get('edition_date'), ready.get('generation'), ready.get('manifest_sha256'),
                {item['name']: item['sha256'] for item in ready['files']})
        if same != (folder.name, manifest.get('gi_generation'), sha256(raw['MANIFEST.json']).hexdigest(),
                    {name: item['sha256'] for name, item in listed.items()}):
            problems.append('READY_MISMATCH')
        if ready.get('publication') != 'HOLD':
            problems.append('NOT_ON_HOLD')
    window, rights = package['window'], package.get('rights_catalog_status')
    return {
        'edition': folder.name, 'generation': manifest.get('gi_generation'), 'since': window['since'], 'until': window['until'],
        'cases': len(package['cases']), 'events': len(package['events']), 'statistics': len(package['statistics']['releases']),
        'ready': ready is not None, 'rights': (rights or {}).get('status') if isinstance(rights, dict) else rights,
        'problems': problems, '_events': [event['canonical_id'] for event in package['events']],
        '_gaps': {gap['source_id']: gap for gap in package.get('source_gaps') or []},
        '_sources': {source['source_id'] for source in package.get('sources') or []},
    }


def window_findings(rows):
    """Przerwy i zakładki kolejnych okien. Dzień bez folderu jest pokryty, gdy następne okno zaczyna się nie później niż koniec poprzedniego."""
    breaks, overlaps, absent = [], 0, []
    for before, after in zip(rows, rows[1:]):
        start, end = instant(after['since']), instant(before['until'])
        if start > end:
            breaks.append({'after': before['edition'], 'before': after['edition'], 'from': before['until'], 'to': after['since'],
                           'hours': round((start - end).total_seconds() / 3600, 2)})
        overlaps += start < end
        day = date.fromisoformat(before['edition']) + timedelta(days=1)
        while day < date.fromisoformat(after['edition']):
            absent.append({'date': day.isoformat(), 'covered_by': after['edition'] if start <= end else None})
            day += timedelta(days=1)
    return breaks, overlaps, absent


def source_outages(rows):
    """Kolejne wydania z tą samą luką to jedna przerwa źródła. Zamyka ją pierwsze wydanie bez tej luki."""
    found, current = [], {}
    for row in rows:
        for source in [s for s in current if s not in row['_gaps']]:
            current.pop(source)['recovered_in'] = row['edition']
        for source, gap in row['_gaps'].items():
            if source not in current:
                current[source] = {'source_id': source, 'first': row['edition'], 'editions': 0, 'statuses': [], 'recovered_in': None}
                found.append(current[source])
            item, reason = current[source], ' '.join(filter(None, (gap.get('last_status'), gap.get('error_code'))))
            item['editions'] += 1
            item['last_success_at'] = gap.get('last_success_at')
            if reason not in item['statuses']:
                item['statuses'].append(reason)
    return found


def account(rows):
    breaks, overlaps, absent = window_findings(rows)
    outages, seen = source_outages(rows), Counter(event for row in rows for event in row['_events'])
    problems = [f"{row['edition']} {problem}" for row in rows for problem in row['problems']]
    problems += [f"TIME_NOT_COVERED {item['from']} – {item['to']}" for item in breaks]
    generations = [row['generation'] for row in rows if row['generation'] is not None]
    if generations != sorted(set(generations)):
        problems.append('GENERATION_NOT_RISING')
    return {
        'schema': 'sd-gi-delivery-account/1', 'editions': len(rows), 'first': rows[0]['edition'], 'last': rows[-1]['edition'],
        'complete': sum(not row['problems'] for row in rows), 'ready_receipts': sum(row['ready'] for row in rows),
        'recipient_confirmation': 'NOT_RECORDED', 'publication': 'HOLD', 'overlapping_windows': overlaps, 'time_breaks': breaks,
        'days_without_folder': absent, 'source_gap_entries': sum(len(row['_gaps']) for row in rows), 'source_outages': outages,
        'open_outages': [item['source_id'] for item in outages if not item['recovered_in']],
        'unique_events': len(seen), 'event_entries': sum(seen.values()), 'rights': dict(Counter(str(row['rights']) for row in rows)),
        'problems': problems, 'rows': [{key: value for key, value in row.items() if not key.startswith('_')} for row in rows],
    }


def main(argv=None):
    parser = ArgumentParser(description='Rozliczenie ciągu dostaw GI')
    parser.add_argument('--dir', type=Path, required=True)
    parser.add_argument('--since', default='')
    parser.add_argument('--until', default='9999-12-31')
    parser.add_argument('--json', type=Path)
    args = parser.parse_args(argv)
    folders = sorted(path for path in args.dir.iterdir() if path.is_dir())
    rows = []
    for folder in folders:
        if not DAY.fullmatch(folder.name) or not args.since <= folder.name <= args.until:
            continue
        try:
            rows.append(read_edition(folder))
        except (OSError, ValueError, KeyError, TypeError) as error:
            print(f'::error::{folder.name}: dostawy nie da się odczytać ({type(error).__name__})')
            return 1
    if not rows:
        print('Brak dostaw w podanym zakresie')
        return 2
    result = account(rows)
    result['other_folders'] = [path.name for path in folders if not DAY.fullmatch(path.name)]
    if args.json:
        args.json.write_text(json.dumps(result, ensure_ascii=False, indent=1) + '\n', encoding='utf-8')
    print(json.dumps({key: value for key, value in result.items() if key not in ('rows', 'source_outages')}, ensure_ascii=False))
    return 1 if result['problems'] else 0


if __name__ == '__main__':
    sys.exit(main())
