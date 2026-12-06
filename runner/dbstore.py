"""Format bazy GI w KV (DEC-17, wariant 1) — wspólny dla zapisującego (runner.cycle) i wszystkich czytelników.

Dwa układy, rozpoznawane po `gi/meta.json`:
- `gzip-legacy` (dotychczasowy): meta bez pola `store`; baza = jedna wartość `gi/db.sqlite3.gz`, poprzednia = `gi/db.prev.sqlite3.gz`.
- `xz-ab` (krok 0 przy 1 części, krok 1 przy N części): meta.store = {format: gi-db/2, encoding: xz, slot: A|B,
  parts: [{key, bytes, sha256}], stored_bytes}. Skompresowany strumień xz pocięty na części `gi/db/<slot>/<i>.xz` (≤ PART_BYTES).
  Zapis naprzemienny A/B: nowa generacja trafia do slotu, na który NIE wskazuje bieżąca meta, a meta (manifest) zapisywana jest
  na końcu, warunkowo (If-Generation). Poprzednia generacja zostaje nietknięta w drugim slocie (meta.prev_store) — bez kopii `prev`.
Czytelnik zawsze: meta → części → suma każdej części → złożenie → dekompresja → suma i rozmiar całości z meta. Każda
niezgodność = `Inconsistent` (nic nie jest zwracane częściowo); `load_consistent` ponawia z odstępem (KV: spójność ostateczna).
Tylko biblioteka standardowa.
"""
import gzip, hashlib, json, lzma, time

LEGACY_DB, LEGACY_PREV, META = 'gi/db.sqlite3.gz', 'gi/db.prev.sqlite3.gz', 'gi/meta.json'
FORMAT = 'gi-db/2'
MIB = 1024 * 1024
PART_BYTES = 20 * MIB          # zapas poniżej limitu 25 MiB na wartość KV
MAX_PARTS = 3                   # budżet zapisów konta (GI_MAGAZYN_KROKI_0_1_04XII.md §2): (N + 2) × 96 + briefy ≤ ~500/dobę
WARN_BYTES, ALARM_BYTES = 15 * MIB, 20 * MIB   # gzip-legacy: próg na jedyną wartość bazy (limit KV 25 MiB) — alarm w chmurze
CAP_WARN, CAP_ALARM = 0.75, 0.9                 # xz-ab: zajętość pułapu MAX_PARTS × PART_BYTES — alarm w chmurze


class Inconsistent(Exception):
    """Meta i dane nie tworzą jednej spójnej generacji (w trakcie zapisu, spójność ostateczna KV albo uszkodzenie)."""


class TooLarge(Exception):
    """Baza po kompresji przekracza MAX_PARTS × PART_BYTES — nic nie zapisano."""


def sha(data):
    return hashlib.sha256(data).hexdigest()


def layout(meta):
    store = (meta or {}).get('store')
    if not store:
        return 'gzip-legacy'
    if store.get('format') != FORMAT or store.get('encoding') != 'xz' or store.get('slot') not in ('A', 'B') or not store.get('parts'):
        raise Inconsistent('nieznany opis magazynu w meta')
    return 'xz-ab'


def part_key(slot, i):
    return f'gi/db/{slot}/{i}.xz'


def read_db(get, meta):
    """Zwraca surowe bajty SQLite dla generacji opisanej w meta albo zgłasza Inconsistent. `get(key) -> bytes | None`."""
    if layout(meta) == 'gzip-legacy':
        blob = get(LEGACY_DB)
        if blob is None:
            raise Inconsistent('brak gi/db.sqlite3.gz')
        try:
            raw = gzip.decompress(blob)
        except (OSError, EOFError) as e:
            raise Inconsistent('uszkodzony gzip') from e
    else:
        chunks = []
        for p in meta['store']['parts']:
            data = get(p['key'])
            if data is None or len(data) != p['bytes'] or sha(data) != p['sha256']:
                raise Inconsistent(f'część {p["key"]} niezgodna z manifestem')
            chunks.append(data)
        try:
            raw = lzma.decompress(b''.join(chunks), format=lzma.FORMAT_XZ)
        except lzma.LZMAError as e:
            raise Inconsistent('uszkodzony strumień xz') from e
    if meta.get('sha256') and (sha(raw) != meta['sha256'] or len(raw) != meta.get('bytes', len(raw))):
        raise Inconsistent('suma lub rozmiar bazy niezgodne z meta')
    return raw


