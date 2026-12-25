"""How two published values of one series may be compared (contract gi-series-comparison/1).

Percent-type series (rates, shares, changes in %) differ in percentage points, never in percent of percent; GUS
indices with base 100 differ in index points and the index itself already says the change against its base period
(102.4 = +2.4% against the same period a year earlier); levels, prices and exchange rates differ absolutely and in percent.
A publication date the source does not give is reported as missing, never filled in with the fetch time.
"""
from __future__ import annotations

import math
import re
from datetime import datetime
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation
from typing import Any, Mapping

CONTRACT = "gi-series-comparison/1"
PCT_MEASURES = {"RATE_PCT", "SHARE_OF_POPULATION_PCT", "SHARE_OF_GDP_PCT", "YOY_CHANGE_PCT", "QOQ_CHANGE_PCT", "MOM_CHANGE_PCT"}
BASE100 = {"INDEX_PREVIOUS_PERIOD_100": "poprzedni okres = 100",
           "INDEX_SAME_PERIOD_PREVIOUS_YEAR_100": "analogiczny okres roku poprzedniego = 100",
           "INDEX_DECEMBER_PREVIOUS_YEAR_100": "grudzień roku poprzedniego = 100"}
# GI-I41: baza „grudzień roku poprzedniego” jest wspólna tylko w obrębie roku kalendarzowego; przejście grudzień → styczeń
# zmienia bazę, więc różnica dwóch publikacji z różnych lat nie jest zwykłą dynamiką.
_BASE_WITHIN_YEAR = frozenset({"INDEX_DECEMBER_PREVIOUS_YEAR_100"})
# Jednostki będące rzeczownikiem policzalnym: forma przy liczbie 1, 2–4 (bez 12–14), pozostałych całkowitych i przy ułamku.
_COUNT_NOUNS = {"identyfikatory": ("identyfikator", "identyfikatory", "identyfikatorów", "identyfikatora"),
                "lata": ("rok", "lata", "lat", "roku"),
                "osób": ("osoba", "osoby", "osób", "osoby")}
_DECIMAL = re.compile(r"-?(\d+)(\.\d+)?")


def rule(measure: str | None, unit: str | None) -> dict[str, Any]:
    measure, unit = measure or "", unit or ""
    if measure in BASE100:
        result = {"contract": CONTRACT, "rule": "INDEX_BASE100_POINTS", "change_unit": "pkt",
                  "reading": "Wartość minus 100 to zmiana w procentach względem okresu bazowego (%s)." % BASE100[measure],
                  "between_releases": "różnica w punktach indeksu, nie w %"}
        if measure in _BASE_WITHIN_YEAR:
            result.update({"comparable_between_releases": "WITHIN_CALENDAR_YEAR",
                           "between_releases": "różnica w punktach indeksu, nie w %; tylko w obrębie jednego roku (baza zmienia się w styczniu)"})
        return result
    if measure.startswith("INDEX"):
        return {"contract": CONTRACT, "rule": "INDEX_LEVEL", "change_unit": "pkt i %", "reading": "Indeks o stałej bazie (%s)." % unit,
                "between_releases": "różnica w punktach i względna zmiana w %"}
    # V51 R39-08: a value in % is percent-type whatever its measure was classified as (GUS DBW: a presentation the dictionary
    # names other than "wartość"/"relacja" becomes OTHER); its change is never a percent of a percent
    if measure in PCT_MEASURES or measure == "RATIO" and "%" in unit or unit.startswith("%"):
        return {"contract": CONTRACT, "rule": "PERCENTAGE_POINTS", "change_unit": "p.p.",
                "reading": "Wartość jest już w procentach (%s)." % unit,
                "between_releases": "różnica w punktach procentowych (p.p.), nie w %"}
    return {"contract": CONTRACT, "rule": "ABSOLUTE_AND_RELATIVE", "change_unit": unit or "jednostka szeregu",
            "reading": "Poziom w jednostce: %s." % (unit or "nieopisana"),
            "between_releases": "różnica bezwzględna i względna zmiana w %"}


