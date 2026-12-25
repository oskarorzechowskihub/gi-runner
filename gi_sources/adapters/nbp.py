"""Narodowy Bank Polski: exchange-rate tables A/B/C and the NBP gold price.

Official API: https://api.nbp.pl/ (documented limit: one query may span at most 93 days;
HTTP 404 means "no table in this range", HTTP 400 means the limit was exceeded).

Mid rates (tables A, B) and bid/ask rates (table C) are separate series. These are
reference rates published once per business day, not real-time market quotes.
"""
from __future__ import annotations

import re
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from ..adapter import (Limits, Rights, RunContext, SchedulePolicy, SchemaError, SourceAdapter, clean_text,
                       date_text, require)
from ..store import Observation, Series

API = "https://api.nbp.pl/api"
WINDOW_DAYS = 90            # documented ceiling is 93 days per query
_CODE = re.compile(r"^[A-Z]{3}$")
_TABLE_NO = re.compile(r"^\d{1,3}/[ABC]/NBP/\d{4}$")

NBP_RIGHTS = Rights(
    ref="system/source_policy/NBP_RIGHTS_DECISION_V1.json#API:REVIEW_REQUIRED",
    attribution="Źródło: Narodowy Bank Polski (api.nbp.pl)",
    terms_url="https://api.nbp.pl/",
    public_projection="DENY_PENDING_REVIEW",
    note=("Reviewed decision of 2026-08-21 leaves commercial storage and redistribution unresolved. "
          "Values are read for the owner's private use (owner order of 2026-11-25) and are excluded "
          "from public projections until the rights question is closed."),
)


