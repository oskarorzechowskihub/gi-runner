"""GI poza komputerem (DEC-15): jeden cykl zbierania źródeł w GitHub Actions; baza między cyklami w KV (przez pośrednika gi-store).

python -m runner.cycle      (zmienne: GI_STORE_URL, GI_STORE_TOKEN)
Kroki i zabezpieczenia:
- pobierz bazę + meta; zgodność sumy SHA-256 z meta. Gdy bieżąca jest trwale niezgodna, a poprzednia w drugim slocie cała,
  cykl pracuje dalej na poprzedniej (summary.fell_back, ostrzeżenie; dbstore.fall_back); w innym razie STOP, nic nie zapisuje;
- `gi_sources run --due` — gi_sources sam pilnuje terminów źródeł (wznowienie po przerwie = zaległe źródła są „due”),
  deduplikacji (stałe identyfikatory rekordów) i ponowień z odstępem po błędach źródeł;
- przed zapisem pełny checkpoint WAL (busy=0, log=checkpointed), PRAGMA integrity_check, a na dokładnych bajtach do zapisu
  dbstore.check_gi_db (integrity, pusty foreign_key_check, wersja i komplet schematu gi_sources, data_nature) — inaczej kod 5
  bez zapisu bazy; poprzednia baza zostaje jako gi/db.prev.sqlite3.gz; bazę i pakiet dnia
  cykl zapisuje najwcześniej dbstore.KV_VISIBLE_AFTER s po starcie i po ponownym odczycie mety, bo tyle magazyn może pokazywać
  stan sprzed poprzedniego cyklu; meta zapisywana warunkowo
  (If-Generation = generacja z początku cyklu; inny zapisujący → 409 → meta nie zmieniona);
- ślad skutków (kv_written / kv_written_keys): każdy komunikat o porażce po pierwszym zapisie wymienia zapisane klucze
  (bez wartości) — „nic nie zapisano” tylko przy zerze zapisów;
- po 20:45 Europe/Warsaw (z czasem letnim; data warszawska, jak w tools/Check-GiRunner24h.py) raz dziennie pakiet
  `gi_sources brief` od końca okna poprzedniego pakietu → gi/brief/<data>.json/.md (okna ciągłe: since = poprzednie until);
  jawne GI_BRIEF_AFTER_UTC=HH:MM zachowuje dawny zegar UTC; para trafia do KV dopiero po kontrolach bazy i częściach bazy,
  oba pliki potwierdzone odczytem zwrotnym, a wskazuje ją meta.brief_refs[<data>] (generacja, okno, klucze, SHA-256, rozmiary)
  — bez potwierdzenia kursor okna stoi; GI_BRIEF_LAYOUT=generation (kandydat): niezmienne klucze gi/brief/<data>/g<N>.*;
- budżet czasu (gi.yml: timeout-minutes 30): run i pakiet dostają limity, które zostawiają czas na zapis (poniżej RUN_MIN s
  po rezerwie `run` nie startuje: summary.run_skipped, kod 1); `run --due` dostaje
  termin (--deadline-seconds) i nie zaczyna źródła, które by się w nim nie zmieściło (summary.deferred, zostaje należne);
  przekroczenie limitu `run --due` nie przepada — gi_sources zatwierdza każdą zakończoną jednostkę, więc postęp jest
  sprawdzany i zapisywany (kod 1);
- zapis do prawdziwego KV poza GitHub Actions tylko z GI_CYCLE_LOCAL_WRITER=1 (przy wstrzymanym harmonogramie): dwóch
  zapisujących współdzieli klucze danych, a CAS chroni wyłącznie meta;
Format bazy w KV (DEC-17): runner.dbstore. Odczyt rozpoznaje układ po meta (gzip-legacy, xz-ab albo xz-gen). Zapis wg GI_DB_LAYOUT:
`gzip-legacy` (domyślnie — zachowanie sprzed DEC-17), `xz-ab` (części xz w slocie A/B, meta jako manifest zapisywany na końcu)
albo `xz-gen` (runner.generations; przygotowany, nigdzie nie włączony: niezmienne klucze generacji, trzy generacje w mecie).
Powrót: GI_DB_LAYOUT=gzip-legacy — następny cykl czyta bazę z xz i zapisuje ją znów jako gi/db.sqlite3.gz — tylko gdy gzip
(i odtwarzany prev) mieści się w limicie wartości KV; inaczej baza zostaje w xz-ab (kod 7).
Zwykła generacja usuwa z meta pola przywrócenia (restored_generation, restored_from, data_at).
Przełącznik w chmurze: zmienna repozytorium GI_DB_LAYOUT, przekazywana do kroku cyklu w .github/workflows/gi.yml.
DEC-17 krok 2 (runner.retention), domyślnie wyłączony: GI_DB_COMPACT=1 — przy xz-ab zapisywana jest baza po VACUUM INTO,
skompresowana presetem 9 (te same dane, mniej bajtów); GI_DB_RETENTION=plan — raz na dobę liczba wierszy operacyjnych do
archiwizacji, bez zmian; GI_DB_RETENTION=apply (tylko z GI_DB_COMPACT=1) — raz na dobę archiwum w KV, odczyt zwrotny, DELETE.
Alarm rozmiaru w chmurze (po udanym zapisie — dane są bezpieczne): gzip-legacy — ::warning:: od 15 MiB, ::error:: i kod 6 od 20 MiB;
xz-ab — ::warning:: od 75 %, ::error:: i kod 6 od 90 % pułapu MAX_PARTS × PART_BYTES albo limitu odczytu rozpakowanej bazy
(RAW_READ_LIMIT), zależnie od tego, co bliżej. W gi.yml kod 6 nie psuje przebiegu: wieczorna dostawa rusza od razu tylko po
udanym cyklu, a bez niego czeka na własny harmonogram, który GitHub uruchamia z opóźnieniem.
Baza ponad którykolwiek limit nie jest zapisywana (kod 7); zostaje po niej tylko notatka pod osobnym kluczem (dbstore.REFUSAL_KEY).
Dopóki obowiązuje, cykle kończą się od razu kodem 7 i nie pytają źródeł o dane, których nie da się zapisać. Zwykła próba
wraca najwcześniej po 30 min, potem coraz rzadziej, aż do 6 h (dbstore.REFUSAL_RETRY), i od razu po zmianie kodu, limitu albo
przełącznika. Notatka dotyczy jednej generacji, więc udany zapis ją unieważnia.
Logi bez treści rekordów (repozytorium publiczne): tylko liczby i statusy.
Porażka źródła w podsumowaniu (`failed_detail`): ostatnie próby z dziennika pobrań (numer, wynik, status HTTP, ms) i dobowy
profil czasu odpowiedzi tego źródła — bez adresów; sam kod TIMEOUT nie odróżnia zawieszenia od zbyt wolnej odpowiedzi.
`timeout_phase`: gdzie stanęła ostatnia próba — connect i tls to brak połączenia, response i body to serwer, który je przyjął i zamilkł.
`network_phase`: to samo dla NETWORK_UNAVAILABLE, czyli połączenia odrzuconego albo zerwanego; przy kilku adresach etap ostatniego z nich.
Źródło PARTIAL w podsumowaniu (`partial`): powód (np. TIME_BUDGET, PROCESS_DETAILS_DEFERRED) i liczniki z notatek przebiegu
(odłożone szczegóły, rezygnacje) — PARTIAL nie jest porażką, ale z logu musi być widać, które źródło nadrabia i dlaczego.
Odrzucone rekordy w podsumowaniu (`rejected`): {źródło: {rejected, seen, codes}} — przebieg, który odrzuca rekordy (np. po
zmianie formatu u źródła), kończy się OK albo OK_NO_CHANGE i bez tego pola nie zostawia śladu w logu ani w pakiecie.
Tylko liczby i kody (do 25 odrzuceń na przebieg w notatkach); exit i statusy bez zmian.
Zwolnione z backoffu w podsumowaniu (`backoff_released`): {źródło: źródło, którego sukces na tym samym hoście je zwolnił} —
po awarii hostu źródło dostaje jedną próbę w następnym cyklu zamiast czekać do 6 h (gi_sources.runner); tylko nazwy źródeł.
Rytm źródła w podsumowaniu (`quiet`): {źródło: sekundy do następnego zapytania} dla przebiegów, po których kalendarz źródła
wydłużył odstęp (np. głosowania Sejmu poza dniami posiedzeń; gi_sources.runner.quiet_delay); `quiet_error`: błąd odczytu
kalendarza (został zwykły odstęp). Statusy, porażki i exit bez zmian.
Ciche źródła w podsumowaniu (`silent`, zawsze, także puste): {źródło: {last_success_at, limit_h, failures, code}} — włączone
źródło bez udanego odczytu dłużej, niż wynosi jego własna granica świeżości (ta sama co w pakiecie dnia). Pojedyncza porażka
wraca sama w następnych cyklach, więc nie trafia tutaj; zgłoszenie dla właściciela prowadzi tools/gi_dispatcher_watch.py.
Telemetria w podsumowaniu (`telemetry`, 30 dni): skuteczność i świeżość każdego źródła, powroty po awariach i lista zapisanych
cykli z dziennika w bazie (runner/telemetry.py). Kod wyjścia i statusy bez zmian: to pomiar, nie ocena cyklu.
"""
import gzip, hashlib, json, math, os, re, sqlite3, subprocess, sys, tempfile, time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from . import dbstore, generations, retention, telemetry
from .kv import KV, KVError, Conflict

