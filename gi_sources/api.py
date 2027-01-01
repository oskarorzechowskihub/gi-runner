"""Versioned read API (contract gi-read/1) over the normalized store.

Every answer carries the state of the sources it is built from, so a reader can
tell "nothing new" apart from "the source could not be reached". Projections are
computed on request and never written back to the store.

Paged lists (`next_offset`): null means "this was the last page" only without `truncated`. `truncated: true` means that more
rows exist past the largest accepted offset; the reader has a partial list and asks for a narrower range (`since`).
"""
from __future__ import annotations

import json
import re
import sqlite3
from datetime import date, datetime, timedelta
from typing import Any, Callable, Collection, Mapping, Sequence

from . import APP_VERSION, READ_CONTRACT, comparison
from .adapter import WARSAW, SourceAdapter
from .lifecycle import ELI_SOURCE, GOV_SOURCE, VOTE_SOURCE
from .lifecycle import CONTRACT as LIFECYCLE_CONTRACT, LABELS as LIFECYCLE_LABELS, PHASES as LIFECYCLE_PHASES, build_lifecycle, latest_stage
from .runner import coverage, freshness, utc_now
from .store import SourceStore, StoreError, is_store_failure, parse_utc, utc_text

PREFIX = "/api/gi/v1"
MAX_LIMIT = 200
MAX_OFFSET = 100_000
MAX_AUDIT_OFFSET = 1_000_000
_DATE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
# GI-037: one validator for every `since` — ASCII digits, a real calendar day and time, UTC written as Z (no offsets)
_SINCE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}(T[0-9]{2}:[0-9]{2}:[0-9]{2}Z)?$")
# Days the API accepts. The edition window takes a day off and the calendar adds up to 400 days, so a date at the
# edge of Python's calendar (0001-01-01, 9999-12-31) overflowed into a 500; no source here has records outside.
_FIRST_DAY, _LAST_DAY = date(1800, 1, 1), date(2999, 12, 31)
_SITTING = re.compile(r"[0-9]{1,6}")       # ASCII only: str.isdigit() also accepts "²", which int() refuses
_ID = re.compile(r"^(?!.*\.\.)[A-Za-z0-9ĄĆĘŁŃÓŚŹŻąćęłńóśźż_.:/-]{1,120}$")
FEATURED_SERIES = ("nbp:A:EUR", "nbp:A:USD", "nbp:A:CHF", "nbp:A:GBP",
                   "nbp:gold")
SEJM_SOURCES = ("sejm-proceedings", "sejm-votings", "sejm-legislative-processes")
TECHNICAL_TYPES = frozenset({"sejm_voting_votes", "sejm_mp", "sejm_club", "sejm_committee"})
GOVERNMENT_SOURCE = "gov-rm-legislative-agenda"
PROCESS_EVENTS_CAP = 300        # processes of one day in the Sejm overview (each with all its stages); more = stated
COMMITTEES_CAP = 200            # committee sittings of one day in the Sejm overview; more = stated
GOVERNMENT_STATES = {"active": "ACTIVE", "adopted": "ADOPTED", "withdrawn": "WITHDRAWN"}


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str = "") -> None:
        super().__init__(code)
        self.status = status
        self.code = code
        self.message = message


def brief(record: Mapping[str, Any]) -> dict[str, Any]:
    return {key: record[key] for key in (
        "canonical_id", "record_type", "source_id", "title", "status", "occurred_at", "published_at",
        "source_updated_at", "effective_from", "effective_to", "document_url", "api_url", "revision",
        "validation_status", "first_fetched_at", "last_fetched_at", "last_changed_at")}


def full(record: Mapping[str, Any]) -> dict[str, Any]:
    item = brief(record)
    item["payload"] = record["payload"]
    item["provenance"] = {"response_sha256": record["response_sha256"], "parser_version": record["parser_version"],
                          "rights_ref": record["rights_ref"], "content_sha256": record["content_sha256"]}
    return item


def matches(text: str | None, needle: str) -> bool:
    return needle in (text or "").casefold()


def process_lifecycle(store: SourceStore, record: Mapping[str, Any], *,
                      today: date, permitted: Collection[str] | None = None, at: str | None = None) -> dict[str, Any]:
    """Phases of one Sejm process from the identifiers its sources give (gi-legislative-lifecycle/1). `at`: from the links and
    the linked records as GI knew them at that moment (a closed edition); `record` is then the process of that moment."""
    links = store.links_from(record["canonical_id"], at=at)

    def linked(canonical_id: str) -> dict[str, Any] | None:
        return store.record(canonical_id) if at is None else store.record_at(canonical_id, at)

    # GI-I10: the public lifecycle must be computed from eligible inputs, including linked sources.
    # The unfiltered local API continues to use every link.
    if permitted is not None:
        dependencies = {"PUBLISHED_AS": ELI_SOURCE, "HAS_GOVERNMENT_STAGE": GOV_SOURCE, "DECIDED_IN_VOTING": VOTE_SOURCE}
        links = [link for link in links if link["source_id"] in permitted and dependencies.get(link["relation"]) in permitted]
    government, government_ids = [], []
    for link in links:
        if link["relation"] == "HAS_GOVERNMENT_STAGE":
            target = linked(link["to_id"])
            if target:
                if permitted is None or target["source_id"] in permitted:
                    government.append(target)
            else:
                government_ids.append(link["evidence"].get("value") or link["to_id"])
    acts = [act for act in (linked(link["to_id"]) for link in links if link["relation"] == "PUBLISHED_AS")
            if act and (permitted is None or act["source_id"] in permitted)]
    votings = [{"canonical_id": link["to_id"], "stage": link["evidence"].get("stage"), "date": link["evidence"].get("date")}
               for link in links if link["relation"] == "DECIDED_IN_VOTING"]
    return build_lifecycle(record, government=government, government_ids=government_ids, acts=acts, votings=votings, today=today)


