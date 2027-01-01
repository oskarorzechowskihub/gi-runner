"""GUS — Dziedzinowe Bazy Wiedzy (DBW): monthly and quarterly indicators for Poland.

Official API: https://api-dbw.stat.gov.pl/apidocs/index.html (anonymous limits: 5 requests per second,
100 per 15 minutes, 1000 per 12 hours, 10000 per 7 days).

Nothing about an indicator is assumed. Variable and section identifiers below were read from
the API's own metadata; on every run the adapter re-reads that metadata and refuses a series
whose variable name, section, territory or measure no longer match. Unit, base period, seasonal
adjustment and price basis come from the DBW "way of presentation" dictionary, so a year-on-year
index is never mixed with a month-on-month one, nor nominal with real values.

Values are stored exactly as published (an index of 106.1 stays 106.1). A period the API does
not have yet (HTTP 404) is "not published", not zero and not interpolated.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Collection, Mapping

from ..adapter import (Limits, Rights, RunContext, SchedulePolicy, SchemaError, SourceAdapter, clean_text, date_text,
                       html_to_lines)
from ..store import Observation, Series

API = "https://api-dbw.stat.gov.pl/api"
HUMAN = "https://dbw.stat.gov.pl/"

DBW_RIGHTS = Rights(
    ref="gi_sources/rights/SOURCE_RIGHTS_SUPPLEMENT_V1.json#gus-dbw-indicators",
    attribution="Źródło: Główny Urząd Statystyczny, Dziedzinowe Bazy Wiedzy (DBW), licencja CC BY 4.0",
    terms_url="https://api-dbw.stat.gov.pl/",
    public_projection="ALLOW",
    note=("Reviewed 2026-11-25: the official DBW API states CC BY 4.0 (Uznanie autorstwa). Structured values and "
          "metadata only, attribution required, raw responses not stored. Entry kept outside the frozen catalog V4."))


@dataclass(frozen=True)
class Indicator:
    key: str
    variable: int
    section: int
    frequency: str                         # M or Q
    name_must_contain: str                 # guard against a wrong or re-used variable id
    title: str
    dimensions: Mapping[str, str] = field(default_factory=dict)   # dimension-name fragment -> exact position name
    dashboard: Mapping[int, int] = field(default_factory=dict)    # presentation id -> order on the Poland dashboard


# Identifiers read from /area/area-variable and /variable/variable-meta on 2026-11-25.
INDICATORS: tuple[Indicator, ...] = (
    Indicator("unemployment-rate", 875, 143, "M", "Stopa bezrobocia rejestrowanego", "Stopa bezrobocia rejestrowanego",
              dashboard={95: 10}),
    Indicator("wages-enterprise", 376, 16, "M", "wynagrodzenie brutto w sektorze przedsiębiorstw",
              "Przeciętne miesięczne wynagrodzenie brutto w sektorze przedsiębiorstw", dashboard={243: 20, 184: 21, 182: 22}),
)

BASES = (
    ("analogiczny okres roku poprzedniego=100", "INDEX_SAME_PERIOD_PREVIOUS_YEAR_100"),
    ("okres poprzedni=100", "INDEX_PREVIOUS_PERIOD_100"),
    ("grudzień roku poprzedniego=100", "INDEX_DECEMBER_PREVIOUS_YEAR_100"),
    ("wartość", "LEVEL"), ("relacja", "RATIO"),
)
QUARTER_END = {1: "03-31", 2: "06-30", 3: "09-30", 4: "12-31"}


def presentation_facts(entry: Mapping[str, Any]) -> dict[str, str]:
    """Measure, seasonal adjustment and price basis from the dictionary text, e.g.
    'okres poprzedni=100; ujęcie realne; szereg niewyrównany; nie dotyczy'."""
    text = clean_text(entry.get("nazwa-sposob-prezentacji"), 300) or ""
    parts = [part.strip() for part in text.split(";") if part.strip()]
    lowered = text.lower()
    measure = "OTHER"
    for needle, code in BASES:
        if parts and parts[0].lower() == needle:
            measure = code
            break
    else:
        if parts and parts[0].endswith("=100"):
            measure = "INDEX_FIXED_BASE"
    if "szereg niewyrównany" in lowered:
        seasonal = "NSA"
    elif "wyrównany sezonowo i dniami roboczymi" in lowered or "wyrównany dniami roboczymi i sezonowo" in lowered:
        seasonal = "SCA"
    elif "wyrównany sezonowo" in lowered:
        seasonal = "SA"
    else:
        seasonal = "UNKNOWN"
    if "ujęcie realne" in lowered or "ceny stałe" in lowered:
        basis = "REAL"
    elif "ujęcie nominalne" in lowered or "ceny bieżące" in lowered:
        basis = "NOMINAL"
    elif parts and parts[-1].lower() == "nie dotyczy":
        basis = "NOT_APPLICABLE"
    else:
        basis = "UNKNOWN"
    return {"measure": measure, "seasonal_adjustment": seasonal, "price_basis": basis, "description": text,
            "unit": clean_text(entry.get("oznaczenie-jednostki"), 40) or "?", "label": clean_text(entry.get("nazwa"), 120) or ""}


def periods_back(today: date, frequency: str, count: int) -> list[tuple[int, int]]:
    """(year, month) or (year, quarter) pairs, newest first, starting with the current period."""
    result = []
    if frequency == "M":
        year, month = today.year, today.month
        for _ in range(count):
            result.append((year, month))
            month -= 1
            if month == 0:
                year, month = year - 1, 12
    else:
        year, quarter = today.year, (today.month - 1) // 3 + 1
        for _ in range(count):
            result.append((year, quarter))
            quarter -= 1
            if quarter == 0:
                year, quarter = year - 1, 4
    return result


def period_bounds(frequency: str, year: int, index: int) -> tuple[str, str, str]:
    if frequency == "M":
        start = date(year, index, 1)
        end = (date(year + (index == 12), index % 12 + 1, 1) - timedelta(days=1))
        return "%d-%02d" % (year, index), start.isoformat(), end.isoformat()
    return "%d-Q%d" % (year, index), "%d-%02d-01" % (year, index * 3 - 2), "%d-%s" % (year, QUARTER_END[index])


def value_text(row: Mapping[str, Any], where: str) -> str:
    value = row.get("wartosc")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SchemaError("FIELD_TYPE", where + ".wartosc")
    try:
        number = Decimal(repr(value))
    except InvalidOperation as exc:
        raise SchemaError("FIELD_TYPE", where + ".wartosc") from exc
    if not number.is_finite():
        raise SchemaError("VALUE_RANGE", where + ".wartosc")
    return format(number, "f")           # exactly the published digits; nothing is padded or rounded


class GusDbwIndicators(SourceAdapter):
    source_id = "gus-dbw-indicators"
    title = "GUS — wskaźniki gospodarcze (Dziedzinowe Bazy Wiedzy)"
    publisher = "Główny Urząd Statystyczny"
    homepage = HUMAN
    documentation_url = "https://api-dbw.stat.gov.pl/apidocs/index.html"
    allowed_hosts = ("api-dbw.stat.gov.pl",)
    parser_version = "gus-dbw/1"
    rights = DBW_RIGHTS
    domain = "economy"
    schedule = SchedulePolicy(interval_seconds=12 * 3600, freshness_seconds=5 * 86400, partial_retry_seconds=1200)
    limits = Limits(minimum_interval_seconds=1.0, timeout_seconds=75.0, max_requests_per_run=34, max_attempts=2,
                    max_response_bytes=6_000_000, max_bytes_per_run=60_000_000, window_seconds=900, window_max_requests=80,
                    # documented anonymous quotas 1000 / 12 h and 10 000 / 7 days, kept with a 10 % margin
                    extra_windows=((43_200, 900), (604_800, 9_000)))
    indicators = INDICATORS
    history_periods = {"M": 24, "Q": 12}
    recheck_periods = 3                    # published periods re-read each run: this is where most revisions show up
    revision_days = 30                     # the whole window is re-read at least this often, also without a new update date

    def run(self, ctx: RunContext) -> None:
        dictionary = self._period_ids(ctx)
        readable = []
        for indicator in self.indicators:
            if not ctx.can_fetch(reserve=2):
                ctx.mark_partial("REQUEST_BUDGET")
                return
            try:
                self._indicator(ctx, indicator, dictionary)
            except SchemaError as error:
                # One indicator that no longer matches its metadata must not take the others down.
                ctx.reject("indicator/" + indicator.key, error.code + (":" + error.where if error.where else ""))
            else:
                readable.append(indicator)
        # V51-RUN-01 (GIA-01): only after the newest periods of every indicator, the older ones a correction may have changed.
        for indicator in readable:
            try:
                self._indicator(ctx, indicator, dictionary, older=True)
            except SchemaError as error:
                ctx.reject("indicator/" + indicator.key, error.code + (":" + error.where if error.where else ""))

    def _period_ids(self, ctx: RunContext) -> dict[str, int]:
        cached = ctx.checkpoint("period_ids")
        today = ctx.today_warsaw().isoformat()
        if isinstance(cached, dict) and cached.get("checked", "") >= (ctx.today_warsaw() - timedelta(days=30)).isoformat():
            return cached["ids"]
        data, _response = ctx.get_json(API + "/dictionaries/periods-dictionary?page-size=500&lang=pl")
        rows = data.get("data") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            raise SchemaError("ROOT_TYPE", "periods-dictionary")
        ids: dict[str, int] = {}
        for row in rows:
            if isinstance(row, dict) and isinstance(row.get("symbol"), str) and isinstance(row.get("id-okres"), int):
                ids.setdefault(row["symbol"], row["id-okres"])
        if not all("M%02d" % month in ids for month in range(1, 13)):
            raise SchemaError("PERIOD_DICTIONARY", "monthly symbols")
        ctx.set_checkpoint("period_ids", {"checked": today, "ids": ids})
        return ids

    def _meta(self, ctx: RunContext, indicator: Indicator) -> dict[str, Any]:
        """Variable metadata, re-read at most daily: name guard, definition, last and next update."""
        key = "meta." + indicator.key
        cached = ctx.checkpoint(key)
        today = ctx.today_warsaw().isoformat()
        if isinstance(cached, dict) and cached.get("checked") == today:
            return cached
        data, _response = ctx.get_json("%s/variable/variable-meta?id-zmiennej=%d&lang=pl" % (API, indicator.variable))
        if not isinstance(data, dict):
            raise SchemaError("ROOT_TYPE", "variable-meta")
        name = clean_text(data.get("nazwa"), 300) or ""
        if indicator.name_must_contain.lower() not in name.lower():
            raise SchemaError("VARIABLE_NAME_MISMATCH", str(indicator.variable))
        frequency_name = {"M": "Miesiąc", "Q": "Kwartał"}[indicator.frequency]
        sections = [section for section in data.get("przekroje") or [] if isinstance(section, dict)
                    and section.get("id-przekroj") == indicator.section and section.get("nazwa-czestotliwosc") == frequency_name]
        if len(sections) != 1:
            raise SchemaError("SECTION_NOT_FOUND", "%d/%d" % (indicator.variable, indicator.section))
        definitions = [clean_text(" ".join(_plain(item.get("definicja"))), 900) for item in data.get("pojecia") or []
                       if isinstance(item, dict)]
        meta = {"checked": today, "name": name, "section_name": clean_text(sections[0].get("nazwa-przekroj"), 300),
                "last_update": date_text(sections[0].get("aktualizacja-ostatnia") or None, "variable-meta.aktualizacja-ostatnia"),
                "next_update": date_text(sections[0].get("aktualizacja-kolejna") or None, "variable-meta.aktualizacja-kolejna"),
                "definition": next((text for text in definitions if text), None)}
        ctx.set_checkpoint(key, meta)
        return meta

    def _positions(self, ctx: RunContext, indicator: Indicator) -> dict[int, int]:
        """dimension id -> the single position id this indicator reads (POLSKA and named totals)."""
        key = "positions." + indicator.key
        cached = ctx.checkpoint(key)
        if isinstance(cached, dict):
            return {int(dimension): position for dimension, position in cached.items()}
        data, _response = ctx.get_json("%s/variable/variable-section-position?id-przekroj=%d&lang=pl" % (API, indicator.section))
        if not isinstance(data, list) or not data:
            raise SchemaError("ROOT_TYPE", "variable-section-position")
        dimensions: dict[int, tuple[str, dict[str, int]]] = {}
        for row in data:
            if not isinstance(row, dict) or not isinstance(row.get("id-wymiar"), int) or not isinstance(row.get("id-pozycja"), int):
                raise SchemaError("FIELD_TYPE", "variable-section-position")
            name, members = dimensions.setdefault(row["id-wymiar"], (clean_text(row.get("nazwa-wymiar"), 200) or "", {}))
            members[clean_text(row.get("nazwa-pozycja"), 200) or ""] = row["id-pozycja"]
        chosen: dict[int, int] = {}
        for dimension, (name, members) in dimensions.items():
            wanted = next((position for fragment, position in indicator.dimensions.items() if fragment.lower() in name.lower()), None)
            if wanted is None and "POLSKA" in members:
                wanted = "POLSKA"
            if wanted is None and len(members) == 1:
                wanted = next(iter(members))
            if wanted is None or wanted not in members:
                raise SchemaError("DIMENSION_UNRESOLVED", name[:60])
            chosen[dimension] = members[wanted]
        ctx.set_checkpoint(key, {str(dimension): position for dimension, position in chosen.items()})
        return chosen

    def _presentation(self, ctx: RunContext, presentation_id: int) -> dict[str, str]:
        cache = ctx.checkpoint("presentations") or {}
        if str(presentation_id) not in cache:
            data, _response = ctx.get_json("%s/dictionaries/way-of-presentation?page-size=5&filters=id-sposob-prezentacji-miara==%d&lang=pl"
                                           % (API, presentation_id))
            rows = data.get("data") if isinstance(data, dict) else None
            if (not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict)
                    or rows[0].get("id-sposob-prezentacji-miara") != presentation_id):
                raise SchemaError("PRESENTATION_UNKNOWN", str(presentation_id))
            cache[str(presentation_id)] = presentation_facts(rows[0])
            ctx.set_checkpoint("presentations", cache)
        return cache[str(presentation_id)]

    def _revisions(self, state: Mapping[str, Any], update: str | None, window: Collection[str], today: date) -> dict[str, Any]:
        """V51-RUN-01 (GIA-01): the published periods still to be read again after the source's last update. GUS corrects a
        series far back (the unemployment rate after a census), and only the `recheck_periods` newest were read again: the
        older ones stayed as they were before the correction, in a source that looked fresh. Every published period of the
        window is due once when the variable's last update date changes, and once per `revision_days` without such a change
        (the date may be missing). `asked`: as gaps_asked, a period whose request ended the run waits a week. A state from
        before this rule has no mark, so its window is due at once."""
        kept = state.get("revisions")
        if not kept and not state["published"]:
            kept = {"update": update, "since": today.isoformat(), "left": [], "asked": {}}     # the first load reads it all
        if (not kept or kept["update"] != update
                or kept["since"] <= (today - timedelta(days=self.revision_days)).isoformat()):
            kept = {"update": update, "since": today.isoformat(), "left": state["published"], "asked": {}}
        return {**kept, "left": sorted(set(kept["left"]) & set(window))}

    def _indicator(self, ctx: RunContext, indicator: Indicator, dictionary: Mapping[str, int], *, older: bool = False) -> None:
        meta = self._meta(ctx, indicator)
        positions = self._positions(ctx, indicator)
        state_key = "periods." + indicator.key
        state = ctx.checkpoint(state_key) or {"published": [], "missing": []}
        published = set(state["published"])
        today = ctx.today_warsaw()
        wanted = periods_back(today, indicator.frequency, self.history_periods[indicator.frequency])
        labels = {period_bounds(indicator.frequency, year, index)[0]: (year, index) for year, index in wanted}
        week_ago = (today - timedelta(days=7)).isoformat()
        revisions = state["revisions"] = self._revisions(state, meta["last_update"], labels, today)
        newest_published = sorted(published)[-self.recheck_periods:] if published else []
        # A past period the API did not have is asked for again only once a week; the periods after
        # the newest published one are asked for on every run, because that is where new data appear.
        frontier = max(published) if published else ""
        weekly = not older and (state.get("gaps_checked") or "") <= week_ago
        skip = set() if weekly else {label for label in state["missing"] if label < frontier}
        # A published period with measures the source left empty is read again with the weekly gap check, so a
        # value that arrives later is stored even after newer periods pushed it out of the re-read window.
        incomplete: dict[str, list[int]] = {label: ids for label, ids in (state.get("incomplete") or {}).items() if label in labels}
        queue = {label for label in labels if label not in published and label not in skip} | \
                {label for label in newest_published if label in labels} | (set(incomplete) if weekly else set())
        # A weekly check cut by the budget or ended by an error goes on in the next run: an old period it already asked for,
        # also the one whose request ended the run, waits for the next check. Asked again each time, a period that keeps
        # failing would stop the whole source and a slow source would never get past the same first gaps.
        gaps = ({label for label in state["missing"] if label < frontier} | set(incomplete)) - set(newest_published)
        asked = {label: day for label, day in (state.get("gaps_asked") or {}).items() if day > week_ago}
        queue -= gaps & set(asked)
        if older:
            queue = {label for label in revisions["left"] if revisions["asked"].get(label, "") <= week_ago}
        queue = sorted(queue, reverse=True)                         # newest first: the reader sees current data early
        cut = False
        for label in queue:
            if not ctx.can_fetch():
                ctx.mark_partial("REQUEST_BUDGET")
                cut = True
                break
            year, index = labels[label]
            symbol = "M%02d" % index if indicator.frequency == "M" else "Q%d" % index
            if symbol not in dictionary:
                raise SchemaError("PERIOD_SYMBOL", symbol)
            url = ("%s/variable/variable-data-section?id-zmienna=%d&id-przekroj=%d&id-rok=%d&id-okres=%d&ile-na-stronie=5000&numer-strony=0&lang=pl"
                   % (API, indicator.variable, indicator.section, year, dictionary[symbol]))
            if older or label in gaps:
                if older:
                    revisions["asked"][label] = today.isoformat()
                else:
                    asked[label] = today.isoformat()
                    state["gaps_asked"] = asked
                with ctx.unit():
                    ctx.set_checkpoint(state_key, state)
            data, response = ctx.get_json(url, ok_statuses=(200, 404))
            if response.status == 200:
                # Network and the presentations cache stay outside the write transaction below: no HTTP request
                # holds the store's write lock, and a unit that rolls back cannot erase the receipt of a request.
                for presentation_id in _presentation_ids(indicator, positions, data, year, dictionary[symbol]):
                    self._presentation(ctx, presentation_id)
            with ctx.unit():
                if response.status == 404:
                    if label not in state["missing"]:
                        state["missing"].append(label)
                else:
                    stored, empty = self._store_period(ctx, indicator, meta, positions, data, response.sha256, year, index,
                                                       dictionary[symbol])
                    if stored:
                        published.add(label)
                        if label in state["missing"]:
                            state["missing"].remove(label)
                    elif label not in published and label not in state["missing"]:
                        state["missing"].append(label)             # an answer without a value is not a published period
                    if empty:
                        incomplete[label] = empty
                    else:
                        incomplete.pop(label, None)
                if label in revisions["left"]:
                    revisions["left"].remove(label)
                revisions["asked"].pop(label, None)
                state["published"] = sorted(published)
                state["missing"] = sorted(set(state["missing"]) - published)[-48:]
                state["incomplete"] = {key: incomplete[key] for key in sorted(incomplete) if key in published}
                ctx.set_checkpoint(state_key, state)
        if weekly and not cut:
            # V51 R51-01: the gaps and incomplete periods stand last in the queue; the weekly check counts as done only once
            # the whole queue was read, not when a run cut by its budget (or stopped) stored its first, newest period
            with ctx.unit():
                state["gaps_checked"] = today.isoformat()
                state.pop("gaps_asked", None)
                ctx.set_checkpoint(state_key, state)
        if state.get("incomplete"):
            ctx.notes.setdefault("periods_with_empty_values", {})[indicator.key] = sorted(state["incomplete"])

    def _store_period(self, ctx: RunContext, indicator: Indicator, meta: Mapping[str, Any], positions: Mapping[int, int],
                      data: Any, response_sha256: str, year: int, index: int, period_id: int) -> tuple[int, list[int]]:
        """Stores the period's values; returns how many measures got a value and which ones the source left empty."""
        rows = data.get("data") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            raise SchemaError("ROOT_TYPE", "variable-data-section")
        if isinstance(data.get("page-count"), int) and data["page-count"] > 1:
            raise SchemaError("SECTION_TOO_LARGE", "%d/%d" % (indicator.variable, indicator.section))
        period, start, end = period_bounds(indicator.frequency, year, index)
        presentations = ctx.checkpoint("presentations") or {}       # resolved by _indicator before the unit opened
        seen: set[int] = set()
        empty: list[int] = []
        for position, row in enumerate(rows):
            where = "data[%d]" % position
            if not isinstance(row, dict) or row.get("id-zmienna") != indicator.variable or row.get("id-przekroj") != indicator.section:
                raise SchemaError("ROW_SCOPE", where)
            matches = True
            for number in range(1, 9):
                dimension = row.get("id-wymiar-%d" % number)
                if dimension is None:
                    break
                if positions.get(dimension) != row.get("id-pozycja-%d" % number):
                    matches = False
                    break
            if not matches:
                continue
            if not _same_period(row, year, period_id):
                ctx.reject(where, "PERIOD_MISMATCH")               # a number for another year or period is not this one
                continue
            presentation_id = row.get("id-sposob-prezentacji-miara")
            if not isinstance(presentation_id, int) or isinstance(presentation_id, bool):
                raise SchemaError("FIELD_TYPE", where + ".id-sposob-prezentacji-miara")
            if presentation_id in seen:
                raise SchemaError("AMBIGUOUS_ROW", where)          # two rows for one measure: refuse rather than pick
            seen.add(presentation_id)
            if row.get("wartosc") is None:
                empty.append(presentation_id)                      # the source marks "no value"; nothing is invented
                continue
            facts = presentations.get(str(presentation_id))
            if facts is None:
                raise SchemaError("PRESENTATION_UNKNOWN", str(presentation_id))
            series_id = "gus:dbw:%d:%d:%d" % (indicator.variable, indicator.section, presentation_id)
            metadata: dict[str, Any] = {
                "variable": indicator.variable, "section": indicator.section, "presentation": presentation_id,
                "section_name": meta["section_name"], "presentation_description": facts["description"],
                "last_update": meta["last_update"], "next_update": meta["next_update"], "human_url": HUMAN,
                "indicator_key": indicator.key}
            if presentation_id in indicator.dashboard:
                metadata["dashboard"] = indicator.dashboard[presentation_id]
            ctx.put_series(Series(
                series_id=series_id, source_id=self.source_id,
                source_series_key="%d/%d/%d" % (indicator.variable, indicator.section, presentation_id),
                name="GUS: %s — %s" % (indicator.title, facts["label"] or facts["description"]),
                definition=meta["definition"], unit=facts["unit"], frequency=indicator.frequency, geo="PL",
                seasonal_adjustment=facts["seasonal_adjustment"], measure=facts["measure"], price_basis=facts["price_basis"],
                source_url="%s/variable/variable-meta?id-zmiennej=%d&lang=pl" % (API, indicator.variable), metadata=metadata))
            flags = ["%s=%s" % (label, row[key]) for key, label in (("id-flaga", "flag"), ("id-brak-wartosci", "no_value"), ("id-tajnosci", "confidentiality"))
                     if isinstance(row.get(key), int)]
            ctx.put_observation(Observation(
                series_id=series_id, period=period, period_start=start, period_end=end,
                value_text=value_text(row, where), response_sha256=response_sha256,
                published_at=None, source_ref="DBW %d/%d" % (indicator.variable, indicator.section),
                status_flag=";".join(flags) or None))
        return len(seen) - len(empty), sorted(empty)