# gi_sources odmawia katalogu danych wewnątrz swojego kodu — domyślnie katalog tymczasowy poza repozytorium
DATA = Path(os.environ.get('GI_DATA_DIR') or Path(tempfile.gettempdir()) / 'gi-runner-data').resolve()
DB = DATA / 'gi_sources.sqlite3'
KEY_DB, KEY_PREV, KEY_META = 'gi/db.sqlite3.gz', 'gi/db.prev.sqlite3.gz', 'gi/meta.json'
WARSAW = ZoneInfo('Europe/Warsaw')
# Budżet od startu main(): gi.yml daje zadaniu 30 min, z czego ~1 min zajmują checkout, Python i zależności.
CYCLE_BUDGET, SAVE_RESERVE, RUN_TIMEOUT, BRIEF_TIMEOUT, BRIEF_MIN = 1500, 240, 1500, 600, 120
# `run --due` dostaje termin o RUN_MARGIN s krótszy od limitu procesu (start Pythona, otwarcie bazy, wydruk wyników) i sam
# nie zaczyna źródła, którego najgorszy przypadek by go przekroczył — limit procesu zabija go tylko wtedy, gdy pojedyncze
# zapytanie wyjdzie poza własne granice (wynik takiego zabicia: brak statusów źródeł i czerwony cykl bez wskazania źródła)
RUN_MARGIN = 30
KV_GRACE = 180
# GI-019: `run --due` nie startuje, gdy po rezerwie na zapis (i pakiet) zostaje mniej niż RUN_MIN s — dawny wymuszony minimum
# 60 s potrafił przekroczyć budżet cyklu (limit zadania gi.yml zabija wtedy zapis w połowie części)
RUN_MIN = 60
DEFERRED_STATUS = 'DEFERRED_CYCLE_TIME'
# GI-012/013: pakiet dnia wskazuje meta (brief_refs: data → generacja, okno, klucze, SHA-256 i rozmiary pary JSON/MD);
# meta trzyma odnośniki z ostatnich BRIEF_REFS_KEEP dat (kontrola 24 h i odbiór dostawy patrzą najwyżej kilka dni wstecz)
BRIEF_REFS_KEEP = 14
BRIEF_READBACK_TRIES, BRIEF_READBACK_WAIT = 3, 5.0


def brief_clock(now=None):
    """(klucz daty pakietu, czy minęło zamknięcie dnia redakcyjnego). Domyślnie 20:45 Europe/Warsaw przez cały rok i data
    warszawska; GI_BRIEF_AFTER_UTC (jawnie ustawione) przywraca dawny zegar i datę UTC."""
    now = now or datetime.now(timezone.utc)
    after_utc = os.environ.get('GI_BRIEF_AFTER_UTC')
    if after_utc:
        now = now.astimezone(timezone.utc)
        return now.strftime('%Y-%m-%d'), now.strftime('%H:%M') >= after_utc
    local = now.astimezone(WARSAW)
    return local.date().isoformat(), local.strftime('%H:%M') >= (os.environ.get('GI_BRIEF_AFTER_LOCAL') or '20:45')


def clear_dead_leases(path) -> int:
    """Blokady `run --due`, który skończył się bez ich zwolnienia: zabity przy limicie czasu albo z braku pamięci (bez
    `finally`) lub z pełnym dyskiem. Ich właściciel nie żyje, a cykl jest jedynym zapisującym tej prywatnej kopii bazy
    (CAS generacji w KV). Zapisane do KV kazałyby następnemu cyklowi czekać do wygaśnięcia — harmonogram 30 min > odstęp
    cykli 15 min: SCHEDULER_ALREADY_RUNNING, exit 1. Bez blokad plik zostaje bajt w bajt (nieudany cykl bez zmian nic
    nie zapisuje; samo DELETE na pustej tabeli zmienia nagłówek)."""
    if not Path(path).exists():
        return 0
    con = sqlite3.connect(path)
    try:
        if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='leases'").fetchone() \
                or not con.execute('SELECT 1 FROM leases').fetchone():
            return 0
        cleared = con.execute('DELETE FROM leases').rowcount
        con.commit()
        return cleared
    finally:
        con.close()


def _rank(values, share):
    """Percentyl metodą najbliższej rangi (values posortowane rosnąco, niepuste)."""
    return values[max(0, math.ceil(share * len(values)) - 1)]


def failure_detail(path, failed, now=None, last=4) -> dict:
    """Dla każdego (źródło, run_id) z porażką: ostatnie próby tego przebiegu i profil źródła z 24 h, z dziennika pobrań
    (fetch_receipts) — tylko do odczytu. Udane próby blisko limitu czasu = serwer wolny (limit za ciasny); udane szybkie,
    a porażki równo na limicie = serwer się zawiesza (awaria źródła). Tylko liczby i kody: logi repozytorium są publiczne."""
    now = now or datetime.now(timezone.utc)
    since = (now - timedelta(hours=24)).astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    con = sqlite3.connect(Path(path).as_uri() + '?mode=ro', uri=True, timeout=5)
    try:
        if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='fetch_receipts'").fetchone():
            return {}
        detail = {}
        for source_id, run_id in failed:
            day = con.execute('SELECT run_id, attempt, outcome, status, elapsed_ms FROM fetch_receipts '
                              'WHERE source_id=? AND requested_at>=? ORDER BY fetch_id', (source_id, since)).fetchall()
            mine = [[attempt, outcome, status, ms] for run, attempt, outcome, status, ms in day if run == run_id]
            answered = sorted(ms for _run, _attempt, outcome, _status, ms in day if str(outcome).startswith('HTTP_'))
            profile = {'requests': len(day), 'timeouts': sum(1 for row in day if row[2] == 'TIMEOUT'),
                       'answered': len(answered)}
            if answered:
                profile.update(ms_p50=_rank(answered, 0.5), ms_p90=_rank(answered, 0.9), ms_max=answered[-1])
            detail[source_id] = {'last_attempts': mine[-last:], 'day': profile}
            # GI-183/196: gdzie stanęła ostatnia próba (connect, tls, response, body); z error_detail tylko to jedno słowo
            code, why = con.execute('SELECT error_code, error_detail FROM runs WHERE run_id=?', (run_id,)).fetchone() or (None, None)
            field = {'TIMEOUT': 'timeout_phase', 'NETWORK_UNAVAILABLE': 'network_phase'}.get(code)
            phase = re.search(r' phase=(connect|tls|response|body)$', why or '')
            if field and phase:
                detail[source_id][field] = phase[1]
        return detail
    finally:
        con.close()


