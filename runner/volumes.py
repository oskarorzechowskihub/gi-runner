"""Tomy historii bazy GI: bezstratny podział kopii i złożenie z powrotem (propozycja, README, „Pojemność magazynu GI”).

Nic tego modułu nie używa: ani cykl, ani magazyn KV, ani dostawa. Działa tylko na plikach podanych w wierszu poleceń i żadnego
z nich nie zmienia. Tylko biblioteka standardowa.

Cykl co 15 minut pobiera, sprawdza, pakuje i zapisuje CAŁĄ bazę, chociaż dopisuje do niej garść wierszy, a starej historii nie
czyta. Tu baza dzieli się na dwie części:
- gorąca: rekordy, serie, obserwacje, powiązania, stan źródeł i ostatnie miesiące historii (poprawna baza schematu 1);
- zamknięte tomy: najwyżej miesiąc historii w jednym pliku, zapisany raz i nigdy nie zmieniany.
Każdy wiersz (razem z rowid) leży dokładnie w jednym miejscu, a `build` składa z części tę samą bazę schematu 1. Podział wychodzi
z `close` dopiero wtedy, gdy złożona baza ma te same wiersze i ten sam schemat co pierwotna. Porównanie idzie po treści, nie po
sumie pliku: układ stron zależy od kolejności zapisów.
Co zostaje w części gorącej mimo wieku, bo pyta o to zbieranie: przebieg wskazany w source_state, ostatni i ostatni udany każdego
źródła, każdy niezakończony (z potwierdzeniami i zmianami), zwolnienia z backoffu, zdarzenia inne niż operacyjne i najwyższy
rowid każdej tabeli (SQLite wydałby go drugi raz).

python -m runner.volumes split --db PLIK --out KATALOG [--today RRRR-MM-DD]   podział kopii na część gorącą i tomy
python -m runner.volumes merge --from KATALOG --out PLIK                      złożenie z powrotem
python -m runner.volumes prove PLIK PLIK                                      czy obie bazy mają te same wiersze i schemat
"""
import argparse
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import lzma
import os
from pathlib import Path
import sqlite3
import sys
import tempfile

from .dbstore import Inconsistent, PART_BYTES, RAW_READ_LIMIT, XZ_MEMORY_LIMIT

KEEP_DAYS = 35                      # miesiąc jest zamykany, gdy cały jest starszy (jak retencja); najdłuższe okno limitu źródeł to 7 dni
PRESET = 9
KEEP_RUNS = 'run_id NOT IN (SELECT run_id FROM temp.keep_runs)'
# tabela: warunek wiersza, który idzie do tomu (:until = początek doby UTC). Reszta zostaje w części gorącej.
MOVED = {
    'runs': f'started_at < :until AND finished_at < :until AND {KEEP_RUNS}',
    'fetch_receipts': f'requested_at < :until AND {KEEP_RUNS}',
    'event_log': "occurred_at < :until AND log_class = 'operational' AND action <> 'source.backoff.released'",
    'changes': f'detected_at < :until AND {KEEP_RUNS}',
    'record_revisions': 'recorded_at < :until',
    'voting_votes': "canonical_id IN (SELECT canonical_id FROM old.records WHERE record_type = 'sejm_voting_votes' "
                    'AND last_changed_at < :until AND last_fetched_at < :until)',
}
OLDEST = ('SELECT MIN(t) FROM (SELECT MIN(started_at) AS t FROM runs UNION ALL SELECT MIN(requested_at) FROM fetch_receipts UNION ALL '
          'SELECT MIN(occurred_at) FROM event_log UNION ALL SELECT MIN(detected_at) FROM changes UNION ALL '
          'SELECT MIN(recorded_at) FROM record_revisions)')


class VolumeError(Inconsistent):
    """Tom albo podział niezgodny z oczekiwaniem: nic z niego nie jest używane."""


def sha(data):
    return hashlib.sha256(data).hexdigest()


def _attach(con, path, name):
    con.execute(f'ATTACH ? AS {name}', (Path(path).resolve().as_uri() + '?mode=ro',))


def _new(path):
    """Połączenie z nowym plikiem roboczym. Bez dziennika i fsync: plik niedokończony jest wyrzucany, nigdy używany."""
    Path(path).unlink(missing_ok=True)
    con = sqlite3.connect(Path(path).resolve().as_uri() + '?mode=rwc', uri=True, isolation_level=None)
    con.execute('PRAGMA journal_mode = OFF')
    con.execute('PRAGMA synchronous = OFF')
    con.execute('PRAGMA cache_size = -200000')
    return con