def load_consistent(get, tries=4, wait=20.0, sleep=time.sleep):
    """Stabilna para (meta, baza): meta przed i po odczycie identyczna, wszystkie sumy zgodne. Ponawia przy Inconsistent."""
    last = None
    for attempt in range(tries):
        meta = json.loads(get(META) or b'{}')
        if not meta.get('generation'):
            return meta, None
        try:
            raw = read_db(get, meta)
            if json.loads(get(META) or b'{}') == meta:
                return meta, raw
            last = Inconsistent('meta zmieniła się w trakcie odczytu')
        except Inconsistent as e:
            last = e
        if attempt + 1 < tries:
            sleep(wait)
    raise last


def compress(raw, encoding):
    if encoding == 'gzip':
        return gzip.compress(raw, 6)
    return lzma.compress(raw, format=lzma.FORMAT_XZ, check=lzma.CHECK_CRC64, preset=6)


def stage_xz(raw, meta, part_bytes=PART_BYTES, max_parts=MAX_PARTS):
    """Przygotowuje zapis xz-ab: (store, [(key, data)]). Nic nie zapisuje."""
    comp = compress(raw, 'xz')
    n = max(1, -(-len(comp) // part_bytes))
    if n > max_parts:
        raise TooLarge(f'{len(comp)} B po xz = {n} części > {max_parts}')
    cur = (meta.get('store') or {}).get('slot')
    slot = 'B' if cur == 'A' else 'A'
    chunks = [comp[i * part_bytes:(i + 1) * part_bytes] for i in range(n)]
    parts = [(part_key(slot, i), c) for i, c in enumerate(chunks)]
    store = {'format': FORMAT, 'encoding': 'xz', 'slot': slot, 'stored_bytes': len(comp),
             'parts': [{'key': k, 'bytes': len(c), 'sha256': sha(c)} for k, c in parts]}
    return store, parts


def size_alarm(largest_value, total_stored, kind='gzip-legacy', max_parts=None, part_bytes=None):
    """'ok' | 'warn' | 'alarm'.
    gzip-legacy: jedyna wartość bazy względem progów WARN_BYTES / ALARM_BYTES (limit KV 25 MiB na wartość).
    xz-ab: każda część ma z konstrukcji ≤ PART_BYTES (< 25 MiB), więc pełna część przy ≥ 2 częściach to stan normalny —
    liczy się tylko zajętość pułapu MAX_PARTS × PART_BYTES (CAP_WARN / CAP_ALARM); po jego przekroczeniu stage_xz → TooLarge."""
    if kind == 'xz-ab':
        used = total_stored / ((max_parts or MAX_PARTS) * (part_bytes or PART_BYTES))
        return 'alarm' if used >= CAP_ALARM else 'warn' if used >= CAP_WARN else 'ok'
    if largest_value >= ALARM_BYTES:
        return 'alarm'
    return 'warn' if largest_value >= WARN_BYTES else 'ok'


def restore_prev_meta(meta, now):
    """Meta przywracająca poprzednią generację z drugiego slotu (xz-ab). Nowa generacja = bieżąca + 1 (CAS jak przy zwykłym zapisie);
    bieżąca (wycofywana) zostaje w prev_store, więc przywrócenie też da się cofnąć. Nic nie zapisuje."""
    p = meta.get('prev_store')
    if layout(meta) != 'xz-ab' or not p or not p.get('sha256'):
        raise Inconsistent('brak poprzedniej generacji xz w drugim slocie')
    store = {k: p[k] for k in ('format', 'encoding', 'slot', 'stored_bytes', 'parts')}
    cur = {**meta['store'], 'generation': meta['generation'], 'sha256': meta.get('sha256'), 'bytes': meta.get('bytes')}
    return {**meta, 'generation': meta['generation'] + 1, 'sha256': p['sha256'], 'bytes': p['bytes'], 'at': now,
            'run': 'restore-prev', 'store': store, 'prev_store': cur, 'restored_generation': p['generation']}


def restore_file_plan(raw, meta, now):
    """Odtworzenie z kopii niezależnej (plik .sqlite3 / .xz / .gz): (nowa meta, [(klucz, dane)]) w wolnym slocie xz-ab.
    Wymaga czytelników zgodnych z xz-ab. Bieżąca generacja (jeśli xz-ab) zostaje w prev_store. Nic nie zapisuje."""
    import sqlite3, tempfile
    from pathlib import Path
    with tempfile.TemporaryDirectory() as t:
        p = Path(t) / 'kopia.sqlite3'
        p.write_bytes(raw)
        con = sqlite3.connect(p.as_uri() + '?mode=ro', uri=True)
        try:
            check = con.execute('PRAGMA integrity_check').fetchone()[0]
        finally:
            con.close()
    if check != 'ok':
        raise Inconsistent('kopia nie przechodzi PRAGMA integrity_check')
    store, parts = stage_xz(raw, meta)
    gen = int(meta.get('generation', 0))
    new = {**meta, 'generation': gen + 1, 'sha256': sha(raw), 'bytes': len(raw), 'at': now, 'run': 'restore-file',
           'store': store, 'restored_from': 'file'}
    if layout(meta) == 'xz-ab' and meta.get('sha256'):
        new['prev_store'] = {**meta['store'], 'generation': gen, 'sha256': meta['sha256'], 'bytes': meta.get('bytes')}
    else:
        new.pop('prev_store', None)
    return new, parts


def main(argv=None):
    """python -m runner.dbstore check                           → (tylko odczyt) generacja, układ, rozmiary, zgodność sum
       python -m runner.dbstore restore-prev [--apply]          → powrót do poprzedniej generacji xz z drugiego slotu
       python -m runner.dbstore restore-file <plik> [--apply]   → odtworzenie z kopii niezależnej (.sqlite3/.xz/.gz)
       Bez --apply: tylko sprawdzenie (nic nie zapisuje). Z --apply: części, potem meta warunkowo (If-Generation).
       --apply tylko przy wstrzymanym cyklu (GI_CYCLE_PAUSED=1): cykl w trakcie pisze do slotu, na który nie wskazuje meta —
       tego samego, którego używa przywracanie — i mógłby nadpisać przywróconą generację, zanim przegra zapis meta."""
    import os, sys
    from pathlib import Path
    from .kv import KV
    args = argv if argv is not None else sys.argv[1:]
    if not args or args[0] not in ('check', 'restore-prev', 'restore-file') or (args[0] == 'restore-file' and len(args) < 2):
        raise SystemExit(main.__doc__)
    if '--apply' in args and os.environ.get('GI_CYCLE_PAUSED') != '1':
        raise SystemExit('--apply tylko przy wstrzymanym cyklu: `gh workflow disable gi.yml`, poczekać na koniec bieżącego '
                         'przebiegu, potem GI_CYCLE_PAUSED=1; po sprawdzeniu (`check`) `gh workflow enable gi.yml`.')
    kv = KV.from_env()
    if args[0] == 'check':
        meta, raw = load_consistent(kv.get)
        store = meta.get('store') or {}
        print(json.dumps({'generation': meta.get('generation'), 'layout': layout(meta), 'db_bytes': len(raw) if raw else 0,
                          'stored_bytes': store.get('stored_bytes'), 'parts': len(store.get('parts', [])) or 1, 'consistent': True}))
        return
    meta = json.loads(kv.get(META) or b'{}')  # bieżąca generacja może być uszkodzona — właśnie dlatego przywracamy
    now = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
    if args[0] == 'restore-prev':
        new, puts = restore_prev_meta(meta, now), []
        read_db(kv.get, new)  # poprzednia generacja musi być w całości czytelna i zgodna, zanim meta na nią wskaże
    else:
        path = Path(args[1])
        data = path.read_bytes()
        raw = lzma.decompress(data) if path.suffix == '.xz' else gzip.decompress(data) if path.suffix == '.gz' else data
        new, puts = restore_file_plan(raw, meta, now)
    if '--apply' in args:
        for key, data in puts:
            kv.put(key, data)
        kv.put(META, json.dumps(new).encode(), if_generation=meta.get('generation', 0))
    print(json.dumps({'mode': args[0], 'from_generation': meta.get('generation'), 'new_generation': new['generation'],
                      'restored_generation': new.get('restored_generation'), 'parts': len(puts), 'applied': '--apply' in args}))


if __name__ == '__main__':
    main()
