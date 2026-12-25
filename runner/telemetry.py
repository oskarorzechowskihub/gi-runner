"""Telemetria źródeł z dziennika przebiegów (tabela `runs`) — tylko odczyt, bez nowych tabel i bez sieci.

Dziennik jest w tej samej bazie co dane, a cykl zaczyna od pobrania jej z magazynu. Wpis poprzedniego cyklu widać tu więc tylko wtedy,
gdy jego dane naprawdę zostały zapisane i dały się odczytać. Dlatego pole `cycles` jest niezależnym potwierdzeniem zapisu dla
tools/gi_dispatcher_watch.py, który zestawia je z listą przebiegów GitHuba (tam widać cykle nieudane i nieuruchomione). Bieżący cykl nie
jest liczony nigdzie: jego zapis dopiero nastąpi.

Wynik (pole `telemetry` w wierszu cyklu; same nazwy źródeł, liczby i czasy), za okres od `since` do `until`:
- `cycles`: każdy zapisany cykl jako „minuty od poprzedniego” i znak, np. „1S15W14E” (pierwszy: od `since`):
  S — odpowiedziały wszystkie zapytane źródła i żadne inne nie czeka na ponowienie po awarii; W — zapytane odpowiedziały, ale inne
  włączone źródło po swojej ostatniej, nieudanej próbie czeka; P — któreś oddało część danych (PARTIAL albo odrzucone wiersze);
  E — któreś zewnętrzne źródło nie odpowiedziało albo ograniczyło ruch, a inne odpowiedziały; X — zapytano źródła, ale żadne nie oddało
  danych; I — odpowiedzi nie umiało odczytać albo przerwało ją samo GI (format, własna blokada, błąd wewnętrzny, przebieg bez końca).
  Przy kilku przyczynach zostaje najgorsza: I, X, E, P, W, S;
- `sources`: skuteczność każdego włączonego źródła osobno (próby, udane, częściowe, awarie zewnętrzne i po stronie GI) oraz `covered` —
  procent czasu, w którym jego ostatni udany odczyt mieścił się w granicy świeżości tego źródła;
- `fresh`: ile włączonych źródeł było w chwili `until` w swojej granicy świeżości;
- `recovery`: serie porażek źródeł, osobno same awarie zewnętrzne (`external`) i serie z porażką po stronie GI (`own`): ile ich było, ile
  skończyło się udanym odczytem (`back`), ile trwa (`open`) i jak długo trwały. Po serii `external` źródło wraca samo, bo GI ponawia
  próby; przy `own` mogła pomóc poprawka czytnika, a dziennik tego nie rozstrzyga.
"""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3

DAYS = 30
OK = ('OK', 'OK_NO_CHANGE')
EXTERNAL = ('FAILED_SOURCE_UNAVAILABLE', 'FAILED_RATE_LIMITED')     # źródło nie odpowiada albo ogranicza ruch; reszta porażek jest po stronie GI
WORST = 'IXEPWS'
SAME_CYCLE = timedelta(seconds=10)      # źródła jednego cyklu idą jedno po drugim: 29 XI – 10 XII 2026 najwyżej 2 s; między cyklami najmniej 21 s
MINUTE = timedelta(minutes=1)


def parse(value):
    return datetime.fromisoformat(value.replace('Z', '+00:00')).astimezone(timezone.utc)


def iso(stamp):
    return stamp.strftime('%Y-%m-%dT%H:%M:%SZ')


def minutes(delta):
    return delta // MINUTE


def kind(status, rejected=0):
    if status in OK:
        return 'P' if rejected else 'S'
    return 'P' if status == 'PARTIAL' else 'E' if status in EXTERNAL else 'I'


def cycles(runs, names):
    """[(początek, znak)] kolejnych cykli z przebiegów źródeł w kolejności rozpoczęcia. `names`: włączone źródła."""
    found, last, group, end = [], {}, {}, None

    def close():
        kinds = set(group.values())
        waiting = any(last.get(name) in ('E', 'I') for name in names if name not in group)
        found.append((start, 'X' if kinds == {'E'} else min(kinds | ({'W'} if waiting else set()), key=WORST.index)))
        last.update(group)
    for run in runs:
        if end is not None and run['start'] - end > SAME_CYCLE:
            close()
            group, end = {}, None
        if end is None:
            start = end = run['start']
        worse = group.get(run['source'], 'S')
        group[run['source']] = min(worse, run['kind'], key=WORST.index)
        end = max(end, run['end'] or run['start'])
    if group:
        close()
    return found


def packed(found, since):
    """„minuty od poprzedniego” i znak każdego cyklu; pierwszy liczony od `since`."""
    text, at = [], 0
    for start, mark in found:
        minute = minutes(start - since)
        text.append(f'{minute - at}{mark}')
        at = minute
    return ''.join(text)


