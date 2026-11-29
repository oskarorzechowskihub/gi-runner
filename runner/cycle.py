"""GI poza komputerem (DEC-15): jeden cykl zbierania źródeł w GitHub Actions; baza między cyklami w KV (przez pośrednika gi-store).

python -m runner.cycle      (zmienne: GI_STORE_URL, GI_STORE_TOKEN)
Kroki i zabezpieczenia:
- pobierz bazę + meta; zgodność sumy SHA-256 z meta (inaczej STOP, nic nie zapisuje);
- `gi_sources run --due` — gi_sources sam pilnuje terminów źródeł (wznowienie po przerwie = zaległe źródła są „due”),
  deduplikacji (stałe identyfikatory rekordów) i ponowień z odstępem po błędach źródeł;
- przed zapisem PRAGMA integrity_check; poprzednia baza zostaje jako gi/db.prev.sqlite3.gz; meta zapisywana warunkowo
  (If-Generation = generacja z początku cyklu; inny zapisujący → 409 → nic nie nadpisuje);
- po 19:45 UTC (20:45 czasu polskiego zimą) raz dziennie pakiet `gi_sources brief` od końca poprzedniego pakietu → gi/brief/<data>.json/.md.
Logi bez treści rekordów (repozytorium publiczne): tylko liczby i statusy.
"""
import gzip, hashlib, json, os, sqlite3, subprocess, sys, tempfile, time
from pathlib import Path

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
    meta = json.loads(kv.get(KEY_META) or b'{}')
    gen = int(meta.get('generation', 0))
    DATA.mkdir(parents=True, exist_ok=True)
    blob = kv.get(KEY_DB)
    if blob is None and gen:
        print(json.dumps({'error': 'brak bazy w KV przy generacji > 0'})); return 2
    if blob is not None:
        raw = gzip.decompress(blob)
        if meta.get('sha256') and hashlib.sha256(raw).hexdigest() != meta['sha256']:
            print(json.dumps({'error': 'suma kontrolna bazy z KV niezgodna — nic nie zapisuję'})); return 3
        DB.write_bytes(raw)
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
    if blob is not None:
        kv.put(KEY_PREV, blob)
    kv.put(KEY_DB, gzip.compress(raw, 6))
    new_meta = {**meta, 'generation': gen + 1, 'sha256': hashlib.sha256(raw).hexdigest(), 'bytes': len(raw),
                'at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), 'run': os.environ.get('GITHUB_RUN_ID', 'local'), 'summary': summary}
    try:
        kv.put(KEY_META, json.dumps(new_meta).encode(), if_generation=gen)
    except Conflict:
        kv.put(KEY_DB, blob) if blob is not None else None  # przywróć bazę zgodną z cudzą meta
        print(json.dumps({**summary, 'error': 'konflikt generacji przy zapisie meta — przywrócono poprzednią bazę'})); return 4
    print(json.dumps({**summary, 'generation': gen + 1, 'db_bytes': len(raw)}))
    return 0 if r.returncode == 0 else 1


if __name__ == '__main__':
    sys.exit(main())
