"""SQLite store for real public-source data.

Layers are kept apart on purpose:

* fetch receipts  - what was requested, when, with which SHA-256 (no response bodies:
                    the reviewed rights decisions for these sources deny raw body storage),
* normalized data - records with full revision history, time series with revisions, links,
* journal         - runs, checkpoints, per-source state, leases, change feed, event log.

Public projections are computed by gi_sources.api from the normalized layer and
are never written back here.

Conventions follow the existing stores in this repository (STRICT tables, append-only
history guarded by triggers, synchronous=FULL, BEGIN IMMEDIATE for writers).
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping, Sequence

_SHA256 = re.compile(r"[0-9a-f]{64}")       # ASCII lowercase hex, as hashlib writes it

# GI-195: only these transport codes may accompany a gap. Never export error_detail.
_GAP_ERRORS = frozenset({"DNS_FAILURE", "DNS_TIMEOUT", "NETWORK_UNAVAILABLE", "TIMEOUT"})

SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL) STRICT;

CREATE TABLE fetch_receipts(
 fetch_id INTEGER PRIMARY KEY, run_id TEXT NOT NULL, source_id TEXT NOT NULL, url TEXT NOT NULL,
 requested_at TEXT NOT NULL, attempt INTEGER NOT NULL, status INTEGER, outcome TEXT NOT NULL,
 byte_length INTEGER NOT NULL, elapsed_ms INTEGER NOT NULL, response_sha256 TEXT,
 etag TEXT, last_modified TEXT
) STRICT;
CREATE INDEX fetch_receipts_source ON fetch_receipts(source_id, requested_at);
CREATE TRIGGER fetch_receipts_no_update BEFORE UPDATE ON fetch_receipts BEGIN SELECT RAISE(ABORT,'APPEND_ONLY'); END;

CREATE TABLE records(
 canonical_id TEXT PRIMARY KEY, record_type TEXT NOT NULL, source_id TEXT NOT NULL,
 source_record_id TEXT NOT NULL, title TEXT, document_url TEXT, api_url TEXT,
 occurred_at TEXT, published_at TEXT, source_updated_at TEXT, effective_from TEXT, effective_to TEXT,
 status TEXT, validation_status TEXT NOT NULL, revision INTEGER NOT NULL,
 content_sha256 TEXT NOT NULL, payload_json TEXT NOT NULL, response_sha256 TEXT NOT NULL,
 parser_version TEXT NOT NULL, rights_ref TEXT NOT NULL,
 first_fetched_at TEXT NOT NULL, last_fetched_at TEXT NOT NULL, last_changed_at TEXT NOT NULL,
 UNIQUE(source_id, record_type, source_record_id)
) STRICT;
CREATE INDEX records_type_time ON records(record_type, occurred_at);
CREATE INDEX records_type_published ON records(record_type, published_at);
CREATE INDEX records_changed ON records(last_changed_at);

CREATE TABLE record_revisions(
 canonical_id TEXT NOT NULL, revision INTEGER NOT NULL, content_sha256 TEXT NOT NULL,
 title TEXT, status TEXT, occurred_at TEXT, published_at TEXT, source_updated_at TEXT,
 effective_from TEXT, effective_to TEXT, payload_json TEXT NOT NULL, response_sha256 TEXT NOT NULL,
 parser_version TEXT NOT NULL, recorded_at TEXT NOT NULL, run_id TEXT NOT NULL,
 changed_fields_json TEXT NOT NULL,
 PRIMARY KEY(canonical_id, revision)
) STRICT;
CREATE TRIGGER record_revisions_no_update BEFORE UPDATE ON record_revisions BEGIN SELECT RAISE(ABORT,'APPEND_ONLY'); END;
CREATE TRIGGER record_revisions_no_delete BEFORE DELETE ON record_revisions BEGIN SELECT RAISE(ABORT,'APPEND_ONLY'); END;

CREATE TABLE voting_votes(
 canonical_id TEXT NOT NULL, mp_id INTEGER NOT NULL, mp_name TEXT NOT NULL, club TEXT, vote TEXT NOT NULL,
 PRIMARY KEY(canonical_id, mp_id)
) STRICT, WITHOUT ROWID;

CREATE TABLE links(
 from_id TEXT NOT NULL, relation TEXT NOT NULL, to_id TEXT NOT NULL, status TEXT NOT NULL,
 evidence_json TEXT NOT NULL, source_id TEXT NOT NULL, first_seen_at TEXT NOT NULL, last_seen_at TEXT NOT NULL,
 PRIMARY KEY(from_id, relation, to_id)
) STRICT, WITHOUT ROWID;
CREATE INDEX links_to ON links(to_id, relation);

CREATE TABLE series(
 series_id TEXT PRIMARY KEY, source_id TEXT NOT NULL, source_series_key TEXT NOT NULL,
 name TEXT NOT NULL, definition TEXT, unit TEXT NOT NULL, frequency TEXT NOT NULL, geo TEXT NOT NULL,
 seasonal_adjustment TEXT NOT NULL, measure TEXT NOT NULL, price_basis TEXT NOT NULL,
 source_url TEXT NOT NULL, rights_ref TEXT NOT NULL, metadata_json TEXT NOT NULL, parser_version TEXT NOT NULL,
 first_fetched_at TEXT NOT NULL, last_fetched_at TEXT NOT NULL,
 UNIQUE(source_id, source_series_key)
) STRICT;

CREATE TABLE observations(
 series_id TEXT NOT NULL REFERENCES series(series_id), period TEXT NOT NULL, revision INTEGER NOT NULL,
 period_start TEXT NOT NULL, period_end TEXT NOT NULL, value REAL, value_text TEXT NOT NULL,
 status_flag TEXT, published_at TEXT, source_ref TEXT, response_sha256 TEXT NOT NULL,
 recorded_at TEXT NOT NULL, run_id TEXT NOT NULL, is_current INTEGER NOT NULL CHECK(is_current IN (0,1)),
 PRIMARY KEY(series_id, period, revision)
) STRICT, WITHOUT ROWID;
CREATE INDEX observations_current ON observations(series_id, is_current, period_start);

CREATE TABLE changes(
 change_id INTEGER PRIMARY KEY, detected_at TEXT NOT NULL, run_id TEXT NOT NULL, source_id TEXT NOT NULL,
 kind TEXT NOT NULL, entity_kind TEXT NOT NULL, entity_id TEXT NOT NULL, record_type TEXT,
 title TEXT, detail_json TEXT NOT NULL
) STRICT;
CREATE INDEX changes_time ON changes(detected_at);
CREATE TRIGGER changes_no_update BEFORE UPDATE ON changes BEGIN SELECT RAISE(ABORT,'APPEND_ONLY'); END;

CREATE TABLE runs(
 run_id TEXT PRIMARY KEY, source_id TEXT NOT NULL, trigger TEXT NOT NULL, correlation_id TEXT NOT NULL,
 started_at TEXT NOT NULL, finished_at TEXT, status TEXT NOT NULL, duration_ms INTEGER,
 requests INTEGER NOT NULL DEFAULT 0, bytes_fetched INTEGER NOT NULL DEFAULT 0,
 records_seen INTEGER NOT NULL DEFAULT 0, records_new INTEGER NOT NULL DEFAULT 0,
 records_revised INTEGER NOT NULL DEFAULT 0, records_unchanged INTEGER NOT NULL DEFAULT 0,
 observations_new INTEGER NOT NULL DEFAULT 0, observations_revised INTEGER NOT NULL DEFAULT 0,
 rejected INTEGER NOT NULL DEFAULT 0, error_code TEXT, error_detail TEXT,
 app_version TEXT NOT NULL, parser_version TEXT NOT NULL, notes_json TEXT NOT NULL DEFAULT '{}'
) STRICT;
CREATE INDEX runs_source ON runs(source_id, started_at);

CREATE TABLE checkpoints(
 source_id TEXT NOT NULL, name TEXT NOT NULL, value_json TEXT NOT NULL, updated_at TEXT NOT NULL,
 PRIMARY KEY(source_id, name)
) STRICT, WITHOUT ROWID;

CREATE TABLE source_state(
 source_id TEXT PRIMARY KEY, enabled INTEGER NOT NULL CHECK(enabled IN (0,1)),
 interval_seconds INTEGER NOT NULL CHECK(interval_seconds>=60),
 last_attempt_at TEXT, last_success_at TEXT, last_status TEXT, last_run_id TEXT,
 consecutive_failures INTEGER NOT NULL DEFAULT 0, backoff_until TEXT, next_due_at TEXT,
 last_change_at TEXT
) STRICT;

CREATE TABLE leases(
 name TEXT PRIMARY KEY, holder TEXT NOT NULL, acquired_at TEXT NOT NULL, expires_at TEXT NOT NULL
) STRICT;

CREATE TABLE event_log(
 event_id TEXT PRIMARY KEY, occurred_at TEXT NOT NULL, log_class TEXT NOT NULL
   CHECK(log_class IN ('operational','audit','security')),
 component TEXT NOT NULL, action TEXT NOT NULL, status TEXT NOT NULL, correlation_id TEXT NOT NULL,
 subject TEXT, duration_ms INTEGER, error_code TEXT, app_version TEXT NOT NULL, detail_json TEXT NOT NULL
) STRICT;
CREATE INDEX event_log_time ON event_log(occurred_at);
CREATE TRIGGER event_log_no_update BEFORE UPDATE ON event_log BEGIN SELECT RAISE(ABORT,'APPEND_ONLY'); END;
"""