def decimal_text(value: Any, where: str) -> str:
    """Exact decimal text of a positive JSON number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SchemaError("FIELD_TYPE", where)
    try:
        number = Decimal(repr(value))
    except InvalidOperation as exc:
        raise SchemaError("FIELD_TYPE", where) from exc
    if not number.is_finite() or number <= 0:
        raise SchemaError("VALUE_RANGE", where)
    return format(number.normalize(), "f")


def usable_day(text: Any, today: date) -> bool:
    """A checkpoint day that can be continued from: an ISO date that is not after today."""
    if not isinstance(text, str):
        return False
    try:
        return date.fromisoformat(text) <= today and len(text) == 10
    except ValueError:
        return False


def windows(start: date, end: date) -> list[tuple[date, date]]:
    """Split an inclusive date range into query windows within the documented limit."""
    result = []
    cursor = start
    while cursor <= end:
        stop = min(cursor + timedelta(days=WINDOW_DAYS - 1), end)
        result.append((cursor, stop))
        cursor = stop + timedelta(days=1)
    return result


class _NbpBase(SourceAdapter):
    publisher = "Narodowy Bank Polski"
    homepage = "https://nbp.pl/"
    documentation_url = "https://api.nbp.pl/"
    allowed_hosts = ("api.nbp.pl",)
    rights = NBP_RIGHTS
    domain = "economy"
    limits = Limits(minimum_interval_seconds=0.5, max_requests_per_run=24, max_response_bytes=1_500_000,
                    max_bytes_per_run=12_000_000)
    initial_days = 90
    history_days = 730
    max_backfill_windows_per_run = 3
    incomplete_retry_days = 7               # a day with a rejected record is read again for a week, then given up
    max_retry_days_per_run = 3

    def _ranges(self, ctx: RunContext, key: str) -> list[tuple[str, date, date]]:
        """Forward (new data) range first, then bounded backward history windows."""
        today = ctx.today_warsaw()
        last = ctx.checkpoint(key + ".last_date")
        earliest = ctx.checkpoint(key + ".earliest_date")
        if last is not None and not usable_day(last, today):
            # A position after today would stop the forward reads until that day comes: the recent window is read
            # again instead (values already stored come back unchanged) and the position is set back.
            last = (today - timedelta(days=self.initial_days)).isoformat()
            ctx.notes.setdefault("checkpoint_repaired", []).append(key + ".last_date")
            with ctx.unit():
                ctx.set_checkpoint(key + ".last_date", last)
        if earliest is not None and not usable_day(earliest, today):
            earliest = None
        plan: list[tuple[str, date, date]] = []
        if last is None:
            start = today - timedelta(days=self.initial_days - 1)
            plan.append(("initial", start, today))
            earliest_day = start
        else:
            first = date.fromisoformat(last) + timedelta(days=1)
            if first <= today:
                for begin, stop in windows(first, today):
                    plan.append(("forward", begin, stop))
            earliest_day = date.fromisoformat(earliest) if earliest else date.fromisoformat(last)
        plan.extend(("retry", day, day) for day in self._retry_days(ctx, key, today, plan))
        target = today - timedelta(days=self.history_days)
        added = 0
        cursor = earliest_day - timedelta(days=1)
        while cursor >= target and added < self.max_backfill_windows_per_run:
            begin = max(cursor - timedelta(days=WINDOW_DAYS - 1), target)
            plan.append(("backfill", begin, cursor))
            cursor = begin - timedelta(days=1)
            added += 1
        return plan

    def _retry_days(self, ctx: RunContext, key: str, today: date, plan: list[tuple[str, date, date]]) -> list[date]:
        """Days stored with a rejected record, newest first, that are not already inside a planned range."""
        pending = ctx.checkpoint(key + ".incomplete") or {}
        oldest = (today - timedelta(days=self.incomplete_retry_days)).isoformat()
        kept = {day: seen for day, seen in pending.items() if usable_day(day, today) and day >= oldest}
        if len(kept) != len(pending):
            ctx.notes.setdefault("incomplete_given_up", []).extend("%s:%s" % (key, day) for day in sorted(set(pending) - set(kept)))
            with ctx.unit():
                ctx.set_checkpoint(key + ".incomplete", kept)
        days = [date.fromisoformat(day) for day in sorted(kept, reverse=True)]
        days = [day for day in days if not any(begin <= day <= stop for _kind, begin, stop in plan)]
        return days[:self.max_retry_days_per_run]

    def _settle(self, ctx: RunContext, key: str, days: dict[str, bool]) -> None:
        """Remembers days read with a rejected record (False) and forgets them once read whole (True)."""
        pending = dict(ctx.checkpoint(key + ".incomplete") or {})
        before = dict(pending)
        for day, whole in days.items():
            if whole:
                pending.pop(day, None)
            else:
                pending.setdefault(day, ctx.today_warsaw().isoformat())
        if pending != before:
            ctx.set_checkpoint(key + ".incomplete", dict(sorted(pending.items())))

    def _report_incomplete(self, ctx: RunContext, keys: tuple[str, ...]) -> None:
        open_days = {key: sorted(ctx.checkpoint(key + ".incomplete") or {}) for key in keys}
        open_days = {key: days for key, days in open_days.items() if days}
        if open_days:
            ctx.notes["incomplete_days"] = open_days
            ctx.mark_partial("INCOMPLETE_DAYS")

    def _advance(self, ctx: RunContext, key: str, kind: str, begin: date, stop: date, newest: str | None) -> None:
        if kind in ("initial", "forward") and newest:
            previous = ctx.checkpoint(key + ".last_date")
            if previous is None or newest > previous:
                ctx.set_checkpoint(key + ".last_date", newest)
        if kind in ("initial", "backfill"):
            previous = ctx.checkpoint(key + ".earliest_date")
            if previous is None or begin.isoformat() < previous:
                ctx.set_checkpoint(key + ".earliest_date", begin.isoformat())


class NbpExchangeRates(_NbpBase):
    source_id = "nbp-exchange-rates"
    title = "NBP — kursy walut (tabele A, B, C)"
    parser_version = "nbp-fx/1"
    schedule = SchedulePolicy(interval_seconds=3600, freshness_seconds=5 * 86400)
    tables = ("A", "C", "B")

    def run(self, ctx: RunContext) -> None:
        self._read(ctx)
        self._report_incomplete(ctx, tuple("table_" + table for table in self.tables))       # also after a REQUEST_BUDGET stop

    def _read(self, ctx: RunContext) -> None:
        known: set[str] = set()
        for table in self.tables:
            key = "table_" + table
            for kind, begin, stop in self._ranges(ctx, key):
                if not ctx.can_fetch():
                    ctx.mark_partial("REQUEST_BUDGET")
                    return
                url = "%s/exchangerates/tables/%s/%s/%s/?format=json" % (API, table, begin.isoformat(), stop.isoformat())
                data, response = ctx.get_json(url, ok_statuses=(200, 404))
                newest: str | None = None
                if response.status == 200:
                    with ctx.unit():
                        newest, days = self._store_tables(ctx, table, data, response.sha256, known, begin, stop)
                        self._settle(ctx, key, days)
                        self._advance(ctx, key, kind, begin, stop, newest)
                else:
                    ctx.notes.setdefault("no_table_ranges", []).append("%s:%s..%s" % (table, begin, stop))
                    with ctx.unit():
                        self._advance(ctx, key, kind, begin, stop, None)

    def _store_tables(self, ctx: RunContext, table: str, data: Any, response_sha256: str, known: set[str],
                      begin: date, stop: date) -> tuple[str | None, dict[str, bool]]:
        """Stores the tables; returns the newest day and, per day, whether every rate of it was stored."""
        if not isinstance(data, list):
            raise SchemaError("ROOT_TYPE", "tables")
        if not data:
            raise SchemaError("EMPTY_RESULT", "tables")            # V51 R39-05: NBP answers "no table in this range" with 404
        newest: str | None = None
        days: dict[str, bool] = {}
        for index, item in enumerate(data):
            where = "tables[%d]" % index
            if require(item, "table", str, where) != table:
                raise SchemaError("TABLE_MISMATCH", where)
            number = require(item, "no", str, where)
            if not _TABLE_NO.match(number):
                raise SchemaError("TABLE_NUMBER", where)
            effective = date_text(require(item, "effectiveDate", str, where), where + ".effectiveDate")
            if effective is None or not begin.isoformat() <= effective <= stop.isoformat():
                ctx.reject(where, "DATE_OUTSIDE_QUERY")            # a table for a day not asked for (or not yet come)
                continue
            trading = date_text(item.get("tradingDate"), where + ".tradingDate") if table == "C" else None
            rates = require(item, "rates", list, where)
            whole = bool(rates)
            for position, rate in enumerate(rates):
                spot = "%s.rates[%d]" % (where, position)
                try:
                    code = require(rate, "code", str, spot)
                    if not _CODE.match(code):
                        raise SchemaError("CURRENCY_CODE", spot)
                    name = clean_text(require(rate, "currency", str, spot), 120) or code
                    if table == "C":
                        values = {"bid": decimal_text(require(rate, "bid", (int, float), spot), spot + ".bid"),
                                  "ask": decimal_text(require(rate, "ask", (int, float), spot), spot + ".ask")}
                    else:
                        values = {"mid": decimal_text(require(rate, "mid", (int, float), spot), spot + ".mid")}
                except SchemaError as error:
                    ctx.reject(spot, error.code)
                    whole = False
                    continue
                for kind, value_text in values.items():
                    # nbp:A:USD (mid), nbp:C:USD:bid / :ask. A single observation is then nbp:A:{date}:USD,
                    # the identifier used by the portal contract sd-official-sources/1.
                    series_id = "nbp:%s:%s" % (table, code) if kind == "mid" else "nbp:%s:%s:%s" % (table, code, kind)
                    if series_id not in known:
                        ctx.put_series(self._series(series_id, table, code, name, kind))
                        known.add(series_id)
                    ctx.put_observation(Observation(
                        series_id=series_id, period=effective, period_start=effective, period_end=effective,
                        value_text=value_text, response_sha256=response_sha256, published_at=effective,
                        source_ref=number, status_flag=("trading_date=" + trading) if trading else None))
            days[effective] = days.get(effective, True) and whole
            if newest is None or effective > newest:
                newest = effective
        return newest, days

    @staticmethod
    def _series(series_id: str, table: str, code: str, name: str, kind: str) -> Series:
        labels = {"mid": "kurs średni", "bid": "kurs kupna", "ask": "kurs sprzedaży"}
        measures = {"mid": "REFERENCE_RATE_MID", "bid": "REFERENCE_RATE_BID", "ask": "REFERENCE_RATE_ASK"}
        return Series(
            series_id=series_id, source_id="nbp-exchange-rates", source_series_key="%s/%s/%s" % (table, code, kind),
            name="NBP %s: %s (%s/PLN)" % (labels[kind], name, code),
            definition=("%s waluty z tabeli %s Narodowego Banku Polskiego, w złotych za 1 jednostkę waluty. "
                        "Kurs referencyjny ogłaszany raz na dzień roboczy; nie jest notowaniem rynkowym "
                        "w czasie rzeczywistym." % (labels[kind].capitalize(), table)),
            unit="PLN za 1 %s" % code, frequency="W" if table == "B" else "D", geo="PL", measure=measures[kind],
            source_url="%s/exchangerates/rates/%s/%s/?format=json" % (API, table.lower(), code.lower()),
            metadata={"table": table, "currency_code": code, "currency_name": name,
                      "human_url": "https://nbp.pl/statystyka-i-sprawozdawczosc/kursy/tabela-%s/" % table.lower()})


class NbpGoldPrice(_NbpBase):
    source_id = "nbp-gold-price"
    title = "NBP — cena złota"
    parser_version = "nbp-gold/1"
    schedule = SchedulePolicy(interval_seconds=6 * 3600, freshness_seconds=5 * 86400)
    SERIES_ID = "nbp:gold"

    def run(self, ctx: RunContext) -> None:
        self._read(ctx)
        self._report_incomplete(ctx, ("gold",))       # also after a REQUEST_BUDGET stop

    def _read(self, ctx: RunContext) -> None:
        for kind, begin, stop in self._ranges(ctx, "gold"):
            if not ctx.can_fetch():
                ctx.mark_partial("REQUEST_BUDGET")
                return
            url = "%s/cenyzlota/%s/%s/?format=json" % (API, begin.isoformat(), stop.isoformat())
            data, response = ctx.get_json(url, ok_statuses=(200, 404))
            newest: str | None = None
            days: dict[str, bool] = {}
            with ctx.unit():
                # Only after an answer (404 = no quotations in the range): a failed download must not move the
                # series' last_fetched_at.
                ctx.put_series(Series(
                    series_id=self.SERIES_ID, source_id=self.source_id, source_series_key="cenyzlota",
                    name="NBP: cena 1 g złota", unit="PLN za 1 g", frequency="D", geo="PL", measure="REFERENCE_PRICE",
                    definition="Cena 1 g złota (w próbie 1000) wyliczona w Narodowym Banku Polskim. Dane od 2 stycznia 2013 r.",
                    source_url=API + "/cenyzlota/?format=json",
                    metadata={"human_url": "https://nbp.pl/statystyka-i-sprawozdawczosc/kursy/cena-zlota/"}))
                if response.status == 200:
                    if not isinstance(data, list):
                        raise SchemaError("ROOT_TYPE", "cenyzlota")
                    if not data:
                        raise SchemaError("EMPTY_RESULT", "cenyzlota")   # V51 R39-05: "no quotations" is HTTP 404
                    for index, item in enumerate(data):
                        where = "cenyzlota[%d]" % index
                        try:
                            day = date_text(require(item, "data", str, where), where + ".data")
                            if day is None or not begin.isoformat() <= day <= stop.isoformat():
                                raise SchemaError("DATE_OUTSIDE_QUERY", where)
                        except SchemaError as error:
                            ctx.reject(where, error.code)
                            continue
                        try:
                            value_text = decimal_text(require(item, "cena", (int, float), where), where + ".cena")
                        except SchemaError as error:
                            ctx.reject(where, error.code)
                            days[day] = False                      # the day is read again (see _retry_days)
                            continue
                        days.setdefault(day, True)
                        ctx.put_observation(Observation(
                            series_id=self.SERIES_ID, period=day, period_start=day, period_end=day,
                            value_text=value_text, response_sha256=response.sha256, published_at=day))
                        if newest is None or day > newest:
                            newest = day
                    self._settle(ctx, "gold", days)
                self._advance(ctx, "gold", kind, begin, stop, newest)
