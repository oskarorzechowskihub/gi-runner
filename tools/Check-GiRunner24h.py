#!/usr/bin/env python3
"""Read-only acceptance audit for the existing GI runner.

GI_STORE_TOKEN is optional for the public Actions check and required for the
private acceptance checks. --cron-receipts takes a JSON array with run_id,
scheduled_at, and source=cloudflare_cron from the operator's scheduler export.
A matching minute or GitHub actor does not establish dispatch provenance.
"""

import argparse
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, time, timedelta, timezone
import gzip
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo


ACTIONS = 'https://api.github.com/repos/oskarorzechowskihub/gi-runner/actions/workflows/gi.yml/runs'
STORE = 'https://gi-store.oskarorzechowski02.workers.dev'
CUTOVER = '2026-11-29T19:54:00Z'
WARSAW = ZoneInfo('Europe/Warsaw')
SUCCESS = {'OK', 'OK_NO_CHANGE'}


def timestamp(value):
    result = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if result.utcoffset() is None:
        raise ValueError('Timestamp must include a time zone')
    return result.astimezone(timezone.utc)


def iso(value):
    return value.isoformat(timespec='seconds').replace('+00:00', 'Z')


def digest(data):
    return hashlib.sha256(data).hexdigest()


def request(url, token=None):
    req = Request(url, headers={'User-Agent': 'gi-runner-acceptance/2'})
    if token:   # GI-022: token tylko do adresu, o który pytamy — urllib nie przenosi go na przekierowanie
        req.add_unredirected_header('Authorization', f'Bearer {token}')
    with urlopen(req, timeout=90) as response:
        return response.read()


def actions(start, end):
    # GitHub caps filtered Actions results at 1,000 per search. A daily
    # partition keeps the limit explicit and pagination works on long audits.
    result = {}
    while start < end:
        bound = min(start + timedelta(days=1), end)
        seen = 0
        for page in range(1, 11):
            query = urlencode({'created': f'{iso(start)}..{iso(bound)}', 'per_page': 100, 'page': page})
            batch = json.loads(request(f'{ACTIONS}?{query}'))
            if batch['total_count'] >= 1000:
                raise ValueError('GitHub Actions search exceeded its result cap in one day')
            rows = batch['workflow_runs']
            result.update((row['id'], row) for row in rows)
            seen += len(rows)
            if seen >= batch['total_count']:
                break
            if not rows:
                raise ValueError('GitHub Actions pagination ended early')
        start = bound
    return list(result.values())


def gaps(times, start, end, maximum):
    points = [start, *sorted(times), end]
    return [{'from': iso(left), 'to': iso(right), 'minutes': round((right - left).total_seconds() / 60, 2)}
            for left, right in zip(points, points[1:]) if right - left > maximum]


def scheduled_delay(notes, interval):
    """Odstęp, który udany przebieg sam sobie wyznaczył. Rytm źródła (gi_sources.runner.quiet_delay, gi-runner #56)
    zapisuje w notatkach przebiegu `quiet_interval_seconds`, gdy kalendarz źródła wydłużył odstęp (np. głosowania Sejmu
    poza dniami posiedzeń co 3 h zamiast co 30 min); bez tego zapisu obowiązuje interval_seconds źródła."""
    try:
        quiet = json.loads(notes or '{}').get('quiet_interval_seconds')
    except (ValueError, AttributeError):
        quiet = None
    return max(interval, quiet) if isinstance(quiet, int) and not isinstance(quiet, bool) and quiet > 0 else interval


def late_gaps(successes, anchor, start, end, interval):
    """Przerwy między udanymi przebiegami dłuższe niż 2 × odstęp wyznaczony przez sukces na początku przerwy.
    successes i anchor: (chwila, odstęp w sekundach); bez sukcesu przed oknem przerwę od początku okna mierzy interval."""
    timeline = [anchor or (start, interval), *sorted(successes), (end, 0)]
    return [{'from': iso(left), 'to': iso(right), 'minutes': round((right - left).total_seconds() / 60, 2)}
            for (left, delay), (right, _next) in zip(timeline, timeline[1:]) if right - left > timedelta(seconds=2 * delay)]


