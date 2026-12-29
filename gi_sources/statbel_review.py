"""Private, offline GI replay for a complete Dutch Statbel daily fuel table.

No registry entry, scheduled task, publisher or network sender. Both captured and
synthetic inputs stay in dedicated TEST_FIXTURE stores, distinguished by mode.
"""
from __future__ import annotations

import argparse
import json
from collections import Counter
from datetime import date, datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from zoneinfo import ZoneInfo

from .adapter import Limits, Rights, RunContext, SchedulePolicy, SchemaError, SourceAdapter
from .runner import run_source
from .store import Observation, Record, Series, SourceStore, canonical_json, sha256_text, utc_text
from .transport import WireResponse

SOURCE = "statbel-be-fuel"
API = "https://bestat.statbel.fgov.be/bestat/api/views/c42c9c16-9330-437b-9608-13781b795ec1/result/JSON"
PAGE = "https://statbel.fgov.be/nl/themas/energie/aardolieprijzen"
TERMS = "https://statbel.fgov.be/en/cc-40"
CREDIT = "DG Energie, FOD Economie za Statbel be.STAT. Wybór i obliczenia Świat Dzisiaj."
BRUSSELS = ZoneInfo("Europe/Brussels")
MONTHS = "jan feb mrt apr mei jun jul aug sep okt nov dec".split()
PRODUCTS = {f"Benzine 95 RON {fuel} (€/L)": fuel for fuel in ("E5", "E10")}
NET, GROSS, CHANGE = "Prijs excl. BTW", "Prijs incl. BTW", "Prijswijziging excl. BTW"
FIELDS = {"Dag", "Productgroep", "Product", NET, GROSS, CHANGE}
# Current full-view profile. New product families require a separate profile review.
GROUPS = {"Benzines": 4, "Gasolie Diesel wegvervoer": 5, "Gasolie Diesel (verwarmingsdoeleinden)": 2,
          "Gasolie Diesel (landbouw doeleinden)": 2, "Gasolie Diesel (I&C doeleinden)": 3,
          "Gasolie verwarming": 3, "Lamppetroleum": 6, "Propaan": 2, "Butaan + LPG": 3, "Stookolie": 1}
FIELDS_PRICE = {"net_eur_l": "bez VAT", "gross_eur_l": "z VAT"}
MAX_BYTES = 256_000
CATALOG = "edd88eb4c76a264b6f3427e14720ec1af8c0ea9181525606bd6c189e9bdd27e5"


def require(ok, code):
    if not ok:
        raise SchemaError(code)


def unique(pairs):
    result = dict(pairs)
    require(len(pairs) == len(result), "DUPLICATE_FIELD")
    return result


def amount(value, *, change=False):
    if value is None and change:
        return None
    require(isinstance(value, Decimal) and value.is_finite(), "NUMBER")
    require(len(value.as_tuple().digits) <= 24 and -32 <= value.as_tuple().exponent <= 4, "PRECISION")
    require(abs(value) < Decimal("100000"), "RANGE")
    rounded = value.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
    # be.STAT displays four places. Do not mask an actual fifth decimal.
    require(abs(rounded - value) <= Decimal("1e-10"), "PRECISION")
    require(change or rounded > 0, "PRICE")
    return rounded if rounded else Decimal("0.0000")


def rate(value):
    return format(value, ".3f" if value == value.quantize(Decimal("0.001")) else ".4f")


def parse(raw: bytes, day: date, *, require_catalog=True):
    require(isinstance(raw, bytes) and 0 < len(raw) <= MAX_BYTES, "SIZE")
    require(2000 <= day.year <= 2099, "YEAR")
    expected = f"{day.day:02}{MONTHS[day.month - 1]}{day.year % 100:02}"
    try:
        doc = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=unique, parse_float=Decimal,
                         parse_int=Decimal, parse_constant=Decimal)
    except (UnicodeError, json.JSONDecodeError, ArithmeticError, RecursionError) as exc:
        raise SchemaError("JSON") from exc
    require(isinstance(doc, dict) and set(doc) == {"facts"} and isinstance(doc["facts"], list), "FORMAT")
    counts, seen, prices = Counter(), set(), {}
    for row in doc["facts"]:
        require(isinstance(row, dict) and set(row) == FIELDS, "SCHEMA")
        require(row["Dag"] == expected, "DAY")
        group, product = row["Productgroep"], row["Product"]
        require(isinstance(group, str) and group in GROUPS and isinstance(product, str)
                and product.strip() == product and len(product) > 5, "PRODUCT")
        require(product not in seen, "DUPLICATE_PRODUCT")
        seen.add(product)
        counts[group] += 1
        require(product.endswith("(€/T)" if group == "Stookolie" else "(€/L)"), "UNIT")
        # A non-target heavy fuel has no quote on the captured dates.
        if group == "Stookolie" and all(row[k] is None for k in (NET, GROSS, CHANGE)):
            continue
        net, gross, change = amount(row[NET]), amount(row[GROSS]), amount(row[CHANGE], change=True)
        require(gross >= net, "VAT")
        if product in PRODUCTS:
            require(group == "Benzines", "GROUP")
            prices[PRODUCTS[product]] = {"net_eur_l": str(net), "gross_eur_l": rate(gross),
                                         "net_change_eur_l": None if change is None else str(change)}
    require(set(prices) == {"E5", "E10"} and counts == GROUPS, "INCOMPLETE")
    if require_catalog:
        catalog = sorted((row["Productgroep"], row["Product"]) for row in doc["facts"])
        require(sha256_text(canonical_json(catalog)) == CATALOG, "CATALOG")
    return prices


