"""DEC-17 krok 2: kompakcja bazy GI i retencja danych operacyjnych. Domyślnie nieaktywne. Tylko biblioteka standardowa.

Magazyn xz-ab ma dwa pułapy: RAW_READ_LIMIT rozpakowanej bazy (kończy się pierwszy) i MAX_PARTS × PART_BYTES po kompresji.
Pomiar na rzeczywistej generacji 1739 (17 XII 2026):
- `compact`: VACUUM INTO + xz preset 9 (słownik 64 MiB zamiast 8 MiB). Te same dane logiczne, 7,09 → 5,77 MB po xz,
  dekompresja bez zmian (0,4 s); czytelnicy niczego nie zmieniają (lzma.decompress czyta parametry z nagłówka strumienia).
- retencja: `runs`, `fetch_receipts` i `event_log` (tylko klasa operational) starsze niż KEEP_DAYS to ok. 18 % bazy po xz.
  Historia redakcyjna (records, record_revisions, changes, observations, links, voting_votes) nie jest nigdy ruszana.

Zasady retencji:
- nic nie jest usuwane bez archiwum: wiersze trafiają do `gi/archive/ops/<cutoff>-g<generacja>-<sha256>.jsonl.xz`
  (GI-027: adres z sumą treści — istniejący obiekt nigdy nie jest nadpisywany; ten sam obiekt = ponowienie idempotentne),
  archiwum jest czytane z powrotem i porównywane (suma i liczby wierszy) — dopiero potem DELETE, w jednej transakcji;
  każdy błąd = ROLLBACK. Granica wieku to początek doby UTC, a nagłówek nie zawiera chwili zapisu: ponowienie tej samej
  doby dla tej samej generacji daje te same bajty i ten sam klucz (starsze archiwa `<cutoff>-g<N>.jsonl.xz` czytelne);
- chronione przebiegi każdego źródła (od nich zależą luki w pakiecie i Check-GiRunner24h): ostatni, wskazany w
  source_state.last_run_id i ostatni udany (OK / OK_NO_CHANGE) zakończony najpóźniej PROTECT_SUCCESS_BEFORE temu — razem
  z ich potwierdzeniami pobrań; KAŻDY przebieg niezakończony (finished_at IS NULL) razem z potwierdzeniami (GI-055);
- dowód utrwalonych rewizji (GI-I15): dla każdej pary (źródło, skrót odpowiedzi) rekordu, rewizji albo odczytu serii
  zostaje najwcześniejsze potwierdzenie pobrania — receipt_bound (status VERIFIED, potwierdzenia między źródłami) daje po
  retencji ten sam wynik co przed nią;
- archiwum JSON Lines: rekordy rozdziela wyłącznie LF (GI-023) — U+0085/U+2028/U+2029 w wartościach to treść, nie koniec
  linii; restore rozlicza wiersze wstawione, identyczne i konfliktowe (GI-024), a błąd ograniczenia cofa całość;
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

from .kv import KVError
from gi_sources.store import FETCH_ID_HIGH_WATER
from .dbstore import strict_json_loads, XZ_MEMORY_LIMIT, READ_VALUE_LIMIT, RAW_READ_LIMIT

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
    ('fetch_receipts', 'requested_at', 'fetch_id', 'run_id NOT IN (SELECT run_id FROM temp.keep_runs) '
                                                   'AND fetch_id NOT IN (SELECT fetch_id FROM temp.keep_receipts)'),
    ('event_log', 'occurred_at', 'event_id', "log_class = 'operational'"),
)


class ArchiveNotVerified(Exception):
    """Archiwum nie zostało zapisane albo odczyt zwrotny się nie zgadza — nic nie usunięto."""


class RestoreFailed(Exception):
    """Przywracanie przerwane w całości (ROLLBACK): wiersz narusza ograniczenie bazy albo odczyt zwrotny się nie zgadza."""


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
    day = now.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    cutoff = iso(day - timedelta(days=keep_days))     # GI-027: początek doby — ponowienie tej doby wybiera te same wiersze
    protect_before = iso(now - PROTECT_SUCCESS_BEFORE)
    con.execute('CREATE TEMP TABLE IF NOT EXISTS keep_runs(run_id TEXT PRIMARY KEY)')
    con.execute('DELETE FROM temp.keep_runs')
    con.execute('INSERT OR IGNORE INTO temp.keep_runs SELECT last_run_id FROM source_state WHERE last_run_id IS NOT NULL')
    # GI-055: wszystkie niezakończone przebiegi (nie tylko najnowszy w źródle) — ich potwierdzenia pobrań to ślad w toku
    con.execute('INSERT OR IGNORE INTO temp.keep_runs SELECT run_id FROM runs WHERE finished_at IS NULL')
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
    # GI-I15: dowód utrwalonych rewizji. receipt_bound (GI-057: verify, confirmation, evidence.receipt) uznaje skrót odpowiedzi
    # rekordu, jego rewizji albo odczytu serii tylko z potwierdzeniem pobrania tego źródła zapisanym najpóźniej w chwili
    # `until`. Dla każdej takiej pary (źródło, skrót) zostaje więc najwcześniejsze potwierdzenie — rozstrzyga każdą chwilę
    # tak samo jak przed retencją. Późniejsze duplikaty skrótu i potwierdzenia bez utrwalonych danych idą do archiwum.
    con.execute('CREATE TEMP TABLE IF NOT EXISTS evidence(source_id TEXT NOT NULL, digest TEXT NOT NULL, '
                'PRIMARY KEY(source_id, digest)) WITHOUT ROWID')
    con.execute('DELETE FROM temp.evidence')
    con.execute('INSERT OR IGNORE INTO temp.evidence SELECT source_id, response_sha256 FROM records')
    con.execute('INSERT OR IGNORE INTO temp.evidence SELECT r.source_id, v.response_sha256 FROM record_revisions AS v '
                'JOIN records AS r ON r.canonical_id = v.canonical_id')
    con.execute('INSERT OR IGNORE INTO temp.evidence SELECT s.source_id, o.response_sha256 FROM observations AS o '
                'JOIN series AS s ON s.series_id = o.series_id')
    con.execute('CREATE TEMP TABLE IF NOT EXISTS keep_receipts(fetch_id INTEGER PRIMARY KEY)')
    con.execute('DELETE FROM temp.keep_receipts')
    con.execute("""
        INSERT OR IGNORE INTO temp.keep_receipts
        SELECT fetch_id FROM (
            SELECT f.fetch_id, ROW_NUMBER() OVER (PARTITION BY f.source_id, f.response_sha256
                                                  ORDER BY f.requested_at, f.fetch_id) AS n
            FROM fetch_receipts AS f JOIN temp.evidence AS e ON e.source_id = f.source_id AND e.digest = f.response_sha256)
        WHERE n = 1
    """)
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
        evidence = con.execute('SELECT COUNT(*) FROM temp.keep_receipts').fetchone()[0]
    finally:
        con.rollback()
    return {'cutoff': cutoff, 'keep_days': keep_days, 'rows': rows, 'protected_runs': protected,
            'protected_receipts': evidence}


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
    """Nagłówek i wiersze archiwum; zgłasza ValueError, gdy archiwum jest niekompletne, uszkodzone albo nieznane.
    GI-023: rekordy rozdziela wyłącznie fizyczny LF (json.dumps zawsze ucieka LF/CR/TAB w wartościach); str.splitlines()
    cięło też na U+0085, U+2028, U+2029 i innych znakach, które json.dumps(ensure_ascii=False) zostawia w treści.
    Jedno końcowe LF jest zakończeniem ostatniego rekordu; każda inna pusta linia = uszkodzenie."""
    if len(blob) > READ_VALUE_LIMIT:
        raise ValueError('archiwum przekracza limit skompresowanych bajtów')
    try:
        decoder = lzma.LZMADecompressor(format=lzma.FORMAT_XZ, memlimit=XZ_MEMORY_LIMIT)
        raw = decoder.decompress(blob, max_length=RAW_READ_LIMIT + 1)
        if len(raw) > RAW_READ_LIMIT or not decoder.eof or decoder.unused_data:
            raise ValueError('zbyt duże, niepełne albo wielostrumieniowe archiwum')
        text = raw.decode('utf-8')
    except (lzma.LZMAError, EOFError, UnicodeError) as error:
        raise ValueError('uszkodzone archiwum') from error
    lines = text.split('\n')
    if lines and lines[-1] == '':
        lines.pop()
    if not lines or any(not line for line in lines):
        raise ValueError('archiwum z pustą linią albo bez nagłówka')
    header, rows = strict_json_loads(lines[0]), [strict_json_loads(line) for line in lines[1:]]
    if not isinstance(header, dict) or header.get('schema') != ARCHIVE_SCHEMA:
        raise ValueError('nieznane archiwum')
    found = {name: 0 for name, *_ in TABLES}
    for item in rows:
        if not isinstance(item, dict) or item.get('table') not in found or not isinstance(item.get('row'), dict):
            raise ValueError('nieznany wiersz archiwum')
        found[item['table']] += 1
    declared = header.get('rows')
    if (not isinstance(declared, dict) or any(type(n) is not int or n < 0 for n in declared.values())
            or found != declared):
        raise ValueError('archiwum niezgodne z nagłówkiem')
    return header, rows


def archive_key(cutoff, generation, blob):
    """GI-027: adres archiwum = granica wieku, generacja i SHA-256 bajtów — dwa różne archiwa nigdy nie dzielą klucza."""
    return f'{ARCHIVE_PREFIX}{cutoff[:10]}-g{generation}-{sha(blob)}.jsonl.xz'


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
        # bez chwili zapisu w nagłówku: ta sama doba i generacja = te same bajty (ponowienie idempotentne, GI-027)
        header = {'schema': ARCHIVE_SCHEMA, 'cutoff': cutoff, 'keep_days': keep_days, 'generation': generation,
                  'date': iso(now)[:10], 'rows': rows}
        blob = build_archive(con, cutoff, header)
        key = archive_key(cutoff, generation, blob)
        existing = get(key)
        if existing is None:
            put(key, blob)
        elif sha(existing) != sha(blob):     # pod adresem z sumą treści inne bajty = uszkodzony obiekt; nie nadpisujemy
            raise ArchiveNotVerified('pod kluczem archiwum leży inna treść — nie nadpisano')
        back = read_back(get, key, sha(blob), sleep=sleep)
        try:
            read_archive(back)
        except (ValueError, KeyError, lzma.LZMAError) as error:
            raise ArchiveNotVerified('archiwum nieczytelne') from error
        # GI-I32: zanim zniknie najwyższy klucz potwierdzenia pobrania, jego wartość trafia do meta — SQLite przydzieliłby go
        # ponownie, a nowe pobranie pod kluczem z archiwum robi z restore konflikt. Tylko w górę, w tej samej transakcji.
        con.execute("INSERT INTO meta(key, value) SELECT ?, CAST(MAX(fetch_id) AS TEXT) FROM fetch_receipts HAVING MAX(fetch_id) IS NOT NULL "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value "
                    "WHERE CAST(excluded.value AS INTEGER) > CAST(meta.value AS INTEGER)", (FETCH_ID_HIGH_WATER,))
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
    """Przywraca wiersze z archiwum do bazy — dowód, że retencja nie gubi historii. GI-024: zwraca rozliczenie
    {status, rows, inserted, identical, conflict, conflicts}, nie liczbę wierszy wejścia:
    - brak klucza w bazie → wstawienie (zwykłe INSERT, sprawdzone odczytem zwrotnym);
    - klucz istnieje i wszystkie kolumny archiwum są równe → identical (nic nie zapisane);
    - klucz istnieje z inną treścią → conflict: istniejący wiersz zostaje nietknięty, status HOLD_RESTORE_CONFLICT
      (decyzja operatora), a `conflicts` wymienia tabelę i klucz (najwyżej 50);
    - przebiegi wracają przed wszystkie obecne, od najstarszego: ostatni zapisany (rowid) mówi o przyczynie przerwy i o terminie źródła;
      kilka archiwów przywracać od najnowszego, wtedy cała kolejność jest zachowana;
    Każde naruszenie ograniczenia (NOT NULL, CHECK, UNIQUE, klucz obcy), nieznana kolumna albo niezgodny odczyt zwrotny =
    ROLLBACK całości i RestoreFailed: baza dokładnie taka jak przed wywołaniem."""
    try:
        _, rows = read_archive(blob)
    except (ValueError, RecursionError) as error:
        raise RestoreFailed('nieprawidłowe archiwum') from error
    keys = {name: key for name, _column, key, _extra in TABLES}
    try:
        con = sqlite3.connect(Path(db_path).resolve().as_uri() + '?mode=rw', uri=True, isolation_level=None)
    except sqlite3.Error as error:
        raise RestoreFailed('nie da się otworzyć istniejącej bazy do restore') from error
    try:
        con.execute('PRAGMA foreign_keys = ON')
        con.execute('BEGIN IMMEDIATE')
        known = {name: {row[1] for row in con.execute(f'PRAGMA table_info("{name}")')} for name in keys}
        report = {'rows': len(rows), 'inserted': 0, 'identical': 0, 'conflict': 0, 'conflicts': []}
        written = []
        dawne = sorted((item['row'] for item in rows if item['table'] == 'runs'), key=lambda row: (str(row.get('started_at')), str(row.get('run_id'))))
        pierwszy = con.execute('SELECT MIN(rowid) FROM runs').fetchone()[0] if known['runs'] else None      # bez tabeli odmawia pętla niżej
        miejsce = {str(row.get('run_id')): (1 if pierwszy is None else pierwszy) - len(dawne) + i for i, row in enumerate(dawne)}
        seen_keys = set()
        for item in rows:
            table, row = item['table'], item['row']
            columns = sorted(row)
            key = keys[table]
            if key not in row or set(columns) != known[table]:
                raise RestoreFailed(f'{table}: wiersz bez kompletu kolumn schematu')
            value = row[key]
            if type(value) not in (str, int) or value == '':
                raise RestoreFailed(f'{table}: nieprawidłowy klucz')
            identity = (table, value)
            if identity in seen_keys:
                raise RestoreFailed(f'{table}: duplikat klucza w jednym archiwum')
            seen_keys.add(identity)
            names = ', '.join(f'"{column}"' for column in columns)
            values = tuple(row[column] for column in columns)
            current = con.execute(f'SELECT {names} FROM "{table}" WHERE "{key}" = ?', (row[key],)).fetchone()
            if current is None:
                try:
                    if table == 'runs':
                        con.execute(f'INSERT INTO runs (rowid, {names}) VALUES (?, {", ".join("?" * len(columns))})', (miejsce[str(value)], *values))
                    else:
                        con.execute(f'INSERT INTO "{table}" ({names}) VALUES ({", ".join("?" * len(columns))})', values)
                except sqlite3.Error as error:
                    raise RestoreFailed(f'{table} {row[key]}: {type(error).__name__}: {error}') from error
                written.append((table, key, row[key], names, values))
                report['inserted'] += 1
            elif tuple(current) == values:
                report['identical'] += 1
            else:
                report['conflict'] += 1
                if len(report['conflicts']) < 50:
                    report['conflicts'].append({'table': table, 'key': row[key]})
        for table, key, ident, names, values in written:      # odczyt zwrotny każdego wstawionego wiersza
            back = con.execute(f'SELECT {names} FROM "{table}" WHERE "{key}" = ?', (ident,)).fetchone()
            if back is None or tuple(back) != values:
                raise RestoreFailed(f'{table}: odczyt zwrotny przywróconego wiersza niezgodny')
        if con.execute('PRAGMA foreign_key_check').fetchone() is not None:
            raise RestoreFailed('naruszenie klucza obcego po przywróceniu')
        con.execute('COMMIT')
    except BaseException:
        if con.in_transaction:
            con.execute('ROLLBACK')
        raise
    finally:
        con.close()
    report['status'] = 'HOLD_RESTORE_CONFLICT' if report['conflict'] else 'RESTORED'
    return report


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
        # GI-025: plan też nigdy nie zatrzymuje cyklu — brak tabeli, zablokowana albo uszkodzona baza = HOLD, zero zmian
        try:
            con = sqlite3.connect(db_path, isolation_level=None)
            try:
                return {'status': 'PLAN_ONLY', 'date': today, **plan(con, now)}
            finally:
                con.close()
        except (OSError, sqlite3.Error, ValueError) as error:
            return {'status': 'HOLD_PLAN_FAILED', 'reason': type(error).__name__, 'date': today}
    if not compact_enabled or layout == 'gzip-legacy':
        return {'status': 'HOLD_REQUIRES_COMPACT', 'date': None}
    try:
        return {'date': today, **apply(db_path, now, put=put, get=get, generation=generation, sleep=sleep)}
    except ArchiveNotVerified as error:
        return {'status': 'HOLD_ARCHIVE_NOT_VERIFIED', 'reason': str(error), 'date': today}
    except KVError as error:     # GI-026: typowany błąd magazynu (zapis albo odczyt archiwum) — nic nie usunięto
        return {'status': 'HOLD_ARCHIVE_FAILED', 'reason': type(error).__name__, 'http_status': error.http_status,
                'date': today}
    except (OSError, sqlite3.Error, ValueError, TypeError, RuntimeError, lzma.LZMAError) as error:
        return {'status': 'HOLD_ARCHIVE_FAILED', 'reason': type(error).__name__, 'date': today}


def now_utc():
    return datetime.now(timezone.utc)
