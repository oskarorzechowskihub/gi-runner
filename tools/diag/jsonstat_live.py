"""Jednorazowy pomiar (gałąź diagnostyczna, bez PR): czy nowy parser JSON-stat przyjmuje żywe odpowiedzi Eurostatu.

Uruchamia prawdziwe adaptery EurostatHicpEuroArea i EurostatEuCore (ten sam transport i te same zapytania co
produkcja) na pustym, tymczasowym magazynie i drukuje status, kod błędu i liczniki. Dodatkowo dla każdej odpowiedzi
JSON-stat: rozmiary wymiarów, zgodność indeksów kategorii z rozmiarem, największy klucz wartości wobec iloczynu.
Bez danych liczbowych w logu."""
import json, sys, tempfile
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from gi_sources import transport
from gi_sources.adapters.europe import EurostatEuCore, EurostatHicpEuroArea
from gi_sources.runner import run_source
from gi_sources.store import SourceStore

seen = []
real_sender = transport.https_sender

def recording_sender(url, headers, timeout_seconds, max_response_bytes, **kw):
    wire = real_sender(url, headers, timeout_seconds, max_response_bytes, **kw)
    try:
        data = json.loads(wire.body)
        ids, sizes = data.get("id"), data.get("size")
        dims = data.get("dimension") or {}
        index_ok = {d: sorted(((dims.get(d) or {}).get("category") or {}).get("index", {}).values()) == list(range(s))
                    for d, s in zip(ids or [], sizes or [])}
        values = data.get("value") or {}
        keys = [int(k) for k in values] if isinstance(values, dict) else list(range(len(values)))
        total = 1
        for s in sizes or []:
            total *= s
        seen.append({"url": url.split("?")[0][-60:], "status": wire.status, "id": ids, "size": sizes,
                     "index_matches_size": index_ok, "values": len(keys), "max_key": max(keys) if keys else None,
                     "cube": total, "value_type": type(values).__name__})
    except Exception as exc:  # noqa: BLE001 - pomiar
        seen.append({"url": url.split("?")[0][-60:], "status": wire.status, "parse": repr(exc)[:80]})
    return wire

with tempfile.TemporaryDirectory() as tmp:
    store = SourceStore(Path(tmp) / "s.sqlite3", data_nature="TEST_FIXTURE")
    for adapter in (EurostatHicpEuroArea(), EurostatEuCore()):
        result = run_source(store, adapter, trigger="manual", sender=recording_sender)
        run = dict(store.runs(adapter.source_id, 1)[0])
        print(json.dumps({"source": adapter.source_id, "status": result.status, "error_code": run["error_code"],
                          "error_detail": run["error_detail"], "records_seen": run["records_seen"],
                          "observations_new": run["observations_new"], "rejected": run["rejected"],
                          "requests": run["requests"]}, ensure_ascii=False))
    store.close()
for entry in seen:
    print(json.dumps(entry, ensure_ascii=False))