def action_report(rows, receipts, start, end):
    ticks = {int(row['run_id']): timestamp(row['scheduled_at']) for row in receipts
             if row.get('source') == 'cloudflare_cron'}
    selected = sorted((row for row in rows if start <= timestamp(row['created_at']) <= end
                       and row.get('path', '').split('@')[0] == '.github/workflows/gi.yml'),
                      key=lambda row: row['created_at'])
    verified, successful, unverified = [], [], []
    for row in selected:
        created = timestamp(row['created_at'])
        tick = ticks.get(row['id'])
        is_automated = row['event'] == 'schedule' or (
            row['event'] == 'workflow_dispatch' and tick is not None and
            timedelta(0) <= created - tick <= timedelta(minutes=15))
        finished = timestamp(row['updated_at'])
        is_success = row['status'] == 'completed' and row['conclusion'] == 'success' and finished <= end
        if is_success:
            successful.append(finished)
            if is_automated:
                verified.append(finished)
        if row['event'] == 'workflow_dispatch' and not is_automated:
            unverified.append(row['id'])
    maximum = timedelta(minutes=45)
    failures = [row['id'] for row in selected if row['status'] == 'completed'
                and row['conclusion'] != 'success' and timestamp(row['updated_at']) <= end]
    return {'runs': len(selected), 'successes_in_window': len(successful), 'verified_automatic_successes': len(verified),
            'unattributed_dispatches': unverified, 'failed_or_cancelled': failures,
            'run_conclusions': dict(Counter(row['conclusion'] or row['status'] for row in selected)),
            'successful_run_gaps_over_45_minutes': gaps(successful, start, end, maximum),
            'verified_automatic_gaps_over_45_minutes': gaps(verified, start, end, maximum)}


def database_report(raw, start, end):
    with tempfile.TemporaryDirectory() as temp_dir:
        db = Path(temp_dir, 'gi.sqlite3')
        db.write_bytes(raw)
        with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True)) as con:
            integrity = con.execute('PRAGMA integrity_check').fetchall() == [('ok',)]
            active = con.execute('SELECT source_id, interval_seconds FROM source_state WHERE enabled=1').fetchall()
            rows = con.execute('SELECT source_id, finished_at, status, records_new, notes_json FROM runs '
                               'WHERE finished_at IS NOT NULL AND finished_at<=? ORDER BY finished_at', (iso(end),)).fetchall()
    intervals = dict(active)
    successes, last_before = defaultdict(list), {}
    statuses = Counter()
    records_new = 0
    for source, finished_at, status, new, notes in rows:
        finished = timestamp(finished_at)
        if finished >= start:
            statuses[status] += 1
            records_new += new
        if status in SUCCESS:
            point = (finished, scheduled_delay(notes, intervals.get(source) or 0))
            if finished < start:
                last_before[source] = point
            else:
                successes[source].append(point)
    sources = []
    for source, interval in active:
        points = successes[source]
        anchor = last_before.get(source)
        late = late_gaps(points, anchor, start, end, interval) if interval > 0 else []
        sources.append({'source_id': source, 'interval_seconds': interval, 'successful_runs': len(points),
                        'quiet_successes': sum(1 for _at, delay in points if delay > interval),
                        'last_success_before_window': iso(anchor[0]) if anchor else None, 'late_gaps': late,
                        'ok': interval > 0 and bool(anchor or points) and not late})
    return {'integrity_ok': integrity, 'source_status_counts': dict(statuses), 'records_new': records_new,
            'active_sources': len(active), 'sources': sources, 'all_active_sources_ok': bool(sources) and all(x['ok'] for x in sources)}


def missing_or_error(error):
    return {'ok': False, 'reason': f'HTTP {error.code}' if isinstance(error, HTTPError) else type(error).__name__}


