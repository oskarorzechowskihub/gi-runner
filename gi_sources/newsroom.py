"""GI → newsroom: event detection → verification → case (sprawa) → editorial draft → edition plan → portal projection.

Contract gi-newsroom-feed/1. Private editorial support: it PUBLISHES NOTHING, approves nothing and writes only where the caller
says. Every item keeps its official link, the SHA-256 of the response it came from and the reason for its classification.

Rules that keep statistics from becoming false news:
* A record NEW to the store is an EVENT when the source itself dates it inside the edition window, or up to 7 days earlier when
  it was found by a later run of an already running source (no earlier edition could carry it: Dz.U. acts of Friday appear in
  the ELI API on Monday, an item dated minutes before a cutoff is read after it). A first import of an older register — older
  than 7 days, or read by the source's first complete run — is BACKFILL ("new to the store" is not "new at the source").
* A series update is a STAT_RELEASE only when it brings a period later than anything stored before the window; older periods are
  STAT_BACKFILL and corrections of published periods are STAT_REVISION — revisions never become news of the day.
* A STAT_RELEASE is a news candidate only for headline series (or an actual change of a policy-rate level); all others go to
  the data appendix of the edition.
* Window = the planned window of edition D (sd-planned-window/1): (D−1 20:45, D 20:45] Europe/Warsaw, boundaries in local
  time (23 h / 25 h on DST change days), since_source PLANNED_WINDOW (GI package hand-off 20:46, editing afterwards). It
  depends only on the date D — not on the edition state nor on the last approved publication cutoff. An explicit other `since`
  (local tools, acceptance replay) keeps the former marker PREVIOUS_EDITION_CUTOFF and a non-standard cutoff without `since`
  keeps ASSUMED_24H; the cloud GI delivery accepts only PLANNED_WINDOW. Anything detected later belongs to the next edition.
  Before the cutoff the plan is OPEN and must not be closed.
* Draft sentences are assembled from stored fields only (numbers, dates, titles, sources) — no generated claims.
"""
from __future__ import annotations

import argparse
import json
import re
from collections import Counter
from datetime import date, datetime, time, timedelta, timezone
from decimal import ROUND_HALF_UP, Context, Decimal
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping
from urllib.parse import urlsplit

from . import comparison, country_names
from .adapter import WARSAW, SourceAdapter
from .runner import freshness
from .store import REREAD_SQL, SourceStore, parse_utc, utc_text

CONTRACT = "gi-newsroom-feed/1"
# Editorial information cutoff 20:45 Europe/Warsaw (GI package hand-off 20:46, editing afterwards — owner's rule 26.11.2026).
CUTOFF = time(20, 45)
OFFICIAL_SUFFIXES = (".gov.pl", ".europa.eu", ".worldbank.org", ".federalreserve.gov", ".treasury.gov", ".emsc-csem.org", ".nbp.pl",
                     ".gov.uk", "www.federalregister.gov", "www.pm.gov.au", "japan.kantei.go.jp", ".noaa.gov")
# record type → (topic, what kind of event, base importance)
EVENT_TYPES = {
    "sejm_voting": ("polityka-polska", "Głosowanie w Sejmie", 1), "sejm_process": ("prawo-polska", "Proces legislacyjny", 2),
    "sejm_print": ("prawo-polska", "Druk sejmowy", 1), "legal_act": ("prawo-polska", "Akt prawny opublikowany", 3),
    "government_project": ("rzad-polska", "Wykaz prac legislacyjnych rządu", 1), "sejm_interpellation": ("polityka-polska", "Interpelacja", 0),
    "press_release": ("instytucje-finansowe", "Komunikat instytucji finansowej", 1), "eu_press_release": ("instytucje-ue", "Komisja Europejska", 1),
    "gov_press_release": ("rzady-swiat", "Komunikat rządu", 1), "us_federal_register": ("prawo-usa", "Federal Register", 0),
    "earthquake": ("zagrozenia-naturalne", "Trzęsienie ziemi", 1),
    "noaa_geomagnetic_bulletin": ("pogoda-kosmiczna", "Komunikat pogodowy NOAA SWPC", 1),
    "worldbank_project_approval": ("projekty-rozwojowe", "Zatwierdzenie finansowania przez Bank Światowy", 1),
    "fcdo_advice_update": ("komunikaty-konsularne", "Aktualizacja komunikatu FCDO", 0),
}
AHEAD_TYPES = {"sejm_sitting", "sejm_committee_sitting"}
REFERENCE_TYPES = {"sejm_mp", "sejm_club", "sejm_committee", "sejm_voting_votes"}
HEADLINE_SERIES = {"eurostat-eu:hicp:PL", "eurostat-eu:hicp:EU", "eurostat-eu:unemployment:PL", "eurostat-eu:gdp:PL",
                   "eurostat:prc_hicp_minr:EA20:TOTAL:RCH_A", "nbp:A:EUR", "nbp:A:USD", "ecb:KR:DFR", "ecb:KR:MRR_FR"}
POLICY_RATES = {"ecb:KR:DFR", "ecb:KR:MRR_FR", "ecb:KR:MLFR"}
# Dz.U./M.P. notices that republish or correct existing law without changing it (title wording of the ELI record).
_NO_NEW_LAW = re.compile(r"\bo\s+sprostowaniu\s+błęd|\bw\s+sprawie\s+ogłoszenia\s+jednolitego\s+tekstu\b", re.IGNORECASE)
EKSPRES_MIN, KONESER_MIN = 2, 1          # importance thresholds; below KONESER_MIN = application/portal only
OVERVIEW_LIMIT, COUNTRY_LIMIT = 40, 50   # portal lists: cases of the overview; events and releases (each) of one country
CASE_RELATIONS = ("DECIDED_IN_VOTING", "INITIATED_BY_PRINT", "PART_OF_PROCESS", "PUBLISHED_AS", "HAS_GOVERNMENT_STAGE", "SAME_EVENT_AS")


def edition_window(edition: date, cutoff: time = CUTOFF, since: datetime | None = None) -> tuple[str, str]:
    """(since, until) in UTC. None → planned window (D−1 cutoff, D cutoff] in Warsaw local time; `since` = explicit other start."""
    end = datetime.combine(edition, cutoff, WARSAW).astimezone(timezone.utc)
    if since is not None:
        if since.tzinfo is None:
            raise ValueError("since must carry a time zone")
        if since.astimezone(timezone.utc) >= end:
            raise ValueError("since must be earlier than this edition's cutoff")
        return utc_text(since.astimezone(timezone.utc)), utc_text(end)
    return utc_text(datetime.combine(edition - timedelta(days=1), cutoff, WARSAW).astimezone(timezone.utc)), utc_text(end)


def official(url: Any) -> bool:
    parts = urlsplit(url) if isinstance(url, str) else None
    return bool(parts and parts.scheme == "https" and parts.hostname and parts.hostname.endswith(OFFICIAL_SUFFIXES))


def event_time(record: Mapping[str, Any]) -> str | None:
    """For a legal act the news is its publication (occurred_at may hold another legal date); otherwise when it happened."""
    if record.get("record_type") == "legal_act":
        return record.get("published_at") or record.get("occurred_at")
    return record.get("occurred_at") or record.get("published_at")


def shown_time(record: Mapping[str, Any]) -> str | None:
    """`event_time` as a reader may see it. The Commission's feed gives part of its releases without an hour, as midnight in Brussels
    (the same clock as Warsaw); nothing was published at that hour, so the reader gets the day alone."""
    when = event_time(record)
    if when and record.get("source_id") == "ec-press-corner" and len(when) > 10:
        local = parse_utc(when).astimezone(WARSAW)
        if (local.hour, local.minute, local.second) == (0, 0, 0):
            return local.date().isoformat()
    return when


