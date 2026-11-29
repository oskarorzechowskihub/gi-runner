"""United States official finance data: U.S. Treasury Fiscal Data — Debt to the Penny (daily).

Rights (checked live 2026-11-25, https://fiscaldata.treasury.gov/api-documentation/ "License and Authorization"): "The data is
offered free, without restriction, and available to copy, adapt, redistribute, or otherwise use for non-commercial or commercial
purposes." No API key; api.fiscaldata.treasury.gov serves no robots.txt, fiscaldata.treasury.gov/robots.txt allows all.
One request per run (last ~400 days, one page), every 12 hours; amounts are stored as the exact decimal text published.
"""
from __future__ import annotations

from datetime import timedelta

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
    DAYS = 400

    def run(self, ctx: RunContext) -> None:
        since = (ctx.today_warsaw() - timedelta(days=self.DAYS)).isoformat()
        data, response = ctx.get_json(API + "?filter=record_date:gte:%s&sort=-record_date&page%%5Bsize%%5D=1000" % since)
        rows = data.get("data") if isinstance(data, dict) else None
        meta = data.get("meta") if isinstance(data, dict) else None
        if not isinstance(rows, list) or not isinstance(meta, dict):
            raise SchemaError("ROOT_TYPE", "treasury")
        if meta.get("total-pages") not in (0, 1) or meta.get("total-count") != len(rows):
            raise SchemaError("PAGINATION", "treasury")                # a second page would mean rows were cut off
        for field, (key, name) in self.FIELDS.items():
            ctx.put_series(Series(series_id="us-treasury:debt:" + key, source_id=self.source_id, source_series_key="debt_to_penny/" + field,
                                  name=name, unit="USD", frequency="D", geo="US", measure="LEVEL", price_basis="NOMINAL", source_url=API,
                                  definition="Debt to the Penny, pole %s (stan na dzień roboczy)." % field, metadata={"human_url": self.homepage}))
        today = ctx.today_warsaw().isoformat()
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
                for field, (key, _name) in self.FIELDS.items():
                    text = row.get(field)
                    if text in (None, "", "null"):
                        continue                                       # not published: never stored as zero
                    try:
                        float(text)
                    except (TypeError, ValueError):
                        ctx.reject(where + "." + field, "FIELD_TYPE")
                        continue
                    ctx.put_observation(Observation(series_id="us-treasury:debt:" + key, period=day, period_start=day, period_end=day,
                                                    value_text=str(text), response_sha256=response.sha256))
