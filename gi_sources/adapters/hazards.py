"""Natural hazards: EMSC felt earthquakes (last 72 h), with cross-catalogue de-duplication.

Rights and access (checked live 2026-11-25):
* EMSC terms (https://www.seismicportal.eu/terms.html): datasets and products from EMSC data services are CC BY 4.0 (commercial
  use allowed with attribution); bulk copying or mirroring the databases needs prior written permission.
* robots.txt of www.seismicportal.eu DISALLOWS /fdsnws/event/1/query for every agent — that API is therefore NOT used.
* The felt-earthquakes feed https://www.emsc-csem.org/Tools/api/felt/felt_quakes.geojson.php is linked from the EMSC home page,
  is allowed by www.emsc-csem.org/robots.txt, is served with Cache-Control max-age=300 and holds only the last 72 hours —
  a small current feed, not a bulk copy. One request per run, every 15 minutes. EMSC event images are not stored.

ACCESS BLOCKED (2026-11-25): www.emsc-csem.org answers every non-browser User-Agent — including GI's honest one — with a 302 to
the HTML mobile site m.emsc.eu; the JSON is served only to browser-like clients. GI does not disguise itself, so this adapter is
NOT in the schedule (registry) until EMSC allows identified clients or the owner obtains access; code and tests stay ready.

De-duplication: an EMSC event keeps its own record (EMSC evid; a later magnitude/depth change becomes a REVISION, never a new
event). After storing, it is linked SAME_EVENT_AS to an earthquake record of ANY OTHER seismological source in the store when
origin times differ by ≤ 30 s, epicentres by ≤ 100 km and magnitudes by ≤ 1.0 — so a quake reported by EMSC and GEOFON/USGS
lanes is one event downstream. The threshold evidence is stored on the link. Country is taken from the EMSC place name
("… near Place, Country") through a fixed alias table; an unknown name keeps geo = null (never guessed).
"""
from __future__ import annotations

import json
import math
from datetime import datetime, timedelta
from typing import Any

from ..adapter import Limits, Rights, RunContext, SchedulePolicy, SchemaError, SourceAdapter, clean_text
from ..store import Link, Record

FEED = "https://www.emsc-csem.org/Tools/api/felt/felt_quakes.geojson.php"
SUPPLEMENT = "gi_sources/rights/SOURCE_RIGHTS_SUPPLEMENT_V1.json#"
SAME_EVENT = {"seconds": 30.0, "km": 100.0, "magnitude": 1.0}
COUNTRY = {
    "afghanistan": "AF", "albania": "AL", "algeria": "DZ", "argentina": "AR", "armenia": "AM", "australia": "AU", "austria": "AT",
    "azerbaijan": "AZ", "bangladesh": "BD", "bolivia": "BO", "bosnia and herzegovina": "BA", "bulgaria": "BG", "canada": "CA",
    "chile": "CL", "china": "CN", "colombia": "CO", "costa rica": "CR", "croatia": "HR", "cyprus": "CY", "czech republic": "CZ",
    "czechia": "CZ", "dominican republic": "DO", "ecuador": "EC", "egypt": "EG", "el salvador": "SV", "ethiopia": "ET",
    "fiji": "FJ", "france": "FR", "georgia": "GE", "germany": "DE", "greece": "GR", "guatemala": "GT", "haiti": "HT",
    "honduras": "HN", "hungary": "HU", "iceland": "IS", "india": "IN", "indonesia": "ID", "iran": "IR", "iraq": "IQ",
    "israel": "IL", "italy": "IT", "jamaica": "JM", "japan": "JP", "jordan": "JO", "kazakhstan": "KZ", "kenya": "KE",
    "kosovo": "XK", "kyrgyzstan": "KG", "lebanon": "LB", "libya": "LY", "malaysia": "MY", "mexico": "MX", "moldova": "MD",
    "mongolia": "MN", "montenegro": "ME", "morocco": "MA", "myanmar": "MM", "nepal": "NP", "new zealand": "NZ",
    "nicaragua": "NI", "north macedonia": "MK", "norway": "NO", "pakistan": "PK", "panama": "PA", "papua new guinea": "PG",
    "peru": "PE", "philippines": "PH", "poland": "PL", "portugal": "PT", "puerto rico": "PR", "romania": "RO", "russia": "RU",
    "serbia": "RS", "slovakia": "SK", "slovenia": "SI", "solomon islands": "SB", "south africa": "ZA", "spain": "ES",
    "sweden": "SE", "switzerland": "CH", "syria": "SY", "taiwan": "TW", "tajikistan": "TJ", "tanzania": "TZ", "thailand": "TH",
    "tonga": "TO", "tunisia": "TN", "turkey": "TR", "türkiye": "TR", "turkiye": "TR", "uganda": "UG", "ukraine": "UA",
    "united kingdom": "GB", "united states": "US", "usa": "US", "uzbekistan": "UZ", "vanuatu": "VU", "venezuela": "VE",
    "vietnam": "VN", "yemen": "YE", "alaska": "US", "california": "US", "hawaii": "US", "nevada": "US", "oklahoma": "US",
    "texas": "US", "utah": "US", "washington": "US", "oregon": "US", "montana": "US", "idaho": "US", "wyoming": "US",
}


