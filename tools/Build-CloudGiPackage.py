import argparse
from contextlib import closing
from datetime import date, datetime, time, timedelta, timezone
import gzip
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from time import sleep
from zoneinfo import ZoneInfo


WARSAW = ZoneInfo('Europe/Warsaw')
READ_DELAYS = (0, 5, 15, 20, 30)


def load_consistent(kv, cutoff):
    # DEC-17 + PR #5: układ bazy (gzip-legacy albo części xz A/B) rozpoznaje runner.dbstore po meta; sumy części i całości sprawdzane tam.
    # KV buforuje meta i dane osobno: przy rolloverze gzip-legacy poprzednia wartość może jeszcze odpowiadać zatwierdzonej meta.
    # Generacja przywrócona ma data_at (czas danych): cutoff porównywany z nim, nie z czasem przywrócenia.
    from runner.dbstore import LEGACY_DB, LEGACY_PREV, META, Inconsistent, read_db
    reason = 'Brak metadanych generacji GI.'
    for delay in READ_DELAYS:
        if delay:
            sleep(delay)
        raw_manifest = kv.get(META)
        if raw_manifest is None:
            continue
        manifest = json.loads(raw_manifest)
        if datetime.fromisoformat(manifest.get('data_at') or manifest['at']) < cutoff:
            reason = 'Ostatnia widoczna generacja GI poprzedza cutoff.'
            continue
        reason = 'Brak spójnej pary metadanych i bazy GI po ponowieniu.'
        if not manifest.get('sha256'):
            continue
        for alias in (LEGACY_DB, LEGACY_PREV):
            def get(key, alias=alias):
                return kv.get(alias if key == LEGACY_DB else key)
            try:
                return manifest, read_db(get, manifest)
            except Inconsistent:
                if manifest.get('store'):
                    break  # xz-ab: tylko części ze slotu wskazanego przez meta
    raise ValueError(reason)


def main():
    parser = argparse.ArgumentParser(description='Buduje prywatny pakiet redakcyjny z autorytatywnej bazy GI w KV.')
    parser.add_argument('--date', type=date.fromisoformat, required=True)
    parser.add_argument('--since', type=datetime.fromisoformat, required=True)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--repo', type=Path, required=True)
    parser.add_argument('--tools', type=Path, required=True)
    parser.add_argument('--acceptance', action='store_true',
                        help='Dopuszcza odtworzenie wczorajszego okna wyłącznie do próby dostawy.')
    args = parser.parse_args()
    now = datetime.now(timezone.utc)
    cutoff = datetime.combine(args.date, time(20, 45), WARSAW)
    if args.since.utcoffset() is None or args.since >= cutoff or now < cutoff:
        raise SystemExit('Wymagany rzeczywisty początek okna i osiągnięty cutoff.')
    local_day = now.astimezone(WARSAW).date()
    dates = {local_day}
    if args.acceptance:
        dates.add(local_day - timedelta(days=1))
    if args.date not in dates:
        raise SystemExit('Automatyczny pakiet jest związany z bieżącą datą w Warszawie.')
    sys.path[:0] = [str(args.repo.resolve()), str(args.tools.resolve())]
    from runner.kv import KV
    from gi_sources.newsroom import build_feed
    from gi_sources.registry import build_adapters
    from gi_sources.store import SourceStore
    from gi_editorial_handoff import _LOCAL_PATH, build, deliver, render

    meta, raw = load_consistent(KV.from_env(), cutoff)
    with tempfile.TemporaryDirectory() as temp:
        db_path = Path(temp) / 'gi_sources.sqlite3'
        db_path.write_bytes(raw)
        with closing(sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True)) as sql:
            if sql.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                raise ValueError('Niespójna baza GI.')
            cutoff_utc = cutoff.astimezone(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')
            clock = sql.execute(
                """
                SELECT state.source_id,
                    (SELECT MAX(r.finished_at)
                     FROM runs AS r
                     WHERE r.source_id = state.source_id AND r.finished_at <= ?
                       AND r.status IN ('OK', 'OK_NO_CHANGE')),
                    latest.status,
                    CASE WHEN state.last_run_id = latest.run_id THEN state.backoff_until END
                FROM source_state AS state
                LEFT JOIN runs AS latest ON latest.run_id = (
                    SELECT r.run_id FROM runs AS r
                    WHERE r.source_id = state.source_id AND r.finished_at <= ?
                    ORDER BY r.finished_at DESC, r.run_id LIMIT 1
                )
                WHERE state.enabled = 1
                """,
                (cutoff_utc, cutoff_utc),
            ).fetchall()
        adapters = build_adapters()
        with closing(SourceStore(db_path)) as store:
            feed = build_feed(store, adapters, edition=args.date, now=now, cutoff=cutoff.time(), since_at=args.since)
    if feed['plan_status'] != 'CUTOFF_REACHED':
        raise ValueError('Generator nie potwierdził zamknięcia okna.')
    policy = {sid: {'public': adapter.rights.public_projection == 'ALLOW', 'attribution': adapter.rights.attribution}
              for sid, adapter in adapters.items()}
    package = build(feed, policy)
    gaps = []
    for source, last, status, backoff in clock:
        if source not in adapters:
            continue
        stale = last is None or (cutoff - datetime.fromisoformat(last)).total_seconds() > adapters[source].schedule.freshness_seconds
        held = bool(backoff and datetime.fromisoformat(backoff) > cutoff)
        if stale or held or status in ('PARTIAL', 'FAILED_SOURCE_UNAVAILABLE'):
            gaps.append({'source_id': source, 'title': adapters[source].title, 'last_success_at': last,
                         'last_status': status, 'in_backoff': held})
    package['source_gaps'] = gaps
    package['changes_vs_previous'] = None
    if args.acceptance:
        package['delivery_label'] = 'CLOUD_ACCEPTANCE'
    package['delivery_snapshot'] = {
        'feed_sha256': hashlib.sha256(json.dumps(feed, ensure_ascii=False, indent=1).encode()).hexdigest(),
        'gi_generation': meta['generation'],
    }
    files = {'GI_PAKIET.json': (json.dumps(package, ensure_ascii=False, indent=1) + '\n').encode(),
             'GI_PAKIET.md': render(package).encode()}
    if any(_LOCAL_PATH.search(data.decode()) for data in files.values()):
        raise ValueError('Wykryto lokalną ścieżkę w pakiecie.')
    record = {
        'contract': package['contract'], 'edition_date': args.date.isoformat(),
        'created_at': now.isoformat(timespec='seconds'), 'edition_status': 'GI_PACKAGE_READY',
        'cutoff': cutoff.isoformat(), 'approval_required': True, 'published': False,
        **package['delivery_snapshot'],
        'files': [{'name': name, 'bytes': len(data), 'sha256': hashlib.sha256(data).hexdigest()} for name, data in files.items()],
    }
    manifest = (json.dumps(record, ensure_ascii=False, indent=1) + '\n').encode()
    deliver(args.out, files, manifest)
    summary = {'generation': meta['generation'], 'package_files': len(files) + 1}
    if os.environ.get('GITHUB_ACTIONS') != 'true':
        summary['manifest_sha256'] = hashlib.sha256(manifest).hexdigest()
    print(json.dumps(summary))


if __name__ == '__main__':
    main()
