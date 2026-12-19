"""Format bazy GI w KV (DEC-17, wariant 1) — wspólny dla zapisującego (runner.cycle) i wszystkich czytelników.

Dwa układy, rozpoznawane po `gi/meta.json`:
- `gzip-legacy` (dotychczasowy): meta bez pola `store`; baza = jedna wartość `gi/db.sqlite3.gz`, poprzednia = `gi/db.prev.sqlite3.gz`.
- `xz-ab` (krok 0 przy 1 części, krok 1 przy N części): meta.store = {format: gi-db/2, encoding: xz, slot: A|B,
  parts: [{key, bytes, sha256}], stored_bytes}. Skompresowany strumień xz pocięty na części `gi/db/<slot>/<i>.xz` (≤ PART_BYTES).
  Zapis naprzemienny A/B: nowa generacja trafia do slotu, na który NIE wskazuje bieżąca meta, a meta (manifest) zapisywana jest
  na końcu, warunkowo (If-Generation). Poprzednia generacja zostaje nietknięta w drugim slocie (meta.prev_store) — bez kopii `prev`.
Czytelnik zawsze: meta → części → suma każdej części → złożenie → dekompresja → suma i rozmiar całości z meta. Każda
niezgodność = `Inconsistent` (nic nie jest zwracane częściowo); `load_consistent` ponawia z odstępem (KV: spójność ostateczna).
Generacja przywrócona (restore-prev / restore-file) ma w meta `data_at` = czas danych (nie przywrócenia); czytelnicy z cutoffem
porównują z nim. Zwykły cykl usuwa pola przywrócenia (`restored_*`, `data_at`); prev_store niesie `data_at` swojej generacji.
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
KV_VALUE_LIMIT = 25 * MIB                       # twardy limit wartości Workers KV (jak runner/kv.py): gzip-legacy powyżej = odmowa przed zapisem
GH_ACTIVE = ('queued', 'in_progress', 'waiting', 'requested', 'pending')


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


def compress(raw, encoding, preset=6):
    if encoding == 'gzip':
        return gzip.compress(raw, 6)
    return lzma.compress(raw, format=lzma.FORMAT_XZ, check=lzma.CHECK_CRC64, preset=preset)


def stage_xz(raw, meta, part_bytes=PART_BYTES, max_parts=MAX_PARTS, preset=6):
    """Przygotowuje zapis xz-ab: (store, [(key, data)]). Nic nie zapisuje. preset 9 (DEC-17 krok 2, kompakcja): słownik
    64 MiB zamiast 8 MiB — czytelnik bez zmian, lzma.decompress bierze parametry ze strumienia."""
    comp = compress(raw, 'xz', preset)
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


def data_time(raw):
    """Czas danych w bazie: MAX(runs.finished_at) albo None (brak tabeli lub wierszy). Czyta kopię tymczasową tylko do odczytu."""
    import sqlite3, tempfile
    from pathlib import Path
    with tempfile.TemporaryDirectory() as t:
        p = Path(t) / 'kopia.sqlite3'
        p.write_bytes(raw)
        con = sqlite3.connect(p.as_uri() + '?mode=ro', uri=True)
        try:
            return con.execute('SELECT MAX(finished_at) FROM runs').fetchone()[0]
        except sqlite3.Error:
            return None
        finally:
            con.close()


def _when(text):
    from datetime import datetime
    return datetime.fromisoformat(text.replace('Z', '+00:00'))


def writers_stopped(run=None, workflow='gi.yml'):
    """Rzeczywiste potwierdzenie, że zapisujący w chmurze stoi (GI_CYCLE_PAUSED to tylko deklaracja operatora): przez `gh api`
    (repozytorium z bieżącego klonu) workflow cyklu jest wyłączony i ma 0 przebiegów queued/in_progress/waiting/requested/pending.
    Wyłączonego workflow nie da się uruchomić (dispatch z crona gi-store dostaje odmowę). Zwraca (ok, szczegóły).
    Zapisujących spoza GitHub (lokalne skrypty, PC) to nie obejmuje — potwierdza je operator wg planu przełączenia."""
    import subprocess
    run = run or subprocess.run
    base = 'repos/{owner}/{repo}/actions/workflows/' + workflow

    def api(path):
        r = run(['gh', 'api', path], capture_output=True, text=True, timeout=60)
        if r.returncode:
            raise SystemExit(f'gh api {path}: {(r.stderr or "").strip()[:200]} — nie da się potwierdzić zatrzymania; nic nie zapisano')
        return json.loads(r.stdout)
    state = api(base).get('state') or ''
    active = {s: int(api(f'{base}/runs?status={s}&per_page=1').get('total_count') or 0) for s in GH_ACTIVE}
    info = {'workflow': workflow, 'state': state, 'active_runs': {k: v for k, v in active.items() if v}}
    return state.startswith('disabled') and not any(active.values()), info


def restore_prev_meta(meta, now):
    """Meta przywracająca poprzednią generację z drugiego slotu (xz-ab). Nowa generacja = bieżąca + 1 (CAS jak przy zwykłym zapisie);
    bieżąca (wycofywana) zostaje w prev_store, więc przywrócenie też da się cofnąć. Nic nie zapisuje."""
    p = meta.get('prev_store')
    if layout(meta) != 'xz-ab' or not p or not p.get('sha256'):
        raise Inconsistent('brak poprzedniej generacji xz w drugim slocie')
    store = {k: p[k] for k in ('format', 'encoding', 'slot', 'stored_bytes', 'parts')}
    cur = {**meta['store'], 'generation': meta['generation'], 'sha256': meta.get('sha256'), 'bytes': meta.get('bytes'),
           'data_at': meta.get('data_at') or meta.get('at')}
    new = {**meta, 'generation': meta['generation'] + 1, 'sha256': p['sha256'], 'bytes': p['bytes'], 'at': now,
           'run': 'restore-prev', 'store': store, 'prev_store': cur, 'restored_generation': p['generation'], 'data_at': p.get('data_at')}
    new.pop('restored_from', None)
    return new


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
           'store': store, 'restored_from': 'file', 'data_at': data_time(raw)}
    new.pop('restored_generation', None)
    if layout(meta) == 'xz-ab' and meta.get('sha256'):
        new['prev_store'] = {**meta['store'], 'generation': gen, 'sha256': meta['sha256'], 'bytes': meta.get('bytes'),
                             'data_at': meta.get('data_at') or meta.get('at')}
    else:
        new.pop('prev_store', None)
    return new, parts


def main(argv=None):
    """python -m runner.dbstore check                             → (tylko odczyt) generacja, układ, rozmiary, zgodność sum, czas danych
                                                                    i czy powrót do gzip-legacy zmieści się w limicie wartości KV
       python -m runner.dbstore restore-prev [--apply …]          → powrót do poprzedniej generacji xz z drugiego slotu
       python -m runner.dbstore restore-file <plik> [--apply …]   → odtworzenie z kopii niezależnej (.sqlite3/.xz/.gz)
       Bez --apply: tylko sprawdzenie (nic nie zapisuje). Z --apply: części, potem meta warunkowo (If-Generation).
       --apply wymaga naraz:
       1) GI_CYCLE_PAUSED=1 — deklaracja operatora, że cykl wstrzymano (sama nie wystarcza);
       2) potwierdzenia w GitHub (gh, uruchamiać w klonie gi-runner): workflow gi.yml wyłączony i 0 przebiegów w kolejce
          lub w toku — cykl w trakcie pisze do slotu, na który nie wskazuje meta (tego samego, którego używa przywracanie);
       3) --not-before <cutoff ostatniego dostarczonego wydania, np. 2026-12-05T19:45:00Z> — przywracane dane nie mogą być
          starsze (fakty z dostarczonego wydania wróciłyby jako nowe) — albo świadomego --allow-older (decyzja właściciela)."""
    import os, sys
    from pathlib import Path
    from .kv import KV
    args = argv if argv is not None else sys.argv[1:]
    if not args or args[0] not in ('check', 'restore-prev', 'restore-file') or (args[0] == 'restore-file' and len(args) < 2):
        raise SystemExit(main.__doc__)
    apply, allow_older = '--apply' in args, '--allow-older' in args
    at = args.index('--not-before') + 1 if '--not-before' in args else 0
    floor = args[at] if 0 < at < len(args) else None
    if apply:
        if os.environ.get('GI_CYCLE_PAUSED') != '1':
            raise SystemExit('--apply tylko przy wstrzymanym cyklu: `gh workflow disable gi.yml`, poczekać na koniec bieżącego '
                             'przebiegu, potem GI_CYCLE_PAUSED=1; po sprawdzeniu (`check`) `gh workflow enable gi.yml`.')
        if floor is None and not allow_older:
            raise SystemExit('--apply wymaga --not-before <cutoff ostatniego dostarczonego wydania> albo świadomego --allow-older '
                             '(decyzja właściciela) — ciągłość dostaw redakcyjnych; nic nie zapisano')
        stopped, info = writers_stopped()
        if not stopped:
            raise SystemExit(f'zapisujący nie jest zatrzymany (GitHub: {json.dumps(info)}) — nic nie zapisano')
    kv = KV.from_env()
    if args[0] == 'check':
        meta, raw = load_consistent(kv.get)
        store = meta.get('store') or {}
        report = {'generation': meta.get('generation'), 'layout': layout(meta), 'db_bytes': len(raw) if raw else 0,
                  'stored_bytes': store.get('stored_bytes'), 'parts': len(store.get('parts', [])) or 1, 'consistent': True,
                  'data_at': meta.get('data_at') or meta.get('at')}
        if raw:  # powrót do gzip-legacy tylko gdy baza nadal mieści się w limicie wartości KV (cykl i tak odmówi powyżej)
            gz = len(compress(raw, 'gzip'))
            report['legacy_gzip_bytes'] = gz
            report['legacy_rollback'] = 'over-kv-limit' if gz > KV_VALUE_LIMIT else size_alarm(gz, gz)
        print(json.dumps(report))
        return
    meta = json.loads(kv.get(META) or b'{}')  # bieżąca generacja może być uszkodzona — właśnie dlatego przywracamy
    now = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
    if args[0] == 'restore-prev':
        new, puts = restore_prev_meta(meta, now), []
        raw = read_db(kv.get, new)  # poprzednia generacja musi być w całości czytelna i zgodna, zanim meta na nią wskaże
        new['data_at'] = new.get('data_at') or data_time(raw)  # prev_store sprzed tej zmiany nie ma data_at
    else:
        path = Path(args[1])
        data = path.read_bytes()
        raw = lzma.decompress(data) if path.suffix == '.xz' else gzip.decompress(data) if path.suffix == '.gz' else data
        new, puts = restore_file_plan(raw, meta, now)
    older = floor is not None and (not new.get('data_at') or _when(new['data_at']) < _when(floor))
    if apply:
        if older and not allow_older:
            raise SystemExit(f"przywracane dane sięgają {new.get('data_at')} — wcześniej niż --not-before {floor}: fakty z dostarczonego "
                             'wydania wróciłyby jako nowe; potrzebna decyzja właściciela (--allow-older) — nic nie zapisano')
        for key, data in puts:
            kv.put(key, data)
        kv.put(META, json.dumps(new).encode(), if_generation=meta.get('generation', 0))
    print(json.dumps({'mode': args[0], 'from_generation': meta.get('generation'), 'new_generation': new['generation'],
                      'restored_generation': new.get('restored_generation'), 'data_at': new.get('data_at'), 'not_before': floor,
                      'older_than_not_before': older, 'parts': len(puts), 'applied': apply}))


if __name__ == '__main__':
    main()