def partial_detail(path, partial) -> dict:
    """Dla każdego (źródło, run_id, kod) przebiegu PARTIAL: powód i liczniki z notatek przebiegu (runs.notes_json) — tylko
    do odczytu. PARTIAL nie jest porażką, ale bez nazwy źródła i powodu nie widać z logu, czy źródło nadrabia (TIME_BUDGET
    po #41) ani ile szczegółów odłożono (#42). Tylko kody i liczby: logi repozytorium są publiczne."""
    detail = {source_id: {'reason': code} for source_id, _run_id, code in partial}
    con = sqlite3.connect(Path(path).as_uri() + '?mode=ro', uri=True, timeout=5)
    try:
        if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='runs'").fetchone():
            return detail
        for source_id, run_id, _code in partial:
            row = con.execute('SELECT notes_json FROM runs WHERE run_id=?', (run_id,)).fetchone()
            try:
                notes = json.loads(row[0]) if row and row[0] else {}
            except ValueError:
                notes = {}
            if not isinstance(notes, dict):
                continue
            item = detail[source_id]
            if notes.get('partial_reason'):
                item['reason'] = str(notes['partial_reason'])[:60]
            if notes.get('time_budget_seconds'):
                item['time_budget_seconds'] = notes['time_budget_seconds']
            if isinstance(notes.get('details_deferred'), list):
                item['details_deferred'] = len(notes['details_deferred'])
            rejections = notes.get('rejections') if isinstance(notes.get('rejections'), list) else []
            given_up = sum(1 for item in rejections if isinstance(item, dict) and str(item.get('code')).endswith(':GIVEN_UP'))
            if given_up:
                item['details_given_up'] = given_up
        return detail
    finally:
        con.close()


def backoff_released(path, since: str) -> dict:
    """Źródła, którym w tym cyklu zwolniono backoff po sukcesie innego źródła z tego samego hostu (zdarzenia
    `source.backoff.released` w dzienniku od `since`): {źródło: źródło, którego sukces je zwolnił}. Tylko odczyt, tylko
    nazwy źródeł. Bez tego nie widać z logu, czy źródło po awarii hostu wraca przed zamknięciem wydania."""
    con = sqlite3.connect(Path(path).as_uri() + '?mode=ro', uri=True, timeout=5)
    try:
        if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='event_log'").fetchone():
            return {}
        released = {}
        for subject, detail in con.execute("SELECT subject, detail_json FROM event_log WHERE action='source.backoff.released' "
                                           "AND status='OK' AND occurred_at>=? ORDER BY occurred_at", (since,)):
            try:
                by = json.loads(detail or '{}').get('by')
            except (ValueError, AttributeError):
                by = None
            released[str(subject)] = str(by or '?')
        return dict(sorted(released.items()))
    finally:
        con.close()


def _silence_state(con, state):
    """Only for SOURCE_SILENT: a partial run without usable data does not end an outage.
    Preserve the saved timestamp when there is no matching journal entry (older stores).
    """
    last = state['last_success_at']
    failures, code = state['consecutive_failures'], state['last_code']
    if not last:
        return last, failures, code
    skipped = False
    count = 0
    for run in con.execute("""SELECT status, finished_at, records_seen, observations_new, observations_revised, notes_json
                              FROM runs WHERE source_id=? AND finished_at IS NOT NULL
                              ORDER BY started_at DESC, rowid DESC""", (state['source_id'],)):
        if run['status'] in ('OK', 'OK_NO_CHANGE', 'PARTIAL'):
            if not skipped and run['finished_at'] != last:
                break  # journal and saved state disagree; do not substitute a different success
            if run['status'] != 'PARTIAL':
                return run['finished_at'], count if skipped else failures, code
            try:
                notes = json.loads(run['notes_json'])
            except (TypeError, ValueError):
                notes = {}
            if not isinstance(notes, dict):
                notes = {}
            # Older partial runs can prove acceptance with persisted counters or a metadata update.
            if (run['records_seen'] or run['observations_new'] or run['observations_revised']
                    or any(type(notes.get(k)) is int and notes[k] > 0
                           for k in ('observations_seen', 'observations_metadata_updated'))):
                return run['finished_at'], count if skipped else failures, code
            if count == 0:
                reason = notes.get('partial_reason')
                code = code or (reason if isinstance(reason, str) and re.fullmatch('[A-Z0-9_]{1,60}', reason) else 'PARTIAL')
            skipped = True
        count += 1
    return (None, count, code) if skipped else (last, failures, code)


def silent_sources(path, now=None) -> dict:
    """Włączone źródła bez udanego odczytu dłużej niż ich granica świeżości (gi_sources.runner.freshness_limit) — tylko do odczytu.
    Źródło bez żadnego sukcesu liczy się od pierwszej próby; sukces z datą z przyszłości niczego nie potwierdza (freshness: FUTURE). Źródła spoza kodu (wycofany adapter) nikt nie pyta, więc go tu nie ma."""
    from gi_sources.registry import build_adapters
    from gi_sources.runner import FUTURE_TOLERANCE_SECONDS, freshness_limit
    now, found = now or datetime.now(timezone.utc), {}
    adapters = build_adapters()
    con = sqlite3.connect(Path(path).as_uri() + '?mode=ro', uri=True, timeout=5)
    con.row_factory = sqlite3.Row
    try:
        for state in con.execute('SELECT s.*, (SELECT MIN(r.started_at) FROM runs r WHERE r.source_id=s.source_id) AS first_try, '
                                 '(SELECT r.error_code FROM runs r WHERE r.run_id=s.last_run_id) AS last_code '
                                 'FROM source_state s WHERE s.enabled=1 ORDER BY s.source_id').fetchall():
            last, failures, code = _silence_state(con, state)
            adapter, since = adapters.get(state['source_id']), last or state['first_try']
            if adapter is None or since is None:
                continue
            limit = freshness_limit(dict(state), adapter)
            age = (now - datetime.fromisoformat(since.replace('Z', '+00:00'))).total_seconds()
            if age > limit or age < -FUTURE_TOLERANCE_SECONDS:
                found[state['source_id']] = {'last_success_at': last, 'limit_h': round(limit / 3600),
                                             'failures': failures, 'code': code}
        return found
    finally:
        con.close()


def quiet_detail(path, run_ids) -> tuple[dict, dict]:
    """({źródło: quiet_interval_seconds}, {źródło: quiet_error}) z runs.notes_json przebiegów tego cyklu — tylko odczyt,
    tylko nazwy źródeł, liczby i nazwy wyjątków. Bez tego z logu nie widać, czemu źródło nie było pytane co 30 min."""
    quiet, errors = {}, {}
    if not run_ids:
        return quiet, errors
    con = sqlite3.connect(Path(path).as_uri() + '?mode=ro', uri=True, timeout=5)
    try:
        if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='runs'").fetchone():
            return quiet, errors
        marks = ','.join('?' * len(run_ids))
        for source_id, notes in con.execute('SELECT source_id, notes_json FROM runs WHERE run_id IN (%s)' % marks,
                                            list(run_ids)):
            try:
                data = json.loads(notes or '{}')
            except ValueError:
                continue
            if not isinstance(data, dict):
                continue
            if isinstance(data.get('quiet_interval_seconds'), int):
                quiet[str(source_id)] = data['quiet_interval_seconds']
            if data.get('quiet_error'):
                errors[str(source_id)] = str(data['quiet_error'])[:60]
        return dict(sorted(quiet.items())), dict(sorted(errors.items()))
    finally:
        con.close()