class Api:
    def __init__(self, store_path: Any, adapters: Mapping[str, SourceAdapter],
                 now: Callable[[], datetime] = utc_now) -> None:
        self.store_path = store_path
        self.adapters = dict(adapters)
        self.now = now
        self.routes: list[tuple[re.Pattern[str], Callable[..., Any], tuple[str, ...]]] = [
            (re.compile(r"^/status$"), self.status, ()),
            (re.compile(r"^/changes$"), self.changes, ("since", "source", "limit", "offset", "all")),
            (re.compile(r"^/poland/government/projects$"), self.government_projects, ("q", "kind", "state", "limit", "offset")),
            (re.compile(r"^/poland/government/project$"), self.government_project, ("id",)),
            (re.compile(r"^/events$"), self.events, ("since", "class", "limit", "offset")),
            (re.compile(r"^/calendar$"), self.calendar, ("from", "to")),
            (re.compile(r"^/editorial/brief$"), self.editorial_brief, ("since",)),
            (re.compile(r"^/editorial/brief/list$"), self.editorial_brief_list, ("list", "since", "until", "limit", "offset")),
            (re.compile(r"^/editorial/newsroom$"), self.editorial_newsroom, ("date",)),
            (re.compile(r"^/overview/current$"), self.overview_current, ("date",)),
            (re.compile(r"^/coverage$"), self.coverage, ()),
            (re.compile(r"^/ecosystem/audit$"), self.ecosystem_audit, ("since", "limit", "offset", "schema")),
            (re.compile(r"^/ecosystem/module-status$"), self.ecosystem_module_status, ()),
            (re.compile(r"^/search$"), self.search, ("q", "limit", "offset")),
            (re.compile(r"^/records/history$"), self.history, ("id",)),
            (re.compile(r"^/poland/sejm/overview$"), self.sejm_overview, ("date",)),
            (re.compile(r"^/poland/sejm/sittings$"), self.sejm_sittings, ("scope",)),
            (re.compile(r"^/poland/sejm/votings$"), self.sejm_votings, ("sitting", "date", "q", "limit", "offset")),
            (re.compile(r"^/poland/sejm/votings/(\d{1,4})/(\d{1,4})$"), self.sejm_voting, ()),
            (re.compile(r"^/poland/sejm/processes$"), self.sejm_processes, ("state", "type", "q", "limit", "offset")),
            (re.compile(r"^/poland/sejm/processes/([0-9A-Za-z-]{1,16})$"), self.sejm_process, ()),
            (re.compile(r"^/poland/legislation/lifecycle$"), self.legislation_lifecycle, ("phase", "limit", "offset")),
            (re.compile(r"^/poland/sejm/mps$"), self.sejm_mps, ("club", "q")),
            (re.compile(r"^/poland/sejm/mps/(\d{1,5})$"), self.sejm_mp, ("limit",)),
            (re.compile(r"^/poland/sejm/interpellations$"), self.sejm_interpellations, ("status", "q", "limit", "offset")),
            (re.compile(r"^/poland/law/acts$"), self.law_acts, ("publisher", "q", "scope", "limit", "offset")),
            (re.compile(r"^/poland/law/acts/(DU|MP)/(\d{4})/(\d{1,5})$"), self.law_act, ()),
            (re.compile(r"^/economy/poland$"), self.economy_poland, ()),
            (re.compile(r"^/economy/series$"), self.economy_series, ("source", "q")),
            (re.compile(r"^/economy/observations$"), self.economy_observations, ("id", "since", "limit", "revisions")),
        ]

    # ------------------------------------------------------------------ plumbing

    def get(self, path: str, query: Mapping[str, str], *,
            reset: Callable[[], bool] | None = None) -> tuple[int, dict[str, Any]]:
        if not path.startswith(PREFIX):
            return 404, {"error": "NOT_FOUND"}
        tail = path[len(PREFIX):]
        for pattern, handler, allowed in self.routes:
            match = pattern.fullmatch(tail)
            if not match:
                continue
            unknown = set(query) - set(allowed)
            if unknown:
                return 400, {"error": "UNKNOWN_PARAMETER", "message": ", ".join(sorted(unknown))}
            interrupted = False

            def cancelled() -> bool:
                nonlocal interrupted
                interrupted = reset is not None and reset()
                return interrupted

            try:
                if reset is not None and cancelled():
                    raise ConnectionResetError
                with SourceStore(self.store_path, readonly=True) as store:
                    if reset is not None:
                        store.db.set_progress_handler(cancelled, 10000)
                    # Keep counts, rows and source metadata on the same WAL snapshot until close.
                    store.db.execute("BEGIN")
                    data, sources = handler(store, query, *match.groups())
                    return 200, self.envelope(store, data, sources)
            except ApiError as error:
                return error.status, {"error": error.code, "message": error.message}
            except StoreError as error:
                return 503, {"error": error.code, "message": "Magazyn danych nie jest jeszcze gotowy."}
            except sqlite3.DatabaseError as error:
                if interrupted and getattr(error, "sqlite_errorcode", None) == sqlite3.SQLITE_INTERRUPT:
                    raise ConnectionResetError from error
                if not is_store_failure(error):
                    raise       # to the server, which logs its type and answers 500
                return 503, {"error": "STORE_ERROR", "message": "Magazyn danych jest chwilowo niedostępny."}
        return 404, {"error": "NOT_FOUND"}

    def envelope(self, store: SourceStore, data: Any, sources: tuple[str, ...]) -> dict[str, Any]:
        now = self.now()
        nature = store.db.execute("SELECT value FROM meta WHERE key='data_nature'").fetchone()
        return {"contract": READ_CONTRACT, "app_version": APP_VERSION, "generated_at": utc_text(now),
                "data_nature": nature[0] if nature and nature[0] in ("REAL_PUBLIC_SOURCES", "TEST_FIXTURE") else "UNKNOWN",  # V51 GI-065
                "sources": [self.source_block(store, source_id, now) for source_id in sources if source_id in self.adapters],
                "data": data}

    def source_block(self, store: SourceStore, source_id: str, now: datetime) -> dict[str, Any]:
        adapter = self.adapters[source_id]
        state = store.source_state(source_id) or {}
        return {"source_id": source_id, "title": adapter.title, "publisher": adapter.publisher,
                "freshness": freshness(state, adapter, now), "last_success_at": state.get("last_success_at"),
                "last_success_rejected": last_success_rejected(store.db, state),
                "coverage": coverage(state), "last_full_success_at": state.get("last_full_success_at"),
                "last_attempt_at": state.get("last_attempt_at"), "last_status": state.get("last_status"),
                "attribution": adapter.cite(state.get("last_success_at")), "terms_url": adapter.rights.terms_url,
                "public_projection": adapter.rights.public_projection}

    @staticmethod
    def page(query: Mapping[str, str], default: int = 50) -> tuple[int, int]:
        try:
            limit = int(query.get("limit", default))
            offset = int(query.get("offset", 0))
        except ValueError as exc:
            raise ApiError(400, "INVALID_PAGING") from exc
        if not 1 <= limit <= MAX_LIMIT or not 0 <= offset <= MAX_OFFSET:
            raise ApiError(400, "INVALID_PAGING")
        return limit, offset

    @staticmethod
    def day(value: str | None, name: str) -> str | None:
        if value is None or value == "":
            return None
        if not _DATE.match(value):
            raise ApiError(400, "INVALID_DATE", name)
        try:
            parsed = date.fromisoformat(value)
        except ValueError as exc:
            raise ApiError(400, "INVALID_DATE", name) from exc
        if not _FIRST_DAY <= parsed <= _LAST_DAY:
            raise ApiError(400, "INVALID_DATE", name)
        return value

    @staticmethod
    def since(value: str | None, name: str = "since", *, time_required: bool = False) -> str | None:
        """GI-037: `since` as a real moment — 2026-02-30, month 13, hour 25, an offset or a non-ASCII digit is 400, never an
        empty list or a 500. A day alone (YYYY-MM-DD) stays accepted where the contract allowed it."""
        if value is None or value == "":
            return None
        match = _SINCE.match(value)
        if not match or (time_required and not match.group(1)):
            raise ApiError(400, "INVALID_DATE", name)
        try:
            moment = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ" if match.group(1) else "%Y-%m-%d")
        except ValueError as exc:
            raise ApiError(400, "INVALID_DATE", name) from exc
        if not _FIRST_DAY <= moment.date() <= _LAST_DAY:
            raise ApiError(400, "INVALID_DATE", name)
        return value

    @staticmethod
    def _continuation(offset: int, limit: int, more: bool) -> dict[str, Any]:
        # Clamping would repeat rows. Distinguish a capped page from exhaustion.
        if more and offset + limit > MAX_OFFSET:
            return {"next_offset": None, "truncated": True}
        return {"next_offset": offset + limit if more else None}

    def today(self) -> date:
        return self.now().astimezone(WARSAW).date()

    @staticmethod
    def needle(query: Mapping[str, str]) -> str | None:
        value = (query.get("q") or "").strip()
        if not value:
            return None
        if len(value) < 2 or len(value) > 80:
            raise ApiError(400, "INVALID_QUERY", "Wpisz od 2 do 80 znaków.")
        return value.casefold()

    # -------------------------------------------------------------------- centre

    def status(self, store: SourceStore, _query: Mapping[str, str]) -> tuple[Any, tuple[str, ...]]:
        now = self.now()
        states = {state["source_id"]: state for state in store.source_states()}
        sources = []
        for source_id, adapter in self.adapters.items():
            state = states.get(source_id, {})
            runs = store.runs(source_id, 1)
            sources.append({**adapter.descriptor(), "enabled": bool(state.get("enabled", 1)),
                            "interval_seconds": state.get("interval_seconds", adapter.schedule.interval_seconds),
                            "freshness": freshness(state, adapter, now), "coverage": coverage(state),
                            "last_full_success_at": state.get("last_full_success_at"),
                            "last_success_at": state.get("last_success_at"), "last_attempt_at": state.get("last_attempt_at"),
                            "last_status": state.get("last_status"), "last_change_at": state.get("last_change_at"),
                            "next_due_at": state.get("next_due_at"), "backoff_until": state.get("backoff_until"),
                            "consecutive_failures": state.get("consecutive_failures", 0),
                            "last_success_rejected": last_success_rejected(store.db, state),
                            "last_run": _run(runs[0]) if runs else None})
        scheduler = store.lease("scheduler")
        return ({"sources": sources, "counts": store.counts(), "recent_runs": [_run(run) for run in store.runs(None, 15)],
                 "scheduler": {"active": bool(scheduler and scheduler["expires_at"] > utc_text(now)),
                               "lease_expires_at": scheduler["expires_at"] if scheduler else None},
                 "store_ok": store.integrity()}, tuple(self.adapters))

    def changes(self, store: SourceStore, query: Mapping[str, str]) -> tuple[Any, tuple[str, ...]]:
        limit, offset = self.page(query, 60)
        since = self.since(query.get("since"))
        source = query.get("source")
        if source and source not in self.adapters:
            raise ApiError(400, "UNKNOWN_SOURCE")
        # GI-036: bookkeeping records (per-voting vote sheets, reference lists) would drown the reader's feed — they are left
        # out in SQL, before LIMIT/OFFSET (formerly limit x 4 rows were read and filtered: 100 technical changes on top hid
        # every visible one). all=1 keeps the full audit view. GI-042: offset pages; change_id DESC is a stable order.
        rows = store.changes(since=since, source_id=source, limit=limit + 1, offset=offset,
                             exclude_types=TECHNICAL_TYPES if query.get("all") != "1" else None)
        more, rows = len(rows) > limit, rows[:limit]
        # At most MAX_LIMIT keys per lookup. Keep JSON validation, including for
        # corrupt stores, without building a full record per change.
        record_ids = {r["entity_id"] for r in rows if r["entity_kind"] == "record"}
        series_ids = {r["entity_id"] for r in rows if r["entity_kind"] != "record"}
        urls, series_info = {}, {}
        if record_ids:
            marks = ",".join("?" * len(record_ids))
            for key, url, payload in store.db.execute(
                    f"SELECT canonical_id, document_url, payload_json FROM records WHERE canonical_id IN ({marks})",
                    tuple(record_ids)):
                json.loads(payload)
                urls[key] = url
        if series_ids:
            marks = ",".join("?" * len(series_ids))
            for key, name, url, metadata in store.db.execute(
                    f"SELECT series_id, name, source_url, metadata_json FROM series WHERE series_id IN ({marks})",
                    tuple(series_ids)):
                json.loads(metadata)
                series_info[key] = (name, url)
        for row in rows:
            key = row["entity_id"]
            if row["entity_kind"] == "record":
                row["document_url"] = urls.get(key)
            else:
                row["title"], row["document_url"] = series_info.get(key, (key, None))
        return ({"changes": rows, "limit": limit, "offset": offset, **self._continuation(offset, limit, more)},
                tuple(self.adapters))

    def events(self, store: SourceStore, query: Mapping[str, str]) -> tuple[Any, tuple[str, ...]]:
        limit, offset = self.page(query, 100)
        log_class = query.get("class")
        if log_class and log_class not in ("operational", "audit", "security"):
            raise ApiError(400, "INVALID_CLASS")
        since = self.since(query.get("since"))
        rows = store.events(since=since, log_class=log_class, limit=limit + 1, offset=offset)
        return ({"events": rows[:limit], "limit": limit, "offset": offset,
                 **self._continuation(offset, limit, len(rows) > limit)}, ())

    def history(self, store: SourceStore, query: Mapping[str, str]) -> tuple[Any, tuple[str, ...]]:
        canonical_id = query.get("id", "")
        if not _ID.fullmatch(canonical_id):
            raise ApiError(400, "INVALID_ID")
        record = store.record(canonical_id)
        if record is None:
            raise ApiError(404, "NOT_FOUND")
        return {"record": brief(record), "revisions": store.record_history(canonical_id)}, (record["source_id"],)

    @staticmethod
    def _find(store: SourceStore, record_type: str, clause: str, params: Sequence[Any], order: str, needle: str,
              fields: Sequence[str], limit: int, offset: int) -> tuple[int, list[dict[str, Any]]]:
        """Text search of a list over all its records: the searched columns are read for every row, only the page is
        loaded. Lists used to search the newest 5000 whole records: past that, older matches were missing and `total`
        was too low (interpellations: 1300 stored on 17 XII 2026, about 45 more a day)."""
        sql = ("SELECT canonical_id, " + ", ".join(fields) + " FROM records WHERE record_type=?"
               + (" AND " + clause if clause else "") + " ORDER BY " + order)
        total, page = 0, []
        for row in store.db.execute(sql, (record_type, *params)):
            for value in row[1:]:
                if isinstance(value, str) and matches(value, needle):
                    if total >= offset and len(page) < limit:
                        page.append(row[0])
                    total += 1
                    break  # one match per record even when several fields match
        return total, [store.record(canonical_id) for canonical_id in page]

    def search(self, store: SourceStore, query: Mapping[str, str]) -> tuple[Any, tuple[str, ...]]:
        needle = self.needle(query)
        if needle is None:
            raise ApiError(400, "INVALID_QUERY", "Wpisz od 2 do 80 znaków.")
        limit, offset = self.page(query, 40)
        # Only sort the title and key. Resolve the page in one query on the
        # same snapshot, restoring its order explicitly (IN has no order).
        keys, skipped = [], 0
        for key, title in store.db.execute(
                "SELECT canonical_id,title FROM records WHERE title IS NOT NULL AND record_type IN "
                "('sejm_process','legal_act','sejm_voting','sejm_interpellation','sejm_print','sejm_mp','government_project') "
                "ORDER BY COALESCE(source_updated_at,published_at,occurred_at,last_changed_at) DESC, canonical_id"):
            if matches(title, needle):
                if skipped < offset:
                    skipped += 1
                    continue
                keys.append(key)
                if len(keys) > limit:
                    break
        page = keys[:limit]
        hits = []
        if page:
            marks = ",".join("?" * len(page))
            by_id = {row["canonical_id"]: dict(row) for row in store.db.execute(
                "SELECT canonical_id,record_type,source_id,title,status,occurred_at,published_at,document_url "
                f"FROM records WHERE canonical_id IN ({marks})", page)}
            hits = [by_id[key] for key in page]
        return ({"query": query.get("q"), "results": hits, "limit": limit, "offset": offset,
                 **self._continuation(offset, limit, len(keys) > limit)}, tuple(self.adapters))

    # (kind, record type, order, cap, range condition, single-day condition) — a long range can hold hundreds of committee
    # sittings (207 for 15 XI-30 XII 2026)
    CALENDAR_KINDS = (
        ("SEJM_SITTING", "sejm_sitting", "effective_from, canonical_id", 60, "effective_to>=? AND effective_from<=?",
         "effective_to>=? AND effective_from<=?"),
        ("COMMITTEE_SITTING", "sejm_committee_sitting", "occurred_at, canonical_id", 120,
         "effective_from>=? AND effective_from<=?", "effective_from>=? AND effective_from<=?"),
        ("ACT_ENTERS_INTO_FORCE", "legal_act", "effective_from, canonical_id", 150, "effective_from>=? AND effective_from<=?",
         "effective_from>=? AND effective_from<=?"),
    )
    CALENDAR_DAY_CAP = 5000

    def calendar(self, store: SourceStore, query: Mapping[str, str]) -> tuple[Any, tuple[str, ...]]:
        start = self.day(query.get("from"), "from") or self.today().isoformat()
        end = self.day(query.get("to"), "to") or (date.fromisoformat(start) + timedelta(days=45)).isoformat()
        if end < start or (date.fromisoformat(end) - date.fromisoformat(start)).days > 400:
            raise ApiError(400, "INVALID_RANGE")
        today = self.today().isoformat()
        # A capped kind used to be cut silently mid-range (#73: the calendar now ends before the first day a capped kind could
        # not return in full and says so: complete_to, truncated; the reader asks again from complete_to + 1 day).
        # GI-038: when that first day is `from` itself (one day holds more than the cap), the answer used to be empty with
        # complete_to = from - 1 — a reader paging on could never get past that day. That day is now read whole (up to
        # CALENDAR_DAY_CAP per kind) and complete_to = from, so every page moves forward and no day is cut.
        read: dict[str, list[dict[str, Any]]] = {}
        cut: list[str] = []
        for kind, record_type, order, cap, where, _day in self.CALENDAR_KINDS:
            rows = store.records(record_type, where=where, params=(start, end), order=order, limit=cap + 1)
            if len(rows) > cap:
                cut.append(max(rows[cap]["effective_from"], start))
            read[kind] = rows[:cap]
        complete_to, day_overflow = end, False
        if cut:
            first_short = min(cut)
            if first_short > start:
                complete_to = (date.fromisoformat(first_short) - timedelta(days=1)).isoformat()
                read = {kind: [row for row in rows if row["effective_from"] < first_short] for kind, rows in read.items()}
            else:
                complete_to = start
                for kind, record_type, order, _cap, _where, day_where in self.CALENDAR_KINDS:
                    rows = store.records(record_type, where=day_where, params=(start, start), order=order,
                                         limit=self.CALENDAR_DAY_CAP + 1)
                    day_overflow = day_overflow or len(rows) > self.CALENDAR_DAY_CAP
                    read[kind] = rows[:self.CALENDAR_DAY_CAP]
        entries: list[dict[str, Any]] = []
        for record in read["SEJM_SITTING"]:
            if not self._listed_or_held(store, record, today):
                continue
            entries.append({"date": record["effective_from"], "date_to": record["effective_to"], "kind": "SEJM_SITTING",
                            "title": record["title"], "canonical_id": record["canonical_id"],
                            "document_url": record["document_url"], "certainty": record["status"]})
        for record in read["COMMITTEE_SITTING"]:
            if not self._still_listed(store, record):
                continue
            entries.append({"date": record["effective_from"], "kind": "COMMITTEE_SITTING", "title": record["title"],
                            "canonical_id": record["canonical_id"], "document_url": record["document_url"],
                            "detail": record["payload"].get("committee_code"), "starts_at": record["occurred_at"]})
        for record in read["ACT_ENTERS_INTO_FORCE"]:
            entries.append({"date": record["effective_from"], "kind": "ACT_ENTERS_INTO_FORCE", "title": record["title"],
                            "canonical_id": record["canonical_id"], "document_url": record["document_url"],
                            "detail": record["payload"].get("display_address")})
        # Government plans name a quarter, not a day, so they are not calendar entries; they are listed
        # with their planned period in the government view.
        # GI-040: one entry per announced publication. Series of one publication share the source's indicator key; a series
        # without one is its own publication (formerly every series without the key on one day collapsed into one entry).
        announced: set[tuple[str, str, str]] = set()
        for series in store.series_list():
            upcoming = series["metadata"].get("next_update")
            indicator = series["metadata"].get("indicator_key")
            key = (str(upcoming), str(series["source_id"]),
                   "indicator:" + str(indicator) if indicator not in (None, "") else "series:" + str(series["series_id"]))
            if isinstance(upcoming, str) and start <= upcoming <= complete_to and key not in announced:
                announced.add(key)
                entries.append({"date": upcoming, "kind": "STATISTICS_RELEASE", "title": series["name"].split(" — ")[0],
                                "canonical_id": series["series_id"], "document_url": series["source_url"],
                                "certainty": "ANNOUNCED_BY_SOURCE"})
        entries.sort(key=lambda entry: (entry["date"], entry["kind"], entry["canonical_id"]))
        return ({"from": start, "to": end, "complete_to": complete_to, "truncated": bool(cut) and complete_to < end,
                 "day_overflow": day_overflow, "entries": entries},
                ("sejm-proceedings", "sejm-eli-legal-acts", "gov-rm-legislative-agenda", "gus-dbw-indicators"))

    def _listed_or_held(self, store: SourceStore, record: Mapping[str, Any], today: str) -> bool:
        """GI-039: a Sejm sitting that already took place (numbered, ended before today) is history and stays in the
        calendar whatever later listings say; the evidence of the listing (still_listed) applies to plans and dates ahead."""
        if record["status"] != "PLANNED" and (record["effective_to"] or record["effective_from"] or "") < today:
            return True
        return self._still_listed(store, record)

    def editorial_brief(self, store: SourceStore, query: Mapping[str, str]) -> tuple[Any, tuple[str, ...]]:
        """Private newsroom package, computed on request; nothing is published or stored."""
        from .briefing import build_brief
        from .newsroom import edition_window
        # Default start = the previous edition's cutoff, the same as in the edition plan (not "24 hours ago").
        since = self.since(query.get("since"), time_required=True) or edition_window(self._edition({}))[0]
        try:
            return build_brief(store, self.adapters, since=since, now=self.now()), tuple(self.adapters)
        except ValueError as error:
            raise ApiError(400, "INVALID_SINCE", str(error)) from error

    def editorial_brief_list(self, store: SourceStore, query: Mapping[str, str]) -> tuple[Any, tuple[str, ...]]:
        """GI-050/053: the whole of a list the package shows only in part (lists_cut[].name), for the package's own window."""
        from .briefing import LIST_NAMES, brief_list
        name = query.get("list") or ""
        if name not in LIST_NAMES:
            raise ApiError(400, "UNKNOWN_LIST", ", ".join(LIST_NAMES))
        since = self.since(query.get("since"), time_required=True)
        until = self.since(query.get("until"), "until", time_required=True)
        if not since or not until:
            raise ApiError(400, "INVALID_DATE", "since i until są wymagane (okno pakietu)")
        limit, offset = self.page(query, 100)
        try:
            page = brief_list(store, self.adapters, name=name, since=since, until=until, offset=offset, limit=limit)
            return self._bounded_page(page, MAX_OFFSET), tuple(self.adapters)
        except ValueError as error:
            raise ApiError(400, "INVALID_SINCE", str(error)) from error

    def _edition(self, query: Mapping[str, str]) -> date:
        value = self.day(query.get("date"), "date")
        return date.fromisoformat(value) if value else self.now().astimezone(WARSAW).date()

    def editorial_newsroom(self, store: SourceStore, query: Mapping[str, str]) -> tuple[Any, tuple[str, ...]]:
        """Private edition plan (gi-newsroom-feed/1): events, cases, drafts, held items — computed on request, nothing published."""
        from .newsroom import build_feed
        return build_feed(store, self.adapters, edition=self._edition(query), now=self.now()), tuple(self.adapters)

    def overview_current(self, store: SourceStore, query: Mapping[str, str]) -> tuple[Any, tuple[str, ...]]:
        """Current-information overview for the portal: only VERIFIED items from sources with public rights."""
        from .newsroom import build_feed
        feed = build_feed(store, self.adapters, edition=self._edition(query), now=self.now())
        return {"edition_date": feed["edition_date"], "window": feed["window"], "plan_status": feed["plan_status"],
                **feed["portal_projection"]}, tuple(self.adapters)

    def coverage(self, store: SourceStore, _query: Mapping[str, str]) -> tuple[Any, tuple[str, ...]]:
        from .coverage import coverage_matrix
        return coverage_matrix(store, self.now(), self.adapters), tuple(self.adapters)

    def ecosystem_audit(self, store: SourceStore, query: Mapping[str, str]) -> tuple[Any, tuple[str, ...]]:
        """Source runs as sd-audit/1 events for the central journal (statuses and digests only).

        V51 GI-066: `events` = zakończone przebiegi (RUNNING odfiltrowane w SQL przed LIMIT) z `total` i kursorem
        `offset`/`next_offset`; trwające osobno w `running`. GI-067: `retry_count_unknown` — log_id bez pełnego dowodu prób."""
        from .audit_export import audit_page
        from . import AUDIT_CONTRACT, AUDIT_CONTRACT_V2
        schema = query.get("schema", AUDIT_CONTRACT)
        if schema not in (AUDIT_CONTRACT, AUDIT_CONTRACT_V2):
            raise ApiError(400, "INVALID_AUDIT_SCHEMA")
        since = self.since(query.get("since"), time_required=True)
        try:
            limit = int(query.get("limit", 500))
            offset = int(query.get("offset", 0))
        except ValueError as exc:
            raise ApiError(400, "INVALID_PAGING") from exc
        if not 1 <= limit <= 5000 or not 0 <= offset <= MAX_AUDIT_OFFSET:
            raise ApiError(400, "INVALID_PAGING")
        page = audit_page(store, since=since, limit=limit, offset=offset, schema=schema)
        return self._bounded_page(page, MAX_AUDIT_OFFSET), ()

    @staticmethod
    def _bounded_page(page: dict[str, Any], maximum: int) -> dict[str, Any]:
        # Only the HTTP API caps these offsets: the exporters below stay unbounded, `total` is kept and the page
        # says `truncated` by the same rule as _continuation.
        if page["next_offset"] is not None and page["next_offset"] > maximum:
            return {**page, "next_offset": None, "truncated": True}
        return page

    def ecosystem_module_status(self, store: SourceStore, _query: Mapping[str, str]) -> tuple[Any, tuple[str, ...]]:
        from .audit_export import module_status
        now = self.now()
        return ({"channels": [{"source_id": source_id, "title": adapter.title,
                               "status": module_status(store, adapter, freshness(store.source_state(source_id), adapter, now))}
                              for source_id, adapter in self.adapters.items()]}, ())

    def _still_listed(self, store: SourceStore, record: Mapping[str, Any]) -> bool:
        """Planned sittings that the source no longer lists must not be shown as upcoming."""
        return store.still_listed(record)

    # ---------------------------------------------------------------------- sejm

    def sejm_overview(self, store: SourceStore, query: Mapping[str, str]) -> tuple[Any, tuple[str, ...]]:
        today = self.today().isoformat()
        day = self.day(query.get("date"), "date") or today
        sitting = None
        for record in store.records("sejm_sitting", where="effective_from<=? AND effective_to>=? AND status!='PLANNED'",
                                    params=(day, day), order="effective_from DESC", limit=1):
            sitting = {**brief(record), "dates": record["payload"]["dates"], "agenda": record["payload"]["agenda"],
                       "agenda_intro": record["payload"].get("agenda_intro", []), "number": record["payload"]["number"]}
        votings = self._votings_on(store, day, 400)
        last_voting_day = store.db.execute(
            "SELECT MAX(substr(json_extract(payload_json,'$.date_local'),1,10)) FROM records "
            "WHERE record_type='sejm_voting' AND substr(json_extract(payload_json,'$.date_local'),1,10)<=?", (day,)).fetchone()[0]
        committee_rows = store.records("sejm_committee_sitting", where="effective_from=?", params=(day,),
                                       order="occurred_at, canonical_id", limit=COMMITTEES_CAP + 1)
        committees_cut = len(committee_rows) > COMMITTEES_CAP           # stated, never silent (formerly LIMIT 80 alone)
        committees = [self._committee_brief(record) for record in committee_rows[:COMMITTEES_CAP]
                      if self._still_listed(store, record)]
        # One entry per PROCESS. `stages` is the source's flattened tree (depth 0 = stage, depth 1+ = sub-stage, e.g. a
        # referral to each committee), so a process with several stages on one day used to come back once per stage and
        # was listed as several projects (GI-02A). Grouped by canonical_id, in source order; nothing is dropped.
        # GI-041: whole processes only — at most PROCESS_EVENTS_CAP processes of the day, each with ALL its stages that day,
        # and the true number of processes; formerly LIMIT 400 stage rows could cut one process's stages in half silently.
        in_day = ("FROM records r, json_each(r.payload_json,'$.stages') s "
                  "WHERE r.record_type='sejm_process' AND json_extract(s.value,'$.date')=?")
        processes_total = store.db.execute("SELECT COUNT(DISTINCT r.canonical_id) " + in_day, (day,)).fetchone()[0]
        stage_events: list[dict[str, Any]] = []
        by_process: dict[str, dict[str, Any]] = {}
        for row in store.db.execute(
                "SELECT r.canonical_id,r.title,r.status,r.document_url,CAST(s.key AS INTEGER) AS position,"
                "json_extract(s.value,'$.name') AS stage,json_extract(s.value,'$.decision') AS decision,"
                "coalesce(json_extract(s.value,'$.depth'),0) AS depth,json_extract(s.value,'$.committee_code') AS committee_code "
                + in_day + " AND r.canonical_id IN (SELECT DISTINCT r.canonical_id " + in_day
                + " ORDER BY r.canonical_id LIMIT ?) ORDER BY r.canonical_id, position", (day, day, PROCESS_EVENTS_CAP)):
            item = by_process.get(row["canonical_id"])
            if item is None:
                item = by_process[row["canonical_id"]] = {
                    "canonical_id": row["canonical_id"], "title": row["title"], "status": row["status"],
                    "document_url": row["document_url"], "stage": row["stage"], "decision": row["decision"], "stages": []}
                stage_events.append(item)
            item["stages"].append({"name": row["stage"], "decision": row["decision"], "depth": row["depth"],
                                   "committee_code": row["committee_code"]})
        # Headline = the LAST stage of the highest level that day (source order), as in lifecycle.latest_stage: II and III
        # reading on one day used to be headed by "II czytanie — niezwłocznie przystąpiono do III czytania", and the
        # application listed only sub-stages under it, so "III czytanie — uchwalono" was not shown at all (151 of 1169
        # process-days in the 17 XII store had 2+ top-level stages). `stage_index` = position of the headline in `stages`;
        # the other stages of the day are shown under it.
        for item in stage_events:
            level = min(stage["depth"] for stage in item["stages"])
            index = max(position for position, stage in enumerate(item["stages"]) if stage["depth"] == level)
            head = item["stages"][index]
            item["stage"], item["decision"], item["stage_index"] = head["name"], head["decision"], index
        upcoming = []
        for record in store.records("sejm_sitting", where="effective_from>?", params=(day,), order="effective_from", limit=12):
            if self._still_listed(store, record):
                upcoming.append({**brief(record), "dates": record["payload"]["dates"],
                                 "agenda_intro": record["payload"].get("agenda_intro", []),
                                 "agenda": record["payload"]["agenda"][:25]})
        return ({"date": day, "is_today": day == today, "sitting": sitting,
                 "votings": {"count": len(votings), "items": votings[:60]},
                 "last_voting_day": last_voting_day, "committee_sittings": committees,
                 "committee_sittings_truncated": committees_cut,
                 "process_events": stage_events, "process_events_total": processes_total,
                 "process_events_truncated": processes_total > len(stage_events),
                 "upcoming_sittings": upcoming[:4]}, SEJM_SOURCES)

    def _votings_on(self, store: SourceStore, day: str, limit: int) -> list[dict[str, Any]]:
        rows = store.records("sejm_voting", where="substr(json_extract(payload_json,'$.date_local'),1,10)=?",
                             params=(day,), order="occurred_at", limit=limit)
        return [self._voting_brief(row) for row in rows]

    @staticmethod
    def _voting_brief(record: Mapping[str, Any]) -> dict[str, Any]:
        payload = record["payload"]
        return {**brief(record), **{key: payload.get(key) for key in (
            "sitting", "sitting_day", "voting_number", "date_local", "topic", "description", "yes", "no", "abstain",
            "not_participating", "total_voted", "majority_type", "majority_votes", "motion_majority_reached", "kind",
            # Głosowanie na liście: wynik to głosy na pozycje (options) i „przeciw wszystkim”; kworum: obecni (present).
            "present", "against_all", "options")},
                "agenda_title": payload.get("title")}

    @staticmethod
    def _committee_brief(record: Mapping[str, Any]) -> dict[str, Any]:
        payload = record["payload"]
        return {**brief(record), "committee_code": payload.get("committee_code"), "start_local": payload.get("start_local"),
                "room": payload.get("room"), "remote": payload.get("remote"), "closed": payload.get("closed"),
                # whole agenda (stored up to 140 lines): the client decides how much to show and says that there is more
                "agenda": payload.get("agenda", []), "lists_cut": payload.get("lists_cut"), "source_status": payload.get("source_status")}

    def sejm_sittings(self, store: SourceStore, query: Mapping[str, str]) -> tuple[Any, tuple[str, ...]]:
        scope = query.get("scope", "upcoming")
        today = self.today().isoformat()
        if scope == "upcoming":
            rows = store.records("sejm_sitting", where="effective_to>=?", params=(today,), order="effective_from", limit=40)
            rows = [row for row in rows if self._still_listed(store, row)]
        elif scope == "recent":
            rows = store.records("sejm_sitting", where="effective_to<? AND status!='PLANNED'", params=(today,),
                                 order="effective_from DESC", limit=20)
        else:
            raise ApiError(400, "INVALID_SCOPE")
        return ({"scope": scope, "sittings": [{**brief(row), "dates": row["payload"]["dates"], "number": row["payload"]["number"],
                                               "agenda": row["payload"]["agenda"]} for row in rows]}, ("sejm-proceedings",))

    def sejm_votings(self, store: SourceStore, query: Mapping[str, str]) -> tuple[Any, tuple[str, ...]]:
        limit, offset = self.page(query)
        where, params = [], []
        if query.get("sitting"):
            if not _SITTING.fullmatch(query["sitting"]):
                raise ApiError(400, "INVALID_SITTING")
            where.append("json_extract(payload_json,'$.sitting')=?")
            params.append(int(query["sitting"]))
        day = self.day(query.get("date"), "date")
        if day:
            where.append("substr(json_extract(payload_json,'$.date_local'),1,10)=?")
            params.append(day)
        needle = self.needle(query)
        clause = " AND ".join(where)
        if needle:
            total, rows = self._find(store, "sejm_voting", clause, params, "occurred_at DESC", needle,
                                     ("title", "json_extract(payload_json,'$.title')"), limit, offset)
        else:
            total = store.count_records("sejm_voting", where=clause, params=params)
            rows = store.records("sejm_voting", where=clause, params=params, order="occurred_at DESC", limit=limit, offset=offset)
        days = [dict(row) for row in store.db.execute(
            "SELECT substr(json_extract(payload_json,'$.date_local'),1,10) AS day,json_extract(payload_json,'$.sitting') AS sitting,"
            "COUNT(*) AS votings FROM records WHERE record_type='sejm_voting' GROUP BY 1,2 ORDER BY 1 DESC LIMIT 30")]
        return ({"total": total, "limit": limit, "offset": offset, "votings": [self._voting_brief(row) for row in rows],
                 "days": days, "filters": {"sitting": query.get("sitting"), "date": day, "q": query.get("q")}}, ("sejm-votings",))

    def sejm_voting(self, store: SourceStore, _query: Mapping[str, str], sitting: str, number: str) -> tuple[Any, tuple[str, ...]]:
        term = self._term(store)
        canonical = "sejm:%d:voting:%d:%d" % (term, int(sitting), int(number))
        record = store.record(canonical)
        if record is None:
            raise ApiError(404, "NOT_FOUND", "Nie ma takiego głosowania w pobranych danych.")
        votes_id = "sejm:%d:voting-votes:%d:%d" % (term, int(sitting), int(number))
        details = store.record(votes_id)
        processes = []
        for link in store.links_to(canonical):
            if link["relation"] == "DECIDED_IN_VOTING":
                process = store.record(link["from_id"])
                if process:
                    processes.append({**brief(process), "evidence": link["evidence"]})
        individual: dict[str, Any]
        if details:
            individual = {"state": "AVAILABLE", "clubs": details["payload"]["clubs"], "votes": store.votes(votes_id),
                          "fetched_at": details["last_fetched_at"]}
        else:
            individual = {"state": "NOT_FETCHED_YET", "clubs": {}, "votes": []}
        return ({"voting": {**self._voting_brief(record), "options": record["payload"].get("options", [])},
                 "individual_votes": individual, "processes": processes,
                 "note": ("Wynik arytmetyczny dotyczy wniosku poddanego pod głosowanie. O losie projektu "
                          "informuje przebieg procesu legislacyjnego.")}, ("sejm-votings",))

    def _term(self, store: SourceStore) -> int:
        row = store.db.execute("SELECT MAX(json_extract(payload_json,'$.term')) FROM records WHERE record_type IN "
                               "('sejm_voting','sejm_process','sejm_sitting','sejm_mp')").fetchone()
        if not row or row[0] is None:
            raise ApiError(404, "NO_SEJM_DATA", "Dane Sejmu nie zostały jeszcze pobrane.")
        return int(row[0])

    def sejm_processes(self, store: SourceStore, query: Mapping[str, str]) -> tuple[Any, tuple[str, ...]]:
        limit, offset = self.page(query)
        where, params = [], []
        state = query.get("state")
        mapping = {"in_progress": "IN_PROGRESS", "passed": "PASSED", "closed": "CLOSED_WITHOUT_ADOPTION"}
        if state:
            if state not in mapping:
                raise ApiError(400, "INVALID_STATE")
            where.append("status=?")
            params.append(mapping[state])
        kind = query.get("type")
        if kind:
            if kind not in ("BILL", "DRAFT_RESOLUTION", "OTHER", "CONSTITUTIONAL_TRIBUNAL_RULING"):
                raise ApiError(400, "INVALID_TYPE")
            where.append("json_extract(payload_json,'$.document_type_code')=?")
            params.append(kind)
        clause = " AND ".join(where)
        order = "COALESCE(source_updated_at,last_changed_at) DESC"
        needle = self.needle(query)
        if needle:
            total, rows = self._find(store, "sejm_process", clause, params, order, needle,
                                     ("title", "json_extract(payload_json,'$.description')"), limit, offset)
        else:
            total = store.count_records("sejm_process", where=clause, params=params)
            rows = store.records("sejm_process", where=clause, params=params, order=order, limit=limit, offset=offset)
        counts = {row[0]: row[1] for row in store.db.execute(
            "SELECT status,COUNT(*) FROM records WHERE record_type='sejm_process' GROUP BY 1")}
        return ({"total": total, "limit": limit, "offset": offset, "counts_by_state": counts,
                 "processes": [self._process_brief(row) for row in rows],
                 "filters": {"state": state, "type": kind, "q": query.get("q")}}, ("sejm-legislative-processes",))

    @staticmethod
    def _process_brief(record: Mapping[str, Any]) -> dict[str, Any]:
        payload = record["payload"]
        item = {**brief(record), **{key: payload.get(key) for key in (
            "number", "document_type", "document_type_code", "title_final", "description", "passed", "closure_date",
            "process_start_date", "eli", "display_address", "rcl_number", "urgency_status", "last_stage", "stage_count")}}
        # Zapisane rekordy mają last_stage liczony starą regułą (pierwszy z etapów o tej samej dacie) do najbliższej
        # zmiany procesu u źródła; lista etapów jest w każdym rekordzie, więc ostatni etap liczymy z niej.
        if isinstance(payload.get("stages"), list):
            item["last_stage"] = latest_stage(payload["stages"])
        return item

    def sejm_process(self, store: SourceStore, _query: Mapping[str, str], number: str) -> tuple[Any, tuple[str, ...]]:
        term = self._term(store)
        canonical = "sejm:%d:process:%s" % (term, number)
        record = store.record(canonical)
        if record is None:
            raise ApiError(404, "NOT_FOUND", "Nie ma takiego procesu w pobranych danych.")
        payload = record["payload"]
        axis: list[dict[str, Any]] = []
        links = store.links_from(canonical)
        government = [link for link in links if link["relation"] == "HAS_GOVERNMENT_STAGE"]
        for link in government:
            target = store.record(link["to_id"])
            axis.append({"step": "GOVERNMENT_PROJECT", "state": "LINKED_RECORD" if target else "IDENTIFIER_ONLY",
                         "identifier": link["evidence"].get("value"), "url": link["evidence"].get("url"),
                         "record": brief(target) if target else None, "evidence": link["evidence"]})
        if not government:
            axis.append({"step": "GOVERNMENT_PROJECT", "state": "NO_IDENTIFIER_IN_SOURCE", "identifier": None,
                         "url": None, "record": None, "evidence": None})
        axis.append({"step": "SEJM_PRINT", "state": "CONFIRMED", "identifier": payload["number"],
                     "date": payload.get("document_date"), "url": record["document_url"]})
        for stage in payload["stages"]:
            if stage["depth"] == 0:
                axis.append({"step": "SEJM_STAGE", "state": "CONFIRMED", "name": stage["name"], "date": stage["date"],
                             "decision": stage.get("decision"), "type": stage.get("type")})
        published = [link for link in links if link["relation"] == "PUBLISHED_AS"]
        seen = set()
        for link in published:
            act_id = link["to_id"]
            if act_id in seen:
                continue
            seen.add(act_id)
            act = store.record(act_id)
            axis.append({"step": "PUBLICATION", "state": "LINKED_RECORD" if act else "IDENTIFIER_ONLY",
                         "identifier": act_id.removeprefix("eli:"), "date": act["published_at"] if act else None,
                         "record": brief(act) if act else None, "evidence": link["evidence"]})
            if act:
                starts = act["effective_from"]           # R52-GI-163: announced in advance, in force only from that day
                state = "NOT_STATED_IN_SOURCE" if not starts else "PENDING" if starts > self.today().isoformat() else "CONFIRMED"
                axis.append({"step": "ENTRY_INTO_FORCE", "state": state, "date": starts, "identifier": act_id.removeprefix("eli:"),
                             "note": act["payload"].get("comments")})
        if not published:
            axis.append({"step": "PUBLICATION", "state": "NOT_PUBLISHED_OR_UNRESOLVED", "identifier": None, "date": None})
        votings = []
        for link in links:
            if link["relation"] == "DECIDED_IN_VOTING":
                voting = store.record(link["to_id"])
                votings.append({"canonical_id": link["to_id"], "stage": link["evidence"].get("stage"),
                                "date": link["evidence"].get("date"),
                                "voting": self._voting_brief(voting) if voting else None})
        return ({"process": full(record), "axis": axis, "votings": votings, "lifecycle": process_lifecycle(store, record, today=self.today()),
                 "revisions": len(store.record_history(canonical))},
                ("sejm-legislative-processes", "sejm-eli-legal-acts", "sejm-votings", GOVERNMENT_SOURCE))

    def legislation_lifecycle(self, store: SourceStore, query: Mapping[str, str]) -> tuple[Any, tuple[str, ...]]:
        limit, offset = self.page(query, 30)
        phase = query.get("phase")
        if phase and phase not in LIFECYCLE_LABELS:
            raise ApiError(400, "INVALID_PHASE")
        # V51-RUN-08: the list read the newest 400 processes, so the 401st was on no page and `total` stayed at 400.
        order = "COALESCE(source_updated_at, last_changed_at) DESC, canonical_id"
        total = store.count_records("sejm_process")
        if phase:       # needs every cycle: one process at a time, the whole records need not fit in memory
            keys = store.db.execute("SELECT canonical_id FROM records WHERE record_type='sejm_process' ORDER BY " + order).fetchall()
            rows = (record for key in keys if (record := store.record(key[0])))
        else:           # only expand the visible page
            rows = store.records("sejm_process", order=order, limit=limit, offset=offset)
        items = []
        for row in rows:
            cycle = process_lifecycle(store, row, today=self.today())
            if phase and cycle["current_phase"] != phase:
                continue
            items.append({"process": brief(row), "number": row["payload"].get("number"),
                          **{k: cycle[k] for k in ("current_phase", "current_label", "current_state", "current_date", "governmental")},
                          "phases": [{k: p[k] for k in ("phase", "state", "date", "source_id")} for p in cycle["phases"]]})
        return ({"contract": LIFECYCLE_CONTRACT, "phases": [{"phase": k, "label": v} for k, v in LIFECYCLE_PHASES],
                 "total": len(items) if phase else total,
                 "items": items[offset:offset + limit] if phase else items},
                ("sejm-legislative-processes", "sejm-eli-legal-acts", "sejm-votings", GOVERNMENT_SOURCE))

    def sejm_mps(self, store: SourceStore, query: Mapping[str, str]) -> tuple[Any, tuple[str, ...]]:
        where, params = [], []
        if query.get("club"):
            where.append("json_extract(payload_json,'$.club')=?")
            params.append(query["club"][:40])
        rows = store.records("sejm_mp", where=" AND ".join(where), params=params,
                             order="json_extract(payload_json,'$.last_first_name')", limit=700)
        needle = self.needle(query)
        if needle:
            rows = [row for row in rows if matches(row["title"], needle)]
        clubs = [{"id": row["payload"]["id"], "name": row["title"], "members_count": row["payload"].get("members_count")}
                 for row in store.records("sejm_club", order="title", limit=60)]
        return ({"mps": [{**brief(row), **{key: row["payload"].get(key) for key in (
            "id", "name", "club", "active", "district_name", "voivodeship")}} for row in rows], "clubs": clubs},
                ("sejm-members",))

    def sejm_mp(self, store: SourceStore, query: Mapping[str, str], mp_id: str) -> tuple[Any, tuple[str, ...]]:
        limit, _offset = self.page(query, 60)
        term = self._term(store)
        record = store.record("sejm:%d:mp:%d" % (term, int(mp_id)))
        if record is None:
            raise ApiError(404, "NOT_FOUND")
        votes = []
        for row in store.db.execute(
                "SELECT v.vote,v.club,r.title,r.occurred_at,r.document_url,json_extract(r.payload_json,'$.voting_id') AS voting_id,"
                "json_extract(r.payload_json,'$.sitting') AS sitting,json_extract(r.payload_json,'$.voting_number') AS voting_number "
                "FROM voting_votes v JOIN records r ON r.canonical_id=v.canonical_id WHERE v.mp_id=? "
                "ORDER BY r.occurred_at DESC LIMIT ?", (int(mp_id), limit)):
            votes.append(dict(row))
        return ({"mp": full(record), "votes": votes,
                 "note": "Lista obejmuje tylko głosowania, dla których pobrano już głosy imienne."},
                ("sejm-members", "sejm-votings"))

    def sejm_interpellations(self, store: SourceStore, query: Mapping[str, str]) -> tuple[Any, tuple[str, ...]]:
        limit, offset = self.page(query)
        where, params = [], []
        if query.get("status"):
            if query["status"] not in ("ANSWERED", "PROLONGED", "AWAITING_REPLY", "UNKNOWN"):     # UNKNOWN: S2-196
                raise ApiError(400, "INVALID_STATUS")
            where.append("status=?")
            params.append(query["status"])
        clause = " AND ".join(where)
        order = "COALESCE(source_updated_at,last_changed_at) DESC, canonical_id"
        needle = self.needle(query)
        if needle:
            total, rows = self._find(store, "sejm_interpellation", clause, params, order, needle, ("title",), limit, offset)
        else:
            total = store.count_records("sejm_interpellation", where=clause, params=params)
            # Sort keys only, even for deep pages. IN does not retain the inner order.
            page = ("SELECT rowid FROM records WHERE record_type=?" + (" AND " + clause if clause else "")
                    + " ORDER BY " + order + " LIMIT ? OFFSET ?")
            rows = [store._record(row) for row in store.db.execute(
                "SELECT * FROM records WHERE rowid IN (" + page + ") ORDER BY " + order,
                ("sejm_interpellation", *params, limit, offset))]
        return ({"total": total, "limit": limit, "offset": offset, "interpellations": [
            {**brief(row), **{key: row["payload"].get(key) for key in ("number", "receipt_date", "to", "replies",
                                                                        "answer_delayed_days", "from_mp_ids", "lists_cut")}}
            for row in rows]}, ("sejm-interpellations",))

    # ----------------------------------------------------------------------- law

    def law_acts(self, store: SourceStore, query: Mapping[str, str]) -> tuple[Any, tuple[str, ...]]:
        limit, offset = self.page(query)
        where, params = [], []
        if query.get("publisher"):
            if query["publisher"] not in ("DU", "MP"):
                raise ApiError(400, "INVALID_PUBLISHER")
            where.append("json_extract(payload_json,'$.publisher')=?")
            params.append(query["publisher"])
        scope = query.get("scope", "published")
        today = self.today().isoformat()
        if scope == "published":
            order = "published_at DESC, json_extract(payload_json,'$.position') DESC"
        elif scope == "upcoming":
            where.append("effective_from>?")
            params.append(today)
            order = "effective_from, json_extract(payload_json,'$.position')"
        elif scope == "laws":
            where.append("json_extract(payload_json,'$.type')='Ustawa'")
            order = "published_at DESC, json_extract(payload_json,'$.position') DESC"
        else:
            raise ApiError(400, "INVALID_SCOPE")
        clause = " AND ".join(where)
        needle = self.needle(query)
        if needle:
            total, rows = self._find(store, "legal_act", clause, params, order, needle, ("title",), limit, offset)
        else:
            total = store.count_records("legal_act", where=clause, params=params)
            rows = store.records("legal_act", where=clause, params=params, order=order, limit=limit, offset=offset)
        return ({"total": total, "limit": limit, "offset": offset, "acts": [self._act_brief(row) for row in rows],
                 "filters": {"publisher": query.get("publisher"), "scope": scope, "q": query.get("q")}},
                ("sejm-eli-legal-acts",))

    @staticmethod
    def _act_brief(record: Mapping[str, Any]) -> dict[str, Any]:
        payload = record["payload"]
        return {**brief(record), **{key: payload.get(key) for key in (
            "eli", "display_address", "publisher", "type", "source_status", "in_force", "act_date", "promulgation_date",
            "entry_into_force", "repeal_date", "pdf_url", "comments", "released_by")}}

    def law_act(self, store: SourceStore, _query: Mapping[str, str], publisher: str, year: str, position: str) -> tuple[Any, tuple[str, ...]]:
        canonical = "eli:%s/%s/%d" % (publisher, year, int(position))
        record = store.record(canonical)
        if record is None:
            raise ApiError(404, "NOT_FOUND", "Tego aktu nie ma w pobranych danych.")
        related = []
        for link in store.links_from(canonical) + store.links_to(canonical):
            other_id = link["to_id"] if link["from_id"] == canonical else link["from_id"]
            other = store.record(other_id)
            related.append({"relation": link["relation"], "direction": "out" if link["from_id"] == canonical else "in",
                            "other_id": other_id, "other": brief(other) if other else None,
                            "status": link["status"], "evidence": link["evidence"]})
        return ({"act": full(record), "related": related, "revisions": len(store.record_history(canonical))},
                ("sejm-eli-legal-acts", "sejm-legislative-processes"))

    # ---------------------------------------------------------------- government

    def government_projects(self, store: SourceStore, query: Mapping[str, str]) -> tuple[Any, tuple[str, ...]]:
        limit, offset = self.page(query)
        where, params = [], []
        state = query.get("state")
        if state:
            if state not in GOVERNMENT_STATES:
                raise ApiError(400, "INVALID_STATE")
            where.append("status=?")
            params.append(GOVERNMENT_STATES[state])
        if query.get("kind"):
            where.append("json_extract(payload_json,'$.kind')=?")
            params.append(query["kind"][:120])
        clause = " AND ".join(where)
        order = "published_at DESC, canonical_id DESC"
        needle = self.needle(query)
        if needle:
            total, rows = self._find(store, "government_project", clause, params, order, needle,
                                     ("title", "json_extract(payload_json,'$.number')"), limit, offset)
        else:
            total = store.count_records("government_project", where=clause, params=params)
            rows = store.records("government_project", where=clause, params=params, order=order, limit=limit, offset=offset)
        kinds = [row[0] for row in store.db.execute(
            "SELECT DISTINCT json_extract(payload_json,'$.kind') FROM records WHERE record_type='government_project' "
            "AND json_extract(payload_json,'$.kind') IS NOT NULL ORDER BY 1")]
        return ({"total": total, "limit": limit, "offset": offset, "kinds": kinds,
                 "source_configured": GOVERNMENT_SOURCE in self.adapters,
                 "projects": [{**brief(row), **{key: row["payload"].get(key) for key in (
                     "number", "kind", "type", "responsible", "planned_adoption", "source_status")}} for row in rows],
                 "statement_nature": "INSTITUTION_DECLARATION"}, (GOVERNMENT_SOURCE,))

    def government_project(self, store: SourceStore, query: Mapping[str, str]) -> tuple[Any, tuple[str, ...]]:
        canonical_id = query.get("id", "")
        if not _ID.fullmatch(canonical_id) or not canonical_id.startswith("rm:agenda:"):
            raise ApiError(400, "INVALID_ID")
        record = store.record(canonical_id)
        if record is None:
            raise ApiError(404, "NOT_FOUND", "Nie ma takiego projektu w pobranych danych.")
        sejm = []
        for link in store.links_to(canonical_id) + store.links_from(canonical_id):
            other_id = link["from_id"] if link["to_id"] == canonical_id else link["to_id"]
            other = store.record(other_id)
            if other and other["record_type"] == "sejm_process":
                sejm.append({**brief(other), "evidence": link["evidence"], "link_status": link["status"]})
        return ({"project": full(record), "sejm": sejm, "revisions": len(store.record_history(canonical_id)),
                 "statement_nature": "INSTITUTION_DECLARATION"}, (GOVERNMENT_SOURCE, "sejm-legislative-processes"))

    # ------------------------------------------------------------------- economy

    def dates(self, series: Mapping[str, Any]) -> dict[str, Any]:
        """GI-I36: how the series' source dates its values (comparison.publication keywords)."""
        return comparison.series_dates(self.adapters.get(series["source_id"]), series.get("metadata"))

    def economy_series(self, store: SourceStore, query: Mapping[str, str]) -> tuple[Any, tuple[str, ...]]:
        source = query.get("source")
        if source and source not in self.adapters:
            raise ApiError(400, "UNKNOWN_SOURCE")
        needle = self.needle(query)
        result = []
        for series in store.series_list(source):
            if needle and not (matches(series["name"], needle) or matches(series["series_id"], needle)):
                continue
            latest = store.latest_observations(series["series_id"], 1)
            result.append({**_series(series), "latest": _observation(latest[0], self.dates(series)) if latest else None})
        return {"series": result}, tuple(sorted({item["source_id"] for item in result}))

    def economy_observations(self, store: SourceStore, query: Mapping[str, str]) -> tuple[Any, tuple[str, ...]]:
        series_id = query.get("id", "")
        if not _ID.fullmatch(series_id):
            raise ApiError(400, "INVALID_ID")
        series = store.series(series_id)
        if series is None:
            raise ApiError(404, "NOT_FOUND")
        try:
            limit = int(query.get("limit", 400))
        except ValueError as exc:
            raise ApiError(400, "INVALID_PAGING") from exc
        if not 1 <= limit <= 2000:
            raise ApiError(400, "INVALID_PAGING")
        since = self.day(query.get("since"), "since")
        revisions = query.get("revisions") == "1"
        rows = store.observations(series_id, since=since, limit=limit, include_superseded=revisions)
        dates = self.dates(series)
        return ({"series": _series(series), "observations": [_observation(row, dates) for row in rows],
                 "gaps_interpolated": False}, (series["source_id"],))

    def economy_poland(self, store: SourceStore, _query: Mapping[str, str]) -> tuple[Any, tuple[str, ...]]:
        cards = []
        sources = set()
        featured = list(FEATURED_SERIES) + [row[0] for row in store.db.execute(
            "SELECT series_id FROM series WHERE json_extract(metadata_json,'$.dashboard') IS NOT NULL "
            "ORDER BY json_extract(metadata_json,'$.dashboard')")]
        for series_id in featured:
            series = store.series(series_id)
            if series is None:
                continue
            sources.add(series["source_id"])
            numeric, latest = store.dashboard_points(series_id, limit=260 if series["frequency"] == "D" else 60)
            previous = numeric[-2] if len(numeric) > 1 else None
            change = unavailable = None
            if latest and previous:
                # A step between two consecutive published values of the same series; no annualisation.
                # Percent-type series change in p.p., base-100 indices in index points (gi-series-comparison/1).
                series_rule = comparison.rule(series["measure"], series["unit"])
                flags = (latest["status_flag"], previous["status_flag"])                                      # V51 R15 (H-1)
                unavailable = comparison.not_comparable(series_rule, latest["period"], previous["period"], *flags)   # GI-I41
                change = comparison.change(series_rule, latest["value_text"], previous["value_text"], latest["period"], previous["period"], *flags)
                if change is not None:
                    change.update({"previous_period": previous["period"], "previous_value": previous["value_text"]})
            cards.append({"series": _series(series), "latest": _observation(latest, self.dates(series)) if latest else None,
                          "change_from_previous": change, **({"change_unavailable_reason": unavailable} if unavailable else {}),
                          "points": [{"period": row["period"], "value": row["value"]} for row in numeric]})
        return {"cards": cards, "gaps_interpolated": False}, tuple(sorted(sources))


