"""Jednorazowy pomiar opóźnień API Sejmu z sieci runnera GitHub (ta sama, w której działa cykl GI).

Cel: rozstrzygnąć, czy żądania, które w cyklu kończą się TIMEOUT po 20 s, to odpowiedzi wolniejsze niż limit
(nadejdą po 25–60 s) czy zawieszenia (nie nadejdą w ogóle), czy powtórzenie zaraz po wolnej odpowiedzi jest szybkie
(pamięć podręczna serwera) i czy host ma kilka adresów. Tylko biblioteka standardowa, bez sekretów, ~100 żądań w ~12 min.
"""
from __future__ import annotations

import http.client
import json
import socket
import ssl
import statistics
import sys
import time

HOST = "api.sejm.gov.pl"
UA = "GlobalIntelligenceSources/0.1 (local reader of official open data; latency diagnostic)"
LIMIT = 120.0          # s na operację gniazda: dość, by zobaczyć odpowiedzi znacznie wolniejsze niż 20 s
ROUNDS, ROUND_EVERY = 12, 60.0


def addresses():
    infos = socket.getaddrinfo(HOST, 443, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
    return [(f, s) for f, _k, _p, _c, s in infos]


def measure(path, family, sockaddr):
    out = {"path": path, "ip": sockaddr[0]}
    t0 = time.monotonic()
    sock = socket.socket(family, socket.SOCK_STREAM)
    sock.settimeout(LIMIT)
    try:
        sock.connect(sockaddr)
        out["connect_ms"] = round((time.monotonic() - t0) * 1000)
        ctx = ssl.create_default_context()
        tls = ctx.wrap_socket(sock, server_hostname=HOST)
        out["tls_ms"] = round((time.monotonic() - t0) * 1000)
        conn = http.client.HTTPSConnection(HOST, 443, timeout=LIMIT, context=ctx)
        conn.sock = tls
        conn.request("GET", path, headers={"Accept": "application/json", "User-Agent": UA, "Connection": "close",
                                           "Accept-Encoding": "gzip"})
        resp = conn.getresponse()
        out["ttfb_ms"] = round((time.monotonic() - t0) * 1000)
        out["status"] = resp.status
        out["headers"] = {k: v for k, v in resp.getheaders() if k.lower() in (
            "server", "age", "x-cache", "via", "cache-control", "content-length", "content-encoding", "etag",
            "last-modified", "x-served-by", "cf-cache-status", "x-proxy-cache")}
        body = resp.read()
        out["bytes"] = len(body)
        out["total_ms"] = round((time.monotonic() - t0) * 1000)
        conn.close()
    except Exception as exc:  # noqa: BLE001
        out["error"] = type(exc).__name__ + ": " + str(exc)[:120]
        out["at_ms"] = round((time.monotonic() - t0) * 1000)
    finally:
        try:
            sock.close()
        except Exception:  # noqa: BLE001
            pass
    return out


def main():
    addrs = addresses()
    v4 = [a for a in addrs if a[0] == socket.AF_INET] or addrs
    print(json.dumps({"resolved": sorted({a[1][0] for a in addrs}), "v4": [a[1][0] for a in v4]}), flush=True)
    first = measure("/sejm/term10/votings", *v4[0])
    print(json.dumps(first), flush=True)
    sitting = 0
    try:
        conn = http.client.HTTPSConnection(HOST, timeout=LIMIT)
        conn.request("GET", "/sejm/term10/votings", headers={"Accept": "application/json", "User-Agent": UA})
        sitting = max(int(x.get("proceeding") or 0) for x in json.loads(conn.getresponse().read()))
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"sitting_error": str(exc)[:120]}), flush=True)
    paths = ["/sejm/term", "/sejm/term10/proceedings", "/sejm/term10/votings",
             "/sejm/term10/processes?modifiedSince=2026-12-12T00:00:00&limit=200&offset=0",
             "/sejm/term10/interpellations?modifiedSince=2026-12-12T00:00:00&limit=50&offset=0&sort_by=lastModified",
             "/eli/acts/search?publisher=DU&pubDateFrom=2026-12-05&pubDateTo=2026-12-19&limit=50&offset=0&sortBy=position&sortDir=asc"]
    if sitting:
        paths += ["/sejm/term10/votings/%d" % sitting, "/sejm/term10/votings/%d/1" % sitting]
    rows, n = [], 0
    for rnd in range(ROUNDS):
        start = time.monotonic()
        for path in paths:
            family, sockaddr = v4[n % len(v4)]
            n += 1
            row = measure(path, family, sockaddr)
            row["round"] = rnd
            rows.append(row)
            print(json.dumps(row), flush=True)
            slow = row.get("ttfb_ms", row.get("at_ms", 0)) > 20000
            if slow:   # czy powtórzenie zaraz po wolnej odpowiedzi jest szybkie (jak ponowienie w cyklu po 2 s)?
                time.sleep(2)
                again = measure(path, family, sockaddr)
                again.update(round=rnd, repeat_after_slow=True)
                rows.append(again)
                print(json.dumps(again), flush=True)
            time.sleep(1.0)
        rest = ROUND_EVERY - (time.monotonic() - start)
        if rest > 0 and rnd + 1 < ROUNDS:
            time.sleep(rest)
    summary = {}
    for path in paths:
        mine = [r for r in rows if r["path"] == path and not r.get("repeat_after_slow")]
        ok = [r["ttfb_ms"] for r in mine if "ttfb_ms" in r]
        summary[path] = {"n": len(mine), "errors": [r.get("error") for r in mine if "error" in r],
                         "ttfb_p50": statistics.median(ok) if ok else None,
                         "ttfb_max": max(ok) if ok else None, "over_20s": sum(1 for x in ok if x > 20000),
                         "ttfb_sorted_tail": sorted(ok)[-4:]}
    print("SUMMARY " + json.dumps(summary), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
