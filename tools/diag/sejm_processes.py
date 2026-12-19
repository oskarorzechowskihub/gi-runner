"""Jednorazowy pomiar szczegółów procesów legislacyjnych API Sejmu z sieci runnera GitHub.

Cel: rozstrzygnąć, czy porażki sejm-legislative-processes 19 XII 09:22Z i 12:46Z (lista 200 po ~3 s, potem trzy
TIMEOUT-y 20/40/60 s na pierwszym szczególe procesu) to zawsze ten sam proces, który serwer zawiesza (trwale), czy
chwilowe spowolnienie serwera dla dowolnego procesu. Dwa przejścia po tych samych numerach w odstępie ~3 min,
limit 120 s na operację, 1 s między zapytaniami, stop po 25 min. Tylko biblioteka standardowa, bez sekretów.
"""
from __future__ import annotations

import http.client
import json
import ssl
import sys
import time
from urllib.parse import quote

HOST = "api.sejm.gov.pl"
UA = "GlobalIntelligenceSources/0.1 (local reader of official open data; latency diagnostic)"
LIMIT = 120.0
SINCE = "2026-12-16T00:00:00"
NEWEST = 20
STOP_AFTER = 25 * 60.0


def get(path):
    out = {"path": path}
    t0 = time.monotonic()
    try:
        conn = http.client.HTTPSConnection(HOST, 443, timeout=LIMIT, context=ssl.create_default_context())
        conn.request("GET", path, headers={"Accept": "application/json", "User-Agent": UA, "Connection": "close"})
        resp = conn.getresponse()
        out["ttfb_ms"] = round((time.monotonic() - t0) * 1000)
        out["status"] = resp.status
        body = resp.read()
        out["bytes"] = len(body)
        out["total_ms"] = round((time.monotonic() - t0) * 1000)
        conn.close()
        return out, body
    except Exception as exc:  # noqa: BLE001
        out["error"] = type(exc).__name__ + ": " + str(exc)[:120]
        out["at_ms"] = round((time.monotonic() - t0) * 1000)
        return out, None


def main():
    began = time.monotonic()
    row, body = get("/sejm/term10/processes?modifiedSince=%s&limit=200&offset=0" % SINCE)
    print(json.dumps(row), flush=True)
    if body is None or row.get("status") != 200:
        return 1
    headers = json.loads(body)
    listed = sorted(((h.get("changeDate") or "", h.get("number") or "") for h in headers if isinstance(h, dict)),
                    reverse=True)
    print(json.dumps({"listed": len(listed), "newest": listed[:NEWEST]}), flush=True)
    numbers = [number for _mark, number in listed[:NEWEST] if number]
    results = {}
    for rnd in range(2):
        for number in numbers:
            if time.monotonic() - began > STOP_AFTER:
                print(json.dumps({"stopped": "time", "round": rnd}), flush=True)
                break
            row, _ = get("/sejm/term10/processes/%s" % quote(number, safe=""))
            row.update(round=rnd, number=number)
            print(json.dumps(row), flush=True)
            results.setdefault(number, []).append(row.get("ttfb_ms") if "ttfb_ms" in row else "ERR@%s" % row.get("at_ms"))
            time.sleep(1.0)
        if rnd == 0:
            time.sleep(180)
    slow = {n: v for n, v in results.items() if any(not isinstance(x, int) or x > 20000 for x in v)}
    print("SUMMARY " + json.dumps({"per_number": results, "slow_or_error": slow}), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
