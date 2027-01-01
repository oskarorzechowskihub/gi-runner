"""Format bazy GI w KV (DEC-17, wariant 1) — wspólny dla zapisującego (runner.cycle) i wszystkich czytelników.

Trzy układy, rozpoznawane po `gi/meta.json`:
- `gzip-legacy` (dotychczasowy): meta bez pola `store`; baza = jedna wartość `gi/db.sqlite3.gz`, poprzednia = `gi/db.prev.sqlite3.gz`.
- `xz-ab` (krok 0 przy 1 części, krok 1 przy N części): meta.store = {format: gi-db/2, encoding: xz, slot: A|B,
  parts: [{key, bytes, sha256}], stored_bytes}. Skompresowany strumień xz pocięty na części `gi/db/<slot>/<i>.xz` (≤ PART_BYTES).
  Zapis naprzemienny A/B: nowa generacja trafia do slotu, na który NIE wskazuje bieżąca meta, a meta (manifest) zapisywana jest
  na końcu, warunkowo (If-Generation). Poprzednia generacja zostaje nietknięta w drugim slocie (meta.prev_store) — bez kopii `prev`.
- `xz-gen` (runner.generations; przygotowany, wyłączony): ten sam manifest w formacie gi-db/3, ale slot to niepowtarzalna nazwa
  generacji `g/<numer>-<16 hex>`, której nic nie nadpisuje. Meta wymienia trzy generacje: store, prev_store i third_store,
  a w `retired` te, które z niej wypadły i czekają na usunięcie.
Czytelnik zawsze: meta → części → suma każdej części → złożenie → dekompresja → suma i rozmiar całości z meta. Każda
niezgodność = `Inconsistent` (nic nie jest zwracane częściowo); `load_consistent` ponawia z odstępem (KV: spójność ostateczna).
Generacja przywrócona (restore-prev / restore-file) ma w meta `data_at` = czas danych (nie przywrócenia); czytelnicy z cutoffem
porównują z nim. Zwykły cykl usuwa pola przywrócenia (`restored_*`, `data_at`); prev_store niesie `data_at` swojej generacji.
Tylko biblioteka standardowa.
"""
import functools, gzip, hashlib, io, json, lzma, re, time, zlib

LEGACY_DB, LEGACY_PREV, META = 'gi/db.sqlite3.gz', 'gi/db.prev.sqlite3.gz', 'gi/meta.json'
FORMAT = 'gi-db/2'
FORMAT_GEN = 'gi-db/3'         # xz-gen: osobny numer, żeby kod, który zna tylko sloty A/B, odmówił odczytu, zamiast zgadywać
GEN_SLOT = re.compile(r'g/[1-9][0-9]{0,9}-[0-9a-f]{16}')
PENDING = 'gi/db/g/pending.json'   # xz-gen: spis zapisów w toku (runner.generations)
POINTED = {'current': 'store', 'prev': 'prev_store', 'third': 'third_store'}   # generacje wskazywane przez meta
MIB = 1024 * 1024
PART_BYTES = 20 * MIB          # zapas poniżej limitu 25 MiB na wartość KV
MAX_PARTS = 3                   # budżet zapisów konta (GI_MAGAZYN_KROKI_0_1_04XII.md §2): (N + 2) × 96 + briefy ≤ ~500/dobę
WARN_BYTES, ALARM_BYTES = 15 * MIB, 20 * MIB   # gzip-legacy: próg na jedyną wartość bazy (limit KV 25 MiB) — alarm w chmurze
CAP_WARN, CAP_ALARM = 0.75, 0.9                 # zajętość pułapu części xz-ab albo limitu odczytu, co bliżej (size_alarm)
KV_VALUE_LIMIT = 25 * MIB                       # twardy limit wartości Workers KV (jak runner/kv.py): gzip-legacy powyżej = odmowa przed zapisem
# Read-side safety budgets, separate from the writer's three-part budget. The
# 64-part ceiling preserves historical small-part fixtures; byte total stays at
# the writer's full capacity. 512 MiB is a candidate safety ceiling (no rollout
# before checking actual current/prev size and approved growth forecast). The
# writer refuses a larger database (stage_xz) and size_alarm counts towards it:
# otherwise a cycle would commit a generation that no reader accepts.
META_READ_LIMIT = 1024 * 1024
RAW_READ_LIMIT = 512 * MIB
READ_PART_LIMIT = 64
STORED_READ_LIMIT = MAX_PARTS * PART_BYTES
READ_VALUE_LIMIT = 25 * MIB   # read protocol ceiling; writer policy is KV_VALUE_LIMIT
XZ_MEMORY_LIMIT = 128 * MIB  # supports the existing preset 9 / 64 MiB dictionary
GH_ACTIVE = ('queued', 'in_progress', 'waiting', 'requested', 'pending')
REFUSAL = 'save_refused'       # pole w podsumowaniu cyklu i w raportach: notatka o bazie, która nie zmieściła się w magazynie
# Notatka leży osobno, a nie w meta: przy opóźnionej widoczności KV meta z notatką mogłaby cofnąć nowszy zapis. Pośrednik
# dopuszcza tylko nazwy ze swojej listy, a z tej nikt inny nie korzysta.
REFUSAL_KEY = 'gi/lease.json'
REFUSAL_RETRY = 30 * 60, 6 * 3600    # s: przerwa po pierwszej odmowie i najdłuższa; podwajana jak przerwa źródła po błędach
FALL_BACK_AFTER = 600        # s od zapisu mety: wcześniej niezgodna część może być tylko opóźnioną widocznością KV
# KV pokazuje zapis z opóźnieniem (Cloudflare podaje 60 s lub więcej). Kto zaczyna zaraz po poprzednim cyklu, widzi jeszcze starą
# metę, a „wolny” slot według niej to ten, w którym leży nowa baza (24 XII 2026: nadpisana generacja 2365). Zadania stoją w kolejce
# `gi-cycle`, więc po tylu sekundach od startu widać zapis poprzedniego — i dopiero wtedy wolno zastąpić bazę, metę albo pakiet dnia.
KV_VISIBLE_AFTER = 120


class Inconsistent(Exception):
    """Meta i dane nie tworzą jednej spójnej generacji (w trakcie zapisu, spójność ostateczna KV albo uszkodzenie)."""


class TooLarge(Exception):
    """Baza po kompresji przekracza MAX_PARTS × PART_BYTES albo rozpakowana przekracza RAW_READ_LIMIT — nic nie zapisano."""


def sha(data):
    return hashlib.sha256(data).hexdigest()


HEX64 = re.compile(r'[0-9a-f]{64}')
HISTORY_KEYS = (META, LEGACY_DB, LEGACY_PREV, 'gi/db/A/0.xz', 'gi/db/B/0.xz')   # ślady istniejącego magazynu (GI-007)


def _hex64(value):
    return isinstance(value, str) and HEX64.fullmatch(value) is not None


def _count(value):
    """Jawna dodatnia liczba całkowita — nie bool, nie tekst, nie ułamek (GI-002, GI-005)."""
    return type(value) is int and value > 0


