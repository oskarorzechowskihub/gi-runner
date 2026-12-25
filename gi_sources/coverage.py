"""Coverage matrix country × domain × source, computed from what the store ACTUALLY holds (not from the catalog).

A source counts for a country only if the store has data for it: series with that geo (statistical sources) or, for record
sources without per-record geography (Polish parliament, legal acts, government agenda), records from that source with the
source's fixed jurisdiction. Freshness comes from the runner's own rule. Usage:
    python -m gi_sources.coverage --data-dir DIR --out coverage.json
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .adapter import WARSAW
from .registry import build_adapters, store_path
from .runner import freshness
from .store import SourceStore, replaces_database

# Fixed jurisdiction of record sources (no per-record geography in the store).
# Statistical areas that are not countries: shown in the matrix, never counted as countries.
AREAS = {"EU", "EA", "EA19", "EA20", "EA21", "U2", "EU27_2020", "WLD"}
# Non-sovereign territories that appear as separate economies (World Bank list); counted apart from states.
TERRITORIES = {"AS", "AW", "BM", "VG", "KY", "CW", "FO", "PF", "GI", "GL", "GU", "HK", "IM", "JG", "MO", "MP", "NC", "PR", "SX", "MF", "TC",
               "VI", "PS", "XK"}
# Record types that are current events (not reference registers); counted for "current events" coverage.
EVENT_RECORD_TYPES = ("sejm_voting", "sejm_process", "sejm_print", "legal_act", "government_project", "sejm_interpellation",
                      "press_release", "eu_press_release", "gov_press_release", "us_federal_register", "earthquake", "worldbank_project_approval",
                      "fcdo_advice_update")
RECORD_JURISDICTION = {"sejm-": "PL", "eli-": "PL", "rm-": "PL", "gov-": "PL"}
DOMAIN_LABELS = {"economy": "gospodarka", "health": "zdrowie", "companies": "spółki", "legislation": "prawo", "politics": "polityka", "statistics": "statystyka",
                 "energy": "energetyka", "transport": "transport", "science": "nauka",
                 "finance": "finanse", "government": "rząd", "parliament": "parlament", "demography": "demografia",
                 "poland-regions": "województwa PL", "hazards": "zagrożenia naturalne", "development-projects": "projekty rozwojowe",
                 "finance-institutions": "komunikaty instytucji finansowych", "public-finance": "finanse publiczne", "eu-institutions": "instytucje UE", "governments": "rządy"}


def country(geo: str) -> str:
    """ISO 3166-2 subdivision (PL-12) → its country (PL); country codes and areas (EA) unchanged."""
    head, _, tail = geo.partition("-")
    return head if tail and len(head) == 2 and head.isalpha() else geo


def jurisdiction(source_id: str) -> str | None:
    return next((geo for prefix, geo in RECORD_JURISDICTION.items() if source_id.startswith(prefix)), None)


def coverage_matrix(store: SourceStore, now: datetime | None = None, adapters: dict[str, Any] | None = None) -> dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    adapters = adapters if adapters is not None else build_adapters()
    db = store.db
    sources, matrix, regions = [], {}, {}
    kinds: dict[str, set[str]] = {}                                 # geo → {"statistics", "events"}
    recent_events: dict[str, int] = {}                              # geo → event records dated within 7 days
    future_events: dict[str, int] = {}                              # geo → event records dated after the report (planned/misdated)
    # GI-I28: the 7 days are (now − 7 d, now], both bounds. A timestamp is compared as such; a source's bare date by the
    # Warsaw calendar day (the day of the lower bound counts, a day after today does not).
    week_ago = (now - timedelta(days=7)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    until = now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    first_day = (now - timedelta(days=7)).astimezone(WARSAW).date().isoformat()
    today = now.astimezone(WARSAW).date().isoformat()
    for source_id, adapter in adapters.items():
        state = store.source_state(source_id)
        raw = {row[0] for row in db.execute(
            "SELECT DISTINCT s.geo FROM series s WHERE s.source_id = ? AND EXISTS (SELECT 1 FROM observations o WHERE o.series_id = s.series_id)",
            (source_id,)) if row[0]}
        geos = {country(geo) for geo in raw}                       # PL-12 (ISO 3166-2 voivodeship) counts for PL
        subdivisions = sorted(geo for geo in raw if country(geo) != geo)
        records = db.execute("SELECT COUNT(*) FROM records WHERE source_id = ?", (source_id,)).fetchone()[0]
        observations = db.execute("SELECT COUNT(*) FROM observations o JOIN series s ON s.series_id = o.series_id WHERE s.source_id = ?",
                                  (source_id,)).fetchone()[0]
        # GI-I40: katalog, historia i aktualna liczba osobno. Aktualna = bieżąca rewizja z wartością liczbową (zero też);
        # „..” w bieżącej rewizji to brak aktualnej liczby, choć starsza rewizja zostaje w historii.
        series_count, series_with_observations, series_with_current_value = db.execute(
            "SELECT COUNT(*), SUM(EXISTS (SELECT 1 FROM observations o WHERE o.series_id = s.series_id)), "
            "SUM(EXISTS (SELECT 1 FROM observations o WHERE o.series_id = s.series_id AND o.is_current = 1 AND o.value IS NOT NULL)) "
            "FROM series s WHERE s.source_id = ?", (source_id,)).fetchone()
        current_geos = {country(row[0]) for row in db.execute(
            "SELECT DISTINCT s.geo FROM series s WHERE s.source_id = ? AND EXISTS (SELECT 1 FROM observations o WHERE o.series_id = s.series_id "
            "AND o.is_current = 1 AND o.value IS NOT NULL)", (source_id,)) if row[0]}
        if records and jurisdiction(source_id):
            geos.add(jurisdiction(source_id))
        # Global record sources (e.g. earthquakes) carry their own ISO country in payload.geo; unknown stays unknown.
        geos |= {row[0] for row in db.execute("SELECT DISTINCT json_extract(payload_json, '$.geo') FROM records WHERE source_id = ? "
                                               "AND json_extract(payload_json, '$.geo') IS NOT NULL", (source_id,))}
        domain = getattr(adapter, "domain", None) or "other"
        rights = adapter.rights.public_projection
        status = freshness(state, adapter, now)
        sources.append({"source_id": source_id, "title": adapter.title, "domain": domain, "rights": rights,
                        "public": rights == "ALLOW", "key_required": False, "paid": False,
                        "interval_hours": round(adapter.schedule.interval_seconds / 3600, 1), "freshness": status,
                        "last_success_at": (state or {}).get("last_success_at"), "last_status": (state or {}).get("last_status"),
                        "countries": len(geos), "subdivisions": len(subdivisions), "records": records, "observations": observations,
                        "series": series_count, "series_with_observations": series_with_observations or 0,
                        "series_with_current_value": series_with_current_value or 0})
        for geo in subdivisions:
            regions.setdefault(country(geo), {}).setdefault(geo, []).append(source_id)
        for geo in geos:
            matrix.setdefault(geo, {}).setdefault(domain, []).append(source_id)
        for geo in {country(g) for g in raw}:
            kinds.setdefault(geo, set()).add("statistics")
        for geo in current_geos:
            kinds.setdefault(geo, set()).add("current_statistics")
        marks = ",".join("?" * len(EVENT_RECORD_TYPES))
        for geo, recent, future in db.execute(
                "SELECT g, SUM(CASE WHEN length(t) <= 10 THEN t >= ? AND t <= ? ELSE t >= ? AND t <= ? END), "
                "SUM(CASE WHEN length(t) <= 10 THEN t > ? ELSE t > ? END) "
                "FROM (SELECT COALESCE(json_extract(payload_json, '$.geo'), ?) AS g, COALESCE(published_at, occurred_at) AS t "
                "FROM records WHERE source_id = ? AND record_type IN (%s) AND COALESCE(published_at, occurred_at) IS NOT NULL) "
                "GROUP BY g" % marks,
                (first_day, today, week_ago, until, today, until, jurisdiction(source_id), source_id, *EVENT_RECORD_TYPES)):
            if not geo:
                continue
            if recent:
                kinds.setdefault(geo, set()).add("events")
                recent_events[geo] = recent_events.get(geo, 0) + recent
            if future:
                future_events[geo] = future_events.get(geo, 0) + future
    working = [s for s in sources if s["records"] or s["observations"]]
    return {
        "schema": "gi-coverage-matrix/1", "generated_at": now.isoformat(timespec="seconds"),
        "summary": {"sources_registered": len(sources), "sources_with_data": len(working),
                    "sources_fresh": sum(1 for s in sources if s["freshness"] == "FRESH"),
                    "countries_with_any_data": sum(1 for geo in matrix if geo not in AREAS),
                    "countries_with_two_or_more_domains": sum(1 for geo, d in matrix.items() if geo not in AREAS and len(d) >= 2),
                    "areas_with_data": sorted(geo for geo in matrix if geo in AREAS),
                    "states_with_data": sum(1 for geo in matrix if geo not in AREAS and geo not in TERRITORIES),
                    "territories_with_data": sorted(geo for geo in matrix if geo in TERRITORIES),
                    "regions_with_data": sum(len(v) for v in regions.values()),
                    "countries_with_statistics": sum(1 for geo, k in kinds.items() if "statistics" in k and geo not in AREAS),
                    "countries_with_current_statistics": sum(1 for geo, k in kinds.items() if "current_statistics" in k and geo not in AREAS),
                    "sources_with_current_values": sum(1 for s in sources if s["series_with_current_value"]),
                    "series_in_catalog": sum(s["series"] for s in sources),
                    "series_with_observations": sum(s["series_with_observations"] for s in sources),
                    "series_with_current_value": sum(s["series_with_current_value"] for s in sources),
                    "countries_with_current_events_7d": sorted(geo for geo, k in kinds.items() if "events" in k and geo not in AREAS),
                    "note": "Dane statystyczne (np. PKB) nie oznaczają monitorowania bieżących wydarzeń w danym kraju. "
                            "countries_with_statistics liczy kraje z jakąkolwiek obserwacją (także historyczną lub „..”); "
                            "countries_with_current_statistics — kraje z aktualną liczbą (bieżąca rewizja, zero też jest wartością).",
                    "domains": sorted({s["domain"] for s in working})},
        "sources": sources,
        "matrix": {geo: {DOMAIN_LABELS.get(k, k): sorted(v) for k, v in sorted(domains.items())} for geo, domains in sorted(matrix.items())},
        "subdivisions": {geo: {sub: sorted(v) for sub, v in sorted(subs.items())} for geo, subs in sorted(regions.items())},
        "data_kinds": {geo: sorted(k) for geo, k in sorted(kinds.items())},
        "recent_events_7d": dict(sorted(recent_events.items())),
        "future_dated_events": dict(sorted(future_events.items())),   # GI-I28: planned or misdated, never counted as recent
        "gaps": {"sources_without_data": [s["source_id"] for s in sources if not (s["records"] or s["observations"])],
                 "sources_without_current_values": [s["source_id"] for s in sources if s["series_with_observations"] and not s["series_with_current_value"]],
                 "not_public": [s["source_id"] for s in sources if not s["public"]],
                 "stale_or_failing": [s["source_id"] for s in sources if s["freshness"] not in ("FRESH",) and (s["records"] or s["observations"])]},
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="gi_sources.coverage")
    parser.add_argument("--data-dir")
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    if replaces_database(args.out, store_path(args.data_dir)):
        parser.error("--out would replace a SQLite database, its side file or a file that cannot be read to check it")
    store = SourceStore(store_path(args.data_dir))
    try:
        result = coverage_matrix(store)
    finally:
        store.close()
    Path(args.out).write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps(result["summary"], ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
