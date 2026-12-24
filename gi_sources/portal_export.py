"""GI → portal: compact current-information file (contract gi-portal-current/1) for countries, topics, cases and the overview.

Only sources whose rights allow public projection (ALLOW) AND that an owner decision permits for public display (`permitted`,
GI-I10: tools/Build-CloudGiPackage.py takes it from the rights ledger, use public_display) are exported — NBP, anything
REVIEW_REQUIRED and every source without such a decision stay out, and without any permitted source there is no export. For every
series only the latest value and the one before it are exported (not the history), so the file stays small; the portal links to
the official source for more. Events and cases come from the newsroom feed (VERIFIED only); the overview and the events of a
country are limited (newsroom.portal_projection), and `window` of index.json gives the numbers before the limit: cases_total and
events_total (by country or area code). `legislation` lists the most recently changed Sejm processes (LEGISLATION_LIMIT); its
`total` is the number of all of them, and `closure_date` of an item the day the Sejm closed the process (null: it did not, or
the source does not say) — without it a process closed without a stated result would look like one in progress. Nothing is
published by this module: it writes one JSON file where the caller says (e.g. the private preview's public/gi/current.json).

    python -m gi_sources.portal_export --data-dir DIR --out public/gi/current --rights-ledger FILE --rights-ledger-sha256 SHA
        [--public-sources ID[,ID...]] [--date YYYY-MM-DD]
"""
from __future__ import annotations

import argparse
import json
import os
import re
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Collection, Mapping

from . import comparison
from .adapter import WARSAW, SourceAdapter
from .api import process_lifecycle
from .coverage import AREAS, country
from .lifecycle import CONTRACT as LIFECYCLE_CONTRACT
from .newsroom import build_feed, portal_projection, shown_time
from .runner import coverage, freshness
from .store import SourceStore, utc_text

CONTRACT = "gi-portal-current/1"
LEGISLATION_LIMIT = 40          # most recently changed Sejm processes in the portal file (index stays small)
_COUNTRY_FILE = re.compile(r"[A-Z0-9-]{2,10}")


