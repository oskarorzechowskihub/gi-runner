"""Recent board approvals from the World Bank Projects & Operations catalog."""
from __future__ import annotations

from datetime import date, timedelta
import re
from urllib.parse import urlencode

from ..adapter import Limits, Rights, RunContext, SchedulePolicy, SchemaError, SourceAdapter, clean_text
from ..store import Record

CATALOG = "https://datacatalog.worldbank.org/search/dataset/0037800/world-bank-projects-operations"
API = "https://search.worldbank.org/api/v3/projects"
PROFILE = "https://projects.worldbank.org/en/projects-operations/project-detail/"
APPROVED_STATES = {"Active", "Closed"}
PAGE_SIZE = 120


def approval_date(value: object) -> date | None:
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d\d-\d\d(?:T00:00:00Z)?", value):
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


class WorldBankProjects(SourceAdapter):
    source_id = "worldbank-projects"
    title = "Bank Światowy — decyzje o finansowaniu projektów"
    publisher = "World Bank"
    homepage = CATALOG
    documentation_url = API
    allowed_hosts = ("search.worldbank.org",)
    parser_version = "worldbank-projects/1"
    domain = "development-projects"
    rights = Rights(
        ref="gi_sources/rights/SOURCE_RIGHTS_SUPPLEMENT_V1.json#worldbank-projects",
        attribution="Źródło: Bank Światowy, Projects & Operations (CC BY 4.0). Wybór i opis GI.",
        terms_url=CATALOG,
        public_projection="ALLOW",
        note="One economy per project. Board approval date only. No personnel, abstracts or documents.",
    )
    schedule = SchedulePolicy(interval_seconds=6 * 3600, freshness_seconds=36 * 3600)
    limits = Limits(minimum_interval_seconds=1.5, timeout_seconds=20.0, max_requests_per_run=2, max_response_bytes=1_000_000)

    def run(self, ctx: RunContext) -> None:
        today = ctx.today_warsaw()
        first = today - timedelta(days=30)
        seen: dict[str, Record] = {}
        oldest = today
        reached_end = False
        for offset in (0, PAGE_SIZE):
            url = API + "?" + urlencode({
                "format": "json", "rows": PAGE_SIZE, "os": offset,
                "status_exact": "Active^Closed", "sort": "boardapprovaldate", "order": "desc",
                "fl": "id,boardapprovaldate,status,project_name,countrycode,regionname",
            })
            data, receipt = ctx.get_json(url)
            projects = data.get("projects") if isinstance(data, dict) else None
            if not isinstance(projects, dict) or data.get("os") not in (offset, str(offset)) or not projects or len(projects) > PAGE_SIZE:
                raise SchemaError("PROJECT_LIST", "worldbank.projects")
            eligible = 0
            for key, item in projects.items():
                if not isinstance(item, dict) or key != item.get("id") or not re.fullmatch(r"P\d{6}", key):
                    ctx.reject("worldbank.projects", "PROJECT_ID")
                    continue
                approved = approval_date(item.get("boardapprovaldate"))
                lifecycle = item.get("status")
                if not approved or approved > today or not isinstance(lifecycle, str) or lifecycle not in APPROVED_STATES:
                    ctx.reject(key, "APPROVAL_OR_STATUS")
                    continue
                oldest = min(oldest, approved)
                eligible += 1
                if approved < first:
                    continue
                codes = item.get("countrycode")
                if not (isinstance(codes, list) and len(codes) == 1 and isinstance(codes[0], str) and re.fullmatch(r"[A-Z]{2}", codes[0])):
                    ctx.reject(key, "SINGLE_ECONOMY_REQUIRED")
                    continue
                title = clean_text(item.get("project_name"), 300)
                if not title:
                    ctx.reject(key, "PROJECT_TITLE")
                    continue
                row = Record(canonical_id="worldbank:project:" + key, record_type="worldbank_project_approval",
                             source_id=self.source_id, source_record_id=key, title=title,
                             document_url=PROFILE + key, api_url=url, occurred_at=approved.isoformat(), status=lifecycle,
                             payload={"project_id": key, "geo": codes[0], "region": clean_text(item.get("regionname"), 100)},
                             response_sha256=receipt.sha256)
                previous = seen.get(key)
                if previous and (previous.title, previous.occurred_at, previous.status, previous.payload) != (
                    row.title, row.occurred_at, row.status, row.payload):
                    raise SchemaError("CONFLICTING_PROJECT", key)
                seen.setdefault(key, row)
            if eligible == 0:
                raise SchemaError("NO_APPROVAL_DATES", "worldbank.projects")
            if len(projects) < PAGE_SIZE or oldest < first:
                reached_end = True
                break
        with ctx.unit():
            for row in seen.values():
                ctx.put_record(row)
        ctx.notes["board_approval_since"] = first.isoformat()
        ctx.notes["oldest_date_in_response"] = oldest.isoformat()
        if not reached_end:
            ctx.mark_partial("WORLD_BANK_PROJECT_PAGE_LIMIT")