def not_comparable(series_rule: Mapping[str, Any], latest_period: Any = None, previous_period: Any = None,
                   latest_flag: Any = None, previous_flag: Any = None) -> str | None:
    """Powód, dla którego dwóch publikacji nie wolno porównać wprost, albo None. GI-I41: baza zmienia się z rokiem.
    V51 R15 (H-1): SOURCE_STATUS_DIFFERS, gdy oznaczenie źródła przy obu wartościach jest różne, a co najmniej jedno
    jest kodem, którego GI nie umie odczytać (np. GUS DBW 0 z no_value=1 po zwykłym 5). Znaczenia kodu nie zgadujemy:
    takiej różnicy nie podajemy jako zmiany. Ten sam kod przy obu wartościach, flagi znane (wstępna, szacunkowa,
    ostateczna, dzień notowania) i brak flagi porównują się jak dotąd."""
    if series_rule.get("comparable_between_releases") == "WITHIN_CALENDAR_YEAR":
        if not latest_period or not previous_period:
            return "BASE_UNKNOWN"
        if str(latest_period)[:4] != str(previous_period)[:4]:
            return "BASE_CHANGED"
    latest_flag, previous_flag = str(latest_flag or "").strip(), str(previous_flag or "").strip()
    if latest_flag != previous_flag and (_unread(latest_flag) or _unread(previous_flag)):
        return "SOURCE_STATUS_DIFFERS"
    return None