def check_briefs(get, start, end, refs=None):
    """Pakiety dnia w oknie. refs = meta['brief_refs'] (GI-012/013): pakiet daty z odnośnikiem = para JSON/MD dokładnie ta,
    którą wskazała zatwierdzona generacja (klucze, SHA-256, rozmiary, okno since/until). Data późniejsza od najstarszego
    odnośnika, a bez własnego = pakiet nie zatwierdzony (BRIEF_NOT_COMMITTED), nawet gdy pod kluczem daty leży plik
    z odrzuconego cyklu. Daty sprzed odnośników: dawna kontrola kluczy daty. Pojedynczy plik nigdy nie jest kompletną parą."""
    refs = refs if isinstance(refs, dict) else {}
    first_ref = min(refs) if refs else None
    results = {}
    day = start.astimezone(WARSAW).date()
    while day <= end.astimezone(WARSAW).date():
        cutoff = datetime.combine(day, time(20, 45), WARSAW).astimezone(timezone.utc)
        if start <= cutoff <= end:
            ref = refs.get(str(day))
            if ref is None and first_ref is not None and str(day) > first_ref:
                results[str(day)] = {'ok': False, 'reason': 'BRIEF_NOT_COMMITTED'}
                day += timedelta(days=1)
                continue
            try:
                keys = (ref['json']['key'], ref['md']['key']) if ref else (f'gi/brief/{day}.json', f'gi/brief/{day}.md')
                content = get(keys[0])
                brief = json.loads(content)
                until = timestamp(brief['window']['until'])
                since = timestamp(brief['window']['since'])
                markdown = get(keys[1])
                valid = (brief.get('contract') == 'gi-editorial-brief/1' and brief.get('publishes_nothing') is True
                         and isinstance(brief.get('counts'), dict) and isinstance(brief.get('sources'), list)
                         and bool(brief['sources']) and since < until and cutoff <= until <= min(end, cutoff + timedelta(minutes=45))
                         and timestamp(brief['generated_at']) == until and bool(markdown.decode('utf-8').strip()))
                item = {'ok': valid, 'since': iso(since), 'until': iso(until),
                        'sha256': digest(content), 'markdown_sha256': digest(markdown), 'bound_to_meta': bool(ref)}
                if ref:
                    bound = (digest(content) == ref['json']['sha256'] and len(content) == ref['json']['bytes']
                             and digest(markdown) == ref['md']['sha256'] and len(markdown) == ref['md']['bytes']
                             and timestamp(ref['since']) == since and timestamp(ref['until']) == until)
                    item.update(ok=valid and bound, generation=ref.get('generation'))
                    if not bound:
                        item['reason'] = 'BRIEF_PAIR_MISMATCH'
                results[str(day)] = item
            except (OSError, ValueError, KeyError, TypeError) as error:
                results[str(day)] = missing_or_error(error)
        day += timedelta(days=1)
    return results


