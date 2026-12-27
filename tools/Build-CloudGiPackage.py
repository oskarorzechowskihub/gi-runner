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
from gi_source_rights import (CATALOG_PIN, SIDECAR, delivery_permitted, from_catalog, ledger_report,
                              load_ledger, public_permitted, rights_status, seal)


WARSAW = ZoneInfo('Europe/Warsaw')
READ_DELAYS = (0, 5, 15, 20, 30)


def package_cases(feed, store):
    """Źródła kotwic i powiązań na cutoff, również poza widoczną dwunastką historii. Rekordu, którego baza wtedy nie miała (np. procesu,
    na który wskazuje nowy druk), brak prawa nie dotyczy: jego numer podało źródło powiązania i to jego prawo rozstrzyga.
    Tylko robocza kopia dla build — oryginalny feed zachowuje swoją sumę.
    """
    # GI-I38: te same powiązania co w wydaniu: ważne na jego koniec, bez wycofanych wcześniej przez źródło
    valid, valid_params = store.link_valid_clause('links', feed['window']['effective_until'])
    for case in feed['cases']:
        keys = set(case.get('linked_records', []))
        if case.get('anchor') and not case['case_id'].startswith('gi-case:stat:'):
            keys.add(case['anchor'])
        sources = {}
        for key in keys:
            record = store.record_at(key, feed['window']['effective_until'])
            sources[key] = [record['source_id']] if record else sorted({row[0] for row in store.db.execute(
                'SELECT source_id FROM links WHERE (from_id=? OR to_id=?) AND %s' % valid, (key, key, *valid_params))})
        yield {**case, '_record_sources': sources}


def load_consistent(kv, cutoff):
    # DEC-17 + PR #5: układ bazy (gzip-legacy albo części xz A/B) rozpoznaje runner.dbstore po meta; sumy części i całości sprawdzane tam.
    # KV buforuje meta i dane osobno: przy rolloverze gzip-legacy poprzednia wartość może jeszcze odpowiadać zatwierdzonej meta.
    # Generacja przywrócona ma data_at (czas danych): cutoff porównywany z nim, nie z czasem przywrócenia.
    from runner.dbstore import LEGACY_DB, LEGACY_PREV, META, Inconsistent, parse_meta, read_db, read_refusal, refusal_text
    reason, early = 'Brak metadanych generacji GI.', 'Ostatnia widoczna generacja GI poprzedza cutoff.'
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
            reason = early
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
    # Baza, która nie mieści się w magazynie: nowszej generacji na razie nie będzie.
    refused = refusal_text(manifest, read_refusal(kv.get, manifest)) if reason == early else ''
    raise ValueError(f'{early[:-1]}: {refused}.' if refused else reason)


def load_local(directory, since, cutoff):
    """IND-008: spójna migawka bazy lokalnego harmonogramu (runner.local_runtime) zamiast KV. Okno jest domknięte, gdy nie trwa
    przebieg rozpoczęty przed zamknięciem; na następny nie trzeba czekać. Generacją jest numer kwadransa ostatniego odczytu."""
    from runner.local_runtime import LocalRuntime, SLOT_SECONDS, slot_for
    if LocalRuntime.collecting(directory, cutoff):
        raise ValueError('Trwa jeszcze przebieg lokalnego harmonogramu rozpoczęty przed zamknięciem wydania.')
    raw, read_at = LocalRuntime.snapshot(directory)
    if read_at is None:
        raise ValueError('Baza lokalnego harmonogramu nie ma jeszcze żadnego odczytu.')
    read_at = datetime.fromisoformat(read_at)
    return {'generation': slot_for(read_at) // SLOT_SECONDS, 'breaks': LocalRuntime.breaks(directory, since, cutoff),
            'later': read_at.isoformat().replace('+00:00', 'Z') if read_at > cutoff else None}, raw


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


