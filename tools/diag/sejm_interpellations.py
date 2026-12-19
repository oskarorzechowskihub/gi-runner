"""Jednorazowy pomiar (gałąź diagnostyczna, bez PR): przy jakim zapytaniu lista interpelacji odpowiada HTTP 500.

Pomiar 19 XII 22:00Z: modifiedSince=teraz-6 h, limit=50, offset=0, sort_by=lastModified → 500 z pustą treścią w 23 z 23
prób, podczas gdy głosowania, posiedzenia i procesy odpowiadały 200. Warianty rozdzielają: znacznik czasu, sort_by,
limit, pusty wynik. Tylko publiczne GET, bez sekretów."""
import json
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

API = "https://api.sejm.gov.pl/sejm/term10/interpellations"
WARSAW = timezone(timedelta(hours=1))   # grudzień: CET


def stamp(delta):
    return (datetime.now(timezone.utc) - delta).astimezone(WARSAW).strftime("%Y-%m-%dT%H:%M:%S")


def get(query):
    url = API + ("?" + query if query else "")
    request = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "gi-runner-diag/1"})
    t0 = time.monotonic()
    out = {"query": query}
    try:
        with urllib.request.urlopen(request, timeout=25) as response:
            body = response.read()
            out["status"] = response.status
    except urllib.error.HTTPError as error:
        body = error.read()
        out["status"] = error.code
    except Exception as error:
        out["error"] = type(error).__name__
        body = b""
    out["ms"] = round((time.monotonic() - t0) * 1000)
    out["bytes"] = len(body)
    try:
        data = json.loads(body) if body else None
        if isinstance(data, list):
            marks = [item.get("lastModified") for item in data if isinstance(item, dict)]
            out["items"] = len(data)
            out["first"] = marks[0] if marks else None
            out["last"] = marks[-1] if marks else None
        elif data is not None:
            out["json"] = str(data)[:200]
    except ValueError:
        out["text"] = body[:200].decode("utf-8", "replace")
    return out


def main():
    h6, d5, h30, m10 = stamp(timedelta(hours=6)), stamp(timedelta(days=5)), stamp(timedelta(hours=30)), \
        stamp(timedelta(minutes=10))
    variants = [
        "modifiedSince=%s&limit=50&offset=0&sort_by=lastModified" % quote(h6, safe=":"),
        "modifiedSince=%s&limit=50&offset=0" % quote(h6, safe=":"),
        "modifiedSince=%s&limit=50&offset=0&sort_by=lastModified" % quote(d5, safe=":"),
        "modifiedSince=%s&limit=50&offset=0" % quote(d5, safe=":"),
        "modifiedSince=%s&limit=50&offset=0&sort_by=lastModified" % quote(h30, safe=":"),
        "modifiedSince=%s&limit=50&offset=0&sort_by=lastModified" % quote(m10, safe=":"),
        "modifiedSince=2026-12-17T15:40:46&limit=50&offset=0&sort_by=lastModified",
        "modifiedSince=%s&limit=50&offset=0&sort_by=-lastModified" % quote(h6, safe=":"),
        "limit=5&offset=0&sort_by=lastModified",
        "limit=5&offset=0&sort_by=-lastModified",
        "limit=5",
    ]
    results = []
    for round_ in (1, 2):
        for query in variants:
            result = get(query)
            result["round"] = round_
            print(json.dumps(result, ensure_ascii=False), flush=True)
            results.append(result)
            time.sleep(1.5)
    newest = [r for r in results if r["query"] == "limit=5&offset=0&sort_by=-lastModified" and r.get("first")]
    if newest:
        mark = newest[0]["first"]
        for query in ("modifiedSince=%s&limit=50&offset=0&sort_by=lastModified" % quote(mark, safe=":"),
                      "modifiedSince=%s&limit=50&offset=0" % quote(mark, safe=":")):
            result = get(query)
            result["round"] = "newest-mark"
            print(json.dumps(result, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