def _objects(con, schema):
    return con.execute(f"SELECT type, name, sql FROM {schema}.sqlite_master WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%' "
                       'ORDER BY rowid').fetchall()


def _columns(con, schema, table):
    """(nazwy kolumn, klucz porządku, czy rowid jest osobny). Rowid tabel z kluczem tekstowym też jest treścią: rozstrzyga kolejność
    przebiegów i zdarzeń z tej samej sekundy, więc podróżuje razem z wierszem."""
    info = con.execute(f'PRAGMA {schema}.table_info("{table}")').fetchall()
    names = [row[1] for row in info]
    key = [row[1] for row in sorted((row for row in info if row[5]), key=lambda row: row[5])]
    without = con.execute(f'SELECT wr FROM pragma_table_list("{table}") WHERE schema = ?', (schema,)).fetchone()[0]
    integer = len(key) == 1 and next(row[2] for row in info if row[1] == key[0]).upper() == 'INTEGER'
    return names, (key if without else ['rowid']), not without and not integer


def _quoted(names):
    return ', '.join(f'"{name}"' if name != 'rowid' else name for name in names)


def _fill(con, source, table, target='main', where='1'):
    """Kopiuje wiersze source.table → target.table w porządku klucza, z rowid tam, gdzie nie jest kolumną. Zwraca ich liczbę."""
    names, order, rowid = _columns(con, source, table)
    names = ['rowid', *names] if rowid else names
    return con.execute(f'INSERT INTO {target}."{table}"({_quoted(names)}) SELECT {_quoted(names)} FROM {source}."{table}" AS t '
                       f'WHERE {where} ORDER BY {_quoted(order)}').rowcount


def _create(con, source, kinds):
    for kind, _name, sql in _objects(con, source):
        if kind in kinds:
            con.execute(sql)            # CREATE bez nazwy schematu trafia do main


def _finish(con, source):
    """Indeksy i wyzwalacze dopiero po wierszach: szybciej, a wyzwalacze APPEND_ONLY nie mają czego zatrzymać."""
    con.execute('COMMIT')
    con.execute('BEGIN')
    _create(con, source, ('index', 'trigger', 'view'))
    con.execute('COMMIT')
    for name in ('user_version', 'schema_version'):         # licznik schematu: po VACUUM obie bazy są równe bajt w bajt
        con.execute(f'PRAGMA main.{name} = {con.execute(f"PRAGMA {source}.{name}").fetchone()[0]}')


def _select(con, until):
    con.execute('CREATE TEMP TABLE keep_runs(run_id TEXT PRIMARY KEY)')
    con.execute('INSERT OR IGNORE INTO temp.keep_runs SELECT last_run_id FROM old.source_state WHERE last_run_id IS NOT NULL '
                'UNION ALL SELECT run_id FROM old.runs WHERE finished_at IS NULL')
    for ok in ('1', "status IN ('OK', 'OK_NO_CHANGE')"):
        con.execute(f'INSERT OR IGNORE INTO temp.keep_runs SELECT run_id FROM (SELECT run_id, ROW_NUMBER() OVER (PARTITION BY source_id '
                    f'ORDER BY finished_at DESC, run_id) AS n FROM old.runs WHERE finished_at IS NOT NULL AND {ok}) WHERE n = 1')
    con.execute('CREATE TEMP TABLE bound(until TEXT NOT NULL)')
    con.execute('INSERT INTO temp.bound VALUES(?)', (until,))


def _moved(con, table):
    top = '' if table == 'voting_votes' else f' AND rowid < (SELECT MAX(rowid) FROM old."{table}")'
    return f'({MOVED[table].replace(":until", "(SELECT until FROM temp.bound)")}{top})'


