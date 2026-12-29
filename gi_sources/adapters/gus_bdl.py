"""GUS Bank Danych Lokalnych (BDL API v1): core annual indicators for Poland and all 16 voivodeships.

Rights (checked live 2026-11-25 on https://api.stat.gov.pl/Home/BdlApi?lang=en): "The use of data is possible on the basis of
Attribution 4.0 International licence (CC BY 4.0)". Anonymous limits on the same page: 5/1 s, 100/15 min, 1000/12 h,
10 000/7 days — one run makes at most 9 requests, at least 1 s apart, once a day. bdl.stat.gov.pl has no robots.txt.
No `year=` filter is sent: on 25.11.2026 a single data request with 7 `year=` values was refused with 429 at once, while
the same request without the filter (all years, ~21 KB) counted as one request — so years are selected locally.

Values carry a BDL attribute (attrId). Only attributes the API itself names "wartość" are values; attributes named "0" or "-"
mean no information, statistical confidentiality or below the presentation format — those are never stored (never as zero).
The attribute dictionary is read from the API in every run, so a new attribute is not guessed. Voivodeship geography is
ISO 3166-2:PL (PL-02 … PL-32 = TERYT code, characters 3–4 of the 12-digit BDL unit id); a response that does not hold exactly
the 16 voivodeships fails the run instead of silently shrinking coverage.
"""
from __future__ import annotations

from typing import Any

from ..adapter import Limits, Rights, RunContext, SchedulePolicy, SchemaError, SourceAdapter, clean_text
from ..store import Observation, Series

API = "https://bdl.stat.gov.pl/api/v1/"
SUPPLEMENT = "gi_sources/rights/SOURCE_RIGHTS_SUPPLEMENT_V1.json#"
VOIVODESHIPS = {"%02d" % code for code in range(2, 33, 2)}           # TERYT 02 … 32
NATIONAL_UNIT = "000000000000"

BDL_RIGHTS = Rights(
    ref=SUPPLEMENT + "gus-bdl-statistics",
    attribution="Źródło: GUS, Bank Danych Lokalnych (CC BY 4.0).",
    terms_url="https://api.stat.gov.pl/Home/BdlApi?lang=en",
    public_projection="ALLOW",
    note="CC BY 4.0 stated on the official BDL API page; structured facts only, raw responses not stored.",
)


def value_attributes(data: Any) -> dict[int, str | None]:
    """attrId → flag symbol (None for a plain value) for attributes that ARE values; others are absent."""
    rows = data.get("results") if isinstance(data, dict) else None
    if not isinstance(rows, list) or not rows:
        raise SchemaError("ROOT_TYPE", "bdl.attributes")
    out = {}
    seen = set()
    for index, row in enumerate(rows):
        at = "bdl.attributes[%d]" % index
        if not isinstance(row, dict) or type(row.get("id")) is not int:
            raise SchemaError("ROW_TYPE", at)
        # A second meaning for an id could turn an unpublished value into a published one.
        if row["id"] in seen:
            raise SchemaError("DUPLICATE_ATTRIBUTE", at)
        seen.add(row["id"])
        if row.get("name") == "wartość":
            symbol = row.get("symbol")
            if symbol is not None and not isinstance(symbol, str):
                raise SchemaError("FIELD_TYPE", at + ".symbol")
            out[row["id"]] = (symbol or "").strip() or None
    if 1 not in out:
        raise SchemaError("NO_PLAIN_VALUE_ATTRIBUTE", "bdl.attributes")
    return out


def unit_geo(unit_id: Any, level: int) -> str | None:
    if not (isinstance(unit_id, str) and len(unit_id) == 12 and unit_id.isascii() and unit_id.isdigit()):
        return None
    if level == 0:
        return "PL" if unit_id == NATIONAL_UNIT else None
    return "PL-" + unit_id[2:4] if unit_id[2:4] in VOIVODESHIPS and unit_id[4:] == "0" * 8 else None