def exact(value: Any) -> Decimal | None:
    """The value as an exact finite decimal: the source's text as written, a float by its shortest repr."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = Decimal(value.strip()) if isinstance(value, str) else Decimal(repr(value)) if isinstance(value, float) \
            else Decimal(value) if isinstance(value, (int, Decimal)) else None
    except (InvalidOperation, ValueError):
        return None
    return number if number is not None and number.is_finite() else None


def _number(value: Decimal, places: int) -> float | None:
    """A JSON number rounded to `places` decimals; None when no finite float holds it (never Infinity)."""
    if value.adjusted() < 15:                       # rounding to `places` fits the default 28-digit context
        value = value.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_EVEN)
    number = float(value)
    return number if math.isfinite(number) else None


def change(series_rule: Mapping[str, Any], latest: Any, previous: Any,
           latest_period: Any = None, previous_period: Any = None,
           latest_flag: Any = None, previous_flag: Any = None) -> dict[str, Any] | None:
    """GI-I26: computed on exact decimals (pass the value_text where there is one); a step that no finite number holds
    is no change (null), a percent that none holds is null - JSON never gets Infinity."""
    latest, previous = exact(latest), exact(previous)
    if latest is None or previous is None:
        return None
    if not_comparable(series_rule, latest_period, previous_period, latest_flag, previous_flag):
        return None
    diff = _number(latest - previous, 6)
    if diff is None:
        return None
    kind = series_rule["rule"]
    if kind == "PERCENTAGE_POINTS":
        return {"absolute": diff, "absolute_unit": "p.p.", "percent": None}
    if kind == "INDEX_BASE100_POINTS":
        return {"absolute": diff, "absolute_unit": "pkt", "percent": None}
    percent = _number((latest / previous - 1) * 100, 3) if previous else None
    return {"absolute": diff, "absolute_unit": series_rule["change_unit"], "percent": percent}


def publication(row: Mapping[str, Any], *, dataset_dated: bool = False, dataset_updated_at: str | None = None) -> dict[str, Any]:
    """The publication date of one value as the source documents it. GI-I36: a source that dates only its whole dataset
    (`dataset_dated`: WDI lastupdated, BDL lastUpdate, Eurostat updated) gives no publication date of a value — two years
    refreshed on one day were not both published that day. Its date is reported apart (DATASET_UPDATE_ONLY,
    dataset_updated_at: the series' latest, else the one a value was stored with before GI-I36), with the moment GI first
    read the number. Stored rows are not rewritten; only their reading changes. Without any dataset date: not provided."""
    # GI-I27: the moment GI first read this number, not the time of a later version that only added a document
    first_seen = row.get("first_seen_at") or row.get("recorded_at")
    if dataset_dated and (dataset_updated_at or row.get("published_at")):
        return {"published_at": None, "published_at_status": "DATASET_UPDATE_ONLY",
                "dataset_updated_at": dataset_updated_at or row.get("published_at"), "first_seen_by_gi_at": first_seen}
    if row.get("published_at") and not dataset_dated:
        return {"published_at": row["published_at"], "published_at_status": "FROM_SOURCE"}
    return {"published_at": None, "published_at_status": "NOT_PROVIDED_BY_SOURCE", "first_seen_by_gi_at": first_seen}


def series_dates(adapter: Any, metadata: Mapping[str, Any] | None) -> dict[str, Any]:
    """publication() keywords for the series of `adapter` (SourceAdapter.observation_dates, GI-I36)."""
    if getattr(adapter, "observation_dates", "OBSERVATION") != "DATASET":
        return {}
    value = (metadata or {}).get("dataset_updated_at")
    return {"dataset_dated": True, "dataset_updated_at": value if isinstance(value, str) else None}


def unit_after(value: Any, unit: str | None) -> str:
    """Jednostka w formie zgodnej z liczbą, po której stoi w tekście: „97 identyfikatorów”, „1 identyfikator”, „64,2 roku”.
    Zapisana jednostka szeregu się nie zmienia; nieodmienne („% PKB”, „USD”) i wartości niebędące liczbą zostają bez zmian."""
    unit = unit or ""
    forms = _COUNT_NOUNS.get(unit)
    match = _DECIMAL.fullmatch(str(value))
    if forms is None or match is None:
        return unit
    if match.group(2):
        return forms[3]
    whole = int(match.group(1))
    if whole == 1:
        return forms[0]
    if whole % 10 in (2, 3, 4) and whole % 100 not in (12, 13, 14):
        return forms[1]
    return forms[2]


# Source status flags in plain Polish (the same reading as the product layer's legend). Unknown codes are shown as the source
# wrote them, never guessed; no flag and the SDMX code "A" (normal value) mean nothing to say.
_FLAG_PL = {"p": "wstępna", "preliminary": "wstępna", "provisional": "wstępna", "prov": "wstępna", "a:prov": "wstępna",
            "e": "szacunkowa", "final": "ostateczna", "def": "ostateczna", "a:def": "ostateczna"}


def flag_label(flag: Any) -> str:
    raw = str(flag or "").strip()
    if not raw or raw == "A":
        return "bez oznaczenia"
    if raw.startswith("trading_date="):
        return "dzień notowania " + raw.split("=", 1)[1][:20]
    return _FLAG_PL.get(raw.lower()) or "oznaczenie źródła „%s”" % raw[:40]


def _unread(flag: str) -> bool:
    """Kod źródła, którego GI nie odczytuje (flag_label pokazuje go tylko w postaci źródła)."""
    return flag_label(flag).startswith("oznaczenie źródła")


def is_provisional(flag: Any) -> bool:
    """GI-I42: ta sama klasyfikacja co flag_label — p, P, provisional, A:PROV… to dane wstępne; „A” i brak flagi nie."""
    return _FLAG_PL.get(str(flag or "").strip().lower()) == "wstępna"


_RECORD_TIMES = frozenset({"occurred_at", "published_at", "source_updated_at"})


def _stamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or "T" not in value:
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else None


def time_rounding_only(changed: Any) -> bool:
    """A record revision that only moved its times by less than a minute: no change of content.

    GOV.UK drops the seconds of `public_timestamp` some time after publication (07:01:07 -> 07:01:00): 42 of the 57
    revisions of its press releases from 25 XI to 17 XII 2026 were only that, and each one was reported to the newsroom
    as "korekta wcześniejszej informacji" (about 5 per edition). The revision stays in the store and the change stream.
    """
    if not isinstance(changed, list) or not changed:
        return False
    for entry in changed:
        if not isinstance(entry, Mapping) or entry.get("field") not in _RECORD_TIMES:
            return False
        before, after = _stamp(entry.get("before")), _stamp(entry.get("after"))
        if before is None or after is None or abs((after - before).total_seconds()) >= 60:
            return False
    return True


def value_changed(before: Any, after: Any) -> bool:
    """A revision changed the value (not only its status flag). Numbers compare as exact decimals ('3.10' = '3.1',
    9007199254740992 != 9007199254740993); anything else compares as written."""
    old, new = exact(before), exact(after)
    if old is None or new is None:
        return before != after
    return old != new
