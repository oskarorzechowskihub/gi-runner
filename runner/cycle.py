"""GI poza komputerem (DEC-15): jeden cykl zbierania źródeł w GitHub Actions; baza między cyklami w KV (przez pośrednika gi-store).

python -m runner.cycle      (zmienne: GI_STORE_URL, GI_STORE_TOKEN)
Kroki i zabezpieczenia:
- pobierz bazę + meta; zgodność sumy SHA-256 z meta (inaczej STOP, nic nie zapisuje);
- `gi_sources run --due` — gi_sources sam pilnuje terminów źródeł (wznowienie po przerwie = zaległe źródła są „due”),
  deduplikacji (stałe identyfikatory rekordów) i ponowień z odstępem po błędach źródeł;
- przed zapisem PRAGMA integrity_check; poprzednia baza zostaje jako gi/db.prev.sqlite3.gz; meta zapisywana warunkowo
  (If-Generation = generacja z początku cyklu; inny zapisujący → 409 → nic nie nadpisuje);
- po 19:45 UTC (20:45 czasu polskiego zimą) raz dziennie pakiet `gi_sources brief` od końca poprzedniego pakietu → gi/brief/<data>.json/.md.
Format bazy w KV (DEC-17): runner.dbstore. Odczyt rozpoznaje układ po meta (gzip-legacy albo xz-ab). Zapis wg GI_DB_LAYOUT:
`gzip-legacy` (domyślnie — zachowanie sprzed DEC-17) albo `xz-ab` (części xz w slocie A/B, meta jako manifest zapisywany na końcu).
Powrót: GI_DB_LAYOUT=gzip-legacy — następny cykl czyta bazę z xz i zapisuje ją znów jako gi/db.sqlite3.gz — tylko gdy gzip
(i odtwarzany prev) mieści się w limicie wartości KV; inaczej nic nie zapisuje (kod 7), a meta zostaje na xz-ab.
Zwykła generacja usuwa z meta pola przywrócenia (restored_generation, restored_from, data_at).
Przełącznik w chmurze: zmienna repozytorium GI_DB_LAYOUT, przekazywana do kroku cyklu w .github/workflows/gi.yml.
Alarm rozmiaru w chmurze (po udanym zapisie — dane są bezpieczne): gzip-legacy — ::warning:: od 15 MiB, ::error:: i kod 6 od 20 MiB;
xz-ab — ::warning:: od 75 %, ::error:: i kod 6 od 90 % pułapu MAX_PARTS × PART_BYTES.
Logi bez treści rekordów (repozytorium publiczne): tylko liczby i statusy.
"""
import gzip, hashlib, json, os, sqlite3, subprocess, sys, tempfile, time
from pathlib import Path

from . import dbstore
from .kv import KV, Conflict

# gi_sources odmawia katalogu danych wewnątrz swojego kodu — domyślnie katalog tymczasowy poza repozytorium
DATA = Path(os.environ.get('GI_DATA_DIR') or Path(tempfile.gettempdir()) / 'gi-runner-data').resolve()
DB = DATA / 'gi_sources.sqlite3'
KEY_DB, KEY_PREV, KEY_META = 'gi/db.sqlite3.gz', 'gi/db.prev.sqlite3.gz', 'gi/meta.json'
BRIEF_AFTER = os.environ.get('GI_BRIEF_AFTER_UTC', '19:45')


def gi(*args, timeout=1500):
    return subprocess.run([sys.executable, '-m', 'gi_sources', '--data-dir', str(DATA), *args], capture_output=True, text=True,
                          encoding='utf-8', errors='replace', timeout=timeout)


