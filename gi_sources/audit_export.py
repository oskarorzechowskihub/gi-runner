"""Export of GI source activity to the shared ecosystem contracts sd-audit/1 and sd-module-status/1.

The contracts are defined in swiat-dzisiaj-portal (packages/ecosystem-contracts); identical copies
of the two schemas are vendored in gi_sources/contracts and pinned by SHA-256 below. Identifier
derivation follows the portal's tools/ops/ops-journal.mjs, so events of the same day correlate
across the portal's GI R1 runs and these source runs.

Minimisation, as in the portal journal: only contract enumerations, counters reduced to a digest
and SHA-256 values leave the store. No URLs, host names, paths, tokens, record contents or error
messages. sd-audit/1 has additionalProperties=false, so anything else fails validation.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Mapping

from . import AUDIT_CONTRACT, MODULE_STATUS_CONTRACT
from .adapter import SourceAdapter
from .store import SourceStore, canonical_json

CONTRACTS = Path(__file__).resolve().parent / "contracts"
SCHEMA_PINS = {
    # SHA-256 of the git blobs at SCHEMA_ORIGIN (LF bytes, taken with `git cat-file blob`, not from a checkout).
    "audit-event.v1.json": "c177a2cd45b1ca7c455beb95d0027fbd9f152180654bbb5a3d803d58e90dbcaa",
    "module-status.v1.json": "380d0f39d93fa3c9cd0415e9bb425697e4abaefcd1db52894af093a2d269b1fe",
}
SCHEMA_ORIGIN = "oskarorzechowskihub/swiat-dzisiaj-portal@3b179a3b1c69b682ad1255a595ad71c4562de820:packages/ecosystem-contracts/schemas/"
_CODE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
RUN_STATUS = {"OK": "PASS", "OK_NO_CHANGE": "PASS", "PARTIAL": "PASS", "RUNNING": "RUNNING", "INTERRUPTED": "NOT_RUN",
              "FAILED_RATE_LIMITED": "BLOCKED"}
NEXT_ACTION = {"PARTIAL": "CONTINUE_NEXT_RUN", "FAILED_RATE_LIMITED": "WAIT_PROVIDER_BACKOFF", "INTERRUPTED": "RESUME_FROM_CHECKPOINT",
               "FAILED_SOURCE_UNAVAILABLE": "CHECK_PROVIDER", "FAILED_SOURCE_FORMAT": "REVIEW_PARSER",
               "FAILED_BLOCKED_BY_POLICY": "REVIEW_SOURCE_POLICY", "FAILED_INTERNAL": "REVIEW_APPLICATION_ERROR"}
FRESHNESS_STATUS = {"FRESH": "CONNECTED", "STALE": "STALE", "UNAVAILABLE": "OFFLINE", "NEVER_FETCHED": "NOT_CONFIGURED"}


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


def execution_of(store: SourceStore) -> str:
    row = store.db.execute("SELECT value FROM meta WHERE key='data_nature'").fetchone()
    return "REAL" if not row or row[0] == "REAL_PUBLIC_SOURCES" else "SYNTHETIC"


def audit_from_run(run: Mapping[str, Any], *, execution: str, environment: str = "LOCAL") -> dict[str, Any]:
    """One finished (or interrupted) source run -> one GI/INGEST event."""
    if environment not in ("PRODUCTION", "STAGING", "LOCAL", "CI") or execution not in ("REAL", "SYNTHETIC"):
        raise ValueError("INVALID_ENVIRONMENT_OR_EXECUTION")
    status = RUN_STATUS.get(run["status"], "FAIL")
    created = run["finished_at"] or run["started_at"]
    counters = {key: run[key] for key in ("requests", "bytes_fetched", "records_seen", "records_new", "records_revised",
                                          "records_unchanged", "observations_new", "observations_revised", "rejected")}
    event: dict[str, Any] = {
        "schema": AUDIT_CONTRACT,
        "log_id": id32("gi-source-run", run["run_id"]),
        "correlation_id": id32("gi-source-day", created[:10]),
        "domain": "GI", "environment": environment, "execution": execution,
        "scope": "OWNER", "actor": "OWNER" if run["trigger"] == "manual" else "SERVICE",
        "created_at": created, "event_type": "INGEST",
        "severity": "ERROR" if status == "FAIL" else "INFO" if status in ("PASS", "RUNNING") and run["status"] != "PARTIAL" else "WARN",
        "status": status, "retry_count": 0, "risk": "R0",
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
        event["next_action"] = NEXT_ACTION[run["status"]]
    return event


def audit_events(store: SourceStore, *, since: str | None = None, limit: int = 5000, environment: str = "LOCAL") -> list[dict[str, Any]]:
    execution = execution_of(store)
    sql = "SELECT * FROM runs" + (" WHERE started_at>=?" if since else "") + " ORDER BY started_at, rowid LIMIT ?"
    rows = store.db.execute(sql, ((since, limit) if since else (limit,)))
    return [audit_from_run(dict(row), execution=execution, environment=environment) for row in rows if row["status"] != "RUNNING"]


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
        result["blocker"] = "PROVIDER_UNAVAILABLE"
        result["next_action"] = "CHECK_PROVIDER"
    elif freshness_state == "NEVER_FETCHED":
        result["next_action"] = "RUN_FIRST_IMPORT"
    return result


def write_jsonl(events: list[Mapping[str, Any]], path: Path) -> int:
    path = path.resolve()
    package_root = Path(__file__).resolve().parent.parent
    if package_root in path.parents:
        raise ValueError("EXPORT_INSIDE_CHECKOUT")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(canonical_json(event) + "\n" for event in events), encoding="utf-8")
    return len(events)
