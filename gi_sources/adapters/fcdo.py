"""Public timestamps of FCDO travel advice updates for selected countries."""
from datetime import datetime, timedelta
import re
from urllib.parse import urlencode

from ..adapter import Limits, Rights, RunContext, SchedulePolicy, SchemaError
from ..adapter import SourceAdapter
from ..store import Record

HOME = "https://www.gov.uk"
PREFIX = "/foreign-travel-advice/"
API = HOME + "/api/search.json"
DOCS = HOME + "/help/reuse-govuk-content"
LICENCE = "https://www.nationalarchives.gov.uk/doc/open-government-licence/version/3/"
ATTRIBUTION = "Źródło: Foreign, Commonwealth & Development Office, GOV.UK. Contains public sector information licensed under the Open Government Licence v3.0."
COUNTRIES = {
    "bangladesh": "BD", "cambodia": "KH", "comoros": "KM", "ecuador": "EC", "ethiopia": "ET",
    "fiji": "FJ", "ghana": "GH", "kenya": "KE", "laos": "LA", "madagascar": "MG", "malawi": "MW",
    "mauritius": "MU", "mexico": "MX", "mozambique": "MZ", "namibia": "NA", "nepal": "NP",
    "niger": "NE", "pakistan": "PK", "peru": "PE", "rwanda": "RW", "senegal": "SN",
    "sierra-leone": "SL", "sri-lanka": "LK", "tanzania": "TZ", "uganda": "UG", "zambia": "ZM",
    "zimbabwe": "ZW",
}
STAMP = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")
# The format currently contains about 226 pages across all countries. A single
# bounded query lets us cover the lookback without re-polling a permanently full first page.
CAPACITY = 250


class FcdoAdviceUpdates(SourceAdapter):
    source_id = "fcdo-advice-updates"
    title = "FCDO — aktualizacje komunikatów podróżnych"
    publisher = "Foreign, Commonwealth & Development Office"
    homepage = HOME + PREFIX.rstrip("/")
    documentation_url = DOCS
    allowed_hosts = ("www.gov.uk",)
    parser_version = "fcdo-advice-updates/2"
    domain = "governments"
    rights = Rights(
        ref="gi_sources/rights/SOURCE_RIGHTS_SUPPLEMENT_V1.json#fcdo-advice-updates",
        attribution=ATTRIBUTION, terms_url=LICENCE, public_projection="ALLOW",
        note="Official update timestamp and link only. No travel recommendations, advisory body or inferred event.",
    )
    schedule = SchedulePolicy(interval_seconds=6 * 3600, freshness_seconds=24 * 3600)
    limits = Limits(minimum_interval_seconds=1, timeout_seconds=20, max_requests_per_run=1, max_response_bytes=200_000)

    def run(self, ctx: RunContext) -> None:
        url = API + "?" + urlencode({"filter_format": "travel_advice", "order": "-public_timestamp",
                                     "fields": "title,link,public_timestamp", "count": CAPACITY})
        data, receipt = ctx.get_json(url)
        rows = data.get("results") if isinstance(data, dict) else None
        if not isinstance(rows, list) or not rows or len(rows) > CAPACITY:
            raise SchemaError("FCDO_UNEXPECTED_RESULTS", API)
        total = data.get("total")
        if total is not None and (type(total) is not int or total < len(rows)):
            raise SchemaError("FCDO_UNEXPECTED_TOTAL", API)
        now = datetime.fromisoformat(ctx.now_text())
        since = now - timedelta(days=14)
        oldest = now
        valid = advice = 0
        with ctx.unit():
            for index, row in enumerate(rows):
                where = f"fcdo[{index}]"
                if not isinstance(row, dict):
                    ctx.reject(where, "ROW_TYPE")
                    continue
                when = row.get("public_timestamp")
                try:
                    if not isinstance(when, str) or not STAMP.fullmatch(when):
                        raise ValueError
                    updated = datetime.fromisoformat(when)
                    if updated > now:
                        raise ValueError
                except ValueError:
                    ctx.reject(where, "TIMESTAMP")
                    continue
                valid += 1
                oldest = min(oldest, updated)
                link, title = row.get("link"), row.get("title")
                if isinstance(link, str) and link.startswith(PREFIX):
                    advice += 1
                if updated < since or not isinstance(link, str) or not link.startswith(PREFIX):
                    continue
                country = COUNTRIES.get(link[len(PREFIX):])
                if not country:
                    continue                                   # not one of the selected countries
                if not isinstance(title, str) or not title.endswith(" travel advice") or len(title) > 120:
                    ctx.reject(where, "TITLE")                 # V51 R39-07: a selected country's update is reported, not skipped
                    continue
                key = country + ":" + when
                ctx.put_record(Record(
                    canonical_id="fcdo:travel-update:" + key, record_type="fcdo_advice_update",
                    source_id=self.source_id, source_record_id=key, payload={"geo": country},
                    title="Aktualizacja komunikatu FCDO · " + title.removesuffix(" travel advice"),
                    occurred_at=when, published_at=when, status="OPUBLIKOWANO_AKTUALIZACJĘ",
                    document_url=HOME + link, api_url=url, response_sha256=receipt.sha256,
                ))
            if not valid:
                raise SchemaError("FCDO_NO_VALID_TIMESTAMPS", API)
            if not advice:
                # V51 R39-07: every country page of the format moved elsewhere: nothing could be matched, not "no update"
                raise SchemaError("FCDO_NO_ADVICE_LINKS", API)
        truncated = total > len(rows) if total is not None else len(rows) == CAPACITY
        if truncated and oldest >= since:
            # V51 R49-01: the next run asks the same bounded query (no cursor) and cannot read further: no early retry. An
            # answer shorter than that query and than its own total is the provider's trouble, not the capacity of the query.
            ctx.mark_partial("FCDO_RECENT_FEED_LIMIT" if len(rows) == CAPACITY else "INCONSISTENT_TOTAL", retry_early=False)
