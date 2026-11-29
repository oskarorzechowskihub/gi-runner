"""GI → portal: compact current-information file (contract gi-portal-current/1) for countries, topics, cases and the overview.

Only sources whose rights allow public projection (ALLOW) are exported — NBP and anything REVIEW_REQUIRED stay out. For every
series only the latest value and the one before it are exported (not the history), so the file stays small; the portal links to
the official source for more. Events and cases come from the newsroom feed (VERIFIED only). Nothing is published by this
module: it writes one JSON file where the caller says (e.g. the private preview's public/gi/current.json).

    python -m gi_sources.portal_export --data-dir DIR --out public/gi/current [--date YYYY-MM-DD]
"""
from __future__ import annotations

import argparse
import json
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from . import comparison
from .adapter import WARSAW, SourceAdapter
from .api import process_lifecycle
from .coverage import AREAS, country
from .lifecycle import CONTRACT as LIFECYCLE_CONTRACT
from .newsroom import build_feed, event_time
from .runner import freshness
from .store import SourceStore, utc_text

CONTRACT = "gi-portal-current/1"
LEGISLATION_LIMIT = 40          # most recently changed Sejm processes in the portal file (index stays small)


def build_export(store: SourceStore, adapters: Mapping[str, SourceAdapter], *, now: datetime, edition: date | None = None,
                 since_at: datetime | None = None) -> dict[str, Any]:
    public = {sid: a for sid, a in adapters.items() if a.rights.public_projection == "ALLOW"}
    sources = {}
    for sid, adapter in public.items():
        state = store.source_state(sid) or {}
        sources[sid] = {"title": adapter.title, "attribution": adapter.rights.attribution, "terms_url": adapter.rights.terms_url,
                        "freshness": freshness(state, adapter, now), "last_success_at": state.get("last_success_at"),
                        "last_run_id": state.get("last_run_id"), "last_status": state.get("last_status")}
    countries: dict[str, dict[str, Any]] = {}
    marks = ",".join("?" * len(public)) or "''"
    for series in store.db.execute("SELECT * FROM series WHERE source_id IN (%s) ORDER BY series_id" % marks, tuple(public)):
        latest = store.latest_observations(series["series_id"], 2)
        if not latest:
            continue
        geo = series["geo"]
        target = countries.setdefault(country(geo), {"indicators": [], "regions": {}, "events": []})
        entry = {"series_id": series["series_id"], "name": series["name"], "unit": series["unit"], "frequency": series["frequency"],
                 "measure": series["measure"], "period": latest[0]["period"], "value": latest[0]["value_text"], "flag": latest[0]["status_flag"],
                 "previous_period": latest[1]["period"] if len(latest) > 1 else None,
                 "previous_value": latest[1]["value_text"] if len(latest) > 1 else None,
                 "source_id": series["source_id"], "source_url": json.loads(series["metadata_json"] or "{}").get("human_url") or series["source_url"],
                 "attribution": sources[series["source_id"]]["attribution"], "terms_url": sources[series["source_id"]]["terms_url"],
                 # gi-series-comparison/1: how to read the value, revision and whether the source states a publication date
                 "revision": latest[0]["revision"], "period_start": latest[0]["period_start"], "period_end": latest[0]["period_end"],
                 "run_id": latest[0].get("run_id"), "comparison": comparison.rule(series["measure"], series["unit"]),
                 "change": comparison.change(comparison.rule(series["measure"], series["unit"]), latest[0]["value"],
                                             latest[1]["value"] if len(latest) > 1 else None),
                 **comparison.publication(latest[0])}
        if country(geo) != geo:
            target["regions"].setdefault(geo, []).append(entry)
        else:
            target["indicators"].append(entry)
    feed = build_feed(store, adapters, edition=edition or now.astimezone(WARSAW).date(), now=now, since_at=since_at)
    projection = feed["portal_projection"]
    # Only NEW events dated inside the edition window reach the portal; updates of older records stay in the editors' plan.
    events = {e["canonical_id"]: e for e in feed["events"] if e["verification"]["status"].startswith("VERIFIED") and e["source_id"] in public
              and e["change_kind"] == "NEW"}
    for geo, ids in projection["countries"].items():
        for item_id in ids:
            event = events.get(item_id)
            if event:
                countries.setdefault(country(geo), {"indicators": [], "regions": {}, "events": []})["events"].append(
                    {"id": item_id, "title": event["title"], "kind": event["event_kind"], "topic": event["topic"], "when": event_time(event),
                     "fact": event["draft_sentence"], "url": event.get("official_url"), "source_id": event["source_id"],
                     "attribution": sources[event["source_id"]]["attribution"]})
    new_cases = {"gi-case:" + e["canonical_id"] for e in events.values()} | {c["case_id"] for c in feed["cases"] if c["case_id"].startswith("gi-case:stat:")}
    linked = {c["case_id"] for c in feed["cases"] if any(i in events for i in c["items"])}
    projection = {**projection, "overview": [o for o in projection["overview"] if o["case_id"] in new_cases | linked]}
    legislation = []
    if "sejm-legislative-processes" in public:
        for row in store.records("sejm_process", order="COALESCE(source_updated_at, last_changed_at) DESC", limit=LEGISLATION_LIMIT):
            cycle = process_lifecycle(store, row)
            legislation.append({"id": row["canonical_id"], "number": row["payload"].get("number"), "title": row["title"],
                                "url": row["document_url"], "updated_at": row["source_updated_at"] or row["last_changed_at"],
                                **{k: cycle[k] for k in ("current_phase", "current_label", "current_state", "current_date")},
                                "phases": [{k: p[k] for k in ("phase", "state", "date", "source_id")} for p in cycle["phases"]]})
    return {"contract": CONTRACT, "generated_at": utc_text(now), "edition_date": feed["edition_date"], "window": feed["window"], "plan_status": feed["plan_status"],
            "notice": "Dane z oficjalnych źródeł publicznych zebrane przez GI. Wartości jak opublikowane; okresy i źródła podane przy każdej liczbie.",
            "sources": sources, "overview": projection["overview"], "topics": projection["topics"],
            "legislation": {"contract": LIFECYCLE_CONTRACT, "items": legislation,
                            "rule": "Etapy z identyfikatorów Sejmu, wykazu RM i ELI; brak powiązania jest pokazany, nie zgadywany."},
            "countries": {k: v for k, v in sorted(countries.items()) if k not in AREAS},
            "areas": {k: v for k, v in sorted(countries.items()) if k in AREAS},
            "companies": projection["companies"], "companies_note": projection["companies_note"]}


