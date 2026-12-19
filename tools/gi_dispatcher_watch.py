#!/usr/bin/env python3
"""Alarm dyspozytora cykli GI — bez sekretów i bez kosztów (repozytorium publiczne).

Cykle źródeł uruchamia zewnętrzny dyspozytor (`workflow_dispatch` co 15 min). Harmonogram GitHuba
w gi.yml odpala się w praktyce tylko kilka razy na dobę, więc gdy dyspozytor stanie (np. wygaśnie jego
token), zbieranie zwalnia do kilku cykli dziennie, a dostawa redakcyjna przychodzi z wielogodzinnym
opóźnieniem. Do tej pory nic o tym nie informowało.

To narzędzie uruchamia zadanie `dispatcher-watch` w gi.yml, wyłącznie z harmonogramu GitHuba, czyli
niezależnie od dyspozytora. Czyta przebiegi gi.yml tokenem GITHUB_TOKEN (`actions: read`) i utrzymuje
jedno zgłoszenie (`issues: write`) o stałym tytule:

- DISPATCHER_SILENT: ostatni przebieg `workflow_dispatch` jest starszy niż DISPATCH_STALE
  (od 12 XII 2026 największa przerwa między dyspozycjami wynosiła 30 min);
- NO_SUCCESSFUL_CYCLE: ostatni udany cykl jest starszy niż SUCCESS_STALE
  (od 12 XII 2026 najdłuższa przerwa między udanymi cyklami: 37 min, najwyżej jedna porażka z rzędu).

Powiadomienie daje samo zgłoszenie (GitHub powiadamia obserwujących repozytorium). Otwarcie zgłoszenia
i jego zamknięcie po powrocie do normy to dwa powiadomienia; w trakcie trwania alarmu treść jest tylko
aktualizowana, bez kolejnych powiadomień.

Zgłoszenie jest publiczne, więc zawiera wyłącznie czasy, identyfikatory przebiegów i kody — bez adresów
usług, sekretów i danych osobowych.

Kod wyjścia jest zawsze 0 (także przy błędzie API): wynik przebiegu cyklu decyduje o dostawie
(`workflow_run`), więc alarm nie może jej zablokować. Błąd samego alarmu trafia do logu jako ostrzeżenie.

Lokalnie: `python tools/gi_dispatcher_watch.py --dry-run` (bez tokenu czyta publiczne API, nic nie zapisuje).
"""

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
import sys
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


DISPATCH_STALE = timedelta(minutes=60)
SUCCESS_STALE = timedelta(hours=2)
TITLE = 'Alarm: cykle GI nie są uruchamiane albo nie kończą się sukcesem'
WORKFLOW = 'gi.yml'
BOT = 'github-actions[bot]'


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
        headers = {'Accept': 'application/vnd.github+json', 'User-Agent': 'gi-dispatcher-watch/1',
                   'X-GitHub-Api-Version': '2022-11-28'}
        if self.token:
            headers['Authorization'] = f'Bearer {self.token}'
        data = None
        if payload is not None:
            data = json.dumps(payload).encode('utf-8')
            headers['Content-Type'] = 'application/json'
        with urlopen(Request(self.api + path, data=data, headers=headers, method=method), timeout=15) as response:
            body = response.read()
        return json.loads(body) if body else None

    def runs(self):
        result = self.call('GET', f'/repos/{self.repo}/actions/workflows/{WORKFLOW}/runs?branch=main&per_page=100')
        return result.get('workflow_runs') or []

    def open_alarm(self):
        items = self.call('GET', f'/repos/{self.repo}/issues?state=open&creator={BOT.replace("[", "%5B").replace("]", "%5D")}&per_page=100')
        found = [i for i in items or [] if 'pull_request' not in i and i.get('title') == TITLE
                 and (i.get('user') or {}).get('login') == BOT]
        return min(found, key=lambda i: i['number']) if found else None

    def create(self, body):
        return self.call('POST', f'/repos/{self.repo}/issues', {'title': TITLE, 'body': body})

    def update(self, number, body):
        return self.call('PATCH', f'/repos/{self.repo}/issues/{number}', {'body': body})

    def resolve(self, number, text):
        self.call('POST', f'/repos/{self.repo}/issues/{number}/comments', {'body': text})
        return self.call('PATCH', f'/repos/{self.repo}/issues/{number}', {'state': 'closed', 'state_reason': 'completed'})


def act(state, github, dry_run=False):
    """Jedno zgłoszenie na raz: otwórz przy nowym alarmie, aktualizuj w trakcie, zamknij po powrocie do normy."""
    current = github.open_alarm()
    if state['alarms']:
        if current is None:
            action = 'opened'
            if not dry_run:
                github.create(issue_body(state))
        else:
            action = 'updated'
            if not dry_run:
                github.update(current['number'], issue_body(state))
    elif current is not None:
        action = 'resolved'
        if not dry_run:
            github.resolve(current['number'], f'Stan wrócił do normy ({state["checked_at"]}): ostatnia dyspozycja '
                                              f'{state["last_dispatch"]}, ostatni udany cykl {state["last_success"]}.')
    else:
        action = 'none'
    return action


def main(argv=None, now=None, github=None, out=None):
    out = out or sys.stdout
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--dry-run', action='store_true', help='tylko ocena, bez zapisu zgłoszenia')
    args = parser.parse_args(argv)
    now = now or datetime.now(timezone.utc)
    try:
        github = github or GitHub(os.environ['GITHUB_REPOSITORY'] if 'GITHUB_REPOSITORY' in os.environ
                                  else 'oskarorzechowskihub/gi-runner', os.environ.get('GITHUB_TOKEN'))
        state = evaluate(github.runs(), now)
        state['action'] = act(state, github, dry_run=args.dry_run)
    except (HTTPError, URLError, TimeoutError, OSError, ValueError, KeyError, TypeError) as error:
        print(f'::warning::Alarm dyspozytora nie wykonał sprawdzenia: {type(error).__name__}', file=out)
        print(json.dumps({'checked_at': iso(now), 'error': type(error).__name__}), file=out)
        return 0
    print(json.dumps(state, ensure_ascii=False), file=out)
    for alarm in state['alarms']:
        print(f'::warning::{alarm["code"]}: {alarm["detail"]}', file=out)
    summary = os.environ.get('GITHUB_STEP_SUMMARY')
    if summary:
        with open(summary, 'a', encoding='utf-8') as handle:
            handle.write(issue_body(state) if state['alarms'] else
                         f'Dyspozytor i cykle w normie ({state["checked_at"]}); działanie: {state["action"]}.\n')
    return 0


if __name__ == '__main__':
    sys.exit(main())
