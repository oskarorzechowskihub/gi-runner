"""Diagnostyka jednorazowa: skąd odrzucenia DATE w us-federal-register (cykl 19 XII 16:07Z: 117 odrzuconych, 217 przyjętych).

To samo zapytanie co FederalRegisterDocuments.run (okno today_warsaw − 2 dni, order=newest, per_page=100, do 5 stron).
Wypisuje tylko liczby: daty publikacji, typy, ile wierszy bez daty i ile z datą późniejszą niż dziś w Warszawie.
Bez treści dokumentów, bez sekretów.
"""
import collections, json, sys, time, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

API = "https://www.federalregister.gov/api/v1/documents.json"
today = datetime.now(ZoneInfo("Europe/Warsaw")).date()
since = (today - timedelta(days=2)).isoformat()
params = [("per_page", "100"), ("order", "newest"), ("conditions[publication_date][gte]", since)] + \
         [("fields[]", f) for f in ("type", "document_number", "publication_date")]
url, pages = API + "?" + urllib.parse.urlencode(params), 0
dates, types, by_kind = collections.Counter(), collections.Counter(), collections.Counter()
missing = future = 0
print(json.dumps({"now_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"), "today_warsaw": today.isoformat(), "since": since}))
while url and pages < 5:
    request = urllib.request.Request(url, headers={"User-Agent": "gi-runner-diag/1", "Accept": "application/json"})
    started = time.monotonic()
    with urllib.request.urlopen(request, timeout=40) as response:
        data = json.loads(response.read())
    pages += 1
    rows = data.get("results") or []
    print(json.dumps({"page": pages, "rows": len(rows), "count": data.get("count"), "ms": round((time.monotonic() - started) * 1000)}))
    for row in rows:
        day, kind = row.get("publication_date"), row.get("type")
        dates[str(day)] += 1
        types[str(kind)] += 1
        if not day:
            missing += 1
        elif day > today.isoformat():
            future += 1
            by_kind[(day, str(kind))] += 1
    url = data.get("next_page_url")
    time.sleep(1)
print(json.dumps({"pages": pages, "more": bool(url), "publication_date": dict(sorted(dates.items())), "type": dict(types),
                  "missing_date": missing, "date_after_today_warsaw": future,
                  "future_by_date_type": {"%s|%s" % key: n for key, n in sorted(by_kind.items())}}, ensure_ascii=False))
