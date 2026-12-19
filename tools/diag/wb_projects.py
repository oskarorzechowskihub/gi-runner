"""Diagnostyka jednorazowa: odrzucenia SINGLE_ECONOMY_REQUIRED w worldbank-projects (cykl 19 XII 16:52Z: 6 przy 47).

To samo zapytanie co WorldBankProjects.run (moduł importowany z repozytorium; 2 strony po 120, okno 30 dni od dziś
w Warszawie). Dla projektów z oknem, które adapter odrzuca kodem SINGLE_ECONOMY_REQUIRED, wypisuje: id, datę zatwierdzenia,
countrycode (surowo), regionname i początek nazwy (dane publiczne Banku Światowego, CC BY 4.0). Bez sekretów.
"""
import collections, json, os, re, sys, time, urllib.request
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from gi_sources.adapters import worldbank_projects as m  # noqa: E402

today = datetime.now(ZoneInfo("Europe/Warsaw")).date()
first = today - timedelta(days=30)
kinds = collections.Counter()
print(json.dumps({"now_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"), "today_warsaw": today.isoformat(), "first": first.isoformat()}))
for offset in (0, m.PAGE_SIZE):
    url = m.API + "?" + urlencode({"format": "json", "rows": m.PAGE_SIZE, "os": offset, "status_exact": "Active^Closed",
                                   "sort": "boardapprovaldate", "order": "desc",
                                   "fl": "id,boardapprovaldate,status,project_name,countrycode,regionname"})
    request = urllib.request.Request(url, headers={"User-Agent": "gi-runner-diag/1", "Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=20) as response:
        data = json.loads(response.read())
    projects = data.get("projects") or {}
    oldest = today
    for key, item in projects.items():
        approved = m.approval_date(item.get("boardapprovaldate"))
        if not approved or approved > today or item.get("status") not in m.APPROVED_STATES:
            continue
        oldest = min(oldest, approved)
        if approved < first:
            continue
        codes = item.get("countrycode")
        single = isinstance(codes, list) and len(codes) == 1 and isinstance(codes[0], str) and re.fullmatch(r"[A-Z]{2}", codes[0])
        if single:
            kinds["single"] += 1
            continue
        shape = "list%d" % len(codes) if isinstance(codes, list) else type(codes).__name__
        kinds[shape] += 1
        print(json.dumps({"id": key, "approved": approved.isoformat(), "countrycode": codes, "regionname": item.get("regionname"),
                          "name": str(item.get("project_name") or "")[:90]}, ensure_ascii=False))
    print(json.dumps({"page_offset": offset, "rows": len(projects), "oldest": oldest.isoformat()}))
    if len(projects) < m.PAGE_SIZE or oldest < first:
        break
    time.sleep(1.5)
print(json.dumps({"kinds": dict(kinds)}))