def _same_period(row: Mapping[str, Any], year: int, period_id: int) -> bool:
    """The row is for the year and the period id that were asked for (both fields present and equal)."""
    return all(isinstance(row.get(key), int) and not isinstance(row.get(key), bool) and row[key] == wanted
               for key, wanted in (("id-daty", year), ("id-okres", period_id)))


def _presentation_ids(indicator: Indicator, positions: Mapping[int, int], data: Any, year: int, period_id: int) -> list[int]:
    """The presentation ids _store_period will look up, in its order: the same row walk, stopping where it refuses
    the period, so exactly the dictionary requests it used to make are made, only before the write transaction."""
    rows = data.get("data") if isinstance(data, dict) else None
    if not isinstance(rows, list) or (isinstance(data.get("page-count"), int) and data["page-count"] > 1):
        return []
    found: list[int] = []
    seen: set[int] = set()
    for row in rows:
        if not isinstance(row, dict) or row.get("id-zmienna") != indicator.variable or row.get("id-przekroj") != indicator.section:
            break
        matches = True
        for number in range(1, 9):
            dimension = row.get("id-wymiar-%d" % number)
            if dimension is None:
                break
            if positions.get(dimension) != row.get("id-pozycja-%d" % number):
                matches = False
                break
        if not matches or not _same_period(row, year, period_id):
            continue
        presentation_id = row.get("id-sposob-prezentacji-miara")
        if not isinstance(presentation_id, int) or isinstance(presentation_id, bool) or presentation_id in seen:
            break
        seen.add(presentation_id)
        if row.get("wartosc") is not None:
            found.append(presentation_id)
    return found


def _plain(value: Any) -> list[str]:
    return html_to_lines(value, max_lines=12, max_length=600) if isinstance(value, str) else []
