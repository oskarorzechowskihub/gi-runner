"""World Bank Open Data (API v2): core national-accounts and population indicators for every economy.

Rights: World Bank datasets are CC BY 4.0 unless labelled otherwise, with an extra condition that users must not suggest the
World Bank endorses their use (https://datacatalog.worldbank.org/public-licenses#cc-by; the former page of the dataset terms
redirects to the general site terms since 2026-12). Only indicators produced from World Bank national-accounts and population
data are taken; third-party indicators (e.g. IMF IFS consumer prices) are not.

Coverage: economies only — the country list marks regional/income aggregates with region.id == "NA"; those are excluded so the
coverage matrix counts countries, not groups. Values are annual, stored exactly as published; a missing value is never zero.
One request for the economy list + one per indicator (all economies, last ~6 years) per run.
"""
from __future__ import annotations

import re
from decimal import Decimal
from typing import Any, Mapping, Optional, Tuple

from ..adapter import Limits, Rights, RunContext, SchedulePolicy, SchemaError, SourceAdapter, clean_text, identity_conflict
from ..store import Observation, Series

API = "https://api.worldbank.org/v2/"
SUPPLEMENT = "gi_sources/rights/SOURCE_RIGHTS_SUPPLEMENT_V1.json#"

WB_RIGHTS = Rights(
    ref=SUPPLEMENT + "worldbank-wdi-core",
    attribution="Źródło: Bank Światowy, World Development Indicators (CC BY 4.0). Dostawcy danych: krajowe urzędy statystyczne i banki centralne, OECD, ONZ, Eurostat i Bank Światowy. Bank Światowy nie popiera tego zastosowania.",
    terms_url="https://datacatalog.worldbank.org/public-licenses#cc-by",
    public_projection="ALLOW",
    note="CC BY 4.0 default for World Bank datasets; no endorsement may be implied; national accounts and population only, with the WDI data providers named in the attribution.",
)


def economies(data: Any) -> dict[str, dict[str, str]]:
    """ISO3 → {iso2, name, region, income} for economies only (aggregates have region.id == 'NA')."""
    if not isinstance(data, list) or len(data) != 2 or not isinstance(data[1], list):
        raise SchemaError("ROOT_TYPE", "worldbank.country")
    out = {}
    for index, row in enumerate(data[1]):
        if not isinstance(row, dict):
            raise SchemaError("ROW_TYPE", "worldbank.country[%d]" % index)
        region = (row.get("region") or {}).get("id")
        iso3, iso2 = row.get("id"), row.get("iso2Code")
        # iso2 becomes series.geo and, in the portal export, a file name: ISO 3166-1 alpha-2 letters only
        if region in (None, "", "NA") or not (isinstance(iso3, str) and len(iso3) == 3 and isinstance(iso2, str)
                                              and re.fullmatch(r"[A-Z]{2}", iso2)):
            continue
        out[iso3] = {"iso2": iso2, "name": clean_text(row.get("name"), 120) or iso3,
                     "region": clean_text((row.get("region") or {}).get("value"), 80) or "",
                     "income": clean_text((row.get("incomeLevel") or {}).get("value"), 60) or ""}
    return out