def days_before(since: str, days: int) -> str:
    """`since` minus `days` as a UTC stamp; `since` itself when that would leave four-digit years (nothing that old exists)."""
    try:
        moment = parse_utc(since) - timedelta(days=days)
    except OverflowError:
        return since
    # strftime writes years below 1000 without padding, which parse_utc then refuses.
    return utc_text(moment) if moment.year >= 1000 else since


def after_first_import(store: SourceStore, imported: dict[str, str | None], change: Mapping[str, Any]) -> bool:
    """True when the change was detected after the source's first complete run (OK / OK_NO_CHANGE) had finished.

    Everything read before that is the initial import of the source's register. If the runs table no longer holds that
    first run, the earliest kept complete run stands in for it — never more is called news than before."""
    source = change["source_id"]
    if source not in imported:
        row = store.db.execute("SELECT MIN(finished_at) FROM runs WHERE source_id=? AND status IN ('OK','OK_NO_CHANGE') "
                               "AND finished_at IS NOT NULL", (source,)).fetchone()
        imported[source] = row[0] if row else None
    first = imported[source]
    return first is not None and change["detected_at"] > first


def not_after_window(value: str | None, until: str) -> bool:
    """GI-061: the event happened by the cutoff (a date-only time: by the cutoff's calendar day in Warsaw)."""
    if not value:
        return False
    if len(value) == 10:
        return value <= parse_utc(until).astimezone(WARSAW).date().isoformat()
    return value <= until


_UTC_STAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
_SHA256 = re.compile(r"[0-9a-f]{64}")


def _stamp(value: Any) -> bool:
    """GI-058: a real UTC moment in the store's format (2026-02-30, hour 25 or a missing value prove nothing)."""
    if not isinstance(value, str) or not _UTC_STAMP.fullmatch(value):
        return False
    try:
        parse_utc(value)
    except ValueError:
        return False
    return True


def at_least_window(value: str | None, since: str) -> bool:
    """Date-only source times ('2026-11-24') count by calendar day in Warsaw."""
    if not value:
        return False
    if len(value) == 10:
        return value >= parse_utc(since).astimezone(WARSAW).date().isoformat()
    return value >= since


class _Cases:
    def __init__(self) -> None:
        self.parent: dict[str, str] = {}

    def find(self, key: str) -> str:
        self.parent.setdefault(key, key)
        while self.parent[key] != key:
            self.parent[key] = self.parent[self.parent[key]]
            key = self.parent[key]
        return key

    @staticmethod
    def rank(key: str) -> tuple[int, str]:
        # A legislative process anchors its case (prints, votings and the published act hang on it).
        return (0 if ":process:" in key else 1, key)

    def join(self, a: str, b: str) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            keep, drop = sorted((ra, rb), key=self.rank)
            self.parent[drop] = keep


def verify(item: dict[str, Any], adapter: SourceAdapter | None, state: Mapping[str, Any] | None, now: datetime, until: str,
           confirmations: int) -> dict[str, Any]:
    """VERIFIED only on full evidence. GI-056: the record's own validation is VALID (PARTIAL, missing or unknown is not).
    GI-057: the digest is 64 hex characters and a fetch receipt of the same source recorded it (evidence.receipt, set by
    classify() from the store; a bare item without it proves nothing). GI-058: detected_at is a real UTC moment, by the cutoff."""
    evidence = item.get("evidence") or {}
    detected = item.get("detected_at")
    checks = {
        "rights_public": bool(adapter and adapter.rights.public_projection == "ALLOW"),
        "official_link": official(item.get("official_url")),
        "source_fresh": bool(adapter and freshness(state or {}, adapter, now) == "FRESH"),
        "validation_valid": item.get("validation_status") == "VALID",
        "evidence_sha256": bool(isinstance(evidence.get("response_sha256"), str) and _SHA256.fullmatch(evidence["response_sha256"])
                                and evidence.get("receipt") is True),
        "before_cutoff": _stamp(detected) and detected <= until,
    }
    if not checks["rights_public"]:
        status = "BLOCKED_RIGHTS"
    elif all(checks.values()):
        status = "VERIFIED_OFFICIAL_SOURCE" if confirmations == 0 else "VERIFIED_CROSS_SOURCE"
    else:
        status = "NEEDS_CHECK"
    return {"status": status, "checks": checks, "confirmations": confirmations,
            "missing": [name for name, ok in checks.items() if not ok]}


def shown(adapters: Mapping[str, SourceAdapter], source_id: str | None) -> bool:
    """GI-I07: whether data of this source may be shown outside GI (public projection ALLOW) — one rule for every part of a case."""
    adapter = adapters.get(source_id or "")
    return bool(adapter and adapter.rights.public_projection == "ALLOW")


def _hosts(adapter: SourceAdapter | None) -> set[str]:
    return {host.lower() for host in (adapter.allowed_hosts if adapter else ())}


def confirmation(store: SourceStore, adapters: Mapping[str, SourceAdapter], other_id: str, own_source: str,
                 until: str) -> str | None:
    """GI-062: the source of a linked record when it really confirms the event, else None. It counts only as known at the
    cutoff (the record as of `until`), VALID, with a digest a receipt of its own source recorded, from a source FRESH at
    `until` (GI-I14: its state then, not at build time) whose data may be shown, and independent: another source reading
    the same hosts (the same provenance, e.g. two services of one API) is a second reference to one origin, not a
    confirmation."""
    other = store.record_at(other_id, until)
    if other is None or other["source_id"] == own_source or other.get("validation_status") != "VALID":
        return None
    adapter, own = adapters.get(other["source_id"]), adapters.get(own_source)
    if adapter is None or adapter.rights.public_projection != "ALLOW":
        return None
    if freshness(store.source_state_at(other["source_id"], until) or {}, adapter, parse_utc(until)) != "FRESH":
        return None
    if not store.receipt_bound(other["source_id"], other["response_sha256"], until):
        return None
    if _hosts(adapter) & _hosts(own):
        return None
    return other["source_id"]


def _revision(store: SourceStore, series_id: str, detail: Mapping[str, Any], change_id: int) -> dict[str, Any]:
    flag_before, flag_after = store.revision_flags(series_id, detail.get("period"), detail.get("revision"))
    return {"change_id": change_id, "period": detail.get("period"), "before": detail.get("before"), "after": detail.get("after"),
            "status_before": flag_before, "status_after": flag_after,
            "value_changed": comparison.value_changed(detail.get("before"), detail.get("after"))}


def _num(text: Any) -> float | None:
    try:
        return float(text)
    except (TypeError, ValueError):
        return None


# A forecast that no longer stands, with the reason given in place of a news item (V51 R48-01, GI-154).
NO_LONGER_VALID = {"WATCH_CANCELLED": "prognoza odwołana przez NOAA przed zamknięciem wydania",
                   "WATCH_SUPERSEDED": "prognoza zastąpiona nowszą przez NOAA przed zamknięciem wydania"}


