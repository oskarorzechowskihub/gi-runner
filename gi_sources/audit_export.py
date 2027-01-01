"""Export of GI source activity to the shared ecosystem contracts sd-audit/1, opt-in sd-audit/2 and sd-module-status/1.

The contracts are defined in swiat-dzisiaj-portal (packages/ecosystem-contracts); identical copies
of the schemas are vendored in gi_sources/contracts and pinned by SHA-256 below. Identifier
derivation follows the portal's tools/ops/ops-journal.mjs, so events of the same day correlate
across the portal's GI R1 runs and these source runs.

Minimisation, as in the portal journal: only contract enumerations, counters reduced to a digest
and SHA-256 values leave the store. No URLs, host names, paths, tokens, record contents or error
messages. sd-audit/1 has additionalProperties=false, so anything else fails validation.
"""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import os
import tempfile
import re
from pathlib import Path
from typing import Any, Generator, Iterable, Mapping

from . import AUDIT_CONTRACT, AUDIT_CONTRACT_V2, MODULE_STATUS_CONTRACT
from .adapter import SourceAdapter
from .runner import RUN_BUDGET_ERRORS, coverage
from .store import SourceStore, canonical_json

CONTRACTS = Path(__file__).resolve().parent / "contracts"
SCHEMA_PINS = {
    # SHA-256 of the git blobs at SCHEMA_ORIGIN (LF bytes, taken with `git cat-file blob`, not from a checkout).
    "audit-event.v1.json": "c177a2cd45b1ca7c455beb95d0027fbd9f152180654bbb5a3d803d58e90dbcaa",
    # Separate versioned consumer candidate; the exact matching consumer commit is recorded in the private handoff.
    "audit-event.v2.json": "4f769c208129fe1cfb1aaba6a51cddd0b26ac579a7136e3a56568795f30a09c0",
    "module-status.v1.json": "380d0f39d93fa3c9cd0415e9bb425697e4abaefcd1db52894af093a2d269b1fe",
}
SCHEMA_ORIGIN = "oskarorzechowskihub/swiat-dzisiaj-portal@3b179a3b1c69b682ad1255a595ad71c4562de820:packages/ecosystem-contracts/schemas/"
_CODE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
RUN_STATUS = {"OK": "PASS", "OK_NO_CHANGE": "PASS", "PARTIAL": "PASS", "RUNNING": "RUNNING", "INTERRUPTED": "NOT_RUN",
              "FAILED_RATE_LIMITED": "BLOCKED"}
NEXT_ACTION = {"PARTIAL": "CONTINUE_NEXT_RUN", "FAILED_RATE_LIMITED": "WAIT_PROVIDER_BACKOFF", "INTERRUPTED": "RESUME_FROM_CHECKPOINT",
               "FAILED_SOURCE_UNAVAILABLE": "CHECK_PROVIDER", "FAILED_SOURCE_FORMAT": "REVIEW_PARSER",
               "FAILED_BLOCKED_BY_POLICY": "REVIEW_SOURCE_POLICY", "FAILED_INTERNAL": "REVIEW_APPLICATION_ERROR"}
# K-1 (agreed with the portal and Sergio): reasons of a partial run with a step of their own; any other keeps the general one.
# SERIES_WITHOUT_VALUES (R52-GI-131) takes the step of ALL_ROWS_REJECTED: the same trouble in one part of a source.
# V51 R49-01: a window wider than the adapter's own fixed query (FCDO 250 pages, World Bank 2 × 120 approvals) is not finished by
# the next run, which asks the same query: closing the gap needs a change of the adapter.
PARTIAL_ACTION = {"ALL_ROWS_REJECTED": "REVIEW_PARSER", "SERIES_WITHOUT_VALUES": "REVIEW_PARSER", "FEED_WINDOW_GAP": "CHECK_PROVIDER",
                  "INCONSISTENT_TOTAL": "CHECK_PROVIDER", "FCDO_RECENT_FEED_LIMIT": "REVIEW_PARSER",
                  "WORLD_BANK_PROJECT_PAGE_LIMIT": "REVIEW_PARSER"}