def _count(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and len(value) <= 19 and value.isascii() and value.isdigit():
        return int(value)
    return None


def page_gap(header: Any, rows: Any) -> dict[str, int] | None:
    """GI-I19: the answer is complete only when it is page 1 of 1 and lists as many rows as its declared total.

    per_page is a request, not a guarantee; a second page or a short list is reported (PARTIAL), never a full success."""
    if not isinstance(header, dict) or not isinstance(rows, list):
        raise SchemaError("ROOT_TYPE", "worldbank.page")
    page, pages, total = (_count(header.get(key)) for key in ("page", "pages", "total"))
    # Only the first page was requested. A contradictory envelope is not a
    # partial first page: do not write rows from it into the current revision.
    if page != 1 or pages is None or pages < 1 or total is None or total < len(rows):
        raise SchemaError("PAGINATION", "worldbank.page")
    if pages > 1 or total > len(rows):
        return {"pages": pages, "total": total, "rows": len(rows)}
    return None


Bounds = Tuple[Optional[Decimal], Optional[Decimal]]   # (lowest, highest) a value may have, inclusive; None: no such bound
NO_BOUNDS: Bounds = (None, None)
SHARE: Bounds = (Decimal(0), Decimal(100))         # a part of a whole, in %
NON_NEGATIVE: Bounds = (Decimal(0), None)


def invariant_conflict(code: str, bounds: Bounds, value_text: str) -> str | None:
    """GI-I39: the reason (INVARIANT:<code>:<range>) when the value lies outside what the indicator's definition allows.
    Compared as the exact decimal text that is stored. A value that is not a finite number is the store's to refuse."""
    low, high = bounds
    value = Decimal(value_text)
    if not value.is_finite() or ((low is None or value >= low) and (high is None or value <= high)):
        return None
    span = ("%s..%s" % (low, high)) if low is not None and high is not None else (">=%s" % low if low is not None else "<=%s" % high)
    return "INVARIANT:%s:%s" % (code, span)


class WorldBankCoreIndicators(SourceAdapter):
    source_id = "worldbank-wdi-core"
    title = "Bank Światowy — ludność i PKB wszystkich gospodarek"
    publisher = "World Bank"
    homepage = "https://data.worldbank.org/"
    documentation_url = "https://datahelpdesk.worldbank.org/knowledgebase/articles/889392-about-the-indicators-api-documentation"
    allowed_hosts = ("api.worldbank.org",)
    parser_version = "worldbank-wdi/1"
    domain = "economy"
    rights = WB_RIGHTS
    schedule = SchedulePolicy(interval_seconds=24 * 3600, freshness_seconds=7 * 86400)
    limits = Limits(minimum_interval_seconds=1.0, timeout_seconds=60.0, max_requests_per_run=9, max_response_bytes=8_000_000)
    INDICATORS = {
        "SP.POP.TOTL": ("LEVEL", "osoby", "Ludność ogółem", "NOT_APPLICABLE"),
        "NY.GDP.MKTP.CD": ("LEVEL", "USD (ceny bieżące)", "PKB, USD w cenach bieżących", "NOMINAL"),
        "NY.GDP.MKTP.KD.ZG": ("YOY_CHANGE_PCT", "% r/r", "Wzrost PKB (ceny stałe)", "REAL"),
        "NY.GDP.PCAP.CD": ("LEVEL", "USD na mieszkańca", "PKB na mieszkańca, USD w cenach bieżących", "NOMINAL"),
        # added 2026-11-25; provenance checked via /v2/indicator/{code} (WB national accounts, WB SDG7 electrification, WB PIP)
        "NY.GNP.PCAP.CD": ("LEVEL", "USD na mieszkańca", "DNB na mieszkańca (metoda Atlas), USD", "NOMINAL"),
        "NE.TRD.GNFS.ZS": ("SHARE_OF_GDP_PCT", "% PKB", "Handel (eksport + import) w % PKB", "NOT_APPLICABLE"),
        "EG.ELC.ACCS.ZS": ("SHARE_OF_POPULATION_PCT", "% ludności", "Dostęp do elektryczności", "NOT_APPLICABLE"),
        "SI.POV.DDAY": ("SHARE_OF_POPULATION_PCT", "% ludności", "Ubóstwo skrajne (3,00 USD dziennie, PPP 2021)", "NOT_APPLICABLE"),
    }
    # GI-I39: what each indicator's definition allows, listed for every indicator (also when nothing is bounded). Not one
    # global rule: growth can be negative or above 100%, trade (exports + imports) can exceed 100% of GDP. A value outside
    # is rejected with its reason and never stored; the earlier value stays current.
    BOUNDS: Mapping[str, Bounds] = {
        "SP.POP.TOTL": NON_NEGATIVE,          # a number of people
        "NY.GDP.MKTP.CD": NON_NEGATIVE,       # a value of output, USD
        "NY.GDP.MKTP.KD.ZG": NO_BOUNDS,       # growth rate: negative in a recession, above 100% possible
        "NY.GDP.PCAP.CD": NON_NEGATIVE,
        "NY.GNP.PCAP.CD": NON_NEGATIVE,
        "NE.TRD.GNFS.ZS": NON_NEGATIVE,       # exports + imports in % of GDP: often above 100
        "EG.ELC.ACCS.ZS": SHARE,              # share of the population
        "SI.POV.DDAY": SHARE,                 # share of the population
    }
    YEARS = 6
    observation_dates = "DATASET"          # GI-I36: lastupdated dates the whole indicator, not each year's value
    FIRST_YEAR: int | None = None
    LAST_YEAR: int | None = None

    def run(self, ctx: RunContext) -> None:
        data, _ = ctx.get_json(API + "country?format=json&per_page=400")
        known = economies(data)
        if len(known) < 150:
            raise SchemaError("TOO_FEW_ECONOMIES", "worldbank.country")
        not_read: dict[str, dict[str, int]] = {}
        gap = page_gap(data[0], data[1])
        if gap:
            not_read["country"] = gap
        today = ctx.today_warsaw()
        last = min(today.year, self.LAST_YEAR) if self.LAST_YEAR is not None else today.year
        first = self.FIRST_YEAR if self.FIRST_YEAR is not None else last - self.YEARS
        for code, (measure, unit, name, basis) in self.INDICATORS.items():
            rows, response = ctx.get_json(API + "country/all/indicator/%s?format=json&per_page=20000&date=%d:%d" % (code, first, last))
            if not isinstance(rows, list) or len(rows) != 2 or not isinstance(rows[0], dict):
                raise SchemaError("ROOT_TYPE", "worldbank." + code)
            updated = clean_text(rows[0].get("lastupdated"), 20)
            gap = page_gap(rows[0], rows[1])
            if gap:
                not_read[code] = gap
            seen: set[str] = set()
            with ctx.unit():
                for index, row in enumerate(rows[1] or []):
                    where = "worldbank.%s[%d]" % (code, index)
                    iso3 = row.get("countryiso3code") if isinstance(row, dict) else None
                    if iso3 not in known:
                        continue                                    # aggregates and unknown codes are not countries
                    # GI-I19/I34: the row states its indicator (the API always sends indicator.id); a row of another or of no
                    # stated indicator is never stored under the code that was asked for. A stated ISO2 country must be the
                    # economy of the ISO3 code (the ISO3 code alone identifies it when the country object is absent).
                    indicator, country = row.get("indicator"), row.get("country")
                    expected = {"indicator": code}
                    stated = {"indicator": indicator.get("id")} if isinstance(indicator, dict) else {}
                    if isinstance(country, dict) and "id" in country:
                        expected["country"], stated["country"] = known[iso3]["iso2"], country["id"]
                    conflict = identity_conflict(expected, stated)
                    if conflict:
                        ctx.reject(where, "SERIES_IDENTITY:" + conflict)
                        continue
                    year, value = row.get("date"), row.get("value")
                    if not (isinstance(year, str) and len(year) == 4 and year.isascii() and year.isdigit()) or not first <= int(year) <= last:
                        ctx.reject(where, "PERIOD")
                        continue
                    if value is None:
                        continue                                    # not published: never stored as zero
                    if isinstance(value, bool) or not isinstance(value, (int, float)):
                        ctx.reject(where, "FIELD_TYPE")
                        continue
                    value_text = repr(value) if isinstance(value, float) else str(value)
                    conflict = invariant_conflict(code, self.BOUNDS.get(code, NO_BOUNDS), value_text)
                    if conflict:
                        ctx.reject(where, conflict)
                        continue
                    series_id = "worldbank:%s:%s" % (code, iso3)
                    if series_id not in seen:
                        seen.add(series_id)
                        economy = known[iso3]
                        ctx.put_series(Series(series_id=series_id, source_id=self.source_id, source_series_key="%s/%s" % (code, iso3),
                                              name="%s — %s" % (name, economy["name"]), unit=unit, frequency="A", geo=economy["iso2"],
                                              measure=measure, price_basis=basis, source_url=API + "country/%s/indicator/%s" % (iso3, code),
                                              definition="World Development Indicators, %s." % code,
                                              metadata={"iso3": iso3, "region": economy["region"], "income": economy["income"],
                                                        "human_url": "https://data.worldbank.org/indicator/%s?locations=%s" % (code, economy["iso2"]),
                                                        "dataset_updated_at": updated or None}))
                    ctx.put_observation(Observation(series_id=series_id, period=year, period_start=year + "-01-01", period_end=year + "-12-31",
                                                    value_text=value_text,
                                                    response_sha256=response.sha256, status_flag=(row.get("obs_status") or None)))
        ctx.check_values({code: "worldbank:%s:*" % code for code in self.INDICATORS}, "%d-01-01" % first)
        if not_read:
            ctx.notes["pages_not_read"] = not_read
            ctx.mark_partial("MORE_PAGES")
        if ctx.counters.rejected and not ctx.processed:
            ctx.mark_partial("ALL_ROWS_REJECTED", retry_early=False)   # V51 R40-03: as ECB (R39-03) — values that all fail are not "no change"