def rejection_codes(path, rejected) -> dict:
    """Dla każdego (źródło, run_id) przebiegu z odrzuconymi rekordami: {kod: liczba} z runs.notes_json (`rejections`, do 25
    na przebieg) — tylko do odczytu, tylko kody (bez `where`: identyfikatory rekordów zostają w bazie)."""
    codes = {}
    con = sqlite3.connect(Path(path).as_uri() + '?mode=ro', uri=True, timeout=5)
    try:
        if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='runs'").fetchone():
            return codes
        for source_id, run_id in rejected:
            row = con.execute('SELECT notes_json FROM runs WHERE run_id=?', (run_id,)).fetchone()
            try:
                notes = json.loads(row[0]) if row and row[0] else {}
            except ValueError:
                notes = {}
            items = notes.get('rejections') if isinstance(notes, dict) and isinstance(notes.get('rejections'), list) else []
            for item in items:
                if isinstance(item, dict) and item.get('code'):
                    per = codes.setdefault(source_id, {})
                    code = str(item['code'])[:60]
                    per[code] = per.get(code, 0) + 1
        return codes
    finally:
        con.close()


def current_generation(kv):
    """Generacja meta tuż przed zapisem: 0 przy braku meta (pusty start), None przy meta nieczytelnej — wtedy nie zapisujemy."""
    blob = kv.get(KEY_META)
    if blob is None:
        return 0
    try:
        return dbstore.parse_meta(blob)['generation']
    except dbstore.Inconsistent:
        return None


def conflict_effect(get, current, gen, new_meta, written, restored=False):
    """Co konflikt zostawił w magazynie, według mety odczytanej po odmowie (None: nieczytelna). KV pokazuje ją z opóźnieniem, więc
    komunikat rozróżnia, co wiadomo, a czego nie; rozstrzyga następny cykl, który czyta całą bazę z sumami."""
    if current is None:
        return 'mety nie da się teraz odczytać, więc nie wiadomo, czy wskazywana baza jest cała'
    if current.get('sha256') == new_meta['sha256'] and current.get('generation') == new_meta['generation']:
        return 'magazyn pokazuje już metę tego cyklu, więc zapis się udał, tylko potwierdzenie zginęło'
    if current.get('generation', 0) == gen:                 # odmowa znaczy, że obowiązuje już inna
        return 'magazyn pokazuje jeszcze metę sprzed konfliktu, więc nie wiadomo, czy wskazywana baza jest cała'
    try:
        keys = {KEY_DB} if dbstore.layout(current) == 'gzip-legacy' else {p['key'] for p in current['store']['parts']}
    except dbstore.Inconsistent:
        return 'obowiązująca meta ma nieznany opis bazy, więc nie wiadomo, czy baza jest cała'
    if keys & set(written) and not restored:
        try:
            whole = bool(dbstore.read_db(get, current))     # drugi mógł zapisać swoje części już po naszych
        except dbstore.Inconsistent:
            whole = False
        except KVError:
            return 'meta nie zmieniona przez ten cykl, a jej bazy nie da się teraz odczytać, więc nie wiadomo, czy jest cała'
        if not whole:
            return 'meta nie zmieniona przez ten cykl, ale jej baza nadpisana danymi tego cyklu'
    return 'meta nie zmieniona przez ten cykl, wskazywana baza nienaruszona'


class BriefNotPublished(Exception):
    """Para JSON/MD pakietu nie potwierdzona odczytem zwrotnym: meta nie wskaże pakietu tej daty (GI-012/013)."""


def brief_keys(day, generation, layout='date'):
    """Klucze pary pakietu. 'date' (domyślnie, zgodne z dotychczasowymi czytelnikami): gi/brief/<data>.json/.md.
    'generation' (GI_BRIEF_LAYOUT=generation — kandydat do decyzji właściciela, bo podwaja miejsce zajmowane przez pakiety
    w KV): niezmienne gi/brief/<data>/g<generacja>.json/.md; kopia pod kluczem daty dopiero po zatwierdzeniu meta."""
    if layout == 'generation':
        return f'gi/brief/{day}/g{generation}.json', f'gi/brief/{day}/g{generation}.md'
    return f'gi/brief/{day}.json', f'gi/brief/{day}.md'


def publish_brief(put, get, day, generation, pending, layout='date', tries=BRIEF_READBACK_TRIES, wait=BRIEF_READBACK_WAIT,
                  sleep=time.sleep):
    """Zapisuje parę JSON/MD i potwierdza OBA pliki odczytem zwrotnym (dokładne bajty). Zwraca odnośnik do meta
    {generation, since, until, json: {key, sha256, bytes}, md: {...}}. Para nie potwierdzona → BriefNotPublished: meta nie
    wskazuje wtedy pakietu tej daty, kursor okna (last_brief_*) się nie przesuwa, a następny cykl buduje pakiet od nowa."""
    files = list(zip(('json', 'md'), brief_keys(day, generation, layout), (pending['json'], pending['md'])))
    ref = {'generation': generation, 'since': pending['since'], 'until': pending['until']}
    for kind, key, data in files:
        put(key, data)
        ref[kind] = {'key': key, 'sha256': hashlib.sha256(data).hexdigest(), 'bytes': len(data)}
    for kind, key, data in files:
        for attempt in range(tries):
            try:
                same = get(key) == data
            except (KVError, SystemExit) as e:     # runner.kv: typowany błąd odczytu (GI-026); SystemExit — dawne atrapy
                raise BriefNotPublished(f'{kind}: odczyt zwrotny — {e}') from None
            if same:
                break
            if attempt + 1 < tries:
                sleep(wait)
        else:
            raise BriefNotPublished(f'{kind}: odczyt zwrotny niezgodny z zapisanymi bajtami')
    return ref


def keep_brief_refs(refs, day, ref, keep=BRIEF_REFS_KEEP):
    """Odnośniki pakietów w meta: dopisany `day`, najwyżej `keep` najnowszych dat."""
    out = {k: v for k, v in (refs if isinstance(refs, dict) else {}).items() if isinstance(k, str)}
    out[day] = ref
    return {k: out[k] for k in sorted(out)[-keep:]}


def save_conditions(layout):
    """Od czego zależy, czy baza zmieści się w magazynie: kod, układ, limity, przełączniki. Zmiana któregokolwiek po odmowie
    zapisu znaczy próbę w najbliższym cyklu (dbstore.held_refusal)."""
    return {'code': os.environ.get('GITHUB_SHA', ''), 'layout': layout, 'raw_limit': dbstore.RAW_READ_LIMIT,
            'parts_limit': [dbstore.MAX_PARTS, dbstore.PART_BYTES], 'value_limit': dbstore.KV_VALUE_LIMIT,
            'compact': os.environ.get('GI_DB_COMPACT') == '1', 'retention': os.environ.get('GI_DB_RETENTION') or 'off'}


def gi(*args, timeout=RUN_TIMEOUT):
    return subprocess.run([sys.executable, '-m', 'gi_sources', '--data-dir', str(DATA), *args], capture_output=True, text=True,
                          encoding='utf-8', errors='replace', timeout=timeout)