def split(source, until, hot, volume):
    """Baza `source` (tylko odczyt) → część gorąca `hot` i tom `volume` z historią sprzed `until`. Zwraca {tabela: wiersze tomu}."""
    Path(volume).unlink(missing_ok=True)
    with closing(_new(hot)) as con:
        _attach(con, source, 'old')
        con.execute('ATTACH ? AS tom', (str(Path(volume).resolve()),))
        con.execute('PRAGMA tom.journal_mode = OFF')
        con.execute('PRAGMA tom.synchronous = OFF')
        _select(con, until)
        con.execute('BEGIN')
        _create(con, 'old', ('table',))
        rows = {}
        for kind, table, _sql in _objects(con, 'old'):
            if kind != 'table':
                continue
            if table not in MOVED:
                _fill(con, 'old', table)
                continue
            names, key, rowid = _columns(con, 'old', table)
            types = {row[1]: row[2] for row in con.execute(f'PRAGMA old.table_info("{table}")')}
            columns = [f'"{name}" {types[name]}' for name in names]
            if key == ['rowid'] and not rowid:              # klucz INTEGER PRIMARY KEY zostaje kluczem
                columns = [column + ' PRIMARY KEY' if row[5] else column for column, row in
                           zip(columns, con.execute(f'PRAGMA old.table_info("{table}")').fetchall())]
            tail = '' if key == ['rowid'] else f', PRIMARY KEY({_quoted(key)})'
            con.execute(f'CREATE TABLE tom."{table}"({", ".join(columns)}{tail}) STRICT{"" if not tail else ", WITHOUT ROWID"}')
            where = _moved(con, table)
            rows[table] = _fill(con, 'old', table, 'tom', where)
            _fill(con, 'old', table, where=f'{where} IS NOT TRUE')
        # Głosy to jedyna przenoszona tabela, którą zbieranie zastępuje (replace_votes). Skrót treści rekordu głosowania z chwili
        # zamknięcia mówi przy składaniu, czy głosy z tomu nadal obowiązują.
        con.execute('CREATE TABLE tom.votes_of(canonical_id TEXT PRIMARY KEY, content_sha256 TEXT NOT NULL) STRICT, WITHOUT ROWID')
        con.execute('INSERT INTO tom.votes_of SELECT canonical_id, content_sha256 FROM old.records WHERE canonical_id IN '
                    '(SELECT canonical_id FROM tom.voting_votes) ORDER BY canonical_id')
        _finish(con, 'old')
    return rows


def build(hot, volumes, out):
    """Pełna baza `out` z części gorącej i tomów (od najstarszego). Każdy wiersz trafia pod swój rowid albo klucz; kolizja =
    wyjątek, nigdy ciche pominięcie. Głosy głosowania bierze z najnowszego miejsca, które je ma."""
    with closing(_new(out)) as con:
        _attach(con, hot, 'hot')
        con.execute('BEGIN')
        _create(con, 'hot', ('table',))
        con.execute('CREATE TEMP TABLE votes_from(canonical_id TEXT PRIMARY KEY, volume INTEGER NOT NULL) WITHOUT ROWID')
        con.execute('INSERT INTO temp.votes_from SELECT DISTINCT canonical_id, -1 FROM hot.voting_votes')
        for number in reversed(range(len(volumes))):
            _volume(con, volumes[number], lambda: con.execute(
                'INSERT OR IGNORE INTO temp.votes_from SELECT g.canonical_id, ? FROM tom.votes_of AS g JOIN hot.records AS r '
                'ON r.canonical_id = g.canonical_id AND r.content_sha256 = g.content_sha256', (number,)))
        for number, path in enumerate(volumes):
            def fill(number=number):
                for table in MOVED:
                    _fill(con, 'tom', table, where='1' if table != 'voting_votes' else
                          f'canonical_id IN (SELECT canonical_id FROM temp.votes_from WHERE volume = {number})')
            _volume(con, path, fill)
        for kind, table, _sql in _objects(con, 'hot'):
            if kind == 'table':
                _fill(con, 'hot', table)
        _finish(con, 'hot')
        return Path(out)


def _volume(con, path, use):
    """Tom dołączony na czas `use`. ATTACH i DETACH poza transakcją; docelowy plik jest roboczy, więc podział na transakcje nie szkodzi."""
    con.execute('COMMIT')
    _attach(con, path, 'tom')
    con.execute('BEGIN')
    use()
    con.execute('COMMIT')
    con.execute('DETACH tom')
    con.execute('BEGIN')


def digest(path):
    """Znaczenie bazy: {tabela: [wiersze, SHA-256 wszystkich wartości z rowid, w porządku klucza]} i definicje schematu. Ten sam
    wynik = te same wiersze, typy, rowid, tabele, indeksy, wyzwalacze i wersja, niezależnie od układu stron pliku."""
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True)) as con:
        tables = {}
        for kind, table, _sql in _objects(con, 'main'):
            if kind != 'table':
                continue
            names, order, rowid = _columns(con, 'main', table)
            total, count = hashlib.sha256(), 0
            for row in con.execute(f'SELECT {_quoted(["rowid", *names] if rowid else names)} FROM "{table}" ORDER BY {_quoted(order)}'):
                total.update(repr(row).encode('utf-8', 'surrogatepass'))
                count += 1
            tables[table] = [count, total.hexdigest()]
        return {'user_version': con.execute('PRAGMA user_version').fetchone()[0], 'tables': tables,
                'schema': sha(json.dumps(sorted(_objects(con, 'main'))).encode())}