def private_check(store, simulated):
    require(type(simulated) is bool, "MODE")
    row = store.db.execute("SELECT value FROM meta WHERE key='data_nature'").fetchone()
    require(row and row[0] == "TEST_FIXTURE" and store.checkpoint(SOURCE, "simulated") is simulated
            and (store.source_state(SOURCE) or {}).get("enabled") == 0, "PRIVATE_ONLY")


def open_private(directory: Path, simulated=False) -> SourceStore:
    """Open only the pilot's dedicated file. Reject an unrelated store before opening it for writing."""
    require(type(simulated) is bool, "MODE")
    path = directory.resolve() / ("statbel-simulation.sqlite" if simulated else "statbel-replay.sqlite")
    require(not path.is_symlink(), "PRIVATE_ONLY")
    if path.exists():
        with SourceStore(path, readonly=True) as existing:
            private_check(existing, simulated)
        return SourceStore(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(exist_ok=False, mode=0o600)
    store = SourceStore(path, data_nature="TEST_FIXTURE")
    try:
        with store.unit():
            store.ensure_source(SOURCE, 86400, enabled=False)
            store.set_checkpoint(SOURCE, "simulated", simulated, utc_text(datetime.now(timezone.utc)))
    except BaseException:
        store.close()
        raise
    return store


class StatbelReplay(SourceAdapter):
    source_id, parser_version = SOURCE, "statbel-daily-nl/1"
    title, publisher = "Belgia · maksymalne ceny benzyny 95", "DG Energie, FOD Economie / Statbel"
    homepage, documentation_url, allowed_hosts = PAGE, API, ("bestat.statbel.fgov.be",)
    domain = "energy"
    rights = Rights("private-review:statbel-be-fuel", CREDIT, TERMS, "DENY_PENDING_REVIEW",
                    "Do wyjaśnienia warunki dla tabeli DG Energie. Tylko ocena redakcji.")
    limits = Limits(max_response_bytes=MAX_BYTES, max_requests_per_run=1, max_attempts=1, max_retries_per_run=0)
    schedule = SchedulePolicy(86400, 86400)  # descriptor required by GI, never registered

    def __init__(self, day, sequence, simulated, replaces):
        self.day, self.sequence, self.simulated, self.replaces = day, sequence, simulated, replaces

    def run(self, ctx: RunContext):
        private_check(ctx.store, self.simulated)
        require(ctx.trigger == "offline-replay", "PRIVATE_ONLY")
        require(type(self.sequence) is int and self.sequence > 0, "SEQUENCE")
        require(self.day <= ctx.now().astimezone(BRUSSELS).date(), "FUTURE")
        response = ctx.get_bytes(API, accept="application/json")
        require(response.final_url == API and response.status == 200, "SOURCE")
        prices = parse(response.body, self.day, require_catalog=not self.simulated)
        day = self.day.isoformat()
        with ctx.unit():
            last = ctx.checkpoint("accepted")
            record = ctx.store.record(f"{SOURCE}:{day}")
            if last:
                require(day >= last["day"] and self.sequence >= last["sequence"], "LATE")
                if self.sequence == last["sequence"]:
                    require(day == last["day"] and response.sha256 == last["sha256"], "SEQUENCE_CONFLICT")
                if day == last["day"]:
                    require(record is not None, "HISTORY")
            # No provider revision number. Do not silently roll a price back on a later
            # replay of old bytes. A correction must name the precise superseded version.
            if record and prices != record["payload"]["prices"]:
                require(self.replaces == record["response_sha256"], "CORRECTION_BASE")
            outcome = ctx.put_record(Record(f"{SOURCE}:{day}", "fuel_limits", SOURCE, day,
                                           {"day": day, "prices": prices}, response.sha256,
                                           title=self.title, api_url=API, document_url=PAGE, effective_from=day))
            require(outcome in {"NEW", "REVISED", "UNCHANGED"}, "HISTORY")
            for fuel in ("E5", "E10"):
                for key, label in FIELDS_PRICE.items():
                    sid = f"{SOURCE}:{fuel}:{key}"
                    ctx.put_series(Series(sid, SOURCE, f"{fuel}/{key}", f"Benzyna 95 {fuel} · maksimum {label}",
                                          "EUR/L", "D", "BE", "LEVEL", API, price_basis="NOMINAL",
                                          metadata={"human_url": PAGE, "private_replay": True}))
                    ctx.put_observation(Observation(sid, day, day, day, prices[fuel][key], response.sha256))
            ctx.set_checkpoint("accepted", {"day": day, "sequence": self.sequence, "sha256": response.sha256})
            ctx.notes.update(offline_replay=True, simulated=self.simulated, selected=2, rows=31, outcome=outcome)


def ingest(store, raw: bytes, day: str, sequence: int, *, simulated=False, replaces=None, now=None):
    """The order number is assigned before retrieval. The sender only serves supplied bytes."""
    private_check(store, simulated)
    expected = date.fromisoformat(day)
    require(expected.isoformat() == day and isinstance(raw, bytes) and len(raw) <= MAX_BYTES, "INPUT")

    def local(url, headers, timeout, max_bytes):
        require(url == API and len(raw) <= max_bytes, "SOURCE")
        return WireResponse(200, {"content-type": "application/json"}, raw)

    adapter = StatbelReplay(expected, sequence, simulated, replaces)
    return run_source(store, adapter, trigger="offline-replay", sender=local,
                      now=now or (lambda: datetime.now(timezone.utc)))


def tank(value):
    return str((value * 50).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def review(store, *, simulated=False):
    """Read the most recent complete GI record and cross-check its four current series."""
    private_check(store, simulated)
    with store.unit():
        latest = store.checkpoint(SOURCE, "accepted")
        require(latest is not None, "NO_DATA")
        day = latest["day"]
        record = store.record(f"{SOURCE}:{day}")
        require(record and record["source_id"] == SOURCE and record["payload"]["day"] == day, "HISTORY")
        origin = record["response_sha256"]
        require(store.receipt_bound(SOURCE, origin, record["last_fetched_at"]), "RECEIPT")
        prices = record["payload"]["prices"]
        for fuel in ("E5", "E10"):
            for key in FIELDS_PRICE:
                rows = store.observations(f"{SOURCE}:{fuel}:{key}", limit=1)
                require(rows and rows[0]["period"] == day and rows[0]["value_text"] == prices[fuel][key],
                        "INCONSISTENT_SERIES")
            prices[fuel]["gross_50l_eur"] = tank(Decimal(prices[fuel]["gross_eur_l"]))
    gap = Decimal(prices["E5"]["gross_eur_l"]) - Decimal(prices["E10"]["gross_eur_l"])
    return {"contract": "gi-statbel-fuel-review/1", "source_id": SOURCE, "country": "BE", "day": day,
            "prices": prices, "e5_minus_e10_gross_eur_l": rate(gap), "e5_minus_e10_gross_50l_eur": tank(gap),
            "headline": "Maksymalne ceny benzyny 95 w Belgii",
            "summary": "Przy zakupie 50 litrów po stawce maksymalnej z VAT benzyna E5 kosztowałaby "
                       + prices["E5"]["gross_50l_eur"].replace(".", ",") + " €, a E10 "
                       + prices["E10"]["gross_50l_eur"].replace(".", ",") + " €. Na stacji ceny mogą być niższe.",
            "source_url": API, "terms_url": TERMS, "attribution": CREDIT, "response_sha256": origin,
            "revision": record["revision"], "simulated": simulated, "evidence": "OFFLINE_REPLAY",
            "publish": False, "notify": False, "public_projection": False, "rights": "DENY_PENDING_REVIEW"}


def main():
    parser = argparse.ArgumentParser(description="Wewnętrzna kontrola pełnego pliku Statbel w odrębnej bazie GI.")
    parser.add_argument("directory", type=Path)
    parser.add_argument("input", type=Path)
    parser.add_argument("day")
    parser.add_argument("sequence", type=int)
    parser.add_argument("--replaces", help="Suma poprzedniej wersji przy świadomej korekcie tego samego dnia")
    parser.add_argument("--simulated", action="store_true")
    args = parser.parse_args()
    require(args.input.stat().st_size <= MAX_BYTES, "SIZE")
    with open_private(args.directory, args.simulated) as store:
        result = ingest(store, args.input.read_bytes(), args.day, args.sequence,
                        simulated=args.simulated, replaces=args.replaces)
        if not result.ok:
            parser.error(result.error_code or result.status)
        print(json.dumps(review(store, simulated=args.simulated), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
