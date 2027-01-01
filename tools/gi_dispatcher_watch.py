#!/usr/bin/env python3
"""Alarm dyspozytora cykli GI — bez sekretów i bez kosztów (repozytorium publiczne).

Cykle źródeł uruchamia zewnętrzny dyspozytor (`workflow_dispatch` co 15 min). Harmonogram GitHuba
w gi.yml odpala się w praktyce tylko kilka razy na dobę, więc gdy dyspozytor stanie (np. wygaśnie jego
token), zbieranie zwalnia do kilku cykli dziennie, a dostawa redakcyjna przychodzi z wielogodzinnym
opóźnieniem. Do tej pory nic o tym nie informowało.

GitHub odpala tu każdą linię harmonogramu najwyżej raz na kilka godzin (opóźnienia 2–14 h), więc sama linia co 15 min
dawała 1–5 sprawdzeń na dobę i przerwy do 18 h (12–19 XII 2026). Dlatego gi.yml ma też osiem osobnych linii dobowych
co 3 h (test_claude_watch_schedule_20261219.py): każda z nich to dodatkowa, niezależna od dyspozytora okazja na cykl
i na to sprawdzenie.

To narzędzie uruchamia zadanie `dispatcher-watch` w gi.yml, wyłącznie z harmonogramu GitHuba, czyli
niezależnie od dyspozytora. Czyta przebiegi gi.yml tokenem GITHUB_TOKEN (`actions: read`) i utrzymuje
jedno zgłoszenie (`issues: write`) o stałym tytule:

- DISPATCHER_SILENT: ostatni przebieg `workflow_dispatch` jest starszy niż DISPATCH_STALE
  (od 12 XII 2026 największa przerwa między dyspozycjami wynosiła 30 min);
- NO_SUCCESSFUL_CYCLE: ostatni udany cykl jest starszy niż SUCCESS_STALE
  (od 12 XII 2026 najdłuższa przerwa między udanymi cyklami: 37 min, najwyżej jedna porażka z rzędu).

Drugie, osobne zgłoszenie dotyczy dostawy redakcyjnej (gi-drive-daily.yml):

- DELIVERY_MISSING: dla wydania D, którego dostawa powinna już być (po D 22:30 Europe/Warsaw, czyli po zapasowym
  przebiegu 22:12 i jego limicie 18 min), nie ma przebiegu dostawy na `main` utworzonego w oknie wydania
  (D 20:45, D+1 20:45], w którym job `drive` zakończył się sukcesem, a krok „Potwierdź gotowy pakiet…” się wykonał.
  Taki job albo wysłał i odczytał zwrotnie pakiet, albo potwierdził istniejący kompletny pakiet (CloudGiWindow.py:
  w danej chwili otwarte jest tylko jedno wydanie). Bez zmiennej GI_DRIVE_FIRST_CLOUD_EDITION dostawa jest wyłączona,
  więc sprawdzenie też.
- DELIVERY_RUN_FAILED (to samo zgłoszenie): najnowszy zakończony, niepominięty przebieg dostawy z ostatnich 24 h
  ma job `drive` zakończony porażką. Przebiegi zapasowe (np. 08:12) czytają Drive także po dostawie, więc np. wygasłe
  poświadczenie Drive daje alarm na wiele godzin przed wieczorną dostawą, a nie dopiero po niej. Alarm znika po
  pierwszym nowszym przebiegu z udanym jobem `drive`.

Trzecie zgłoszenie dotyczy magazynu bazy (DEC-17):

- STORAGE_SIZE: wiersz podsumowania najnowszego zakończonego cyklu (log joba `cycle`) ma `size_state` `warn`, `alarm`
  albo `refused`. Progi liczy sam cykl (runner/dbstore.size_alarm: xz-ab 75 % / 90 % pułapu części albo limitu odczytu
  rozpakowanej bazy), więc alarm ich nie powiela. Przy `warn` i `alarm` dane są zapisane, a przebieg jest udany (kod 6
  przepuszcza gi.yml), więc zgłoszenie jest jedynym powiadomieniem i daje czas na decyzję właściciela o kroku 2 DEC-17.
  `refused` = baza nie zmieściła się w magazynie: nic nowego nie jest zapisywane, a cykle (kod 7) nie pytają źródeł.

Czwarte zgłoszenie dotyczy jakości pakietu redakcyjnego:

- PACKAGE_QUALITY: krok „Samokontrola jakości pakietu” najnowszej dostawy, która zbudowała pakiet (30 h), wypisał
  znaleziska (tools/gi_package_quality.py: kontrole odbioru ręcznego, liczone niezależnie od generatora). Każdy kod to
  wada generatora powtarzająca się przy danych tego rodzaju, nie pojedynczego wydania, poza sources_without_production_profile
  (katalog praw nie dopuszcza części źródeł); PACKAGE_QUALITY_UNCHECKED — samokontrola się nie wykonała. Zgłoszenie zamyka następny pakiet bez znalezisk.

Osobne zgłoszenie dotyczy źródeł:

- SOURCE_SILENT: ten sam wiersz podsumowania wymienia w `silent` włączone źródło bez udanego odczytu dłużej niż jego własna
  granica świeżości (runner/cycle.silent_sources; od 6 h do 120 dni). Pojedyncza porażka wraca sama w następnych cyklach i nie daje
  zgłoszenia. 23–25 XII 2026 wykaz prac Rady Ministrów nie odpowiadał ponad dwie doby i nic o tym nie powiadomiło, bo
  cykle z innymi źródłami były udane. Kolejne źródło dopisane w trakcie dostaje komentarz (GitHub powiadamia); zgłoszenie
  zamyka się, gdy wszystkie źródła znów mają udany odczyt.

Na końcu, bez zgłoszenia i bez alarmu, powstaje telemetria cykli („continuity” w logu i tabela w podsumowaniu przebiegu).
Dawny wskaźnik zostaje: ile przebiegów z ostatnich 24 h, 7 i 30 dni skończyło się kodem 0, najdłuższa przerwa między nimi
i przyczyna każdego nieudanego z ostatnich 24 h. Obok, na tym samym zbiorze przebiegów, stoi podział z decyzji właściciela
z 25 XII 2026 (R52-GI-158): niezawodność silnika osobno, kompletność informacji osobno. Mianownikiem są tu wszystkie oczekiwane
cykle (co 15 min), także nieuruchomione, a zapis potwierdza dziennik w bazie (pole `telemetry` wiersza cyklu, runner/telemetry.py),
nie sam kod wyjścia. Każdy przebieg odpowiada tylko za swój wpis. Stan każdego terminu:

- SUCCESS: dane są w bazie, zapytane źródła odpowiedziały w całości i żadne inne nie czeka na ponowienie po awarii; RECOVERED: to samo,
  pierwszy raz po przerwie i na tym samym kodzie;
- DEGRADED: dane są w bazie, a zewnętrzne źródło nie odpowiedziało, ograniczyło ruch, oddało część danych albo po awarii czeka na ponowienie. Silnik zadziałał,
  informacja jest niepełna, więc liczy się do niezawodności silnika, a do pełnego sukcesu informacyjnego nie;
- FAILED: danych nie zapisano, zapis przepadł (kod 0 i odczytane źródła, a wpisu w bazie nie ma) albo porażka była po stronie GI
  (nieczytelny format, własna blokada, błąd wewnętrzny);
- EMPTY: cykl się odbył, ale nie zostawił w bazie żadnych danych (nic nie było do odczytu, nikt nie odpowiedział albo nie da się tego
  ustalić; ile przebiegów nie udało się sprawdzić, mówi wiersz o utraconych zapisach);
- MISSED: w tym terminie nie ruszył żaden cykl; terminy liczą się od założenia tego harmonogramu na GitHubie. Cykl skończony najwyżej EARLY przed terminem go obsługuje: dyspozytor
  celowo nie wysyła wtedy drugiego (w 30 dniach 83 takie terminy; liczba jest podana osobno);
- UNKNOWN: przebieg przerwany, niezakończony albo sprzeczny z dziennikiem. EMPTY, MISSED i UNKNOWN nigdy nie liczą się jako sukces.

Powiadomienie daje samo zgłoszenie (GitHub powiadamia obserwujących repozytorium). Otwarcie zgłoszenia
i jego zamknięcie po powrocie do normy to dwa powiadomienia; w trakcie trwania alarmu treść jest tylko
aktualizowana, bez kolejnych powiadomień. Zgłoszenia działają niezależnie, a błąd jednego sprawdzenia
nie zatrzymuje pozostałych.

Zgłoszenie jest publiczne, więc zawiera wyłącznie czasy, identyfikatory przebiegów, rozmiary i kody — bez adresów
usług, sekretów i danych osobowych.

Lista przebiegów z GitHuba bywa chwilowo pusta albo niepełna mimo kodu 200: 30 XII 2026 15:31Z oddał zero przebiegów cyklu
i dostawy (54 min wcześniej i w następnym sprawdzeniu były wszystkie), co otworzyło dwa fałszywe zgłoszenia (208 i 209). Dlatego lista
krótsza, niż zapowiada jej własne `total_count`, oraz lista pusta są pytane ponownie (LIST_WAITS), a dalej sprzeczna odpowiedź to błąd
odczytu (ostrzeżenie w logu), nie zero przebiegów. Prawdziwy brak dostawy nadal daje alarm: potwierdza go lista bez zakresu czasu.

Kod wyjścia jest zawsze 0 (także przy błędzie API): wynik przebiegu cyklu decyduje o dostawie
(`workflow_run`), więc alarm nie może jej zablokować. Błąd samego alarmu trafia do logu jako ostrzeżenie.

Lokalnie: `GI_DRIVE_FIRST_CLOUD_EDITION=RRRR-MM-DD python tools/gi_dispatcher_watch.py --dry-run` (bez tokenu czyta publiczne API, nic nie zapisuje).
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta, timezone
import json
import os
import re
import sys
import time as clock
from urllib.parse import quote
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo


DISPATCH_STALE = timedelta(minutes=60)
SUCCESS_STALE = timedelta(hours=2)
TITLE = 'Alarm: cykle GI nie są uruchamiane albo nie kończą się sukcesem'
WORKFLOW = 'gi.yml'
BOT = 'github-actions[bot]'

DELIVERY_TITLE = 'Alarm: brak dostawy redakcyjnej GI'
DELIVERY_WORKFLOW = 'gi-drive-daily.yml'
DELIVERY_JOB = 'drive'
DELIVERY_PROOF_STEP = 'Potwierdź gotowy pakiet'   # początek nazwy kroku (do 11 XII: „… lub odbierz bazę GI”)
WARSAW = ZoneInfo('Europe/Warsaw')
CUTOFF = time(20, 45)          # CloudGiWindow.CUTOFF
DELIVERY_DUE = time(22, 30)    # po przebiegu zapasowym 22:12 (timeout-minutes 18 joba drive)
MAX_JOB_LOOKUPS = 12           # limit zapytań: zadanie ma 2 min, niepominiętych przebiegów dostawy w oknie jest zwykle 5–8
MAX_RUN_PAGES = 5              # okno wydania (ok. 25 h) to zwykle 2 strony po 100 przebiegów
STORAGE_TITLE = 'Alarm: miejsce w magazynie bazy GI (DEC-17)'
STORAGE_STATES = ('warn', 'alarm', 'refused')     # coraz gorzej: runner/dbstore.size_alarm i odmowa zapisu (kod 7)
STORAGE_FORGET = {'raw': 85, 'parts': 85, 'value': 75}     # % zajętości, 5 pod progiem alarmu: niżej alarm jest zapomniany
STORAGE_LIMITS = {'raw': 'limitu odczytu rozpakowanej bazy', 'parts': 'pułapu części', 'value': 'limitu wartości KV'}
FELL_BACK_TITLE = 'Alarm: baza GI wróciła do poprzedniej kopii'     # osobno: miejsce w magazynie ma własny stan i powiadomienia
SOURCES_TITLE = 'Alarm: źródło GI od dawna bez udanego odczytu'
MAX_LOG_LOOKUPS = 3                     # cykl przerwany przed zapisem nie ma wiersza podsumowania — wtedy poprzedni
QUALITY_TITLE = 'Alarm: jakość pakietu redakcyjnego GI'
QUALITY_STEP = 'Samokontrola jakości pakietu'    # prefiks nazwy kroku w gi-drive-daily.yml
QUALITY_LOOKBACK = timedelta(hours=30)          # dostawa budująca pakiet jest raz na dobę; 30 h obejmuje poprzednią
# Przebiegi tylko potwierdzające gotowy pakiet nie mają kroku samokontroli. Rzeczywiście 18–19 XII: 14 niepominiętych
# przebiegów w 30 h (9 z harmonogramu, 5 z cykli w oknie wydania), a przebieg budujący pakiet był 7. od końca już o 02:00 UTC.
MAX_QUALITY_LOOKUPS = 40
FAILED_LOOKBACK = timedelta(hours=24)
FELL_BACK_ALARM = timedelta(hours=72)   # powrót cyklu do poprzedniej generacji (dbstore.fall_back): zgłoszenie przez 3 doby (przerwy harmonogramu)
CONTINUITY_HOURS = (24, 168, 720)
HOURS_NAMES = {24: '24 h', 168: '7 dni', 720: '30 dni'}
SLOT, SLOT_EPOCH = timedelta(minutes=15), datetime(2026, 1, 1, 0, 7, tzinfo=timezone.utc)      # dyspozytor: minuty 7, 22, 37 i 52
EARLY = timedelta(minutes=10)   # 29 XI – 25 XII 2026: dyspozytor pomijał termin, gdy poprzedni cykl skończył się mniej niż ok. 10 min wcześniej
SLOT_STATES = ('SUCCESS', 'RECOVERED', 'DEGRADED', 'FAILED', 'UNKNOWN', 'EMPTY', 'MISSED')      # z kilku przebiegów jednego terminu liczy się pierwszy stan z tej listy: pusty nie zasłania nieudanego
ENGINE_OK = ('SUCCESS', 'RECOVERED', 'DEGRADED')
INFORMED = ('SUCCESS', 'RECOVERED')
WAITING_SLOTS = 3               # tyle ostatnich terminów może czekać na potwierdzenie z następnego cyklu; dłużej to już brak potwierdzenia
MAX_UNCLEAR_LOOKUPS = 150       # przebiegi, których lista GitHuba nie rozstrzyga: 25 XI – 25 XII 2026 było ich ok. 100, odczyt trwał kilkanaście sekund
CYCLE_CHUNK = timedelta(days=7)
MAX_CYCLE_PAGES = 10            # GitHub oddaje najwyżej 1000 przebiegów na zapytanie; 7 dni to ok. 700
MAX_CAUSE_LOOKUPS = 12          # logi nieudanych cykli z 24 h: zwykle 0–9, w najgorszej dobie (19 XII 2026) 21
CONTINUITY_DEADLINE_S = 75        # od startu narzędzia: zadanie ma 2 min, a pomiar nie może doprowadzić do przerwania przebiegu
LIST_WAITS = (2, 6)             # s; ponowienia pustej albo niepełnej listy przebiegów: najwyżej 8 s na listę, zadanie ma 2 min
FAILED_JOB = ('failure', 'timed_out')   # 'cancelled' to ręczne przerwanie, nie awaria


def parse_time(value):
    stamp = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    if stamp.utcoffset() is None:
        raise ValueError('Czas bez strefy')
    return stamp.astimezone(timezone.utc)


def iso(stamp):
    return stamp.astimezone(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z') if stamp else None


def minutes(delta):
    return int(delta.total_seconds() // 60)


def evaluate(runs, now, dispatch_stale=DISPATCH_STALE, success_stale=SUCCESS_STALE):
    """Ocena stanu z listy przebiegów gi.yml (kształt API Actions). Zwraca słownik z listą alarmów."""
    dispatch = [parse_time(r['created_at']) for r in runs if r.get('event') == 'workflow_dispatch']
    success = [parse_time(r.get('updated_at') or r['created_at']) for r in runs
               if r.get('status') == 'completed' and r.get('conclusion') == 'success']
    last_dispatch = max(dispatch, default=None)
    last_success = max(success, default=None)
    alarms = []
    if last_dispatch is None:
        alarms.append({'code': 'DISPATCHER_SILENT',
                       'detail': f'brak przebiegu workflow_dispatch wśród ostatnich {len(runs)} przebiegów cyklu'})
    elif now - last_dispatch > dispatch_stale:
        alarms.append({'code': 'DISPATCHER_SILENT',
                       'detail': f'ostatnia dyspozycja {iso(last_dispatch)}, {minutes(now - last_dispatch)} min temu '
                                 f'(próg {minutes(dispatch_stale)} min)'})
    if last_success is None:
        alarms.append({'code': 'NO_SUCCESSFUL_CYCLE',
                       'detail': f'brak udanego cyklu wśród ostatnich {len(runs)} przebiegów'})
    elif now - last_success > success_stale:
        alarms.append({'code': 'NO_SUCCESSFUL_CYCLE',
                       'detail': f'ostatni udany cykl {iso(last_success)}, {minutes(now - last_success)} min temu '
                                 f'(próg {minutes(success_stale)} min)'})
    recent = [r for r in runs if r.get('status') == 'completed'][:8]
    return {
        'checked_at': iso(now),
        'runs_seen': len(runs),
        'last_dispatch': iso(last_dispatch),
        'last_success': iso(last_success),
        'recent': [{'id': r.get('id'), 'event': r.get('event'), 'conclusion': r.get('conclusion'),
                    'created_at': r.get('created_at')} for r in recent],
        'alarms': alarms,
    }


def due_edition(now):
    """Ostatnie wydanie, którego dostawa powinna już być: D, jeśli w Warszawie jest po D 22:30, inaczej D−1."""
    local = now.astimezone(WARSAW)
    day = local.date()
    if local < datetime.combine(day, DELIVERY_DUE, WARSAW):
        day -= timedelta(days=1)
    return day


def edition_window(day):
    """Okno, w którym CloudGiWindow uznaje wydanie D za otwarte: (D 20:45, D+1 20:45] Europe/Warsaw."""
    return (datetime.combine(day, CUTOFF, WARSAW).astimezone(timezone.utc),
            datetime.combine(day + timedelta(days=1), CUTOFF, WARSAW).astimezone(timezone.utc))


def delivered_by(jobs):
    """Job drive zakończony sukcesem z wykonanym krokiem potwierdzenia pakietu (nowa dostawa albo istniejący pakiet)."""
    for job in jobs:
        if job.get('name') == DELIVERY_JOB and job.get('conclusion') == 'success' and any(
                str(step.get('name') or '').startswith(DELIVERY_PROOF_STEP) and step.get('conclusion') == 'success'
                for step in job.get('steps') or []):
            return True
    return False


def evaluate_delivery(github, now, first_edition):
    """Stan dostawy wydania, które powinno już być dostarczone. first_edition None: dostawa wyłączona, bez sprawdzenia."""
    edition = due_edition(now)
    state = {'checked_at': iso(now), 'edition': edition.isoformat(), 'enabled': first_edition is not None,
             'checked': False, 'delivered_by_run': None, 'runs': [], 'alarms': []}
    if first_edition is None or edition < first_edition:
        return state
    start, end = edition_window(edition)
    candidates = []
    for item in github.delivery_runs(start, min(end, now)):
        created = parse_time(item['created_at'])
        if start < created <= min(end, now) and item.get('status') == 'completed' and item.get('conclusion') != 'skipped':
            candidates.append((created, item))
    candidates.sort(key=lambda pair: pair[0], reverse=True)
    state['checked'] = True
    state['runs'] = [{'id': item.get('id'), 'event': item.get('event'), 'conclusion': item.get('conclusion'),
                      'created_at': item.get('created_at')} for _, item in candidates[:8]]
    for _, item in candidates[:MAX_JOB_LOOKUPS]:
        if delivered_by(github.jobs(item['id'])):
            state['delivered_by_run'] = item['id']
            return state
    start_local = start.astimezone(WARSAW).strftime('%Y-%m-%d %H:%M')
    state['alarms'].append({'code': 'DELIVERY_MISSING',
                            'detail': f'wydanie {edition.isoformat()}: brak przebiegu dostawy z potwierdzonym pakietem '
                                      f'od {start_local} (Europe/Warsaw); sprawdzonych przebiegów: '
                                      f'{min(len(candidates), MAX_JOB_LOOKUPS)}'})
    return state


def quality_summary(log_text):
    """Ostatni wiersz {"package_quality": …} z logu joba drive (tools/gi_package_quality.py), albo None."""
    found = None
    for line in log_text.splitlines():
        start = line.find('{"package_quality"')
        if start < 0:
            continue
        try:
            item = json.loads(line[start:])
        except ValueError:
            continue
        if isinstance(item, dict) and isinstance(item.get('package_quality'), dict):
            found = item['package_quality']
    return found


def evaluate_quality(github, now):
    """Wynik samokontroli najnowszej dostawy, która zbudowała pakiet (krok samokontroli wykonany), z ostatnich 30 h."""
    state = {'checked_at': iso(now), 'checked': False, 'run': None, 'edition': None, 'generation': None,
             'finding_counts': {}, 'alarms': []}
    since = now - QUALITY_LOOKBACK
    candidates = []
    for item in github.delivery_runs(since, now):
        created = parse_time(item['created_at'])
        if since < created <= now and item.get('status') == 'completed' and item.get('conclusion') != 'skipped':
            candidates.append((created, item))
    looked = 0
    for _created, item in sorted(candidates, key=lambda pair: pair[0], reverse=True):
        if looked >= MAX_QUALITY_LOOKUPS:
            break
        looked += 1
        job = next((j for j in github.jobs(item['id']) if j.get('name') == DELIVERY_JOB), None)
        ran = job is not None and any(str(step.get('name') or '').startswith(QUALITY_STEP) and
                                      step.get('conclusion') not in (None, 'skipped') for step in job.get('steps') or [])
        if not ran:
            continue
        summary = quality_summary(github.job_log(job['id']))
        state.update(checked=True, run=item.get('id'))
        if summary is None or 'error' in summary:
            reason = 'brak wiersza wyniku' if summary is None else f'błąd {summary.get("error")}'
            state['alarms'].append({'code': 'PACKAGE_QUALITY_UNCHECKED',
                                    'detail': f'samokontrola w przebiegu dostawy {item.get("id")} się nie wykonała ({reason})'})
            return state
        counts = {str(k): int(v) for k, v in (summary.get('finding_counts') or {}).items()}
        state.update(edition=summary.get('edition_date'), generation=summary.get('gi_generation'), finding_counts=counts)
        if counts:
            listed = ', '.join(f'{code} × {count}' for code, count in sorted(counts.items()))
            state['alarms'].append({'code': 'PACKAGE_QUALITY',
                                    'detail': f'pakiet wydania {state["edition"]} (generacja {state["generation"]}, przebieg '
                                              f'{item.get("id")}): {listed}'})
        return state
    return state


def quality_issue_body(state):
    lines = [f'Stan z {state["checked_at"]} (sprawdzenie z harmonogramu GitHuba, zadanie `dispatcher-watch` w gi.yml).', '']
    for alarm in state['alarms']:
        lines.append(f'- **{alarm["code"]}**: {alarm["detail"]}')
    lines += ['', 'Kody i reguły: tools/gi_package_quality.py (te same kontrole co odbiór ręczny odbior_3bc v7.1, liczone '
                  'niezależnie od generatora). Szczegóły (identyfikatory spraw) tylko z oryginału pakietu w prywatnym folderze '
                  'redakcji — log jest publiczny i niesie same liczby.', '',
              'Co zrobić: `sources_without_production_profile` to niepełne wydanie, bo katalog praw nie dopuszcza części źródeł — '
              'sprawdź katalog. Każdy inny kod to wada generatora (gi-runner), powtarzalna przy danych tego rodzaju — przyczyna i poprawka '
              'w kodzie z testem, nie ręczna poprawka wydania. Zgłoszenie zamknie się samo po pakiecie bez znalezisk.']
    return '\n'.join(lines)


def drive_job_conclusion(jobs):
    return next((job.get('conclusion') for job in jobs if job.get('name') == DELIVERY_JOB), None)


def evaluate_delivery_failures(github, now, state):
    """DELIVERY_RUN_FAILED: najnowszy zakończony, niepominięty przebieg dostawy (24 h) z porażką joba drive.
    Dopisuje alarm do stanu dostawy (jedno zgłoszenie dla obu kodów). Tylko gdy dostawa jest włączona."""
    if not state.get('enabled'):
        return state
    since = now - FAILED_LOOKBACK
    latest = None
    for item in github.delivery_runs(since, now):
        created = parse_time(item['created_at'])
        if since < created <= now and item.get('status') == 'completed' and item.get('conclusion') != 'skipped':
            if latest is None or created > latest[0]:
                latest = (created, item)
    if latest is None:
        return state
    item = latest[1]
    conclusion = drive_job_conclusion(github.jobs(item['id']))
    state['latest_run'] = {'id': item.get('id'), 'event': item.get('event'), 'created_at': item.get('created_at'),
                           'drive': conclusion}
    if conclusion in FAILED_JOB:
        state['alarms'].append({'code': 'DELIVERY_RUN_FAILED',
                                'detail': f'najnowszy przebieg dostawy {item.get("id")} ({item.get("event")}, '
                                          f'{item.get("created_at")}): job {DELIVERY_JOB} → {conclusion}'})
    return state


def cycle_summary(log_text):
    """Ostatni wiersz podsumowania cyklu (runner/cycle.py) z polem size_state, albo None."""
    found = None
    for line in log_text.splitlines():
        start = line.find('{"exit"')
        if start < 0:
            continue
        try:
            item = json.loads(line[start:])
        except ValueError:
            continue
        if isinstance(item, dict) and 'size_state' in item:
            found = item
    return found


def last_cycle_line(log_text):
    """Ostatni wiersz wyniku cyklu (runner/cycle.py) w każdej postaci, także odmowa bez size_state, albo None."""
    found = None
    for line in log_text.splitlines():
        start = min((at for at in (line.find('{"exit"'), line.find('{"error"')) if at >= 0), default=-1)
        try:
            item = json.loads(line[start:]) if start >= 0 else None
        except ValueError:
            continue
        found = item if isinstance(item, dict) else found
    return found


def evaluate_storage(github, runs, now):
    """Stan magazynu z najnowszego zakończonego cyklu na main, który zapisał generację (ma wiersz podsumowania)."""
    state = {'checked_at': iso(now), 'checked': False, 'run': None, 'generation': None, 'layout': None,
             'stored_bytes': None, 'largest_value': None, 'db_bytes': None, 'size_state': None, 'silent': None, 'alarms': []}
    completed = sorted((r for r in runs if r.get('status') == 'completed' and r.get('conclusion') in ('success', 'failure')),
                       key=lambda r: parse_time(r['created_at']), reverse=True)
    for run in completed[:MAX_LOG_LOOKUPS]:
        job = next((j for j in github.jobs(run['id']) if j.get('name') == 'cycle'), None)
        if job is None:
            continue
        summary = cycle_summary(github.job_log(job['id']))
        # V51 R18: stan spoza ok/warn/alarm/refused (np. null) to brak odczytu, nie pomiar — jak cykl bez podsumowania
        if summary is None or summary.get('size_state') not in ('ok',) + STORAGE_STATES:
            continue
        state.update(checked=True, run=run.get('id'), generation=summary.get('generation'), layout=summary.get('layout'),
                     stored_bytes=summary.get('stored_bytes'), largest_value=summary.get('largest_value'),
                     db_bytes=summary.get('db_bytes'), size_state=summary.get('size_state'),
                     size_used_pct=summary.get('size_used_pct'), size_limit=summary.get('size_limit'),
                     # odmowa zapisu: ten wiersz opisuje bazę, której nie zapisano, więc nie mówi nic o obowiązującej
                     silent=summary['silent'] if isinstance(summary.get('silent'), dict) and summary['size_state'] != 'refused' else None,
                     silent_error=summary.get('silent_error'),
                     telemetry=summary.get('telemetry') if summary['size_state'] != 'refused' else None,
                     telemetry_error=summary.get('telemetry_error') if summary['size_state'] != 'refused' else 'odmowa zapisu: pomiar dotyczy bazy, której nie zapisano')
        if state['size_state'] == 'refused':
            note = summary.get('save_refused') or {}
            waiting = (f'nie pytają źródeł do {note["next_try"]}, chyba że zmieni się kod, limit albo przełącznik'
                       if note.get('next_try') else 'mogą pytać źródła na darmo, bo zapis notatki o odmowie nie jest potwierdzony')
            fallen = summary.get('fell_back')
            saved = 'magazyn jest pusty' if not state['generation'] else f'ostatnia zapisana generacja {state["generation"]} jest ' + (
                f'uszkodzona, cała jest poprzednia ({fallen.get("to")})' if isinstance(fallen, dict) else 'cała')
            state['alarms'].append({'code': 'STORAGE_SIZE',
                                    'detail': f'baza nie mieści się w magazynie i nie jest zapisywana od {note.get("since")} '
                                              f'({note.get("reason")}); {saved}. Nowych danych nie ma, a dostawy staną, gdy skończą '
                                              f'się dane zapisane wcześniej. Cykle (ostatni: {run.get("id")}) {waiting}'})
        elif state['size_state'] in STORAGE_STATES:
            used = (f'zajęte {summary["size_used_pct"]} % {STORAGE_LIMITS.get(summary.get("size_limit"), "limitu")}, '
                    if 'size_used_pct' in summary else '')
            state['alarms'].append({'code': 'STORAGE_SIZE',
                                    'detail': f'size_state {state["size_state"]} w cyklu {run.get("id")} '
                                              f'({used}generacja {state["generation"]}, {state["layout"]}, razem '
                                              f'{state["stored_bytes"]} B, największa wartość {state["largest_value"]} B, '
                                              f'rozpakowana baza {state["db_bytes"]} B)'})
        log = summary.get('fell_back_log')
        for item in log if isinstance(log, list) else []:
            try:
                when = parse_time(item['at'])
            except (KeyError, TypeError, ValueError):
                continue
            if timedelta(0) <= now - when <= FELL_BACK_ALARM:
                state['alarms'].append({'code': 'STORAGE_FELL_BACK',
                                        'detail': f'{item["at"]}: generacja {item.get("damaged")} (zapisana {item.get("damaged_at")}) była '
                                                  f'uszkodzona, cykl pracuje dalej na poprzedniej ({item.get("to")}, dane z '
                                                  f'{item.get("to_data_at")}). Dane zebrane między tymi chwilami przepadły; źródła oddają '
                                                  'brakujące ponownie tylko w swoim zakresie wstecz — sprawdzić luki źródeł'})
        return state
    return state


def evaluate_sources(storage, now):
    """Źródła bez udanego odczytu ponad granicę, z wiersza cyklu odczytanego już dla magazynu (bez nowych zapytań).
    Wiersz bez pola `silent` (starszy kod, odmowa zapisu, błąd diagnozy) to brak odczytu: zgłoszenie zostaje, jakie jest."""
    silent = storage.get('silent')
    state = {'checked_at': iso(now), 'checked': silent is not None, 'run': storage.get('run'), 'sources': sorted(silent or {}), 'alarms': []}
    for name, item in sorted((silent or {}).items()):
        last = item.get('last_success_at')
        try:
            hours = minutes(now - parse_time(last)) // 60
            since = f'ostatni udany odczyt {last} ({"data z przyszłości" if hours < 0 else f"{hours} h temu"})'
        except (TypeError, ValueError):                     # zły zapis czasu jednego źródła nie zabiera zgłoszenia pozostałym
            since = 'ani jednego udanego odczytu' if last is None else 'czas ostatniego odczytu nieczytelny'
        state['alarms'].append({'code': 'SOURCE_SILENT',
                                'detail': f'{name}: {since}, granica tego źródła {item.get("limit_h")} h, nieudanych prób z rzędu '
                                          f'{item.get("failures")}, ostatni kod {item.get("code") or "brak"}'})
    return state


def sources_issue_body(state):
    lines = [f'Stan z {state["checked_at"]} (sprawdzenie z harmonogramu GitHuba, zadanie `dispatcher-watch` w gi.yml), cykl {state["run"]}.', '']
    lines += [f'- **{alarm["code"]}**: {alarm["detail"]}' for alarm in state['alarms']]
    lines += ['', 'GI ponawia te źródła samo i działa bez nich; dane zebrane wcześniej zostają, a pakiet dnia nazywa lukę. Kody TIMEOUT, '
                  'UPSTREAM_UNAVAILABLE, NETWORK_UNAVAILABLE, DNS_FAILURE, DNS_TIMEOUT i RATE_LIMITED: strona źródła nie odpowiada albo ogranicza zapytania; '
                  'można sprawdzić ją w przeglądarce i czekać. Kody HTTP_STATUS_BLOCKED, MALFORMED_RESPONSE i inne: zmienił się adres, format '
                  'albo dostęp, więc potrzebna jest poprawka czytnika (gi_sources/adapters). Kod „brak”: GI nie zdążyło jeszcze zapytać, '
                  'na przykład po dłuższej przerwie cykli. Szczegóły prób: `failed_detail` w wierszu wyniku cyklu. Zgłoszenie zamknie się samo po udanym odczycie wszystkich źródeł.', '',
              f'<!-- źródła: {" ".join(state["sources"])} -->']      # czyta act(): nowe źródło w otwartym zgłoszeniu dostaje komentarz
    return '\n'.join(lines)


def cycle_window(runs, now, hours):
    """Cykle utworzone w ostatnich `hours` godzinach: zakończone, udane i najdłuższa przerwa między udanymi (także na brzegach okna)."""
    since = now - timedelta(hours=hours)
    done = [r for r in runs if r.get('status') == 'completed' and since <= parse_time(r['created_at']) <= now]
    ends = sorted(min(now, parse_time(r.get('updated_at') or r['created_at'])) for r in done if r.get('conclusion') == 'success')
    marks = [since, *ends, now]
    return {'hours': hours, 'cycles': len(done), 'ok': len(ends),
            'longest_gap_min': minutes(max(b - a for a, b in zip(marks, marks[1:])))}


def failure_cause(github, run):
    """Przyczyna nieudanego cyklu z jego wiersza wyniku. sources None: wiersza nie ma, więc przyczyna i zapis są nieznane."""
    found = {'run': run.get('id'), 'created_at': run.get('created_at'), 'conclusion': run.get('conclusion'),
             'sources': None, 'reason': None, 'saved': None}
    try:
        job = next((j for j in github.jobs(run['id']) if j.get('name') == 'cycle'), None)
        summary = last_cycle_line(github.job_log(job['id'])) if job else None
    except Exception as error:  # noqa: BLE001 — nieczytelny log jednego cyklu nie zabiera pomiaru; brak odczytu jest nazwany
        found['error'] = type(error).__name__
        return found
    if summary is not None:
        failed = summary.get('failed')
        found['sources'] = failed if isinstance(failed, dict) else {}
        refused = summary.get('save_refused')
        why = (refused.get('reason') if isinstance(refused, dict) else refused) or summary.get('error') or summary.get('note')
        found['reason'] = str(why)[:200] if why else None
        # przy odmowie „generation” to generacja sprzed cyklu, a „exit” to kod samego zbierania (0), nie cyklu
        found['saved'] = isinstance(summary.get('generation'), int) and found['reason'] is None
        if 'zapis się udał' in (found['reason'] or ''):                     # cycle.conflict_effect: zginęło tylko potwierdzenie
            found['saved'] = True
        elif any(said in (found['reason'] or '') for said in ('mety nie da się teraz odczytać', 'metę sprzed konfliktu', 'zapis gi/meta.json nieudany')):
            found['saved'] = None
        found['collect_exit'], found['collect_limit_s'] = summary.get('exit'), summary.get('timeout_seconds')
    return found


def journal_cycles(telemetry):
    """(od kiedy, do kiedy, [(minuta, znak)]) zapisanych cykli z pola `telemetry`. Zły zapis to ValueError, nie zero."""
    if telemetry['since'] is None:
        raise ValueError('dziennik przebiegów jest pusty')
    since, until, packed, found, at = parse_time(telemetry['since']), parse_time(telemetry['until']), telemetry['cycles'], [], 0
    if not re.fullmatch(r'(\d+[SWPEXI])*', packed):
        raise ValueError('nieczytelna lista cykli')
    for gap, mark in re.findall(r'(\d+)(.)', packed):
        at += int(gap)
        found.append((since + timedelta(minutes=at), mark))
    if since >= until or found and found[-1][0] > until:
        raise ValueError('lista cykli nie zgadza się z jej okresem')
    return since, until, found


def slot_start(when):
    """Początek terminu, do którego należy chwila: :07, :22, :37 albo :52 (runner/telemetry.py nie zna terminów, tylko cykle)."""
    return when - (when - SLOT_EPOCH) % SLOT


def run_state(conclusion, mark):
    """Stan jednego przebiegu: wynik z GitHuba (cykl się odbył) zestawiony z jego własnym wpisem w bazie (dane są zapisane)."""
    if mark is None or conclusion not in ('success',) + FAILED_JOB:
        return 'UNKNOWN'
    if mark == '!':                                         # odczytał źródła, a jego wpisu nie ma: zapis przepadł
        return 'FAILED'
    if mark == '.':                                         # brak śladu w bazie
        return 'EMPTY' if conclusion == 'success' else 'FAILED'
    if mark in 'SW' and conclusion != 'success':            # kod błędu, choć wszystkie zapytane odpowiedziały: nie rozstrzygamy na korzyść
        return 'UNKNOWN'
    return {'S': 'SUCCESS', 'W': 'DEGRADED', 'P': 'DEGRADED', 'E': 'DEGRADED', 'X': 'EMPTY', 'I': 'FAILED'}[mark]


def confirmed_runs(runs, telemetry, read=None):
    """Przebiegi od najstarszego, każdy ze swoim wpisem z bazy: znak, '.' (nic nie zapisał), '!' (odczytał źródła, a zapis przepadł)
    albo None (dziennik jeszcze go nie obejmuje). Jeden wpis należy do jednego przebiegu.
    Cykle nie idą równolegle (concurrency w gi.yml), więc przebieg pracuje od swojego startu albo od końca poprzedniego. Przebieg, który
    czekał w kolejce, trwa jednak na liście dłużej niż jego praca, a dwa krótkie mieszczą się w jednej minucie: takie są `unclear`
    i rozstrzyga je `read` (read_runs), czyli czas samego zadania i liczba odczytanych źródeł."""
    since, until, found = journal_cycles(telemetry)
    items, free, read = [], None, read or {}
    for run in sorted(runs, key=lambda r: r.get('run_started_at') or r['created_at']):
        created, done = parse_time(run.get('run_started_at') or run['created_at']), run.get('status') == 'completed'
        ended = parse_time(run.get('updated_at') or run['created_at']) if done else None
        works = max(created, free) if free else created
        free = max(free or works, ended or works)
        asked, started, left = read.get(run.get('id'), (None, works, ended))
        started = started.replace(second=0, microsecond=0)
        items.append({'id': run.get('id'), 'created': created, 'works': started, 'left': left, 'ended': ended, 'sha': run.get('head_sha'), 'asked': asked,
                      'conclusion': run.get('conclusion') if done else None, 'mark': '.' if ended and since <= started and ended < until else None,
                      'unclear': False})
    for item, following in zip(items, items[1:]):           # niezakończony, choć następny już ruszył: stoi w kolejce i nic nie zapisuje (jeden tak wisi od 7 XII 2026)
        item['left'] = item['left'] or following['created']
    for minute, mark in reversed(found):
        listed = [i for i in items if i['created'].replace(second=0, microsecond=0) <= minute <= (i['left'] or minute)]
        fits = [i for i in reversed(listed) if i['works'] <= minute <= (i['left'] or minute) and i['asked'] != 0]
        for item in listed:
            item['unclear'] = item['unclear'] or len(listed) > 1
        own = next((i for i in fits if i['mark'] in (None, '.')), fits[0] if fits else None)
        if own:                                             # wpis bez przebiegu na liście niczego nie poprawia
            own['mark'] = mark if own['mark'] in (None, '.') else min(own['mark'], mark, key='IXEPWS'.index)
    for item in items:
        if item['mark'] == '.' and item['conclusion'] == 'success':
            item['unclear'] = True
            item['mark'] = '!' if item['asked'] else '.'
        item['idle'] = item['mark'] == '.' and item['asked'] == 0
        item['unread'] = item['unclear'] and (item['id'] not in read or item['asked'] is None and (item['conclusion'] == 'success' or item['mark'] not in (None, '.')))
        item['state'] = run_state(item['conclusion'], item['mark'])
    return items


def read_runs(github, items):
    """{przebieg: (ile źródeł odczytał albo None, początek i koniec zadania)} dla przebiegów `unclear`, od najnowszych. Czego nie udało się odczytać, tego tu nie ma."""
    def asked(item):
        try:
            job = next(j for j in github.jobs(item['id']) if j.get('name') == 'cycle')
            started, left = parse_time(job['started_at']), parse_time(job['completed_at'])
        except Exception:  # noqa: BLE001 — przebieg zostaje niewyjaśniony i policzony jako taki, a pomiar idzie dalej
            return item['id'], None
        try:
            summary = last_cycle_line(github.job_log(job['id']))
            count, put_off = summary['sources'], summary.get('deferred') or []       # odłożonych na następny cykl nie zapytano
            count = count - len(put_off) if type(count) is int and count >= len(put_off) else None
        except Exception:  # noqa: BLE001 — jak wyżej: czas zadania jest znany, liczba źródeł nie
            count = None
        return item['id'], (count, started, left)
    with ThreadPoolExecutor(max_workers=8) as pool:
        return {run: found for run, found in pool.map(asked, [i for i in reversed(items) if i['unclear']][:MAX_UNCLEAR_LOOKUPS]) if found}


def evaluate_engine(runs, telemetry, now, reporter=None, began=None, read=None):
    """Stan każdego oczekiwanego terminu do teraz, także tego, w którym nic nie ruszyło, i wskaźniki dla okien CONTINUITY_HOURS.
    `reporter`: przebieg, z którego jest `telemetry`; jego wiersz wyniku mówi, że zapisał bazę, także gdy zgłosił awarię źródła.
    `began`: od kiedy harmonogram istnieje; wcześniej żaden cykl nie był oczekiwany. `read`: odczyt niejasnych przebiegów (read_runs)."""
    items, by_slot = confirmed_runs(runs, telemetry), {}
    if read:
        items = confirmed_runs(runs, telemetry, read(items))
    for item in items:
        by_slot.setdefault(slot_start(item['created']), []).append(item)
    since, until = parse_time(telemetry['since']), parse_time(telemetry['until'])
    first = max(since, min([began or since] + [slot_start(item['created']) for item in items]))      # przebieg sprzed `began`: harmonogram założono ponownie
    start = slot_start(first) + (SLOT if slot_start(first) < first else timedelta(0))
    slots, outages, broken, sha = [], [], None, None
    while start < slot_start(now):
        own, early = by_slot.get(start, []), False
        if not own:                                         # cykl jeszcze trwał albo skończył się tuż przed terminem
            own = [item for back in (3, 2, 1) for item in by_slot.get(start - SLOT * back, [])
                   if item['ended'] is None or item['ended'] >= start - EARLY][-1:]
            early = bool(own)
        best = min(own, key=lambda item: SLOT_STATES.index(item['state']), default=None)
        slots.append({'at': start, 'state': best['state'] if best else 'MISSED', 'best': best, 'early': early,
                      'idle': bool(best) and best['idle'],
                      'own_fault': bool(best) and best['state'] == 'FAILED' and best['mark'] == 'I',
                      'on_time': bool(best) and best['ended'] is not None and best['ended'] <= start + SLOT})
        start += SLOT
    # cykl, z którego jest ten pomiar, i następne potwierdzi dopiero kolejny zapis: czekają na niego, zamiast liczyć się jako niewyjaśnione
    for _ in range(WAITING_SLOTS):
        best = slots[-1]['best'] if slots else None
        if not best or best['mark'] is not None or best['conclusion'] not in ('success', None) and best['id'] != reporter:
            break
        slots.pop()
    if not slots:
        raise ValueError('dziennik nie obejmuje jeszcze żadnego całego terminu')
    for slot in slots:
        best = slot['best']
        if slot['state'] in ('FAILED', 'MISSED', 'UNKNOWN'):
            broken = broken or {'at': slot['at'], 'sha': sha or (best or {}).get('sha')}
        elif slot['state'] in ENGINE_OK:                    # EMPTY niczego nie potwierdza: ani nie zaczyna przerwy, ani jej nie kończy
            if broken:
                same = broken['sha'] == best['sha'] if broken['sha'] else None
                outages.append({'at': broken['at'], 'to': slot['at'], 'open': False, 'same_code': same})
                slot['state'] = 'RECOVERED' if same and slot['state'] == 'SUCCESS' else slot['state']
            broken, sha = None, best['sha']
    end, windows = slots[-1]['at'] + SLOT, []
    if broken:
        outages.append({'at': broken['at'], 'to': end, 'open': True, 'same_code': None})
    for hours in CONTINUITY_HOURS:
        begin = max(slots[0]['at'], end - timedelta(hours=hours))
        inside, ran = [s for s in slots if s['at'] >= begin], [i for i in items if begin <= i['created'] < min(end, until) and i['mark'] and i['ended']]
        zero, down = [i for i in ran if i['conclusion'] == 'success'], [o for o in outages if o['to'] > begin]      # także zaczęte przed oknem
        windows.append({'hours': hours, 'since': iso(begin), 'expected': len(inside),
                        'states': {name: sum(s['state'] == name for s in inside) for name in SLOT_STATES},
                        'engine_ok': sum(s['state'] in ENGINE_OK for s in inside), 'informed': sum(s['state'] in INFORMED for s in inside),
                        'on_time': sum(s['on_time'] for s in inside), 'early': sum(s['early'] for s in inside),
                        'own_fault': sum(s['own_fault'] for s in inside),
                        'exit_zero': len(zero), 'runs': len(ran), 'exit_zero_in_db': sum(i['mark'] not in '.!' for i in zero),
                        'idle_runs': sum(i['idle'] for i in zero), 'lost': sum(i['mark'] == '!' for i in zero), 'unread': sum(i['unread'] for i in ran), 'idle': sum(s['idle'] for s in inside),
                        'outages': len(down), 'back_same_code': sum(o['same_code'] is True for o in down),
                        'back_new_code': sum(o['same_code'] is False for o in down), 'outage_open': sum(o['open'] for o in down),
                        'longest_outage_min': max((minutes(o['to'] - o['at']) for o in down), default=None)})
    return {'until': iso(end), 'journal': iso(until), 'before': (slots[0]['at'] - since) // SLOT, 'windows': windows}


def evaluate_continuity(github, now, telemetry=None, telemetry_error=None, reporter=None):
    """Telemetria cykli z przebiegów GitHuba i dziennika w bazie; niczego nie zgłasza."""
    # doba zapasu: początek najdłuższego okna potrzebuje też przebiegu sprzed niego, a dziennik sięga 30 dni przed ostatnim cyklem
    runs = github.cycle_runs(now - timedelta(hours=max(CONTINUITY_HOURS) + 24), now)
    day = now - timedelta(hours=24)
    failed = sorted((r for r in runs if r.get('status') == 'completed' and r.get('conclusion') != 'success'
                     and day <= parse_time(r['created_at']) <= now), key=lambda r: r['created_at'], reverse=True)
    state = {'checked_at': iso(now), 'windows': [cycle_window(runs, now, hours) for hours in CONTINUITY_HOURS], 'engine': None, 'sources': None,
             'failed_24h': [failure_cause(github, run) for run in failed[:MAX_CAUSE_LOOKUPS]],
             'failed_24h_not_read': max(0, len(failed) - MAX_CAUSE_LOOKUPS)}
    try:                                                    # bez dziennika zostaje dawny wskaźnik, a brak nowego jest nazwany
        if not isinstance(telemetry, dict):
            raise ValueError(telemetry_error or 'brak pola telemetry w wierszu cyklu')
        state['engine'] = evaluate_engine(runs, telemetry, now, reporter, github.scheduled_since(), lambda items: read_runs(github, items))
        state['sources'] = {key: telemetry[key] for key in ('sources', 'fresh', 'recovery')}
        engine_text(state['engine'], state['sources'])       # zły kształt pola wychodzi tutaj, a nie przy wydruku całości
    except Exception as error:  # noqa: BLE001 — nowa część nie może zabrać dawnego pomiaru
        state['engine'], state['engine_error'] = None, f'{type(error).__name__}: {error}'[:160]
    return state


def percent(part, whole):
    """Ułamek z procentem zaokrąglonym w dół: 98,99 % nie może wyglądać na spełnione 99 %."""
    return f'{part} z {whole}' + (f' ({1000 * part // whole / 10:.1f} %)'.replace('.', ',') if whole else '')


def engine_text(engine, sources):
    windows = engine['windows']
    def row(name, value):
        return f'| {name} | ' + ' | '.join(str(value(w)) for w in windows) + ' |'
    def count(name):
        return lambda w: w['states'][name]
    lines = [f'\nTelemetria cykli (do {engine["until"]}, dziennik do {engine["journal"]}, oczekiwany cykl co 15 min):\n',
             row('Wskaźnik', lambda w: f'{HOURS_NAMES[w["hours"]]}, od {w["since"][:16].replace("T", " ")}'), '|---|' + '---|' * len(windows),
             row('Niezawodność silnika: dane zapisane, awarie źródeł nazwane', lambda w: percent(w['engine_ok'], w['expected'])),
             row('Pełny sukces informacyjny: zapytane źródła odpowiedziały w całości, żadne nie czeka po awarii', lambda w: percent(w['informed'], w['expected'])),
             row('Terminowość, bez względu na wynik: cykl skończony przed następnym terminem', lambda w: percent(w['on_time'], w['expected'])),
             row('Integralność: cykle z kodem 0 mają swój wpis w bazie (bez tych, które na pewno nie miały nic do odczytu)', lambda w: percent(w['exit_zero_in_db'], w['exit_zero'] - w['idle_runs'])),
             row('Zapisy, które przepadły', lambda w: f'{w["lost"]}' + (f', a {w["unread"]} przebiegów nie dało się sprawdzić' if w['unread'] else '')),
             row('Dawny wskaźnik, te same przebiegi: kod 0', lambda w: percent(w['exit_zero'], w['runs'])),
             row('SUCCESS, pełne', count('SUCCESS')), row('RECOVERED, pierwsze pełne po przerwie', count('RECOVERED')),
             row('DEGRADED, częściowe', count('DEGRADED')),
             row('FAILED, nieudane (w tym po stronie czytnika GI)', lambda w: f'{w["states"]["FAILED"]} ({w["own_fault"]})'),
             row('EMPTY, bez danych (w tym: nic nie było do odczytu)', lambda w: f'{w["states"]["EMPTY"]} ({w["idle"]})'), row('MISSED, nieuruchomione', count('MISSED')),
             row('UNKNOWN, niezweryfikowane', count('UNKNOWN')),
             row('Terminy obsłużone cyklem tuż przed nimi', lambda w: w['early']),
             row('Przerwy silnika: razem / wróciło na tym samym kodzie / po zmianie kodu / trwa',
                 lambda w: f'{w["outages"]} / {w["back_same_code"]} / {w["back_new_code"]} / {w["outage_open"]}'),
             row('Najdłuższa przerwa silnika (także trwająca), min', lambda w: '—' if w['longest_outage_min'] is None else w['longest_outage_min']),
             '', 'Nowe wiersze to inny sposób liczenia, nie poprawa działania: zmianę w czasie pokazuje tylko porównanie tego samego wiersza.', '']
    if engine['before'] > 0:
        lines.insert(-1, f'W dzienniku jest też {engine["before"]} terminów sprzed założenia harmonogramu w chmurze. Nikt nie oczekiwał wtedy cyklu, więc nie ma ich w liczniku ani '
                         'w mianowniku. Pomiar z 25 XII 2026 (#180) liczył je jako MISSED i mógł przypisać zapis sąsiedniemu przebiegowi, dlatego jego wyników nie można porównywać z tymi w żadnym oknie.')
    if sources:
        fresh, total = sources['fresh']
        lines.append(f'Kompletność informacji: świeże dane ma teraz {percent(fresh, total)} włączonych źródeł.')
        for key, name in (('external', 'Awarie źródeł'), ('own', 'Porażki po stronie czytnika GI')):
            item = sources['recovery'][key]
            lines.append(f'{name} w 30 dniach: {item["series"]}, zakończone udanym odczytem {item["back"]}, trwa {item["open"]}'
                         + (f'; mediana {item["median_min"]} min, najdłuższa {item["longest_min"]} min.' if item['back'] else '.'))
        weak = {name: s for name, s in sources['sources'].items() if s['partial'] or s['external'] or s['own'] or not s['tries'] or (s['covered'] or 0) < 99}
        lines += ['', '| Źródło, 30 dni | Pełny odczyt | Częściowy | Awaria źródła | Po stronie GI | Czas ze świeżymi danymi |', '|---|---|---|---|---|---|']
        lines += [f'| {name} | {percent(s["ok"], s["tries"])} | {s["partial"]} | {s["external"]} | {s["own"]} | '
                  + ('brak' if s['covered'] is None else f'{s["covered"]:.1f} %'.replace('.', ',')) + ' |'
                  for name, s in sorted(weak.items(), key=lambda pair: (pair[1]['ok'] + pair[1]['partial']) / max(1, pair[1]['tries']))]
        lines.append(f'\nBez porażek i braków: {len(sources["sources"]) - len(weak)} źródeł.')
    return '\n'.join(lines) + '\n'


def continuity_text(state):
    def share(ok, cycles):
        return f'{ok} z {cycles} z kodem 0' + (f' ({100 * ok / cycles:.1f} %)'.replace('.', ',') if cycles else '')
    lines = [engine_text(state['engine'], state['sources']) if state['engine'] else
             f'\nTelemetria silnika i źródeł niedostępna ({state["engine_error"]}); zostaje dawny wskaźnik.\n',
             f'Ciągłość cykli ({state["checked_at"]}):\n']
    lines += [f'- {HOURS_NAMES[w["hours"]]}: {share(w["ok"], w["cycles"])}, najdłuższa przerwa między udanymi '
              f'{w["longest_gap_min"]} min' for w in state['windows']]
    day = next((w for w in state['windows'] if w['hours'] == 24), None)
    if day and day['cycles']:                       # kod 0 = dane zapisane; przy nieudanym mówi o tym jego wiersz wyniku
        unread = state['failed_24h_not_read'] + sum(item['saved'] is None for item in state['failed_24h'])
        lines.append(f'- dane z ostatnich 24 h zapisało {day["ok"] + sum(item["saved"] is True for item in state["failed_24h"])} z {day["cycles"]} cykli'
                     + (f'; o {unread} nie wiadomo' if unread else ''))
    for item in state['failed_24h']:
        if item['sources'] is None:
            cause = 'przyczyna i zapis bazy nieznane, bez wiersza wyniku' + (f' ({item["error"]})' if item.get('error') else '')
        else:
            named = [f'{name} {code}' for name, code in sorted(item['sources'].items())] + [item['reason']] * bool(item['reason'])
            limit = f' po limicie {item["collect_limit_s"]} s' if item['collect_limit_s'] is not None else ''
            cause = ', '.join(named) or f'zbieranie zakończone kodem {item["collect_exit"]}{limit}, bez nazwy źródła'
            cause += {True: '; baza zapisana', False: '; baza NIEZAPISANA'}.get(item['saved'], '; nie wiadomo, czy baza zapisana')
        lines.append(f'- nieudany {item["created_at"]} (przebieg {item["run"]}, {item["conclusion"]}): {cause}')
    if state['failed_24h_not_read']:
        lines.append(f'- nieudane bez odczytanej przyczyny: {state["failed_24h_not_read"]}')
    return '\n'.join(lines) + '\n'


def storage_issue_body(state):
    lines = [f'Stan z {state["checked_at"]} (sprawdzenie z harmonogramu GitHuba, zadanie `dispatcher-watch` w gi.yml).', '']
    for alarm in state['alarms']:
        lines.append(f'- **{alarm["code"]}**: {alarm["detail"]}')
    lines += ['', 'Progi liczy cykl (runner/dbstore.size_alarm): xz-ab — warn od 75 %, alarm od 90 % pułapu części albo limitu '
                  'odczytu rozpakowanej bazy; do pełnego limitu dane są zapisywane jak zwykle, ponad nim nic nowego (refused).', '',
              'Decyzja właściciela (DEC-17 krok 2, opis w gi-runner #33): najpierw zmienna repozytorium GI_DB_COMPACT=1 (ok. 10 % '
              'miejsca, czyli kilka tygodni) i obserwacja stored_bytes i db_bytes, potem GI_DB_RETENTION=plan. Wartość apply zwolni '
              'miejsce dopiero, gdy bramka magazynu przyjmie nazwy gi/archive/. Zgłoszenie zamknie się samo, gdy size_state '
              'wróci do ok.', '', f'<!-- zgłoszono: {state.get("told", state["size_state"])} -->']     # czyta told()
    return '\n'.join(lines)


def fell_back_issue_body(state):
    lines = [f'Stan z {state["checked_at"]} (sprawdzenie z harmonogramu GitHuba, zadanie `dispatcher-watch` w gi.yml).', '']
    for alarm in state['alarms']:
        lines.append(f'- **{alarm["code"]}**: {alarm["detail"]}')
    lines += ['', 'Cykl sam wrócił do poprzedniej całej kopii i pracuje dalej. Sprawdzić sekcję luk źródeł w najbliższym pakiecie i '
                  'uzupełnić researchem to, czego źródła nie oddały ponownie. Kolejny powrót dostaje tu komentarz. Zgłoszenie zamknie '
                  f'się samo {FELL_BACK_ALARM // timedelta(hours=1)} godziny po ostatnim powrocie.']
    return '\n'.join(lines)


def told(issue, state):
    """(czy powiadomić o pogorszeniu, stan do zapamiętania w zgłoszeniu). GitHub powiadamia o nowym komentarzu, a o zmianie treści
    nie: bez komentarza między ostrzeżeniem (75 %) a odmową zapisu właściciel nie dostałby żadnej wiadomości. Wahanie wokół
    progu 90 % nie powiadamia drugi raz, a każda nowa odmowa i alarm po wyraźnym spadku tak. Zgłoszenie bez znacznika: tylko
    zapamiętać."""
    found, now, level = re.search(r'<!-- zgłoszono: (\w+) -->', issue.get('body') or ''), state['size_state'], STORAGE_STATES.index
    if not found or found[1] not in STORAGE_STATES:
        return False, now
    fell = (state.get('size_used_pct') or 100) < STORAGE_FORGET.get(state.get('size_limit'), 0)
    return level(now) > level(found[1]), now if found[1] == 'refused' or fell else max(now, found[1], key=level)


def delivery_issue_body(state):
    lines = [f'Stan z {state["checked_at"]} (sprawdzenie z harmonogramu GitHuba, zadanie `dispatcher-watch` w gi.yml).', '']
    for alarm in state['alarms']:
        lines.append(f'- **{alarm["code"]}**: {alarm["detail"]}')
    lines += ['', f'Przebiegi dostawy ({DELIVERY_WORKFLOW}) w oknie wydania, od najnowszego:', '']
    lines += [f'- {r["created_at"]} {r["event"]} → {r["conclusion"]} (przebieg {r["id"]})' for r in state['runs']] or ['- brak']
    latest = state.get('latest_run')
    if latest:
        lines += ['', f'Najnowszy przebieg dostawy: {latest["created_at"]} {latest["event"]}, job {DELIVERY_JOB} → '
                      f'{latest["drive"]} (przebieg {latest["id"]}).']
    lines += ['', 'Co sprawdzić: log ostatniego przebiegu dostawy (krok odbioru bazy i wysłania pakietu, ważność '
              'poświadczenia Drive); przebiegi zapasowe 00:12 i 08:12 albo ręczne uruchomienie z datą wydania. '
              'Zgłoszenie zamknie się samo po potwierdzonej dostawie.']
    return '\n'.join(lines)


def issue_body(state):
    lines = [f'Stan z {state["checked_at"]} (sprawdzenie z harmonogramu GitHuba, zadanie `dispatcher-watch` w gi.yml).', '']
    for alarm in state['alarms']:
        lines.append(f'- **{alarm["code"]}**: {alarm["detail"]}')
    lines += ['', f'Ostatnia dyspozycja: {state["last_dispatch"] or "brak"}. Ostatni udany cykl: {state["last_success"] or "brak"}.', '',
              'Ostatnie zakończone przebiegi cyklu:', '']
    lines += [f'- {r["created_at"]} {r["event"]} → {r["conclusion"]} (przebieg {r["id"]})' for r in state['recent']] or ['- brak']
    lines += ['', 'Co sprawdzić: harmonogram zewnętrznego dyspozytora i ważność jego tokenu (DISPATCHER_SILENT); '
              'log ostatniego przebiegu cyklu (NO_SUCCESSFUL_CYCLE). Zgłoszenie zamknie się samo, gdy stan wróci do normy.']
    return '\n'.join(lines)


class GitHub:
    def __init__(self, repo, token=None, api=None):
        self.repo, self.token = repo, token
        self.api = (api or os.environ.get('GITHUB_API_URL') or 'https://api.github.com').rstrip('/')
        self.deadline = None

    def call(self, method, path, payload=None):
        body = self.fetch(method, path, payload)
        return json.loads(body) if body else None

    def fetch(self, method, path, payload=None):
        if self.deadline is not None and clock.monotonic() >= self.deadline:
            raise TimeoutError('czas pomiaru się skończył')
        headers = {'Accept': 'application/vnd.github+json', 'User-Agent': 'gi-dispatcher-watch/1',
                   'X-GitHub-Api-Version': '2022-11-28'}
        data = None
        if payload is not None:
            data = json.dumps(payload).encode('utf-8')
            headers['Content-Type'] = 'application/json'
        request = Request(self.api + path, data=data, headers=headers, method=method)
        if self.token:
            # Logi joba to przekierowanie na podpisany adres poza API: token nie może iść za przekierowaniem.
            request.add_unredirected_header('Authorization', f'Bearer {self.token}')
        with urlopen(request, timeout=15) as response:
            return response.read()

    def job_log(self, job_id):
        return self.fetch('GET', f'/repos/{self.repo}/actions/jobs/{int(job_id)}/logs').decode('utf-8', 'replace')

    def run_page(self, workflow, query, before=0):
        """Strona listy przebiegów zgodna z jej własnym `total_count`; `before` = ile przebiegów oddały poprzednie strony.
        Pusta pierwsza strona wraca dopiero po ponowieniach: to, czy naprawdę nic nie ma, rozstrzyga pytający."""
        for wait in (*LIST_WAITS, None):
            result = self.call('GET', f'/repos/{self.repo}/actions/workflows/{workflow}/runs?branch=main{query}')
            items, total = result.get('workflow_runs') or [], result.get('total_count')
            short = len(items) < 100 and isinstance(total, int) and not before <= total <= before + len(items)
            if not short and (items or before):
                return items
            if wait is not None:
                clock.sleep(wait)
        if short:
            raise ValueError(f'Niepełna lista przebiegów: {before + len(items)} z {total}')
        return items

    def runs(self):
        items = self.run_page(WORKFLOW, '&per_page=100')
        if not items:       # to sprawdzenie samo jest przebiegiem gi.yml na main, więc lista bez żadnego przebiegu jest nieprawdziwa
            raise ValueError('Pusta lista przebiegów cyklu')
        return items

    def delivery_runs(self, since, until):
        """Przebiegi dostawy z zakresu czasu, wszystkie strony: każdy cykl tworzy przebieg dostawy (zwykle pominięty),
        więc w oknie wydania jest ich ok. 100–110, a pierwsza strona to tylko najnowsze."""
        created = quote(f'{iso(since)}..{iso(until)}', safe='')
        found = []
        for page in range(1, MAX_RUN_PAGES + 1):
            items = self.run_page(DELIVERY_WORKFLOW, f'&created={created}&per_page=100&page={page}', len(found))
            found += items
            if len(items) < 100:
                if not found:
                    self.confirm_no_delivery_runs(since)
                return found
        raise ValueError('Za dużo przebiegów dostawy w oknie wydania')

    def confirm_no_delivery_runs(self, since):
        """Zero przebiegów w oknie jest prawdziwe tylko wtedy, gdy najnowszy przebieg dostawy w ogóle jest sprzed okna."""
        newest = self.run_page(DELIVERY_WORKFLOW, '&per_page=100')
        if not newest or max(parse_time(item['created_at']) for item in newest) >= since:
            raise ValueError('Sprzeczna lista przebiegów dostawy')

    def cycle_runs(self, since, until):
        """Wszystkie przebiegi z okresu: po CYCLE_CHUNK, bo GitHub oddaje najwyżej 1000 na zapytanie; części naraz, bo po kolei trwa to 40 s."""
        spans = []
        while since < until:
            spans.append((since, min(until, since + CYCLE_CHUNK)))
            since = spans[-1][1]
        with ThreadPoolExecutor(max_workers=len(spans) or 1) as pool:
            found = list({item['id']: item for part in pool.map(self.cycle_runs_part, spans) for item in part}.values())
        if not found:
            raise ValueError('Pusta lista przebiegów cyklu w oknie pomiaru')
        return found

    def cycle_runs_part(self, span):
        created, found = quote(f'{iso(span[0])}..{iso(span[1])}', safe=''), []
        for page in range(1, MAX_CYCLE_PAGES + 1):
            items = self.run_page(WORKFLOW, f'&created={created}&per_page=100&page={page}', len(found))
            found += items                                  # nowy cykl w trakcie odczytu przesuwa strony: powtórzenia usuwa cycle_runs
            if len(items) < 100:
                return found
        raise ValueError('Za dużo przebiegów cyklu w oknie pomiaru')

    def scheduled_since(self):
        """Od kiedy istnieje harmonogram cykli."""
        return parse_time(self.call('GET', f'/repos/{self.repo}/actions/workflows/{WORKFLOW}')['created_at'])

    def jobs(self, run_id):
        result = self.call('GET', f'/repos/{self.repo}/actions/runs/{int(run_id)}/jobs?per_page=100')
        return result.get('jobs') or []

    def open_alarm(self, title=TITLE):
        items = self.call('GET', f'/repos/{self.repo}/issues?state=open&creator={BOT.replace("[", "%5B").replace("]", "%5D")}&per_page=100')
        found = [i for i in items or [] if 'pull_request' not in i and i.get('title') == title
                 and (i.get('user') or {}).get('login') == BOT]
        return min(found, key=lambda i: i['number']) if found else None

    def create(self, body, title=TITLE):
        return self.call('POST', f'/repos/{self.repo}/issues', {'title': title, 'body': body})

    def update(self, number, body):
        return self.call('PATCH', f'/repos/{self.repo}/issues/{number}', {'body': body})

    def comment(self, number, text):
        return self.call('POST', f'/repos/{self.repo}/issues/{number}/comments', {'body': text})

    def resolve(self, number, text):
        self.comment(number, text)
        return self.call('PATCH', f'/repos/{self.repo}/issues/{number}', {'state': 'closed', 'state_reason': 'completed'})


def resolved_text(title, state):
    if title == DELIVERY_TITLE:
        return (f'Dostawa wydania {state["edition"]} potwierdzona ({state["checked_at"]}): '
                f'przebieg {state["delivered_by_run"]}.' if state['delivered_by_run'] else
                f'Stan dostawy w normie ({state["checked_at"]}).' if state.get('enabled') else
                f'Sprawdzenie dostawy nieaktywne ({state["checked_at"]}): brak zmiennej pierwszego wydania.')
    if title == QUALITY_TITLE:
        return (f'Pakiet wydania {state["edition"]} bez znalezisk samokontroli ({state["checked_at"]}): '
                f'przebieg {state["run"]}, generacja {state["generation"]}.')
    if title == STORAGE_TITLE:
        return (f'Magazyn w normie ({state["checked_at"]}): size_state {state["size_state"]}, '
                f'razem {state["stored_bytes"]} B (generacja {state["generation"]}).')
    if title == SOURCES_TITLE:
        return f'Wszystkie włączone źródła mają znów udany odczyt w swojej granicy ({state["checked_at"]}), cykl {state["run"]}.'
    if title == FELL_BACK_TITLE:
        return (f'Od ostatniego powrotu do poprzedniej kopii minęły {FELL_BACK_ALARM // timedelta(hours=1)} godziny '
                f'({state["checked_at"]}), ostatnia zapisana generacja: {state["generation"]}.')
    return (f'Stan wrócił do normy ({state["checked_at"]}): ostatnia dyspozycja '
            f'{state["last_dispatch"]}, ostatni udany cykl {state["last_success"]}.')


def act(state, github, dry_run=False, title=TITLE):
    """Jedno zgłoszenie na tytuł: otwórz przy nowym alarmie, aktualizuj w trakcie, zamknij po powrocie do normy."""
    body = {DELIVERY_TITLE: delivery_issue_body, STORAGE_TITLE: storage_issue_body,
            FELL_BACK_TITLE: fell_back_issue_body, QUALITY_TITLE: quality_issue_body, SOURCES_TITLE: sources_issue_body}.get(title, issue_body)
    current = github.open_alarm(title)
    if state['alarms']:
        if current is None:
            action = 'opened'
            if not dry_run:
                github.create(body(state), title)
        else:
            action = 'updated'
            if not dry_run:
                if title == STORAGE_TITLE:
                    worse, known = told(current, state)
                    state = {**state, 'told': known}
                    if worse:                                    # przed zmianą treści: lepiej dwa razy niż wcale
                        github.comment(current['number'], f'Magazyn GI: {state["alarms"][0]["detail"]}.')
                if title == FELL_BACK_TITLE:                     # nowy powrót to nowa utrata danych, a zmiana treści nie powiadamia
                    for alarm in state['alarms']:
                        if alarm['detail'] not in (current.get('body') or ''):
                            github.comment(current['number'], f'Baza GI: {alarm["detail"]}.')
                if title == SOURCES_TITLE:
                    known = re.search(r'<!-- źródła: (.*?) -->', current.get('body') or '')
                    fresh = [alarm['detail'] for name, alarm in zip(state['sources'], state['alarms']) if known and name not in known[1].split()]
                    if fresh:                                               # jeden komentarz, także gdy zamilkło ich wiele naraz
                        github.comment(current['number'], '\n'.join(['Kolejne źródła bez udanego odczytu:', ''] + [f'- {text}' for text in fresh]))
                github.update(current['number'], body(state))
    elif current is not None:
        action = 'resolved'
        if not dry_run:
            github.resolve(current['number'], resolved_text(title, state))
    else:
        action = 'none'
    return action


def main(argv=None, now=None, github=None, out=None):
    out = out or sys.stdout
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    started = clock.monotonic()
    parser.add_argument('--dry-run', action='store_true', help='tylko ocena, bez zapisu zgłoszenia')
    args = parser.parse_args(argv)
    now = now or datetime.now(timezone.utc)
    github = github or GitHub(os.environ['GITHUB_REPOSITORY'] if 'GITHUB_REPOSITORY' in os.environ
                              else 'oskarorzechowskihub/gi-runner', os.environ.get('GITHUB_TOKEN'))
    summary = []
    runs, storage = None, {}
    try:
        runs = github.runs()
        state = evaluate(runs, now)
        state['action'] = act(state, github, dry_run=args.dry_run)
    except Exception as error:  # noqa: BLE001 — alarm nigdy nie przerywa przebiegu; typ błędu trafia do logu
        print(f'::warning::Alarm dyspozytora nie wykonał sprawdzenia: {type(error).__name__}', file=out)
        print(json.dumps({'checked_at': iso(now), 'error': type(error).__name__}), file=out)
    else:
        print(json.dumps(state, ensure_ascii=False), file=out)
        for alarm in state['alarms']:
            print(f'::warning::{alarm["code"]}: {alarm["detail"]}', file=out)
        summary.append(issue_body(state) if state['alarms'] else
                       f'Dyspozytor i cykle w normie ({state["checked_at"]}); działanie: {state["action"]}.\n')
    # Dostawa: niezależnie od wyniku sprawdzenia cykli (osobne zgłoszenie, osobny błąd).
    try:
        first = os.environ.get('GI_DRIVE_FIRST_CLOUD_EDITION', '').strip()
        delivery = evaluate_delivery(github, now, date.fromisoformat(first) if first else None)
        delivery = evaluate_delivery_failures(github, now, delivery)
        delivery['action'] = act(delivery, github, dry_run=args.dry_run, title=DELIVERY_TITLE)
    except Exception as error:  # noqa: BLE001 — alarm nigdy nie przerywa przebiegu; typ błędu trafia do logu
        print(f'::warning::Alarm dostawy nie wykonał sprawdzenia: {type(error).__name__}', file=out)
        print(json.dumps({'checked_at': iso(now), 'delivery_error': type(error).__name__}), file=out)
    else:
        print(json.dumps({'delivery': delivery}, ensure_ascii=False), file=out)
        for alarm in delivery['alarms']:
            print(f'::warning::{alarm["code"]}: {alarm["detail"]}', file=out)
        summary.append(delivery_issue_body(delivery) if delivery['alarms'] else
                       f'\nDostawa wydania {delivery["edition"]}: '
                       f'{"potwierdzona, przebieg " + str(delivery["delivered_by_run"]) if delivery["delivered_by_run"] else "bez sprawdzenia (dostawa wyłączona albo przed pierwszym wydaniem)"}'
                       f'; działanie: {delivery["action"]}.\n')
    # Magazyn: z tej samej listy przebiegów cyklu; zamknięcie zgłoszenia tylko po faktycznym odczycie size_state.
    try:
        if runs is None:
            raise ValueError('Brak listy przebiegów cyklu')
        storage = evaluate_storage(github, runs, now)
        # Miejsce i powrót do poprzedniej kopii: dwa zgłoszenia, bo jedno zna tylko stany miejsca (told) i nie powiadomiłoby o drugim
        issues = {title: {**storage, 'alarms': [a for a in storage['alarms'] if a['code'] == code]}
                  for title, code in ((STORAGE_TITLE, 'STORAGE_SIZE'), (FELL_BACK_TITLE, 'STORAGE_FELL_BACK'))}
        for title, key in ((STORAGE_TITLE, 'action'), (FELL_BACK_TITLE, 'fell_back_action')):
            try:
                storage[key] = act(issues[title], github, dry_run=args.dry_run, title=title) if storage['checked'] else 'none'
            except Exception as error:  # noqa: BLE001 — błąd jednego zgłoszenia nie zatrzymuje drugiego
                storage[key] = f'error: {type(error).__name__}'
                print(f'::warning::Alarm magazynu nie wykonał sprawdzenia: {type(error).__name__}', file=out)
    except Exception as error:  # noqa: BLE001 — alarm nigdy nie przerywa przebiegu; typ błędu trafia do logu
        print(f'::warning::Alarm magazynu nie wykonał sprawdzenia: {type(error).__name__}', file=out)
        print(json.dumps({'checked_at': iso(now), 'storage_error': type(error).__name__}), file=out)
    else:
        print(json.dumps({'storage': {key: value for key, value in storage.items() if key != 'telemetry'}}, ensure_ascii=False), file=out)
        for alarm in storage['alarms']:
            print(f'::warning::{alarm["code"]}: {alarm["detail"]}', file=out)
        if not storage['checked']:
            print('::warning::Alarm magazynu: brak wiersza podsumowania w ostatnich cyklach', file=out)
        summary.append(storage_issue_body(issues[STORAGE_TITLE]) if issues[STORAGE_TITLE]['alarms'] else
                       f'\nMagazyn: size_state {storage["size_state"]}, {storage["stored_bytes"]} B; działanie: {storage["action"]}.\n')
        if issues[FELL_BACK_TITLE]['alarms']:
            summary.append(fell_back_issue_body(issues[FELL_BACK_TITLE]))
        # Źródła: z tego samego wiersza cyklu; osobne zgłoszenie i osobny błąd
        try:
            sources = evaluate_sources(storage, now)
            sources['action'] = act(sources, github, dry_run=args.dry_run, title=SOURCES_TITLE) if sources['checked'] else 'none'
        except Exception as error:  # noqa: BLE001 — alarm nigdy nie przerywa przebiegu; typ błędu trafia do logu
            print(f'::warning::Alarm źródeł nie wykonał sprawdzenia: {type(error).__name__}', file=out)
            print(json.dumps({'checked_at': iso(now), 'sources_error': type(error).__name__}), file=out)
        else:
            print(json.dumps({'sources': sources}, ensure_ascii=False), file=out)
            for alarm in sources['alarms']:
                print(f'::warning::{alarm["code"]}: {alarm["detail"]}', file=out)
            if storage.get('silent_error'):
                print(f'::warning::Cykl {storage["run"]} nie zmierzył ciszy źródeł: {storage["silent_error"]}', file=out)
            summary.append('\n' + sources_issue_body(sources) if sources['alarms'] else
                           f'\nŹródła: {"wszystkie w swojej granicy odczytu" if sources["checked"] else "brak pomiaru w wierszu cyklu"}; działanie: {sources["action"]}.\n')
    # Jakość pakietu: tylko przy włączonej dostawie; zamknięcie zgłoszenia tylko po faktycznym odczycie wyniku.
    if os.environ.get('GI_DRIVE_FIRST_CLOUD_EDITION', '').strip():
        try:
            quality = evaluate_quality(github, now)
            quality['action'] = act(quality, github, dry_run=args.dry_run, title=QUALITY_TITLE) if quality['checked'] else 'none'
        except Exception as error:  # noqa: BLE001 — alarm nigdy nie przerywa przebiegu; typ błędu trafia do logu
            print(f'::warning::Alarm jakości pakietu nie wykonał sprawdzenia: {type(error).__name__}', file=out)
            print(json.dumps({'checked_at': iso(now), 'quality_error': type(error).__name__}), file=out)
        else:
            print(json.dumps({'quality': quality}, ensure_ascii=False), file=out)
            for alarm in quality['alarms']:
                print(f'::warning::{alarm["code"]}: {alarm["detail"]}', file=out)
            summary.append(quality_issue_body(quality) if quality['alarms'] else
                           f'\nJakość pakietu: {"bez znalezisk, wydanie " + str(quality["edition"]) if quality["checked"] else "brak samokontroli w ostatnich 30 h"}'
                           f'; działanie: {quality["action"]}.\n')
    write_summary(summary)
    # Pomiar na końcu i po zapisaniu podsumowania alarmów: ma najwięcej zapytań, więc nie może zabrać czasu żadnemu alarmowi.
    github.deadline = started + CONTINUITY_DEADLINE_S
    try:
        continuity = evaluate_continuity(github, now, storage.get('telemetry'), storage.get('telemetry_error'), storage.get('run'))
        text = continuity_text(continuity)
    except Exception as error:  # noqa: BLE001 — pomiar nigdy nie przerywa przebiegu; typ błędu trafia do logu
        print(f'::warning::Pomiar ciągłości cykli się nie wykonał: {type(error).__name__}', file=out)
        print(json.dumps({'checked_at': iso(now), 'continuity_error': type(error).__name__}), file=out)
    else:
        print(json.dumps({'continuity': continuity}, ensure_ascii=False), file=out)
        write_summary([text])
    return 0


def write_summary(parts):
    path = os.environ.get('GITHUB_STEP_SUMMARY')
    if path and parts:
        with open(path, 'a', encoding='utf-8') as handle:
            handle.write('\n'.join(parts))


if __name__ == '__main__':
    sys.exit(main())