def main(argv: list[str] | None = None) -> int:
    from .registry import build_adapters, store_path
    parser = argparse.ArgumentParser(prog="gi_sources.portal_export")
    parser.add_argument("--data-dir")
    parser.add_argument("--out", required=True)
    parser.add_argument("--date")
    parser.add_argument("--since", help="ISO timestamp with timezone of the previous edition cutoff")
    args = parser.parse_args(argv)
    since_at = datetime.fromisoformat(args.since.replace("Z", "+00:00")) if args.since else None
    store = SourceStore(store_path(args.data_dir), readonly=True)
    try:
        result = build_export(store, build_adapters(), now=datetime.now(timezone.utc), edition=date.fromisoformat(args.date) if args.date else None, since_at=since_at)
    finally:
        store.close()
    out = Path(args.out)                                     # directory: index.json + countries/<ISO>.json (one small file per page)
    (out / "countries").mkdir(parents=True, exist_ok=True)
    index = {k: v for k, v in result.items() if k not in ("countries", "areas")}
    index["countries_available"] = sorted(result["countries"])
    index["areas"] = result["areas"]
    dump = lambda value: json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    (out / "index.json").write_text(dump(index), encoding="utf-8")
    sizes = []
    for code, data in result["countries"].items():
        text = dump({"contract": CONTRACT, "generated_at": result["generated_at"], "country": code, **data})
        (out / "countries" / (code + ".json")).write_text(text, encoding="utf-8")
        sizes.append(len(text.encode("utf-8")))
    print(json.dumps({"index_bytes": len(dump(index).encode("utf-8")), "countries": len(sizes), "largest_country_bytes": max(sizes or [0]),
                      "overview": len(result["overview"]), "sources": len(result["sources"])}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
