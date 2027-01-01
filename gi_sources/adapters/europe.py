"""Europe, stage D: ECB key interest rates and Eurostat euro-area HICP.

Rights: both sources are ALLOW in the pinned catalog V4 (`ecb-key-interest-rates`, `eurostat-hicp-euro-area`), structured values
only, attribution required, raw bodies not stored.

ECB (Data API, CSV): FM/D.U2.EUR.4F.KR.{MRR_FR,DFR,MLFR}.LEV are DAILY LEVELS in force on each TARGET business day, not decision
events — stored as LEVEL series; a change between two days is visible in the data, but the decision date is not invented.
Eurostat (JSON-stat 2.0): prc_hicp_minr (ECOICOP ver. 2, from 2026), geo=EA20, coicop18=TOTAL. Each unit (index 2025=100,
annual and monthly rate of change) is its own series; values are stored exactly as published; provisional flags are kept.
"""
from __future__ import annotations

import csv
import math
import io
import re
from datetime import date, timedelta
from typing import Any
from urllib.parse import parse_qsl

from ..adapter import (Limits, Rights, RunContext, SchedulePolicy, SchemaError, SourceAdapter, clean_text, date_text,
                       identity_conflict)
from ..store import Observation, Series
from ..transport import TransportError

ECB_API = "https://data-api.ecb.europa.eu/service/data/FM/"
EUROSTAT_API = "https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data/prc_hicp_minr"
CATALOG = "reference/identity/source_policy/SOURCE_INGESTION_CATALOG_V4.json#"


_CELL_INDEX = re.compile(r"[0-9]{1,15}")        # a JSON-stat value key: the flat cell number
# GI-I34: dimensions of the ECB FM dataflow in key order (the CSV states each one in its own column as well)
ECB_DIMENSIONS = ("FREQ", "REF_AREA", "CURRENCY", "PROVIDER_FM", "INSTRUMENT_FM", "PROVIDER_FM_ID", "DATA_TYPE_FM")


def decimal_text(raw: str, where: str) -> str:
    text = raw.strip()
    try:
        number = float(text)
    except ValueError as exc:
        raise SchemaError("FIELD_TYPE", where) from exc
    if not text or not math.isfinite(number):      # R31: także „Infinity”, „+inf”, „1e999” (lista nan/inf/-inf ich nie łapała)
        raise SchemaError("FIELD_TYPE", where)
    return text


