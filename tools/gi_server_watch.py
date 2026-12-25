#!/usr/bin/env python3
"""Czujnik poza własnym serwerem właściciela: czy serwer w ogóle odpowiada i czy jego alarm działa (R52-POR-111).

Alarm na serwerze (portal, tools/ops/serwer/alarm.py) pisze e-mail o kłopotach, ale o wyłączonej maszynie nie napisze nic. Dlatego to
sprawdzenie działa na innej maszynie: w GitHub Actions publicznego repozytorium, bez kosztów, przy każdym przebiegu gi.yml (dyspozytor
co 15 min i zapasowo harmonogram GitHuba). Pobiera jeden mały plik: godzinę ostatniego sprawdzenia, po którym serwer powiadomił
właściciela o wszystkim, o czym miał.

- SERVER_UNREACHABLE: w TRIES próbach nie było odpowiedzi po sprawdzonym HTTPS (maszyna, sieć, DNS albo certyfikat);
- SERVER_SILENT: serwer odpowiada, ale godziny nie ma, jest nieczytelna albo ma ponad STALE: jego alarm albo poczta nie działa;
- SERVER_NO_ADDRESS: czujnik jest włączony bez adresu, więc niczego nie sprawdza. To kłopot, nie wynik dodatni.

Włączenie: sekret GI_SERVER_PULSE_URL (https://…/puls.txt) i zmienna GI_SERVER_WATCH=on. Bez zmiennej zadanie jest pomijane.
Adres jest prywatny, a log i zgłoszenie publiczne: wypisywane są tylko kody, czasy i nazwa rodzaju błędu, nigdy treść błędu.
Jedno zgłoszenie: otwarte przy kłopocie (GitHub wysyła o nim e-mail), aktualizowane w trakcie, zamykane samo po powrocie.
"""
from datetime import datetime, timedelta, timezone
import json
import os
import re
import sys
import threading
import time as clock
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from gi_dispatcher_watch import GitHub, iso, minutes, parse_time

TITLE = 'Alarm: własny serwer nie odpowiada albo jego alarm milczy'
STALE = timedelta(hours=3)          # serwer sprawdza się co godzinę; ta sama granica co w jego `swiat stan`
AHEAD = timedelta(minutes=10)       # późniejsza godzina to zły zegar serwera, a nie świeży znak
TRIES, PAUSE_S, TIMEOUT_S = 3, 50, 20       # próby rozłożone na prawie 2 min: krótki zanik sieci albo zwykły restart nie otwiera zgłoszenia
ADVICE = {
    'SERVER_UNREACHABLE': 'Sprawdź u dostawcy, czy maszyna działa, a potem sieć, domenę i certyfikat. Portal i GI na tym serwerze są teraz niedostępne.',
    'SERVER_SILENT': 'Portal może działać, ale serwer nie powiadomi o kłopotach. Na serwerze: `sudo swiat stan`, a potem `journalctl -u swiat-alarm`.',
    'SERVER_NO_ADDRESS': 'Dodaj sekret GI_SERVER_PULSE_URL (https://…/puls.txt) albo wyłącz czujnik, usuwając zmienną GI_SERVER_WATCH.'}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):      # adres jest prywatny: czujnik nie idzie tam, dokąd wskaże odpowiedź
        return None


def fetch(address):
    """(kod HTTP, początek treści). Wyjątek znaczy brak odpowiedzi."""
    try:
        with build_opener(NoRedirect).open(Request(address, headers={'User-Agent': 'gi-server-watch/1'}), timeout=TIMEOUT_S) as response:
            return response.status, response.read(64).decode('ascii', 'replace')
    except HTTPError as error:
        return error.code, ''


def fetch_in_time(address, get):
    """Jak `get`, ale nie dłużej niż TIMEOUT_S: limit urllib dotyczy pojedynczego odczytu, więc odpowiedź sącząca się po bajcie trwałaby bez końca."""
    found = []

    def work():
        try:
            found.append((get(address), None))
        except Exception as error:  # noqa: BLE001 — przekazany dalej do wątku głównego
            found.append((None, error))
    worker = threading.Thread(target=work, daemon=True)
    worker.start()
    worker.join(TIMEOUT_S)
    answer, error = found[0] if found else (None, TimeoutError())
    if error:
        raise error
    return answer


