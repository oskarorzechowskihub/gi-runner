"""Pomiar jednorazowy (gałąź diagnostyczna, bez PR): czy zawiesza się indeks głosowań, czy całe API Sejmu.

19 XII: sejm-votings — w dobie 58 zapytań, 27 TIMEOUT; porażki 15:37Z i 17:37Z na pierwszym zapytaniu (indeks
/term10/votings, agregat liczby głosowań całej kadencji). Tu: 10 rund po trzy zapytania — indeks, lista posiedzeń
(/term10/proceedings) i głosowania ostatniego posiedzenia (/term10/votings/<n>) — z tym samym limitem 30 s.
Drukuje tylko statusy, czasy, rozmiary i nagłówki pamięci podręcznej (bez treści).
"""
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from gi_sources.adapters.sejm import API  # noqa: E402

TERM = 10
LIMIT = 30


def get(url):
    started = time.monotonic()
    request = urllib.request.Request(url, headers={'User-Agent': 'gi-runner-diag/1', 'Accept': 'application/json'})
    try:
        with urllib.request.urlopen(request, timeout=LIMIT) as response:
            body = response.read()
            heads = {k: response.headers.get(k) for k in ('ETag', 'Last-Modified', 'Cache-Control', 'Age', 'X-Cache')
                     if response.headers.get(k)}
            return {'status': response.status, 'ms': round((time.monotonic() - started) * 1000), 'bytes': len(body),
                    'headers': heads}, body
    except urllib.error.HTTPError as error:
        return {'status': error.code, 'ms': round((time.monotonic() - started) * 1000)}, b''
    except Exception as error:  # noqa: BLE001
        return {'error': type(error).__name__, 'ms': round((time.monotonic() - started) * 1000)}, b''


last_sitting = None
rows = []
for round_no in range(1, 11):
    index, body = get('%s/term%d/votings' % (API, TERM))
    if body:
        try:
            last_sitting = max(int(item['proceeding']) for item in json.loads(body))
        except Exception:  # noqa: BLE001
            pass
    time.sleep(3)
    proceedings, _ = get('%s/term%d/proceedings' % (API, TERM))
    time.sleep(3)
    sitting = get('%s/term%d/votings/%d' % (API, TERM, last_sitting))[0] if last_sitting else {'skipped': True}
    rows.append({'round': round_no, 'at': time.strftime('%H:%M:%SZ', time.gmtime()), 'index': index,
                 'proceedings': proceedings, 'last_sitting': last_sitting, 'sitting_votings': sitting})
    print(json.dumps(rows[-1]), flush=True)
    time.sleep(3)


def summary(key):
    items = [row[key] for row in rows if isinstance(row.get(key), dict) and not row[key].get('skipped')]
    ok = [item['ms'] for item in items if item.get('status') == 200]
    return {'n': len(items), 'ok': len(ok), 'failed': len(items) - len(ok), 'ms_max_ok': max(ok, default=None),
            'ms_ok_sorted': sorted(ok)}


print(json.dumps({'summary': {key: summary(key) for key in ('index', 'proceedings', 'sitting_votings')}}))
