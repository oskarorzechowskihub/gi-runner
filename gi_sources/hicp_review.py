"""Private monthly review of the EU HICP releases in one GI newsroom feed.

Run from the repository root with
    python -m gi_sources.hicp_review newsroom.json 2026-11
Reads one file, writes JSON to stdout. Never edits the feed or publishes.
The report only describes this edition's new releases, not the database.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
import json
from pathlib import Path
import re

EU = frozenset("AT BE BG CY CZ DE DK EE ES FI FR GR HR HU IE IT LT LU LV MT NL PL PT RO SE SI SK".split())
SOURCE = "eurostat-eu-core"
CHECKS = ("rights_public", "official_link", "source_fresh", "validation_valid", "evidence_sha256", "before_cutoff")
NUMBER = re.compile(r"-?[0-9]{1,10}(?:\.[0-9]{1,12})?")


def _problem(row: dict, previous: str) -> str | None:
    if row.get("series_id") != "eurostat-eu:hicp:" + row["geo"]:
        return "series"
    if (row.get("measure"), row.get("unit"), row.get("frequency")) != ("YOY_CHANGE_PCT", "% r/r", "M"):
        return "definition"
    if row.get("previous_period") != previous:
        return "period"
    if row.get("status_flag") not in (None, "") or row.get("validation_status") != "VALID":
        return "flag"
    verification = row.get("verification")
    if not isinstance(verification, dict) or verification.get("status") != "VERIFIED_OFFICIAL_SOURCE" \
            or verification.get("missing") != []:
        return "verification"
    checks = verification.get("checks")
    if not isinstance(checks, dict) or any(checks.get(name) is not True for name in CHECKS):
        return "checks"
    evidence = row.get("evidence")
    if not isinstance(evidence, dict) or evidence.get("receipt") is not True:
        return "receipt"
    digest = evidence.get("response_sha256")
    if not isinstance(digest, str) or not re.fullmatch("[a-f0-9]{64}", digest):
        return "receipt"
    for field in ("previous_value", "value"):
        if not isinstance(row.get(field), str) or not NUMBER.fullmatch(row[field]):
            return "value"
    return None


def review(feed: dict, period: str) -> dict:
    """Compare adjacent months' annual inflation rates, in percentage points."""
    if not isinstance(period, str) or not re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", period) or period < "0001-02":
        raise ValueError("Oczekiwano miesiąca w formacie RRRR-MM")
    previous = (date.fromisoformat(period + "-01") - timedelta(days=1)).isoformat()[:7]
    if not isinstance(feed, dict) or feed.get("contract") != "gi-newsroom-feed/1":
        raise ValueError("Oczekiwano planu redakcji gi-newsroom-feed/1")
    stats = feed.get("statistics")
    if not isinstance(stats, dict) or not isinstance(stats.get("releases"), list):
        raise ValueError("Brakuje listy odczytów planu")
    groups = defaultdict(list)
    for row in stats["releases"]:
        if not isinstance(row, dict):
            raise ValueError("Nieprawidłowy element listy odczytów")
        key, geo = row.get("series_id"), row.get("geo")
        if row.get("source_id") != SOURCE or row.get("period") != period:
            continue
        if not isinstance(key, str) or not key.startswith("eurostat-eu:hicp:"):
            continue
        if isinstance(geo, str) and geo in EU:
            groups[geo].append(row)

    changes = {"down": [], "flat": [], "up": []}
    results, omitted = {}, {}
    for geo in sorted(EU):
        candidates = groups[geo]
        if len(candidates) != 1:
            omitted[geo] = "duplicate" if candidates else "absent"
            continue
        row = candidates[0]
        problem = _problem(row, previous)
        if problem:
            omitted[geo] = problem
            continue
        delta = Decimal(row["value"]) - Decimal(row["previous_value"])
        changes["down" if delta < 0 else "up" if delta > 0 else "flat"].append(geo)
        results[geo] = {"previous": row["previous_value"], "current": row["value"],
                        "delta_pp": str(delta), "response_sha256": row["evidence"]["response_sha256"]}
    return {"publish": False, "source_id": SOURCE, "dataset": "prc_hicp_minr", "measure": "RCH_A",
            "previous_period": previous, "period": period, "countries": results, "groups": changes, "omitted": omitted}


def main() -> None:
    parser = argparse.ArgumentParser(description="Prywatny przegląd inflacji HICP w jednym planie redakcji GI")
    parser.add_argument("plan", type=Path)
    parser.add_argument("month", help="RRRR-MM")
    args = parser.parse_args()
    try:
        result = review(json.loads(args.plan.read_text(encoding="utf-8-sig")), args.month)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