def committee_title(record: Mapping[str, Any], adapters: Mapping[str, SourceAdapter]) -> str | None:
    """Complete an empty subject heading from its consecutive topic bullets, without altering the source record."""
    title = record["title"]
    if record.get("record_type") != "sejm_committee_sitting" or not isinstance(title, str) or not title.casefold().endswith("na temat:"):
        return title
    adapter = adapters.get(record["source_id"])
    payload = record.get("payload")
    if not adapter or adapter.rights.public_projection != "ALLOW" or not isinstance(payload, dict) or payload.get("closed") is not False:
        return title
    lines = payload.get("agenda")
    if not isinstance(lines, list) or not lines or lines[0] != title:
        return title
    result = title
    for line in lines[1:]:
        if not isinstance(line, str) or not line.startswith(("– ", "— ", "- ", "• ")) or not line[2:].strip():
            break  # e.g. Referują: introduces speakers, not topics
        result += " " + line[2:].strip()
        if len(result) > 500:
            return result[:499].rstrip() + "…"
    return result


def classify(store: SourceStore, adapters: Mapping[str, SourceAdapter], *, since: str, until: str, now: datetime) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {k: [] for k in ("EVENT", "EVENT_UPDATE", "AHEAD", "BACKFILL", "STAT_RELEASE",
                                                             "STAT_BACKFILL", "STAT_REVISION", "AFTER_CUTOFF")}
    # Okno półotwarte (since, until]: zmiana wykryta dokładnie o `since` należy do poprzedniego zamknięcia (tam until jest włącznie),
    # więc sąsiednie pakiety nie dzielą ani jednej sekundy i nie zostawiają luki (znaczniki mają dokładność 1 s).
    # Select IDs in the covering time index before restoring change_id order.
    # Ordering the range directly can scan the entire archive for one edition.
    rows = store.db.execute(
        "SELECT c.*, " + REREAD_SQL + " AS reader_changed FROM changes c "
        "WHERE c.change_id IN (SELECT change_id FROM changes WHERE detected_at>?) ORDER BY c.change_id",
        (since,)).fetchall()
    # GI-060: the window is decided before deduplication, and each side has its own: a later change of the same kind and
    # entity after the cutoff is still listed in AFTER_CUTOFF (for the next edition), never swallowed by the earlier one.
    seen: set[tuple[Any, ...]] = set()
    seen_after: set[tuple[Any, ...]] = set()
    revised: dict[str, dict[str, Any]] = {}
    ahead: list[tuple[str, str, dict[str, Any]]] = []
    ahead_ids: set[str] = set()
    recent = days_before(since, 7)   # the same 7 days as for an update of an event (EVENT_UPDATE)
    imported: dict[str, str | None] = {}
    # GI-I06: every run writes one OBSERVATION_NEW per series (the newest period it brought), so a window can hold several.
    # A series is decided on all of them, not on the first: a new period anywhere is the release (from the run that brought
    # the newest period) and an older period anywhere is one backfill — whatever their order and number.
    series_runs: dict[str, list[tuple[str, Any]]] = {}
    for change in rows:
        if change["kind"] == "OBSERVATION_NEW" and change["entity_kind"] == "series" and change["detected_at"] <= until:
            period = json.loads(change["detail_json"] or "{}").get("period_start") or ""
            series_runs.setdefault(change["entity_id"], []).append((period, change))
    # A run crossing a cutoff stores a reading before it and announces it after it: the reading belongs to the later edition,
    # so the earlier one does not show it and the later one does not take it for already known.
    unannounced = {moment: store.unannounced(moment) for moment in (since, until)}
    for change in rows:
        kind, entity = change["kind"], change["entity_id"]
        if kind == "OBSERVATION_METADATA":
            continue     # GI-I27: the source filled in or corrected a date/document of an unchanged number: no reading
        if change["reader_changed"] and change["record_type"] in EVENT_TYPES and change["detected_at"] <= until:
            # before `seen`: a later real change of the same document in this window still counts
            out["BACKFILL"].append({"canonical_id": entity, "reason": "zmiana sposobu odczytu w GI — brak dowodu zmiany u źródła"})
            continue
        if kind == "REVISED" and change["record_type"] in EVENT_TYPES and change["detected_at"] <= until \
                and comparison.time_rounding_only(json.loads(change["detail_json"] or "{}").get("changed")):
            # the source only rounded a time (GOV.UK drops the seconds): not a correction; before `seen`, like above
            out["BACKFILL"].append({"canonical_id": entity, "reason": "źródło zaokrągliło czas (mniej niż minuta) — treść bez zmian"})
            continue
        detail = json.loads(change["detail_json"] or "{}")
        key = (kind, entity)
        base = {"change_kind": kind, "detected_at": change["detected_at"], "source_id": change["source_id"],
                "change_id": change["change_id"]}
        if kind == "OBSERVATION_REVISED" and key in seen and change["detected_at"] <= until:
            # GI-059: one item per series (the presentation groups), but every revision stays in it: each period and each
            # revision of a period with its change_id, and a count. Formerly the second period vanished behind the first.
            revised[entity]["revisions"].append(_revision(store, entity, detail, change["change_id"]))
            revised[entity]["revisions_count"] += 1
            revised[entity]["value_changed"] = any(r["value_changed"] for r in revised[entity]["revisions"])
            continue
        if change["detected_at"] > until:
            if key not in seen_after:
                seen_after.add(key)
                out["AFTER_CUTOFF"].append({**base, "entity_id": entity})
            continue
        if key in seen:
            continue
        seen.add(key)
        if change["entity_kind"] == "record":
            record = store.record_at(entity, until)
            if not record or record["record_type"] in REFERENCE_TYPES:
                continue
            item = {**base, "canonical_id": entity, "record_type": record["record_type"], "title": record["title"],
                    "status": record["status"], "occurred_at": record["occurred_at"], "published_at": record["published_at"],
                    "official_url": record["document_url"], "payload": record["payload"],
                    "validation_status": record.get("validation_status"),
                    "evidence": {"response_sha256": record["response_sha256"], "revision": record["revision"],
                                 "receipt": store.receipt_bound(record["source_id"], record["response_sha256"], until)}}
            if record["record_type"] in AHEAD_TYPES:
                # „Terminy w najbliższych dniach” = po zamknięciu wydania (until), jak w briefing.py. Posiedzenie z okna
                # (zakończone albo „PLANNED” z minioną godziną) już się odbyło — nie jest terminem na przyszłość.
                # Porównanie tekstowe ISO: data bez godziny z dnia wydania jest „mniejsza” od until tego dnia.
                when = record["effective_from"] or record["occurred_at"] or ""
                if when > until and not store.still_listed(record):
                    # Gone from the source's listing before the edition was built: a committee sitting listed once and
                    # dropped (ASW 156 next to ASW 153 on 10 XII 2026, FPB 395 next to FPB 374 on 14 XII — the same
                    # sitting twice in "Terminy"), a cancelled one, or a planned sitting that got its number.
                    out["BACKFILL"].append({**item, "reason": "termin zniknął z listy źródła przed zamknięciem wydania"})
                elif when > until:
                    if entity not in ahead_ids:   # NOWY i POPRAWIONY w oknie to ten sam stan rekordu na cutoff — jeden termin
                        ahead_ids.add(entity)
                        item["title"] = committee_title(record, adapters)
                        ahead.append((when, entity, item))
                else:
                    out["BACKFILL"].append({**item, "reason": "posiedzenie w oknie albo wcześniej — nie jest terminem na przyszłość"})
            elif record["record_type"] not in EVENT_TYPES:
                out["BACKFILL"].append({**item, "reason": "typ rekordu poza katalogiem wydarzeń"})
            elif record["status"] in NO_LONGER_VALID and (store.record_at(entity, since) or record)["status"] in NO_LONGER_VALID:
                # V51 R48-01, GI-154: a forecast NOAA has withdrawn or replaced by the cutoff is not news; the record and its
                # history keep it. When it stood at the previous cutoff, that edition may have printed it: the change then goes
                # on as an ordinary update for the editors (readers get new events only). A closed edition is not changed.
                out["BACKFILL"].append({**item, "reason": NO_LONGER_VALID[record["status"]]})
            elif not not_after_window(event_time(record), until) and event_time(record):
                # GI-061: dated after the cutoff (an announcement, an embargoed or mis-dated entry): never an EVENT of this
                # edition. A date ahead when the date readers see (occurred_at) is the future one; otherwise accounted
                # with its reason (a legal act signed earlier but dated for publication later is checked, not announced).
                if (record["occurred_at"] or "") > until:
                    if entity not in ahead_ids:
                        ahead_ids.add(entity)
                        if record["record_type"] == "legal_act":     # DU/2026/1760 came from ELI signed on 2027-12-17 (23 XII 2026)
                            item["date_note"] = "data podpisania ze źródła jest w przyszłości — błąd do sprawdzenia, nie termin"
                        ahead.append((record["occurred_at"], entity, item))
                else:
                    out["BACKFILL"].append({**item, "reason": "data zdarzenia po zamknięciu wydania — do sprawdzenia, nie wydarzenie"})
            elif kind == "REVISED":
                item["changed"] = [c.get("field") for c in detail.get("changed", [])][:8]
                out["EVENT_UPDATE" if at_least_window(event_time(record), recent) else "BACKFILL"].append(item)
            elif at_least_window(event_time(record), since):
                out["EVENT"].append(item)
            elif at_least_window(event_time(record), recent) and after_first_import(store, imported, change):
                # Dated before the window but read only now by a source that had already completed a run: no earlier
                # edition carried it (each change belongs to exactly one window by detected_at), so it is new here.
                # Measured on the 17 XII copy: 49 Dz.U. acts of a Friday or of a day before read on Monday or two days
                # later, and items dated minutes before a cutoff and read after it, appeared in no edition at all.
                out["EVENT"].append(item)
            else:
                out["BACKFILL"].append({**item, "reason": "pierwszy import starszej pozycji (źródło datuje ją przed oknem)"})
        elif change["entity_kind"] == "series":
            series = store.series(entity)
            if not series:
                continue
            item = {**base, "series_id": entity, "name": series["name"], "unit": series["unit"], "geo": series["geo"],
                    "frequency": series["frequency"], "measure": series["measure"], "official_url": series["source_url"],
                    "human_url": series["metadata"].get("human_url")}
            if kind == "OBSERVATION_REVISED":
                # status_before/after from the kept revisions: a revision that changed only the flag (Eurostat 'p' → final)
                # keeps its value — the redakcja must see that, not a "5.1 → 5.1" correction
                first = _revision(store, entity, detail, change["change_id"])
                entry = {**item, "period": first["period"], "before": first["before"], "after": first["after"],
                         "status_before": first["status_before"], "status_after": first["status_after"],
                         "value_changed": first["value_changed"], "revisions": [first], "revisions_count": 1}
                revised[entity] = entry
                out["STAT_REVISION"].append(entry)
                continue
            before = store.db.execute("SELECT MAX(period_start) FROM observations WHERE series_id=? AND recorded_at<=? AND run_id IS NOT ?",
                                      (entity, since, unannounced[since].get(entity))).fetchone()[0]
            latest = store.latest_observations(entity, 2, until=until, unannounced=unannounced[until])
            if not latest:
                continue
            # GI-I05: a release carries the same evidence as a record, from the version known at the cutoff: VALID only when
            # the source gave a number (':' or '..' is stored with value NULL), and whether this series' own source recorded
            # the response digest by the cutoff. Without both verify() could never confirm a correct release.
            item.update({"period": latest[0]["period"], "value": latest[0]["value_text"], "status_flag": latest[0]["status_flag"],
                         "previous_period": latest[1]["period"] if len(latest) > 1 else None,
                         "previous_value": latest[1]["value_text"] if len(latest) > 1 else None,
                         "validation_status": "VALID" if latest[0]["value"] is not None else "PARTIAL",
                         "evidence": {"response_sha256": latest[0]["response_sha256"], "revision": latest[0]["revision"],
                                      "receipt": store.receipt_bound(series["source_id"], latest[0]["response_sha256"], until)}})
            runs = series_runs.get(entity) or [(detail.get("period_start") or "", change)]
            if before is None or series["first_fetched_at"] > since:
                out["BACKFILL"].append({**item, "reason": "pierwszy import serii — to nie jest nowy odczyt"})
                continue
            if any(period <= before for period, _ in runs):
                out["STAT_BACKFILL"].append(dict(item))
            newest_period, newest = max(runs, key=lambda run: (run[0], run[1]["change_id"]))
            if newest_period > before:
                changed = _num(item["value"]) != _num(item["previous_value"])
                item.update({"change_id": newest["change_id"], "detected_at": newest["detected_at"],
                             "source_id": newest["source_id"],
                             "headline": entity in HEADLINE_SERIES and (entity not in POLICY_RATES or changed)})
                out["STAT_RELEASE"].append(item)
    out["AHEAD"] = [item for _, _, item in sorted(ahead, key=lambda entry: entry[:2])]   # chronologicznie, najbliższe pierwsze
    return out


