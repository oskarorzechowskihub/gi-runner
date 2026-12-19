"""DEC-17 krok 2: kompakcja bazy GI i retencja danych operacyjnych. Domyślnie nieaktywne. Tylko biblioteka standardowa.

Pułap magazynu xz-ab to MAX_PARTS × PART_BYTES po kompresji. Pomiar na rzeczywistej generacji 1739 (17 XII 2026):
- `compact`: VACUUM INTO + xz preset 9 (słownik 64 MiB zamiast 8 MiB). Te same dane logiczne, 7,09 → 5,77 MB po xz,
  dekompresja bez zmian (0,4 s); czytelnicy niczego nie zmieniają (lzma.decompress czyta parametry z nagłówka strumienia).
- retencja: `runs`, `fetch_receipts` i `event_log` (tylko klasa operational) starsze niż KEEP_DAYS to ok. 18 % bazy po xz.
  Historia redakcyjna (records, record_revisions, changes, observations, links, voting_votes) nie jest nigdy ruszana.

Zasady retencji:
- nic nie jest usuwane bez archiwum: wiersze trafiają do `gi/archive/ops/<cutoff>-g<generacja>.jsonl.xz`, archiwum jest
  czytane z powrotem i porównywane (suma i liczby wierszy) — dopiero potem DELETE, w jednej transakcji; każdy błąd = ROLLBACK;
- chronione przebiegi każdego źródła (od nich zależą luki w pakiecie i Check-GiRunner24h): ostatni, wskazany w
  source_state.last_run_id i ostatni udany (OK / OK_NO_CHANGE) zakończony najpóźniej PROTECT_SUCCESS_BEFORE temu — razem
  z ich potwierdzeniami pobrań; przebiegi niezakończone nie są ruszane;
- samo DELETE nie zmniejsza bazy (zwolnione strony zostają w pliku ze starą treścią, secure_delete jest wyłączone),
  dlatego `apply` wymaga kompakcji — inaczej retencja byłaby pozorna.
"""
from datetime import datetime, timedelta, timezone
import hashlib
import json
import lzma
from pathlib import Path
import sqlite3
import tempfile
import time

KEEP_DAYS = 35
PROTECT_SUCCESS_BEFORE = timedelta(days=2)
ARCHIVE_SCHEMA = 'gi-ops-archive/1'
ARCHIVE_PREFIX = 'gi/archive/ops/'
COMPACT_PRESET = 9
OK_STATUSES = ('OK', 'OK_NO_CHANGE')
MODES = ('off', 'plan', 'apply')
# tabela, kolumna czasu, klucz (kolejność w archiwum), dodatkowy warunek
TABLES = (
    ('runs', 'started_at', 'run_id', 'finished_at IS NOT NULL AND run_id NOT IN (SELECT run_id FROM temp.keep_runs)'),
    ('fetch_receipts', 'requested_at', 'fetch_id', 'run_id NOT IN (SELECT run_id FROM temp.keep_runs)'),
    ('event_log', 'occurred_at', 'event_id', "log_class = 'operational'"),
)


class ArchiveNotVerified(Exception):
    """Archiwum nie zostało zapisane albo odczyt zwrotny się nie zgadza — nic nie usunięto."""


def iso(moment):
    return moment.astimezone(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')


def sha(data):
    return hashlib.sha256(data).hexdigest()


def counts(con):
    names = [row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' "
                                           'ORDER BY name')]
    return {name: con.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0] for name in names}


def compact(db_path):
    """Bajty bazy po VACUUM INTO: te same tabele i wiersze, bez wolnych i częściowo pustych stron. Plik źródłowy bez zmian."""
    with tempfile.TemporaryDirectory() as folder:
        out = Path(folder) / 'compact.sqlite3'
        source = sqlite3.connect(Path(db_path).as_uri() + '?mode=ro', uri=True)
        try:
            before = counts(source)
            source.execute('VACUUM INTO ?', (str(out),))
        finally:
            source.close()
        check = sqlite3.connect(out.as_uri() + '?mode=ro', uri=True)
        try:
            if check.execute('PRAGMA integrity_check').fetchone()[0] != 'ok' or counts(check) != before:
                raise ValueError('kompakcja nie zachowała bazy')
        finally:
            check.close()
        return out.read_bytes()


