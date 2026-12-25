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

Powiadomienie daje samo zgłoszenie (GitHub powiadamia obserwujących repozytorium). Otwarcie zgłoszenia
i jego zamknięcie po powrocie do normy to dwa powiadomienia; w trakcie trwania alarmu treść jest tylko
aktualizowana, bez kolejnych powiadomień. Zgłoszenia działają niezależnie, a błąd jednego sprawdzenia
nie zatrzymuje pozostałych.

Zgłoszenie jest publiczne, więc zawiera wyłącznie czasy, identyfikatory przebiegów, rozmiary i kody — bez adresów
usług, sekretów i danych osobowych.

Kod wyjścia jest zawsze 0 (także przy błędzie API): wynik przebiegu cyklu decyduje o dostawie
(`workflow_run`), więc alarm nie może jej zablokować. Błąd samego alarmu trafia do logu jako ostrzeżenie.

Lokalnie: `GI_DRIVE_FIRST_CLOUD_EDITION=RRRR-MM-DD python tools/gi_dispatcher_watch.py --dry-run` (bez tokenu czyta publiczne API, nic nie zapisuje).
"""

import argparse
from datetime import date, datetime, time, timedelta, timezone
import json
import os
import re
import sys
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
MAX_LOG_LOOKUPS = 3                     # cykl przerwany przed zapisem nie ma wiersza podsumowania — wtedy poprzedni
QUALITY_TITLE = 'Alarm: jakość pakietu redakcyjnego GI'
QUALITY_STEP = 'Samokontrola jakości pakietu'    # prefiks nazwy kroku w gi-drive-daily.yml
QUALITY_LOOKBACK = timedelta(hours=30)          # dostawa budująca pakiet jest raz na dobę; 30 h obejmuje poprzednią
# Przebiegi tylko potwierdzające gotowy pakiet nie mają kroku samokontroli. Rzeczywiście 18–19 XII: 14 niepominiętych
# przebiegów w 30 h (9 z harmonogramu, 5 z cykli w oknie wydania), a przebieg budujący pakiet był 7. od końca już o 02:00 UTC.
MAX_QUALITY_LOOKUPS = 40
FAILED_LOOKBACK = timedelta(hours=24)
FELL_BACK_ALARM = timedelta(hours=72)   # powrót cyklu do poprzedniej generacji (dbstore.fall_back): zgłoszenie przez 3 doby (przerwy harmonogramu)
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


def evaluate_storage(github, runs, now):
    """Stan magazynu z najnowszego zakończonego cyklu na main, który zapisał generację (ma wiersz podsumowania)."""
    state = {'checked_at': iso(now), 'checked': False, 'run': None, 'generation': None, 'layout': None,
             'stored_bytes': None, 'largest_value': None, 'db_bytes': None, 'size_state': None, 'alarms': []}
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
                     size_used_pct=summary.get('size_used_pct'), size_limit=summary.get('size_limit'))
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

    def call(self, method, path, payload=None):
        body = self.fetch(method, path, payload)
        return json.loads(body) if body else None

    def fetch(self, method, path, payload=None):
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

    def runs(self):
        result = self.call('GET', f'/repos/{self.repo}/actions/workflows/{WORKFLOW}/runs?branch=main&per_page=100')
        return result.get('workflow_runs') or []

    def delivery_runs(self, since, until):
        """Przebiegi dostawy z zakresu czasu, wszystkie strony: każdy cykl tworzy przebieg dostawy (zwykle pominięty),
        więc w oknie wydania jest ich ok. 100–110, a pierwsza strona to tylko najnowsze."""
        created = quote(f'{iso(since)}..{iso(until)}', safe='')
        found = []
        for page in range(1, MAX_RUN_PAGES + 1):
            result = self.call('GET', f'/repos/{self.repo}/actions/workflows/{DELIVERY_WORKFLOW}/runs'
                                      f'?branch=main&created={created}&per_page=100&page={page}')
            items = result.get('workflow_runs') or []
            found += items
            if len(items) < 100:
                return found
        raise ValueError('Za dużo przebiegów dostawy w oknie wydania')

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
    if title == FELL_BACK_TITLE:
        return (f'Od ostatniego powrotu do poprzedniej kopii minęły {FELL_BACK_ALARM // timedelta(hours=1)} godziny '
                f'({state["checked_at"]}), ostatnia zapisana generacja: {state["generation"]}.')
    return (f'Stan wrócił do normy ({state["checked_at"]}): ostatnia dyspozycja '
            f'{state["last_dispatch"]}, ostatni udany cykl {state["last_success"]}.')


def act(state, github, dry_run=False, title=TITLE):
    """Jedno zgłoszenie na tytuł: otwórz przy nowym alarmie, aktualizuj w trakcie, zamknij po powrocie do normy."""
    body = {DELIVERY_TITLE: delivery_issue_body, STORAGE_TITLE: storage_issue_body,
            FELL_BACK_TITLE: fell_back_issue_body, QUALITY_TITLE: quality_issue_body}.get(title, issue_body)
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
    parser.add_argument('--dry-run', action='store_true', help='tylko ocena, bez zapisu zgłoszenia')
    args = parser.parse_args(argv)
    now = now or datetime.now(timezone.utc)
    github = github or GitHub(os.environ['GITHUB_REPOSITORY'] if 'GITHUB_REPOSITORY' in os.environ
                              else 'oskarorzechowskihub/gi-runner', os.environ.get('GITHUB_TOKEN'))
    summary = []
    runs = None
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
        print(json.dumps({'storage': storage}, ensure_ascii=False), file=out)
        for alarm in storage['alarms']:
            print(f'::warning::{alarm["code"]}: {alarm["detail"]}', file=out)
        if not storage['checked']:
            print('::warning::Alarm magazynu: brak wiersza podsumowania w ostatnich cyklach', file=out)
        summary.append(storage_issue_body(issues[STORAGE_TITLE]) if issues[STORAGE_TITLE]['alarms'] else
                       f'\nMagazyn: size_state {storage["size_state"]}, {storage["stored_bytes"]} B; działanie: {storage["action"]}.\n')
        if issues[FELL_BACK_TITLE]['alarms']:
            summary.append(fell_back_issue_body(issues[FELL_BACK_TITLE]))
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
    path = os.environ.get('GITHUB_STEP_SUMMARY')
    if path and summary:
        with open(path, 'a', encoding='utf-8') as handle:
            handle.write('\n'.join(summary))
    return 0


if __name__ == '__main__':
    sys.exit(main())