_FINAL_PUNCTUATION = (".", "!", "?", "…")


def _closed(text: Any) -> str:
    """Tekst zakończony jedną kropką: tytuły ze źródła często same kończą się kropką („… 2026 r.”), wtedy nie dopisujemy drugiej."""
    text = str(text)
    return text if text.rstrip().endswith(_FINAL_PUNCTUATION) else text + "."


def _voting_result(p: Mapping[str, Any]) -> str:
    """Wynik głosowania w postaci, jaką ma w źródle. Nie każde głosowanie to za/przeciw: na liście (ON_LIST, np. wybór
    przedstawiciela spośród kandydatów) liczą się głosy na pozycje listy, a w głosowaniu kworum posłowie potwierdzają
    tylko obecność. Pakiet 18 XII 2026 podał oba jako „za 0, przeciw 0, wstrzymało się 0” (72/129 i 72/28)."""
    options = [option for option in p.get("options") or [] if isinstance(option, dict) and option.get("option")]
    if options:
        parts = ["%s — %s" % (option["option"], option["votes"] if option.get("votes") is not None else "brak liczby w źródle")
                 for option in options]
        if p.get("against_all") is not None:
            parts.append("przeciw wszystkim — %s" % p["against_all"])
        if p.get("abstain"):
            parts.append("wstrzymało się — %s" % p["abstain"])
        need = (" (wymagane: %s)" % p["majority_votes"]) if p.get("majority_votes") else ""
        return "głosowanie na liście%s: %s" % (need, ", ".join(parts))
    if [p.get(key) for key in ("yes", "no", "abstain")] == [0, 0, 0] and p.get("present") != 0:
        return "sprawdzenie kworum — obecnych" + (": brak liczby w źródle" if p.get("present") is None else " %s" % p["present"])
    return "za %s, przeciw %s, wstrzymało się %s" % (p.get("yes"), p.get("no"), p.get("abstain"))


