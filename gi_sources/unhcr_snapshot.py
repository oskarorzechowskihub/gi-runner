"""Project a manually downloaded UNHCR headline extract for local review."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
from urllib.parse import urlencode

from .portal_export import CONTRACT

SOURCE = "unhcr-refugees-hosted"
SOURCE_URL = "https://refugeedata.unhcr.org/en/"
TERMS = "https://refugeedata.unhcr.org/en/terms-and-conditions-of-use/"
TITLE = "Uchodźcy pod mandatem UNHCR według kraju pobytu"
ATTRIBUTION = (
    "UNHCR Refugee Population Statistics Database, PopStatsOfficial, CC BY 4.0. "
    "GI: wybór 12 państw i pokazanie dwóch ostatnich okresów."
)
COUNTRIES = {
    "AUS": "AU", "BGD": "BD", "COD": "CD", "COL": "CO", "ETH": "ET", "KEN": "KE",
    "MOZ": "MZ", "PAK": "PK", "SSD": "SS", "TCD": "TD", "UGA": "UG", "ZAF": "ZA",
}
SERIES = "PopStatsOfficial"
PERIOD_FILTER = "ge:2023"
FILTERS = {"pop_type": ["REF_UNHCR"], "ref_area_adm0": sorted(COUNTRIES)}
QUERY = "https://api-data.unhcr.org/api/v0/data/" + SERIES + "?" + urlencode({
    "c[pop_type]": "REF_UNHCR",
    "c[ref_area_adm0]": ",".join(FILTERS["ref_area_adm0"]),
    "time_period": PERIOD_FILTER,
    "dimensions": "default",
    "page_size": 100,
    "page": 1,
})


def project(raw: bytes, captured_at: datetime) -> tuple[dict, dict[str, dict]]:
    if captured_at.utcoffset() is None:
        raise ValueError("Capture time needs a timezone")
    instant = captured_at.astimezone(timezone.utc)
    stamp = instant.isoformat(timespec="seconds").replace("+00:00", "Z")
    payload = json.loads(raw)
    query, page, rows = payload["query"], payload["pagination"], payload["data"]
    if (query["data_series_code"], query["unit"], query["dimensions"], query["time_period"]) != (
        SERIES, "IND.1.TOT", "default", PERIOD_FILTER,
    ) or query["filters"] != FILTERS or query["group_filters"]:
        raise ValueError("Unexpected UNHCR extract scope")
    if (page["has_next"] is not False or page["total_rows_estimated"] is not False
            or page["page"] != 1 or page["total_pages"] != 1 or page["total_rows"] != len(rows)
            or not 1 <= len(rows) <= 100):
        raise ValueError("UNHCR extract must contain all results on one page")

    values: dict[str, dict[str, int]] = {}
    for row in rows:
        country, period, count = row["ref_area_adm0"], row["time_period"], row["obs_value"]
        if ((row["pop_type"], row["unit_measure"], row["unit_mult"], row["unit_comp"])
                != ("REF_UNHCR", "IND", 1, "TOT") or country not in COUNTRIES
                or not re.fullmatch(r"20[0-9]{2}-(?:06|12)", period)
                or not "2023-01" <= period < instant.strftime("%Y-%m")
                or row["time_period_format"] != "YYYY-MM"
                or type(count) is not int or count < 0):
            raise ValueError("UNHCR row must be a nonnegative national total for a closed period")
        observations = values.setdefault(country, {})
        if period in observations:
            raise ValueError(f"Duplicate UNHCR country and period: {country}/{period}")
        observations[period] = count

    if set(values) != set(COUNTRIES):
        raise ValueError("Expected every country in the UNHCR extract")

    countries = {}
    for country, observations in sorted(values.items()):
        code = COUNTRIES[country]
        recent = sorted(observations, reverse=True)
        latest = recent[0]
        previous = recent[1] if len(recent) > 1 else None
        indicator = {
            "series_id": f"unhcr:refugees-hosted:{code}", "name": TITLE,
            "unit": "osób", "frequency": "S", "measure": "LEVEL", "period": latest,
            "value": str(observations[latest]), "flag": None, "previous_period": previous,
            "previous_value": str(observations[previous]) if previous else None,
            "source_id": SOURCE, "source_url": SOURCE_URL, "attribution": ATTRIBUTION,
            "terms_url": TERMS,
        }
        countries[code] = {
            "contract": CONTRACT, "generated_at": stamp, "country": code,
            "indicators": [indicator], "regions": {}, "events": [],
        }
    index = {
        "contract": CONTRACT, "generated_at": stamp, "countries_available": sorted(countries),
        "sources": {SOURCE: {"title": TITLE, "attribution": ATTRIBUTION, "terms_url": TERMS,
                             "freshness": "SNAPSHOT", "last_success_at": stamp}},
        "capture": {"query_url": QUERY, "observations": len(rows),
                    "response_sha256": hashlib.sha256(raw).hexdigest()},
    }
    return index, countries


def main():
    parser = argparse.ArgumentParser(description=__doc__, epilog="Download once: " + QUERY)
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("--captured-at", type=datetime.fromisoformat, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    index, countries = project(args.snapshot.read_bytes(), args.captured_at)
    args.out.mkdir()
    (args.out / "countries").mkdir()
    for code, payload in countries.items():
        (args.out / "countries" / (code + ".json")).write_bytes(
            (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"),
        )
    (args.out / "index.json").write_bytes((json.dumps(index, ensure_ascii=False) + "\n").encode("utf-8"))
    print(json.dumps(index["capture"]))


if __name__ == "__main__":
    main()