# GI-I38: when a source stopped stating a link. Not part of SCHEMA (user_version stays 1, a copy written before restores as
# before: an extra table); a writer adds it to every store it opens. A link without any period here is current from its
# first_seen_at (every link written before, or by a writer without this table). Once a source's complete record no longer
# states a link, that source's period is closed (valid_to); a link is current while any source's period is open, so a
# link still stated by an independent source stays. Periods are only added or closed, never deleted or moved.
LINK_PERIODS_SCHEMA = """
CREATE TABLE IF NOT EXISTS link_periods(
 from_id TEXT NOT NULL, relation TEXT NOT NULL, to_id TEXT NOT NULL, source_id TEXT NOT NULL,
 valid_from TEXT NOT NULL, valid_to TEXT, opened_run_id TEXT, closed_run_id TEXT, closed_basis_json TEXT,
 PRIMARY KEY(from_id, relation, to_id, source_id, valid_from)
) STRICT, WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS link_periods_to ON link_periods(to_id, relation);
CREATE TRIGGER IF NOT EXISTS link_periods_no_delete BEFORE DELETE ON link_periods BEGIN SELECT RAISE(ABORT,'APPEND_ONLY'); END;
CREATE TRIGGER IF NOT EXISTS link_periods_fixed BEFORE UPDATE ON link_periods
 WHEN NEW.from_id IS NOT OLD.from_id OR NEW.relation IS NOT OLD.relation OR NEW.to_id IS NOT OLD.to_id
  OR NEW.source_id IS NOT OLD.source_id OR NEW.valid_from IS NOT OLD.valid_from OR NEW.opened_run_id IS NOT OLD.opened_run_id
 BEGIN SELECT RAISE(ABORT,'APPEND_ONLY'); END;
"""

# V51-RUN-02 (GIA-02): checkpoint of sejm-proceedings, {day: {"at": UTC time of the last whole list of the day's committee
# sittings, "unread": [ids of its rows GI could not read], "doubt": time of the first answer that may mean "no sittings"}}.
# Written by adapters/sejm.py, read by still_listed. A store from before has none.
COMMITTEE_DAYS = "committee_days"

# 1 for a REVISED change (table changes AS c) recorded when GI read the source with another parser than before:
# the difference is then no evidence that the source changed the document.
# A revision is a reread when the record's previous reading came from another parser version. Since GI-ODCZYT-BEZ-ZMIAN the
# store says so in the change itself (detail.reread): a record read unchanged by the new parser keeps its last revision
# from the old one, so comparing the two revisions made the FIRST real change at the source after any parser update look
# like a reread — out of the edition as "zmiana sposobu odczytu w GI". Changes recorded before carry no flag: compared as before.
REREAD_SQL = ("(CASE WHEN c.kind='REVISED' THEN COALESCE(json_extract(c.detail_json,'$.reread'), "
              "EXISTS(SELECT 1 FROM record_revisions n JOIN record_revisions p "
              "ON p.canonical_id=n.canonical_id AND p.revision=n.revision-1 WHERE n.canonical_id=c.entity_id "
              "AND n.revision=json_extract(c.detail_json,'$.revision') AND n.parser_version<>p.parser_version)) ELSE 0 END)")

RUN_COUNTERS = ("requests", "bytes_fetched", "records_seen", "records_new", "records_revised",
                "records_unchanged", "observations_new", "observations_revised", "rejected")


def utc_text(moment: datetime) -> str:
    """Canonical UTC timestamp with second precision."""
    if moment.tzinfo is None:
        raise ValueError("aware datetime required")
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# GI-I43: a last success later than now by more than this is an inconsistent clock, not fresh data (the same tolerance as
# Sergio's GI status, SER-I07).
FUTURE_TOLERANCE_SECONDS = 60