FRESHNESS_STATUS = {"FRESH": "CONNECTED", "STALE": "STALE", "UNAVAILABLE": "OFFLINE", "NEVER_FETCHED": "NOT_CONFIGURED",
                    "FUTURE": "UNKNOWN"}     # GI-I43: a success from the future proves nothing about the channel


def next_action_of(status: Any, code: Any, notes_json: Any = None) -> str | None:
    """A run stopped by our own limit before the first record continues in the next run; the provider is not at fault."""
    if status == "PARTIAL":
        try:
            reason = json.loads(notes_json or "{}")["partial_reason"]
        except (ValueError, TypeError, KeyError, RecursionError):
            reason = None
        return PARTIAL_ACTION.get(reason if isinstance(reason, str) else "", NEXT_ACTION[status])
    return "CONTINUE_NEXT_RUN" if status == "FAILED_SOURCE_UNAVAILABLE" and code in RUN_BUDGET_ERRORS else NEXT_ACTION.get(status)


def _hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def id32(*parts: str) -> str:
    """Same derivation as the portal journal: sha256 of the parts joined by NUL, first 32 hex digits."""
    return _hex("\u0000".join(parts))[:32]


def digest(value: Any) -> str:
    return _hex(canonical_json(value))


def load_schema(name: str) -> dict[str, Any]:
    raw = (CONTRACTS / name).read_bytes()
    if hashlib.sha256(raw).hexdigest() != SCHEMA_PINS[name]:
        raise ValueError("CONTRACT_SCHEMA_CHANGED:" + name)
    return json.loads(raw.decode("utf-8"))


# V51 GI-065: rodzaj danych tylko z jawnego znacznika magazynu (meta.data_nature, ustawiany przy jego utworzeniu).
# Brak, null albo nieznana wartość to UNKNOWN — nigdy REAL (sd-audit/1 i sd-module-status/1 mają UNKNOWN w enum execution).
DATA_NATURE = {"REAL_PUBLIC_SOURCES": "REAL", "TEST_FIXTURE": "SYNTHETIC"}
EXECUTIONS = ("REAL", "SYNTHETIC", "UNKNOWN")


def execution_of(store: SourceStore) -> str:
    row = store.db.execute("SELECT value FROM meta WHERE key='data_nature'").fetchone()
    return DATA_NATURE.get(row[0], "UNKNOWN") if row and isinstance(row[0], str) else "UNKNOWN"


def retry_counts(store: SourceStore, runs: list[Mapping[str, Any]]) -> dict[str, int | None]:
    """Count logical retry attempts, not the redirect hops charged to the wire request budget.

    Receipts must cover exactly runs.requests and belong to the same source. fetch_id gives
    observer order. Every later attempt starts with the original URL; consecutive receipts
    with the same attempt after REDIRECT are hops of that attempt, not further retries.
    Invalid/incomplete evidence stays UNKNOWN (None), never a guessed zero.
    """
    ids = [run["run_id"] for run in runs]
    seen: dict[str, tuple[int, int, bool]] = {}
    for start in range(0, len(ids), 500):
        chunk = ids[start:start + 500]
        rows = store.db.execute(
            "SELECT f.run_id, f.source_id, r.source_id, f.url, f.attempt, f.outcome "
            "FROM fetch_receipts f JOIN runs r ON r.run_id=f.run_id "
            "WHERE f.run_id IN (%s) ORDER BY f.run_id, f.fetch_id" % ",".join("?" * len(chunk)), chunk)
        previous_run = None
        previous_attempt = 0
        previous_outcome = ""
        root_url = ""
        for run_id, source_id, expected_source, url, attempt, outcome in rows:
            count, retries, invalid = seen.get(run_id, (0, 0, False))
            if run_id != previous_run:
                previous_attempt, previous_outcome, root_url = 0, "", ""
            if source_id != expected_source or type(attempt) is not int or attempt < 1:
                invalid = True
            elif previous_outcome == "REDIRECT" and attempt == previous_attempt:
                pass  # another wire hop of the same logical attempt
            elif attempt == 1:
                root_url = url
            elif attempt == previous_attempt + 1 and previous_attempt >= 1 and root_url == url:
                retries += 1
            else:
                invalid = True
            seen[run_id] = (count + 1, retries, invalid)
            previous_run, previous_attempt, previous_outcome = run_id, attempt, outcome
    out: dict[str, int | None] = {}
    for run in runs:
        attempts, retries, invalid = seen.get(run["run_id"], (0, 0, False))
        requests = run.get("requests")
        out[run["run_id"]] = retries if type(requests) is int and attempts == requests and requests >= 0 and not invalid else None
    return out


