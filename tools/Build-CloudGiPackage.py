import argparse
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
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

from CloudGiWindow import edition_is_open, planned_window
from gi_source_rights import CATALOG_PIN, SIDECAR, from_catalog, ledger_report, load_ledger, private_permitted, rights_status, seal


WARSAW = ZoneInfo('Europe/Warsaw')
READ_DELAYS = (0, 5, 15, 20, 30)


def load_consistent(kv, cutoff):
    # DEC-17 + PR #5: układ bazy (gzip-legacy albo części xz A/B) rozpoznaje runner.dbstore po meta; sumy części i całości sprawdzane tam.
    # KV buforuje meta i dane osobno: przy rolloverze gzip-legacy poprzednia wartość może jeszcze odpowiadać zatwierdzonej meta.
    # Generacja przywrócona ma data_at (czas danych): cutoff porównywany z nim, nie z czasem przywrócenia.
    from runner.dbstore import LEGACY_DB, LEGACY_PREV, META, Inconsistent, parse_meta, read_db
    reason = 'Brak metadanych generacji GI.'
    for delay in READ_DELAYS:
        if delay:
            sleep(delay)
        raw_manifest = kv.get(META)
        if raw_manifest is None:
            continue
        try:  # urwana / nie-obiektowa meta albo bez czasu = niespójny odczyt, ponowienie jak przy sumach (GI-006)
            manifest = parse_meta(raw_manifest)
            data_at = datetime.fromisoformat(manifest.get('data_at') or manifest['at'])
        except (Inconsistent, KeyError, TypeError, ValueError):
            reason = 'Metadane generacji GI nieczytelne po ponowieniu.'
            continue
        if data_at < cutoff:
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


def is_source_gap(last, status, backoff, cutoff, freshness_seconds):
    """Last OK/OK_NO_CHANGE is evidence; failures at cutoff never disappear because old OK is still recent."""
    stale = last is None or (cutoff - datetime.fromisoformat(last)).total_seconds() > freshness_seconds
    held = bool(backoff and datetime.fromisoformat(backoff) > cutoff)
    return stale or held or status == 'PARTIAL' or str(status or '').startswith('FAILED'), held


# Stan odczytu poprzedniej dostawy (Deliver-GiDrive.py --fetch-previous), gdy pliku do porównania nie ma.
PREVIOUS_STATUS_NOTES = {'NO_PREVIOUS_DELIVERY': 'brak poprzedniej dostawy w ostatnich 7 dniach',
                         'PREVIOUS_UNAVAILABLE': 'poprzedniej dostawy nie udało się odczytać z Drive'}


def previous_changes(package, path, edition, compare, status=None):
    """Porównanie z poprzednim dostarczonym pakietem. Brak albo nieczytelny poprzedni pakiet nigdy nie zatrzymuje dostawy:
    wtedy pakiet mówi o tym wprost (`note`, także w GI_PAKIET.md), zamiast po cichu pominąć porównanie."""
    if path is None:
        return None if status is None else {'previous_date': None, 'note': PREVIOUS_STATUS_NOTES[status]}
    try:
        previous = json.loads(path.read_bytes())
        previous_date = date.fromisoformat(previous['edition_date'])
        if not previous_date < edition or not isinstance(previous.get('cases'), list):
            raise ValueError('Poprzedni pakiet nie poprzedza wydania.')
        return compare(package, previous, previous_date.isoformat(), ended_titles=False)
    except (OSError, ValueError, KeyError, TypeError) as error:
        return {'previous_date': None, 'note': 'poprzedni pakiet nieczytelny (%s)' % type(error).__name__}