def main() -> int:
    started = time.monotonic()
    budget = float(os.environ.get('GI_CYCLE_BUDGET_SECONDS') or CYCLE_BUDGET)
    left = lambda: budget - (time.monotonic() - started)  # noqa: E731
    # GI-020: wspólny termin wszystkich operacji KV — koniec budżetu cyklu + KV_GRACE (gi.yml: 30 min zadania, ~1 min
    # przygotowania); po nim żadna próba ani czekanie, tylko typowany błąd KVTimeout z komunikatem, zamiast zabicia
    # zadania przez limit GitHub w połowie zapisu
    kv = KV.from_env(deadline=started + budget + KV_GRACE)
    written = []        # GI-014: klucze faktycznie zapisane w tym cyklu (bez wartości) — każdy komunikat o skutkach z tej listy

    def put(key, data, *, report_failure=True, **kw):
        try:
            kv.put(key, data, **kw)
        except Conflict:
            raise
        except BaseException:           # ślad wcześniejszych zapisów przed wyjściem (KVError, przerwanie)
            if report_failure:          # krok, który sam obsługuje błąd (retencja), nie ogłasza nieudanego cyklu
                print(json.dumps({'error': f'zapis {key} nieudany', **effects()}))
            raise
        written.append(key)

    def effects():
        return {'kv_written': len(written), 'kv_written_keys': list(written)}

    def nothing_written(what):
        return f'{what} — nic nie zapisano' if not written else \
            f'{what} — baza i meta bez zmian; wcześniej w tym cyklu zapisano {len(written)} kluczy (kv_written_keys)'
    if kv.mock is None and os.environ.get('GITHUB_ACTIONS') != 'true' and os.environ.get('GI_CYCLE_LOCAL_WRITER') != '1':
        print(json.dumps({'error': 'cykl poza GitHub Actions zapisywałby do produkcyjnego KV równolegle z harmonogramem — '
                                   'wstrzymaj workflow „GI — cykl źródeł” i ustaw GI_CYCLE_LOCAL_WRITER=1; nic nie zapisuję'}))
        return 2
    want_layout = os.environ.get('GI_DB_LAYOUT') or 'gzip-legacy'   # pusta zmienna = domyślnie
    if want_layout not in ('gzip-legacy', 'xz-ab', 'xz-gen'):
        print(json.dumps({'error': f'nieznany GI_DB_LAYOUT={want_layout}'})); return 2
    # produkcyjne KV przyjmuje tylko REAL_PUBLIC_SOURCES; atrapa KV_MOCK_DIR w testach także TEST_FIXTURE
    nature = dbstore.GI_NATURE if kv.mock is None else (dbstore.GI_NATURE, 'TEST_FIXTURE')
    try:
        # pusty start tylko jawnie (GI_BOOTSTRAP=1) i tylko przy magazynie bez śladów historii; brak meta = HOLD (GI-007)
        meta, prev_raw = dbstore.load_consistent(kv.get, wait=float(os.environ.get('GI_CONSISTENCY_WAIT', '20')),
                                                 bootstrap=os.environ.get('GI_BOOTSTRAP') == '1')
        if not meta and want_layout == 'xz-gen' and kv.get(dbstore.PENDING) is not None:
            raise dbstore.Inconsistent('brak gi/meta.json przy śladach istniejącej bazy')
        fell_back = None
    except dbstore.Inconsistent as e:
        try:
            if want_layout != 'xz-ab':
                raise dbstore.Inconsistent(f'układ {want_layout}')
            meta, prev_raw, fell_back = dbstore.fall_back(kv.get, time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), nature)
        except dbstore.Inconsistent as why:
            print(json.dumps({'error': f'baza w KV niespójna z meta ({e}) — nic nie zapisuję; poprzednia bez użycia: {why}'})); return 3
        print(f'::warning::Magazyn GI: bieżąca baza (generacja {meta["generation"]}) jest uszkodzona ({e}). Cykl pracuje dalej na '
              f'poprzedniej, sprawdzonej (generacja {fell_back}, dane z {meta["data_at"]}); brakujące zbierze ze źródeł od nowa')
    gen = int(meta.get('generation', 0))
    fallen = {} if fell_back is None else {'fell_back': {'damaged': gen, 'to': fell_back}}
    conditions, last_refusal = save_conditions(want_layout), dbstore.read_refusal(kv.get, meta)

    def refused(summary, note, next_try):
        """Kod 7: ::error:: dla człowieka, wiersz podsumowania z size_state dla alarmu magazynu (tools/gi_dispatcher_watch.py)."""
        whole = '' if not gen else 'Zapisane dane są całe. ' if fell_back is None else \
            f'Jest uszkodzona, cała jest poprzednia ({fell_back}). '            # przeczytane wyżej razem z sumami
        then = (f'Do {next_try} cykle nie pytają źródeł, chyba że zmieni się kod, limit albo przełącznik' if next_try else
                'Zapis notatki o tym nie jest potwierdzony, więc następny cykl może zapytać źródła od nowa')
        room = ('' if conditions['compact'] or want_layout == 'gzip-legacy' else
                ' Ok. 10 % miejsca zwalnia GI_DB_COMPACT=1 (DEC-17 krok 2, decyzja właściciela).')
        print(f'::error::Magazyn GI: {dbstore.refusal_text(meta, note)}. {whole}{then}.{room}')
        print(json.dumps({**summary, **fallen, 'size_state': 'refused', 'save_refused': {**note, 'next_try': next_try}, 'generation': gen,
                          'layout': want_layout, **effects(),
                          # dziennik powrotów także przy odmowie: bez niego alarm zamknąłby zgłoszenie powrotu, jakby minęły 72 h
                          **{key: meta[key] for key in ('fell_back_log',) if key in meta}}))
        return 7

    def refuse(reason):
        note = dbstore.refusal(meta, last_refusal, conditions, reason, time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()))
        summary['error'], next_try = nothing_written('baza za duża na magazyn'), None
        try:
            put(dbstore.REFUSAL_KEY, json.dumps(note).encode(), report_failure=False)
        except (KVError, Conflict) as e:
            summary['refusal_note_error'] = type(e).__name__
        else:
            summary['error'] = 'baza za duża na magazyn — baza i meta bez zmian, zapisana notatka o odmowie (kv_written_keys)'
            next_try = dbstore.refusal_next(note)
        return refused(summary, note, next_try)
    if dbstore.held_refusal(last_refusal, conditions, time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())):
        return refused({'exit': 1, 'seconds': 0, 'run_skipped': {'reason': 'STORE_REFUSED'},
                        'error': nothing_written('baza za duża na magazyn, cykl czeka')}, last_refusal, dbstore.refusal_next(last_refusal))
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
        # GI-017: pliki -wal/-shm/-journal z wcześniejszego przebiegu w tym katalogu (np. odrzucony zapis lokalnego operatora)
        # należą do innego, niezweryfikowanego stanu — SQLite odtworzyłby je na pobranej generacji
        for side in ('-wal', '-shm', '-journal'):
            Path(f'{DB}{side}').unlink(missing_ok=True)
        DB.write_bytes(prev_raw)
    today, brief_due = brief_clock()
    want_brief = brief_due and meta.get('last_brief_date') != today and os.environ.get('GI_BRIEF', '1') == '1'
    # GI-019: limit procesu nigdy nie wychodzi poza budżet cyklu minus rezerwa na zapis (i pakiet); za mało czasu = bez
    # nowych zapytań do źródeł (źródła zostają należne), a cykl kończy się uczciwie kodem 1, nie zabiciem w trakcie zapisu
    run_timeout = min(RUN_TIMEOUT, left() - SAVE_RESERVE - (BRIEF_TIMEOUT if want_brief else 0))
    run_args = os.environ.get('GI_RUN_ARGS', 'run --due').split()
    if '--due' in run_args and '--deadline-seconds' not in run_args:
        run_args += ['--deadline-seconds', str(max(0, int(run_timeout) - RUN_MARGIN))]
    t0 = time.time()
    run_since = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(t0 - 1))
    run_skipped = run_timeout < RUN_MIN
    if run_skipped:
        r = subprocess.CompletedProcess(run_args, 1, stdout='[]', stderr='')
    else:
        try:
            r = gi(*run_args, timeout=run_timeout)
        except subprocess.TimeoutExpired:
            # zakończone jednostki są już zatwierdzone w lokalnej bazie: sprawdzić (integrity_check) i zapisać, nie wyrzucać
            r = subprocess.CompletedProcess(run_args, 124, stdout='', stderr=f'przekroczony limit {round(run_timeout)} s')
    summary = {'exit': r.returncode, 'seconds': round(time.time() - t0, 1), **fallen}
    if run_skipped:
        summary['run_skipped'] = {'reason': 'TIME_BUDGET', 'run_seconds_left': max(0, math.floor(run_timeout)),
                                  'min_seconds': RUN_MIN}
        print('::warning::Cykl GI: za mało czasu na `run --due` po rezerwie na zapis — bez zapytań do źródeł (zostają należne)')
    if r.returncode == 124:
        summary['timeout_seconds'] = round(run_timeout)
    if r.returncode:  # komunikat błędu (bez danych rekordów) do diagnozy
        summary['stderr_tail'] = r.stderr.strip()[-300:]
        try:
            cleared = clear_dead_leases(DB)
        except sqlite3.Error as e:       # np. nadal pełny dysk: baza z cudzą blokadą nie może trafić do KV
            print(json.dumps({**summary, 'error': nothing_written(f'nie da się zwolnić blokad przerwanego przebiegu ({type(e).__name__})'),
                              **effects()})); return 5
        if cleared:
            summary['dead_leases_cleared'] = cleared
    try:
        out = json.loads(r.stdout)
        runs = [x for x in (out if isinstance(out, list) else out.get('runs', [out])) if isinstance(x, dict)]
        # `gi_sources run --due` drukuje listę RunResult.__dict__: liczniki są w `counters` (None przy pominięciu)
        counted = lambda key: sum(int((x.get('counters') or {}).get(key) or 0) for x in runs)  # noqa: E731
        summary.update(sources=len(runs), records_new=counted('records_new'), records_revised=counted('records_revised'),
                       observations_new=counted('observations_new'), observations_revised=counted('observations_revised'),
                       statuses={s: sum(1 for x in runs if x.get('status') == s) for s in {x.get('status') for x in runs}})
        # które źródła przebiegły bez wady: bez nazw brak źródła w failed/partial/rejected nie odróżnia poprawnego
        # przebiegu od takiego, który się w tym cyklu nie odbył (kontrole po scaleniu i po powrocie źródła z backoffu)
        ok = {str(x['source_id']): str(x['status']) for x in runs
              if x.get('source_id') and x.get('status') in ('OK', 'OK_NO_CHANGE')}
        if ok:
            summary['ok'] = dict(sorted(ok.items()))
        # które źródło i z jakim kodem — bez tego porażki cyklu nie da się przypisać źródłu z samego logu (tylko kody)
        failed = {str(x.get('source_id') or '(cykl)'): str(x.get('error_code') or x.get('status')) for x in runs
                  if x.get('status') not in ('OK', 'OK_NO_CHANGE', 'PARTIAL', DEFERRED_STATUS)}
        if failed:
            summary['failed'] = dict(sorted(failed.items()))
        # nie uruchomione, bo nie zmieściłyby się w czasie tego cyklu: nie porażka źródła, ale widoczne — zostają należne
        # i jako najbardziej zaległe idą pierwsze w następnym cyklu
        deferred = sorted(str(x.get('source_id')) for x in runs if x.get('status') == DEFERRED_STATUS)
        if deferred:
            summary['deferred'] = deferred
            print('::warning::Cykl GI: źródła przesunięte do następnego cyklu (brak czasu w tym) — %d: %s'
                  % (len(deferred), ', '.join(deferred)))
        # źródła zwolnione z backoffu po sukcesie innego źródła z tego hostu: dostaną próbę w następnym cyklu
        try:  # diagnoza nie może zmienić wyniku cyklu ani zapisu
            released = backoff_released(DB, run_since)
            if released:
                summary['backoff_released'] = released
        except Exception as error:  # noqa: BLE001
            summary['backoff_released_error'] = type(error).__name__
        # rytm źródła: które przebiegi wydłużyły odstęp według kalendarza źródła (i czy kalendarz dało się odczytać)
        try:  # diagnoza nie może zmienić wyniku cyklu ani zapisu
            quiet, quiet_errors = quiet_detail(DB, [str(x['run_id']) for x in runs if x.get('run_id')])
            if quiet:
                summary['quiet'] = quiet
            if quiet_errors:
                summary['quiet_error'] = quiet_errors
        except Exception as error:  # noqa: BLE001
            summary['quiet_detail_error'] = type(error).__name__
        # PARTIAL nie jest porażką, ale musi być widać które źródło i dlaczego (nadrabianie po TIME_BUDGET, odłożone szczegóły)
        partial = sorted((str(x['source_id']), str(x['run_id']), str(x.get('error_code') or 'PARTIAL')) for x in runs
                         if x.get('source_id') and x.get('run_id') and x.get('status') == 'PARTIAL')
        if partial:
            try:  # diagnoza nie może zmienić wyniku cyklu ani zapisu
                summary['partial'] = partial_detail(DB, partial)
            except Exception as error:  # noqa: BLE001
                summary['partial'] = {source_id: {'reason': code} for source_id, _run_id, code in partial}
                summary['partial_detail_error'] = type(error).__name__
        # odrzucone rekordy: przebieg OK/OK_NO_CHANGE z samymi odrzuceniami (zmiana formatu u źródła) nie jest porażką,
        # ale bez tego pola nie zostawia żadnego śladu — liczby z liczników przebiegu, kody z notatek (tylko odczyt)
        try:  # diagnoza nie może zmienić wyniku cyklu, zapisu ani pozostałych pól podsumowania (failed_detail niżej)
            rejected, runs_rejecting = {}, []
            for x in runs:
                counters = x.get('counters') or {}
                count = int(counters.get('rejected') or 0) if x.get('source_id') else 0
                if count > 0:
                    item = rejected.setdefault(str(x['source_id']), {'rejected': 0, 'seen': 0})
                    item['rejected'] += count
                    item['seen'] += int(counters.get('records_seen') or 0)
                    if x.get('run_id'):
                        runs_rejecting.append((str(x['source_id']), str(x['run_id'])))
            if rejected:
                summary['rejected'] = dict(sorted(rejected.items()))
                for source_id, codes in rejection_codes(DB, sorted(runs_rejecting)).items():
                    summary['rejected'][source_id]['codes'] = dict(sorted(codes.items()))
        except Exception as error:  # noqa: BLE001
            summary['rejected_detail_error'] = type(error).__name__
        broken = sorted((str(x['source_id']), str(x['run_id'])) for x in runs
                        if x.get('source_id') and x.get('run_id') and str(x.get('status') or '').startswith('FAILED'))
        if broken:
            try:  # diagnoza nie może zmienić wyniku cyklu ani zapisu
                summary['failed_detail'] = failure_detail(DB, broken)
            except Exception as error:  # noqa: BLE001
                summary['failed_detail_error'] = type(error).__name__
    except Exception:  # noqa: BLE001
        summary['stdout_bytes'] = len(r.stdout)
    # źródło, które milczy dłużej niż jego granica: porażki pojedynczych cykli tego nie mówią, a cykl z innymi źródłami jest zielony
    try:  # diagnoza nie może zmienić wyniku cyklu ani zapisu
        summary['silent'] = silent_sources(DB)
    except Exception as error:  # noqa: BLE001
        summary['silent_error'] = type(error).__name__
    try:  # pomiar nie może zmienić wyniku cyklu ani zapisu
        summary['telemetry'] = telemetry.measure(DB, datetime.now(timezone.utc) - timedelta(seconds=time.monotonic() - started))
    except Exception as error:  # noqa: BLE001
        summary['telemetry_error'] = type(error).__name__
    # pakiet dzienny (raz na datę warszawską, po zamknięciu dnia redakcyjnego)
    today, brief_due = brief_clock()
    pending_brief = None    # GI-012: pakiet zbudowany lokalnie; do KV dopiero po kontrolach bazy, przed zatwierdzeniem meta
    brief_layout = os.environ.get('GI_BRIEF_LAYOUT') or 'date'
    if brief_layout not in ('date', 'generation'):
        print(json.dumps({'error': f'nieznany GI_BRIEF_LAYOUT={brief_layout}'})); return 2
    if brief_due and meta.get('last_brief_date') != today and os.environ.get('GI_BRIEF', '1') == '1':
        since = meta.get('last_brief_until') or os.environ.get('GI_BRIEF_SINCE', '')
        brief_timeout = min(BRIEF_TIMEOUT, left() - SAVE_RESERVE)
        if since and brief_timeout < BRIEF_MIN:
            summary['brief_deferred'] = 'za mało czasu w tym cyklu — następny cykl'
        elif since:
            outdir = DATA / 'brief'
            try:
                b = gi('brief', '--since', since, '--out', str(outdir), timeout=brief_timeout)
            except subprocess.TimeoutExpired:
                b = None
                summary['brief_error'] = 'timeout'
            if b is not None and b.returncode == 0:
                try:
                    info = json.loads(b.stdout)
                    brief_json, brief_md = Path(info['json']).read_bytes(), Path(info['markdown']).read_bytes()
                    until = json.loads(brief_json)['window']['until']    # następne okno zaczyna się dokładnie tu
                except (OSError, ValueError, KeyError, TypeError) as e:
                    summary['brief_error'] = type(e).__name__
                else:
                    pending_brief = {'json': brief_json, 'md': brief_md, 'since': since, 'until': until,
                                     'counts': info.get('counts')}
            elif b is not None:
                summary['brief_error'] = b.returncode
    compact = os.environ.get('GI_DB_COMPACT') == '1'
    kept = retention.run(DB, os.environ.get('GI_DB_RETENTION') or 'off', compact_enabled=compact, layout=want_layout,
                         now=retention.now_utc(), put=lambda key, data: put(key, data, report_failure=False), get=kv.get,
                         generation=gen + 1,
                         last_date=meta.get('last_retention_date'))
    if kept is not None:                 # przed integrity_check: zmiana retencji przechodzi tę samą kontrolę co cykl
        if kept.get('date'):
            meta['last_retention_date'] = kept['date']
        summary['retention'] = {k: v for k, v in kept.items() if k != 'date'}
        if str(kept.get('status', '')).startswith('HOLD_'):
            print(f"::warning::Retencja bazy GI (DEC-17 krok 2): {kept['status']} — nic nie usunięto")
    con = sqlite3.connect(DB)
    try:
        # GI-017: plik główny zawiera wszystkie zatwierdzone strony tylko po pełnym checkpoincie (busy=0, log=checkpointed)
        busy, log, done = con.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
        check = con.execute('PRAGMA integrity_check').fetchone()[0]
    finally:
        con.close()
    wal = Path(f'{DB}-wal')
    if busy or log != done or (wal.exists() and wal.stat().st_size):
        print(json.dumps({**summary, 'error': nothing_written(f'wal_checkpoint niepełny (busy={busy}, log={log}, '
                                                              f'checkpointed={done}) — obraz bazy niepełny'), **effects()}))
        return 5
    if check != 'ok':
        print(json.dumps({**summary, 'error': nothing_written('integrity_check: ' + str(check)[:80] + ' — nie zapisuję'),
                          **effects()})); return 5
    raw = DB.read_bytes()
    if r.returncode and hashlib.sha256(raw).hexdigest() == meta.get('sha256') and pending_brief is None:
        print(json.dumps({**summary, 'note': nothing_written('błąd cyklu bez zmian w bazie'), **effects()})); return 1

    def outdated(visible=False):
        """Czy nie wolno nadpisywać: obowiązuje inna generacja niż wczytana albo (visible) bieżąca, uznana na starcie za uszkodzoną,
        jest jednak cała. visible: najpierw czeka, aż magazyn pokaże zapis poprzedniego cyklu."""
        wait = dbstore.KV_VISIBLE_AFTER - (time.monotonic() - started) if visible and kv.mock is None else 0
        if wait > 0:
            time.sleep(wait)
        if current_generation(kv) != gen:
            why = 'ktoś zapisał bazę w trakcie cyklu — nie nadpisuję'
        elif visible and fallen and dbstore.whole(kv.get):
            why = 'bieżąca baza jest już widoczna w całości — nie nadpisuję'
        else:
            return False
        print(json.dumps({**summary, 'error': nothing_written(why), **effects()}))
        return True
    if outdated():          # szybka odmowa; rozstrzyga ponowny odczyt tuż przed pierwszym zapisem
        return 4
    if compact and want_layout != 'gzip-legacy':   # po sprawdzeniu „bez zmian” (porównuje bajty bazy, nie kopii po VACUUM)
        try:
            raw = retention.compact(DB)
            summary['compacted'] = True
        except (sqlite3.Error, ValueError, OSError) as e:
            summary['compact_error'] = type(e).__name__     # zapis bazy bez kompakcji, jak dotąd
    try:
        # GI-017/018: kontrola dokładnie tych bajtów, które pójdą do KV — integrity_check, pusty foreign_key_check,
        # wersja schematu gi_sources, komplet tabel/indeksów/wyzwalaczy i data_nature; sieroty nie są naprawiane ani usuwane
        dbstore.check_gi_db(raw, nature)
    except dbstore.Inconsistent as e:
        print(json.dumps({**summary, 'error': nothing_written(f'obraz bazy odrzucony przed zapisem ({e})'), **effects()}))
        return 5
    new_meta = {**meta, 'generation': gen + 1, 'sha256': hashlib.sha256(raw).hexdigest(), 'bytes': len(raw),
                'at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), 'run': os.environ.get('GITHUB_RUN_ID', 'local'), 'summary': summary}
    for k in ('restored_generation', 'restored_from', 'data_at', 'restored_replaced_summary'):   # zwykła generacja = dane bieżące, nie przywrócone
        new_meta.pop(k, None)
    if fell_back is not None:   # dziennik powrotów przechodzi do kolejnych met: następny powrót nie zasłania wcześniejszego
        earlier = meta.get('fell_back_log') if isinstance(meta.get('fell_back_log'), list) else []
        # utracone: dane zebrane po to_data_at (poprzednia) do damaged_at (zapis uszkodzonej)
        new_meta['fell_back_log'] = [{'damaged': gen, 'damaged_at': meta.get('at'), 'to': fell_back,
                                      'to_data_at': meta.get('data_at'), 'at': new_meta['at']}, *earlier][:10]
    layout, entry, pending = want_layout, None, None    # układ faktycznego zapisu; xz-gen: własny wpis i spis zapisów w toku

    def read_pending():     # tuż przed użyciem: drugi piszący mógł w trakcie cyklu dopisać swój wpis
        found = generations.Pending(kv, lambda key, data: put(key, data, report_failure=False), meta)
        if found.stored is None:
            print('::warning::Magazyn GI: spis zapisów w toku nieczytelny — sierot po wcześniejszych przerwaniach nie da się wskazać')
        return found
    if want_layout != 'gzip-legacy':
        try:
            store, parts = dbstore.stage_xz(raw, meta, preset=retention.COMPACT_PRESET if summary.get('compacted') else 6)
        except dbstore.TooLarge as e:
            return refuse(str(e))
        if outdated(visible=True):
            return 4
        if want_layout == 'xz-gen':
            try:
                pending = read_pending()
                store, entry = generations.write(kv, pending, meta, new_meta, [data for _key, data in parts])
            except generations.Unavailable as e:
                layout, summary['generations_hold'] = 'xz-ab', str(e)
                print(f'::warning::Magazyn GI: niezmienne generacje niedostępne ({e}) — ten cykl zapisuje w A/B jak dotąd')
            except generations.NotConfirmed as e:
                print(json.dumps({**summary, 'error': f'nowa generacja nie potwierdzona odczytem zwrotnym ({e}) — meta bez zmian',
                                  **effects()})); return 5
            except KVError as e:
                print(json.dumps({'error': f'zapis nowej generacji nieudany ({e})', **effects()}))
                raise
        if layout == 'xz-ab':
            for key, data in parts:          # części najpierw, do slotu, na który nie wskazuje bieżąca meta
                put(key, data)
        new_meta['store'] = store
        new_meta.pop('prev', None)      # w xz-ab proweniencję poprzedniej generacji niesie prev_store
        if meta.get('store'):
            new_meta['prev_store'] = {**meta['store'], 'generation': gen if fell_back is None else fell_back,
                                      'sha256': meta.get('sha256'), 'bytes': meta.get('bytes'),
                                      'data_at': meta.get('data_at') or meta.get('at'),
                                      'cursors': dbstore.generation_cursors(meta)}   # kursory tej generacji (GI-010)
        else:
            new_meta.pop('prev_store', None)
        largest, total = max(p['bytes'] for p in store['parts']), store['stored_bytes']
    else:
        gz = gzip.compress(raw, 6)
        prev_gz = gzip.compress(prev_raw, 6) if blob is None and prev_raw is not None else None  # powrót z xz-ab
        largest = max(len(gz), len(prev_gz or b''))
        if largest > dbstore.KV_VALUE_LIMIT:                    # sprawdzone przed pierwszym zapisem
            return refuse(f'{largest} B po gzip > {dbstore.KV_VALUE_LIMIT} B limitu wartości KV: gzip-legacy, także powrót z xz-ab, '
                          'niemożliwy, potrzebny układ xz-ab')
        if len(raw) > dbstore.RAW_READ_LIMIT:                   # jak stage_xz: większej bazy nikt nie odczyta
            return refuse(f'{len(raw)} B rozpakowanej bazy > {dbstore.RAW_READ_LIMIT} B limitu odczytu')
        if outdated(visible=True):
            return 4
        if blob is not None:
            put(KEY_PREV, blob)
        elif prev_gz is not None:       # powrót z xz-ab: poprzednia generacja jako gzip, czytelnicy legacy znów mają prev
            put(KEY_PREV, prev_gz)
        written_prev = blob if blob is not None else prev_gz
        if written_prev is not None and meta.get('sha256'):  # proweniencja prev w meta (jak prev_store w xz-ab)
            new_meta['prev'] = {'generation': gen, 'sha256': meta['sha256'], 'bytes': meta.get('bytes'),
                                'gzip_sha256': hashlib.sha256(written_prev).hexdigest(), 'gzip_bytes': len(written_prev),
                                'data_at': meta.get('data_at') or meta.get('at')}
        else:
            new_meta.pop('prev', None)
        put(KEY_DB, gz)
        new_meta.pop('store', None); new_meta.pop('prev_store', None)
        largest = total = len(gz)
    if pending_brief is not None:
        # GI-012/013: para pakietu po kontrolach bazy i po częściach bazy, przed meta; oba pliki potwierdzone odczytem
        # zwrotnym, a meta (jedyny punkt zatwierdzenia) wskazuje ją razem z generacją — inaczej kursor stoi w miejscu
        try:
            ref = publish_brief(put, kv.get, today, gen + 1, pending_brief, brief_layout)
        except BriefNotPublished as e:
            summary['brief_error'] = f'publikacja: {e}'
            print(f'::warning::Pakiet GI {today}: para JSON/MD nie potwierdzona ({e}) — meta go nie wskazuje; następny cykl')
        else:
            new_meta['last_brief_date'], new_meta['last_brief_until'] = today, pending_brief['until']
            new_meta['brief_refs'] = keep_brief_refs(meta.get('brief_refs'), today, ref)
            summary['brief'] = pending_brief['counts']
    new_meta['size_state'] = state = dbstore.size_alarm(largest, total, layout, raw_bytes=len(raw))
    share, limit = dbstore.size_used(largest, total, layout, raw_bytes=len(raw))
    try:
        if pending is not None or 'retired' in meta:    # także po wyłączeniu xz-gen, dopóki zostały jego generacje
            try:
                pending = pending or read_pending()
                summary['generations'] = generations.settle(kv, pending, meta, new_meta, want_layout == 'xz-gen')
            except KVError as e:
                print(json.dumps({'error': f'sprawdzenie magazynu tuż przed zapisem mety nieudane ({e})', **effects()}))
                raise
            if 'clean_error' in summary['generations']:
                print(f"::warning::Magazyn GI: zbędnych generacji nie udało się usunąć ({summary['generations']['clean_error']}) — "
                      'następny cykl')
        pointer = json.dumps(new_meta).encode()
        put(KEY_META, pointer, if_generation=gen)
    except Conflict:
        try:
            current = dbstore.parse_meta(kv.get(KEY_META) or b'{}')
        except dbstore.Inconsistent:
            current = None          # nieczytelna cudza meta: nie przywracamy niczego na ślepo
        # przywróć bazę tylko wtedy, gdy cudza meta nadal opisuje NASZĄ bazę startową (obca zmiana samej meta); jeśli inny
        # zapisujący zatwierdził własną bazę, gi/db.sqlite3.gz jest jego — nadpisanie zniszczyłoby spójny stan
        # (w xz-ab części w drugim slocie nie są przez nikogo wskazane)
        restored = want_layout == 'gzip-legacy' and blob is not None and current is not None and current.get('sha256') == meta.get('sha256')
        if restored:
            put(KEY_DB, blob)
        if entry is not None:
            summary['pending_listed'] = pending.remember(entry)
        # GI-014: brak promocji ≠ brak zapisów — lista kluczy zapisanych przed konfliktem (części, pakiet, archiwum)
        print(json.dumps({**summary, 'error': 'konflikt generacji przy zapisie meta — '
                                              + conflict_effect(kv.get, current, gen, new_meta, written, restored), **effects()})); return 4
    if entry is not None:
        shown = generations.visible(kv.get, pointer, new_meta)
        if shown is False:
            summary['pending_listed'] = pending.remember(entry)
            print(json.dumps({**summary, 'error': 'drugi zapisujący zastąpił metę tuż po tym cyklu — obowiązuje jego generacja, cała '
                                                  'i sprawdzona; dane tego cyklu zbierze następny', **effects()})); return 4
        summary['meta_visible'] = shown is True
    if pending_brief is not None and 'brief' in summary and brief_layout == 'generation':
        try:   # kopia zgodności pod kluczem daty — po zatwierdzeniu; odnośnik w meta wskazuje klucze generacji
            for key, data in zip(brief_keys(today, gen + 1), (pending_brief['json'], pending_brief['md'])):
                put(key, data)
        except (KVError, SystemExit) as e:
            summary['brief_compat_error'] = str(e)[:120]
    print(json.dumps({**summary, 'generation': gen + 1, 'db_bytes': len(raw), 'layout': layout, 'stored_bytes': total,
                      'largest_value': largest, 'kv_writes': len(written), 'size_state': state,
                      'size_used_pct': int(100 * share), 'size_limit': limit,
                      **({'fell_back_log': new_meta['fell_back_log']} if 'fell_back_log' in new_meta else {})}))
    if state != 'ok':
        print(f'::{"error" if state == "alarm" else "warning"}::Magazyn GI ({layout}): zajęte {int(100 * share)} % '
              f'{dbstore.LIMITS[limit]}; największa wartość {largest} B, razem {total} B, rozpakowana baza {len(raw)} B — '
              + ('próg alarmu (DEC-17); dane zapisane, wymagany następny krok' if state == 'alarm' else
                 'próg ostrzeżenia (gzip-legacy: 15 MiB na wartość; xz-ab: 75 % pułapu części albo limitu odczytu) (DEC-17)'))
    if r.returncode:            # porażka źródła zostaje porażką także przy alarmie: kod 6 mówi tylko o miejscu
        return 1
    return 6 if state == 'alarm' else 0


def cli():
    """Granica CLI (GI-026): typowany błąd magazynu kończy proces komunikatem i kodem 1, jak dawny SystemExit z runner.kv."""
    try:
        return main()
    except KVError as e:
        raise SystemExit(f'magazyn KV: {e}') from None


if __name__ == '__main__':
    sys.exit(cli())
