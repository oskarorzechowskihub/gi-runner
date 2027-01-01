"""Private source package for the newsroom (contract gi-editorial-brief/1).

Collects what the official sources published or changed since the previous edition's
cutoff: sittings and votings, steps in legislative processes, new acts, government
plans, new indicator values, corrections, dates ahead and everything that still needs
checking. Every item carries its official link, the fetch time and the SHA-256 of the
source response it came from.

The package supports the editorial process; it does not replace independent
fact-checking and nothing here is published by the application. It is written only
to a directory the caller names and holds data from public sources exclusively.
"""
from __future__ import annotations

import json
import re
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Mapping

from . import APP_VERSION, comparison
from .adapter import WARSAW, SourceAdapter
from .newsroom import after_first_import, committee_title, days_before
from .runner import coverage, freshness
from .store import SourceStore, parse_utc, utc_text

CONTRACT = "gi-editorial-brief/1"
HEADLINE_SERIES = frozenset({"nbp:A:EUR", "nbp:A:USD", "nbp:A:CHF", "nbp:A:GBP", "nbp:gold"})
_STAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
CHANGES_LIMIT = 3000            # change rows read per window, newest first; a cut is stated in the package, never silent
METADATA_ONLY = "OBSERVATION_METADATA"   # GI-I27: a date/document of an unchanged number, not a reading
STEPS_LIMIT = 300               # legislative steps; whole lists are paged with brief_list (GI-050)
VALIDATION_LIMIT = 50           # records with incomplete validation listed in "Do dalszej weryfikacji" (GI-053)
REUSE = {"ALLOW": "można wykorzystać z podaniem źródła",
         "LINK_ONLY": "tylko tytuł, data i odsyłacz",
         "DENY_PENDING_REVIEW": "przed publikacją potrzebna decyzja o prawach do danych"}


def _item(record: Mapping[str, Any], adapters: Mapping[str, SourceAdapter], **extra: Any) -> dict[str, Any]:
    adapter = adapters.get(record["source_id"])
    return {"canonical_id": record["canonical_id"], "title": committee_title(record, adapters), "status": record["status"],
            "occurred_at": record["occurred_at"], "published_at": record["published_at"],
            "official_url": record["document_url"], "api_url": record["api_url"],
            "evidence": {"response_sha256": record["response_sha256"], "fetched_at": record["last_fetched_at"],
                         "revision": record["revision"], "parser_version": record["parser_version"]},
            "source": adapter.rights.attribution if adapter else record["source_id"],
            "reuse": REUSE.get(adapter.rights.public_projection, "nieokreślone") if adapter else "nieokreślone",
            "validation_status": record["validation_status"], **extra}


# Every capped list of the package (GI-050): one definition serves the package (first `cap` rows, true COUNT) and the
# complete pager brief_list(), in the same order with a unique last key, so the pages recover every row exactly once.
# name: (label, record_type or None = any type, where, params(window), order, cap)
def _lists(w: Mapping[str, str]) -> dict[str, tuple[str, str | None, str, tuple, str, int]]:
    late_read = ("(first_fetched_at>? AND first_fetched_at<=? AND published_at>=? AND published_at<? AND first_fetched_at>(SELECT MIN(finished_at) "
                 "FROM runs WHERE runs.source_id=records.source_id AND runs.status IN ('OK','OK_NO_CHANGE')))")
    ahead = "effective_from>? AND effective_from<=?"
    return {
        "sejm_sittings": ("posiedzenia Sejmu w oknie", "sejm_sitting", "effective_to>=? AND effective_from<=? AND status!='PLANNED'",
                          (w["since_day"], w["today"]), "effective_from, canonical_id", 200),
        # GI-I24: a date-only act belongs to one edition. Dated after the previous edition's day: here, once it was read
        # by the cutoff. Dated on that day (the boundary): here only if read after the previous cutoff, else the
        # previous edition carried it. Dated earlier and read only now: late_read.
        "acts_published": ("akty ogłoszone", "legal_act",
                           "((published_at>? AND published_at<=? AND first_fetched_at<=?) OR "
                           "(published_at=? AND first_fetched_at>? AND first_fetched_at<=?) OR " + late_read + ")",
                           (w["since_day"], w["today"], w["until"], w["since_day"], w["since"], w["until"],
                            w["since"], w["until"], w["recent_day"], w["since_day"]),
                           "published_at, json_extract(payload_json,'$.position'), canonical_id", 200),
        "acts_ahead": ("akty wchodzące w życie (terminy)", "legal_act", ahead, (w["today"], w["horizon"]), "effective_from, canonical_id", 200),
        "sittings_ahead": ("posiedzenia Sejmu (terminy)", "sejm_sitting", ahead, (w["today"], w["horizon"]), "effective_from, canonical_id", 200),
        "committee_sittings_ahead": ("posiedzenia komisji (terminy)", "sejm_committee_sitting", ahead, (w["today"], w["horizon"]),
                                     "occurred_at, canonical_id", 200),
        # GI-053: the whole window, every record type, a stable order; VALID records never mix in
        "needs_validation": ("rekordy z niepełną walidacją", None, "validation_status!='VALID' AND last_changed_at>? AND last_changed_at<=?",
                             (w["since"], w["until"]), "last_changed_at, canonical_id", VALIDATION_LIMIT),
    }