def _select(con, now, keep_days):
    """Wypełnia temp.keep_runs i zwraca granicę wieku. Wywołanie w otwartej transakcji."""
    cutoff = iso(now - timedelta(days=keep_days))
    protect_before = iso(now - PROTECT_SUCCESS_BEFORE)
    con.execute('CREATE TEMP TABLE IF NOT EXISTS keep_runs(run_id TEXT PRIMARY KEY)')
    con.execute('DELETE FROM temp.keep_runs')
    con.execute('INSERT OR IGNORE INTO temp.keep_runs SELECT last_run_id FROM source_state WHERE last_run_id IS NOT NULL')
    con.execute("""
        INSERT OR IGNORE INTO temp.keep_runs
        SELECT (SELECT r.run_id FROM runs AS r WHERE r.source_id = s.source_id
                ORDER BY r.finished_at IS NULL DESC, r.finished_at DESC, r.started_at DESC, r.run_id LIMIT 1)
        FROM (SELECT DISTINCT source_id FROM runs) AS s
        UNION
        SELECT (SELECT r.run_id FROM runs AS r WHERE r.source_id = s.source_id AND r.status IN (?, ?) AND r.finished_at <= ?
                ORDER BY r.finished_at DESC, r.run_id LIMIT 1)
        FROM (SELECT DISTINCT source_id FROM runs) AS s
    """, (*OK_STATUSES, protect_before))
    con.execute('DELETE FROM temp.keep_runs WHERE run_id IS NULL')
    return cutoff


def _where(table):
    for name, column, key, extra in TABLES:
        if name == table:
            return f'{column} < ? AND {extra}', key
    raise KeyError(table)


def plan(con, now, keep_days=KEEP_DAYS):
    """Ile wierszy byłoby zarchiwizowanych i usuniętych. Nic nie zmienia."""
    con.execute('BEGIN')
    try:
        cutoff = _select(con, now, keep_days)
        rows = {name: con.execute(f'SELECT COUNT(*) FROM {name} WHERE {_where(name)[0]}', (cutoff,)).fetchone()[0]
                for name, *_ in TABLES}
        protected = con.execute('SELECT COUNT(*) FROM temp.keep_runs').fetchone()[0]
    finally:
        con.rollback()
    return {'cutoff': cutoff, 'keep_days': keep_days, 'rows': rows, 'protected_runs': protected}


def build_archive(con, cutoff, header):
    lines = [json.dumps(header, ensure_ascii=False, sort_keys=True)]
    for name, *_ in TABLES:
        where, key = _where(name)
        cursor = con.execute(f'SELECT * FROM {name} WHERE {where} ORDER BY {key}', (cutoff,))
        columns = [column[0] for column in cursor.description]
        lines += [json.dumps({'table': name, 'row': dict(zip(columns, row))}, ensure_ascii=False, sort_keys=True) for row in cursor]
    return lzma.compress(('\n'.join(lines) + '\n').encode('utf-8'), format=lzma.FORMAT_XZ, check=lzma.CHECK_CRC64,
                         preset=COMPACT_PRESET)


def read_archive(blob):
    """Nagłówek i wiersze archiwum; zgłasza ValueError, gdy archiwum jest niekompletne albo nieznane."""
    lines = lzma.decompress(blob, format=lzma.FORMAT_XZ).decode('utf-8').splitlines()
    header, rows = json.loads(lines[0]), [json.loads(line) for line in lines[1:]]
    if header.get('schema') != ARCHIVE_SCHEMA:
        raise ValueError('nieznane archiwum')
    found = {name: 0 for name, *_ in TABLES}
    for item in rows:
        found[item['table']] += 1
    if found != header['rows']:
        raise ValueError('archiwum niezgodne z nagłówkiem')
    return header, rows


def read_back(get, key, expected, tries=3, wait=10.0, sleep=time.sleep):
    """KV ma spójność ostateczną: odczyt zwrotny ponawiany z odstępem, jak load_consistent."""
    for attempt in range(tries):
        back = get(key)
        if back is not None and sha(back) == expected:
            return back
        if attempt + 1 < tries:
            sleep(wait)
    raise ArchiveNotVerified('odczyt zwrotny archiwum niezgodny')