def differences(one, other):
    """Nazwy tabel i części schematu, którymi różnią się dwa wyniki `digest`; pusta lista = bazy znaczą to samo."""
    mine, their = one['tables'], other['tables']
    return sorted([name for name in mine.keys() | their.keys() if mine.get(name) != their.get(name)]
                  + [name for name in ('schema', 'user_version') if one[name] != other[name]])


# ---------------------------------------------------------------- który miesiąc, jeden tom

def _day(moment):
    return moment.strftime('%Y-%m-%dT%H:%M:%SZ')


def _month_after(moment):
    return (moment.replace(day=1) + timedelta(days=32)).replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def due(db_path, now, last=None, keep_days=KEEP_DAYS):
    """(początek, koniec) najstarszego niezamkniętego miesiąca, który w całości ma ponad `keep_days` dni, albo None.
    `last`: koniec ostatniego tomu. Pierwszy tom zaczyna się od najstarszego wiersza."""
    if last:
        start = datetime.strptime(last, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc)
    else:
        with closing(sqlite3.connect(Path(db_path).resolve().as_uri() + '?mode=ro', uri=True)) as con:
            oldest = con.execute(OLDEST).fetchone()[0]
        if oldest is None:
            return None
        start = datetime.strptime(oldest[:10], '%Y-%m-%d').replace(tzinfo=timezone.utc)
    end = _month_after(start)
    return (start, end) if end <= now.astimezone(timezone.utc) - timedelta(days=keep_days) else None


