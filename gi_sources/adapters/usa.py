"""United States official finance data: U.S. Treasury Fiscal Data — Debt to the Penny (daily).

Rights (checked live 2026-11-25, https://fiscaldata.treasury.gov/api-documentation/ "License and Authorization"): "The data is
offered free, without restriction, and available to copy, adapt, redistribute, or otherwise use for non-commercial or commercial
purposes." No API key; api.fiscaldata.treasury.gov serves no robots.txt, fiscaldata.treasury.gov/robots.txt allows all.
One request per run (last ~400 days, one page), every 12 hours; amounts are stored as the exact decimal text published.
"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal, InvalidOperation
from typing import Mapping

from ..adapter import Limits, Rights, RunContext, SchedulePolicy, SchemaError, SourceAdapter, date_text
from ..store import Observation, Series

API = "https://api.fiscaldata.treasury.gov/services/api/fiscal_service/v2/accounting/od/debt_to_penny"
SUPPLEMENT = "gi_sources/rights/SOURCE_RIGHTS_SUPPLEMENT_V1.json#"


class UsTreasuryDebtToPenny(SourceAdapter):
    source_id = "us-treasury-debt-to-penny"
    title = "Departament Skarbu USA — dług publiczny (dziennie)"
    publisher = "U.S. Department of the Treasury, Bureau of the Fiscal Service"
    homepage = "https://fiscaldata.treasury.gov/datasets/debt-to-the-penny/"
    documentation_url = "https://fiscaldata.treasury.gov/api-documentation/"
    allowed_hosts = ("api.fiscaldata.treasury.gov",)
    parser_version = "us-treasury-dtp/1"
    domain = "public-finance"
    rights = Rights(ref=SUPPLEMENT + "us-treasury-debt-to-penny", attribution="Źródło: U.S. Treasury, Fiscal Data — Debt to the Penny",
                    terms_url="https://fiscaldata.treasury.gov/api-documentation/", public_projection="ALLOW",
                    note="Fiscal Data: free, without restriction, commercial use allowed.")
    schedule = SchedulePolicy(interval_seconds=12 * 3600, freshness_seconds=7 * 86400)
    limits = Limits(minimum_interval_seconds=1.0, timeout_seconds=30.0, max_requests_per_run=1, max_response_bytes=2_000_000)
    FIELDS = {
        "tot_pub_debt_out_amt": ("total", "Dług publiczny USA ogółem"),
        "debt_held_public_amt": ("held_by_public", "Dług publiczny USA w rękach publicznych"),
        "intragov_hold_amt": ("intragovernmental", "Dług publiczny USA wewnątrzrządowy"),
    }
    # GI-I39: what one day's three amounts must satisfy. Each amount is an outstanding debt (never negative), and the
    # total is the sum of the two holder groups — up to the rounding of the published texts (half a unit of the last
    # digit of each). A day that breaks one is rejected whole (no amount of it is stored, the earlier reading stays);
    # a day without one of the amounts is not checked (a missing amount is not zero).
    NON_NEGATIVE = ("total", "held_by_public", "intragovernmental")
    SUMS = {"total": ("held_by_public", "intragovernmental")}
    DAYS = 400

    def run(self, ctx: RunContext) -> None:
        since = (ctx.today_warsaw() - timedelta(days=self.DAYS)).isoformat()
        data, response = ctx.get_json(API + "?filter=record_date:gte:%s&sort=-record_date&page%%5Bsize%%5D=1000" % since)
        rows = data.get("data") if isinstance(data, dict) else None
        meta = data.get("meta") if isinstance(data, dict) else None
        if not isinstance(rows, list) or not isinstance(meta, dict):
            raise SchemaError("ROOT_TYPE", "treasury")
        pages, count = meta.get("total-pages"), meta.get("total-count")
        page_count = meta.get("count", len(rows))
        if (type(pages) is not int or type(count) is not int or count != len(rows)
                or type(page_count) is not int or page_count != len(rows)
                or pages not in (0, 1) or (rows and pages != 1)):
            raise SchemaError("PAGINATION", "treasury")                # a second page would mean rows were cut off
        if not rows:
            raise SchemaError("EMPTY_RESULT", "treasury")              # V51 R39-05: 400 days of a daily series are never empty
        for field, (key, name) in self.FIELDS.items():
            ctx.put_series(Series(series_id="us-treasury:debt:" + key, source_id=self.source_id, source_series_key="debt_to_penny/" + field,
                                  name=name, unit="USD", frequency="D", geo="US", measure="LEVEL", price_basis="NOMINAL", source_url=API,
                                  definition="Debt to the Penny, pole %s (stan na dzień roboczy)." % field, metadata={"human_url": self.homepage}))
        today = ctx.today_warsaw().isoformat()
        accepted = 0
        with ctx.unit():
            for index, row in enumerate(rows):
                where = "treasury[%d]" % index
                try:
                    day = date_text(row.get("record_date") if isinstance(row, dict) else None, where + ".record_date")
                except SchemaError as error:
                    ctx.reject(where, error.code)
                    continue
                if day is None or day > today:
                    ctx.reject(where, "DATE")
                    continue
                amounts: dict[str, str] = {}
                for field, (key, _name) in self.FIELDS.items():
                    text = row.get(field)
                    if text in (None, "", "null"):
                        continue                                       # not published: never stored as zero
                    try:
                        float(text)
                    except (TypeError, ValueError):
                        ctx.reject(where + "." + field, "FIELD_TYPE")
                        continue
                    amounts[key] = str(text)
                conflict = self.invariant_conflict(amounts)
                if conflict:
                    ctx.reject(where, conflict)
                    if conflict.startswith("INVARIANT:total="):
                        ctx.mark_partial("INCONSISTENT_TOTAL", retry_early=False)
                    continue
                for key, text in amounts.items():
                    ctx.put_observation(Observation(series_id="us-treasury:debt:" + key, period=day, period_start=day, period_end=day,
                                                    value_text=text, response_sha256=response.sha256))
                    accepted += 1
        if rows and not accepted and not ctx.partial_reason:
            ctx.mark_partial("ALL_ROWS_REJECTED", retry_early=False)   # V51 R39-03: days that all fail the format are not "no change"
        if not ctx.partial_reason:
            # V51 R57-01: a field renamed at the source reads as "not published" on every day, so its series lost all values
            # without one rejection while the other two kept the run OK — as the World Bank and GUS BDL (R52-GI-131).
            ctx.check_values({key: "us-treasury:debt:" + key for key, _name in self.FIELDS.values()}, since)

    @classmethod
    def invariant_conflict(cls, amounts: Mapping[str, str]) -> str | None:
        """GI-I39: the first invariant of the day that its amounts break (INVARIANT:<rule>), or None. Exact decimals; an
        amount that is no finite number is left to the store (VALUE_RANGE) and checks nothing."""
        numbers: dict[str, Decimal] = {}
        for key, text in amounts.items():
            try:
                number = Decimal(text.strip())
            except InvalidOperation:
                continue
            if number.is_finite():
                numbers[key] = number
        for key in cls.NON_NEGATIVE:
            if key in numbers and numbers[key] < 0:
                return "INVARIANT:%s>=0" % key
        for total, parts in cls.SUMS.items():
            if total in numbers and all(part in numbers for part in parts):
                terms = [numbers[total]] + [numbers[part] for part in parts]
                tolerance = sum(Decimal(1).scaleb(term.as_tuple().exponent) / 2 for term in terms)
                if abs(numbers[total] - sum(numbers[part] for part in parts)) > tolerance:
                    return "INVARIANT:%s=%s" % (total, "+".join(parts))
        return None