def good_address(address):
    try:
        parts = urlsplit(address)
        return bool(re.fullmatch(r'https://[^/\s@]+/\S+', address) and parts.hostname and parts.port != 0)
    except ValueError:                      # zły port albo nawias
        return False


def judge(status, body, now):
    """None, gdy znak jest świeży, inaczej opis kłopotu."""
    if status != 200:
        return f'zamiast godziny ostatniego sprawdzenia przyszedł kod HTTP {status}'
    found = re.fullmatch(r'(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ)\s*', body)
    try:
        stamp = parse_time(found[1]) if found else None
    except ValueError:
        stamp = None
    if stamp is None:
        return 'godzina ostatniego sprawdzenia jest nieczytelna'
    if stamp - now > AHEAD:
        return f'godzina ostatniego sprawdzenia jest z przyszłości ({iso(stamp)}): zły zegar serwera'
    if now - stamp > STALE:
        return f'ostatnie sprawdzenie z powiadomieniem było {iso(stamp)}, {minutes(now - stamp)} min temu (granica {minutes(STALE)} min)'
    return None


def evaluate(address, now, get=fetch, sleep=clock.sleep):
    state = {'checked_at': iso(now), 'alarms': []}
    if not good_address(address):
        state['alarms'] = [{'code': 'SERVER_NO_ADDRESS', 'detail': 'czujnik jest włączony, ale nie ma poprawnego adresu https, więc niczego nie sprawdza'}]
        return state
    for attempt in range(TRIES):
        if attempt:
            sleep(PAUSE_S)
        try:
            detail = judge(*fetch_in_time(address, get), now)
        except (OSError, ValueError, HTTPException) as error:    # HTTPException: odpowiada coś, co nie mówi po HTTP
            name = type(error.reason if isinstance(error, URLError) and isinstance(error.reason, Exception) else error).__name__
            state['alarms'] = [{'code': 'SERVER_UNREACHABLE', 'detail': f'brak odpowiedzi w {TRIES} próbach ({name})'}]
            continue
        state['alarms'] = [{'code': 'SERVER_SILENT', 'detail': detail}] if detail else []
        if not detail:
            break
    return state


def issue_body(state):
    lines = [f'Stan z {state["checked_at"]} (zadanie `server-watch` w gi.yml, sprawdzenie spoza serwera).', '']
    lines += [f'- **{alarm["code"]}**: {alarm["detail"]}. {ADVICE[alarm["code"]]}' for alarm in state['alarms']]
    return '\n'.join(lines + ['', 'Zgłoszenie jest publiczne, więc nie podaje adresu. Zamknie się samo, gdy serwer znów odpowie ze świeżą godziną.'])


def act(state, github, title=TITLE):
    current = github.open_alarm(title)
    if state['alarms']:
        github.update(current['number'], issue_body(state)) if current else github.create(issue_body(state), title)
        return 'updated' if current else 'opened'
    if current:
        github.resolve(current['number'], f'Serwer odpowiada, a jego alarm działa ({state["checked_at"]}).')
        return 'resolved'
    return 'none'


def main(now=None, github=None, get=fetch, sleep=clock.sleep, out=None):
    out = out or sys.stdout
    try:
        state = evaluate(os.environ.get('GI_SERVER_PULSE_URL', '').strip(), now or datetime.now(timezone.utc), get, sleep)
        for alarm in state['alarms']:
            print(f'::warning::{alarm["code"]}: {alarm["detail"]}', file=out)
        state['action'] = act(state, github or GitHub(os.environ['GITHUB_REPOSITORY'], os.environ.get('GITHUB_TOKEN')))
        print(json.dumps({'server': state}, ensure_ascii=False), file=out)
    except Exception as error:  # noqa: BLE001 — treść błędu mogłaby podać adres; czerwone zadanie nie zmienia wyniku przebiegu
        print(f'::error::Czujnik serwera nie wykonał sprawdzenia: {type(error).__name__}', file=out)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