def previous_repeats(package, path, edition, repeated):
    """P2-1 (V51): zdarzenia z poprzedniego dostarczonego pakietu, które wracają jako NEW albo jako ta sama korekta. Brak albo
    nieczytelny poprzedni pakiet daje pustą listę: tę sytuację pakiet opisuje już w changes_vs_previous.note."""
    if path is None:
        return []
    try:
        previous = json.loads(path.read_bytes())
        previous_date = date.fromisoformat(previous['edition_date'])
        if not previous_date < edition:
            return []
        return repeated(package, {e['canonical_id']: (previous_date.isoformat(), e) for e in previous.get('events', [])})
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return []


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
    parser.add_argument('--local-data', type=Path,
                        help='IND-008: katalog lokalnego harmonogramu (runner.local_runtime) jako źródło bazy zamiast KV.')
    parser.add_argument('--rights-catalog', type=Path)
    parser.add_argument('--previous-package', type=Path,
                        help='Zweryfikowany GI_PAKIET.json poprzedniego wydania (Deliver-GiDrive.py --fetch-previous); tylko do porównania.')
    parser.add_argument('--delivered-folder', type=Path,
                        help='P2-1 (V51): lokalny folder dostaw; powtórzenia liczone wobec wydań z ostatnich 7 dni, a nie tylko poprzedniego. Tylko odczyt.')
    parser.add_argument('--replaces-lost-delivery', type=date.fromisoformat, metavar='DATA',
                        help='R6-I1: dostarczony oryginał tego wydania zaginął (świadczy o nim pakiet z DATA); pakiet mówi, że nim nie jest.')
    parser.add_argument('--previous-status', choices=sorted(PREVIOUS_STATUS_NOTES),
                        help='Wynik --fetch-previous bez pliku do porównania; pakiet podaje powód braku porównania.')
    parser.add_argument('--rights-catalog-sha256')
    parser.add_argument('--rights-ledger', type=Path,
                        help='Rejestr praw źródeł sd-source-rights-ledger/1 (prywatny); zawęża dostawę do źródeł ze zgodą na '
                             'zbieranie i prywatne użycie w dniu wydania i podaje alarmy wygasania. Nigdy nie poszerza filtra.')
    parser.add_argument('--rights-ledger-sha256')
    args = parser.parse_args()
    if args.local_data and args.public_out:
        parser.error('Projekcja publiczna powstaje tylko z zatwierdzonej generacji KV.')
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
    elif args.local_data:
        eligible = True     # treść to stan bazy z chwili zamknięcia; komputer mógł być wyłączony przez następne zamknięcie
    else:
        eligible = edition_is_open(now, args.date)
    if not eligible:
        raise SystemExit('Automatyczny pakiet jest związany z ostatnim zamkniętym wydaniem w Warszawie.')
    sys.path[:0] = [str(args.repo.resolve()), str(args.tools.resolve())]
    from runner.kv import KV, KVError
    from gi_sources.newsroom import build_feed
    from gi_sources.registry import build_adapters
    from gi_sources.runner import freshness_limit
    from gi_sources.store import SourceStore
    from gi_editorial_handoff import _LOCAL_PATH, build, compare_packages, deliver, render, repeated_events, repeated_from_earlier

    adapters = build_adapters()
    public_sources = None
    if args.public_out is not None:
        # GI-I10: prawa przed generacją projekcji publicznej, jak przed pakietem prywatnym; bez podstawy nic nie powstaje
        # i baza nie jest nawet odczytywana.
        public_sources = public_permitted(adapters, rights_view, ledger, args.date, build_day=local_day)
        if not public_sources:
            raise SystemExit('Projekcja publiczna wstrzymana: brak decyzji właściciela o użyciu publicznym (rejestr praw, '
                             'public_display) ważnej %s dla źródła z prawem projekcji — artefakt publiczny nie powstaje.'
                             % args.date.isoformat())
    # Reguła rekordów pakietu (prawo kodu zawężone rejestrem praw; katalog: tylko PRODUCTION) — ustalona przed odczytem
    # bazy, bo stosują ją także metadane szczegółów niepobranych (GI-I11).
    policy = {sid: {'public': adapter.rights.public_projection == 'ALLOW', 'attribution': adapter.rights.attribution}
              for sid, adapter in adapters.items()}
    production = ({p['source_id'] for p in rights_view['sources'] if p['stage'] == 'PRODUCTION'}
                  if rights_view is not None else None)
    withheld, withheld_after_close = [], []
    if ledger is not None:   # blokada tylko użycia bez zgody: źródło bez zgody prywatnej wypada z dostawy, reszta zostaje
        # GI-I04: wiedza na zamknięcie wydania; zdarzenie zapisane później może tylko zawęzić dostawę (jawnie oznaczone)
        permitted, narrowed = delivery_permitted(ledger, args.date)
        withheld = sorted(sid for sid, rule in policy.items() if rule['public'] and sid not in permitted)
        withheld_after_close = [sid for sid in narrowed if sid in withheld]
        policy = {sid: {**rule, 'public': rule['public'] and sid in permitted} for sid, rule in policy.items()}
    try:
        meta, raw = load_local(args.local_data, since, cutoff) if args.local_data else load_consistent(KV.from_env(), cutoff)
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
        with closing(SourceStore(db_path, readonly=True)) as store:
            # GI-I14: luki źródeł i ocena wydania z jednego stanu — na chwilę cutoffu (SourceStore.source_states_at).
            at_cutoff = {state['source_id']: state for state in store.source_states_at(cutoff_utc)}
            feed = build_feed(store, adapters, edition=args.date, now=now, cutoff=cutoff.time(), since_at=since)
            cases = list(package_cases(feed, store))
            # Szczegóły porzucone po ponowieniach w oknie i nadal odłożone: raport dla redakcji, nigdy bramka dostawy.
            try:
                from gi_sources.incomplete import for_package, unrecovered_details

                since_utc = since.astimezone(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')
                unrecovered = for_package(unrecovered_details(store, since_utc, cutoff_utc), adapters, policy=policy,
                                          production=production)
                unrecovered_error = None
            except Exception as error:  # noqa: BLE001 — błąd raportu nie zatrzymuje pakietu; jest w nim podany
                unrecovered, unrecovered_error = None, type(error).__name__
            if args.public_out is not None:
                from gi_sources.portal_export import build_export

                public_result = build_export(store, adapters, now=datetime.fromisoformat(meta['at']),
                                             permitted=public_sources, edition=args.date, since_at=since)
    if feed['plan_status'] != 'CUTOFF_REACHED':
        raise ValueError('Generator nie potwierdził zamknięcia okna.')
    if args.planned_window and feed['window']['since_source'] != 'PLANNED_WINDOW':
        raise ValueError('Generator nie potwierdził okna planowanego.')
    package = build({**feed, 'cases': cases}, policy, production)
    if package['excluded'].get('sources_without_production_profile') and not package['sources']:
        raise ValueError('Katalog praw GI nie dopuszcza żadnego rekordu tego wydania, choć rekordy są; pakiet byłby pusty.')
    gaps = []
    # GI-I14: cała skonfigurowana populacja źródeł — źródło bez wiersza stanu nigdy nie było czytane, więc jest luką;
    # źródło wyłączone nie jest w harmonogramie. Stan każdego na chwilę cutoffu, jak w ocenie wydania.
    for source in sorted(adapters):
        state = at_cutoff.get(source) or {}
        if state and not state['enabled']:
            continue
        last, status, backoff = state.get('last_full_success_at'), state.get('last_status'), state.get('backoff_until')
        gap, held = is_source_gap(last, status, backoff, cutoff, freshness_limit(state, adapters[source]))
        if gap:
            gaps.append({'source_id': source, 'title': adapters[source].title, 'last_success_at': last,
                         'last_status': status, 'in_backoff': held,
                         **({'error_code': state['error_code']} if 'error_code' in state else {}),
                         **({'state_missing': True} if source not in at_cutoff else {})})
    package['source_gaps'] = gaps
    if args.local_data and meta['breaks']:
        package['collection_breaks'] = meta['breaks']
    if args.local_data and meta['later']:
        package['read_after_cutoff'] = meta['later']
    package['unrecovered_details'] = unrecovered
    if unrecovered_error:
        package['unrecovered_details_error'] = unrecovered_error
    package['changes_vs_previous'] = previous_changes(package, args.previous_package, args.date, compare_packages,
                                                     args.previous_status)
    package['repeated_from_earlier'] = (repeated_from_earlier(package, args.delivered_folder, args.date.isoformat()) if args.delivered_folder
                                        else previous_repeats(package, args.previous_package, args.date, repeated_events))
    if args.replaces_lost_delivery:
        package['replaces_lost_delivery'] = {'attested_by': args.replaces_lost_delivery.isoformat()}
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
                                           'withheld_sources': withheld, 'withheld_after_close': withheld_after_close}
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