def compare_mirror(mirror, mirror_db, kv, at, max_age):
    if mirror is None:
        return {'ok': False, 'reason': 'MISSING_PC_MIRROR_EVIDENCE'}
    if not isinstance(mirror.get('generation'), int) or not mirror.get('at'):
        return {'ok': False, 'reason': 'INCOMPLETE_PC_MIRROR_METADATA'}
    generation = mirror['generation']
    copied_meta_at = timestamp(mirror['at'])
    kv_at = timestamp(kv['at'])
    lag = (kv_at - copied_meta_at).total_seconds()
    sample_age = (at - copied_meta_at).total_seconds()
    same_generation = generation == kv['generation']
    expected_sha = kv['sha256'] if same_generation else mirror.get('sha256')
    sha_ok = bool(mirror_db and expected_sha and digest(mirror_db.read_bytes()) == expected_sha)
    accepted = bool(sha_ok and 0 <= lag <= max_age and 0 <= sample_age <= max_age and
                    (same_generation or generation < kv['generation'] and lag > 0))
    return {'ok': accepted, 'generation': generation, 'kv_generation': kv['generation'], 'behind_seconds': lag,
            'sample_age_seconds': sample_age, 'sha_ok': sha_ok}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('start', nargs='?', default=CUTOVER, type=timestamp)
    parser.add_argument('end', nargs='?', type=timestamp)
    parser.add_argument('--actions-json', type=Path, help='Use a saved Actions API export')
    parser.add_argument('--cron-receipts', type=Path)
    parser.add_argument('--mirror-state', type=Path)
    parser.add_argument('--mirror-db', type=Path)
    parser.add_argument('--mirror-max-age-minutes', type=int, default=30)
    parser.add_argument('--out', type=Path, default=Path('dowody/gi-runner-doba.json'))
    options = parser.parse_args()
    now = datetime.now(timezone.utc)
    start, end = options.start, options.end or now
    if not start < end <= now or options.mirror_max_age_minutes <= 0:
        parser.error('Expected start < end <= now and a positive mirror age limit')
    receipts = json.loads(options.cron_receipts.read_bytes()) if options.cron_receipts else []
    rows = json.loads(options.actions_json.read_bytes())['runs'] if options.actions_json else actions(start, end)
    a = action_report(rows, receipts, start, end)
    output = {'window': [iso(start), iso(end)], 'hours': round((end - start).total_seconds() / 3600, 3),
              'actions': a, 'kv': {'ok': False, 'reason': 'MISSING_GI_STORE_TOKEN'}, 'database': None, 'evening_briefs': {},
              'pc_mirror': {'ok': False, 'reason': 'MISSING_KV_EVIDENCE'}, 'physical_pc_shutdown_verified': False}
    token = os.environ.get('GI_STORE_TOKEN')
    if token:
        def get(key):
            return request(f'{STORE}/v/{key}', token)  # 404 = HTTPError (OSError) — briefy i reszta raportują to jak dotąd

        def get_db(key):
            """Tylko dla runner.dbstore: brak klucza (404, np. spójność ostateczna KV tuż po cyklu) = None → load_consistent ponowi."""
            try:
                return get(key)
            except HTTPError as error:
                if error.code == 404:
                    return None
                raise

        try:
            # DEC-17: układ bazy (gzip-legacy albo części xz A/B) rozpoznaje runner.dbstore po meta
            sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
            from runner.dbstore import REFUSAL, Inconsistent, layout, load_consistent, read_refusal, refusal_next
            try:
                meta, raw = load_consistent(get_db, tries=3, wait=20)
            except Inconsistent as error:
                raise ValueError('No matching stable KV snapshot') from error
            if raw is None:
                raise ValueError('No GI database in KV')
            stored = (meta.get('store') or {}).get('stored_bytes') if layout(meta) == 'xz-ab' else len(get('gi/db.sqlite3.gz'))
            refused = read_refusal(get_db, meta)            # baza nie mieści się w magazynie
            output['kv'] = {'ok': True, 'generation': meta['generation'], 'at': meta['at'], 'sha256': meta['sha256'],
                            'compressed_bytes': stored, 'db_bytes': len(raw), 'run': meta.get('run'), 'layout': layout(meta),
                            **({REFUSAL: {**refused, 'next_try': refusal_next(refused)}} if refused else {})}
            output['database'] = database_report(raw, start, end)
            output['evening_briefs'] = check_briefs(get, start, end, meta.get('brief_refs'))
            mirror = json.loads(options.mirror_state.read_bytes()) if options.mirror_state else None
            output['pc_mirror'] = compare_mirror(mirror, options.mirror_db, meta, datetime.now(timezone.utc),
                                                 60 * options.mirror_max_age_minutes)
        except (OSError, ValueError, KeyError, sqlite3.Error) as error:
            output['private_check_error'] = missing_or_error(error)
    output['ok'] = (end - start >= timedelta(hours=24) and not a['verified_automatic_gaps_over_45_minutes']
                    and not a['failed_or_cancelled'] and output['kv']['ok'] and output['database'] is not None
                    and output['database']['integrity_ok'] and output['database']['all_active_sources_ok']
                    and bool(output['evening_briefs']) and all(x['ok'] for x in output['evening_briefs'].values())
                    and output['pc_mirror']['ok'] and 'private_check_error' not in output)
    options.out.parent.mkdir(parents=True, exist_ok=True)
    options.out.write_text(json.dumps(output, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(json.dumps({'ok': output['ok'], 'window': output['window'], 'runs': a['runs'], 'output': str(options.out)}))
    return 0 if output['ok'] else 2


if __name__ == '__main__':
    raise SystemExit(main())
