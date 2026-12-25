"""Telemetria źródeł z dziennika przebiegów (tabela `runs`) — tylko odczyt, bez nowych tabel i bez sieci.

Dziennik jest w tej samej bazie co dane, więc widać w nim wyłącznie to, co naprawdę zostało zapisane: cykl, który zebrał dane,
ale ich nie zapisał, nie zostawia tu śladu. Dlatego pole `slots` służy jako niezależne potwierdzenie zapisu dla
tools/gi_dispatcher_watch.py, który zestawia je z listą przebiegów GitHuba (tam widać cykle nieudane i nieuruchomione).

Wynik (pole `telemetry` w wierszu cyklu; same nazwy źródeł, liczby i czasy):
- `slots`: jeden znak na każdy oczekiwany cykl (co 15 min), zakodowane jako „12S1E3S”:
  S — wszystkie zapytane źródła odpowiedziały; P — któreś oddało część danych (PARTIAL); E — któreś zewnętrzne źródło nie
  odpowiedziało albo ograniczyło ruch, a inne odpowiedziały; X — zapytano źródła, ale żadne nie oddało danych; I — odpowiedzi nie
  umiało odczytać albo przerwało ją samo GI (format, własna blokada, błąd wewnętrzny, przebieg bez końca); „.” — brak zapisu.
  Przy kilku przyczynach zostaje najgorsza: I, potem X, E, P, S. Termin trwającego cyklu nie wchodzi, bo jego zapis dopiero nastąpi;
- `sources`: skuteczność każdego włączonego źródła osobno (próby, udane, częściowe, awarie zewnętrzne i po stronie GI) oraz `covered` —
  procent czasu, w którym jego ostatni udany odczyt mieścił się w granicy świeżości tego źródła;
- `fresh`: ile włączonych źródeł jest teraz w swojej granicy świeżości;
- `recovery`: serie porażek źródeł, osobno same awarie zewnętrzne (`external`) i serie z porażką po stronie GI (`own`): ile ich było, ile
  skończyło się udanym odczytem (`back`), ile trwa (`open`) i jak długo trwały. Po serii `external` źródło wraca samo, bo GI ponawia
  próby; przy `own` mogła pomóc poprawka czytnika, a dziennik tego nie rozstrzyga.
"""
from datetime import datetime, timedelta, timezone
from itertools import groupby
from pathlib import Path
import sqlite3

DAYS = 30
SLOT = timedelta(minutes=15)
SLOT_PHASE = timedelta(minutes=7)       # dyspozytor uruchamia cykle o :07, :22, :37 i :52
OK = ('OK', 'OK_NO_CHANGE')
EXTERNAL = ('FAILED_SOURCE_UNAVAILABLE', 'FAILED_RATE_LIMITED')     # źródło nie odpowiada albo ogranicza ruch; reszta porażek jest po stronie GI
WORST = 'IXEPS'


def parse(value):
    return datetime.fromisoformat(value.replace('Z', '+00:00')).astimezone(timezone.utc)


def slot_start(stamp):
    """Początek terminu, do którego należy chwila `stamp`."""
    zero = datetime(2026, 1, 1, tzinfo=timezone.utc) + SLOT_PHASE
    return zero + (stamp - zero) // SLOT * SLOT


def kind(status):
    return 'S' if status in OK else 'P' if status == 'PARTIAL' else 'E' if status in EXTERNAL else 'I'


def slot_map(runs, since, until):
    """Znak każdego terminu od `since` do `until` (bez niego), zakodowany długościami serii."""
    seen = {}
    for run in runs:
        seen.setdefault(slot_start(run['start']), set()).add(run['kind'])
    marks = []
    at = since
    while at < until:
        kinds = seen.get(at, set())
        marks.append('X' if kinds == {'E'} else min(kinds, key=WORST.index, default='.'))
        at += SLOT
    return ''.join(f'{len(list(group))}{mark}' for mark, group in groupby(marks))


def covered(runs, limit, since, now):
    """Procent czasu od `since` do `now`, w którym ostatni udany (także częściowy) odczyt był młodszy niż `limit`. Zaokrąglone w dół."""
    total = (now - since).total_seconds()
    fresh, edge = 0.0, since
    for run in runs:
        if run['kind'] in 'SP' and run['end']:
            start, stop = max(edge, run['end']), min(now, run['end'] + limit)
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


def measure(path, now=None, days=DAYS):
    from gi_sources.registry import build_adapters
    from gi_sources.runner import freshness_limit
    now = now or datetime.now(timezone.utc)
    adapters = build_adapters()
    con = sqlite3.connect(Path(path).as_uri() + '?mode=ro', uri=True, timeout=5)
    con.row_factory = sqlite3.Row
    try:
        states = [dict(row) for row in con.execute('SELECT * FROM source_state WHERE enabled=1 ORDER BY source_id')]
        # dwa razy dłużej niż okno: ostatni udany odczyt sprzed okna też pokrywa jego początek
        rows = con.execute('SELECT source_id, started_at, finished_at, status FROM runs '
                           'WHERE started_at>=? ORDER BY started_at, rowid', ((now - timedelta(days=2 * days)).strftime('%Y-%m-%dT%H:%M:%SZ'),)).fetchall()
        first = con.execute('SELECT MIN(started_at) FROM runs').fetchone()[0]
    finally:
        con.close()
    runs = []
    for row in rows:
        start = parse(row['started_at'])
        if start <= now:                                    # czas z przyszłości niczego nie potwierdza
            runs.append({'source': row['source_id'], 'start': start, 'end': parse(row['finished_at']) if row['finished_at'] else None,
                         'kind': kind(row['status'])})
    if not first:
        return {'since': None, 'slots': '', 'sources': {}, 'fresh': [0, len(states)], 'recovery': {}}
    until, begin = slot_start(now), max(now - timedelta(days=days), parse(first))
    since = slot_start(begin)
    since += SLOT if since < begin else timedelta(0)        # pierwszy pełny termin
    sources, fresh, series = {}, 0, []
    for state in states:
        adapter, name = adapters.get(state['source_id']), state['source_id']
        own = [run for run in runs if run['source'] == name]
        if adapter is None:                                 # wycofany czytnik: nikt go nie pyta
            continue
        limit = timedelta(seconds=freshness_limit(state, adapter))
        inside = [run for run in own if run['start'] >= begin]
        counts = [sum(run['kind'] == mark for run in inside) for mark in 'SPEI']
        opened = max(begin, own[0]['start']) if own else begin      # źródło dodane w trakcie liczy się od pierwszej próby
        sources[name] = {'tries': len(inside), 'ok': counts[0], 'partial': counts[1], 'external': counts[2], 'own': counts[3],
                         'covered': covered(own, limit, opened, now)}
        last = max((run['end'] for run in own if run['kind'] in 'SP' and run['end']), default=None)
        fresh += last is not None and timedelta(0) <= now - last <= limit
        series += episodes(inside)
    return {'since': since.strftime('%Y-%m-%dT%H:%M:%SZ'), 'until': until.strftime('%Y-%m-%dT%H:%M:%SZ'), 'slot_min': SLOT // timedelta(minutes=1),
            'slots': slot_map(runs, since, until), 'sources': sources, 'fresh': [fresh, len(sources)],
            'recovery': {'external': recovery([item for item in series if item[2]]), 'own': recovery([item for item in series if not item[2]])}}


def minutes(delta):
    return int(delta.total_seconds() // 60)