def apply(db_path, now, *, put, get, generation, keep_days=KEEP_DAYS, sleep=time.sleep):
    """Archiwum → odczyt zwrotny → DELETE, jedna transakcja. Zwraca podsumowanie; ArchiveNotVerified = nic nie usunięto."""
    con = sqlite3.connect(db_path, isolation_level=None)
    try:
        con.execute('BEGIN IMMEDIATE')
        cutoff = _select(con, now, keep_days)
        rows = {name: con.execute(f'SELECT COUNT(*) FROM {name} WHERE {_where(name)[0]}', (cutoff,)).fetchone()[0]
                for name, *_ in TABLES}
        if not any(rows.values()):
            con.rollback()
            return {'status': 'NOTHING_TO_ARCHIVE', 'cutoff': cutoff, 'rows': rows}
        header = {'schema': ARCHIVE_SCHEMA, 'cutoff': cutoff, 'keep_days': keep_days, 'generation': generation,
                  'created_at': iso(now), 'rows': rows}
        blob = build_archive(con, cutoff, header)
        key = f'{ARCHIVE_PREFIX}{cutoff[:10]}-g{generation}.jsonl.xz'
        put(key, blob)
        back = read_back(get, key, sha(blob), sleep=sleep)
        try:
            read_archive(back)
        except (ValueError, KeyError, lzma.LZMAError) as error:
            raise ArchiveNotVerified('archiwum nieczytelne') from error
        for name, *_ in TABLES:
            deleted = con.execute(f'DELETE FROM {name} WHERE {_where(name)[0]}', (cutoff,)).rowcount
            if deleted != rows[name]:
                raise ArchiveNotVerified(f'{name}: usunięto {deleted}, w archiwum {rows[name]}')
        con.execute('COMMIT')
        return {'status': 'ARCHIVED', 'cutoff': cutoff, 'rows': rows, 'archive': key, 'archive_sha256': sha(blob),
                'archive_bytes': len(blob)}
    except BaseException:
        if con.in_transaction:
            con.execute('ROLLBACK')
        raise
    finally:
        con.close()


def restore(db_path, blob):
    """Przywraca wiersze z archiwum do bazy (istniejące klucze pomijane). Dowód, że retencja nie gubi historii."""
    _, rows = read_archive(blob)
    con = sqlite3.connect(db_path)
    try:
        with con:
            for item in rows:
                columns = sorted(item['row'])
                con.execute(f'INSERT OR IGNORE INTO {item["table"]} ({", ".join(columns)}) VALUES ({", ".join("?" * len(columns))})',
                            [item['row'][column] for column in columns])
    finally:
        con.close()
    return len(rows)


def run(db_path, mode, *, compact_enabled, layout, now, put, get, generation, last_date, sleep=time.sleep):
    """Krok cyklu. Nigdy nie zatrzymuje cyklu: każdy problem to status w podsumowaniu, a baza zostaje bez zmian.
    Najwyżej jedna próba na dobę UTC (`date` w wyniku trafia do meta.last_retention_date), także nieudana — trwały błąd
    nie zużywa zapisu KV w każdym cyklu."""
    if mode == 'off':
        return None
    if mode not in MODES:
        return {'status': 'HOLD_UNKNOWN_MODE'}
    today = iso(now)[:10]
    if last_date == today:
        return None
    if mode == 'plan':
        con = sqlite3.connect(db_path, isolation_level=None)
        try:
            return {'status': 'PLAN_ONLY', 'date': today, **plan(con, now)}
        finally:
            con.close()
    if not compact_enabled or layout != 'xz-ab':
        return {'status': 'HOLD_REQUIRES_COMPACT', 'date': None}
    try:
        return {'date': today, **apply(db_path, now, put=put, get=get, generation=generation, sleep=sleep)}
    except ArchiveNotVerified as error:
        return {'status': 'HOLD_ARCHIVE_NOT_VERIFIED', 'reason': str(error), 'date': today}
    except (OSError, sqlite3.Error, ValueError, RuntimeError) as error:
        return {'status': 'HOLD_ARCHIVE_FAILED', 'reason': type(error).__name__, 'date': today}


def now_utc():
    return datetime.now(timezone.utc)