def covered(runs, limit, since, until):
    """Procent czasu od `since` do `until`, w którym ostatni udany (także częściowy) odczyt był młodszy niż `limit`. Zaokrąglone w dół."""
    total = (until - since).total_seconds()
    fresh, edge = 0.0, since
    for run in runs:
        if run['kind'] in 'SP' and run['end']:
            start, stop = max(edge, run['end']), min(until, run['end'] + limit)
            if stop > start:
                fresh += (stop - start).total_seconds()
                edge = stop
    return int(1000 * fresh / total) / 10 if total > 0 else None


def episodes(runs):
    """Serie porażek jednego źródła: [(początek, koniec albo None, czy same awarie zewnętrzne)]."""
    found, first, external = [], None, True
    for run in runs:
        if run['kind'] in 'SP':
            if first is not None:
                found.append((first, run['end'], external))
            first, external = None, True
        else:
            first, external = first or run['start'], external and run['kind'] == 'E'
    return found + ([(first, None, external)] if first is not None else [])


def recovery(series):
    closed = sorted(minutes(end - start) for start, end, _ in series if end)
    return {'series': len(series), 'back': len(closed), 'open': len(series) - len(closed),
            'median_min': closed[len(closed) // 2] if closed else None, 'longest_min': closed[-1] if closed else None}


def measure(path, until, days=DAYS):
    """`until`: chwila rozpoczęcia bieżącego cyklu; późniejsze wpisy nie są jeszcze zapisane, więc niczego nie potwierdzają."""
    from gi_sources.registry import build_adapters
    from gi_sources.runner import freshness_limit
    adapters = build_adapters()
    until = until.replace(second=0, microsecond=0)
    window = iso(until - timedelta(days=days))
    con = sqlite3.connect(Path(path).as_uri() + '?mode=ro', uri=True, timeout=5)
    con.row_factory = sqlite3.Row
    try:
        # czytnik wycofany z programu: nikt go nie pyta
        states = [row for row in con.execute('SELECT * FROM source_state WHERE enabled=1 ORDER BY source_id') if row['source_id'] in adapters]
        fields = 'SELECT source_id, started_at, finished_at, status, rejected FROM runs'
        rows = con.execute(f'{fields} WHERE started_at>=? AND started_at<? ORDER BY started_at, rowid', (window, iso(until))).fetchall()
        # ostatni wynik i ostatni udany odczyt sprzed okna: pokrywają jego początek, także przy granicy świeżości dłuższej niż okno
        before = [row for state in states for only in ('', "AND status IN ('OK', 'OK_NO_CHANGE', 'PARTIAL') ") for row in con.execute(
            f'{fields} WHERE source_id=? AND started_at<? {only}ORDER BY started_at DESC, rowid DESC LIMIT 1', (state['source_id'], window))]
        first = con.execute('SELECT MIN(started_at) FROM runs WHERE started_at<?', (iso(until),)).fetchone()[0]
    finally:
        con.close()

    def read(items):    # koniec przerwanego przebiegu wpisuje dopiero następna próba tego źródła, nieraz wiele cykli później: nie jest jego końcem
        return [{'source': row['source_id'], 'start': parse(row['started_at']),
                 'end': parse(row['finished_at']) if row['finished_at'] and row['status'] != 'INTERRUPTED' else None,
                 'kind': kind(row['status'], row['rejected'])} for row in items]
    names = [state['source_id'] for state in states]
    if not first:
        return {'since': None, 'until': iso(until), 'cycles': '', 'sources': {}, 'fresh': [0, len(names)], 'recovery': {}}
    since = max(parse(window), parse(first)).replace(second=0, microsecond=0)
    runs, earlier = read(rows), sorted(read(before), key=lambda run: run['start'])
    sources, fresh, series = {}, 0, []
    for state in states:
        name, limit = state['source_id'], timedelta(seconds=freshness_limit(dict(state), adapters[state['source_id']]))
        own, old = [run for run in runs if run['source'] == name], [run for run in earlier if run['source'] == name]
        counts = [sum(run['kind'] == mark for run in own) for mark in 'SPEI']
        opened = since if old or not own else own[0]['start']       # źródło dodane w trakcie liczy się od pierwszej próby
        sources[name] = {'tries': len(own), 'ok': counts[0], 'partial': counts[1], 'external': counts[2], 'own': counts[3],
                         'covered': covered(old + own, limit, opened, until)}
        last = max((run['end'] for run in old + own if run['kind'] in 'SP' and run['end']), default=None)
        fresh += last is not None and until - last <= limit
        series += episodes(own)
    found = [item for item in cycles(earlier + runs, names) if item[0] >= since]
    return {'since': iso(since), 'until': iso(until), 'cycles': packed(found, since), 'sources': sources, 'fresh': [fresh, len(names)],
            'recovery': {'external': recovery([item for item in series if item[2]]), 'own': recovery([item for item in series if not item[2]])}}
