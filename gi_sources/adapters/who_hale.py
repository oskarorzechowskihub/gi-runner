"""Official WHO estimates of healthy life expectancy at birth by country."""

from datetime import date
from math import isfinite
from urllib.parse import urlencode

from ..adapter import Limits, Rights, RunContext, SchedulePolicy, SchemaError, SourceAdapter
from ..store import Observation, Series, parse_utc
from .worldbank import API as WB_API, economies


WHO_API = "https://ghoapi.azureedge.net/api/WHOSIS_000002"
INDICATOR = "https://data.who.int/indicators/i/48D9B0C/C64284D"
TERMS = "https://data.who.int/about/data/terms-and-conditions"
# WHO's own citation pattern for data.who.int: organisation, year, site, item [type], address, (Accessed on <date>).
CITATION = ("World Health Organization%s data.who.int, Healthy life expectancy at birth (years) [Indicator]. "
            + INDICATOR + "%s. CC BY 4.0. Wybór danych: GI.")
ATTRIBUTION = CITATION % (",", "")
MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November",
          "December")


class WhoHealthyLifeExpectancy(SourceAdapter):
    source_id = "who-hale"
    title = "WHO — oczekiwana długość życia w zdrowiu"
    publisher = "World Health Organization"
    homepage = INDICATOR
    documentation_url = "https://www.who.int/data/gho/info/gho-odata-api"
    allowed_hosts = ("ghoapi.azureedge.net", "api.worldbank.org")
    parser_version = "who-hale/1"
    domain = "health"
    rights = Rights(
        ref="gi_sources/rights/SOURCE_RIGHTS_SUPPLEMENT_V1.json#who-hale",
        attribution=ATTRIBUTION, terms_url=TERMS, public_projection="ALLOW",
        note="Official national estimates for both sexes. Follow the source citation and additional WHO terms.",
    )
    schedule = SchedulePolicy(interval_seconds=7 * 86400, freshness_seconds=14 * 86400)
    limits = Limits(minimum_interval_seconds=1, timeout_seconds=30, max_requests_per_run=2,
                    max_response_bytes=4_000_000)

    def cite(self, accessed: str | None = None) -> str:
        if not accessed:
            return ATTRIBUTION
        day = parse_utc(accessed)
        return CITATION % (" %d" % day.year, " (Accessed on %d %s %d)" % (day.day, MONTHS[day.month - 1], day.year))

    def run(self, ctx: RunContext) -> None:
        geo_data, _ = ctx.get_json(WB_API + "country?format=json&per_page=400")
        countries = economies(geo_data)
        if len(countries) < 150:
            raise SchemaError("TOO_FEW_ECONOMIES", "who-hale.country-codes")
        year = ctx.today_warsaw().year
        start = year - 6
        query = urlencode({"$filter": "SpatialDimType eq 'COUNTRY' and Dim1 eq 'SEX_BTSX' "
                                      f"and TimeDim ge {start} and TimeDim le {year}",
                           "$top": 1000})
        data, response = ctx.get_json(WHO_API + "?" + query)
        rows = data.get("value") if isinstance(data, dict) else None
        if not isinstance(rows, list) or not rows or len(rows) >= 1000 or data.get("@odata.nextLink"):
            raise SchemaError("WHO_HALE_INCOMPLETE", WHO_API)

        estimates = {}
        for index, row in enumerate(rows):
            where = f"who-hale[{index}]"
            if not isinstance(row, dict):
                ctx.reject(where, "ROW_TYPE")
                continue
            country, period, value = row.get("SpatialDim"), row.get("TimeDim"), row.get("NumericValue")
            if (row.get("SpatialDimType") != "COUNTRY" or row.get("Dim1") != "SEX_BTSX"
                    or not isinstance(country, str) or country not in countries):
                ctx.reject(where, "NOT_A_NATIONAL_TOTAL")
                continue
            if type(period) is not int or not start <= period <= year:
                ctx.reject(where, "PERIOD")
                continue
            if value is None:
                continue
            if type(value) not in (int, float) or not isfinite(value) or not 0 < value <= 125:
                ctx.reject(where, "ESTIMATE")
                continue
            key = country, period
            if key in estimates and estimates[key] != value:
                raise SchemaError("WHO_HALE_CONFLICT", where)
            estimates[key] = value

        if not estimates:
            raise SchemaError("WHO_HALE_NO_ESTIMATES", WHO_API)
        stored = set()
        with ctx.unit():
            for (country, period), value in sorted(estimates.items()):
                key = f"who:hale:birth:{country}"
                if key not in stored:
                    economy = countries[country]
                    ctx.put_series(Series(
                        series_id=key, source_id=self.source_id, source_series_key=country,
                        name="Oczekiwana długość życia w zdrowiu (estymata WHO) — " + economy["name"],
                        unit="lata", frequency="A", geo=economy["iso2"], measure="LEVEL",
                        source_url=WHO_API, definition="HALE przy urodzeniu, obie płcie. Przedziały w źródle.",
                        metadata={"human_url": INDICATOR, "iso3": country},
                    ))
                    stored.add(key)
                ctx.put_observation(Observation(
                    series_id=key, period=str(period), period_start=date(period, 1, 1).isoformat(),
                    period_end=date(period, 12, 31).isoformat(), value_text=str(value),
                    response_sha256=response.sha256,
                ))