def audit_from_run(run: Mapping[str, Any], *, execution: str, environment: str = "LOCAL",
                   retries: int | None = None, schema: str = AUDIT_CONTRACT) -> dict[str, Any]:
    """One finished (or interrupted) source run -> one GI/INGEST event.

    retries: ponowienia z paragonów (retry_counts); None = nieznane. sd-audit/1 wymaga liczby (0–100) w retry_count, więc
    przy nieznanej liczbie zdarzenie podaje dolną granicę 0 i jawny sygnał next_action=VERIFY_RETRY_EVIDENCE (o ile przebieg
    nie ma już własnego następnego kroku), a ostrzeżenie zamiast INFO. W opt-in sd-audit/2 pole zawiera dokładną liczbę lub jawne UNKNOWN."""
    if schema not in (AUDIT_CONTRACT, AUDIT_CONTRACT_V2):
        raise ValueError("INVALID_AUDIT_SCHEMA")
    if retries is not None and (type(retries) is not int or not 0 <= retries <= 9007199254740991):
        raise ValueError("INVALID_RETRY_COUNT")
    if schema == AUDIT_CONTRACT_V2 and run["status"] == "RUNNING":
        retries = None  # active run has no final count
    if environment not in ("PRODUCTION", "STAGING", "LOCAL", "CI") or execution not in EXECUTIONS:
        raise ValueError("INVALID_ENVIRONMENT_OR_EXECUTION")
    status = RUN_STATUS.get(run["status"], "FAIL")
    created = run["finished_at"] or run["started_at"]
    counters = {key: run[key] for key in ("requests", "bytes_fetched", "records_seen", "records_new", "records_revised",
                                          "records_unchanged", "observations_new", "observations_revised", "rejected")}
    event: dict[str, Any] = {
        "schema": schema,
        "log_id": id32("gi-source-run", run["run_id"]),
        "correlation_id": id32("gi-source-day", created[:10]),
        "domain": "GI", "environment": environment, "execution": execution,
        "scope": "OWNER", "actor": "OWNER" if run["trigger"] == "manual" else "SERVICE",
        "created_at": created, "event_type": "INGEST",
        "severity": "ERROR" if status == "FAIL" else "INFO" if status in ("PASS", "RUNNING") and run["status"] != "PARTIAL" else "WARN",
        "status": status, "retry_count": (retries if retries is not None else "UNKNOWN") if schema == AUDIT_CONTRACT_V2 else min(retries or 0, 100), "risk": "R0",
        "source": {"domain": "GI", "id": id32("gi-source", run["source_id"]), "revision": 1,
                   "sha256": digest({"source_id": run["source_id"], "parser_version": run["parser_version"]})},
        "evidence_sha256": digest({"run_id": run["run_id"], "source_id": run["source_id"], "status": run["status"],
                                   "started_at": run["started_at"], "finished_at": run["finished_at"], "counters": counters}),
        "cost": {"state": "UNKNOWN"},
    }
    code = run.get("error_code")
    if status in ("FAIL", "BLOCKED", "NOT_RUN") and isinstance(code, str):
        event["error_code"] = code if _CODE.match(code) else "PROVIDER_ERROR"
    if run["status"] in NEXT_ACTION:
        event["next_action"] = next_action_of(run["status"], code, run.get("notes_json"))
    if retries is None:
        event.setdefault("next_action", "VERIFY_RETRY_EVIDENCE")
        if event["severity"] == "INFO":
            event["severity"] = "WARN"
    return event