def _sentence(item: Mapping[str, Any]) -> str:
    rt, p = item.get("record_type"), item.get("payload") or {}
    if rt == "sejm_voting":
        # Temat głosowania ze źródła bywa zakończony kropką („… — głosowanie nad całością projektu.”): wynik jest osobnym zdaniem,
        # więc nie powstaje „projektu. — za 419”, a kropki skrótu („2026 r.”) nie trzeba odróżniać od kropki zdania.
        return "Sejm głosował: %s Wynik: %s." % (_closed(item["title"]), _voting_result(p))
    if rt == "legal_act":
        return "Opublikowano: %s (%s), wejście w życie: %s." % (item["title"], p.get("display_address") or "adres publikacyjny w źródle",
                                                               p.get("entry_into_force") or "według aktu")
    if rt == "earthquake":
        return "Trzęsienie ziemi o magnitudzie %s: %s, %s UTC; zgłoszeń odczucia: %s." % (p.get("mag"), item["title"], (item.get("occurred_at") or "")[:16].replace("T", " "),
                                                                                            p.get("felt_reports"))
    if rt == "press_release":
        return "%s (%s): „%s”." % (p.get("institution") or "Instytucja", item.get("status") or "komunikat", item["title"])
    if rt == "noaa_geomagnetic_bulletin":
        # the bulletin's own time next to "odwołana" or "zastąpiona" would read as the time of that change
        gone = "; odwołany %s UTC" % p["cancelled_at"][:16].replace("T", " ") if p.get("cancelled_at") else \
            "; zastąpiony %s UTC biuletynem %s nr %s" % (p["superseded_at"][:16].replace("T", " "), *p["superseded_by"].split(":")) \
            if p.get("superseded_at") else ""
        return "%s NOAA SWPC, biuletyn %s nr %s, %s UTC%s." % (
            _closed(item["title"]), p["code"], p["serial"], item["occurred_at"][:16].replace("T", " "), gone)
    if rt == "worldbank_project_approval":
        return _closed("Bank Światowy podaje %s jako datę zatwierdzenia projektu %s: %s" % (
            item["occurred_at"], p["project_id"], item["title"]))
    if rt == "fcdo_advice_update":
        return "FCDO zmieniło publiczny komunikat podróżny. Zakres zmian podaje oficjalna strona GOV.UK."
    return _closed("%s: %s" % (EVENT_TYPES.get(rt, ("", "Zdarzenie", 0))[1], item.get("title")))


_PLAIN_NUMBER = re.compile(r"-?\d+(?:\.\d+)?")
_TWO_PLACES = Decimal("0.01")


def _pl_number(text: Any) -> str:
    """Liczba ze źródła w polskim zapisie: przecinek dziesiętny, od 10 000 grupy po 3 cyfry (twarda spacja).
    Więcej niż 2 cyfry po przecinku → zaokrąglenie do 2 (połówki od zera, decyzja właściciela 19 XII 2026: „224,496565614468”
    → „224,50”); do 2 cyfr zapis źródła bez zmian („64,2”, „2,65”). Zero po zaokrągleniu bez minusa („-0,004” → „0,00”).
    Tekst, który nie jest zwykłą liczbą dziesiętną, zostaje bez zmian. Wartość w JSON pakietu pozostaje surowa."""
    raw = str(text)
    if not _PLAIN_NUMBER.fullmatch(raw):
        return raw
    if len(raw.partition(".")[2]) > 2:
        raw = format(Decimal(raw).quantize(_TWO_PLACES, rounding=ROUND_HALF_UP, context=Context(prec=len(raw) + 3)), "f")
        if raw.startswith("-") and not raw.strip("-0."):
            raw = raw[1:]
    sign, digits = ("-", raw[1:]) if raw.startswith("-") else ("", raw)
    whole, _, fraction = digits.partition(".")
    if len(whole) > 4:
        whole = "\u00a0".join(whole[max(0, end - 3):end] for end in range(len(whole) % 3 or 3, len(whole) + 1, 3))
    return sign + whole + ("," + fraction if fraction else "")


# Adaptery, w których człon po ostatnim „ — ” w nazwie serii to z budowy nazwa gospodarki ze źródła (po angielsku).
_ECONOMY_NAME_SUFFIX = ("worldbank-",)


def _display_name(item: Mapping[str, Any], *, with_geo: bool = False) -> str:
    """Nazwa serii w zdaniach pakietu: kraj po polsku („— Czechy”, „— Trynidad i Tobago”, „(Bangladesz)”).

    Zamieniany jest tylko człon, który z budowy nazwy oznacza kraj serii: kod ISO (Eurostat: „— CZ”) albo angielska nazwa
    gospodarki (Bank Światowy). Inne człony po „ — ” (np. GUS: województwo, opis) zostają. Kod bez polskiej nazwy
    (agregaty jak UE-27 czy strefa euro, kody spoza ISO) zostaje w postaci źródła. Pole `name` w pakiecie pozostaje surowe.
    with_geo: kilka serii o tej samej nazwie (np. LEI w 11 krajach) — bez kraju zdania byłyby nierozróżnialne."""
    name, geo = item["name"], item.get("geo")
    country = country_names.pl_name(geo)
    if country and " — " in name:
        head, _, tail = name.rpartition(" — ")
        if tail == geo or str(item.get("source_id") or "").startswith(_ECONOMY_NAME_SUFFIX):
            return "%s — %s" % (head, country)
    if with_geo and geo:
        return "%s (%s)" % (name, country or geo)
    return name


def _stat_sentence(item: Mapping[str, Any], *, with_geo: bool = False) -> str:
    name = _display_name(item, with_geo=with_geo)
    prev = (" (poprzednio %s za %s)" % (_pl_number(item["previous_value"]), item["previous_period"])
            if item.get("previous_value") is not None else "")
    flag = " — dane wstępne" if comparison.is_provisional(item.get("status_flag")) else ""   # GI-I42: jedna klasyfikacja flag
    return "%s: %s %s za %s%s%s." % (name, _pl_number(item["value"]), comparison.unit_after(item["value"], item["unit"]),
                                     item["period"], prev, flag)