def _parse(text: str) -> datetime:
    return parse_utc(text)


def last_success_rejected(db: Any, state: Mapping[str, Any]) -> int | None:
    """Records the source answered with but GI refused, in the run behind last_success_at. PARTIAL alone does not tell them from
    records left for the next run, and a complete run may refuse some too. None = that run is not kept (retention removes an
    old PARTIAL run and may leave an older successful one: its number is about other data)."""
    run = db.execute("SELECT rejected FROM runs WHERE source_id=? AND finished_at=? AND status IN ('OK','OK_NO_CHANGE','PARTIAL') "
                     "ORDER BY rowid DESC LIMIT 1", (state.get("source_id"), state.get("last_success_at"))).fetchone()
    return run[0] if run else None


def _run(run: Mapping[str, Any]) -> dict[str, Any]:
    return {key: run[key] for key in (
        "run_id", "source_id", "trigger", "started_at", "finished_at", "status", "duration_ms", "requests",
        "bytes_fetched", "records_seen", "records_new", "records_revised", "records_unchanged", "observations_new",
        "observations_revised", "rejected", "error_code")}


def _series(series: Mapping[str, Any]) -> dict[str, Any]:
    item = {key: series[key] for key in (
        "series_id", "source_id", "name", "definition", "unit", "frequency", "geo", "seasonal_adjustment", "measure",
        "price_basis", "source_url", "rights_ref", "metadata", "last_fetched_at")}
    item["comparison"] = comparison.rule(series["measure"], series["unit"])
    return item


def _observation(row: Mapping[str, Any], dates: Mapping[str, Any] | None = None) -> dict[str, Any]:
    item = {key: row[key] for key in (
        "period", "period_start", "period_end", "value", "value_text", "status_flag", "published_at", "source_ref",
        "revision", "recorded_at", "is_current", "response_sha256")}
    item.update(comparison.publication(row, **(dates or {})))
    if row.get("run_id"):
        item["run_id"] = row["run_id"]
    return item