def _events(store: SourceStore, rows: list[dict[str, Any]], environment: str,
            retries: Mapping[str, int | None] | None = None, schema: str = AUDIT_CONTRACT) -> list[dict[str, Any]]:
    if schema not in (AUDIT_CONTRACT, AUDIT_CONTRACT_V2):
        raise ValueError("INVALID_AUDIT_SCHEMA")
    execution = execution_of(store)
    retries = retry_counts(store, rows) if retries is None else retries
    return [audit_from_run(row, execution=execution, environment=environment, retries=retries[row["run_id"]], schema=schema) for row in rows]


def finished_runs(store: SourceStore, *, since: str | None = None, limit: int = 5000, offset: int = 0) -> tuple[list[dict[str, Any]], int]:
    """V51 GI-066: zakończone przebiegi (bez RUNNING) wybrane w SQL przed LIMIT, w stałym porządku; (strona, liczba wszystkich)."""
    where = " WHERE status!='RUNNING'" + (" AND started_at>=?" if since else "")
    params: tuple[Any, ...] = (since,) if since else ()
    total = store.db.execute("SELECT COUNT(*) FROM runs" + where, params).fetchone()[0]
    rows = store.db.execute("SELECT * FROM runs" + where + " ORDER BY started_at, rowid LIMIT ? OFFSET ?", params + (limit, offset))
    return [dict(row) for row in rows], total


def audit_events(store: SourceStore, *, since: str | None = None, limit: int = 5000, environment: str = "LOCAL",
                 offset: int = 0, schema: str = AUDIT_CONTRACT) -> list[dict[str, Any]]:
    rows, _total = finished_runs(store, since=since, limit=limit, offset=offset)
    return _events(store, rows, environment, schema=schema)


def audit_page(store: SourceStore, *, since: str | None = None, limit: int = 500, offset: int = 0,
               environment: str = "LOCAL", schema: str = AUDIT_CONTRACT) -> dict[str, Any]:
    """Strona zakończonych przebiegów z liczbą i kursorem oraz osobny widok trwających (RUNNING nie znika z eksportu)."""
    rows, total = finished_runs(store, since=since, limit=limit, offset=offset)
    retries = retry_counts(store, rows)
    events = _events(store, rows, environment, retries, schema)
    running = [dict(row) for row in store.db.execute("SELECT * FROM runs WHERE status='RUNNING' ORDER BY started_at, rowid")]
    unknown = [event["log_id"] for event, row in zip(events, rows) if retries[row["run_id"]] is None]
    return {"events": events, "total": total, "offset": offset,
            "next_offset": offset + len(events) if offset + len(events) < total else None,
            "running": _events(store, running, environment, schema=schema), "retry_count_unknown": unknown}