def build_export(store: SourceStore, adapters: Mapping[str, SourceAdapter], *, now: datetime, permitted: Collection[str],
                 edition: date | None = None, since_at: datetime | None = None) -> dict[str, Any]:
    # GI-I10: the rights decide before anything is generated. Only a source with the code's public right (ALLOW) and an
    # owner decision for public display (`permitted`) feeds the export at all — the newsroom feed below is built from these
    # sources alone, so no record, case, link or series of another source reaches any part. No such source: no artifact.
    permitted = set(permitted)
    public = {sid: a for sid, a in adapters.items() if a.rights.public_projection == "ALLOW" and sid in permitted}
    if not public:
        raise ValueError("PUBLIC_RIGHTS_MISSING")
    sources = {}
    for sid, adapter in public.items():
        state = store.source_state(sid) or {}
        sources[sid] = {"title": adapter.title, "attribution": adapter.cite(state.get("last_success_at")), "terms_url": adapter.rights.terms_url,
                        "freshness": freshness(state, adapter, now), "last_success_at": state.get("last_success_at"),
                        "coverage": coverage(state), "last_full_success_at": state.get("last_full_success_at"),   # V51 GI-068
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
                 "change": comparison.change(comparison.rule(series["measure"], series["unit"]), latest[0]["value_text"],
                                             latest[1]["value_text"] if len(latest) > 1 else None,
                                             latest[0]["period"], latest[1]["period"] if len(latest) > 1 else None),
                 **({"change_unavailable_reason": reason} if len(latest) > 1 and (reason := comparison.not_comparable(
                     comparison.rule(series["measure"], series["unit"]), latest[0]["period"], latest[1]["period"])) else {}),
                 **comparison.publication(latest[0], **comparison.series_dates(
                     public.get(series["source_id"]), json.loads(series["metadata_json"] or "{}")))}
        if country(geo) != geo:
            target["regions"].setdefault(geo, []).append(entry)
        else:
            target["indicators"].append(entry)
    feed = build_feed(store, public, edition=edition or now.astimezone(WARSAW).date(), now=now, since_at=since_at)
    # Only NEW events dated inside the edition window reach the portal; updates of older records stay in the editors' plan.
    events = {e["canonical_id"]: e for e in feed["events"] if e["verification"]["status"].startswith("VERIFIED") and e["source_id"] in public
              and e["change_kind"] == "NEW"}
    public_cases = set()
    for case in feed["cases"]:
        if case["verification"] != "VERIFIED":
            continue
        if case["case_id"].startswith("gi-case:stat:"):
            public_cases.add(case["case_id"])
        elif any(item in events for item in case["items"]):
            anchor = store.record(case["anchor"])
            if anchor is None or anchor["source_id"] in public:
                public_cases.add(case["case_id"])
    # The limits and the totals count what this export may show. In the feed's own projection the lists were cut first and
    # filtered here afterwards, so a corrected record or a case left out above used up a place.
    projection = portal_projection([c for c in feed["cases"] if c["case_id"] in public_cases],
                                   [dict(e, geo=country(e["geo"])) if e.get("geo") else e for e in events.values()],
                                   feed["statistics"]["releases"])
    for geo, ids in projection["countries"].items():
        for item_id in ids:
            event = events.get(item_id)
            if event:
                countries.setdefault(geo, {"indicators": [], "regions": {}, "events": []})["events"].append(
                    {"id": item_id, "title": event["title"], "kind": event["event_kind"], "topic": event["topic"], "when": shown_time(event),
                     "fact": event["draft_sentence"], "url": event.get("official_url"), "source_id": event["source_id"],
                     "attribution": sources[event["source_id"]]["attribution"], "terms_url": sources[event["source_id"]]["terms_url"]})
    # Kept in `window`: readers accept no other top-level field of index.json and no additional field in a country file.
    window = {**feed["window"], "cases_total": projection["totals"]["overview"],
              "events_total": {geo: count["events"] for geo, count in projection["totals"]["countries"].items() if count["events"]}}
    legislation, processes = [], 0
    if "sejm-legislative-processes" in public:
        processes = store.count_records("sejm_process", where="source_id=?", params=("sejm-legislative-processes",))
        for row in store.records("sejm_process", order="COALESCE(source_updated_at, last_changed_at) DESC", limit=LEGISLATION_LIMIT):
            if row["source_id"] not in public:
                continue
            cycle = process_lifecycle(store, row, permitted=public.keys())
            for phase in cycle["phases"]:
                if phase["source_id"] not in public:
                    phase["source_id"] = None
            legislation.append({"id": row["canonical_id"], "number": row["payload"].get("number"), "title": row["title"],
                                "url": row["document_url"], "updated_at": row["source_updated_at"] or row["last_changed_at"],
                                "closure_date": row["payload"].get("closure_date"),
                                **{k: cycle[k] for k in ("current_phase", "current_label", "current_state", "current_date")},
                                "phases": [{k: p[k] for k in ("phase", "state", "date", "source_id")} for p in cycle["phases"]]})
    return {"contract": CONTRACT, "generated_at": utc_text(now), "edition_date": feed["edition_date"], "window": window, "plan_status": feed["plan_status"],
            "notice": "Dane z oficjalnych źródeł publicznych zebrane przez GI. Wartości jak opublikowane; okresy i źródła podane przy każdej liczbie.",
            "sources": sources, "overview": projection["overview"], "topics": projection["topics"],
            "legislation": {"contract": LIFECYCLE_CONTRACT, "total": processes, "items": legislation,
                            "rule": "Etapy z identyfikatorów Sejmu, wykazu RM i ELI; brak powiązania jest pokazany, nie zgadywany."},
            "countries": {k: v for k, v in sorted(countries.items()) if k not in AREAS},
            "areas": {k: v for k, v in sorted(countries.items()) if k in AREAS},
            "companies": projection["companies"], "companies_note": projection["companies_note"]}


def write_export(result: dict[str, Any], out: Path, *, generation: int | None = None) -> dict[str, Any]:
    """index.json + countries/<ISO>.json (one small file per page)."""
    if generation is not None and (type(generation) is not int or not 1 <= generation < 2**53):
        raise ValueError("Invalid public GI generation")
    generation_field = {} if generation is None else {"generation": generation}
    folder = out / "countries"
    folder.mkdir(parents=True, exist_ok=True)
    # A country code names a file: one that is not a plain code (upstream data) is refused, never written elsewhere.
    countries = {code: data for code, data in result["countries"].items() if isinstance(code, str) and _COUNTRY_FILE.fullmatch(code)}
    refused = sorted(str(code) for code in result["countries"] if code not in countries)
    index = {k: v for k, v in result.items() if k not in ("countries", "areas")} | generation_field
    index["countries_available"] = sorted(countries)
    index["areas"] = result["areas"]
    root = folder.resolve()
    targets = {code: folder / (code + ".json") for code in countries}
    for code, target in targets.items():                  # checked before anything is written
        if target.resolve().parent != root:
            raise ValueError("EXPORT_PATH_OUTSIDE_COUNTRIES:" + code)
    # V51 R11: każdy plik podmieniany w całości, index.json na końcu. Przerwany zapis nie zostawia uciętego pliku ani indeksu
    # z krajem, którego pliku jeszcze nie ma; kraje z innej generacji niż indeks odbiorca poznaje po generated_at w pliku kraju.
    sizes = []
    for code, data in countries.items():
        text = _dump({"contract": CONTRACT, "generated_at": result["generated_at"], "country": code, **generation_field, **data})
        _replace(targets[code], text)
        sizes.append(len(text.encode("utf-8")))
    _replace(out / "index.json", _dump(index))
    return {"index_bytes": len(_dump(index).encode("utf-8")), "countries": len(sizes),
            "largest_country_bytes": max(sizes or [0]), "overview": len(result["overview"]),
            "sources": len(result["sources"])} | generation_field | ({"countries_refused": refused} if refused else {})