class EcbKeyInterestRates(SourceAdapter):
    source_id = "ecb-key-interest-rates"
    title = "EBC — podstawowe stopy procentowe (poziomy dzienne)"
    publisher = "European Central Bank"
    homepage = "https://data.ecb.europa.eu/"
    documentation_url = "https://data.ecb.europa.eu/help/api/data"
    allowed_hosts = ("data-api.ecb.europa.eu",)
    parser_version = "ecb-kr/1"
    domain = "economy"
    rights = Rights(ref=CATALOG + "ecb-key-interest-rates", attribution="Źródło: Europejski Bank Centralny (ECB Data Portal). Te dane są dostępne bezpłatnie na stronie EBC.",
                    terms_url="https://data.ecb.europa.eu/help/api/data", public_projection="ALLOW",
                    note="Catalog V4: ALLOW, structured values only, raw bodies not stored.")
    schedule = SchedulePolicy(interval_seconds=12 * 3600, freshness_seconds=5 * 86400)
    limits = Limits(minimum_interval_seconds=1.0, timeout_seconds=30.0, max_requests_per_run=2, max_response_bytes=4_000_000)
    SERIES = {
        "MRR_FR": ("ecb:KR:MRR_FR", "EBC: stopa podstawowych operacji refinansujących"),
        "DFR": ("ecb:KR:DFR", "EBC: stopa depozytu na koniec dnia"),
        "MLFR": ("ecb:KR:MLFR", "EBC: stopa kredytu na koniec dnia"),
    }
    HISTORY_DAYS = 730

    @staticmethod
    def key(code: str) -> str:
        """The SDMX series key as the CSV states it (KEY column): dataflow FM, then the seven dimensions."""
        return "FM.D.U2.EUR.4F.KR.%s.LEV" % code

    def run(self, ctx: RunContext) -> None:
        today = ctx.today_warsaw()
        last = ctx.checkpoint("last_period")
        start = (date.fromisoformat(last) - timedelta(days=14)) if last else today - timedelta(days=self.HISTORY_DAYS)
        url = ECB_API + "D.U2.EUR.4F.KR.MRR_FR+DFR+MLFR.LEV?startPeriod=%s&format=csvdata" % start.isoformat()
        response = ctx.get_bytes(url, accept="text/csv")
        try:                                                        # the same rule as the KPRM register (govpl.parse_register)
            rows = list(csv.DictReader(io.StringIO(response.body.decode("utf-8-sig"))))
        except (UnicodeDecodeError, csv.Error) as exc:
            raise TransportError("MALFORMED_RESPONSE") from exc
        if rows and not {"KEY", "TIME_PERIOD", "OBS_VALUE"} <= set(rows[0]):
            raise SchemaError("CSV_HEADER", "ecb")
        if not rows:
            # The window always holds TARGET business days with an observation (it starts 14 days before the last stored
            # period, or HISTORY_DAYS ago); the ECB answers "no data" with HTTP 404, not 200. An empty 200 (an empty body,
            # a header only, '{}') used to end as OK_NO_CHANGE — the source looked fresh while nothing was read.
            raise SchemaError("EMPTY_RESULT", "ecb")
        newest = last
        accepted = 0
        keys = {self.key(code): code for code in self.SERIES}
        with ctx.unit():
            # Only after a valid answer: a failed download must not move the series' last_fetched_at.
            for code, (series_id, name) in self.SERIES.items():
                ctx.put_series(Series(series_id=series_id, source_id=self.source_id, source_series_key=f"FM/D.U2.EUR.4F.KR.{code}.LEV",
                                      name=name, unit="% rocznie", frequency="D", geo="EA", measure="LEVEL", source_url=ECB_API + f"D.U2.EUR.4F.KR.{code}.LEV",
                                      definition="Poziom stopy obowiązujący w danym dniu roboczym TARGET (nie data decyzji Rady Prezesów).",
                                      metadata={"human_url": "https://www.ecb.europa.eu/stats/policy_and_exchange_rates/key_ecb_interest_rates/html/index.en.html"}))
            for index, row in enumerate(rows):
                where = "ecb[%d]" % index
                # GI-I34: the full SDMX key of the series definition (FM.D.U2.EUR.4F.KR.<code>.LEV), not its next-to-last part:
                # another currency, frequency or area is another series. Dimension columns the CSV states must agree with it.
                key = row.get("KEY") or ""
                code = keys.get(key)
                conflict = "KEY" if code is None else identity_conflict(
                    {name: part for name, part in zip(ECB_DIMENSIONS, key.split(".")[1:]) if row.get(name) not in (None, "")},
                    row)
                if conflict:
                    ctx.reject(where, "SERIES_IDENTITY:" + conflict)
                    continue
                try:
                    day = date_text(row.get("TIME_PERIOD"), where + ".TIME_PERIOD")
                    value = decimal_text(row.get("OBS_VALUE") or "", where + ".OBS_VALUE")
                except SchemaError as error:
                    ctx.reject(where, error.code)
                    continue
                if day is None or day > today.isoformat():
                    ctx.reject(where, "FUTURE_OR_EMPTY_DATE")
                    continue
                ctx.put_observation(Observation(series_id=self.SERIES[code][0], period=day, period_start=day, period_end=day,
                                                value_text=value, response_sha256=response.sha256, status_flag=(row.get("OBS_STATUS") or None)))
                accepted += 1
                newest = max(newest or day, day)
            if newest:
                ctx.set_checkpoint("last_period", newest)
        if not accepted:
            ctx.mark_partial("ALL_ROWS_REJECTED", retry_early=False)   # V51 R39-03: rows that all fail the series key or value are not "no change"


