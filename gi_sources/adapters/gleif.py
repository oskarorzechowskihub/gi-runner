"""Aggregate issued LEIs for active general-category entities in selected countries."""

from urllib.parse import urlencode

from ..adapter import Limits, Rights, RunContext, SchedulePolicy, SchemaError, SourceAdapter
from ..store import Observation, Series


API = "https://api.gleif.org/api/v1/lei-records"
DOCS = "https://www.gleif.org/en/lei-data/gleif-api/"
TERMS = "https://www.gleif.org/en/meta/lei-data-terms-of-use"
ATTRIBUTION = "Źródło: Global LEI Index, GLEIF (CC0 1.0). Agregacja GI."
COUNTRIES = ("GH", "KE", "MZ", "RW", "SN", "TZ", "UG", "ZW", "BD", "LK", "NP")
FILTERS = {"registration.status": "ISSUED", "entity.status": "ACTIVE", "entity.category": "GENERAL"}


class GleifIssuedLeiCounts(SourceAdapter):
    source_id = "gleif-issued-lei-counts"
    title = "GLEIF — ważne LEI aktywnych podmiotów"
    publisher = "Global Legal Entity Identifier Foundation"
    homepage = DOCS
    documentation_url = DOCS
    allowed_hosts = ("api.gleif.org",)
    parser_version = "gleif-issued-lei-counts/1"
    domain = "companies"
    rights = Rights(
        ref="gi_sources/rights/SOURCE_RIGHTS_SUPPLEMENT_V1.json#gleif-issued-lei-counts",
        attribution=ATTRIBUTION, terms_url=TERMS, public_projection="ALLOW",
        note="Aggregate query total only. Excludes addresses, names, ownership, funds and sole proprietors.",
    )
    schedule = SchedulePolicy(interval_seconds=86400, freshness_seconds=3 * 86400)
    limits = Limits(minimum_interval_seconds=1, timeout_seconds=20, max_requests_per_run=len(COUNTRIES),
                    max_response_bytes=80_000)

    def run(self, ctx: RunContext) -> None:
        day = ctx.today_warsaw().isoformat()
        observations = []
        for country in COUNTRIES:
            filters = {**FILTERS, "entity.legalAddress.country": country}
            url = API + "?" + urlencode({**{f"filter[{key}]": value for key, value in filters.items()}, "page[size]": 1})
            data, receipt = ctx.get_json(url)
            try:
                total = data["meta"]["pagination"]["total"]
                rows = data["data"]
                if type(total) is not int or total < 0 or not isinstance(rows, list) or len(rows) != min(total, 1):
                    raise ValueError("unexpected page size or total")
                if rows:
                    attrs = rows[0]["attributes"]
                    entity = attrs["entity"]
                    if (entity["legalAddress"]["country"] != country or entity["status"] != "ACTIVE"
                            or entity["category"] != "GENERAL" or attrs["registration"]["status"] != "ISSUED"):
                        raise ValueError("returned record does not match the requested filters")
            except (KeyError, TypeError, ValueError, IndexError) as exc:
                raise SchemaError("GLEIF_UNVERIFIED_TOTAL", country) from exc
            observations.append((country, total, receipt.sha256, url))

        with ctx.unit():
            for country, total, digest, url in observations:
                series_id = f"gleif:issued-lei:{country}"
                ctx.put_series(Series(
                    series_id=series_id, source_id=self.source_id, source_series_key=country,
                    name="Aktywne podmioty z ważnym LEI", unit="identyfikatory", frequency="D", geo=country,
                    measure="LEVEL", source_url=url,
                    definition="Wydane LEI aktywnych podmiotów kategorii GENERAL według kraju adresu rejestrowego.",
                    metadata={"human_url": DOCS},
                ))
                ctx.put_observation(Observation(
                    series_id=series_id, period=day, period_start=day, period_end=day,
                    value_text=str(total), response_sha256=digest,
                ))