def distance_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * 6371.0 * math.asin(min(1.0, math.sqrt(a)))


def place_country(name: str | None) -> tuple[str | None, str | None]:
    """'Magnitude 4 earthquake near Sétif, Algeria' → ('Algeria', 'DZ'); unknown tail → (tail, None)."""
    if not name or "," not in name:
        return None, None
    tail = name.rsplit(",", 1)[1].strip()
    return tail or None, COUNTRY.get(tail.lower())


def utc_text(value: Any, where: str) -> str:
    if not isinstance(value, str):
        raise SchemaError("FIELD_TYPE", where)
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise SchemaError("FIELD_TYPE", where) from exc
    if moment.tzinfo is None:
        raise SchemaError("NO_TIMEZONE", where)
    try:
        return (moment - moment.utcoffset()).replace(tzinfo=None).isoformat(timespec="seconds") + "Z"
    except OverflowError as exc:                                    # a time past either end of the calendar
        raise SchemaError("FIELD_TYPE", where) from exc


def parse_utc(text: Any) -> datetime | None:
    """'2026-11-25T10:26:45Z' or with an offset → naive UTC; anything else → None (never guessed)."""
    try:
        moment = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    try:
        return (moment - moment.utcoffset()).replace(tzinfo=None) if moment.tzinfo else None
    except OverflowError:
        return None


def same_event_candidates(db: Any, *, source_id: str, occurred_at: str, lat: float, lon: float, mag: float | None) -> list[dict[str, Any]]:
    """Earthquake records of OTHER sources matching the identity thresholds, nearest first."""
    moment = datetime.fromisoformat(occurred_at[:-1])
    low = (moment - timedelta(seconds=SAME_EVENT["seconds"])).isoformat(timespec="seconds") + "Z"
    high = (moment + timedelta(seconds=SAME_EVENT["seconds"])).isoformat(timespec="seconds") + "Z"
    rows = db.execute("SELECT canonical_id, source_id, occurred_at, payload_json FROM records WHERE record_type='earthquake' "
                      "AND source_id<>? AND occurred_at BETWEEN ? AND ?", (source_id, low, high)).fetchall()
    out = []
    for row in rows:
        other = json.loads(row["payload_json"])
        if not isinstance(other.get("lat"), (int, float)) or not isinstance(other.get("lon"), (int, float)):
            continue
        km = distance_km(lat, lon, other["lat"], other["lon"])
        dmag = abs(mag - other["mag"]) if isinstance(mag, (int, float)) and isinstance(other.get("mag"), (int, float)) else None
        other_moment = parse_utc(row["occurred_at"])
        if other_moment is None:
            continue
        seconds = abs((other_moment - moment).total_seconds())
        if km <= SAME_EVENT["km"] and (dmag is None or dmag <= SAME_EVENT["magnitude"]):
            out.append({"canonical_id": row["canonical_id"], "source_id": row["source_id"], "km": round(km, 1),
                        "seconds": seconds, "dmag": None if dmag is None else round(dmag, 2)})
    return sorted(out, key=lambda c: (c["km"], c["seconds"]))