def main() -> int:
    kv = KV.from_env()
    want_layout = os.environ.get('GI_DB_LAYOUT') or 'gzip-legacy'   # pusta zmienna = domyślnie
    if want_layout not in ('gzip-legacy', 'xz-ab'):
        print(json.dumps({'error': f'nieznany GI_DB_LAYOUT={want_layout}'})); return 2
    try:
        meta, prev_raw = dbstore.load_consistent(kv.get, wait=float(os.environ.get('GI_CONSISTENCY_WAIT', '20')))
    except dbstore.Inconsistent as e:
        print(json.dumps({'error': f'baza w KV niespójna z meta ({e}) — nic nie zapisuję'})); return 3
    gen = int(meta.get('generation', 0))
    DATA.mkdir(parents=True, exist_ok=True)
    blob = kv.get(KEY_DB) if dbstore.layout(meta) == 'gzip-legacy' else None  # tylko do kopii prev i przywrócenia przy konflikcie
    if blob is not None and prev_raw is not None and meta.get('sha256'):
        try:  # drugi odczyt KV nie jest sprawdzony przez load_consistent (spójność ostateczna): prev = dokładnie zweryfikowana generacja
            same = hashlib.sha256(gzip.decompress(blob)).hexdigest() == meta['sha256']
        except (OSError, EOFError):
            same = False
        if not same:
            blob = gzip.compress(prev_raw, 6)
    if prev_raw is not None:
        DB.write_bytes(prev_raw)
    t0 = time.time()
    r = gi(*os.environ.get('GI_RUN_ARGS', 'run --due').split())
    summary = {'exit': r.returncode, 'seconds': round(time.time() - t0, 1)}
    if r.returncode:  # komunikat błędu (bez danych rekordów) do diagnozy
        summary['stderr_tail'] = r.stderr.strip()[-300:]
    try:
        out = json.loads(r.stdout)
        runs = [x for x in (out if isinstance(out, list) else out.get('runs', [out])) if isinstance(x, dict)]
        summary.update(sources=len(runs), records_new=sum(int(x.get('records_new') or 0) for x in runs),
                       statuses={s: sum(1 for x in runs if x.get('status') == s) for s in {x.get('status') for x in runs}})
    except Exception:  # noqa: BLE001
        summary['stdout_bytes'] = len(r.stdout)
    # pakiet dzienny (raz na datę UTC, po godzinie zamknięcia)
    today, now_hm = time.strftime('%Y-%m-%d', time.gmtime()), time.strftime('%H:%M', time.gmtime())
    brief_key = f'gi/brief/{today}.json'
    if now_hm >= BRIEF_AFTER and meta.get('last_brief_date') != today and os.environ.get('GI_BRIEF', '1') == '1':
        since = meta.get('last_brief_until') or os.environ.get('GI_BRIEF_SINCE', '')
        if since:
            outdir = DATA / 'brief'
            b = gi('brief', '--since', since, '--out', str(outdir), timeout=600)
            if b.returncode == 0:
                info = json.loads(b.stdout)
                kv.put(brief_key, Path(info['json']).read_bytes())
                kv.put(f'gi/brief/{today}.md', Path(info['markdown']).read_bytes())
                meta['last_brief_date'], meta['last_brief_until'] = today, time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
                summary['brief'] = info.get('counts')
            else:
                summary['brief_error'] = b.returncode
    con = sqlite3.connect(DB)
    con.execute('PRAGMA wal_checkpoint(TRUNCATE)')
    check = con.execute('PRAGMA integrity_check').fetchone()[0]
    con.close()
    if check != 'ok':
        print(json.dumps({**summary, 'error': 'integrity_check: ' + str(check)[:80] + ' — nie zapisuję'})); return 5
    raw = DB.read_bytes()
    if r.returncode and hashlib.sha256(raw).hexdigest() == meta.get('sha256') and 'brief' not in summary:
        print(json.dumps({**summary, 'note': 'błąd cyklu bez zmian w bazie — nic nie zapisuję'})); return 1
    if int(json.loads(kv.get(KEY_META) or b'{}').get('generation', 0)) != gen:
        print(json.dumps({**summary, 'error': 'ktoś zapisał bazę w trakcie cyklu — nie nadpisuję'})); return 4
    new_meta = {**meta, 'generation': gen + 1, 'sha256': hashlib.sha256(raw).hexdigest(), 'bytes': len(raw),
                'at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), 'run': os.environ.get('GITHUB_RUN_ID', 'local'), 'summary': summary}
    for k in ('restored_generation', 'restored_from', 'data_at'):   # zwykła generacja = dane bieżące, nie przywrócone
        new_meta.pop(k, None)
    writes = 2 if 'brief' in summary else 0
    if want_layout == 'xz-ab':
        try:
            store, parts = dbstore.stage_xz(raw, meta)
        except dbstore.TooLarge as e:
            print(f'::error::Baza GI za duża na budżet części KV ({e}) — nic nie zapisano; potrzebny krok 2 magazynu')
            print(json.dumps({**summary, 'error': 'baza za duża na budżet części — nic nie zapisano'})); return 7
        for key, data in parts:          # części najpierw, do slotu, na który nie wskazuje bieżąca meta
            kv.put(key, data)
        new_meta['store'] = store
        new_meta.pop('prev', None)      # w xz-ab proweniencję poprzedniej generacji niesie prev_store
        if meta.get('store'):
            new_meta['prev_store'] = {**meta['store'], 'generation': gen, 'sha256': meta.get('sha256'), 'bytes': meta.get('bytes'),
                                      'data_at': meta.get('data_at') or meta.get('at')}
        else:
            new_meta.pop('prev_store', None)
        largest, total, writes = max(p['bytes'] for p in store['parts']), store['stored_bytes'], writes + len(parts) + 1
    else:
        gz = gzip.compress(raw, 6)
        prev_gz = gzip.compress(prev_raw, 6) if blob is None and prev_raw is not None else None  # powrót z xz-ab
        if max(len(gz), len(prev_gz or b'')) > dbstore.KV_VALUE_LIMIT:  # sprawdzone przed pierwszym zapisem
            print(f'::error::Baza GI jako gzip ({len(gz)} B) przekracza limit wartości KV — nic nie zapisano; '
                  'gzip-legacy (także powrót z xz-ab) niemożliwy, potrzebny układ xz-ab (DEC-17)')
            print(json.dumps({**summary, 'error': 'gzip powyżej limitu wartości KV — nic nie zapisano'})); return 7
        if blob is not None:
            kv.put(KEY_PREV, blob)
        elif prev_gz is not None:       # powrót z xz-ab: poprzednia generacja jako gzip, czytelnicy legacy znów mają prev
            kv.put(KEY_PREV, prev_gz)
        written_prev = blob if blob is not None else prev_gz
        if written_prev is not None and meta.get('sha256'):  # proweniencja prev w meta (jak prev_store w xz-ab)
            new_meta['prev'] = {'generation': gen, 'sha256': meta['sha256'], 'bytes': meta.get('bytes'),
                                'gzip_sha256': hashlib.sha256(written_prev).hexdigest(), 'gzip_bytes': len(written_prev),
                                'data_at': meta.get('data_at') or meta.get('at')}
        else:
            new_meta.pop('prev', None)
        kv.put(KEY_DB, gz)
        new_meta.pop('store', None); new_meta.pop('prev_store', None)
        largest = total = len(gz)
        writes += (2 if prev_raw is not None else 1) + 1
    new_meta['size_state'] = state = dbstore.size_alarm(largest, total, want_layout)
    try:
        kv.put(KEY_META, json.dumps(new_meta).encode(), if_generation=gen)
    except Conflict:
        if want_layout == 'gzip-legacy' and blob is not None:
            kv.put(KEY_DB, blob)  # przywróć bazę zgodną z cudzą meta (w xz-ab części w drugim slocie nie są przez nikogo wskazane)
        print(json.dumps({**summary, 'error': 'konflikt generacji przy zapisie meta — bieżąca baza nienaruszona'})); return 4
    print(json.dumps({**summary, 'generation': gen + 1, 'db_bytes': len(raw), 'layout': want_layout, 'stored_bytes': total,
                      'largest_value': largest, 'kv_writes': writes, 'size_state': state}))
    if state == 'alarm':
        print(f'::error::Magazyn GI ({want_layout}): największa wartość {largest} B, razem {total} B — próg alarmu (DEC-17); wymagany następny krok')
        return 6
    if state == 'warn':
        print(f'::warning::Magazyn GI ({want_layout}): największa wartość {largest} B, razem {total} B — próg ostrzeżenia '
              f'(gzip-legacy: 15 MiB na wartość; xz-ab: 75 % pułapu części) (DEC-17)')
    return 0 if r.returncode == 0 else 1


if __name__ == '__main__':
    sys.exit(main())
