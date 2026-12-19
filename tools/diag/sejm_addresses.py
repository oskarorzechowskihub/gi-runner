"""Jednorazowy pomiar (gałąź diagnostyczna, bez PR): adresy api.sejm.gov.pl i faza, w której zawisa zapytanie.

Pytanie: czy ponowienie po TIMEOUT trafia zawsze w ten sam adres (transport łączy się z pierwszym adresem z
getaddrinfo) i czy zawieszenie zależy od adresu, czy od zapytania. Mierzy osobno: połączenie TCP, TLS, pierwszy bajt
odpowiedzi, treść; wypisuje nagłówki pamięci podręcznej/pośrednika. Tylko publiczne GET, bez sekretów."""
import http.client
import json
import socket
import ssl
import time
from datetime import datetime, timedelta, timezone

HOST = "api.sejm.gov.pl"
TIMEOUT = 20.0
HEADERS = ("server", "via", "x-cache", "age", "cache-control", "x-served-by", "cf-cache-status", "x-backend",
           "x-forwarded-for", "set-cookie", "content-length", "date")


def paths():
    since = (datetime.now(timezone.utc) - timedelta(hours=6)).astimezone(timezone(timedelta(hours=1)))
    stamp = since.strftime("%Y-%m-%dT%H:%M:%S")
    return [
        "/sejm/term10/votings",
        "/sejm/term10/proceedings",
        "/sejm/term10/processes?modifiedSince=%s&limit=50&offset=0" % stamp,
        "/sejm/term10/interpellations?modifiedSince=%s&limit=50&offset=0&sort_by=lastModified" % stamp,
    ]


def probe(family, sockaddr, path):
    out = {"addr": sockaddr[0], "path": path.split("?")[0]}
    t0 = time.monotonic()
    sock = socket.socket(family, socket.SOCK_STREAM)
    sock.settimeout(TIMEOUT)
    phase = "connect"
    try:
        sock.connect(sockaddr)
        out["connect_ms"] = round((time.monotonic() - t0) * 1000)
        phase = "tls"
        ctx = ssl.create_default_context()
        t1 = time.monotonic()
        tls = ctx.wrap_socket(sock, server_hostname=HOST)
        out["tls_ms"] = round((time.monotonic() - t1) * 1000)
        conn = http.client.HTTPSConnection(HOST, 443, timeout=TIMEOUT, context=ctx)
        conn.sock = tls
        phase = "first_byte"
        t2 = time.monotonic()
        conn.request("GET", path, headers={"Accept": "application/json", "User-Agent": "gi-runner-diag/1",
                                           "Connection": "close"})
        resp = conn.getresponse()
        out["ttfb_ms"] = round((time.monotonic() - t2) * 1000)
        out["status"] = resp.status
        out["headers"] = {k.lower(): v[:80] for k, v in resp.getheaders() if k.lower() in HEADERS}
        phase = "body"
        t3 = time.monotonic()
        body = resp.read()
        out["body_ms"] = round((time.monotonic() - t3) * 1000)
        out["bytes"] = len(body)
        conn.close()
    except Exception as error:
        out["error"] = type(error).__name__
        out["phase"] = phase
    finally:
        try:
            sock.close()
        except Exception:
            pass
    out["total_ms"] = round((time.monotonic() - t0) * 1000)
    return out


def main():
    infos = socket.getaddrinfo(HOST, 443, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
    addrs = []
    for family, _k, _p, _c, sockaddr in infos:
        if (family, sockaddr[0]) not in [(f, s[0]) for f, s in addrs]:
            addrs.append((family, sockaddr))
    print(json.dumps({"getaddrinfo_order": [s[0] for _f, s in addrs]}))
    stats = {}
    started = time.monotonic()
    rnd = 0
    while time.monotonic() - started < 420:
        rnd += 1
        for path in paths():
            for family, sockaddr in addrs:
                result = probe(family, sockaddr, path)
                result["round"] = rnd
                result["at"] = datetime.now(timezone.utc).strftime("%H:%M:%SZ")
                print(json.dumps(result, ensure_ascii=False), flush=True)
                key = "%s %s" % (result["addr"], result["path"])
                entry = stats.setdefault(key, {"n": 0, "ok": 0, "errors": {}, "ttfb_max": 0})
                entry["n"] += 1
                if "error" in result:
                    entry["errors"][result["phase"]] = entry["errors"].get(result["phase"], 0) + 1
                else:
                    entry["ok"] += 1
                    entry["ttfb_max"] = max(entry["ttfb_max"], result.get("ttfb_ms", 0))
        time.sleep(15)
    print(json.dumps({"summary": stats}, ensure_ascii=False))


if __name__ == "__main__":
    main()