def close(db_path, start, end, folder):
    """Zamyka historię [start, end): zwraca (ścieżka części gorącej, spakowany tom, wpis manifestu). Tom ponad PART_BYTES
    kończy się wcześniej, a resztę miesiąca zamknie następny. Wynik wychodzi stąd tylko wtedy, gdy baza złożona z powrotem ma
    dokładnie te same wiersze co `db_path`; pliku `db_path` nic tu nie zmienia."""
    folder = Path(folder)
    hot, volume, again = folder / 'goraca.sqlite3', folder / 'tom.sqlite3', folder / 'zlozona.sqlite3'
    while True:
        rows = split(db_path, _day(end), hot, volume)
        raw = volume.read_bytes()
        blob = lzma.compress(raw, format=lzma.FORMAT_XZ, check=lzma.CHECK_CRC64, preset=PRESET)
        if len(raw) <= RAW_READ_LIMIT and len(blob) <= PART_BYTES:
            break
        end = start + timedelta(days=(end - start).days // 2)
        if end <= start:
            raise VolumeError('jedna doba historii nie mieści się w tomie')
    wrong = differences(digest(db_path), digest(build(hot, [volume], again)))
    again.unlink()
    if wrong:
        raise VolumeError('złożona baza różni się od pierwotnej: ' + ', '.join(wrong))
    return hot, blob, {'until': _day(end), 'bytes': len(blob), 'sha256': sha(blob), 'raw_bytes': len(raw), 'raw_sha256': sha(raw),
                       'rows': rows}


def split_all(db_path, folder, now, last=None, keep_days=KEEP_DAYS):
    """Zamyka po kolei wszystkie należne miesiące kopii: (część gorąca, [(spakowany tom, wpis)])."""
    folder, current, closed = Path(folder), Path(db_path), []
    while month := due(current, now, last, keep_days):
        work = folder / f'krok-{len(closed)}'
        work.mkdir()
        hot, blob, entry = close(current, *month, work)
        if current != Path(db_path):
            current.unlink()
        current, last = hot, entry['until']
        closed.append((blob, entry))
    return current, closed


def unpack(blob, entry):
    if len(blob) != entry['bytes'] or sha(blob) != entry['sha256']:
        raise VolumeError('tom niezgodny z manifestem')
    try:
        decoder = lzma.LZMADecompressor(format=lzma.FORMAT_XZ, memlimit=XZ_MEMORY_LIMIT)
        raw = decoder.decompress(blob, max_length=entry['raw_bytes'] + 1)
    except (lzma.LZMAError, EOFError) as error:
        raise VolumeError('uszkodzony strumień xz tomu') from error
    if not decoder.eof or decoder.unused_data or len(raw) != entry['raw_bytes'] or sha(raw) != entry['raw_sha256']:
        raise VolumeError('tom po rozpakowaniu niezgodny z manifestem')
    return raw


# ---------------------------------------------------------------- narzędzie na kopiach

def _out(path):
    path = Path(path)
    if path.exists():
        raise SystemExit(f'{path} już istnieje; nic nie nadpisuję')
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def main(argv=None):
    parser = argparse.ArgumentParser(prog='runner.volumes', description='Podział kopii bazy GI na część gorącą i tomy historii.')
    commands = parser.add_subparsers(dest='command', required=True)
    one = commands.add_parser('split')
    one.add_argument('--db', type=Path, required=True)
    one.add_argument('--out', type=Path, required=True)
    one.add_argument('--today', type=date.fromisoformat, default=datetime.now(timezone.utc).date())
    two = commands.add_parser('merge')
    two.add_argument('--from', dest='source', type=Path, required=True)
    two.add_argument('--out', type=Path, required=True)
    three = commands.add_parser('prove')
    three.add_argument('one', type=Path)
    three.add_argument('other', type=Path)
    args = parser.parse_args(argv)
    if args.command == 'prove':
        pair = digest(args.one), digest(args.other)
        wrong = differences(*pair)
        print(json.dumps({'identical': not wrong, 'different': wrong, 'rows': {t: n for t, (n, _) in pair[0]['tables'].items()}}))
        return 1 if wrong else 0
    out = _out(args.out)
    with tempfile.TemporaryDirectory(dir=out.parent) as folder:         # gotowy wynik wchodzi na miejsce jedną zmianą nazwy
        ready = Path(folder) / 'wynik'
        if args.command == 'split':
            ready.mkdir()
            now = datetime(args.today.year, args.today.month, args.today.day, tzinfo=timezone.utc)
            whole = digest(args.db)
            hot, closed = split_all(args.db, folder, now)
            if not closed:
                raise SystemExit('żaden cały miesiąc nie jest jeszcze dość stary; nic nie zapisano')
            os.replace(hot, ready / 'goraca.sqlite3')
            entries = []
            for blob, entry in closed:
                name = f'tom-{entry["until"][:10]}.sqlite3.xz'
                (ready / name).write_bytes(blob)
                entries.append({**entry, 'file': name})
            hot_raw = (ready / 'goraca.sqlite3').read_bytes()
            (ready / 'tomy.json').write_text(json.dumps({'format': 'gi-volumes/1', 'hot': {'bytes': len(hot_raw), 'sha256': sha(hot_raw)},
                                                         'whole': whole, 'volumes': entries}, indent=1), encoding='utf-8')
            result = {'hot_bytes': len(hot_raw), 'volumes': [{k: e[k] for k in ('until', 'bytes', 'raw_bytes')} for e in entries]}
        else:
            manifest = json.loads((args.source / 'tomy.json').read_text(encoding='utf-8'))
            hot = args.source / 'goraca.sqlite3'
            if sha(hot.read_bytes()) != manifest['hot']['sha256']:
                raise SystemExit('część gorąca niezgodna z tomy.json; nic nie zapisano')
            whole = manifest.get('whole')
            if not isinstance(whole, dict) or not isinstance(whole.get('tables'), dict) or not {'schema', 'user_version'} <= whole.keys():
                raise SystemExit('brak skrótu całości w tomy.json; nic nie zapisano')
            paths = []
            for number, entry in enumerate(manifest['volumes']):
                paths.append(Path(folder) / f'{number}.sqlite3')
                paths[-1].write_bytes(unpack((args.source / entry['file']).read_bytes(), entry))
            build(hot, paths, ready)
            if wrong := differences(whole, digest(ready)):     # np. wpis tomu usunięty ze spisu
                raise SystemExit(f'złożona baza niezgodna z tomy.json: {", ".join(wrong)}; nic nie zapisano')
            result = {'full_bytes': ready.stat().st_size, 'volumes': len(paths)}
        os.replace(ready, out)
    print(json.dumps(result))
    return 0


def cli():
    try:
        return main()
    except (Inconsistent, sqlite3.Error, OSError, ValueError, KeyError) as error:
        raise SystemExit(f'{error} — nic nie zapisano') from None


if __name__ == '__main__':
    sys.exit(cli())