def module_status(store: SourceStore, adapter: SourceAdapter, freshness_state: str, *, environment: str = "LOCAL") -> dict[str, Any]:
    """Channel state of one source in the form Sergio and the portal already read."""
    state = store.source_state(adapter.source_id) or {}

    def stamp(value: str | None) -> str | None:
        return value if value else None

    status = FRESHNESS_STATUS[freshness_state]
    if not state.get("enabled", 1):
        status = "BLOCKED"
    result: dict[str, Any] = {
        "schema": MODULE_STATUS_CONTRACT, "domain": "GI", "environment": environment, "scope": "OWNER", "status": status,
        "execution": execution_of(store), "sync_mode": "SCHEDULED" if state.get("enabled", 1) else "DISABLED",
        "last_attempt": stamp(state.get("last_attempt_at")), "last_success": stamp(state.get("last_success_at")),
        "source_as_of": stamp(state.get("last_change_at")),
        "source": {"domain": "GI", "id": id32("gi-source", adapter.source_id), "revision": 1,
                   "sha256": digest({"source_id": adapter.source_id, "parser_version": adapter.parser_version})},
    }
    if not state.get("enabled", 1):
        result["blocker"] = "DISABLED_BY_OWNER"
    elif freshness_state == "UNAVAILABLE":
        # V51 R38: the cause of the last failure, as the audit event of the same run names it; only a failure at the
        # provider is PROVIDER_UNAVAILABLE (a GI defect, a changed answer format or the source policy is not)
        last = state.get("last_status")
        # The last written run, not the latest by date: a clock set back must not bring back an older cause.
        run = store.db.execute("SELECT error_code FROM runs WHERE source_id=? AND status=? ORDER BY rowid DESC LIMIT 1",
                               (adapter.source_id, last)).fetchone()
        code = run["error_code"] if run else None
        if last == "FAILED_SOURCE_UNAVAILABLE" and code in RUN_BUDGET_ERRORS:
            result["blocker"] = code
        else:
            provider = last in ("FAILED_SOURCE_UNAVAILABLE", "FAILED_RATE_LIMITED") or last not in NEXT_ACTION
            result["blocker"] = "PROVIDER_UNAVAILABLE" if provider else last
        result["next_action"] = next_action_of(last, code) or "CHECK_PROVIDER"
    elif freshness_state == "NEVER_FETCHED":
        result["next_action"] = "RUN_FIRST_IMPORT"
    elif freshness_state == "FUTURE":
        result["blocker"] = "CLOCK_INCONSISTENT"
        result["next_action"] = "CHECK_CLOCK"
    elif coverage(state) == "PARTIAL":
        # V51 GI-068: świeże dane z częściowego przebiegu — kanał działa, ale pokrycie nie jest pełne; krok jak w zdarzeniu
        # audytu przebiegu, który dał last_success_at (K-1), a nie zawsze „następny przebieg dokończy”
        run = store.db.execute("SELECT notes_json FROM runs WHERE source_id=? AND finished_at=? AND status='PARTIAL' "
                               "ORDER BY rowid DESC LIMIT 1", (adapter.source_id, state["last_success_at"])).fetchone()
        result["next_action"] = next_action_of("PARTIAL", None, run["notes_json"] if run else None)
    return result


def export_rows(store: SourceStore, *, since: str | None, schema: str) -> Generator[dict[str, Any], None, None]:
    """One read snapshot, including receipts. Fetch bounded batches without the API's page limit."""
    if schema not in (AUDIT_CONTRACT, AUDIT_CONTRACT_V2):
        raise ValueError("INVALID_AUDIT_SCHEMA")
    where = " WHERE status!='RUNNING'" + (" AND started_at>=?" if since else "")
    params = (since,) if since else ()
    # An exception traceback can outlive the store and keep an unfinished SELECT pinning the WAL.
    sql = "SELECT * FROM runs" + where + " ORDER BY started_at, rowid"
    with closing(store.db.execute(sql, params)) as cursor:
        while batch := cursor.fetchmany(500):
            yield from _events(store, [dict(row) for row in batch], "LOCAL", schema=schema)


def write_jsonl(events: Iterable[Mapping[str, Any]], path: Path) -> int:
    path = path.resolve()
    package_root = Path(__file__).resolve().parent.parent
    if package_root in path.parents:
        raise ValueError("EXPORT_INSIDE_CHECKOUT")
    path.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    # Bez newline Windows zamienia koniec wiersza na CRLF i ten sam dziennik ma tam inne bajty oraz inną sumę.
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n", dir=path.parent,
                                     suffix=".tmp", delete=False) as stream:
        pending = Path(stream.name)
        try:
            for event in events:
                stream.write(canonical_json(event) + "\n")
                count += 1
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            os.replace(pending, path)
        finally:
            try:
                stream.close()
            finally:
                pending.unlink(missing_ok=True)
    return count