def parse_utc(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


SQLITE_FILES = ("", "-wal", "-shm", "-journal")      # a database and the files SQLite keeps next to it


def replaces_database(target: str | Path, database: Path | None = None) -> bool:
    """V51 Astra R5: whether writing TARGET would destroy a SQLite database or one of its side files. That is DATABASE,
    also under another spelling, a symlink or a hard link, or any other existing one, for example a saved copy.
    DATABASE itself is never opened here: closing it would drop the POSIX locks this process may hold on it."""
    target = Path(target).resolve()
    store = None if database is None else Path(database).resolve()
    for suffix in SQLITE_FILES if store is not None else ():
        try:
            if target.samefile(str(store) + suffix):        # its own file under any other name, a hard link to -wal too
                return True
        except OSError:
            continue        # one of the two does not exist
    name = str(target)
    for suffix in SQLITE_FILES:
        if not name.lower().endswith(suffix):
            continue
        base = Path(name[:len(name) - len(suffix)])
        if base == store:
            return True
        try:
            if not base.is_file():
                continue
            if store is not None and store.is_file() and base.samefile(store):
                return True
            with base.open("rb") as stream:
                if stream.read(16) == b"SQLite format 3\0":
                    return True
        except PermissionError:
            return True     # os.replace needs no right to read what it replaces
        except OSError:
            continue        # not a readable file at all: the write itself will say why
    return False


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Record:
    """A normalized fact with provenance. Time roles are separate on purpose."""

    canonical_id: str
    record_type: str
    source_id: str
    source_record_id: str
    payload: Mapping[str, Any]
    response_sha256: str
    title: str | None = None
    document_url: str | None = None
    api_url: str | None = None
    occurred_at: str | None = None        # when the thing happened (e.g. a vote)
    published_at: str | None = None       # when the institution published it
    source_updated_at: str | None = None  # the source's own last-change marker
    effective_from: str | None = None     # start of legal/reference validity
    effective_to: str | None = None       # end of validity
    status: str | None = None
    validation_status: str = "VALID"


@dataclass(frozen=True)
class Series:
    series_id: str
    source_id: str
    source_series_key: str
    name: str
    unit: str
    frequency: str            # D, W, M, Q, A
    geo: str
    measure: str              # e.g. REFERENCE_RATE_MID, LEVEL, YOY_CHANGE_PCT, MOM_CHANGE_PCT, INDEX
    source_url: str
    definition: str | None = None
    seasonal_adjustment: str = "NOT_APPLICABLE"   # NSA, SA, SCA, NOT_APPLICABLE, UNKNOWN
    price_basis: str = "NOT_APPLICABLE"           # NOMINAL, REAL, NOT_APPLICABLE, UNKNOWN
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Observation:
    series_id: str
    period: str               # 2026-11-24, 2026-10, 2026-Q3, 2026
    period_start: str
    period_end: str
    value_text: str           # exact decimal text from the source; value is derived
    response_sha256: str
    published_at: str | None = None
    source_ref: str | None = None
    status_flag: str | None = None


FETCH_ID_HIGH_WATER = "fetch_receipts.high_water"   # GI-I32: highest fetch_id ever given out (meta)

_OBSERVATION_METADATA = ("period_start", "period_end", "published_at", "source_ref")


def _observation_metadata(current: Mapping[str, Any], observation: Observation) -> list[dict[str, Any]]:
    """GI-I27: what a re-read of the same number adds to (or corrects in) the kept version, field by field.
    The period bounds are always given by the source, so a different one is a correction. A publication date or a source
    document that was missing is filled in; a different document is a correction; a date counts only when it is earlier
    (the value was published before the date kept: a correction), while a later one is the dataset's refresh date and the
    value's first publication stays. A field the source no longer gives keeps the known value."""
    changed = []
    for name in _OBSERVATION_METADATA:
        before, after = current[name], getattr(observation, name)
        if after is None or after == before:
            continue
        if name == "published_at" and before is not None and str(after)[:10] >= str(before)[:10]:
            continue
        changed.append({"field": name, "before": before, "after": after})
    return changed


@dataclass(frozen=True)
class Link:
    from_id: str
    relation: str
    to_id: str
    evidence: Mapping[str, Any]
    status: str = "CONFIRMED_BY_IDENTIFIER"


class StoreError(RuntimeError):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(code)
        self.code, self.detail = code, detail      # detail: identifiers and field names only, for the run record


# BUSY, LOCKED, NOMEM, READONLY, INTERRUPT, IOERR, CORRUPT, FULL, CANTOPEN, PROTOCOL, NOTADB
STORE_FAILURES = frozenset({5, 6, 7, 8, 9, 10, 11, 13, 14, 15, 26})


def is_store_failure(error: sqlite3.Error) -> bool:
    """V51 Astra R5: the disk or the database file failed. False for a refused query (missing column, wrong parameters):
    that is a fault of this code and must stay visible as one."""
    return (getattr(error, "sqlite_errorcode", None) or 0) & 0xFF in STORE_FAILURES


# The traits that decide whether two values of a series can be compared (the app's APP-R3-01 list, gi_sources/store.py there).
COMPARABLE = ("unit", "frequency", "geo", "seasonal_adjustment", "measure", "price_basis")


class SourceStore:
    def __init__(self, path: str | Path, *, readonly: bool = False, data_nature: str = "REAL_PUBLIC_SOURCES") -> None:
        self.path = Path(path)
        self.readonly = readonly
        self._depth = 0
        self._owner = threading.get_ident()
        if readonly:
            if not self.path.is_file():
                raise StoreError("STORE_MISSING")
            self.db = sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=5, isolation_level=None)
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        # A store that cannot be opened (another schema version, refused data nature, damaged file) closes its
        # connection here: the read API opens one per request, and a connection left to the garbage collector keeps
        # the file handle (on Windows: blocks replacing the store file) after the 503 was already answered.
        try:
            self.db.row_factory = sqlite3.Row
            self.db.execute("PRAGMA foreign_keys=ON")
            if not readonly:
                self.db.execute("PRAGMA journal_mode=WAL")
                self.db.execute("PRAGMA synchronous=FULL")
                version = self.db.execute("PRAGMA user_version").fetchone()[0]
                if version == 0:
                    if data_nature not in ("REAL_PUBLIC_SOURCES", "TEST_FIXTURE"):
                        raise StoreError("DATA_NATURE_INVALID")
                    # The nature of a store is fixed at creation: fixture data can never pass for real data.
                    self.db.executescript(
                        "BEGIN IMMEDIATE;" + SCHEMA + "INSERT INTO meta VALUES('data_nature','%s');" % data_nature +
                        "PRAGMA user_version=%d;COMMIT;" % SCHEMA_VERSION)
                elif version != SCHEMA_VERSION:
                    raise StoreError("STORE_SCHEMA_UNSUPPORTED")
                if not self._has_link_periods():
                    # GI-I38, additive: one new table (with its index and triggers) in one transaction, nothing else
                    self.db.executescript("BEGIN IMMEDIATE;" + LINK_PERIODS_SCHEMA + "COMMIT;")
            elif self.db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
                raise StoreError("STORE_SCHEMA_UNSUPPORTED")
            # A read-only store written before GI-I38 has no periods: every link is current from its first_seen_at.
            self._link_periods = self._has_link_periods()
            # An older read-only snapshot may lack the optional reason. Never lose its visible gaps.
            self._state_query = self._STATE_AT
            if readonly and not any(col[1] == "error_code" for col in self.db.execute("PRAGMA table_info(runs)")):
                self._state_query = self._STATE_AT.replace("latest.error_code AS latest_error", "NULL AS latest_error")
        except BaseException:
            self.db.close()
            raise

    def _has_link_periods(self) -> bool:
        return self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='link_periods'").fetchone() is not None

    def close(self) -> None:
        self.db.close()

    def __enter__(self) -> "SourceStore":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    @contextmanager
    def unit(self) -> Iterator[None]:
        """One atomic unit of work. Nested units join the outer transaction."""
        if self._depth:
            if not self.db.in_transaction:  # po automatycznym rollbacku zapis byłby niezależny
                raise sqlite3.OperationalError("TRANSACTION_ABORTED")
            self._depth += 1
            try:
                yield
            finally:
                self._depth -= 1
            return
        self._depth = 1
        try:
            self.db.execute("BEGIN IMMEDIATE")   # w try: sygnał z czasu czekania na blokadę przychodzi tuż po BEGIN
            yield
            self.db.execute("COMMIT")
        except BaseException:
            if self.db.in_transaction:  # SQLITE_FULL może sam wycofać transakcję
                self.db.execute("ROLLBACK")
            raise
        finally:
            self._depth = 0

    # ------------------------------------------------------------------ journal

    def log_event(self, *, now: str, log_class: str, component: str, action: str, status: str,
                  correlation_id: str, subject: str | None = None, duration_ms: int | None = None,
                  error_code: str | None = None, app_version: str, detail: Mapping[str, Any] | None = None) -> str:
        event_id = uuid.uuid4().hex
        with self.unit():
            self.db.execute("INSERT INTO event_log VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                            (event_id, now, log_class, component, action, status, correlation_id, subject,
                             duration_ms, error_code, app_version, canonical_json(detail or {})))
        return event_id

    def ensure_source(self, source_id: str, interval_seconds: int, *, enabled: bool = True) -> None:
        with self.unit():
            self.db.execute("INSERT OR IGNORE INTO source_state(source_id,enabled,interval_seconds) VALUES(?,?,?)",
                            (source_id, int(enabled), interval_seconds))

    # V51 GI-068: last_success_at obejmuje PARTIAL (świeżość części danych); ostatni PEŁNY sukces (OK/OK_NO_CHANGE) jest
    # liczony z przebiegów, bez zmiany schematu magazynu, i podawany obok, żeby odbiorca nie brał PARTIAL za pełne pokrycie.
    _STATE = ("SELECT s.*, (SELECT MAX(r.finished_at) FROM runs r WHERE r.source_id=s.source_id "
              "AND r.status IN ('OK','OK_NO_CHANGE')) AS last_full_success_at, "
              # Seconds can tie on a manual retry. Keep the successful run's status even after a later failure. The order is
              # that of the store (rowid), not of the start times: a clock set back gives the later run an earlier start.
              "(SELECT r.status FROM runs r WHERE r.source_id=s.source_id AND r.finished_at=s.last_success_at "
              "AND r.status IN ('OK','OK_NO_CHANGE','PARTIAL') ORDER BY r.rowid DESC LIMIT 1) "
              "AS last_success_status FROM source_state s")

    def source_state(self, source_id: str) -> dict[str, Any] | None:
        row = self.db.execute(self._STATE + " WHERE s.source_id=?", (source_id,)).fetchone()
        return dict(row) if row else None

    def source_states(self) -> list[dict[str, Any]]:
        return [dict(row) for row in self.db.execute(self._STATE + " ORDER BY s.source_id")]

    # GI-I14: stan źródła na chwilę `at` (cutoff zamkniętego wydania) z przebiegów zakończonych do tej chwili — sukces
    # (z PARTIAL), pełny sukces, status ostatniego przebiegu i jego odroczenie. Późniejsza awaria ani późniejszy powrót
    # źródła nie zmieniają oceny wydania, a przebudowa tego samego wydania daje tę samą ocenę. Kolejność ostatniego
    # przebiegu jak w wykazie luk pakietu (Build-CloudGiPackage): finished_at malejąco, potem run_id.
    _STATE_AT = (
        "SELECT s.*, latest.run_id AS latest_run_id, latest.status AS latest_status, "
        "latest.notes_json AS latest_notes, latest.error_code AS latest_error, "
        "EXISTS(SELECT 1 FROM runs r WHERE r.source_id=s.source_id) AS has_runs, "
        "(SELECT MAX(r.finished_at) FROM runs r WHERE r.source_id=s.source_id AND r.finished_at<=:at "
        "AND r.status IN ('OK','OK_NO_CHANGE','PARTIAL')) AS run_success_at, "
        "(SELECT MAX(r.finished_at) FROM runs r WHERE r.source_id=s.source_id AND r.finished_at<=:at "
        "AND r.status IN ('OK','OK_NO_CHANGE')) AS full_success_at "
        "FROM source_state s LEFT JOIN runs latest ON latest.run_id=(SELECT r.run_id FROM runs r WHERE r.source_id=s.source_id "
        "AND r.finished_at<=:at ORDER BY r.finished_at DESC, r.run_id LIMIT 1)")

    @staticmethod
    def _state_at(row: sqlite3.Row, at: str) -> dict[str, Any]:
        stored = row["last_success_at"]
        # Zapisany ostatni sukces jest najpóźniejszym w ogóle: gdy nie jest późniejszy niż `at`, jest też ostatnim do `at`
        # (również gdy przebiegów do niego brak). Inaczej liczy się najpóźniejszy sukces z przebiegów do `at`.
        success = stored if stored and stored <= at else row["run_success_at"]
        if row["latest_run_id"] is not None:
            status = row["latest_status"]
            # Starsze przebiegi nie zapisywały odroczenia. Nie przypisuj im harmonogramu późniejszej próby.
            backoff = row["backoff_until"] if row["last_run_id"] == row["latest_run_id"] else None
            if status.startswith("FAILED"):
                try:
                    notes = json.loads(row["latest_notes"])
                except ValueError:
                    notes = {}
                if isinstance(notes, dict) and isinstance(notes.get("backoff_until"), str):
                    released = notes.get("backoff_released_at")
                    backoff = None if isinstance(released, str) and released <= at else notes["backoff_until"]
        elif not row["has_runs"]:
            # Stan bez historii przebiegów: zapisany status tylko wtedy, gdy nie pochodzi z chwili po `at`.
            anchor = row["last_attempt_at"] or stored
            known = anchor is None or anchor <= at
            status, backoff = (row["last_status"], row["backoff_until"]) if known else (None, None)
        else:
            status, backoff = None, None                 # są przebiegi, ale żaden nie zakończył się do `at`
        # Take the cause from the same completed run as its status, never from a later attempt.
        code = row["latest_error"]
        return {"source_id": row["source_id"], "enabled": row["enabled"], "interval_seconds": row["interval_seconds"],
                **({"error_code": code} if status == "FAILED_SOURCE_UNAVAILABLE" and code in _GAP_ERRORS else {}),
                "last_success_at": success, "last_full_success_at": row["full_success_at"], "last_status": status,
                "backoff_until": backoff, "last_run_id": row["latest_run_id"], "as_of": at}

    def source_state_at(self, source_id: str, at: str) -> dict[str, Any] | None:
        row = self.db.execute(self._state_query + " WHERE s.source_id=:source_id", {"at": at, "source_id": source_id}).fetchone()
        return self._state_at(row, at) if row else None

    def source_states_at(self, at: str) -> list[dict[str, Any]]:
        return [self._state_at(row, at) for row in self.db.execute(self._state_query + " ORDER BY s.source_id", {"at": at})]

    def configure_source(self, source_id: str, *, enabled: bool | None = None, interval_seconds: int | None = None) -> None:
        with self.unit():
            if enabled is not None:
                self.db.execute("UPDATE source_state SET enabled=? WHERE source_id=?", (int(enabled), source_id))
            if interval_seconds is not None:
                if interval_seconds < 60:
                    raise StoreError("INTERVAL_TOO_SHORT")
                self.db.execute("UPDATE source_state SET interval_seconds=? WHERE source_id=?", (interval_seconds, source_id))

    def acquire_lease(self, name: str, holder: str, now: datetime, ttl_seconds: int) -> bool:
        """Single-activation guard. An expired lease may be taken over, and so may one dated later than now by more than
        FUTURE_TOLERANCE_SECONDS: its holder's clock ran ahead, so a dead holder would keep everybody out until that date
        (a working one stamps it anew: RunContext._keep_lease)."""
        stamp, latest = utc_text(now), utc_text(now + timedelta(seconds=FUTURE_TOLERANCE_SECONDS))
        with self.unit():
            row = self.db.execute("SELECT holder,acquired_at,expires_at FROM leases WHERE name=?", (name,)).fetchone()
            if row and row["holder"] != holder and row["expires_at"] > stamp and row["acquired_at"] <= latest:
                return False
            self.db.execute("INSERT OR REPLACE INTO leases VALUES(?,?,?,?)",
                            (name, holder, stamp, utc_text(now + timedelta(seconds=ttl_seconds))))
        return True

    def release_lease(self, name: str, holder: str) -> None:
        with self.unit():
            self.db.execute("DELETE FROM leases WHERE name=? AND holder=?", (name, holder))

    def lease(self, name: str) -> dict[str, Any] | None:
        row = self.db.execute("SELECT * FROM leases WHERE name=?", (name,)).fetchone()
        return dict(row) if row else None

    def start_run(self, *, run_id: str, source_id: str, trigger: str, correlation_id: str, now: str,
                  app_version: str, parser_version: str) -> None:
        with self.unit():
            # GI-I09: a run left RUNNING by an interrupted process is closed here, and its end reaches the journal in the
            # same transaction — once, with the status the runs table gets (the journal had no end for such runs).
            # GI-I13: the run that ended without its OBSERVATION_NEW entries (interrupted, or its own write of them failed:
            # series_changes_pending) gets them here, in this transaction, from the observations it stored.
            for old in self.db.execute("SELECT run_id, trigger, correlation_id FROM runs WHERE source_id=? AND status='RUNNING'",
                                       (source_id,)).fetchall():
                self.db.execute("UPDATE runs SET status='INTERRUPTED',finished_at=?,error_code='INTERRUPTED' WHERE run_id=?",
                                (now, old["run_id"]))
                recovered = self.add_series_changes(run_id=old["run_id"], source_id=source_id, now=now)
                detail = {"run_id": old["run_id"], "trigger": old["trigger"], "closed_by_run_id": run_id}
                if recovered:
                    detail["series_changes_recovered"] = recovered
                self.log_event(now=now, log_class="operational", component="gi.sources", action="source.run.finished",
                               status="INTERRUPTED", correlation_id=old["correlation_id"] or old["run_id"], subject=source_id,
                               error_code="INTERRUPTED", app_version=app_version, detail=detail)
            previous = self.db.execute("SELECT run_id, correlation_id, notes_json FROM runs WHERE source_id=? "
                                       "ORDER BY started_at DESC, rowid DESC LIMIT 1", (source_id,)).fetchone()
            if previous is not None and json.loads(previous["notes_json"] or "{}").get("series_changes_pending"):
                recovered = self.add_series_changes(run_id=previous["run_id"], source_id=source_id, now=now)
                self.log_event(now=now, log_class="operational", component="gi.sources",
                               action="source.run.series_changes_recovered", status="RECOVERED",
                               correlation_id=previous["correlation_id"] or previous["run_id"], subject=source_id,
                               app_version=app_version,
                               detail={"run_id": previous["run_id"], "recovered_by_run_id": run_id, "series": recovered})
            self.db.execute("INSERT INTO runs(run_id,source_id,trigger,correlation_id,started_at,status,app_version,parser_version) "
                            "VALUES(?,?,?,?,?,'RUNNING',?,?)",
                            (run_id, source_id, trigger, correlation_id, now, app_version, parser_version))
            self.db.execute("UPDATE source_state SET last_attempt_at=?,last_run_id=? WHERE source_id=?", (now, run_id, source_id))

    def finish_run(self, run_id: str, *, now: str, status: str, duration_ms: int, counters: Mapping[str, int],
                   error_code: str | None, error_detail: str | None, notes: Mapping[str, Any]) -> None:
        values = [counters.get(name, 0) for name in RUN_COUNTERS]
        with self.unit():
            self.db.execute(
                "UPDATE runs SET finished_at=?,status=?,duration_ms=?," + ",".join(name + "=?" for name in RUN_COUNTERS) +
                ",error_code=?,error_detail=?,notes_json=? WHERE run_id=?",
                (now, status, duration_ms, *values, error_code, error_detail, canonical_json(notes), run_id))

    def update_state_after_run(self, source_id: str, *, status: str, now: str, success: bool, changed: bool,
                               next_due_at: str, backoff_until: str | None) -> None:
        with self.unit():
            if success:
                self.db.execute(
                    "UPDATE source_state SET last_status=?,last_success_at=?,consecutive_failures=0,backoff_until=NULL,"
                    "next_due_at=?,last_change_at=CASE WHEN ? THEN ? ELSE last_change_at END WHERE source_id=?",
                    (status, now, next_due_at, int(changed), now, source_id))
            else:
                self.db.execute(
                    "UPDATE source_state SET last_status=?,consecutive_failures=consecutive_failures+1,backoff_until=?,"
                    "next_due_at=? WHERE source_id=?", (status, backoff_until, next_due_at, source_id))
                if backoff_until:
                    self.db.execute(
                        "UPDATE runs SET notes_json=json_set(notes_json,'$.backoff_until',?) "
                        "WHERE run_id=(SELECT last_run_id FROM source_state WHERE source_id=?) "
                        "AND source_id=? AND finished_at=? AND status=?",
                        (backoff_until, source_id, source_id, now, status))

    def release_backoff(self, source_id: str, *, expected_backoff_until: str, now: str) -> bool:
        """Make a source in failure backoff due now. Only while its state is still the one read (same backoff_until, a
        failure streak): a run that finished meanwhile wins. consecutive_failures stays, so a further failure continues
        the backoff sequence instead of starting it over."""
        with self.unit():
            cursor = self.db.execute("UPDATE source_state SET backoff_until=NULL,next_due_at=? WHERE source_id=? "
                                     "AND backoff_until=? AND consecutive_failures>0", (now, source_id, expected_backoff_until))
            if cursor.rowcount == 1:
                # Ostatnia rozpoczęta próba może jeszcze trwać. Zwolnienie dotyczy tej, która ustaliła harmonogram.
                origin = self.schedule_set_by(source_id)
                if origin and origin["status"].startswith("FAILED"):
                    self.db.execute(
                        "UPDATE runs SET notes_json=json_set(notes_json,'$.backoff_until',?,'$.backoff_released_at',?) "
                        "WHERE rowid=? AND json_valid(notes_json)", (expected_backoff_until, now, origin["position"]))
        return cursor.rowcount == 1

    def event_since(self, action: str, subject: str, since: str, *, status: str | None = None) -> bool:
        """Whether the journal has `action` for `subject` after `since` (UTC text)."""
        sql = "SELECT 1 FROM event_log WHERE action=? AND subject=? AND occurred_at>?"
        params: list[Any] = [action, subject, since]
        if status is not None:
            sql += " AND status=?"
            params.append(status)
        return self.db.execute(sql + " LIMIT 1", params).fetchone() is not None

    def runs(self, source_id: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        if source_id:
            rows = self.db.execute("SELECT * FROM runs WHERE source_id=? ORDER BY started_at DESC,rowid DESC LIMIT ?", (source_id, limit))
        else:
            rows = self.db.execute("SELECT * FROM runs ORDER BY started_at DESC,rowid DESC LIMIT ?", (limit,))
        return [dict(row) for row in rows]

    def checkpoint(self, source_id: str, name: str, default: Any = None) -> Any:
        row = self.db.execute("SELECT value_json FROM checkpoints WHERE source_id=? AND name=?", (source_id, name)).fetchone()
        return json.loads(row["value_json"]) if row else default

    def set_checkpoint(self, source_id: str, name: str, value: Any, now: str) -> None:
        with self.unit():
            self.db.execute("INSERT OR REPLACE INTO checkpoints VALUES(?,?,?,?)", (source_id, name, canonical_json(value), now))

    def record_fetch(self, *, run_id: str, source_id: str, url: str, requested_at: str, attempt: int,
                     status: int | None, outcome: str, byte_length: int, elapsed_ms: int,
                     response_sha256: str | None, etag: str | None, last_modified: str | None) -> None:
        with self.unit():
            # GI-I32: an explicit key above every key ever given out. SQLite reuses the highest rowid once its row is deleted,
            # and retention archives old receipts; a new receipt under an archived key would make restoring that archive a
            # conflict. Retention records the highest key it archived in meta (FETCH_ID_HIGH_WATER).
            self.db.execute(
                "INSERT INTO fetch_receipts(fetch_id,run_id,source_id,url,requested_at,attempt,status,outcome,byte_length,"
                "elapsed_ms,response_sha256,etag,last_modified) VALUES(MAX(COALESCE((SELECT MAX(fetch_id) FROM fetch_receipts),0),"
                "COALESCE((SELECT CAST(value AS INTEGER) FROM meta WHERE key=?),0))+1,?,?,?,?,?,?,?,?,?,?,?,?)",
                (FETCH_ID_HIGH_WATER, run_id, source_id, url, requested_at, attempt, status, outcome, byte_length, elapsed_ms,
                 response_sha256, etag, last_modified))

    def receipt_bound(self, source_id: str, response_sha256: Any, until: str) -> bool:
        """GI-057: the digest names a response this source's own fetch receipt recorded no later than `until`."""
        if not isinstance(response_sha256, str) or not _SHA256.fullmatch(response_sha256):
            return False
        # Newest first: the digest asked about is almost always a recent one. The answer (is there any) does not depend on
        # the order, but from the oldest end the index is read through the source's whole history for every event.
        return self.db.execute("SELECT 1 FROM fetch_receipts WHERE source_id=? AND response_sha256=? AND requested_at<=? "
                               "ORDER BY requested_at DESC LIMIT 1", (source_id, response_sha256, until)).fetchone() is not None

    def schedule_set_by(self, source_id: str) -> dict[str, Any] | None:
        """The run whose end set next_due_at and backoff_until: the last finished one in the order of writing, whatever its
        dates say. An interrupted run sets neither."""
        row = self.db.execute("SELECT rowid AS position, finished_at, status, notes_json FROM runs WHERE source_id=? "
                              "AND status NOT IN ('RUNNING','INTERRUPTED') ORDER BY rowid DESC LIMIT 1", (source_id,)).fetchone()
        return dict(row) if row else None

    def first_start_after(self, position: int, until: str) -> str | None:
        """The earliest start, dated by `until`, among the runs of all sources written after the one at `position`."""
        return self.db.execute("SELECT MIN(started_at) FROM runs WHERE rowid>? AND started_at<=?", (position, until)).fetchone()[0]

    def requests_since(self, source_id: str, since: str, until: str) -> int:
        return self.db.execute("SELECT COUNT(*) FROM fetch_receipts WHERE source_id=? AND requested_at BETWEEN ? AND ?",
                               (source_id, since, until)).fetchone()[0]

    def add_change(self, *, now: str, run_id: str, source_id: str, kind: str, entity_kind: str, entity_id: str,
                   record_type: str | None, title: str | None, detail: Mapping[str, Any]) -> None:
        self.db.execute(
            "INSERT INTO changes(detected_at,run_id,source_id,kind,entity_kind,entity_id,record_type,title,detail_json) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (now, run_id, source_id, kind, entity_kind, entity_id, record_type, title, canonical_json(detail)))

    def add_series_changes(self, *, run_id: str, source_id: str, now: str, series_ids: Iterable[str] | None = None) -> int:
        """GI-I13: one OBSERVATION_NEW entry per series that run `run_id` gave new observations, derived from what the store
        holds (revision 1 rows of that run), never from memory: an observation rolled back with its unit gets no entry, and
        one committed before an interruption or a failure gets one when the run ends or, at the latest, when the next run
        of the source starts. Idempotent: a series that already has the run's entry is skipped. `series_ids` limits the
        look-up to the series the run reported (the run's own end); without it every series of the source is read (the
        recovery of an interrupted run). Returns the number of entries written."""
        if series_ids is None:
            candidates = [row[0] for row in self.db.execute("SELECT series_id FROM series WHERE source_id=? ORDER BY series_id",
                                                            (source_id,))]
        else:
            candidates = sorted(set(series_ids))
        if not candidates:
            return 0
        # no bound on detected_at: an entry written under a clock that went back is still found
        done = {row[0] for row in self.db.execute(
            "SELECT entity_id FROM changes WHERE run_id=? AND kind='OBSERVATION_NEW'", (run_id,))}
        written = 0
        with self.unit():
            for series_id in candidates:
                if series_id in done:
                    continue
                newest = self.db.execute(
                    "SELECT period_start, value_text FROM observations WHERE series_id=? AND run_id=? AND revision=1 "
                    "ORDER BY period_start DESC, period DESC LIMIT 1", (series_id, run_id)).fetchone()
                if newest is None:
                    continue
                self.add_change(now=now, run_id=run_id, source_id=source_id, kind="OBSERVATION_NEW", entity_kind="series",
                                entity_id=series_id, record_type=None, title=None,
                                detail={"period_start": newest[0], "value": newest[1]})
                written += 1
        return written

    # --------------------------------------------------------------- normalized

    @staticmethod
    def _content(record: Record) -> tuple[str, str]:
        payload = canonical_json(record.payload)
        content = canonical_json({
            "title": record.title, "status": record.status, "document_url": record.document_url,
            "occurred_at": record.occurred_at, "published_at": record.published_at,
            "effective_from": record.effective_from, "effective_to": record.effective_to,
            "validation_status": record.validation_status, "payload": json.loads(payload)})
        return payload, sha256_text(content)

    @staticmethod
    def _changed_fields(before: sqlite3.Row, record: Record, payload: str) -> list[dict[str, Any]]:
        changed: list[dict[str, Any]] = []

        def clip(value: Any) -> Any:
            if isinstance(value, str) and len(value) > 200:
                return value[:197] + "..."
            if isinstance(value, (list, dict)):
                text = canonical_json(value)
                return text if len(text) <= 200 else text[:197] + "..."
            return value

        for name in ("title", "status", "document_url", "occurred_at", "published_at", "effective_from",
                     "effective_to", "validation_status"):
            if before[name] != getattr(record, name):
                changed.append({"field": name, "before": clip(before[name]), "after": clip(getattr(record, name))})
        old = json.loads(before["payload_json"])
        new = json.loads(payload)
        for key in sorted(set(old) | set(new)):
            if old.get(key) != new.get(key):
                changed.append({"field": "payload." + key, "before": clip(old.get(key)), "after": clip(new.get(key))})
        return changed

    @staticmethod
    def _stamp_older(before: sqlite3.Row, record: Record, parser_version: str, now: str) -> bool:
        """V51 R36: the source states an earlier last change than the kept version, read by the same reader. A kept stamp
        that is still in the future is the source's mistake and does not outrank its correction."""
        if not before["source_updated_at"] or not record.source_updated_at or before["parser_version"] != parser_version:
            return False
        try:
            kept = parse_utc(before["source_updated_at"])
            return parse_utc(record.source_updated_at) < kept <= parse_utc(now) + timedelta(hours=1)
        except ValueError:
            return False

    def _older_version(self, before: sqlite3.Row, record: Record, parser_version: str, content_sha: str, now: str) -> bool:
        """V51 R36: a stale copy at the source — an earlier last change and content GI already kept as an earlier revision.
        New content with an earlier stamp (e.g. two changes inside the repeated hour of the autumn clock change, read from
        Warsaw wall time) is still a revision."""
        return self._stamp_older(before, record, parser_version, now) and self.db.execute(
            "SELECT 1 FROM record_revisions WHERE canonical_id=? AND content_sha256=? AND revision<?",
            (record.canonical_id, content_sha, before["revision"])).fetchone() is not None

    def put_record(self, record: Record, *, run_id: str, now: str, parser_version: str, rights_ref: str) -> str:
        """Idempotent upsert. Returns NEW, REVISED, UNCHANGED or OLDER_VERSION (a stale copy at the source: an earlier stamp and
        the content of an earlier revision; nothing changes); earlier revisions are preserved."""
        payload, content_sha = self._content(record)
        with self.unit():
            before = self.db.execute("SELECT * FROM records WHERE canonical_id=?", (record.canonical_id,)).fetchone()
            if before is None:
                clash = self.db.execute(
                    "SELECT canonical_id FROM records WHERE source_id=? AND record_type=? AND source_record_id=?",
                    (record.source_id, record.record_type, record.source_record_id)).fetchone()
                if clash:
                    raise StoreError("CANONICAL_ID_CONFLICT")
                self.db.execute(
                    "INSERT INTO records VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,?,?,?,?,?,?,?,?)",
                    (record.canonical_id, record.record_type, record.source_id, record.source_record_id, record.title,
                     record.document_url, record.api_url, record.occurred_at, record.published_at,
                     record.source_updated_at, record.effective_from, record.effective_to, record.status,
                     record.validation_status, content_sha, payload, record.response_sha256, parser_version,
                     rights_ref, now, now, now))
                self._revision(record, 1, content_sha, payload, parser_version, now, run_id, [])
                self.add_change(now=now, run_id=run_id, source_id=record.source_id, kind="NEW", entity_kind="record",
                                entity_id=record.canonical_id, record_type=record.record_type, title=record.title,
                                detail={"status": record.status})
                return "NEW"
            if before["source_id"] != record.source_id or before["record_type"] != record.record_type:
                raise StoreError("CANONICAL_ID_CONFLICT")
            if before["content_sha256"] == content_sha:
                # parser_version = the reader that last read the record (identical content): a later change is then the
                # source's own, not a reread (REREAD_SQL, detail.reread).
                self.db.execute(
                    "UPDATE records SET last_fetched_at=?,source_updated_at=COALESCE(?,source_updated_at),api_url=?,"
                    "parser_version=? WHERE canonical_id=?",
                    (now, before["source_updated_at"] if self._stamp_older(before, record, parser_version, now)
                     else record.source_updated_at,
                     record.api_url, parser_version, record.canonical_id))
                return "UNCHANGED"
            if self._older_version(before, record, parser_version, content_sha, now):
                # V51 R36: odpowiedź z nieaktualnej kopii u źródła (wcześniejsza chwila zmiany, treść jednej z dawnych rewizji,
                # ten sam czytnik) nie cofa rekordu i nie jest korektą; następny aktualny odczyt jest UNCHANGED. Liczona jak bez
                # zmian (RunContext).
                return "OLDER_VERSION"
            changed = self._changed_fields(before, record, payload)
            revision = before["revision"] + 1
            self.db.execute(
                "UPDATE records SET title=?,document_url=?,api_url=?,occurred_at=?,published_at=?,source_updated_at=?,"
                "effective_from=?,effective_to=?,status=?,validation_status=?,revision=?,content_sha256=?,payload_json=?,"
                "response_sha256=?,parser_version=?,rights_ref=?,last_fetched_at=?,last_changed_at=? WHERE canonical_id=?",
                (record.title, record.document_url, record.api_url, record.occurred_at, record.published_at,
                 record.source_updated_at, record.effective_from, record.effective_to, record.status,
                 record.validation_status, revision, content_sha, payload, record.response_sha256, parser_version,
                 rights_ref, now, now, record.canonical_id))
            self._revision(record, revision, content_sha, payload, parser_version, now, run_id, changed)
            self.add_change(now=now, run_id=run_id, source_id=record.source_id, kind="REVISED", entity_kind="record",
                            entity_id=record.canonical_id, record_type=record.record_type, title=record.title,
                            detail={"revision": revision, "changed": changed[:12],
                                    "reread": before["parser_version"] != parser_version})
            return "REVISED"

    def _revision(self, record: Record, revision: int, content_sha: str, payload: str, parser_version: str,
                  now: str, run_id: str, changed: Sequence[Mapping[str, Any]]) -> None:
        self.db.execute(
            "INSERT INTO record_revisions VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (record.canonical_id, revision, content_sha, record.title, record.status, record.occurred_at,
             record.published_at, record.source_updated_at, record.effective_from, record.effective_to, payload,
             record.response_sha256, parser_version, now, run_id, canonical_json(list(changed))))

    def replace_votes(self, canonical_id: str, votes: Sequence[tuple[int, str, str | None, str]]) -> None:
        with self.unit():
            self.db.execute("DELETE FROM voting_votes WHERE canonical_id=?", (canonical_id,))
            self.db.executemany("INSERT INTO voting_votes VALUES(?,?,?,?,?)",
                                [(canonical_id, mp_id, name, club, vote) for mp_id, name, club, vote in votes])

    def put_link(self, link: Link, *, source_id: str, now: str, run_id: str | None = None) -> None:
        key = (link.from_id, link.relation, link.to_id)
        with self.unit():
            known = self.db.execute("SELECT source_id, first_seen_at FROM links WHERE from_id=? AND relation=? AND to_id=?",
                                    key).fetchone()
            self.db.execute(
                "INSERT INTO links VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(from_id,relation,to_id) DO UPDATE SET "
                "status=excluded.status,evidence_json=excluded.evidence_json,last_seen_at=excluded.last_seen_at",
                (link.from_id, link.relation, link.to_id, link.status, canonical_json(link.evidence), source_id, now, now))
            if known is not None and self._link_periods:
                self._state_link(key, known, source_id, now, run_id)

    def _state_link(self, key: tuple[str, str, str], known: sqlite3.Row, source_id: str, now: str, run_id: str | None) -> None:
        """GI-I38: `source_id` states the known link `key` (again). Without periods the link's first source states it
        from first_seen_at; another source gets its own period (the first one's is written out first), so a later
        retraction by either leaves the other's. A source whose period was closed opens a new one: the gap stays in the
        history, except a retraction of this very second, which is undone."""
        periods = self.db.execute("SELECT source_id, valid_from, valid_to FROM link_periods WHERE from_id=? AND relation=? "
                                  "AND to_id=?", key).fetchall()
        insert = ("INSERT INTO link_periods(from_id,relation,to_id,source_id,valid_from,valid_to,opened_run_id) "
                  "VALUES(?,?,?,?,?,NULL,?)")
        if not periods:
            if known["source_id"] == source_id:
                return
            self.db.execute(insert, (*key, known["source_id"], known["first_seen_at"], None))
            self.db.execute(insert, (*key, source_id, now, run_id))
            return
        own = [period for period in periods if period["source_id"] == source_id]
        if any(period["valid_to"] is None for period in own):
            return
        if any(period["valid_to"] == now for period in own):
            self.db.execute("UPDATE link_periods SET valid_to=NULL, closed_run_id=NULL, closed_basis_json=NULL WHERE from_id=? "
                            "AND relation=? AND to_id=? AND source_id=? AND valid_to=?", (*key, source_id, now))
            return
        self.db.execute(insert + " ON CONFLICT(from_id,relation,to_id,source_id,valid_from) DO UPDATE SET valid_to=NULL, "
                        "closed_run_id=NULL, closed_basis_json=NULL",
                        (*key, source_id, now, run_id))

    def _close_period(self, key: tuple[str, str, str], source_id: str, now: str, run_id: str, basis_json: str) -> None:
        self.db.execute("UPDATE link_periods SET valid_to=?, closed_run_id=?, closed_basis_json=? WHERE from_id=? "
                        "AND relation=? AND to_id=? AND source_id=? AND valid_to IS NULL",
                        (now, run_id, basis_json, *key, source_id))

    def retract_links(self, source_id: str, *, anchor: str, side: str, relation: str, keep: set[str] | frozenset[str],
                      now: str, run_id: str, basis: Mapping[str, Any] | None = None,
                      stated_by: Callable[[str], str | None] | None = None) -> int:
        """GI-I38: a complete record of `source_id` states every `relation` link at `anchor` (side "from": links from
        it, "to": links to it); the other ends are `keep`. A link the source stated before and not any more is retracted
        for this source (its period closes at `now`). Links of other sources are untouched; the row in `links` stays
        (history). Call it only with a record that states the relation in full: an absent or cut list is no retraction.
        A link without periods names only its first source, though another one may have stated it before the table
        existed: `stated_by(other end)` gives that other source (or None), whose statement is then written out first.
        Returns the number of retracted links."""
        if side not in ("from", "to"):
            raise ValueError("side must be 'from' or 'to'")
        if not self._link_periods:
            raise StoreError("READ_ONLY")
        column, other = ("from_id", "to_id") if side == "from" else ("to_id", "from_id")
        basis_json = canonical_json(dict(basis or {}))
        retracted = 0
        with self.unit():
            for row in self.db.execute("SELECT from_id, to_id, source_id, first_seen_at FROM links WHERE %s=? AND relation=?"
                                       % column, (anchor, relation)).fetchall():
                if row[other] in keep:
                    continue
                key = (row["from_id"], relation, row["to_id"])
                periods = self.db.execute("SELECT source_id, valid_to FROM link_periods WHERE from_id=? AND relation=? "
                                          "AND to_id=?", key).fetchall()
                if not periods:
                    if row["source_id"] != source_id:
                        continue
                    also = stated_by(row[other]) if stated_by is not None else None
                    if also is not None and also != source_id:
                        self._state_link(key, row, also, now, run_id)
                        self._close_period(key, source_id, now, run_id, basis_json)
                        retracted += 1
                        continue
                    self.db.execute("INSERT INTO link_periods VALUES(?,?,?,?,?,?,?,?,?)",
                                    (*key, source_id, row["first_seen_at"], now, None, run_id, basis_json))
                elif any(period["source_id"] == source_id and period["valid_to"] is None for period in periods):
                    self._close_period(key, source_id, now, run_id, basis_json)
                else:
                    continue
                retracted += 1
        return retracted

    def link_valid_clause(self, alias: str = "links", at: str | None = None) -> tuple[str, tuple[str, ...]]:
        """GI-I38: SQL condition (and its parameters) for a row `alias` of links: current (at=None), or known to GI and
        stated by a source at the moment `at` (a past edition sees the links as they were then)."""
        if not self._link_periods:
            return ("%s.first_seen_at<=?" % alias, (at,)) if at else ("1", ())
        same = "p.from_id={0}.from_id AND p.relation={0}.relation AND p.to_id={0}.to_id".format(alias)
        if at is None:
            return ("(NOT EXISTS(SELECT 1 FROM link_periods p WHERE {0}) OR "
                    "EXISTS(SELECT 1 FROM link_periods p WHERE {0} AND p.valid_to IS NULL))".format(same), ())
        return ("{1}.first_seen_at<=? AND (NOT EXISTS(SELECT 1 FROM link_periods p WHERE {0}) OR "
                "EXISTS(SELECT 1 FROM link_periods p WHERE {0} AND p.valid_from<=? AND (p.valid_to IS NULL OR p.valid_to>?)))"
                .format(same, alias), (at, at, at))

    def put_series(self, series: Series, *, now: str, parser_version: str, rights_ref: str) -> None:
        with self.unit():
            previous = self.db.execute("SELECT * FROM series WHERE series_id=?", (series.series_id,)).fetchone()
            if previous:
                if (previous["source_id"], previous["source_series_key"]) != (series.source_id, series.source_series_key):
                    raise StoreError("SERIES_IDENTITY_CONFLICT", series.series_id)
                # This schema has nowhere to keep the former meaning, so a change that would relabel the values already
                # stored is refused, as in the app reading the same store. A new dataset date, name, address, wording or
                # parser version changes no value and is written as before.
                changed = [name for name in COMPARABLE if previous[name] != getattr(series, name)]
                if changed:
                    raise StoreError("LEGACY_SERIES_REDEFINITION", "%s %s" % (series.series_id, ",".join(changed)))
            self.db.execute(
                "INSERT INTO series VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(series_id) DO UPDATE SET "
                "name=excluded.name,definition=excluded.definition,unit=excluded.unit,frequency=excluded.frequency,"
                "geo=excluded.geo,seasonal_adjustment=excluded.seasonal_adjustment,measure=excluded.measure,"
                "price_basis=excluded.price_basis,source_url=excluded.source_url,rights_ref=excluded.rights_ref,"
                "metadata_json=excluded.metadata_json,parser_version=excluded.parser_version,"
                "last_fetched_at=excluded.last_fetched_at",
                (series.series_id, series.source_id, series.source_series_key, series.name, series.definition,
                 series.unit, series.frequency, series.geo, series.seasonal_adjustment, series.measure,
                 series.price_basis, series.source_url, rights_ref, canonical_json(series.metadata), parser_version,
                 now, now))

    def put_observation(self, observation: Observation, *, run_id: str, now: str) -> str:
        """Idempotent. A changed value for a known period becomes a new revision; the old one stays."""
        try:
            value: float | None = float(observation.value_text)
        except ValueError:
            value = None
        if value is not None and not math.isfinite(value):
            raise StoreError("VALUE_NOT_FINITE")   # R31: observations.value skończone albo NULL (RunContext odrzuca wcześniej)
        with self.unit():
            current = self.db.execute(
                "SELECT revision,value_text,status_flag,period_start,period_end,published_at,source_ref FROM observations "
                "WHERE series_id=? AND period=? AND is_current=1", (observation.series_id, observation.period)).fetchone()
            metadata: list[dict[str, Any]] = []
            if current and current["value_text"] == observation.value_text and current["status_flag"] == observation.status_flag:
                # GI-I27: the same number read again can still bring what the kept version lacks (the official date, the
                # source document) or correct its period/document. That is kept as a version of its own and reported as
                # OBSERVATION_METADATA, never as a correction. A source that stops giving a field, or a later date of a
                # refreshed dataset (Eurostat/WDI 'updated'), keeps the known value: nothing to record.
                metadata = _observation_metadata(current, observation)
                if not metadata:
                    return "UNCHANGED"
                observation = replace(observation, **{entry["field"]: entry["after"] for entry in metadata}, **{
                    field: current[field] for field in _OBSERVATION_METADATA
                    if field not in {entry["field"] for entry in metadata}})
            revision = (current["revision"] + 1) if current else 1
            if current:
                self.db.execute("UPDATE observations SET is_current=0 WHERE series_id=? AND period=? AND revision=?",
                                (observation.series_id, observation.period, current["revision"]))
            self.db.execute(
                "INSERT INTO observations VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,1)",
                (observation.series_id, observation.period, revision, observation.period_start, observation.period_end,
                 value, observation.value_text, observation.status_flag, observation.published_at,
                 observation.source_ref, observation.response_sha256, now, run_id))
            if metadata:
                source_id = self.db.execute("SELECT source_id FROM series WHERE series_id=?", (observation.series_id,)).fetchone()[0]
                self.add_change(now=now, run_id=run_id, source_id=source_id, kind="OBSERVATION_METADATA",
                                entity_kind="series", entity_id=observation.series_id, record_type=None, title=None,
                                detail={"period": observation.period, "revision": revision, "changed": metadata})
                return "METADATA"
            if current:
                source_id = self.db.execute("SELECT source_id FROM series WHERE series_id=?", (observation.series_id,)).fetchone()[0]
                self.add_change(now=now, run_id=run_id, source_id=source_id, kind="OBSERVATION_REVISED",
                                entity_kind="series", entity_id=observation.series_id, record_type=None,
                                title=None, detail={"period": observation.period, "before": current["value_text"],
                                                    "after": observation.value_text, "revision": revision})
                return "REVISED"
            return "NEW"

    # -------------------------------------------------------------------- reads

    @staticmethod
    def _record(row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        item["payload"] = json.loads(item.pop("payload_json"))
        return item

    def record(self, canonical_id: str) -> dict[str, Any] | None:
        row = self.db.execute("SELECT * FROM records WHERE canonical_id=?", (canonical_id,)).fetchone()
        return self._record(row) if row else None

    def record_history(self, canonical_id: str) -> list[dict[str, Any]]:
        rows = self.db.execute("SELECT * FROM record_revisions WHERE canonical_id=? ORDER BY revision", (canonical_id,))
        result = []
        for row in rows:
            item = dict(row)
            item["payload"] = json.loads(item.pop("payload_json"))
            item["changed_fields"] = json.loads(item.pop("changed_fields_json"))
            result.append(item)
        return result

    def record_at(self, canonical_id: str, until: str) -> dict[str, Any] | None:
        record = self.record(canonical_id)
        if record is None or record["last_changed_at"] <= until:
            return record
        history = self.record_history(canonical_id)
        snapshot = next((revision for revision in reversed(history) if revision["recorded_at"] <= until), None)
        if snapshot is None:
            return None
        # Fields the revision table does not keep are rolled back through the later revisions' changed_fields, newest
        # first: what was "before" the first change after the snapshot is the value at the snapshot. GI-I12: validation
        # status is part of the content (content_sha256), so each of its changes made a revision that names it; without
        # this the current status leaked into the version of the cutoff.
        url, validation = record["document_url"], record["validation_status"]
        for revision in reversed(history):
            if revision["revision"] <= snapshot["revision"]:
                break
            for change in revision["changed_fields"]:
                if change["field"] == "document_url":
                    before = change["before"]
                    # Long URLs are clipped in the audit history and cannot be recovered exactly.
                    url = before if isinstance(before, str) and not before.endswith("...") else None
                elif change["field"] == "validation_status":
                    validation = change["before"]
        return {**record, **snapshot, "document_url": url, "validation_status": validation,
                "last_changed_at": snapshot["recorded_at"]}

    def records(self, record_type: str, *, where: str = "", params: Sequence[Any] = (), order: str = "occurred_at DESC",
                limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
        sql = "SELECT * FROM records WHERE record_type=?" + (" AND " + where if where else "") + " ORDER BY " + order + " LIMIT ? OFFSET ?"
        return [self._record(row) for row in self.db.execute(sql, (record_type, *params, limit, offset))]

    def still_listed(self, record: Mapping[str, Any]) -> bool:
        """Whether the source still lists this schedule entry (a Sejm sitting or committee sitting).

        A planned sitting gets its number as a new record, and committee sittings are renumbered or dropped when
        cancelled (ZDR 189 -> 188 for 17 XII 2026; 15 of the 65 committee sittings stored for 17-18 XII were no longer
        listed). The old record stays in the store as history, but it is not a current date. Absence is taken only from
        evidence: a later listing that did not repeat the entry (1 h margin for the order of puts within one run).
        Committee sittings are listed one request per day, so a later refresh of another sitting of the same day is that
        evidence; a day whose listing was not fetched again keeps its entries. V51-RUN-02 (GIA-02): a day that lost all its
        sittings refreshes nothing, so the source notes when it read the list of each day (COMMITTEE_DAYS); that moment
        comes first, and a row it could not read is an entry still listed. Without the note: the rule above alone."""
        if record["record_type"] == "sejm_committee_sitting":
            day = (self.checkpoint(record["source_id"], COMMITTEE_DAYS) or {}).get(record["effective_from"]) or {}
            if any((record["canonical_id"] + ":").startswith(row + ":") for row in day.get("unread", ())):
                return True
            latest = day.get("at") or self.committee_day_refreshed(record["effective_from"])
        else:
            # GI-052: evidence of a whole listing = a complete run (OK, OK_NO_CHANGE). A PARTIAL run counts as a success
            # in source_state, but it may have stopped before it refreshed every entry. Stores without a run journal
            # (older copies, fixtures) keep the previous rule: the last successful run.
            latest, any_run = self.db.execute(
                "SELECT MAX(CASE WHEN status IN ('OK','OK_NO_CHANGE') THEN finished_at END), COUNT(*) FROM runs "
                "WHERE source_id=?", (record["source_id"],)).fetchone()
            if not any_run:
                latest = (self.source_state(record["source_id"]) or {}).get("last_success_at")
        if not latest:
            return True
        since = utc_text(parse_utc(latest) - timedelta(hours=1))
        if record["last_fetched_at"] >= since:
            return True
        # GI-039/052: a source-wide listing is evidence only if it listed entries of this kind at all. A successful run
        # that returned an empty list (API glitch) refreshed nothing — formerly every sitting, past and planned, then
        # counted as cancelled. With no entry of this kind refreshed since, absence is not evidence: the entry stays.
        # Only that listing counts (up to its end): an entry refreshed later by a PARTIAL run is no evidence (GI-052).
        if record["record_type"] != "sejm_committee_sitting":
            refreshed = self.db.execute("SELECT 1 FROM records WHERE record_type=? AND source_id=? AND last_fetched_at>=? "
                                        "AND last_fetched_at<=? LIMIT 1",
                                        (record["record_type"], record["source_id"], since, latest)).fetchone()
            return refreshed is None
        return False

    def committee_day_refreshed(self, day: str | None) -> str | None:
        """When a listing last gave any committee sitting of this day."""
        return self.db.execute("SELECT MAX(last_fetched_at) FROM records WHERE record_type='sejm_committee_sitting' "
                               "AND effective_from=?", (day,)).fetchone()[0]

    def count_records(self, record_type: str, *, where: str = "", params: Sequence[Any] = ()) -> int:
        sql = "SELECT COUNT(*) FROM records WHERE record_type=?" + (" AND " + where if where else "")
        return self.db.execute(sql, (record_type, *params)).fetchone()[0]

    def votes(self, canonical_id: str) -> list[dict[str, Any]]:
        return [dict(row) for row in self.db.execute(
            "SELECT mp_id,mp_name,club,vote FROM voting_votes WHERE canonical_id=? ORDER BY club,mp_name", (canonical_id,))]

    def links_from(self, canonical_id: str, *, at: str | None = None) -> list[dict[str, Any]]:
        """Current links from the record (GI-I38: not those its sources retracted); `at`: the links valid then."""
        valid, params = self.link_valid_clause("links", at)
        return self._links("SELECT * FROM links WHERE from_id=? AND %s ORDER BY relation,to_id" % valid, (canonical_id, *params))

    def links_to(self, canonical_id: str, *, at: str | None = None) -> list[dict[str, Any]]:
        valid, params = self.link_valid_clause("links", at)
        return self._links("SELECT * FROM links WHERE to_id=? AND %s ORDER BY relation,from_id" % valid, (canonical_id, *params))

    def _links(self, sql: str, params: Sequence[Any]) -> list[dict[str, Any]]:
        result = []
        for row in self.db.execute(sql, params):
            item = dict(row)
            item["evidence"] = json.loads(item.pop("evidence_json"))
            result.append(item)
        return result

    def series_list(self, source_id: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM series" + (" WHERE source_id=?" if source_id else "") + " ORDER BY series_id"
        result = []
        for row in self.db.execute(sql, (source_id,) if source_id else ()):
            item = dict(row)
            item["metadata"] = json.loads(item.pop("metadata_json"))
            result.append(item)
        return result

    def series(self, series_id: str) -> dict[str, Any] | None:
        row = self.db.execute("SELECT * FROM series WHERE series_id=?", (series_id,)).fetchone()
        if row is None:
            return None
        item = dict(row)
        item["metadata"] = json.loads(item.pop("metadata_json"))
        return item

    def observations(self, series_id: str, *, since: str | None = None, limit: int = 800,
                     include_superseded: bool = False) -> list[dict[str, Any]]:
        sql = "SELECT * FROM observations WHERE series_id=?"
        params: list[Any] = [series_id]
        if not include_superseded:
            sql += " AND is_current=1"
        if since:
            sql += " AND period_start>=?"
            params.append(since)
        sql += " ORDER BY period_start DESC,revision DESC LIMIT ?"
        params.append(limit)
        return self._first_seen([dict(row) for row in self.db.execute(sql, params)][::-1])

    def dashboard_points(self, series_id: str, limit: int) -> tuple[list[sqlite3.Row], dict[str, Any] | None]:
        """Within the API snapshot, expand only the latest numeric point for publication metadata.
        Keep the same window as observations(): gaps count towards the limit."""
        rows = self.db.execute(
            "SELECT period, revision, value, value_text, status_flag FROM observations "
            "WHERE series_id=? AND is_current=1 ORDER BY period_start DESC,revision DESC LIMIT ?",
            (series_id, limit))
        numeric = [row for row in rows if row["value"] is not None]
        if not numeric:
            return [], None
        numeric.reverse()
        last = numeric[-1]
        row = self.db.execute("SELECT * FROM observations WHERE series_id=? AND period=? AND revision=?",
                              (series_id, last["period"], last["revision"])).fetchone()
        return numeric, self._first_seen([dict(row)])[0]

    def _first_seen(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """GI-I27: `first_seen_at` = when GI first read the number this version holds. A later version that only filled in
        or corrected its date/document keeps the number, so it keeps that moment too (recorded_at is the version's own)."""
        for row in rows:
            row["first_seen_at"] = row["recorded_at"]
            if row["revision"] > 1:
                for earlier in self.db.execute(
                        "SELECT value_text, recorded_at FROM observations WHERE series_id=? AND period=? AND revision<? "
                        "ORDER BY revision DESC", (row["series_id"], row["period"], row["revision"])):
                    if earlier["value_text"] != row["value_text"]:
                        break
                    row["first_seen_at"] = earlier["recorded_at"]
        return rows

    def revision_flags(self, series_id: str, period: Any, revision: Any) -> tuple[str | None, str | None]:
        """Status flags (before, after) of one observation revision, read from the kept revisions. OBSERVATION_REVISED
        details carry only the value texts, so a revision that changed only the flag (Eurostat 'p' → final, same value)
        looks like '5.1 → 5.1' without this; reading the rows also explains revisions recorded before this existed."""
        if isinstance(revision, bool) or not isinstance(revision, int) or revision < 2 or not isinstance(period, str):
            return None, None
        flags = {row[0]: row[1] for row in self.db.execute(
            "SELECT revision, status_flag FROM observations WHERE series_id=? AND period=? AND revision IN (?,?)",
            (series_id, period, revision - 1, revision))}
        return flags.get(revision - 1), flags.get(revision)

    def unannounced(self, at: str) -> dict[str, str]:
        """{series_id: run_id} of the runs that by the moment `at` had started but not announced their new readings.

        A reading is stored when the source gives it; its OBSERVATION_NEW entry is written once, when the run ends, or after
        an interruption when the next run of the source starts (add_series_changes). An edition is made of entries, so a
        reading stored before the cutoff by a run that crosses it belongs to the next edition and is not known before. Runs
        of a source follow one another: one run at most per series. A run still open (RUNNING, or ended without its entries:
        series_changes_pending) has no entry yet; CROSS JOIN = from those runs, usually none, to their series."""
        return dict(self.db.execute(
            "SELECT c.entity_id, r.run_id FROM changes c JOIN runs r ON r.run_id=c.run_id "
            "WHERE c.detected_at>:at AND c.kind='OBSERVATION_NEW' AND r.started_at<=:at "
            "UNION ALL SELECT s.series_id, r.run_id FROM source_state t CROSS JOIN runs r ON r.run_id=t.last_run_id "
            "CROSS JOIN series s ON s.source_id=t.source_id WHERE r.started_at<=:at "
            "AND (r.status='RUNNING' OR json_extract(r.notes_json,'$.series_changes_pending')) "
            "AND NOT EXISTS (SELECT 1 FROM changes WHERE run_id=r.run_id AND kind='OBSERVATION_NEW')", {"at": at}))

    def latest_observations(self, series_id: str, count: int = 2, *, until: str | None = None,
                            unannounced: Mapping[str, str] | None = None) -> list[dict[str, Any]]:
        """`until`: as known at that moment — without a period that only a run which had not announced it yet has stored (its
        revision of an announced period stays). `unannounced` = unannounced(until), read once by a caller with many series."""
        if until is not None:
            run_id = (self.unannounced(until) if unannounced is None else unannounced).get(series_id)
            announced = ("AND EXISTS (SELECT 1 FROM known earlier WHERE earlier.period=o.period AND earlier.run_id<>:run_id)"
                         if run_id else "")
            return self._first_seen([dict(row) for row in self.db.execute(
                """WITH known AS (SELECT * FROM observations WHERE series_id=:series_id AND recorded_at<=:until)
                   SELECT o.* FROM known o
                   WHERE NOT EXISTS (SELECT 1 FROM known newer WHERE newer.period=o.period AND newer.revision>o.revision)
                   """ + announced + """
                   ORDER BY o.period_start DESC, o.period DESC LIMIT :count""",
                {"series_id": series_id, "until": until, "run_id": run_id, "count": count})])
        return self._first_seen([dict(row) for row in self.db.execute(
            "SELECT * FROM observations WHERE series_id=? AND is_current=1 ORDER BY period_start DESC LIMIT ?",
            (series_id, count))])

    def changes(self, *, since: str | None = None, source_id: str | None = None, limit: int = 100,
                entity_kind: str | None = None, offset: int = 0,
                exclude_types: Sequence[str] | None = None, after: str | None = None,
                through: str | None = None, exclude_kinds: Sequence[str] | None = None) -> list[dict[str, Any]]:
        """Newest first (change_id DESC: unique, so pages never overlap). `exclude_types` leaves record types out in SQL,
        before LIMIT/OFFSET (GI-036); series changes have no record type and always stay. `after`/`through` = the
        edition window (after, through] of newsroom.edition_window (GI-051); `since` stays inclusive for the API."""
        sql = "SELECT c.*, " + REREAD_SQL + " AS reader_changed FROM changes c WHERE 1=1"
        params: list[Any] = []
        if exclude_types:
            sql += " AND (record_type IS NULL OR record_type NOT IN (%s))" % ",".join("?" * len(exclude_types))
            params.extend(sorted(exclude_types))
        if exclude_kinds:
            sql += " AND kind NOT IN (%s)" % ",".join("?" * len(exclude_kinds))
            params.extend(sorted(exclude_kinds))
        if since:
            sql += " AND detected_at>=?"
            params.append(since)
        if after:
            sql += " AND detected_at>?"
            params.append(after)
        if through:
            sql += " AND detected_at<=?"
            params.append(through)
        if source_id:
            sql += " AND source_id=?"
            params.append(source_id)
        if entity_kind:
            sql += " AND entity_kind=?"
            params.append(entity_kind)
        sql += " ORDER BY change_id DESC LIMIT ? OFFSET ?"
        params += [limit, offset]
        result = []
        for row in self.db.execute(sql, params):
            item = dict(row)
            item["detail"] = json.loads(item.pop("detail_json"))
            item["reader_changed"] = bool(item["reader_changed"])
            result.append(item)
        return result

    def events(self, *, since: str | None = None, log_class: str | None = None, limit: int = 200,
               offset: int = 0) -> list[dict[str, Any]]:
        sql = "SELECT * FROM event_log WHERE 1=1"
        params: list[Any] = []
        if since:
            sql += " AND occurred_at>=?"
            params.append(since)
        if log_class:
            sql += " AND log_class=?"
            params.append(log_class)
        sql += " ORDER BY occurred_at DESC,rowid DESC LIMIT ? OFFSET ?"
        params += [limit, offset]
        result = []
        for row in self.db.execute(sql, params):
            item = dict(row)
            item["detail"] = json.loads(item.pop("detail_json"))
            result.append(item)
        return result

    def counts(self) -> dict[str, int]:
        result = {}
        for table in ("records", "record_revisions", "series", "observations", "links", "runs", "fetch_receipts", "changes"):
            result[table] = self.db.execute("SELECT COUNT(*) FROM " + table).fetchone()[0]
        return result

    def integrity(self) -> bool:
        return self.db.execute("PRAGMA quick_check").fetchone()[0] == "ok"