def build_feed(store: SourceStore, adapters: Mapping[str, SourceAdapter], *, edition: date, now: datetime, top: int = 8,
               cutoff: time = CUTOFF, since_at: datetime | None = None) -> dict[str, Any]:
    since, until = edition_window(edition, cutoff, since_at)
    # sd-planned-window/1: the default window at the standard cutoff is the planned window, also when `since_at` names its start.
    if (since, until) == edition_window(edition):
        since_source = "PLANNED_WINDOW"
    else:
        since_source = "PREVIOUS_EDITION_CUTOFF" if since_at is not None else "ASSUMED_24H"
    now_text = utc_text(now)
    open_plan = now_text < until
    effective_until = min(until, now_text)
    # GI-I14: the edition is judged by the state of its sources at effective_until (the cutoff of a closed edition, now
    # for an open plan), never by their state and the clock at build time: a failure minutes after the cutoff does not
    # unverify the edition, a recovery after it does not verify a source unavailable at the cutoff, and a rebuild of the
    # same edition gives the same judgement. The later current state is reported apart (source_state_after_cutoff).
    as_of = parse_utc(effective_until)
    states: dict[str, dict[str, Any]] = {}

    def state_at(source_id: str) -> dict[str, Any]:
        if source_id not in states:
            states[source_id] = store.source_state_at(source_id, effective_until) or {}
        return states[source_id]

    found = classify(store, adapters, since=since, until=effective_until, now=now)
    cases = _Cases()
    events = found["EVENT"] + found["EVENT_UPDATE"]
    by_id = {e["canonical_id"]: e for e in events}
    # Potwierdzenia = liczba INNYCH źródeł z rekordem tego samego zdarzenia. Lista zdarzeń może mieć ten sam rekord dwa razy
    # (NOWY i POPRAWIONY w jednym oknie), a jedno źródło może dać kilka kandydatów — liczymy każde źródło raz.
    confirming: dict[str, set[str]] = {}
    # GI-I38: the links valid at the edition's end (known by then and not yet retracted by their source), not every link
    # ever seen: a corrected relation no longer joins cases, and an earlier edition still groups as it did then.
    valid, valid_params = store.link_valid_clause("links", effective_until)
    for canonical_id in dict.fromkeys(event["canonical_id"] for event in events):
        cases.find(canonical_id)
        for row in store.db.execute(
            "SELECT from_id, relation, to_id FROM links WHERE (from_id=? OR to_id=?) AND %s AND relation IN (%s)"
            % (valid, ",".join("?" * len(CASE_RELATIONS))), (canonical_id, canonical_id, *valid_params, *CASE_RELATIONS)
        ):
            cases.join(row["from_id"], row["to_id"])
            if row["relation"] == "SAME_EVENT_AS":
                other_id = row["to_id"] if row["from_id"] == canonical_id else row["from_id"]
                own = by_id[canonical_id]["source_id"]
                other = confirmation(store, adapters, other_id, own, effective_until)
                if other is not None:
                    confirming.setdefault(canonical_id, set()).add(other)
    confirmations = {canonical_id: len(sources) for canonical_id, sources in confirming.items()}
    for event in events:
        adapter = adapters.get(event["source_id"])
        event["verification"] = verify(event, adapter, state_at(event["source_id"]), as_of, effective_until,
                                       confirmations.get(event["canonical_id"], 0))
        event["source"] = adapter.rights.attribution if adapter else event["source_id"]
        event["topic"], event["event_kind"], base = EVENT_TYPES[event["record_type"]]
        mag = (event.get("payload") or {}).get("mag")
        # Every point of the score carries its reason, so the editor sees WHY an item ranks where it does (no hidden weights).
        reasons = [(base, "rodzaj: %s" % event["event_kind"])]
        if isinstance(mag, (int, float)) and mag >= 5:
            reasons.append((2, "magnituda %.1f ≥ 5" % mag))
        if isinstance(mag, (int, float)) and mag >= 6:
            reasons.append((2, "magnituda %.1f ≥ 6" % mag))
        if event["record_type"] == "noaa_geomagnetic_bulletin" and (event.get("payload") or {}).get("scale") in {"G3", "G4", "G5"}:
            reasons.append((2, "silna lub wyższa kategoria NOAA"))
        if event["record_type"] == "sejm_voting" and "całoś" in str((event.get("payload") or {}).get("topic") or "").lower():
            reasons.append((2, "głosowanie nad całością ustawy"))
        if event["record_type"] == "press_release" and "monetary" in str(event.get("status") or "").lower():
            reasons.append((2, "decyzja polityki pieniężnej"))
        if event["record_type"] == "legal_act":
            # All acts start equal (+3), so a correction notice outranked a new statute on the act number alone
            # (18 XII: two „sprostowania błędu” and a consolidated text in Ekspres, three statutes outside it).
            act_title, act_type = str(event.get("title") or ""), str((event.get("payload") or {}).get("type") or "")
            if _NO_NEW_LAW.search(act_title):
                reasons.append((-2, "nie zmienia treści prawa (sprostowanie błędu albo tekst jednolity)"))
            elif act_type.lower() == "ustawa":
                reasons.append((1, "ustawa"))
        if event["record_type"] == "us_federal_register" and str(event.get("status")) in ("dokument prezydenta", "przepis"):
            reasons.append(({"dokument prezydenta": 3, "przepis": 1}[str(event.get("status"))], str(event.get("status"))))
        if confirmations.get(event["canonical_id"]):
            count = confirmations[event["canonical_id"]]
            reasons.append((1, "potwierdzone przez %d %s" % (count, "inne źródło" if count == 1 else "inne źródła"
                                                             if count % 10 in (2, 3, 4) and count % 100 not in (12, 13, 14) else "innych źródeł")))
        if event["change_kind"] == "REVISED":
            reasons.append((-1, "korekta wcześniejszej informacji"))
        event["importance"] = sum(points for points, _ in reasons)
        event["importance_reasons"] = ["%+d %s" % (points, text) for points, text in reasons if points]
        event["draft_sentence"] = _sentence(event)
        event["geo"] = (event.get("payload") or {}).get("geo") or ("PL" if event["source_id"].startswith(("sejm-", "eli-", "gov-", "rm-")) else None)
    grouped: dict[str, list[dict[str, Any]]] = {}
    for event in events:
        grouped.setdefault(cases.find(event["canonical_id"]), []).append(event)
    case_list = []
    for key, members in grouped.items():
        members.sort(key=lambda e: (-e["importance"], e.get("occurred_at") or ""))
        lead = members[0]
        # Jeden rekord = jeden wkład. Wersje NOWY i POPRAWIONY tego samego dokumentu w oknie nie sumują się — inaczej korekta
        # („−1 korekta wcześniejszej informacji”) podnosiła ważność (akt: 3 + 2 = 5 zamiast 3, na szczyt rankingu Ekspresu),
        # a fakty i odsyłacze się powtarzały.
        unique: dict[str, dict[str, Any]] = {}
        for member in members:          # malejąco wg ważności: pierwsza wersja rekordu ma najwyższą
            unique.setdefault(member["canonical_id"], member)
        records = list(unique.values())
        score = sum(m["importance"] for m in records)
        statuses = {m["verification"]["status"] for m in members}
        status = ("BLOCKED_RIGHTS" if statuses == {"BLOCKED_RIGHTS"} else "NEEDS_CHECK" if "NEEDS_CHECK" in statuses or "BLOCKED_RIGHTS" in statuses
                  else "VERIFIED")
        # GI-I07: the anchor, the history and the links of a case reach the projection and the editorial package like its
        # items, so the same rights rule applies to them: a record of a source without public projection rights gives
        # neither text nor identifier (only a count), and a case anchored in such a record is not projected.
        anchor = store.record_at(key, effective_until)
        anchor_public = anchor is None or shown(adapters, anchor["source_id"])
        linked, linked_withheld = [], 0
        for (to_id,) in store.db.execute(
            "SELECT to_id FROM links WHERE from_id=? AND %s AND relation IN ('PUBLISHED_AS','INITIATED_BY_PRINT')" % valid,
            (key, *valid_params),
        ):
            target = store.record_at(to_id, effective_until)
            if target is not None and not shown(adapters, target["source_id"]):
                linked_withheld += 1
            else:
                linked.append(to_id)
        # Earlier information of this case = records linked to the case anchor in the store that are not part of today's window
        # (e.g. the print that started a law, an earlier stage). Only stored links are used — nothing is inferred.
        in_window = {m["canonical_id"] for m in members}
        earlier, related_withheld = [], 0
        # Ten sam rekord bywa połączony ze sprawą w obu kierunkach (proces → druk INITIATED_BY_PRINT i druk → proces
        # PART_OF_PROCESS): jeden wpis na rekord, relacja w stałej kolejności CASE_RELATIONS — niezależnie od kolejności wierszy.
        rows = store.db.execute("SELECT DISTINCT CASE WHEN from_id=? THEN to_id ELSE from_id END AS other, relation FROM links "
                                "WHERE (from_id=? OR to_id=?) AND %s AND relation IN (%s)"
                                % (valid, ",".join("?" * len(CASE_RELATIONS))),
                                (key, key, key, *valid_params, *CASE_RELATIONS)).fetchall()
        listed: set[str] = set()
        for other, relation in sorted(((row[0], row[1]) for row in rows), key=lambda r: (r[0], CASE_RELATIONS.index(r[1]))):
            if other in listed or other in in_window:
                continue
            listed.add(other)
            rec = store.record_at(other, effective_until)
            if rec and not shown(adapters, rec["source_id"]):
                related_withheld += 1
            elif rec:
                earlier.append({"id": other, "relation": relation, "title": rec.get("title"), "source_id": rec["source_id"],
                                "date": rec.get("published_at") or rec.get("occurred_at")})
        earlier.sort(key=lambda r: r.get("date") or "")
        case_list.append({
            "case_id": "gi-case:" + key, "anchor": key,
            "title": (anchor or {}).get("title") if anchor_public and (anchor or {}).get("title") else lead["title"],
            "topic": lead["topic"], "geo": sorted({m["geo"] for m in members if m.get("geo")}), "importance": score,
            "why": {"lead": lead["title"], "reasons": lead["importance_reasons"], "concerns": {"topic": lead["topic"], "kind": lead["event_kind"],
                    "geo": sorted({m["geo"] for m in members if m.get("geo")}), "sources": sorted({m["source"] for m in members})},
                    "items_in_window": len(records)},
            "related_earlier": earlier[:12], "related_withheld": related_withheld,
            "verification": status, "items": [m["canonical_id"] for m in records], "linked_records": linked,
            "linked_withheld": linked_withheld, "anchor_public": anchor_public,
            "draft": {"status": "DRAFT_FOR_EDITOR", "headline_suggestion": lead["title"],
                      "facts": list(dict.fromkeys(m["draft_sentence"] for m in records))[:6],
                      "sources": sorted({m["source"] for m in members}),
                      "links": list(dict.fromkeys(m["official_url"] for m in records if m.get("official_url")))[:6],
                      "format_hint": ("Ekspres + Koneser" if score >= EKSPRES_MIN else
                                      "Koneser" if score >= KONESER_MIN else "aplikacja/portal")}})
    stat_names = Counter(item["name"] for item in found["STAT_RELEASE"])
    for item in found["STAT_RELEASE"]:
        adapter = adapters.get(item["source_id"])
        item["verification"] = verify(item, adapter, state_at(item["source_id"]), as_of, effective_until, 0)
        item["source"] = adapter.cite(state_at(item["source_id"]).get("last_success_at")) if adapter else item["source_id"]
        item["draft_sentence"] = _stat_sentence(item, with_geo=stat_names[item["name"]] > 1)
    headline_stats = [s for s in found["STAT_RELEASE"] if s.get("headline")]
    families: dict[str, list[dict[str, Any]]] = {}
    for item in headline_stats:
        families.setdefault(item["series_id"].rsplit(":", 1)[0] if item["series_id"].startswith("eurostat-eu:") else item["series_id"], []).append(item)
    for family, members in families.items():
        status = "VERIFIED" if all(m["verification"]["status"].startswith("VERIFIED") for m in members) else \
            "BLOCKED_RIGHTS" if any(m["verification"]["status"] == "BLOCKED_RIGHTS" for m in members) else "NEEDS_CHECK"
        case_list.append({"case_id": "gi-case:stat:" + family, "anchor": family, "title": "Nowy odczyt: " + _display_name(members[0]),
                          "topic": "dane-gospodarcze", "geo": sorted({m["geo"] for m in members}), "importance": 2, "verification": status,
                          "items": [m["series_id"] for m in members], "linked_records": [], "anchor_public": True,
                          "draft": {"status": "DRAFT_FOR_EDITOR", "headline_suggestion": "Nowy odczyt: " + _display_name(members[0]),
                                    "facts": [m["draft_sentence"] for m in members][:6], "sources": sorted({m["source"] for m in members}),
                                    "links": list(dict.fromkeys(m.get("human_url") or m["official_url"] for m in members))[:3],
                                    "format_hint": "Ekspres + Koneser"}})
    case_list.sort(key=lambda c: (-c["importance"], c["case_id"]))
    verified = [c for c in case_list if c["verification"] == "VERIFIED"]
    held = [c for c in case_list if c["verification"] != "VERIFIED"]
    # GI-I14: sources whose current freshness differs from their freshness at the cutoff — a current warning for the
    # editor, kept apart from the edition's own judgement (empty for an open plan: its moment is now).
    after_cutoff = []
    if effective_until < now_text:
        for source_id, adapter in sorted(adapters.items()):
            then = freshness(state_at(source_id), adapter, as_of)
            current_state = store.source_state(source_id) or {}
            current = freshness(current_state, adapter, now)
            if current != then:
                after_cutoff.append({"source_id": source_id, "at_cutoff": then, "current": current,
                                     "current_status": current_state.get("last_status"),
                                     "current_last_success_at": current_state.get("last_success_at")})
    return {
        "contract": CONTRACT, "generated_at": now_text, "edition_date": edition.isoformat(),
        "window": {"since": since, "until": until, "cutoff_local": cutoff.strftime("%H:%M") + " Europe/Warsaw", "effective_until": effective_until,
                   "since_source": since_source},
        "plan_status": "OPEN_BEFORE_CUTOFF" if open_plan else "CUTOFF_REACHED",
        "approval": {"required": True, "by": "redakcja/właściciel", "publishes_nothing": True,
                     "note": "Plan i szkice wymagają zatwierdzenia redakcji. Niezatwierdzone wydanie pozostaje prywatne (HOLD)."},
        "edition_plan": {"ekspres_candidates": [c["case_id"] for c in verified if c["importance"] >= EKSPRES_MIN][:top],
                         "koneser_candidates": [c["case_id"] for c in verified if c["importance"] >= KONESER_MIN],
                         "app_only": [c["case_id"] for c in verified if c["importance"] < KONESER_MIN],
                         "held_for_check": [{"case_id": c["case_id"], "verification": c["verification"]} for c in held]},
        "cases": case_list,
        "events": events,
        "statistics": {"releases": found["STAT_RELEASE"], "releases_for_data_appendix": [s for s in found["STAT_RELEASE"] if not s.get("headline")],
                       "revisions_not_news": found["STAT_REVISION"], "older_periods_backfilled": len(found["STAT_BACKFILL"])},
        # wszystkie terminy ogłoszone albo zmienione w oknie: dalszych nie byłoby w żadnym wydaniu (termin wchodzi do pakietu
        # tylko w oknie zmiany rekordu); MD pokazuje najbliższe z notką o reszcie, pozycja w pakiecie ~300 B
        "dates_ahead": found["AHEAD"],
        "excluded": {"backfill_first_import": len(found["BACKFILL"]), "after_cutoff_next_edition": len(found["AFTER_CUTOFF"])},
        "source_state_after_cutoff": after_cutoff,
        "portal_projection": portal_projection(case_list, events, found["STAT_RELEASE"]),
    }