# processes with a stage dated from the first to the second day, and those changed after the third parameter (the cutoff)
_STEPS = ("SELECT r.canonical_id, r.source_id FROM records r WHERE r.record_type='sejm_process' AND (EXISTS (SELECT 1 FROM "
          "json_each(r.payload_json,'$.stages') s WHERE json_extract(s.value,'$.date')>=? AND json_extract(s.value,'$.date')<=?) "
          "OR r.last_changed_at>?) ORDER BY r.canonical_id")


def _stage(stage: Mapping[str, Any]) -> tuple[Any, Any]:
    return stage.get("name"), stage.get("date")


def _main_stages(record: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    return [stage for stage in (record["payload"].get("stages") or [] if record else []) if stage.get("depth") == 0]


def _steps(store: SourceStore, w: Mapping[str, str]) -> list[dict[str, Any]]:
    """Main stages of legislative processes that belong to the window, as read by its end.

    V51-RUN-03 (GIA-03): a stage carries a date without an hour, so it follows the rule of the acts (GI-I24) and is in
    exactly one edition. Dated after the previous edition's day: here. Dated on that day (the boundary): here only if GI
    read it after the previous cutoff, else the previous edition carried it. Dated earlier, up to 7 days, and read only now
    (the Sejm adds stages days later: "Prezydent podpisał ustawę"): here as well, unless the first import of the register
    brought it. When a stage was read follows from the record's revisions: what the record held at a given moment."""
    first_import: dict[str, str | None] = {}
    rows = []
    for canonical_id, source_id in store.db.execute(_STEPS, (w["recent_day"], w["today"], w["until"])).fetchall():
        record = store.record_at(canonical_id, w["until"])
        days = {stage["date"] for stage in _main_stages(record) if stage.get("date")}
        if not any(w["recent_day"] <= day <= w["today"] for day in days):
            continue
        if source_id not in first_import:
            first_import[source_id] = store.db.execute("SELECT MIN(finished_at) FROM runs WHERE source_id=? AND status IN "
                                                       "('OK','OK_NO_CHANGE')", (source_id,)).fetchone()[0]
        imported = first_import[source_id]
        before = Counter(map(_stage, _main_stages(store.record_at(canonical_id, w["since"]))))
        known = before if imported and imported <= w["since"] else \
            Counter(map(_stage, _main_stages(store.record_at(canonical_id, imported)))) if imported else None
        read: Counter = Counter()
        for position, stage in enumerate(_main_stages(record)):
            key, day = _stage(stage), stage.get("date") or ""
            read[key] += 1                                    # the same stage twice on one day: each counted on its own
            if (w["since_day"] < day <= w["today"] or day == w["since_day"] and read[key] > before[key]
                    or w["recent_day"] <= day < w["since_day"] and known is not None and read[key] > known[key]):
                rows.append({"canonical_id": canonical_id, "stage": stage["name"], "day": day, "decision": stage.get("decision"),
                             "position": position, "record": record})
    return sorted(rows, key=lambda row: (row["day"], row["canonical_id"], row["position"]))


def _window(since: str, now: datetime, days_ahead: int) -> dict[str, str]:
    if not _STAMP.match(since):
        raise ValueError("since must look like 2026-11-24T16:15:00Z")
    until = utc_text(now)
    if since >= until:
        raise ValueError("since must be earlier than now")
    # An entry dated before the window but read only in it (Dz.U. acts of a Friday appear in the ELI API on Monday) is new
    # here: no earlier package carried it. 7 days, as in newsroom; never the first import of a source's register.
    recent = days_before(since, 7)
    today = now.astimezone(WARSAW).date()
    return {"since": since, "until": until, "since_day": parse_utc(since).astimezone(WARSAW).date().isoformat(),
            "recent": recent, "recent_day": parse_utc(recent).astimezone(WARSAW).date().isoformat(),
            "today": today.isoformat(), "horizon": (today + timedelta(days=days_ahead)).isoformat()}


def _list_rows(store: SourceStore, w: Mapping[str, str], name: str, *, limit: int, offset: int = 0) -> tuple[list[dict[str, Any]], int]:
    """(rows, true total) of one capped list. Steps are rows of process stages, the rest are records."""
    if name == "process_steps":
        rows = _steps(store, w)
        return rows[offset:offset + limit], len(rows)
    _label, record_type, where, params, order, _cap = _lists(w)[name]
    if record_type is None:
        total = store.db.execute("SELECT COUNT(*) FROM records WHERE " + where, params).fetchone()[0]
        rows = [store.record(row[0]) for row in store.db.execute(
            "SELECT canonical_id FROM records WHERE " + where + " ORDER BY " + order + " LIMIT ? OFFSET ?", (*params, limit, offset))]
        return [row for row in rows if row], total
    total = store.count_records(record_type, where=where, params=params)
    return store.records(record_type, where=where, params=params, order=order, limit=limit, offset=offset), total


LIST_NAMES = ("process_steps", "sejm_sittings", "acts_published", "acts_ahead", "sittings_ahead", "committee_sittings_ahead",
              "needs_validation")


def brief_list(store: SourceStore, adapters: Mapping[str, SourceAdapter], *, name: str, since: str, until: str,
               offset: int = 0, limit: int = 100, days_ahead: int = 14) -> dict[str, Any]:
    """One page of a whole package list (GI-050/053): the package shows the first rows and says how many there are;
    this returns all of them for the same window, in the same order, without duplicates."""
    if name not in LIST_NAMES:
        raise ValueError("unknown list")
    if not _STAMP.match(until):
        raise ValueError("until must look like 2026-11-24T16:15:00Z")
    w = _window(since, parse_utc(until), days_ahead)
    with _snapshot(store):
        rows, total = _list_rows(store, w, name, limit=limit, offset=offset)
        if name == "process_steps":
            items = [_step(row["record"], adapters, row) for row in rows]
        else:
            items = [_item(record, adapters, **({"still_listed": store.still_listed(record)} if name.endswith("_ahead")
                                                 and record["record_type"] != "legal_act" else {})) for record in rows]
    return {"list": name, "window": {"since": w["since"], "until": w["until"]}, "total": total, "offset": offset,
            "items": items, "next_offset": offset + len(rows) if offset + len(rows) < total else None}


def _step(record: Mapping[str, Any], adapters: Mapping[str, SourceAdapter], row: Mapping[str, Any]) -> dict[str, Any]:
    return _item(record, adapters, stage=row["stage"], stage_date=row["day"], decision=row["decision"], eli=record["payload"].get("eli"))


class _snapshot:
    """GI-051: the whole package is read in one read transaction (in WAL one consistent snapshot): a run that writes
    meanwhile is either entirely in this package or not in it, never half (counts from one moment, lists from another)."""

    def __init__(self, store: SourceStore) -> None:
        self.db = store.db
        self.own = False

    def __enter__(self) -> None:
        if not self.db.in_transaction:
            self.db.execute("BEGIN")
            self.db.execute("SELECT COUNT(*) FROM meta").fetchone()       # the first read fixes the snapshot
            self.own = True

    def __exit__(self, *exc: object) -> None:
        if self.own:
            self.db.execute("ROLLBACK")                                   # read only: nothing to keep


def build_brief(store: SourceStore, adapters: Mapping[str, SourceAdapter], *, since: str, now: datetime,
                days_ahead: int = 14) -> dict[str, Any]:
    w = _window(since, now, days_ahead)
    with _snapshot(store):
        return _build(store, adapters, w, now)


def _build(store: SourceStore, adapters: Mapping[str, SourceAdapter], w: Mapping[str, str], now: datetime) -> dict[str, Any]:
    since, until, recent = w["since"], w["until"], w["recent"]
    today = date.fromisoformat(w["today"])

    sources = []
    unavailable = []
    for source_id, adapter in adapters.items():
        state = store.source_state(source_id) or {}
        fresh = freshness(state, adapter, now)
        sources.append({"source_id": source_id, "title": adapter.title, "freshness": fresh, "coverage": coverage(state),
                        "last_full_success_at": state.get("last_full_success_at"),
                        "last_success_at": state.get("last_success_at"), "last_status": state.get("last_status"),
                        "attribution": adapter.rights.attribution, "reuse": REUSE.get(adapter.rights.public_projection)})
        if fresh != "FRESH":
            unavailable.append(source_id)

    # Lists read with a cap say so (lists_cut, "Do dalszej weryfikacji"); counts are true counts. Two days of votings
    # (3-4 XII 2026) held 229: the cap of 200 reported "200" and dropped 4 of the 22 votings on whole bills.
    # GI-050: every capped list, with the name under which brief_list() / GET /editorial/brief/list returns all of it.
    cut: list[dict[str, Any]] = []
    totals: dict[str, int] = {}

    def listed(name: str) -> list[dict[str, Any]]:
        cap = STEPS_LIMIT if name == "process_steps" else _lists(w)[name][5]
        rows, total = _list_rows(store, w, name, limit=cap)
        totals[name] = total
        if total > len(rows):
            label = "etapy procesów legislacyjnych" if name == "process_steps" else _lists(w)[name][0]
            cut.append({"list": label, "shown": len(rows), "total": total, "name": name})
        return rows

    in_votings = "record_type='sejm_voting' AND occurred_at>? AND occurred_at<=?"      # GI-I24: the editions' (since, until]
    votings_total = store.db.execute("SELECT COUNT(*) FROM records WHERE " + in_votings, (since, until)).fetchone()[0]
    whole = [store.record(row[0]) for row in store.db.execute(
        "SELECT canonical_id, json_extract(payload_json,'$.topic') FROM records WHERE " + in_votings
        + " ORDER BY occurred_at, canonical_id", (since, until)) if "całoś" in (row[1] or "").lower()]
    sittings = listed("sejm_sittings")
    steps = [_step(row["record"], adapters, row) for row in listed("process_steps")]
    acts_new = listed("acts_published")
    acts_ahead = listed("acts_ahead")

    # Records and series are read with separate caps: one bulk revision of a statistical database (World Bank WDI: up
    # to 1628 observation revisions in one run, 16-17 XII, minutes before the cutoff) must not push the day's record
    # changes - government entries, corrections of acts and announcements - out of the package.
    read, in_window, truncated, oldest_read = [], 0, False, None
    # GI-051: what was detected in the window, with an upper bound too. The window is the editions' own (since, until]
    # (newsroom.edition_window): a change stamped exactly at a cutoff belongs to the edition that closes then, in the
    # package and in the edition plan alike; the next package starts after it.
    # GI-I27: a version that only filled in or corrected an observation's date/document is not a reading and not a correction;
    # left out in SQL, so a bulk of them (an adapter starting to give dates) cannot use up the series' cap either.
    kinds = [row[0] for row in store.db.execute("SELECT DISTINCT entity_kind FROM changes WHERE detected_at>? AND detected_at<=? "
                                                "AND kind<>? ORDER BY 1", (since, until, METADATA_ONLY))]
    for entity_kind in kinds:
        part = store.changes(after=since, through=until, limit=CHANGES_LIMIT, entity_kind=entity_kind, exclude_kinds=(METADATA_ONLY,))
        # rows of the window up to the newest one read: more than read = the oldest were cut
        total = store.db.execute("SELECT COUNT(*) FROM changes WHERE detected_at>? AND detected_at<=? AND entity_kind=? AND kind<>? "
                                 "AND change_id<=?", (since, until, entity_kind, METADATA_ONLY, part[0]["change_id"])).fetchone()[0] \
            if part else 0
        if total > len(part):
            truncated = True
            oldest_read = max(oldest_read or "", part[-1]["detected_at"])
        read += part
        in_window += total
    read.sort(key=lambda change: change["change_id"], reverse=True)
    # a document GI only read differently is not a correction at the source
    changes = [change for change in read if not change["reader_changed"]]
    by_kind: dict[str, list[dict[str, Any]]] = {}
    for change in changes:
        by_kind.setdefault(change["kind"], []).append(change)

    government = []
    imported: dict[str, str | None] = {}
    for change in changes:
        if change["record_type"] == "government_project" and change["entity_kind"] == "record":
            record = store.record_at(change["entity_id"], until)          # GI-I25: as it stood at the cutoff
            # "New to this store" is not "new at the source": a first import brings in the whole register.
            # A new entry counts when the register itself dates it inside the window, or up to 7 days earlier when a
            # later run of the source read it only now (no earlier package could carry it).
            dated = (record["published_at"] or "") if record else ""
            if record and (change["kind"] == "REVISED" or dated >= since
                           or (dated >= recent and after_first_import(store, imported, change))):
                government.append(_item(record, adapters, change=change["kind"],
                                        changed_fields=[entry["field"] for entry in change["detail"].get("changed", [])],
                                        planned_adoption=record["payload"].get("planned_adoption"),
                                        responsible=record["payload"].get("responsible"),
                                        statement_nature="INSTITUTION_DECLARATION"))

    indicators = []
    seen_series: set[str] = set()
    unannounced = store.unannounced(until)
    other_series = 0
    # A correction = the value changed. A revision that only changed the source's status flag (Eurostat 'p' → final,
    # same value) is listed among the source changes, but it does not mark a series as corrected.
    corrected_ids = {item["entity_id"] for item in changes if item["kind"] == "OBSERVATION_REVISED"
                     and comparison.value_changed(item["detail"].get("before"), item["detail"].get("after"))}
    for change in changes:
        if change["entity_kind"] != "series" or change["entity_id"] in seen_series:
            continue
        seen_series.add(change["entity_id"])
        series = store.series(change["entity_id"])
        # GI-I25: no value read after the cutoff, nor one its run announced only after it (that is the next edition's news)
        latest = store.latest_observations(change["entity_id"], 2, until=until, unannounced=unannounced)
        if not series or not latest:
            continue
        # The package lists the headline series and every corrected one; the rest are counted.
        headline = series["series_id"] in HEADLINE_SERIES or "dashboard" in series["metadata"]
        if not headline and series["series_id"] not in corrected_ids:
            other_series += 1
            continue
        adapter = adapters.get(series["source_id"])
        indicators.append({
            "series_id": series["series_id"], "name": series["name"], "unit": series["unit"], "measure": series["measure"],
            "frequency": series["frequency"], "seasonal_adjustment": series["seasonal_adjustment"],
            "price_basis": series["price_basis"], "latest_period": latest[0]["period"], "latest_value": latest[0]["value_text"],
            "previous_period": latest[1]["period"] if len(latest) > 1 else None,
            "previous_value": latest[1]["value_text"] if len(latest) > 1 else None,
            "official_url": series["source_url"], "source_document": latest[0]["source_ref"],
            "evidence": {"response_sha256": latest[0]["response_sha256"], "fetched_at": latest[0]["recorded_at"]},
            "source": adapter.rights.attribution if adapter else series["source_id"],
            "reuse": REUSE.get(adapter.rights.public_projection) if adapter else "nieokreślone",
            "corrected_in_window": series["series_id"] in corrected_ids})

    corrections = []
    for change in by_kind.get("REVISED", []):
        if change["record_type"] in ("sejm_voting_votes", "sejm_mp", "sejm_club", "sejm_committee"):
            continue
        if comparison.time_rounding_only(change["detail"].get("changed")):     # e.g. GOV.UK dropping the seconds
            continue
        record = store.record_at(change["entity_id"], until)
        if record:
            corrections.append(_item(record, adapters, changed=change["detail"].get("changed", [])[:8],
                                     detected_at=change["detected_at"]))
    for change in by_kind.get("OBSERVATION_REVISED", []):
        series = store.series(change["entity_id"])
        detail = change["detail"]
        flag_before, flag_after = store.revision_flags(change["entity_id"], detail.get("period"), detail.get("revision"))
        changed = [{"field": detail.get("period"), "before": detail.get("before"), "after": detail.get("after")}]
        if flag_before != flag_after:
            changed.append({"field": "%s — oznaczenie źródła" % detail.get("period"), "before": comparison.flag_label(flag_before),
                            "after": comparison.flag_label(flag_after)})
        corrections.append({"canonical_id": change["entity_id"], "title": series["name"] if series else change["entity_id"],
                            "official_url": series["source_url"] if series else None, "detected_at": change["detected_at"],
                            "value_unchanged": not comparison.value_changed(detail.get("before"), detail.get("after")),
                            "status_before": flag_before, "status_after": flag_after, "changed": changed})

    ahead = []
    # Only what the source still lists: a planned sitting that got its number, or a renumbered or cancelled committee
    # sitting, stays in the store but is not a date ahead (it was shown twice: "Planowane posiedzenie" and "72.").
    # GI-054: an entry is one record (canonical_id): two different sittings or acts with the same date, kind and title
    # stay two entries, each with its own link; only a copy of the same record is dropped. Statistics announcements are
    # one per publication: the same source, day and indicator (or the same series name when there is no indicator key).
    for record in listed("sittings_ahead"):
        if not store.still_listed(record):
            continue
        ahead.append({"date": record["effective_from"], "date_to": record["effective_to"], "kind": "Posiedzenie Sejmu",
                      "title": record["title"], "certainty": "termin planowany" if record["status"] == "PLANNED" else "w harmonogramie",
                      "official_url": record["document_url"], "canonical_id": record["canonical_id"],
                      "_key": ("record", record["canonical_id"])})
    for record in listed("committee_sittings_ahead"):
        if not store.still_listed(record):
            continue
        ahead.append({"date": record["effective_from"], "kind": "Posiedzenie komisji " + str(record["payload"].get("committee_code")),
                      "title": committee_title(record, adapters), "certainty": "w harmonogramie", "official_url": record["document_url"],
                      "canonical_id": record["canonical_id"], "_key": ("record", record["canonical_id"])})
    for record in acts_ahead:
        ahead.append({"date": record["effective_from"], "kind": "Wejście aktu w życie", "title": record["title"],
                      "certainty": "data ze źródła ELI", "official_url": record["document_url"],
                      "canonical_id": record["canonical_id"], "_key": ("record", record["canonical_id"])})
    for series in store.series_list():
        upcoming = series["metadata"].get("next_update")
        if upcoming and today.isoformat() <= upcoming <= w["horizon"]:
            indicator = series["metadata"].get("indicator_key")
            ahead.append({"date": upcoming, "kind": "Publikacja danych GUS", "title": series["name"],
                          "certainty": "termin zapowiedziany przez GUS", "official_url": series["source_url"],
                          "canonical_id": series["series_id"],
                          "_key": ("publication", upcoming, series["source_id"],
                                   "indicator:" + indicator if indicator else "name:" + str(series["name"]))})
    unique: dict[tuple, dict[str, Any]] = {}
    for entry in ahead:
        unique.setdefault(entry.pop("_key"), entry)
    ahead = sorted(unique.values(), key=lambda entry: (entry["date"], entry["kind"], str(entry["title"]), entry["canonical_id"]))

    to_verify: list[dict[str, Any]] = []
    if truncated:
        to_verify.append({"what": "Pakiet niepełny: odczytano %d najnowszych z %d zmian w oknie" % (len(read), in_window),
                          "why": "Zmiany wykryte przed %s (UTC), w tym ewentualne korekty u źródła, nie są ujęte w listach "
                                 "tego pakietu. Sprawdź je w strumieniu zmian aplikacji GI." % oldest_read,
                          "official_url": None})
    for entry in cut:
        to_verify.append({"what": "Lista skrócona: %s — pokazano %d z %d" % (entry["list"], entry["shown"], entry["total"]),
                          "why": "Pokazano pierwsze pozycje; pozostałe %d nie są ujęte w tym pakiecie. Pełna lista: aplikacja GI, "
                                 "/editorial/brief/list?list=%s&since=%s&until=%s (strony z offset)."
                                 % (entry["total"] - entry["shown"], entry["name"], since, until),
                          "official_url": None})
    # GI-051: a run still writing when the package was read may stamp changes before `until` after this read; such rows
    # reach no edition silently. Name it instead.
    for source_id, started in store.db.execute("SELECT source_id, MIN(started_at) FROM runs WHERE status='RUNNING' AND started_at>? "
                                               "AND started_at<=? GROUP BY source_id ORDER BY source_id", (since, until)):
        to_verify.append({"what": "Przebieg źródła %s trwał w chwili zamknięcia pakietu" % source_id,
                          "why": "Przebieg rozpoczęty %s (UTC) nie był zakończony; jego zmiany mogą nie być ujęte w żadnym wydaniu. "
                                 "Sprawdź je w strumieniu zmian aplikacji GI." % started,
                          "official_url": adapters[source_id].homepage if source_id in adapters else None})
    for source_id in unavailable:
        to_verify.append({"what": "Źródło nie jest aktualne: " + adapters[source_id].title,
                          "why": "Brak pozycji z tego źródła nie oznacza, że nic się nie wydarzyło. Sprawdź u instytucji.",
                          "official_url": adapters[source_id].homepage})
    # Całe okno, nie ostatnie przebiegi: doba to ok. 340 przebiegów źródeł, a dawny limit 60 widział tylko ostatnie ~4 h.
    incomplete = store.db.execute(
        "SELECT source_id, COUNT(*), SUM(status='PARTIAL'), SUM(rejected) FROM runs "
        "WHERE started_at>? AND started_at<=? AND (status='PARTIAL' OR rejected>0) GROUP BY source_id ORDER BY source_id", (since, until))
    for source_id, runs, partial_runs, rejected in incomplete:
        to_verify.append({"what": "Niepełny przebieg źródła " + source_id,
                          "why": "niepełnych przebiegów w oknie: %d (PARTIAL: %d), odrzuconych rekordów: %d — dane mogą być niekompletne"
                                 % (runs, partial_runs or 0, rejected or 0),
                          "official_url": adapters[source_id].homepage if source_id in adapters else None})
    # GI-053: the first VALIDATION_LIMIT in a stable order, the true total, and where the rest is (lists_cut above)
    for record in listed("needs_validation"):
        to_verify.append({"what": "Rekord z niepełną walidacją: " + str(record["title"]), "why": record["validation_status"],
                          "official_url": record["document_url"], "canonical_id": record["canonical_id"]})
    for step in steps:
        if step["decision"] and "uchwal" in step["decision"].lower() and not step["eli"]:
            to_verify.append({"what": "Uchwalono, ale brak identyfikatora ogłoszenia: " + str(step["title"]),
                              "why": "Sejm nie podał jeszcze ELI; ustawa może czekać na Senat, Prezydenta albo ogłoszenie.",
                              "official_url": step["official_url"]})
    if government:
        to_verify.append({"what": "Pozycje z wykazu Rady Ministrów to zapowiedzi",
                          "why": "Wpis w wykazie nie oznacza uchwalenia ani wejścia przepisów w życie.",
                          "official_url": "https://www.gov.pl/web/premier/wplip-rm"})

    # one line per issue; records with incomplete validation are one line each even under the same title
    to_verify = list({(entry["what"], entry.get("canonical_id")): entry for entry in to_verify}.values())

    return {
        "contract": CONTRACT, "app_version": APP_VERSION, "generated_at": until, "window": {"since": since, "until": until},
        "nature": "PRIVATE_EDITORIAL_SUPPORT", "publishes_nothing": True,
        "notice": ("Pakiet wspiera redakcję i nie zastępuje niezależnej weryfikacji faktów. Zawiera wyłącznie dane z publicznych, "
                   "oficjalnych źródeł. Zdarzenia po zamknięciu wydania trafiają do następnego wydania albo osobnej aktualizacji."),
        "sources": sources,
        "sejm": {"sittings": [_item(record, adapters, dates=record["payload"]["dates"]) for record in sittings],
                 "votings_total": votings_total,
                 "votings_on_whole_bills": [_item(v, adapters, yes=v["payload"]["yes"], no=v["payload"]["no"],
                                                  abstain=v["payload"]["abstain"],
                                                  motion_majority_reached=v["payload"].get("motion_majority_reached")) for v in whole]},
        "legislation": {"process_steps": steps,
                        "acts_published": [_item(a, adapters, display_address=a["payload"].get("display_address"),
                                                 entry_into_force=a["effective_from"], act_type=a["payload"].get("type")) for a in acts_new]},
        "government": government, "indicators": indicators, "corrections_since_previous_edition": corrections,
        "dates_ahead": ahead, "needs_verification": to_verify,
        "truncated": truncated, "oldest_change_read": oldest_read, "lists_cut": cut,
        "counts": {"changes_in_window": len(changes), "changes_in_window_total": in_window, "new_records": len(by_kind.get("NEW", [])),
                   "revised_records": len(by_kind.get("REVISED", [])), "other_series_updated": other_series,
                   "lists_total": totals},
    }


def render_markdown(brief: Mapping[str, Any]) -> str:
    def day(value: str | None) -> str:
        return value[:10] if value else "brak daty"

    def link(entry: Mapping[str, Any]) -> str:
        url = entry.get("official_url")
        return " — [źródło](%s)" % url if isinstance(url, str) and url.startswith("https://") else ""

    def proof(entry: Mapping[str, Any]) -> str:
        evidence = entry.get("evidence") or {}
        sha = evidence.get("response_sha256")
        return " `sha256:%s… pobrano %s`" % (sha[:12], evidence.get("fetched_at")) if sha else ""

    lines = ["# Pakiet źródłowy dla redakcji (prywatny)", "",
             "Okno: **%s → %s** (UTC). %s" % (brief["window"]["since"], brief["window"]["until"], brief["notice"]), "",
             *(["**Pakiet niepełny:** zmiany wykryte przed %s nie są ujęte — zob. „Do dalszej weryfikacji”." % brief["oldest_change_read"], ""]
               if brief.get("truncated") else []),
             *(["**Listy skrócone:** %s — zob. „Do dalszej weryfikacji”." % "; ".join(
                 "%s (%d z %d)" % (entry["list"], entry["shown"], entry["total"]) for entry in brief["lists_cut"]), ""]
               if brief.get("lists_cut") else []),
             "## Stan źródeł", ""]
    for source in brief["sources"]:
        lines.append("- %s — **%s**, ostatnie udane pobranie: %s; %s" % (
            source["title"], source["freshness"], source["last_success_at"] or "nigdy", source["reuse"] or ""))
    sejm = brief["sejm"]
    lines += ["", "## Sejm", ""]
    for sitting in sejm["sittings"]:
        lines.append("- Posiedzenie: %s (%s)%s%s" % (sitting["title"], ", ".join(sitting["dates"]), link(sitting), proof(sitting)))
    lines.append("- Głosowań w oknie: **%d**, w tym nad całością projektów: **%d**" % (sejm["votings_total"], len(sejm["votings_on_whole_bills"])))
    for voting in sejm["votings_on_whole_bills"]:
        lines.append("  - %s — za %s, przeciw %s, wstrzymało się %s%s%s" % (
            voting["title"], voting["yes"], voting["no"], voting["abstain"], link(voting), proof(voting)))
    lines += ["", "## Zmiany ustawodawcze", ""]
    for step in brief["legislation"]["process_steps"]:
        lines.append("- %s — **%s**%s: %s%s%s" % (day(step["stage_date"]), step["stage"], " (%s)" % step["decision"] if step["decision"] else "",
                                                  step["title"], link(step), proof(step)))
    if not brief["legislation"]["process_steps"]:
        lines.append("- Brak etapów procesów z datą w oknie w pobranych danych.")
    lines += ["", "### Akty ogłoszone w oknie", ""]
    for act in brief["legislation"]["acts_published"]:
        lines.append("- %s — %s; wejście w życie: %s%s%s" % (act["display_address"], act["title"], act["entry_into_force"] or "brak w źródle",
                                                           link(act), proof(act)))
    if not brief["legislation"]["acts_published"]:
        lines.append("- Brak nowych aktów w pobranych danych.")
    lines += ["", "## Rząd — zapowiedzi i plany (nie obowiązujące prawo)", ""]
    for project in brief["government"]:
        lines.append("- %s — %s (%s; organ: %s; plan: %s)%s%s" % (
            project["canonical_id"].rsplit(":", 1)[1], project["title"], "nowy wpis" if project["change"] == "NEW" else "zmiana wpisu",
            project["responsible"] or "?", project["planned_adoption"] or "?", link(project), proof(project)))
    if not brief["government"]:
        agenda = next((s for s in brief["sources"] if s.get("source_id") == "gov-rm-legislative-agenda"), {})
        if agenda.get("freshness") != "FRESH" or agenda.get("coverage") != "FULL" or brief.get("truncated"):
            lines.append("- Nie można wykluczyć zmian w wykazie prac Rady Ministrów. "
                         "Sprawdź stan źródła i zakres pobranych danych.")
        else:
            lines.append("- W pobranych danych z tego okresu nie ma zmian w wykazie prac Rady Ministrów.")
    lines += ["", "## Nowe wartości wskaźników", ""]
    for indicator in brief["indicators"]:
        lines.append("- %s: **%s** %s za %s (poprzednio %s za %s)%s — %s%s%s" % (
            indicator["name"], indicator["latest_value"], comparison.unit_after(indicator["latest_value"], indicator["unit"]),
            indicator["latest_period"],
            indicator["previous_value"] or "—", indicator["previous_period"] or "—",
            " — KOREKTA w oknie" if indicator["corrected_in_window"] else "", indicator["reuse"], link(indicator), proof(indicator)))
    if not brief["indicators"]:
        lines.append("- Na tej liście nie ma nowych wartości z pobranych danych za ten okres.")
    if brief["counts"].get("other_series_updated"):
        lines.append("- Pozostałe zaktualizowane szeregi (bez listy): %d — do wglądu w aplikacji GI." % brief["counts"]["other_series_updated"])
    lines += ["", "## Zmiany względem poprzedniego wydania (korekty u źródła)", ""]
    for correction in brief["corrections_since_previous_edition"]:
        changed = correction["changed"][:4]
        if correction.get("value_unchanged") and changed:
            # the same value again: say so instead of "5.1 → 5.1"; the flag change (if any) follows
            first = changed[0]
            same = ("%s: wartość bez zmian (%s)" % (first.get("field"), first.get("after")) if first.get("before") == first.get("after")
                    else "%s: zmiana zapisu u źródła (%s → %s), wartość ta sama" % (first.get("field"), first.get("before"), first.get("after")))
            fields = "; ".join([same] + ["%s: %s → %s" % (item.get("field"), item.get("before"), item.get("after")) for item in changed[1:]])
        else:
            fields = "; ".join("%s: %s → %s" % (item.get("field"), item.get("before"), item.get("after")) for item in changed)
        lines.append("- %s — %s%s" % (correction["title"], fields, link(correction)))
    if not brief["corrections_since_previous_edition"]:
        lines.append("- W pobranych danych nie wykryto korekt wcześniejszych rekordów.")
    lines += ["", "## Ważne terminy przed nami", ""]
    for entry in brief["dates_ahead"]:
        lines.append("- %s — %s: %s (%s)%s" % (entry["date"], entry["kind"], entry["title"], entry["certainty"], link(entry)))
    lines += ["", "## Do dalszej weryfikacji", ""]
    for entry in brief["needs_verification"]:
        lines.append("- **%s** — %s%s" % (entry["what"], entry["why"], link(entry)))
    if not brief["needs_verification"]:
        lines.append("- Brak pozycji oznaczonych do weryfikacji. Niezależny fact-check nadal obowiązuje.")
    return "\n".join(lines) + "\n"


def write_brief(brief: Mapping[str, Any], directory: Path) -> tuple[Path, Path]:
    """Write the JSON and Markdown forms to a private directory outside the checkout."""
    directory = directory.resolve()
    package_root = Path(__file__).resolve().parent.parent
    if directory == package_root or package_root in directory.parents:
        raise ValueError("BRIEF_DIR_INSIDE_CHECKOUT")
    directory.mkdir(parents=True, exist_ok=True)
    stamp = brief["window"]["until"].replace(":", "").replace("-", "")
    json_path = directory / ("pakiet_zrodlowy_%s.json" % stamp)
    markdown_path = directory / ("pakiet_zrodlowy_%s.md" % stamp)
    json_path.write_text(json.dumps(brief, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    markdown_path.write_text(render_markdown(brief), encoding="utf-8")
    return json_path, markdown_path
