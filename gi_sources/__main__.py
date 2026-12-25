"""Command line: python -B -m gi_sources <command>.

  status                      state of every source; an existing store only, it never creates one
  run --source ID             one manual run of one source
  run --due [--max N]         run sources that are due, sequentially (N defaults to all)
      [--deadline-seconds S]  ... and start none that could still be running S seconds from now
  schedule [--tick S]         stay in the foreground and run due sources until stopped
  serve [--port P]            local application (API + UI); add --no-auto for manual refresh only
  brief --since T --out DIR   private source package for the newsroom (changes since the previous cutoff)
  audit-export --out FILE     source runs (JSON Lines), default sd-audit/1, opt-in --schema sd-audit/2

Nothing here installs a service or an autostart entry.
"""
from __future__ import annotations

import argparse
from contextlib import closing
import errno
import json
import math
import sqlite3
import sys
import time

from . import AUDIT_CONTRACT, AUDIT_CONTRACT_V2
from .registry import build_adapters, store_path
from .runner import DEFERRED_STATUS, Scheduler, freshness, utc_now
from .store import SourceStore, StoreError, is_store_failure, parse_utc, replaces_database

REFUSALS = ("DATA_DIR_INSIDE_CHECKOUT", "EXPORT_INSIDE_CHECKOUT", "BRIEF_DIR_INSIDE_CHECKOUT", "since must be earlier than now")


def _print(value) -> None:
    sys.stdout.write(json.dumps(value, ensure_ascii=False, indent=1) + "\n")
    sys.stdout.flush()


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(prog="gi_sources")
    parser.add_argument("--data-dir")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status")
    run = commands.add_parser("run")
    run.add_argument("--source")
    run.add_argument("--due", action="store_true")
    run.add_argument("--max", type=int, default=0)
    run.add_argument("--deadline-seconds", type=float, default=0.0)
    schedule = commands.add_parser("schedule")
    schedule.add_argument("--tick", type=float, default=30.0)
    brief = commands.add_parser("brief")
    brief.add_argument("--since", required=True, help="cutoff of the previous edition, UTC, e.g. 2026-11-24T16:15:00Z")
    brief.add_argument("--out", required=True, help="private directory outside the checkout")
    audit = commands.add_parser("audit-export")
    audit.add_argument("--since", help="UTC, e.g. 2026-11-24T00:00:00Z")
    audit.add_argument("--out", required=True, help="JSONL file outside the checkout")
    audit.add_argument("--schema", choices=(AUDIT_CONTRACT, AUDIT_CONTRACT_V2), default=AUDIT_CONTRACT)
    serve = commands.add_parser("serve")
    serve.add_argument("--port", type=int, default=8911)
    serve.add_argument("--no-auto", action="store_true")
    args = parser.parse_args(argv)
    if args.command in ("brief", "audit-export") and args.since is not None:
        # a cutoff that is not a moment compared as text and gave an empty export over the previous good one
        try:
            valid = parse_utc(args.since).isoformat().replace("+00:00", "Z") == args.since
        except ValueError:
            valid = False
        if not valid:
            parser.error("--since must be a valid UTC time, e.g. 2026-11-24T16:15:00Z")
    adapters = build_adapters()
    path = store_path(args.data_dir)

    if args.command == "serve":
        from .server import serve as serve_app
        return serve_app(path, adapters, port=args.port, auto=not args.no_auto)

    if args.command == "brief":
        from pathlib import Path

        from .briefing import build_brief, write_brief
        with SourceStore(path, readonly=True) as store:
            package = build_brief(store, adapters, since=args.since, now=utc_now())
        json_path, markdown_path = write_brief(package, Path(args.out))
        _print({"json": str(json_path), "markdown": str(markdown_path), "counts": package["counts"],
                "needs_verification": len(package["needs_verification"])})
        return 0

    if args.command == "audit-export":
        from pathlib import Path

        from .audit_export import export_rows, write_jsonl
        if replaces_database(args.out, path):
            parser.error("--out would replace a SQLite database, its side file or a file that cannot be read to check it")
        with SourceStore(path, readonly=True) as store:
            store.db.execute("BEGIN")
            with closing(export_rows(store, since=args.since, schema=args.schema)) as events:
                count = write_jsonl(events, Path(args.out))
        _print({"contract": args.schema, "events": count, "file": str(Path(args.out).resolve())})
        return 0

    if args.command == "run":
        if bool(args.source) == bool(args.due):
            parser.error("use exactly one of --source or --due")
        if args.source and args.source not in adapters:
            parser.error("unknown source; known: " + ", ".join(sorted(adapters)))
        if args.max < 0:
            parser.error("--max must be non-negative")
        if not math.isfinite(args.deadline_seconds) or args.deadline_seconds < 0:
            parser.error("--deadline-seconds must be finite and non-negative")
    if args.command == "schedule" and not math.isfinite(args.tick):
        parser.error("--tick must be finite")

    if args.command == "status" and not path.is_file():      # a mistyped folder must not become a new, empty store
        raise StoreError("STORE_MISSING")
    scheduler = Scheduler(path, adapters)
    with SourceStore(path) as store:
        scheduler.register(store)
        if args.command == "status":
            now = utc_now()
            _print({"store": str(path), "counts": store.counts(), "sources": [
                {**state, "freshness": freshness(state, adapters[state["source_id"]], now)}
                for state in store.source_states() if state["source_id"] in adapters]})
            return 0
        if args.command == "run":
            if args.source:
                result = scheduler.run_one(store, args.source, "manual")
                _print(result.__dict__)
                return 0 if result.ok else 1
            if not scheduler.acquire(store):
                _print({"status": "SCHEDULER_ALREADY_RUNNING"})
                return 1
            try:
                results = [result.__dict__ for result in
                           scheduler.run_due(store, max_runs=args.max, deadline_seconds=args.deadline_seconds or None)]
            finally:
                scheduler.release(store)
            _print(results)
            return 0 if all(item["status"] in ("OK", "OK_NO_CHANGE", "PARTIAL", DEFERRED_STATUS) for item in results) else 1
        if args.command == "schedule":
            if not scheduler.acquire(store):
                _print({"status": "SCHEDULER_ALREADY_RUNNING"})
                return 1
            try:
                while True:
                    for result in scheduler.tick(store):
                        _print(result.__dict__)
                    time.sleep(max(args.tick, 5.0))
            except KeyboardInterrupt:
                return 0
            finally:
                scheduler.release(store)
    return 0


def _command() -> int:
    """main() at the command line: a failure of the store or of a path is one line of JSON on stderr, without any path.
    A fault of this program (a refused query included) keeps its traceback."""
    try:
        return main()
    except StoreError as error:
        problem = {"error": error.code}
    except sqlite3.DatabaseError as error:
        if not is_store_failure(error):
            raise
        problem = {"error": "STORE_ERROR", "sqlite": error.sqlite_errorname}
    except OSError as error:
        if error.errno == errno.ENOSPC:                     # a failed write names no file
            problem = {"error": "DISK_FULL"}
        elif error.filename is None:                        # a port or a pipe, not a path
            raise
        else:
            problem = {"error": "PATH_ERROR", "type": type(error).__name__}
    except ValueError as error:
        if str(error) not in REFUSALS:
            raise
        problem = {"error": str(error)}
    print(json.dumps(problem), file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(_command())