class GusBdlRegional(SourceAdapter):
    source_id = "gus-bdl-statistics"
    title = "GUS BDL — Polska i 16 województw: ludność, bezrobocie, wynagrodzenia, PKB"
    publisher = "Główny Urząd Statystyczny"
    homepage = "https://bdl.stat.gov.pl/bdl/start"
    documentation_url = "https://api.stat.gov.pl/Home/BdlApi?lang=en"
    allowed_hosts = ("bdl.stat.gov.pl",)
    parser_version = "gus-bdl/1"
    domain = "poland-regions"
    rights = BDL_RIGHTS
    schedule = SchedulePolicy(interval_seconds=24 * 3600, freshness_seconds=7 * 86400)
    limits = Limits(minimum_interval_seconds=1.0, timeout_seconds=30.0, max_requests_per_run=9, max_response_bytes=2_000_000)
    # variable id → (measure, unit, name, price basis); meanings verified via /variables/{id} and /subjects/{subjectId} on 2026-11-25
    VARIABLES = {
        72305: ("LEVEL", "osoby", "Ludność ogółem", "NOT_APPLICABLE"),                          # P2137 Ludność wg grup wieku i płci
        60270: ("RATE_PCT", "%", "Stopa bezrobocia rejestrowanego", "NOT_APPLICABLE"),           # P2392
        64428: ("LEVEL", "zł", "Przeciętne miesięczne wynagrodzenie brutto", "NOMINAL"),        # P2497
        458271: ("LEVEL", "mln zł", "Produkt krajowy brutto (ceny bieżące)", "NOMINAL"),         # P3498
    }
    SUBJECTS = {72305: "P2137 Ludność wg grup wieku i płci", 60270: "P2392 Stopa bezrobocia rejestrowanego",
                64428: "P2497 Przeciętne miesięczne wynagrodzenia brutto", 458271: "P3498 Produkt krajowy brutto ogółem"}
    YEARS = 6
    observation_dates = "DATASET"          # GI-I36: lastUpdate dates the whole answer, not each year's value

    def run(self, ctx: RunContext) -> None:
        attributes, _ = ctx.get_json(API + "attributes?format=json&lang=pl&page-size=100")
        values = value_attributes(attributes)
        today = ctx.today_warsaw()
        first_year = today.year - self.YEARS
        # Fetch and validate every response first; store only when all 8 are complete, so a cut-off answer never leaves
        # a partial picture (e.g. Poland stored but voivodeships missing).
        checked = []
        parts = {}
        absent = {}
        for variable in self.VARIABLES:
            for level, expected in ((0, {"PL"}), (2, {"PL-" + code for code in VOIVODESHIPS})):
                url = API + "data/by-variable/%d?format=json&lang=pl&unit-level=%d&page-size=100" % (variable, level)
                data, response = ctx.get_json(url)
                where = "bdl.%d.L%d" % (variable, level)
                rows = data.get("results") if isinstance(data, dict) else None
                if (not isinstance(rows, list) or type(data.get("variableId")) is not int
                        or data["variableId"] != variable):
                    raise SchemaError("ROOT_TYPE", where)
                # True == 1 and 16.0 == 16 in Python. Require an integer before comparing page sizes.
                total = data.get("totalRecords")
                if type(total) is not int:
                    raise SchemaError("FIELD_TYPE", where + ".totalRecords")
                if total != len(rows):
                    raise SchemaError("PAGINATION", where)              # a second page would mean units were cut off
                units = {unit_geo(row.get("id"), level): row for row in rows if isinstance(row, dict)}
                if len(rows) != len(expected) or set(units) != expected:
                    raise SchemaError("UNIT_SET", where)
                label = "%d.L%d" % (variable, level)
                parts[label] = "gus-bdl:%d:PL%s" % (variable, "-*" if level else "")
                if all("values" not in row for row in units.values()):
                    absent[label] = parts[label]
                    continue
                # A single malformed unit must not look like an empty list or leave a partial snapshot.
                for geo, row in units.items():
                    if not isinstance(row.get("values"), list):
                        raise SchemaError("FIELD_TYPE", "%s.%s.values" % (where, geo))
                checked.append((variable, level, where, units, response, clean_text(data.get("lastUpdate"), 30)))
        since = "%d-01-01" % first_year
        if absent:
            # R52-GI-131: report only the vanished groups that used to have values.
            # Keep the regular retry and the complete old snapshot, including other groups.
            ctx.check_values(absent, since)
            if not ctx.partial_reason:
                raise SchemaError("FIELD_TYPE", "bdl.%s.values" % next(iter(absent)))
        for variable, level, where, units, response, published in checked:
            measure, unit, name, basis = self.VARIABLES[variable]
            with ctx.unit():
                for geo, row in sorted(units.items()):
                    place = "Polska" if level == 0 else (clean_text(row.get("name"), 60) or geo).capitalize()
                    series_id = "gus-bdl:%d:%s" % (variable, geo)
                    stored = False
                    for index, item in enumerate(row["values"]):
                        at = "%s.%s[%d]" % (where, geo, index)
                        year = item.get("year") if isinstance(item, dict) else None
                        if not (isinstance(year, str) and len(year) == 4 and year.isascii() and year.isdigit()) or int(year) > today.year:
                            ctx.reject(at, "PERIOD")
                            continue
                        if int(year) < first_year:
                            continue                                    # older history is out of scope (not an error)
                        attr = item.get("attrId")
                        # JSON true and 1.0 would otherwise match the integer dictionary key 1.
                        if type(attr) is not int:
                            ctx.reject(at, "FIELD_TYPE")
                            continue
                        if attr not in values:
                            continue                                    # no information / confidential / below format: not a value
                        value = item.get("val")
                        if isinstance(value, bool) or not isinstance(value, (int, float)):
                            ctx.reject(at, "FIELD_TYPE")
                            continue
                        if absent:
                            # Validation only. Exclude groups with usable rows from the final gap check.
                            # Empty or entirely rejected groups must still be reported alongside absent ones.
                            parts.pop("%d.L%d" % (variable, level), None)
                            continue
                        if not stored:
                            stored = True
                            ctx.put_series(Series(series_id=series_id, source_id=self.source_id, source_series_key="%d/%s" % (variable, row["id"]),
                                                  name="%s — %s" % (name, place), unit=unit, frequency="A", geo=geo, measure=measure,
                                                  price_basis=basis, source_url=API + "data/by-unit/%s?var-id=%d" % (row["id"], variable),
                                                  definition="BDL: temat %s, zmienna %d. Zakres i metodologia jak w metadanych BDL "
                                                             "(mogą różnić się od wskaźników z komunikatów GUS o tej samej nazwie)." % (self.SUBJECTS[variable], variable),
                                                  metadata={"bdl_unit_id": row["id"], "unit_level": level, "human_url": self.homepage,
                                                            "dataset_updated_at": published or None}))
                        ctx.put_observation(Observation(series_id=series_id, period=year, period_start=year + "-01-01", period_end=year + "-12-31",
                                                        value_text=repr(value) if isinstance(value, float) else str(value),
                                                        response_sha256=response.sha256, status_flag=values[attr]))
        ctx.check_values(parts, since)
        if not absent and ctx.counters.rejected and not ctx.processed:
            ctx.mark_partial("ALL_ROWS_REJECTED", retry_early=False)   # V51 R40-04: as WDI (R40-03) — values that all fail are not "no change"