def main():
    parser = argparse.ArgumentParser(description='Buduje prywatny pakiet redakcyjny z autorytatywnej bazy GI w KV.')
    parser.add_argument('--date', type=date.fromisoformat, required=True)
    window = parser.add_mutually_exclusive_group(required=True)
    window.add_argument('--since', type=datetime.fromisoformat,
                        help='Jawny początek okna ze strefą (próba odbioru, narzędzia lokalne).')
    window.add_argument('--planned-window', action='store_true',
                        help='Okno planowane sd-planned-window/1: (D−1 20:45, D 20:45] Europe/Warsaw, liczone z --date.')
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--repo', type=Path, required=True)
    parser.add_argument('--tools', type=Path, required=True)
    parser.add_argument('--public-out', type=Path,
                        help='Eksport do pustego katalogu z tej samej zweryfikowanej generacji. Bez wysyłania.')
    parser.add_argument('--acceptance', action='store_true',
                        help='Dopuszcza odtworzenie wczorajszego okna wyłącznie do próby dostawy.')
    parser.add_argument('--rights-catalog', type=Path)
    parser.add_argument('--previous-package', type=Path,
                        help='Zweryfikowany GI_PAKIET.json poprzedniego wydania (Deliver-GiDrive.py --fetch-previous); tylko do porównania.')
    parser.add_argument('--previous-status', choices=sorted(PREVIOUS_STATUS_NOTES),
                        help='Wynik --fetch-previous bez pliku do porównania; pakiet podaje powód braku porównania.')
    parser.add_argument('--rights-catalog-sha256')
    parser.add_argument('--rights-ledger', type=Path,
                        help='Rejestr praw źródeł sd-source-rights-ledger/1 (prywatny); zawęża dostawę do źródeł ze zgodą na '
                             'zbieranie i prywatne użycie w dniu wydania i podaje alarmy wygasania. Nigdy nie poszerza filtra.')
    parser.add_argument('--rights-ledger-sha256')
    args = parser.parse_args()
    if bool(args.rights_ledger) != bool(args.rights_ledger_sha256):
        parser.error('Rejestr praw i jego dokładna suma SHA-256 są wymagane razem.')
    ledger = load_ledger(args.rights_ledger.read_bytes(), args.rights_ledger_sha256) if args.rights_ledger else None
    if args.previous_package and args.previous_status:
        parser.error('Poprzedni pakiet i stan jego braku wykluczają się.')
    if bool(args.rights_catalog) != bool(args.rights_catalog_sha256):
        parser.error('Katalog praw i jego dokładna suma SHA-256 są wymagane razem.')
    rights_view = (
        from_catalog(args.rights_catalog.read_bytes(), args.rights_catalog_sha256)
        if args.rights_catalog else None
    )
    now = datetime.now(timezone.utc)
    planned_start, cutoff = planned_window(args.date)
    since = planned_start if args.planned_window else args.since
    if since.utcoffset() is None or since >= cutoff or now < cutoff:
        raise SystemExit('Wymagany rzeczywisty początek okna i osiągnięty cutoff.')
    local_day = now.astimezone(WARSAW).date()
    if args.acceptance:
        eligible = args.date in {local_day, local_day - timedelta(days=1)}
    else:
        eligible = edition_is_open(now, args.date)
    if not eligible:
        raise SystemExit('Automatyczny pakiet jest związany z ostatnim zamkniętym wydaniem w Warszawie.')
    sys.path[:0] = [str(args.repo.resolve()), str(args.tools.resolve())]
    from runner.kv import KV, KVError
    from gi_sources.newsroom import build_feed
    from gi_sources.registry import build_adapters
    from gi_sources.store import SourceStore
    from gi_editorial_handoff import _LOCAL_PATH, build, compare_packages, deliver, render

    try:
        meta, raw = load_consistent(KV.from_env(), cutoff)
    except KVError as error:   # GI-026: typowany błąd magazynu — komunikat i kod 1 jak dawny SystemExit z runner.kv
        raise SystemExit(f'magazyn KV: {error}') from None
    public_result = None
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
            # R42 (GI-I14/GI-068/R10-R4-01): skonfigurowane źródło bez wiersza stanu też jest luką (populacja = konfiguracja).
            known = {row[0] for row in sql.execute('SELECT source_id FROM source_state')}
        adapters = build_adapters()
        with closing(SourceStore(db_path, readonly=True)) as store:
            feed = build_feed(store, adapters, edition=args.date, now=now, cutoff=cutoff.time(), since_at=since)
            # Szczegóły porzucone po ponowieniach w oknie i nadal odłożone: raport dla redakcji, nigdy bramka dostawy.
            try:
                from gi_sources.incomplete import for_package, unrecovered_details

                since_utc = since.astimezone(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')
                unrecovered = for_package(unrecovered_details(store, since_utc, cutoff_utc), adapters)
                unrecovered_error = None
            except Exception as error:  # noqa: BLE001 — błąd raportu nie zatrzymuje pakietu; jest w nim podany
                unrecovered, unrecovered_error = None, type(error).__name__
            if args.public_out is not None:
                from gi_sources.portal_export import build_export

                public_result = build_export(store, adapters, now=datetime.fromisoformat(meta['at']),
                                             edition=args.date, since_at=since)
    if feed['plan_status'] != 'CUTOFF_REACHED':
        raise ValueError('Generator nie potwierdził zamknięcia okna.')
    if args.planned_window and feed['window']['since_source'] != 'PLANNED_WINDOW':
        raise ValueError('Generator nie potwierdził okna planowanego.')
    policy = {sid: {'public': adapter.rights.public_projection == 'ALLOW', 'attribution': adapter.rights.attribution}
              for sid, adapter in adapters.items()}
    production = ({p['source_id'] for p in rights_view['sources'] if p['stage'] == 'PRODUCTION'}
                  if rights_view is not None else None)
    withheld = []
    if ledger is not None:   # blokada tylko użycia bez zgody: źródło bez zgody prywatnej wypada z dostawy, reszta zostaje
        permitted = private_permitted(ledger, args.date)
        withheld = sorted(sid for sid, rule in policy.items() if rule['public'] and sid not in permitted)
        policy = {sid: {**rule, 'public': rule['public'] and sid in permitted} for sid, rule in policy.items()}
    package = build(feed, policy, production)
    gaps = []
    for source, last, status, backoff in clock:
        if source not in adapters:
            continue
        gap, held = is_source_gap(last, status, backoff, cutoff, adapters[source].schedule.freshness_seconds)
        if gap:
            gaps.append({'source_id': source, 'title': adapters[source].title, 'last_success_at': last,
                         'last_status': status, 'in_backoff': held})
    gaps += [{'source_id': source, 'title': adapters[source].title, 'last_success_at': None, 'last_status': None,
              'in_backoff': False, 'state_missing': True} for source in sorted(set(adapters) - known)]
    package['source_gaps'] = gaps
    package['unrecovered_details'] = unrecovered
    if unrecovered_error:
        package['unrecovered_details_error'] = unrecovered_error
    package['changes_vs_previous'] = previous_changes(package, args.previous_package, args.date, compare_packages,
                                                     args.previous_status)
    if args.acceptance:
        package['delivery_label'] = 'CLOUD_ACCEPTANCE'
    package['delivery_snapshot'] = {
        'feed_sha256': hashlib.sha256(json.dumps(feed, ensure_ascii=False, indent=1).encode()).hexdigest(),
        'gi_generation': meta['generation'],
    }
    if rights_view is not None:
        package[CATALOG_PIN] = rights_view['view_of']
    # INT-002: stan praw wydania czytelny dla redakcji także wtedy, gdy katalogu praw nie przypięto (np. od 23 XII)
    package['rights_catalog_status'] = rights_status(rights_view, args.date)
    if ledger is not None:
        package['source_rights_ledger'] = {**ledger_report(ledger, args.date, [s['source_id'] for s in package['sources']]),
                                           'withheld_sources': withheld}
    files = {'GI_PAKIET.json': (json.dumps(package, ensure_ascii=False, indent=1) + '\n').encode(),
             'GI_PAKIET.md': render(package).encode()}
    if rights_view is not None:
        files[SIDECAR] = seal(rights_view, files['GI_PAKIET.json'])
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
    if public_result is not None:
        from gi_sources.portal_export import write_export

        args.public_out.mkdir(parents=True, exist_ok=True)
        if any(args.public_out.iterdir()):
            raise ValueError('Eksport publiczny wymaga pustego katalogu docelowego.')
        summary['public_projection'] = write_export(public_result, args.public_out, generation=meta['generation'])
    if os.environ.get('GITHUB_ACTIONS') != 'true':
        summary['manifest_sha256'] = hashlib.sha256(manifest).hexdigest()
    print(json.dumps(summary))


if __name__ == '__main__':
    main()