class EmscFeltEarthquakes(SourceAdapter):
    source_id = "emsc-felt-earthquakes"
    title = "EMSC — odczuwalne trzęsienia ziemi (ostatnie 72 h)"
    publisher = "Euro-Mediterranean Seismological Centre (EMSC-CSEM)"
    homepage = "https://www.emsc-csem.org/"
    documentation_url = "https://www.seismicportal.eu/terms.html"
    allowed_hosts = ("www.emsc-csem.org",)
    parser_version = "emsc-felt/1"
    domain = "hazards"
    rights = Rights(ref=SUPPLEMENT + "emsc-felt-earthquakes", attribution="Źródło: EMSC-CSEM, https://www.emsc-csem.org (CC BY 4.0)",
                    terms_url="https://www.seismicportal.eu/terms.html", public_projection="ALLOW",
                    note="CC BY 4.0; only the 72 h felt feed (robots-allowed); FDSN query API not used (robots.txt disallow).")
    schedule = SchedulePolicy(interval_seconds=15 * 60, freshness_seconds=6 * 3600)
    limits = Limits(minimum_interval_seconds=1.0, timeout_seconds=30.0, max_requests_per_run=1, max_response_bytes=2_000_000)

    def run(self, ctx: RunContext) -> None:
        data, response = ctx.get_json(FEED)
        features = data.get("features") if isinstance(data, dict) and data.get("type") == "FeatureCollection" else None
        if not isinstance(features, list):
            raise SchemaError("ROOT_TYPE", "emsc")
        now = ctx.now_text()
        with ctx.unit():
            for index, feature in enumerate(features):
                where = "emsc[%d]" % index
                props = feature.get("properties") if isinstance(feature, dict) else None
                geometry = feature.get("geometry") if isinstance(feature, dict) else None
                coords = geometry.get("coordinates") if isinstance(geometry, dict) else None
                if not isinstance(coords, list):
                    coords = []                                # geometry of another type: one rejected feature
                evid = props.get("evid") if isinstance(props, dict) else None
                if not (isinstance(evid, str) and evid.isdigit()) or len(coords) < 2:
                    ctx.reject(where, "IDENTITY")
                    continue
                lon, lat = coords[0], coords[1]
                mag, depth = props.get("mag"), props.get("depth_km")
                if not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (lat, lon)) or not (-90 <= lat <= 90 and -180 <= lon <= 180):
                    ctx.reject(where, "COORDINATES")
                    continue
                if mag is not None and (isinstance(mag, bool) or not isinstance(mag, (int, float))):
                    ctx.reject(where, "FIELD_TYPE")
                    continue
                try:
                    occurred = utc_text(props.get("time"), where + ".time")
                except SchemaError as error:
                    ctx.reject(where, error.code)
                    continue
                if occurred > now:
                    ctx.reject(where, "FUTURE")
                    continue
                name = clean_text(props.get("name"), 200)
                country, geo = place_country(name)
                payload = {"lat": lat, "lon": lon, "depth_km": depth if isinstance(depth, (int, float)) else None, "mag": mag,
                           "place": name, "country": country, "geo": geo,
                           "felt_reports": props.get("feltReportCount") if isinstance(props.get("feltReportCount"), int) else None,
                           "testimonies": props.get("testimonyCount") if isinstance(props.get("testimonyCount"), int) else None}
                canonical = "emsc:evid:" + evid
                ctx.put_record(Record(canonical_id=canonical, record_type="earthquake", source_id=self.source_id, source_record_id=evid,
                                      payload=payload, response_sha256=response.sha256, title=name,
                                      document_url="https://www.emsc-csem.org/Earthquake_information/earthquake.php?id=" + evid,
                                      api_url=FEED, occurred_at=occurred, status="FELT"))
                for match in same_event_candidates(ctx.store.db, source_id=self.source_id, occurred_at=occurred, lat=lat, lon=lon, mag=mag)[:3]:
                    ctx.put_link(Link(from_id=canonical, relation="SAME_EVENT_AS", to_id=match["canonical_id"],
                                      evidence={"rule": SAME_EVENT, "km": match["km"], "seconds": match["seconds"], "dmag": match["dmag"],
                                                "other_source": match["source_id"]}, status="CANDIDATE_BY_PROXIMITY"))