def _unique_json(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError('duplicate JSON key')
        obj[key] = value
    return obj


def _non_json_number(_value):
    raise ValueError('non-finite JSON number')


def strict_json_loads(blob):
    return json.loads(blob, object_pairs_hook=_unique_json, parse_constant=_non_json_number)


def parse_meta(blob):
    """Meta z KV jako obiekt z dodatnią generacją albo Inconsistent (GI-006): urwany lub nie-UTF-8 JSON, korzeń inny niż obiekt,
    brak generacji. Ponawia load_consistent; trwałe uszkodzenie = HOLD (kod 3 cyklu), nigdy bootstrap."""
    try:
        if len(blob) > META_READ_LIMIT:
            raise ValueError('meta over read budget')
        meta = strict_json_loads(blob)
    except (ValueError, RecursionError, TypeError) as e:                # JSONDecodeError i UnicodeDecodeError
        raise Inconsistent('meta nie jest poprawnym JSON') from e
    if not isinstance(meta, dict):
        raise Inconsistent('meta nie jest obiektem JSON')
    if type(meta.get('generation')) is not int or meta['generation'] < 1:
        raise Inconsistent('meta bez dodatniej generacji')
    return meta


def _known_slot(store):
    slot = store.get('slot')
    if store.get('format') == FORMAT_GEN:
        return isinstance(slot, str) and GEN_SLOT.fullmatch(slot) is not None
    return store.get('format') == FORMAT and slot in ('A', 'B')


def check_store(store):
    """Manifest xz (GI-003/004/005): obiekt w znanym formacie, części dokładnie gi/db/<slot>/0..n-1 w tej kolejności (bez luk,
    duplikatów i kluczy spoza slotu), każda z dodatnim rozmiarem i SHA-256, stored_bytes = suma rozmiarów części.
    Sprawdzany przed pobraniem czegokolwiek — czytelnik nie sięga po klucze spoza przestrzeni manifestu."""
    if not isinstance(store, dict) or store.get('encoding') != 'xz' or not _known_slot(store):
        raise Inconsistent('nieznany opis magazynu w meta')
    parts = store.get('parts')
    if not isinstance(parts, list) or not 1 <= len(parts) <= READ_PART_LIMIT:
        raise Inconsistent('manifest xz bez listy części')
    for i, p in enumerate(parts):
        if not isinstance(p, dict) or p.get('key') != part_key(store['slot'], i) or not _count(p.get('bytes')) \
                or not _hex64(p.get('sha256')) or p['bytes'] > READ_VALUE_LIMIT:
            raise Inconsistent(f'część {i} manifestu: zły klucz, kolejność, rozmiar albo SHA-256')
    if (not _count(store.get('stored_bytes')) or store['stored_bytes'] > STORED_READ_LIMIT
            or store['stored_bytes'] != sum(p['bytes'] for p in parts)):
        raise Inconsistent('stored_bytes niezgodne z sumą rozmiarów części')


def layout(meta):
    """'gzip-legacy' tylko przy braku pola `store` (świadomie wspierany układ sprzed DEC-17); `store` w każdej innej postaci
    (null, lista, tekst, nieznana wersja, niepełny obiekt) = Inconsistent, bez cichego powrotu do legacy (GI-003)."""
    if not isinstance(meta, dict):
        raise Inconsistent('meta nie jest obiektem')
    if 'store' not in meta:
        return 'gzip-legacy'
    check_store(meta['store'])
    return 'xz-gen' if meta['store']['format'] == FORMAT_GEN else 'xz-ab'


def part_key(slot, i):
    return f'gi/db/{slot}/{i}.xz'


def generation_refs(meta):
    """Generacje xz-gen wymienione w meta jako store, prev_store albo third_store: {slot: {slot, parts, bytes}}."""
    refs = {}
    for field in POINTED.values():
        store = meta.get(field)
        try:
            check_store(store)
        except Inconsistent:
            continue
        if store['format'] == FORMAT_GEN:
            refs[store['slot']] = {'slot': store['slot'], 'parts': len(store['parts']), 'bytes': store['stored_bytes']}
    return refs


def is_entry(e):
    """Czy to opis generacji xz-gen, po którym wolno usuwać: własna nazwa, liczba części i bajtów. Slotu A/B nie da się tak opisać."""
    return (isinstance(e, dict) and isinstance(e.get('slot'), str) and GEN_SLOT.fullmatch(e['slot']) is not None
            and _count(e.get('parts')) and e['parts'] <= READ_PART_LIMIT and _count(e.get('bytes')))


def retired(meta):
    """Generacje xz-gen, które wypadły z mety i czekają na usunięcie."""
    entries = meta.get('retired')
    return [e for e in entries if is_entry(e)] if isinstance(entries, list) else []


def retire(meta, new, orphans=()):
    """new['retired']: generacje xz-gen, których nowa meta już nie wymienia — dotychczasowe zbędne, te, które właśnie z niej
    wypadły, i `orphans`. Lista trafia do KV razem z nową metą, więc przerwane sprzątanie zawsze da się dokończyć."""
    known, refs = {}, generation_refs(new)
    for entry in (*retired(meta), *generation_refs(meta).values(), *orphans):
        known[entry['slot']] = {k: entry[k] for k in ('slot', 'parts', 'bytes')}
    new['retired'] = [entry for slot, entry in known.items() if slot not in refs]


def read_db(get, meta):
    """Zwraca surowe bajty SQLite dla generacji opisanej w meta albo zgłasza Inconsistent. `get(key) -> bytes | None`.
    Meta musi nieść SHA-256 (64 znaki hex) i rozmiar (dodatnia liczba całkowita) całej rozpakowanej bazy — sprawdzane przed
    pobraniem danych, a zgodność przed zwróceniem bajtów (nikt nie otwiera SQLite z niezweryfikowanych danych; GI-001/002)."""
    kind = layout(meta)
    if not _hex64(meta.get('sha256')) or not _count(meta.get('bytes')) or meta['bytes'] > RAW_READ_LIMIT:
        raise Inconsistent('meta bez prawidłowej sumy SHA-256 lub rozmiaru bazy')
    if kind == 'gzip-legacy':
        blob = get(LEGACY_DB)
        if blob is None or len(blob) > READ_VALUE_LIMIT:
            raise Inconsistent('brak lub nadmierna wielkość gi/db.sqlite3.gz')
        try:
            # Read at most declared + one byte; reaching the extra byte proves
            # a mismatch without materialising the rest or trusting gzip ISIZE.
            # GzipFile retains compatibility with valid concatenated members.
            with gzip.GzipFile(fileobj=io.BytesIO(blob), mode='rb') as stream:
                raw = stream.read(meta['bytes'] + 1)
        except (OSError, EOFError, zlib.error) as e:   # BadGzipFile, urwany strumień, uszkodzony deflate (GI-008)
            raise Inconsistent('uszkodzony gzip') from e
    else:
        chunks = []
        for p in meta['store']['parts']:
            data = get(p['key'])
            if data is None or len(data) != p['bytes'] or sha(data) != p['sha256']:
                raise Inconsistent(f'część {p["key"]} niezgodna z manifestem')
            chunks.append(data)
        try:
            decoder = lzma.LZMADecompressor(format=lzma.FORMAT_XZ, memlimit=XZ_MEMORY_LIMIT)
            raw = decoder.decompress(b''.join(chunks), max_length=meta['bytes'] + 1)
            # GI writes precisely one XZ stream. Reject an incomplete stream,
            # trailing bytes and expansion past the manifest size.
            if not decoder.eof or decoder.unused_data:
                raise Inconsistent('niepełny, zbyt duży albo wielostrumieniowy xz')
        except (lzma.LZMAError, EOFError) as e:
            raise Inconsistent('uszkodzony strumień xz') from e
    if len(raw) != meta['bytes'] or sha(raw) != meta['sha256']:
        raise Inconsistent('suma lub rozmiar bazy niezgodne z meta')
    return raw


def history(get):
    """Czy w magazynie są ślady istniejącej bazy (meta, gzip, prev, pierwsza część slotu A/B) — dowód niezależny od meta."""
    return any(get(key) is not None for key in HISTORY_KEYS)


def load_consistent(get, tries=4, wait=20.0, sleep=time.sleep, bootstrap=False):
    """Stabilna para (meta, baza): meta przed i po odczycie identyczna, wszystkie sumy zgodne. Ponawia przy Inconsistent.
    Brak meta to nie pusty magazyn (GI-007): ponowienie, a pusty start ({}, None) wyłącznie przy jawnym `bootstrap` i braku
    jakiegokolwiek śladu historii; inaczej po ostatniej próbie Inconsistent (cykl: HOLD bez zapisu)."""
    last = None
    for attempt in range(tries):
        try:
            blob = get(META)
            if blob is None:
                if bootstrap and not history(get):
                    return {}, None
                raise Inconsistent('brak gi/meta.json' + (' przy śladach istniejącej bazy' if bootstrap else
                                                          ' — pusty start tylko jawnie (bootstrap)'))
            meta = parse_meta(blob)
            raw = read_db(get, meta)
            again = get(META)
            if again is not None and parse_meta(again) == meta:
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
    if len(raw) > RAW_READ_LIMIT:     # read_db odrzuca większą: takiej generacji nie odczytałby nikt, także następny cykl
        raise TooLarge(f'{len(raw)} B rozpakowanej bazy > {RAW_READ_LIMIT} B limitu odczytu')
    comp = compress(raw, 'xz', preset)
    n = max(1, -(-len(comp) // part_bytes))
    if n > max_parts:
        raise TooLarge(f'{len(comp)} B po xz = {n} części > {max_parts}')
    return manifest(free_slot(meta), [comp[i * part_bytes:(i + 1) * part_bytes] for i in range(n)])


def free_slot(meta):
    """Slot A/B następnego zapisu: ten, na który nie wskazuje bieżąca meta. Bieżąca w xz-gen nie zajmuje żadnego — wtedy inny niż
    slot prev_store, a potem third_store (tuż po włączeniu xz-gen oba są zajęte i ustępuje najstarsza generacja)."""
    for field in POINTED.values():
        slot = (meta.get(field) or {}).get('slot')
        if slot in ('A', 'B'):
            return 'B' if slot == 'A' else 'A'
    return 'A'


def manifest(slot, chunks):
    """(store, [(klucz, dane)]) skompresowanego strumienia pociętego na `chunks`, w slocie A/B albo pod nazwą generacji xz-gen."""
    parts = [(part_key(slot, i), c) for i, c in enumerate(chunks)]
    store = {'format': FORMAT if slot in ('A', 'B') else FORMAT_GEN, 'encoding': 'xz', 'slot': slot,
             'stored_bytes': sum(len(c) for c in chunks),
             'parts': [{'key': k, 'bytes': len(c), 'sha256': sha(c)} for k, c in parts]}
    return store, parts


LIMITS = {'raw': 'limitu odczytu rozpakowanej bazy', 'parts': 'pułapu części', 'value': 'limitu wartości KV'}


def size_used(largest_value, total_stored, kind='gzip-legacy', max_parts=None, part_bytes=None, raw_bytes=0):
    """(zajęta część najbliższego limitu, który to limit — klucz LIMITS)."""
    stored = (total_stored / ((max_parts or MAX_PARTS) * (part_bytes or PART_BYTES)), 'parts') if kind != 'gzip-legacy' \
        else (largest_value / KV_VALUE_LIMIT, 'value')
    return max(stored, (raw_bytes / RAW_READ_LIMIT, 'raw'))


def size_alarm(largest_value, total_stored, kind='gzip-legacy', max_parts=None, part_bytes=None, raw_bytes=0):
    """'ok' | 'warn' | 'alarm'. W obu układach liczy się też zajętość limitu odczytu RAW_READ_LIMIT przez rozpakowaną bazę
    (`raw_bytes`), z progami CAP_WARN / CAP_ALARM: większej bazy nikt nie odczyta, więc cykl jej nie zapisze.
    gzip-legacy: jedyna wartość bazy względem progów WARN_BYTES / ALARM_BYTES (limit KV 25 MiB na wartość).
    xz-ab: każda część ma z konstrukcji ≤ PART_BYTES (< 25 MiB), więc pełna część przy ≥ 2 częściach to stan normalny —
    liczy się zajętość pułapu MAX_PARTS × PART_BYTES; po przekroczeniu któregokolwiek stage_xz → TooLarge. Limit odczytu
    kończy się pierwszy: baza 512 MiB zajmuje po xz ok. 74 % pułapu części (pomiar na powiększonej kopii, 22 XII 2026).
    xz-gen: te same progi (pułap dotyczy jednej generacji; łącznego miejsca pilnuje runner.generations)."""
    used = raw_bytes / RAW_READ_LIMIT
    if kind != 'gzip-legacy':
        used = max(used, total_stored / ((max_parts or MAX_PARTS) * (part_bytes or PART_BYTES)))
    else:
        used = max(used, CAP_ALARM if largest_value >= ALARM_BYTES else CAP_WARN if largest_value >= WARN_BYTES else 0)
    return 'alarm' if used >= CAP_ALARM else 'warn' if used >= CAP_WARN else 'ok'


def _moment(text):
    """Chwila ze strefą albo None (pole notatki może być uszkodzone)."""
    try:
        moment = _when(text)
    except (AttributeError, TypeError, ValueError):
        return None
    return moment if moment.tzinfo else None


def refusal(meta, old, conditions, reason, now):
    """Notatka o bazie, która nie zmieściła się w magazynie: przy której generacji, od kiedy (pierwsza odmowa po ostatnim
    zapisie), kiedy była ostatnia próba i która to, dlaczego i w jakich warunkach (kod, układ, limity, przełączniki). Bez niej
    następny cykl nie wie o odmowie i co 15 min pyta te same źródła o dane, których i tak nie zapisze. `old`: poprzednia notatka."""
    since = old['since'] if old and _when(old['since']) <= _when(now) else now
    return {'generation': meta.get('generation', 0), 'since': since, 'at': now, 'tries': old['tries'] + 1 if old else 1,
            'reason': reason, 'conditions': conditions}


def read_refusal(kv_get, meta):
    """Notatka o odmowie dotycząca zapisanej generacji `meta` albo None. Każdy zapis i każde przywrócenie unieważnia ją samo, bo
    zmienia generację. Uszkodzona albo niedostępna = brak notatki: zbieranie nigdy nie staje przez zły zapis."""
    from .kv import KVError
    try:
        note = json.loads(kv_get(REFUSAL_KEY) or b'null')
    except (KVError, OSError, ValueError, RecursionError):
        return None
    good = isinstance(note, dict) and note.get('generation') == meta.get('generation', 0) and _count(note.get('tries')) \
        and _moment(note.get('since')) and _moment(note.get('at'))
    return note if good else None


def _refused_until(note):
    from datetime import timedelta
    first, longest = REFUSAL_RETRY
    return _when(note['at']) + timedelta(seconds=min(first * 2 ** min(note['tries'] - 1, 10), longest))


def refusal_next(note):
    """Kiedy cykl spróbuje znowu bez zmiany warunków: szybko, bo nadmiar bywa jednorazowy, potem coraz rzadziej."""
    from datetime import timezone
    return _refused_until(note).astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def held_refusal(note, conditions, now):
    """Czy cykl ma czekać: warunki są te same i nie minęła przerwa refusal_next. Notatka z przyszłości nie zatrzymuje cyklu."""
    return bool(note) and note.get('conditions') == conditions and _when(note['at']) <= _when(now) < _refused_until(note)


def refusal_text(meta, note):
    """Odmowa jednym zdaniem (dla cyklu, dostawy i kontroli) albo '' — bez odmowy."""
    if not note:
        return ''
    saved = f'ostatnia zapisana generacja {meta["generation"]} z {meta.get("at")}' if meta.get('generation') else 'magazyn jest pusty'
    return f'zapis bazy niemożliwy od {note.get("since")} ({note.get("reason")}); {saved}'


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


GI_NATURE = 'REAL_PUBLIC_SOURCES'
RESTORE_CURSORS = ('last_brief_date', 'last_brief_until', 'last_retention_date')


# Tokenize for comparison rather than removing all whitespace (whitespace inside
# SQL string literals is significant). The v1 schema has no migration variants.
# An equivalent but unrecognised definition needs an explicit compatibility
# decision, not a silent bypass of constraints.
_SQL_TOKENS = re.compile(r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"|`(?:``|[^`])*`|\[[^\]]*\]|[A-Za-z_][A-Za-z_0-9]*|\d+|[^\s]")


def _schema_tokens(sql):
    return tuple(token if token.startswith(("'", '"', '`', '[')) else token.lower()
                 for token in _SQL_TOKENS.findall(sql or ''))


@functools.cache
def _schema():
    """Obiekty i kolumny schematu GI: ({(rodzaj, nazwa): (tabela, definicja)}, {tabela: kolumny})."""
    import sqlite3
    from gi_sources.store import SCHEMA
    ref = sqlite3.connect(':memory:')
    try:
        ref.executescript(SCHEMA)
        objects = {(kind, name): (table, _schema_tokens(sql)) for kind, name, table, sql in
                   ref.execute("SELECT type, name, tbl_name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'")}
        return objects, {name: ref.execute(f'PRAGMA table_info("{name}")').fetchall() for (kind, name) in objects if kind == 'table'}
    finally:
        ref.close()


def schema_problem(con):
    """Czym otwarta baza różni się od schematu GI: PRAGMA user_version, każda tabela z tymi samymi kolumnami (nazwa, typ, NOT NULL,
    domyślna, klucz), indeksy i wyzwalacze, nieznane wyzwalacze na tabelach GI. None: zgodna. Sam numer wersji nie wystarcza: baza bez
    wyzwalacza APPEND_ONLY albo indeksu działa dalej i nikt się o tym nie dowiaduje."""
    from gi_sources.store import SCHEMA_VERSION
    objects, columns = _schema()
    version = con.execute('PRAGMA user_version').fetchone()[0]
    if version != SCHEMA_VERSION:
        return f'kopia ma wersję schematu {version}, obsługiwana {SCHEMA_VERSION}'
    have = {(kind, name): (table, _schema_tokens(sql)) for kind, name, table, sql in
            con.execute("SELECT type, name, tbl_name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'")}
    missing = sorted(f'{kind}:{name}' for (kind, name), table in objects.items() if have.get((kind, name)) != table)
    if missing:
        return 'kopii brakuje elementów schematu GI lub zmieniono ich definicje: ' + ', '.join(missing[:8])
    extra_triggers = sorted(name for (kind, name), (table, _) in have.items()
                            if kind == 'trigger' and (kind, name) not in objects and table in columns)
    if extra_triggers:
        return 'nieznane triggery na tabelach GI: ' + ', '.join(extra_triggers[:8])
    for name, cols in columns.items():
        if [tuple(row) for row in con.execute(f'PRAGMA table_info("{name}")')] != cols:
            return f'tabela {name} ma inne kolumny niż schemat GI'
    return None


def check_gi_db(raw, nature=GI_NATURE):
    """Kopia przywracana musi być bazą gi_sources (GI-009/018), sprawdzana na kopii tymczasowej tylko do odczytu, zanim cokolwiek
    zostanie zapisane: PRAGMA user_version = gi_sources.store.SCHEMA_VERSION, każda tabela schematu z tymi samymi kolumnami
    (nazwa, typ, NOT NULL, domyślna, klucz), indeksy i wyzwalacze schematu, PRAGMA integrity_check = ok, pusty
    foreign_key_check i charakter danych `nature` (meta.data_nature). Obca baza o wersji 0 dostałaby od gi_sources nowy, pusty
    schemat — cała historia zniknęłaby po cichu. Zwraca raport zgodności {user_version, tables: {nazwa: wiersze}, extra_tables}."""
    import sqlite3, tempfile
    from pathlib import Path
    with tempfile.TemporaryDirectory() as t:
        p = Path(t) / 'kopia.sqlite3'
        p.write_bytes(raw)
        try:
            con = sqlite3.connect(p.as_uri() + '?mode=ro', uri=True)
        except sqlite3.Error as e:
            raise Inconsistent(f'kopia nie otwiera się jako SQLite ({type(e).__name__})') from e
        try:
            if problem := schema_problem(con):
                raise Inconsistent(problem)
            check = con.execute('PRAGMA integrity_check').fetchone()[0]
            if check != 'ok':
                raise Inconsistent('kopia nie przechodzi PRAGMA integrity_check')
            if con.execute('PRAGMA foreign_key_check').fetchone() is not None:
                raise Inconsistent('kopia narusza klucze obce (PRAGMA foreign_key_check)')
            row = con.execute("SELECT value FROM meta WHERE key='data_nature'").fetchone()
            allowed = (nature,) if isinstance(nature, str) else tuple(nature)   # cykl na atrapie KV: także TEST_FIXTURE
            if not row or row[0] not in allowed:
                raise Inconsistent(f'charakter danych kopii {row[0] if row else None!r} zamiast {" / ".join(allowed)}')
            tables = {name: con.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0] for name in sorted(_schema()[1])}
            extra = sorted({name for name, in con.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")} - tables.keys())
            version = con.execute('PRAGMA user_version').fetchone()[0]
        except sqlite3.Error as e:
            raise Inconsistent(f'kopii nie da się sprawdzić ({type(e).__name__})') from e
        finally:
            con.close()
    return {'user_version': version, 'tables': tables, 'extra_tables': extra}


def restore_summary(mode, raw, store, report, data_at, now):
    """Bieżące metryki odzyskanej bazy (GI-011) — nie odziedziczone `summary` wycofywanej generacji."""
    return {'restore': mode, 'restored_at': now, 'data_at': data_at, 'db_bytes': len(raw), 'stored_bytes': store['stored_bytes'],
            'parts': len(store['parts']), 'tables': report['tables'], 'extra_tables': report['extra_tables']}


def generation_cursors(meta):
    """Kursory meta zapisane razem z generacją w prev_store (GI-010): przywrócenie bierze kursor retencji generacji danych."""
    return {k: meta[k] for k in RESTORE_CURSORS if meta.get(k)}


def _restored(meta, now, run, store, prev_store, sha256, nbytes, data_at, cursors):
    """Nowa meta przywrócenia jako jedna jednostka (GI-010/011): dane, kursor retencji generacji danych (brak zapisu = brak
    kursora: retencja policzy się na nowo zamiast uznać się za wykonaną na innych danych), kursor dziennika bez zmian — wydania
    dziennika są już opublikowane; dane starsze od niego blokuje main() (próg ciągłości) bez decyzji właściciela."""
    new = {**meta, 'generation': meta['generation'] + 1 if meta.get('generation') else 1, 'sha256': sha256, 'bytes': nbytes,
           'at': now, 'run': run, 'store': store, 'data_at': data_at, 'restored_replaced_summary': meta.get('summary')}
    new.pop('summary', None); new.pop('size_state', None)
    if cursors.get('last_retention_date'):
        new['last_retention_date'] = cursors['last_retention_date']
    else:
        new.pop('last_retention_date', None)
    if prev_store is None:
        new.pop('prev_store', None)
    else:
        new['prev_store'] = prev_store
    third = new.get('third_store') or {}
    if third.get('slot') == store['slot'] and third.get('parts') != store['parts']:
        del new['third_store']      # jej slot A/B zajmuje właśnie odtwarzana kopia
    if 'retired' in meta:
        retire(meta, new)
    return new


def _current_as_prev(meta):
    try:
        ok = layout(meta) != 'gzip-legacy' and _hex64(meta.get('sha256')) and _count(meta.get('bytes'))
    except Inconsistent:
        ok = False
    if not ok:
        return None
    return {**meta['store'], 'generation': meta['generation'], 'sha256': meta['sha256'], 'bytes': meta['bytes'],
            'data_at': meta.get('data_at') or meta.get('at'), 'cursors': generation_cursors(meta)}


def pointed(meta, which):
    """Generacja wskazana przez meta ('current' | 'prev' | 'third') jako osobna meta dla read_db: generation, sha256, bytes,
    data_at, cursors i store. Inconsistent, gdy meta jej nie wymienia albo opis jest niepełny (sumy sprawdza dopiero odczyt)."""
    legacy = layout(meta) == 'gzip-legacy'
    if which == 'current':
        p = {**meta, **meta.get('store', {}), 'data_at': meta.get('data_at') or meta.get('at'), 'cursors': generation_cursors(meta)}
    else:
        p = meta.get(POINTED[which])
        if legacy or not isinstance(p, dict) or not _hex64(p.get('sha256')) or not _count(p.get('bytes')) \
                or type(p.get('generation')) is not int:
            raise Inconsistent('brak poprzedniej generacji xz w drugim slocie' if which == 'prev' else 'meta nie wymienia trzeciej generacji')
    out = {**{k: p.get(k) for k in ('generation', 'sha256', 'bytes', 'data_at')}, 'cursors': p.get('cursors') or {}}
    if not legacy:
        out['store'] = {k: p.get(k) for k in ('format', 'encoding', 'slot', 'stored_bytes', 'parts')}
        check_store(out['store'])
    return out


def restore_prev_meta(meta, now, which='prev'):
    """Meta przywracająca poprzednią generację z drugiego slotu (xz-ab, xz-gen) albo trzecią (xz-gen). Nowa generacja = bieżąca + 1
    (CAS jak przy zwykłym zapisie); bieżąca (wycofywana) zostaje w prev_store, więc przywrócenie też da się cofnąć. Trzecia
    zostaje trzecią także po przywróceniu; wypada wtedy dotychczasowa poprzednia. Nic nie zapisuje."""
    p = pointed(meta, which)
    new = _restored(meta, now, f'restore-{which}', p['store'], _current_as_prev(meta), p['sha256'], p['bytes'], p['data_at'],
                    p['cursors'])
    new['restored_generation'] = p['generation']
    new.pop('restored_from', None)
    return new


def fall_back(get, now, nature=GI_NATURE):
    """Bieżąca baza xz-ab trwale niezgodna z metą, a poprzednia w drugim slocie cała: (meta, surowa baza, numer poprzedniej) do dalszej
    pracy cyklu. Jak restore-prev (sumy, check_gi_db, próg z mety), tylko bez zapisu i bez --not-before: numer generacji zostaje, więc
    zapis cyklu przechodzi zwykłą kontrolę, a trafia do slotu z uszkodzoną bazą. Inconsistent z powodem, gdy decyduje człowiek."""
    blob = get(META)
    meta = parse_meta(blob or b'')
    p = pointed(meta, 'prev')
    if not (meta.get('store') or {}).get('format') == p['store']['format'] == FORMAT or p['store']['slot'] == meta['store']['slot']:
        raise Inconsistent('bieżąca i poprzednia baza nie leżą w slotach A i B')
    if 'retired' in meta or 'third_store' in meta:
        raise Inconsistent('magazyn ma jeszcze generacje xz-gen')
    if 'restored_generation' in meta or 'restored_from' in meta:
        raise Inconsistent('bieżącą odtworzył człowiek, więc poprzednia to ta, którą wycofał')
    try:
        age = (_when(now) - _when(meta['at'])).total_seconds()
    except (AttributeError, KeyError, TypeError, ValueError) as e:
        raise Inconsistent('nieczytelny czas w mecie') from e
    if age < FALL_BACK_AFTER:
        raise Inconsistent(f'meta ma {round(age)} s, a magazyn pokazuje zapisy z opóźnieniem — następny cykl sprawdzi jeszcze raz')
    raw = read_db(get, p)
    check_gi_db(raw, nature)
    data_at, until = p['data_at'] or data_time(raw), meta.get('last_brief_until')
    try:
        older = bool(until) and _when(data_at) < _when(until)
    except (AttributeError, TypeError, ValueError) as e:
        raise Inconsistent('nieczytelny czas danych albo wydania w mecie') from e
    if older:
        raise Inconsistent(f'dane poprzedniej sięgają {data_at}, a ostatnie wydanie {until}: potrzebna decyzja właściciela')
    if get(META) != blob:
        raise Inconsistent('meta zmieniła się w trakcie odczytu')
    base = {**restore_prev_meta(meta, now), 'generation': meta['generation'], 'at': meta['at'], 'data_at': data_at}
    del base['prev_store']          # uszkodzona: żadna meta nie może jej już wskazać jako dobrej
    return base, raw, p['generation']


def whole(get):
    """Czy meta i baza, na którą wskazuje, są teraz całe — jeden odczyt, bez ponawiania."""
    try:
        read_db(get, parse_meta(get(META) or b''))
    except Inconsistent:
        return False
    return True


def restore_file_plan(raw, meta, now, nature=GI_NATURE):
    """Odtworzenie z kopii niezależnej (plik .sqlite3 / .xz / .gz): (nowa meta, [(klucz, dane)], raport zgodności) w wolnym slocie
    xz-ab. Kopia musi przejść check_gi_db (schemat GI, integralność, klucze obce, charakter danych). Wymaga czytelników zgodnych
    z xz-ab. Bieżąca generacja (jeśli poprawna xz-ab) zostaje w prev_store. Nic nie zapisuje."""
    report = check_gi_db(raw, nature)
    store, parts = stage_xz(raw, meta if _current_as_prev(meta) else {})
    data_at = data_time(raw)
    new = _restored(meta, now, 'restore-file', store, _current_as_prev(meta), sha(raw), len(raw), data_at, {})
    new['restored_from'] = 'file'
    new.pop('restored_generation', None)
    new['summary'] = restore_summary('restore-file', raw, store, report, data_at, now)
    new['size_state'] = size_alarm(max(p['bytes'] for p in store['parts']), store['stored_bytes'], 'xz-ab', raw_bytes=len(raw))
    return new, parts, report


def restore_meta_plan(get, slot, now, nature=GI_NATURE):
    """Zginęła albo zepsuła się sama gi/meta.json: (nowa meta, surowa baza, raport zgodności) dla bazy, która leży w całości w `slot`
    (A, B albo g/… z xz-gen). Sum bez mety nie ma, więc bazę potwierdza suma strumienia xz i check_gi_db. Czyta części do końca
    strumienia: dalsze klucze slotu A/B mogą być resztką większej bazy. Zapisana ma być sama meta, więc żadne dane nie giną."""
    if slot not in ('A', 'B') and not GEN_SLOT.fullmatch(slot):
        raise Inconsistent(f'nieznana nazwa slotu {slot!r}')
    decoder, chunks, raw = lzma.LZMADecompressor(format=lzma.FORMAT_XZ, memlimit=XZ_MEMORY_LIMIT), [], b''
    try:
        while not decoder.eof:
            data = get(part_key(slot, len(chunks))) if len(chunks) < MAX_PARTS else None
            if data is None:
                raise Inconsistent(f'baza w slocie {slot} jest niepełna (części: {len(chunks)})')
            chunks.append(data)
            raw += decoder.decompress(data)
    except lzma.LZMAError as e:
        raise Inconsistent(f'uszkodzony strumień xz w slocie {slot}') from e
    report, store, data_at = check_gi_db(raw, nature), manifest(slot, chunks)[0], data_time(raw)
    # `retired` każe cyklom sprzątać g/ także wtedy, gdy układ xz-gen zostanie zaraz wyłączony
    new = _restored({'retired': []} if store['format'] == FORMAT_GEN else {}, now, 'restore-meta', store, None, sha(raw), len(raw),
                    data_at, {})
    new.update(restored_from=slot, summary=restore_summary('restore-meta', raw, store, report, data_at, now),
               size_state=size_alarm(max(p['bytes'] for p in store['parts']), store['stored_bytes'], 'xz-ab', raw_bytes=len(raw)))
    return new, read_db(get, new), report       # jeszcze raz tak, jak odczyta to każdy czytelnik


def newer_slots(get, slot, data_at, now):
    """Całe bazy z danymi nowszymi niż wybrana: {slot: czas danych}. Bez mety da się znaleźć tylko A, B i wpisy spisu PENDING
    (ostatni zapis xz-gen). Pusty wynik znaczy, że nowszej nie ma: w g/ mówi to dopiero cały zapis o najwyższym numerze, bo reszta
    jest od niego starsza. Bez niego None: mogą być nowsze, których nazw program nie zna."""
    blob = get(PENDING)
    try:
        listed = {e['slot']: int(e['slot'][2:].split('-')[0]) for e in strict_json_loads(blob or b'{}')['writes'] if is_entry(e)}
    except (ValueError, TypeError, KeyError, RecursionError):
        listed = {}
    found, whole = {}, {slot}
    for other in dict.fromkeys(('A', 'B', *listed)):
        try:
            at = None if other == slot else restore_meta_plan(get, other, now)[0]['data_at']
        except Inconsistent:
            continue            # pusty, niepełny albo uszkodzony: nie ma czego wybrać
        whole.add(other)
        if at and (not data_at or _when(at) > _when(data_at)):
            found[other] = at
    if found or (blob is None and slot in ('A', 'B')) or any(listed[other] == max(listed.values()) for other in whole & listed.keys()):
        return found
    return None


def check_all(get, tries=3):
    """Każda generacja wskazana przez meta z osobna: pełny odczyt, sumy, schemat i integralność bazy. Zwraca (raport, czy wszystkie
    dobre) przy tej samej mecie przed odczytem i po nim. W xz-ab cykl w toku nadpisuje slot prev, zanim zmieni metę — poprzednia
    może wtedy wyjść jako niedostępna i naprawdę taka jest."""
    for _attempt in range(tries):
        blob = get(META)
        if blob is None:
            raise Inconsistent('brak gi/meta.json')
        meta, report = parse_meta(blob), {}
        for which, field in POINTED.items():
            if which != 'current' and field not in meta:
                continue
            item = report[which] = {'ok': False}
            try:
                p = pointed(meta, which)
                item.update({k: p[k] for k in ('generation', 'data_at', 'sha256', 'bytes')}, slot=p.get('store', {}).get('slot'))
                check_gi_db(read_db(get, p))
                item['ok'] = True
            except Inconsistent as e:
                item['reason'] = str(e)
        if get(META) == blob:
            return {'generation': meta['generation'], 'layout': layout(meta), 'generations': report}, all(x['ok'] for x in report.values())
    raise Inconsistent('meta zmieniała się w trakcie sprawdzania — powtórz po zakończeniu cyklu')


def main(argv=None):
    """python -m runner.dbstore check                             → (tylko odczyt) generacja, układ, rozmiary, zgodność sum, czas danych
                                                                    i czy powrót do gzip-legacy zmieści się w limicie wartości KV
       python -m runner.dbstore check-all                         → (tylko odczyt) bieżąca, poprzednia i trzecia (xz-gen), każda sprawdzona
                                                                    w całości; kod 1, gdy którejś nie da się odczytać
       python -m runner.dbstore export <current|prev|third> <plik> → sprawdzona generacja do nowego pliku (.sqlite3/.xz/.gz); magazyn
                                                                    tylko do odczytu, istniejący plik nie jest zastępowany
       python -m runner.dbstore restore-prev [--apply …]          → powrót do poprzedniej generacji xz z drugiego slotu
       python -m runner.dbstore restore-third [--apply …]         → powrót do trzeciej, starszej generacji (tylko xz-gen)
       python -m runner.dbstore restore-file <plik> [--apply …]   → odtworzenie z kopii niezależnej (.sqlite3/.xz/.gz)
       python -m runner.dbstore restore-meta <slot> [--apply …]   → gdy zginęła albo zepsuła się sama gi/meta.json: nowa meta dla bazy
                                                                    leżącej w slocie A, B albo g/… (nazwy: `generations.slots`
                                                                    w podsumowaniu cyklu); zapisuje tylko metę. O pakiecie dnia niżej.
                                                                    `newer` to całe bazy nowsze od wybranej (null: mogą być, ale program
                                                                    nie zna ich nazw, więc rozstrzyga `data_at` każdej): wtedy --apply
                                                                    wymaga świadomego --take-older, bo następne cykle by je zastąpiły
         … --last-generation <numer>: przy restore-meta i --empty-store numeracja idzie dalej od `generation` z ostatniego udanego
           cyklu; bez tego od 1, a projekcja publiczna odmawia numerów nie wyższych niż ostatni opublikowany
         … --empty-store: do magazynu bez meta i bez śladów bazy (nowa generacja 1). Próba poza produkcją: KV_MOCK_DIR=<pusty
           katalog> — wtedy --apply nie wymaga warunków 1–3, bo nie ma tam cyklu ani dostaw. Nowa meta nie zna końca
           okna ostatniego wydania (last_brief_until): bez jednego cyklu z GI_BRIEF_SINCE pakiet dnia nie powstanie.
       Bez --apply: tylko sprawdzenie (nic nie zapisuje). Z --apply: części, potem meta warunkowo (If-Generation). Cykl wznowić
       kilka minut później: KV pokazuje nową metę z opóźnieniem, a do tego czasu cykl pracowałby na dawnej.
       --apply wymaga naraz:
       1) GI_CYCLE_PAUSED=1 — deklaracja operatora, że cykl wstrzymano (sama nie wystarcza);
       2) potwierdzenia w GitHub (gh, uruchamiać w klonie gi-runner): workflow gi.yml wyłączony i 0 przebiegów w kolejce
          lub w toku — cykl w trakcie pisze do slotu, na który nie wskazuje meta (tego samego, którego używa przywracanie);
       3) --not-before <cutoff ostatniego dostarczonego wydania, np. 2026-12-05T19:45:00Z> — przywracane dane nie mogą być
          starsze (fakty z dostarczonego wydania wróciłyby jako nowe) — albo świadomego --allow-older (decyzja właściciela)."""
    import os, sys
    from pathlib import Path
    from .kv import KV
    args, started = argv if argv is not None else sys.argv[1:], time.monotonic()
    empty, lost = '--empty-store' in args, args[:1] == ['restore-meta']
    last = args[args.index('--last-generation') + 1:][:1] if '--last-generation' in args else None
    if not args or args[0] not in ('check', 'check-all', 'export', 'restore-prev', 'restore-third', 'restore-file', 'restore-meta') \
            or (args[0] in ('restore-file', 'restore-meta') and len(args) < 2) \
            or (args[0] == 'export' and (len(args) < 3 or args[1] not in POINTED)) \
            or (empty and args[0] != 'restore-file') \
            or (last is not None and not ((empty or lost) and last and re.fullmatch('[1-9][0-9]{0,8}', last[0]))):
        raise SystemExit(main.__doc__)
    apply, allow_older = '--apply' in args, '--allow-older' in args
    at = args.index('--not-before') + 1 if '--not-before' in args else 0
    floor = args[at] if 0 < at < len(args) else None
    if at:      # V51-RUN-10: literówka w progu ma dać zdanie przed pracą, a nie ślad Pythona po niej
        try:
            zoned = _when(floor).tzinfo is not None
        except (AttributeError, ValueError):
            zoned = False
        if not zoned:
            raise SystemExit(f'--not-before {floor or ""}: podaj chwilę ze strefą, np. 2026-12-05T19:45:00Z; nic nie zapisano')
    if apply and not (empty and os.environ.get('KV_MOCK_DIR')):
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
        store, refused = meta.get('store') or {}, read_refusal(kv.get, meta)
        report = {'generation': meta.get('generation'), 'layout': layout(meta), 'db_bytes': len(raw) if raw else 0,
                  'stored_bytes': store.get('stored_bytes'), 'parts': len(store.get('parts', [])) or 1, 'consistent': True,
                  'data_at': meta.get('data_at') or meta.get('at'), **({REFUSAL: {**refused, 'next_try': refusal_next(refused)}} if refused else {})}
        if raw:  # powrót do gzip-legacy tylko gdy baza nadal mieści się w limicie wartości KV (cykl i tak odmówi powyżej)
            gz = len(compress(raw, 'gzip'))
            report['legacy_gzip_bytes'] = gz
            report['legacy_rollback'] = 'over-kv-limit' if gz > KV_VALUE_LIMIT else size_alarm(gz, gz)
        print(json.dumps(report))
        return
    if args[0] == 'check-all':
        report, good = check_all(kv.get)
        print(json.dumps(report))
        if not good:
            raise SystemExit(1)
        return
    if empty:
        if history(kv.get) or kv.get(PENDING) is not None:
            raise SystemExit('magazyn nie jest pusty (meta albo ślady bazy) — --empty-store niczego nie zastępuje; nic nie zapisano')
        meta = {}
    else:
        blob = kv.get(META)  # bieżąca generacja może być uszkodzona (dane) — właśnie dlatego przywracamy; meta musi być czytelna (CAS)
        if blob is None and not lost:
            raise SystemExit('brak gi/meta.json — przywrócenie wymaga bieżącej meta (gdy zginęła: restore-meta); nic nie zapisano')
        try:
            meta = parse_meta(blob or b'')
        except Inconsistent as e:
            if not lost:
                raise SystemExit(f'gi/meta.json nieczytelna ({e}) — odzyskuje ją restore-meta; nic nie zapisano') from e
            meta = {}
        if lost and meta:
            raise SystemExit('gi/meta.json jest i daje się odczytać — restore-meta tylko ją odzyskuje; nic nie zapisano')
    if args[0] == 'export':
        p, path = pointed(meta, args[1]), Path(args[2])
        if path.exists():
            raise SystemExit(f'{path} już istnieje — kopia trafia tylko do nowego pliku')
        raw = read_db(kv.get, p)
        report = check_gi_db(raw)
        data = compress(raw, 'xz') if path.suffix == '.xz' else compress(raw, 'gzip') if path.suffix == '.gz' else raw
        with open(path, 'xb') as file:
            file.write(data)
        print(json.dumps({'mode': 'export', 'which': args[1], **{k: p[k] for k in ('generation', 'data_at', 'sha256', 'bytes', 'cursors')},
                          'file_bytes': len(data), 'file_sha256': sha(data), 'schema': report}))
        return
    now, newer = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), {}
    if lost:
        (new, raw, report), puts = restore_meta_plan(kv.get, args[1], now), []
        newer = newer_slots(kv.get, args[1], new['data_at'], now)
    elif args[0] != 'restore-file':
        new, puts = restore_prev_meta(meta, now, args[0].removeprefix('restore-')), []
        raw = read_db(kv.get, new)  # poprzednia generacja musi być w całości czytelna i zgodna, zanim meta na nią wskaże
        report = check_gi_db(raw)   # i być bazą GI o obsługiwanym schemacie, bez naruszeń kluczy obcych
        new['data_at'] = new.get('data_at') or data_time(raw)  # prev_store sprzed tej zmiany nie ma data_at
        new['summary'] = restore_summary(args[0], raw, new['store'], report, new['data_at'], now)
        new['size_state'] = size_alarm(max(p['bytes'] for p in new['store']['parts']), new['store']['stored_bytes'], 'xz-ab',
                                       raw_bytes=len(raw))
    else:
        path = Path(args[1])
        data = path.read_bytes()
        try:
            raw = lzma.decompress(data) if path.suffix == '.xz' else gzip.decompress(data) if path.suffix == '.gz' else data
        except (lzma.LZMAError, OSError, EOFError, zlib.error) as e:
            raise SystemExit(f'plik kopii nie rozpakowuje się ({type(e).__name__}) — nic nie zapisano') from e
        new, puts, report = restore_file_plan(raw, meta, now)
    if last:
        new['generation'] = int(last[0]) + 1
    # próg ciągłości: jawny --not-before operatora i (zawsze) koniec okna ostatniego dziennika z meta — dane starsze od
    # opublikowanego dziennika wróciłyby w nim jako nowe; ostrzejszy z dwóch progów (GI-010)
    floors = [f for f in (floor, meta.get('last_brief_until')) if f]
    effective = max(floors, key=_when) if floors else None
    older = effective is not None and (not new.get('data_at') or _when(new['data_at']) < _when(effective))
    if apply:
        if older and not allow_older:
            raise SystemExit(f"przywracane dane sięgają {new.get('data_at')} — wcześniej niż próg ciągłości {effective}: fakty z "
                             'dostarczonego wydania wróciłyby jako nowe; potrzebna decyzja właściciela (--allow-older) — nic nie zapisano')
        if newer is None and '--take-older' not in args:
            raise SystemExit(f"w {args[1]} dane sięgają {new.get('data_at')}, a program nie zna nazw wszystkich generacji — porównaj "
                             '`data_at` każdej i potwierdź wybór (--take-older); nic nie zapisano')
        if newer and '--take-older' not in args:
            raise SystemExit(f"w {args[1]} dane sięgają {new.get('data_at')}, a nowsza cała baza leży w: "
                             + ', '.join(f'{slot} ({at})' for slot, at in newer.items()) + ' — wybierz ją albo świadomie starszą '
                             '(--take-older): następne cykle zastąpiłyby nowszą; nic nie zapisano')
        if puts and not empty and kv.mock is None:      # ostatni cykl mógł skończyć się przed chwilą: „wolny” slot trzyma wtedy jego bazę
            time.sleep(max(0, KV_VISIBLE_AFTER - (time.monotonic() - started)))
            if kv.get(META) != blob:
                raise SystemExit('gi/meta.json zmieniła się po starcie polecenia (zapis ostatniego cyklu) — powtórz je; nic nie zapisano')
        for key, data in puts:
            kv.put(key, data)
        if lost and kv.get(META) != blob:       # odczyt sprzed sprawdzania bazy mógł być chwilowo zły albo ktoś metę już naprawił
            raise SystemExit('gi/meta.json jest teraz inna niż na początku — sprawdź: python -m runner.dbstore check; nic nie zapisano')
        # nieczytelnej mety bramka nie umie porównać z numerem: jej warunkowy zapis zawsze by odmówił, a nie ma w niej czego chronić
        kv.put(META, json.dumps(new).encode(), if_generation=None if lost and blob else meta.get('generation', 0))
    print(json.dumps({'mode': args[0], 'from_generation': meta.get('generation'), 'new_generation': new['generation'],
                      'restored_generation': new.get('restored_generation'), 'data_at': new.get('data_at'), 'not_before': floor,
                      'brief_until': meta.get('last_brief_until'), 'continuity_floor': effective,
                      'older_than_not_before': older, 'parts': len(puts), 'schema': report, 'applied': apply,
                      **({'newer': newer} if lost else {}),
                      **({'numbering': 'generacje liczą się znów od 1, a projekcja publiczna odmówi każdej o numerze nie wyższym niż '
                                       'ostatnia opublikowana: podaj --last-generation <generation z ostatniego udanego cyklu>'}
                         if not meta and not last else {}),
                      **({'brief': 'pakiet dnia nie powstanie, a cykl tego nie zgłosi: nowa meta nie ma last_brief_until. Najbliższe '
                                   f'wydanie wymaga jednego cyklu po 20:45 z GI_BRIEF_SINCE={floor or "<koniec okna ostatniego wydania>"} '
                                   '(gi.yml tej zmiennej nie przekazuje)'} if not meta else {})}))


def cli():
    """Granica CLI (GI-026): błąd magazynu albo kopii kończy proces jednym zdaniem i kodem 1, bez śladu Pythona. Inconsistent
    i TooLarge powstają przed pierwszym zapisem, Conflict — dopiero przy meta."""
    from .kv import Conflict, KVError
    try:
        main()
    except KVError as e:
        raise SystemExit(f'magazyn KV: {e}') from None
    except Conflict:
        raise SystemExit('ktoś zapisał magazyn w trakcie przywracania — meta bez zmian, przywrócenie nie obowiązuje; '
                         'sprawdź stan: python -m runner.dbstore check') from None
    except (Inconsistent, TooLarge) as e:
        raise SystemExit(f'{e} — nic nie zapisano') from None
    except OSError as e:                     # plik kopii podany w poleceniu albo brak programu gh; magazyn zgłasza KVError
        raise SystemExit(f'{e.filename or "plik"}: {e.strerror or type(e).__name__}') from None


if __name__ == '__main__':
    cli()