def _moment(item: Mapping[str, Any]) -> str:
    """Time of an item of the portal lists; a statistics release has no time of its own, so when GI detected it."""
    return event_time(item) or item.get("detected_at") or ""


def _leading(items: Iterable[Mapping[str, Any]], key: str, moment: Callable[[Mapping[str, Any]], str] = _moment) -> list[Mapping[str, Any]]:
    """Order of a portal list before its limit: the most important first, equally important ones from the newest, then by
    id. Cut in the order of ids the list lost whatever sorts last, also the newest and the most important items."""
    by_id = sorted(items, key=lambda item: item[key])
    return sorted(by_id, key=lambda item: (item.get("importance") or 0, moment(item)), reverse=True)


def _ids_by_country(items: list[dict[str, Any]], key: str) -> dict[str, list[str]]:
    groups: dict[str, list[dict[str, Any]]] = {}
    for item in items:
        if item.get("geo"):
            groups.setdefault(item["geo"], []).append(item)
    return {geo: list(dict.fromkeys(item[key] for item in _leading(members, key))) for geo, members in groups.items()}


def portal_projection(cases: list[dict[str, Any]], events: list[dict[str, Any]], releases: list[dict[str, Any]]) -> dict[str, Any]:
    """What the portal may show as current information — only VERIFIED items with public rights. The overview and the lists
    of a country are limited; `totals` gives the number of items before the limit, so a reader can say what was left out."""
    ok_events = [e for e in events if e["verification"]["status"].startswith("VERIFIED")]
    ok_releases = [s for s in releases if s["verification"]["status"].startswith("VERIFIED")]
    # GI-I05: a verified release must not push an event out of the per-country limit (portal_export picks the country's
    # events from this list), so events and releases each keep their own limit.
    event_ids, series_ids = _ids_by_country(ok_events, "canonical_id"), _ids_by_country(ok_releases, "series_id")
    codes = sorted(set(event_ids) | set(series_ids))
    by_topic: dict[str, list[str]] = {}
    public = [c for c in cases if c["verification"] == "VERIFIED" and c.get("anchor_public", True)]   # GI-I07
    for c in public:
        by_topic.setdefault(c["topic"], []).append(c["case_id"])
    times = {e["canonical_id"]: _moment(e) for e in ok_events} | {s["series_id"]: _moment(s) for s in ok_releases}
    overview = _leading(public, "case_id", lambda c: max((times.get(item, "") for item in c["items"]), default=""))
    # The date a reader sees is the event's own. A statistics release has none (its period is in the facts), and when GI detected it is not one.
    dated = {e["canonical_id"]: shown_time(e) or "" for e in ok_events}
    return {"overview": [{"case_id": c["case_id"], "title": c["title"], "topic": c["topic"], "geo": c["geo"], "facts": c["draft"]["facts"][:3],
                          "links": c["draft"]["links"][:3], "sources": c["draft"]["sources"],
                          "when": max((dated.get(item, "") for item in c["items"]), default="") or None} for c in overview[:OVERVIEW_LIMIT]],
            "countries": {k: event_ids.get(k, [])[:COUNTRY_LIMIT] + series_ids.get(k, [])[:COUNTRY_LIMIT] for k in codes},
            "topics": {k: v for k, v in sorted(by_topic.items())},
            "totals": {"overview": len(public),
                       "countries": {k: {"events": len(event_ids.get(k, ())), "releases": len(series_ids.get(k, ()))} for k in codes}},
            "companies": [], "companies_note": "Brak źródła komunikatów spółek z prawami do automatycznego pobierania (ESPI/EBI bez API; SEC EDGAR wymaga deklarowanego kontaktu)."}