def _replace(target: Path, text: str) -> None:
    staged = target.with_name("." + target.name + ".tmp")
    try:
        staged.write_text(text, encoding="utf-8")
        os.replace(staged, target)
    finally:
        staged.unlink(missing_ok=True)


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def main(argv: list[str] | None = None) -> int:
    from .registry import build_adapters, store_path
    parser = argparse.ArgumentParser(prog="gi_sources.portal_export")
    parser.add_argument("--data-dir")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--date", type=date.fromisoformat)
    parser.add_argument("--since", type=datetime.fromisoformat, help="ISO timestamp with timezone of an explicit other window start; default the planned window (D-1 20:45, D 20:45]")
    parser.add_argument("--v2-out", type=Path, help="also write gi-portal-current/2 (superset of v1) as <dir>/current.json; v1 stays unchanged")
    parser.add_argument("--relations", type=Path, help="gi-relations/1 JSON list (record ↔ newspaper article with evidence)")
    parser.add_argument("--public-revision", action="append", default=[], help="edition revision YYYY-MM-DD/rN that is public (repeatable)")
    parser.add_argument("--rights-ledger", type=Path, required=True)
    parser.add_argument("--rights-ledger-sha256", required=True)
    parser.add_argument("--public-sources", help="Optional subset of sources with a public_display decision")
    args = parser.parse_args(argv)
    from tools.gi_source_rights import load_ledger, public_permitted
    ledger = load_ledger(args.rights_ledger.read_bytes(), args.rights_ledger_sha256)
    now = datetime.now(timezone.utc)
    today = now.astimezone(WARSAW).date()
    adapters = build_adapters()
    permitted = public_permitted(adapters, None, ledger, args.date or today, build_day=today)
    if args.public_sources is not None:
        permitted &= {part.strip() for part in args.public_sources.split(",") if part.strip()}
    if not permitted:
        parser.error("PUBLIC_RIGHTS_MISSING")
    store = SourceStore(store_path(args.data_dir), readonly=True)
    try:
        result = build_export(store, adapters, now=now, permitted=permitted, edition=args.date, since_at=args.since)
        relations, relation_error = [], None
        if args.v2_out and args.relations:
            from .portal_contract_v2 import validate_relations
            try:
                raw_links = json.loads(args.relations.read_text(encoding="utf-8"))
                if not isinstance(raw_links, list):
                    raise ValueError("Oczekiwano listy gi-relations/1")
                # A public article can still cite a GI record from a source without a display decision.
                for link in validate_relations(raw_links, set(args.public_revision)):
                    record = store.record(link["gi_id"])
                    if record and record["source_id"] in permitted:
                        relations.append(link)
            except (OSError, ValueError) as error:
                relation_error = str(error) if isinstance(error, ValueError) else "RELATIONS_UNAVAILABLE"
    finally:
        store.close()
    if args.v2_out:
        args.v2_out.mkdir(parents=True, exist_ok=True)
        target = args.v2_out / "current.json"
        # This is the app's local export, not the runner's shared KV promotion.
        # Withhold old v2 before updating v1, including interruption/failure cases.
        target.unlink(missing_ok=True)
    summary = write_export(result, args.out)
    if args.v2_out:
        from .portal_contract_v2 import upgrade
        try:
            if relation_error is not None:
                raise ValueError(relation_error)
            v2 = upgrade(json.loads((args.out / "index.json").read_bytes()), relations=relations, public_revisions=set(args.public_revision))
        except ValueError as error:
            # v1 tej generacji jest już zapisane. Starsze v2 nie może przy nim zostać (odbiorca wybrałby je zamiast nowszego v1),
            # więc znika: odbiorca czyta v1, a odmowa jest widoczna w podsumowaniu.
            target.unlink(missing_ok=True)
            summary["v2"] = {"status": "REFUSED", "reason": str(error)[:200]}
        else:
            staged = args.v2_out / ".current.json.tmp"       # odbiorca widzi stary albo nowy plik, nigdy połowę
            try:
                staged.write_text(_dump(v2), encoding="utf-8")
                os.replace(staged, target)
            finally:
                staged.unlink(missing_ok=True)
            summary["v2"] = {"status": "WRITTEN", "relations_public": len(v2["relations"]["items"]), "valid_until": v2["valid_until"]}
    print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    import sys
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")      # zachodnia strona kodowa Windows nie ma polskich liter
    raise SystemExit(main())