def jsonstat_values(data: dict[str, Any]) -> list[tuple[dict[str, str], Any, str | None]]:
    """Flattens a JSON-stat 2.0 dataset into (coordinates, value, status) rows using the declared dimension order and sizes.

    Every declared shape is checked before it is used: a value index must lie inside the declared cube (an index past it
    would otherwise wrap round by the modulo and land on another period as a silent "revision"), each category index must
    number its categories 0..size-1, and a malformed declaration is a JSONSTAT_SHAPE format error of the source, never a
    TypeError, ValueError, ZeroDivisionError or StopIteration that would end the run as FAILED_INTERNAL."""
    ids, sizes = data.get("id"), data.get("size")
    if (not isinstance(ids, list) or not isinstance(sizes, list) or len(ids) != len(sizes)
            or not all(isinstance(dim, str) for dim in ids) or not all(type(size) is int and size >= 0 for size in sizes)):
        raise SchemaError("JSONSTAT_SHAPE", "id/size")
    dimensions = data.get("dimension")
    if not isinstance(dimensions, dict):
        raise SchemaError("JSONSTAT_SHAPE", "dimension")
    categories: list[dict[int, str]] = []
    for dim, size in zip(ids, sizes):
        index = _category_index(data, dim)
        # the count is compared first, so the 0..size-1 check never builds a list longer than the answer itself
        if (index is None or len(index) != size or not all(type(position) is int for position in index.values())
                or sorted(index.values()) != list(range(size))):
            raise SchemaError("JSONSTAT_SHAPE", "dimension." + dim)
        categories.append({position: code for code, position in index.items()})
    total = 1
    for size in sizes:
        total *= size
    values, status = data.get("value") or {}, data.get("status") or {}
    if isinstance(values, dict):
        cells = values.items()
    elif isinstance(values, list):
        cells = enumerate(values)
    else:
        raise SchemaError("JSONSTAT_SHAPE", "value")
    strides = [1] * len(sizes)
    for i in range(len(sizes) - 2, -1, -1):
        strides[i] = strides[i + 1] * sizes[i + 1]
    rows = []
    for flat_text, value in cells:
        if isinstance(flat_text, str) and not _CELL_INDEX.fullmatch(flat_text):
            raise SchemaError("JSONSTAT_SHAPE", "value." + flat_text[:20])
        flat = int(flat_text)
        if not 0 <= flat < total:
            raise SchemaError("JSONSTAT_SHAPE", "value.%d" % flat)
        coords = {dim: cats[(flat // stride) % size] for dim, stride, cats, size in zip(ids, strides, categories, sizes)}
        flag = status.get(str(flat)) if isinstance(status, dict) else None
        if flag is not None and not isinstance(flag, str):
            raise SchemaError("JSONSTAT_SHAPE", "status.%d" % flat)     # never a list bound into SQLite
        rows.append((coords, value, flag))
    return rows


def _category_index(data: Any, dim: str) -> dict[str, Any] | None:
    """data["dimension"][dim]["category"]["index"] when every level is an object, else None."""
    node: Any = data
    for key in ("dimension", dim, "category", "index"):
        node = node.get(key) if isinstance(node, dict) else None
    return node if isinstance(node, dict) else None


class EurostatHicpEuroArea(SourceAdapter):
    source_id = "eurostat-hicp-euro-area"
    title = "Eurostat — HICP strefy euro, 20 państw (ECOICOP 2)"
    publisher = "Eurostat"
    homepage = "https://ec.europa.eu/eurostat/databrowser/view/prc_hicp_minr/default/table"
    documentation_url = "https://ec.europa.eu/eurostat/web/user-guides/data-browser/api-data-access/api-getting-started/api"
    allowed_hosts = ("ec.europa.eu",)
    parser_version = "eurostat-hicp/1"
    domain = "economy"
    rights = Rights(ref=CATALOG + "eurostat-hicp-euro-area", attribution="Źródło: Eurostat, zbiór prc_hicp_minr. Przy liczbie podany jest dzień, od którego GI ją ma.",
                    terms_url="https://ec.europa.eu/eurostat/help/copyright-notice", public_projection="ALLOW",
                    note="Catalog V4: ALLOW for EA20/TOTAL HICP only; structured values, raw bodies not stored.")
    schedule = SchedulePolicy(interval_seconds=12 * 3600, freshness_seconds=5 * 86400)
    limits = Limits(minimum_interval_seconds=1.0, timeout_seconds=40.0, max_requests_per_run=2, max_response_bytes=2_000_000)
    # V51-RUN-07 (GIA-12): EA20 is the euro area of 2023–2025. Bulgaria adopted the euro on 2026-01-01, so since then "the euro
    # area" alone names a different set of countries than these numbers cover. The rights entry allows EA20 only: another
    # aggregate (EA21, EA) needs the owner's entry first and, having another meaning, its own series_id.
    UNITS = {
        "I25": ("INDEX", "indeks, 2025=100", "HICP strefy euro (20 państw, bez Bułgarii), indeks (2025=100)"),
        "RCH_A": ("YOY_CHANGE_PCT", "% r/r", "HICP strefy euro (20 państw, bez Bułgarii), zmiana r/r"),
        "RCH_M": ("MOM_CHANGE_PCT", "% m/m", "HICP strefy euro (20 państw, bez Bułgarii), zmiana m/m"),
    }
    observation_dates = "DATASET"          # GI-I36: `updated` dates the whole dataset, not each month's value

    def series(self, unit: str, updated: str | None = None) -> Series:
        measure, label, name = self.UNITS[unit]
        metadata: dict[str, Any] = {"human_url": self.homepage}
        if updated:
            metadata["dataset_updated_at"] = updated[:10]
        return Series(series_id=f"eurostat:prc_hicp_minr:EA20:TOTAL:{unit}", source_id=self.source_id,
                      source_series_key=f"prc_hicp_minr/M.{unit}.TOTAL.EA20", name=name, unit=label, frequency="M", geo="EA20",
                      measure=measure, seasonal_adjustment="NSA", price_basis="NOT_APPLICABLE", source_url=EUROSTAT_API,
                      definition="Zharmonizowany wskaźnik cen konsumpcyjnych, klasyfikacja ECOICOP ver. 2 (od 2026), wszystkie pozycje. "
                                 "Strefa euro w składzie z lat 2023–2025 (EA20), bez Bułgarii, która przyjęła euro 1 stycznia 2026 r.",
                      metadata=metadata)

    def run(self, ctx: RunContext) -> None:
        today = ctx.today_warsaw()
        since = "%d-%02d" % (today.year - 2, today.month)
        data, response = ctx.get_json(EUROSTAT_API + "?geo=EA20&coicop18=TOTAL&sinceTimePeriod=%s&lang=EN" % since)
        if not isinstance(data, dict) or data.get("class") not in (None, "dataset"):
            raise SchemaError("ROOT_TYPE", "eurostat")
        updated = clean_text(data.get("updated"), 40)
        with ctx.unit():
            for unit in self.UNITS:
                # The dataset's date, kept apart from the values (GI-I36). Only after a valid answer: a failed download
                # must not erase the known date nor move the series' last_fetched_at.
                ctx.put_series(self.series(unit, updated))
            for index, (coords, value, flag) in enumerate(jsonstat_values(data)):
                where = "eurostat[%d]" % index
                unit, period = coords.get("unit"), coords.get("time", "")
                if unit not in self.UNITS:
                    continue                                   # other measures exist; this source keeps three
                if coords.get("geo") != "EA20" or coords.get("coicop18") != "TOTAL" or not period_ok(period, "M", today):
                    ctx.reject(where, "OUT_OF_SCOPE")
                    continue
                if value is None:
                    continue                                   # not published: never stored as zero
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    ctx.reject(where, "FIELD_TYPE")
                    continue
                start, end = period_bounds(period, "M")
                ctx.put_observation(Observation(series_id=f"eurostat:prc_hicp_minr:EA20:TOTAL:{unit}", period=period, period_start=start,
                                                period_end=end, value_text=repr(value) if isinstance(value, float) else str(value),
                                                response_sha256=response.sha256, status_flag=flag))
        # V51 R62-01: a measure under a new code (an index rebased to another year) or a dataset without values is skipped
        # above without a rejection: the series that had values in the window and got none is not "no change" (R52-GI-131).
        ctx.check_values({unit: f"eurostat:prc_hicp_minr:EA20:TOTAL:{unit}" for unit in self.UNITS}, since + "-01")


EUROSTAT_DATA = "https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data/"
SUPPLEMENT = "gi_sources/rights/SOURCE_RIGHTS_SUPPLEMENT_V1.json#"
# EU-27 members as Eurostat geo codes → ISO 3166-1 alpha-2 (Eurostat uses EL for Greece).
EU27 = {code: ("GR" if code == "EL" else code) for code in (
    "BE", "BG", "CZ", "DK", "DE", "EE", "IE", "EL", "ES", "FR", "HR", "IT", "CY", "LV", "LT", "LU", "HU", "MT", "NL", "AT",
    "PL", "PT", "RO", "SI", "SK", "FI", "SE")}
EU_AGGREGATE = "EU27_2020"


# GI-I17: a period is read as a calendar period (ASCII digits, month 01-12, quarter 1-4, year 1-9999), never by its length
# alone — "2026-00" or "0000" was stored as a real period and "2026-Q5" raised ValueError past the per-cell check.
_PERIOD_SHAPES = {"M": re.compile(r"(\d{4})-(0[1-9]|1[0-2])", re.ASCII), "Q": re.compile(r"(\d{4})-Q([1-4])", re.ASCII),
                  "A": re.compile(r"(\d{4})", re.ASCII)}


def period_bounds(period: str, frequency: str) -> tuple[str, str]:
    """Calendar bounds of a Eurostat period; an annual population stock (1 January) is a single day. Call after period_ok."""
    if frequency == "M":
        year, month = int(period[:4]), int(period[5:7])
        return period + "-01", (date(year + (month == 12), month % 12 + 1, 1) - timedelta(days=1)).isoformat()
    if frequency == "Q":
        year, quarter = int(period[:4]), int(period[6])
        first = date(year, 3 * quarter - 2, 1)
        last = date(year + (quarter == 4), (3 * quarter) % 12 + 1, 1) - timedelta(days=1)
        return first.isoformat(), last.isoformat()
    return period + "-01-01", period + "-01-01"


def period_ok(period: object, frequency: str, today: date) -> bool:
    shape = _PERIOD_SHAPES.get(frequency)
    match = shape.fullmatch(period) if shape is not None and isinstance(period, str) else None
    if match is None or int(match.group(1)) < 1:
        return False
    start, _ = period_bounds(period, frequency)
    return start <= today.isoformat()


class EurostatEuCore(SourceAdapter):
    """Eurostat for all 27 EU members + the EU aggregate: HICP annual inflation, unemployment rate, real GDP growth, population.

    Rights (checked live 2026-11-25, https://ec.europa.eu/eurostat/help/copyright-notice): reuse of Eurostat statistical data for
    commercial or non-commercial purposes is authorised provided the source is acknowledged; exceptions (third-party material,
    detailed Austrian/other trade declarations) are out of this scope. Four requests per run, 1 s apart, twice a day.
    Every response must list all 27 members, otherwise the run fails instead of silently shrinking coverage; all four responses
    are validated before anything is stored. Flags (p provisional, b break, e estimated) are kept; a missing value is never zero.
    """
    source_id = "eurostat-eu-core"
    title = "Eurostat — 27 państw UE: inflacja HICP, bezrobocie, PKB, ludność"
    publisher = "Eurostat"
    homepage = "https://ec.europa.eu/eurostat/data/database"
    documentation_url = "https://ec.europa.eu/eurostat/web/user-guides/data-browser/api-data-access/api-getting-started/api"
    allowed_hosts = ("ec.europa.eu",)
    parser_version = "eurostat-eu/1"
    domain = "economy"
    rights = Rights(ref=SUPPLEMENT + "eurostat-eu-core", attribution="Źródło: Eurostat (zbiory prc_hicp_minr, une_rt_m, namq_10_gdp, demo_pjan). Przy liczbie podany jest dzień, od którego GI ją ma.",
                    terms_url="https://ec.europa.eu/eurostat/help/copyright-notice", public_projection="ALLOW",
                    note="Eurostat copyright notice: statistical data reusable, also commercially, with source acknowledgement.")
    schedule = SchedulePolicy(interval_seconds=12 * 3600, freshness_seconds=5 * 86400)
    limits = Limits(minimum_interval_seconds=1.0, timeout_seconds=60.0, max_requests_per_run=4, max_response_bytes=4_000_000)
    observation_dates = "DATASET"          # GI-I36: `updated` dates the whole dataset, not each period's value
    # key → (dataset, filter, frequency, months/years of history, measure, unit, name, seasonal adjustment, price basis)
    DATASETS = {
        "hicp": ("prc_hicp_minr", "coicop18=TOTAL&unit=RCH_A", "M", 24, "YOY_CHANGE_PCT", "% r/r", "Inflacja HICP r/r", "NSA", "NOT_APPLICABLE"),
        "unemployment": ("une_rt_m", "s_adj=SA&age=TOTAL&sex=T&unit=PC_ACT", "M", 24, "RATE_PCT", "% aktywnych zawodowo", "Stopa bezrobocia", "SA", "NOT_APPLICABLE"),
        "gdp": ("namq_10_gdp", "unit=CLV_PCH_PRE&s_adj=SCA&na_item=B1GQ", "Q", 36, "QOQ_CHANGE_PCT", "% kw/kw", "PKB, zmiana kw/kw (ceny stałe)", "SCA", "REAL"),
        "population": ("demo_pjan", "age=TOTAL&sex=T", "A", 72, "LEVEL", "osoby", "Ludność na 1 stycznia", "NOT_APPLICABLE", "NOT_APPLICABLE"),
    }

    @staticmethod
    def asked(query: str) -> dict[str, str]:
        """The dimensions the query fixes, e.g. {"s_adj": "SA", "age": "TOTAL", "sex": "T", "unit": "PC_ACT"}."""
        return dict(parse_qsl(query))

    @staticmethod
    def since(frequency: str, months: int, today: date) -> str:
        if frequency == "A":
            return str(today.year - months // 12)
        total = today.year * 12 + today.month - 1 - months
        year, month = divmod(total, 12)
        return "%d-%02d" % (year, month + 1) if frequency == "M" else "%d-Q%d" % (year, month // 3 + 1)

    def run(self, ctx: RunContext) -> None:
        today = ctx.today_warsaw()
        checked, members_without_values = [], {}
        for key, (dataset, query, frequency, months, *_rest) in self.DATASETS.items():
            url = EUROSTAT_DATA + "%s?%s&sinceTimePeriod=%s&lang=EN" % (dataset, query, self.since(frequency, months, today))
            data, response = ctx.get_json(url)
            if not isinstance(data, dict) or data.get("class") != "dataset":
                raise SchemaError("ROOT_TYPE", "eurostat." + dataset)
            geos = set(_category_index(data, "geo") or {})
            if not set(EU27) <= geos:
                raise SchemaError("MEMBER_SET", "eurostat." + dataset)       # a cut-off answer must not shrink coverage
            rows = jsonstat_values(data)
            # GI-I34: every dimension the query fixes is part of the series' identity. Eurostat declares every dimension of
            # the dataset (one fixed by the query with its single category), so an answer without one cannot be checked.
            asked = self.asked(query)
            undeclared = sorted(set(asked) - set(data["id"]))
            if undeclared:
                raise SchemaError("SERIES_IDENTITY", "eurostat.%s.%s" % (dataset, undeclared[0]))
            # GI-I18: the declared member list is not data. An answer with no usable number at all is a format error (nothing
            # stored, the previous values stay); members without any usable number make the run PARTIAL and are named.
            usable = [(coords, value) for coords, value, _flag in rows
                      if value is not None and not isinstance(value, bool) and isinstance(value, (int, float))
                      and coords.get("freq") in (None, frequency) and period_ok(coords.get("time"), frequency, today)
                      and coords.get("geo") in set(EU27) | {EU_AGGREGATE}]
            with_values = {coords.get("geo") for coords, _value in usable if identity_conflict(asked, coords) is None}
            if not with_values:
                if usable:
                    # numbers only of other series (another unit, sex, age group, adjustment): nothing of this one
                    raise SchemaError("SERIES_IDENTITY", "eurostat.%s.%s" % (dataset, identity_conflict(asked, usable[0][0])))
                raise SchemaError("NO_VALUES", "eurostat." + dataset)
            missing = sorted(EU27[code] for code in EU27 if code not in with_values)
            if missing:
                members_without_values[key] = missing
            checked.append((key, data, response, rows))
        for key, data, response, rows in checked:
            dataset, _query, frequency, _months, measure, unit, name, adjustment, basis = self.DATASETS[key]
            asked = self.asked(_query)
            updated = clean_text(data.get("updated"), 40)
            seen: set[str] = set()
            with ctx.unit():
                for index, (coords, value, flag) in enumerate(rows):
                    where = "eurostat.%s[%d]" % (dataset, index)
                    geo_code, period = coords.get("geo"), coords.get("time", "")
                    if geo_code not in EU27 and geo_code != EU_AGGREGATE:
                        continue                                            # EFTA, candidates, euro-area variants: not in this scope
                    conflict = identity_conflict(asked, coords)
                    if conflict:
                        if value is not None:
                            ctx.reject(where, "SERIES_IDENTITY:" + conflict)    # GI-I34: a category the query did not ask for
                        continue
                    if coords.get("freq") not in (None, frequency) or not period_ok(period, frequency, today):
                        ctx.reject(where, "PERIOD")
                        continue
                    if value is None:
                        continue                                            # not published: never stored as zero
                    if isinstance(value, bool) or not isinstance(value, (int, float)):
                        ctx.reject(where, "FIELD_TYPE")
                        continue
                    geo = "EU" if geo_code == EU_AGGREGATE else EU27[geo_code]
                    series_id = "eurostat-eu:%s:%s" % (key, geo)
                    if series_id not in seen:
                        seen.add(series_id)
                        ctx.put_series(Series(series_id=series_id, source_id=self.source_id, source_series_key="%s/%s/%s" % (dataset, geo_code, key),
                                              name="%s — %s" % (name, "UE-27" if geo == "EU" else geo), unit=unit, frequency=frequency, geo=geo,
                                              measure=measure, seasonal_adjustment=adjustment, price_basis=basis,
                                              source_url=EUROSTAT_DATA + dataset, definition="Eurostat, zbiór %s (%s)." % (dataset, _query.replace("&", ", ")),
                                              metadata={"eurostat_geo": geo_code, "dataset": dataset,
                                                        "human_url": "https://ec.europa.eu/eurostat/databrowser/view/%s/default/table" % dataset,
                                                        "dataset_updated_at": updated[:10] if updated else None}))
                    start, end = period_bounds(period, frequency)
                    ctx.put_observation(Observation(series_id=series_id, period=period, period_start=start, period_end=end,
                                                    value_text=repr(value) if isinstance(value, float) else str(value),
                                                    response_sha256=response.sha256, status_flag=flag))
        if members_without_values:
            ctx.notes["members_without_values"] = members_without_values
            ctx.mark_partial("MEMBERS_WITHOUT_VALUES")