def status_only_note(revisions: list[Mapping[str, Any]]) -> str:
    """' (w tym 13 to tylko zmiana oznaczenia u źródła, wartość bez zmian)' — empty when every revision changed a value."""
    same = sum(1 for r in revisions if r.get("value_changed") is False)
    return " (w tym %d to tylko zmiana oznaczenia u źródła, wartość bez zmian)" % same if same else ""


def render_markdown(feed: Mapping[str, Any]) -> str:
    lines = ["# GI → redakcja: plan wydania %s (prywatny, wymaga zatwierdzenia)" % feed["edition_date"], "",
             "Okno: %s → %s (UTC), cutoff %s. Stan planu: **%s**. Nic nie zostało opublikowane." % (
                 feed["window"]["since"], feed["window"]["until"], feed["window"]["cutoff_local"], feed["plan_status"]), "",
             "## Kandydaci do Ekspresu", ""]
    cases = {c["case_id"]: c for c in feed["cases"]}
    for case_id in feed["edition_plan"]["ekspres_candidates"]:
        c = cases[case_id]
        lines.append("### %s  \n*%s · ważność %d · %s*" % (c["title"], c["topic"], c["importance"], ", ".join(c["geo"]) or "—"))
        if c.get("why"):
            lines.append("- *Dlaczego:* " + "; ".join(c["why"]["reasons"]))
        if c.get("related_earlier"):
            lines.append("- *Wcześniej w tej sprawie:* " + "; ".join("%s (%s)" % (r.get("title") or r["id"], r.get("date") or "?") for r in c["related_earlier"][:4]))
        lines += ["- " + fact for fact in c["draft"]["facts"]]
        lines += ["- Źródła: " + "; ".join(src.removeprefix("Źródło: ") for src in c["draft"]["sources"])] + ["- [odsyłacz](%s)" % url for url in c["draft"]["links"][:3]] + [""]
    lines += ["## Wstrzymane do sprawdzenia", ""] + ["- %s — %s" % (h["case_id"], h["verification"]) for h in feed["edition_plan"]["held_for_check"]] + [""]
    stats = feed["statistics"]
    appendix = stats["releases_for_data_appendix"]
    lines += ["## Dane (aneks — nie są wiadomościami dnia)", ""] + ["- " + s["draft_sentence"] for s in appendix[:40]]
    if len(appendix) > 40:     # pominięcie zawsze z liczbą (forma niezależna od liczebnika)
        lines.append("- … pominięto tu: %d z %d (pełna lista w pliku JSON: statistics.releases_for_data_appendix)" % (len(appendix) - 40, len(appendix)))
    lines += ["", "Korekty danych historycznych (nie są wiadomościami): %d%s. Pierwsze importy pominięte: %d. Po cutoffie (następne wydanie): %d." % (
        len(stats["revisions_not_news"]), status_only_note(stats["revisions_not_news"]),
        feed["excluded"]["backfill_first_import"], feed["excluded"]["after_cutoff_next_edition"])]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    from .registry import build_adapters, store_path
    parser = argparse.ArgumentParser(prog="gi_sources.newsroom")
    parser.add_argument("--data-dir")
    parser.add_argument("--date", help="edition date YYYY-MM-DD (default: today in Warsaw)")
    parser.add_argument("--out", required=True, help="directory for newsroom_<date>.json and .md")
    parser.add_argument("--cutoff", default=CUTOFF.strftime("%H:%M"), help="editorial cutoff HH:MM Europe/Warsaw (default 20:45)")
    parser.add_argument("--since", help="ISO time WITH zone of an explicit other window start; default the planned window (D-1 20:45, D 20:45]")
    args = parser.parse_args(argv)
    since_at = datetime.fromisoformat(args.since.replace("Z", "+00:00")) if args.since else None
    now = datetime.now(timezone.utc)
    edition = date.fromisoformat(args.date) if args.date else now.astimezone(WARSAW).date()
    store = SourceStore(store_path(args.data_dir))
    try:
        feed = build_feed(store, build_adapters(), edition=edition, now=now, cutoff=time.fromisoformat(args.cutoff), since_at=since_at)
    finally:
        store.close()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / ("newsroom_%s.json" % edition.isoformat())).write_text(json.dumps(feed, ensure_ascii=False, indent=1), encoding="utf-8")
    (out / ("newsroom_%s.md" % edition.isoformat())).write_text(render_markdown(feed), encoding="utf-8")
    print(json.dumps({"plan_status": feed["plan_status"], "cases": len(feed["cases"]), "ekspres": len(feed["edition_plan"]["ekspres_candidates"]),
                      "held": len(feed["edition_plan"]["held_for_check"]), "stat_releases": len(feed["statistics"]["releases"]),
                      "excluded": feed["excluded"]}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
