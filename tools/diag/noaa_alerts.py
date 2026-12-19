"""Diagnostyka jednorazowa: skąd odrzucenia w noaa-swpc-geomagnetic (cykl 19 XII 16:22Z: rejected 3 przy seen 4,
NOAA_ALERT_CONFLICT ×2, NOAA_ALERT_ID_OR_SCALE ×1).

To samo zapytanie i te same wyrażenia co NoaaSpaceWeather.run (moduł importowany z repozytorium, nie kopiowany).
Dla wierszy, które adapter bierze pod uwagę (A20F / K05A–K09A, ostatnie 21 dni), wypisuje: wynik adaptera, tożsamość,
skalę, skrót treści, etykiety linii (tekst przed „:”), a dla wierszy odrzuconych także linie nagłówkowe komunikatu
(kod, numer, WATCH/CANCEL/ALERT/EXTENDED/NOAA Scale — dane publiczne NOAA, bez pozostałej treści). Bez sekretów.
"""
import collections, hashlib, json, os, sys, time, urllib.request
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from gi_sources.adapters import noaa_space_weather as m  # noqa: E402
from gi_sources.store import utc_text  # noqa: E402

HEAD = ("CORRECTED", "CORRECTION", "Cancel Serial Number", "Original Issue Time", "Cancelled Level", "Dec ", "Jan ", "Space Weather Message Code", "Serial Number", "Issue Time", "WATCH", "CANCEL", "ALERT", "EXTENDED", "WARNING",
        "SUMMARY", "NOAA Scale", "Highest Storm Level", "THIS SUPERSEDES", "This watch is superseded")


def labels(message):
    return [line.split(":", 1)[0].strip()[:40] for line in message.splitlines() if line.strip()][:14]


def header_lines(message):
    return [line.strip()[:110] for line in message.splitlines() if line.strip().upper().startswith(tuple(h.upper() for h in HEAD))][:16]


request = urllib.request.Request(m.FEED, headers={"User-Agent": "gi-runner-diag/1", "Accept": "application/json"})
started = time.monotonic()
with urllib.request.urlopen(request, timeout=15) as response:
    body = response.read()
rows = json.loads(body)
now = datetime.now(timezone.utc)
print(json.dumps({"now_utc": now.isoformat(timespec="seconds"), "rows": len(rows), "bytes": len(body),
                  "ms": round((time.monotonic() - started) * 1000),
                  "products": dict(collections.Counter(str(r.get("product_id")) for r in rows).most_common())}))
by_identity = collections.defaultdict(list)
for index, row in enumerate(rows):
    product = row.get("product_id")
    if not isinstance(product, str) or not m.re.fullmatch(r"A20F|K0[5-9]A", product):
        continue
    message, issued = row.get("message"), row.get("issue_datetime")
    item = {"i": index, "product": product, "issued": issued}
    if not isinstance(message, str) or not isinstance(issued, str):
        item["outcome"] = "NOAA_ALERT_FIELDS"
        print(json.dumps(item, ensure_ascii=False))
        continue
    moment = datetime.fromisoformat(issued).replace(tzinfo=timezone.utc)
    if moment < now - timedelta(days=21):
        continue
    watch = product == "A20F"
    identity = m.IDENTITY.search(message)
    scale = (m.WATCH if watch else m.OBSERVED).search(message)
    expected = "WATA20" if watch else "ALT" + product[:3]
    item.update({"identity": [identity[1], identity[2]] if identity else None, "expected_code": expected,
                 "scale": scale[1] if scale else None, "occurred_at": utc_text(moment),
                 "sha": hashlib.sha256(message.encode()).hexdigest()[:12], "labels": labels(message)})
    if not identity or identity[1] != expected or not scale:
        item["outcome"] = "NOAA_ALERT_ID_OR_SCALE"
        item["why"] = "no_identity" if not identity else ("code_mismatch" if identity[1] != expected else "no_scale")
        item["header"] = header_lines(message)
    else:
        item["outcome"] = "CANDIDATE"
        by_identity[identity[1] + ":" + identity[2]].append(item)
    print(json.dumps(item, ensure_ascii=False))
for identifier, items in by_identity.items():
    if len(items) < 2:
        continue
    distinct = {(x["occurred_at"], x["scale"]) for x in items}
    report = {"identity": identifier, "rows": [x["i"] for x in items], "distinct_records": len(distinct),
              "record_fields": sorted(distinct), "shas": [x["sha"] for x in items]}
    if len(distinct) > 1:
        messages = [rows[x["i"]]["message"].splitlines() for x in items]
        first = messages[0]
        report["diff_labels"] = [sorted({line.split(":", 1)[0].strip()[:40] for line in set(other) ^ set(first) if line.strip()})
                                 for other in messages[1:]]
        report["headers"] = [header_lines(rows[x["i"]]["message"]) for x in items]
        report["line_counts"] = [len(rows[x["i"]]["message"].splitlines()) for x in items]
        report["corrected_lines"] = [[(n, line[:110]) for n, line in enumerate(rows[x["i"]]["message"].splitlines()) if "CORRECT" in line.upper()] for x in items]
    print(json.dumps({"same_identity": report}, ensure_ascii=False))
