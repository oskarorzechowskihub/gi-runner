"""Opt-in check against the real sources: python -B -m gi_sources.live_check --out FILE [--source ID ...]

Runs each selected adapter once into a throw-away store (bounded by the adapter's
own limits) and then compares a few stored values with a fresh, independent
request to the institution's API. Nothing is written to the working store.

A result is LIVE_PASS only when the run succeeded and every comparison matched.
Without network access the result is LIVE_NOT_RUN, never a pass.
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable

from .registry import build_adapters, store_path
from .runner import run_source, utc_now
from .store import SourceStore, replaces_database, utc_text
from .transport import HttpClient, TransportError


def _client(adapter: Any) -> HttpClient:
    return HttpClient(allowed_hosts=adapter.allowed_hosts, minimum_interval_seconds=1.0, max_response_bytes=4_000_000)


def check_nbp(store: SourceStore, adapter: Any) -> list[dict[str, Any]]:
    data, _response = _client(adapter).get_json("https://api.nbp.pl/api/exchangerates/rates/a/eur/last/1/?format=json")
    rate = data["rates"][0]
    stored = [row for row in store.observations("nbp:A:EUR") if row["period"] == rate["effectiveDate"]]
    return [{"what": "EUR mid for %s (table %s)" % (rate["effectiveDate"], rate["no"]), "source": repr(rate["mid"]),
             "stored": stored[0]["value_text"] if stored else None,
             "match": bool(stored) and float(stored[0]["value_text"]) == float(rate["mid"]) and stored[0]["source_ref"] == rate["no"]}]


def check_votings(store: SourceStore, adapter: Any) -> list[dict[str, Any]]:
    row = store.db.execute("SELECT canonical_id,api_url,payload_json FROM records WHERE record_type='sejm_voting' "
                           "ORDER BY occurred_at DESC LIMIT 1").fetchone()
    if row is None:
        return [{"what": "latest voting", "source": None, "stored": None, "match": False}]
    data, _response = _client(adapter).get_json(row["api_url"])
    payload = json.loads(row["payload_json"])
    pairs = {"yes": "yes", "no": "no", "abstain": "abstain", "notParticipating": "not_participating"}
    return [{"what": "%s tally" % row["canonical_id"], "source": {key: data.get(key) for key in pairs},
             "stored": {key: payload[value] for key, value in pairs.items()},
             "match": all(data.get(key) == payload[value] for key, value in pairs.items())}]


def check_processes(store: SourceStore, adapter: Any) -> list[dict[str, Any]]:
    row = store.db.execute("SELECT canonical_id,api_url,title,status FROM records WHERE record_type='sejm_process' "
                           "ORDER BY source_updated_at DESC LIMIT 1").fetchone()
    if row is None:
        return [{"what": "latest process", "source": None, "stored": None, "match": False}]
    data, _response = _client(adapter).get_json(row["api_url"])
    expected = "PASSED" if data.get("passed") else "IN_PROGRESS" if not data.get("closureDate") else \
        "CLOSED_WITHOUT_ADOPTION" if data.get("passed") is False else "UNKNOWN"
    return [{"what": "%s title and state" % row["canonical_id"], "source": [data["title"][:80], expected],
             "stored": [row["title"][:80], row["status"]], "match": data["title"][:80] == row["title"][:80] and expected == row["status"]}]


def check_acts(store: SourceStore, adapter: Any) -> list[dict[str, Any]]:
    row = store.db.execute("SELECT canonical_id,api_url,published_at,effective_from FROM records WHERE record_type='legal_act' "
                           "ORDER BY published_at DESC LIMIT 1").fetchone()
    if row is None:
        return [{"what": "latest act", "source": None, "stored": None, "match": False}]
    data, _response = _client(adapter).get_json(row["api_url"])
    return [{"what": "%s promulgation and entry into force" % row["canonical_id"],
             "source": [data.get("promulgation"), data.get("entryIntoForce")], "stored": [row["published_at"], row["effective_from"]],
             "match": data.get("promulgation") == row["published_at"] and data.get("entryIntoForce") == row["effective_from"]}]


def check_gold(store: SourceStore, adapter: Any) -> list[dict[str, Any]]:
    data, _response = _client(adapter).get_json("https://api.nbp.pl/api/cenyzlota/last/1/?format=json")
    stored = [row for row in store.observations("nbp:gold") if row["period"] == data[0]["data"]]
    return [{"what": "gold price for %s" % data[0]["data"], "source": repr(data[0]["cena"]),
             "stored": stored[0]["value_text"] if stored else None,
             "match": bool(stored) and float(stored[0]["value_text"]) == float(data[0]["cena"])}]


def _latest(store: SourceStore, record_type: str, order: str) -> Any:
    return store.db.execute("SELECT canonical_id,api_url,title,status,payload_json,effective_from,effective_to FROM records "
                            "WHERE record_type=? ORDER BY %s LIMIT 1" % order, (record_type,)).fetchone()


def check_interpellations(store: SourceStore, adapter: Any) -> list[dict[str, Any]]:
    row = _latest(store, "sejm_interpellation", "source_updated_at DESC")
    if row is None:
        return [{"what": "latest interpellation", "source": None, "stored": None, "match": False}]
    data, _response = _client(adapter).get_json(row["api_url"])
    return [{"what": "%s title and reply count" % row["canonical_id"], "source": [data["title"][:80], len(data.get("replies") or [])],
             "stored": [row["title"][:80], len(json.loads(row["payload_json"])["replies"])],
             "match": data["title"][:80] == row["title"][:80] and len(data.get("replies") or []) == len(json.loads(row["payload_json"])["replies"])}]


def check_members(store: SourceStore, adapter: Any) -> list[dict[str, Any]]:
    row = _latest(store, "sejm_mp", "CAST(json_extract(payload_json,'$.id') AS INTEGER)")
    if row is None:
        return [{"what": "first MP", "source": None, "stored": None, "match": False}]
    data, _response = _client(adapter).get_json(row["api_url"])
    payload = json.loads(row["payload_json"])
    return [{"what": "%s club and mandate" % row["canonical_id"], "source": [data.get("club"), data.get("active")],
             "stored": [payload["club"], payload["active"]],
             "match": data.get("club") == payload["club"] and data.get("active") is payload["active"]}]


def check_proceedings(store: SourceStore, adapter: Any) -> list[dict[str, Any]]:
    row = _latest(store, "sejm_sitting", "CASE WHEN status='PLANNED' THEN 1 ELSE 0 END, effective_from DESC")
    if row is None or json.loads(row["payload_json"])["number"] is None:
        return [{"what": "latest numbered sitting", "source": None, "stored": None, "match": False}]
    payload = json.loads(row["payload_json"])
    term = payload["term"]
    data, _response = _client(adapter).get_json("https://api.sejm.gov.pl/sejm/term%d/proceedings/%d" % (term, payload["number"]),
                                                 max_response_bytes=3_000_000)
    return [{"what": "%s dates" % row["canonical_id"], "source": sorted(data["dates"]), "stored": payload["dates"],
             "match": sorted(data["dates"]) == payload["dates"] and data["title"][:60] == row["title"][:60]}]


def check_government(store: SourceStore, adapter: Any) -> list[dict[str, Any]]:
    """Light comparison: the newest register entry must be linked from its own official page."""
    row = store.db.execute("SELECT canonical_id,title,document_url FROM records WHERE record_type='government_project' "
                           "ORDER BY published_at DESC LIMIT 1").fetchone()
    stored = store.db.execute("SELECT COUNT(*) FROM records WHERE record_type='government_project'").fetchone()[0]
    expected = store.checkpoint(adapter.source_id, "register_rows")
    if row is None or not str(row["document_url"]).startswith("https://www.gov.pl/"):
        return [{"what": "newest register entry", "source": None, "stored": None, "match": False}]
    page = _client(adapter).get(row["document_url"], accept="text/html", max_response_bytes=1_500_000)
    number = row["canonical_id"].rsplit(":", 1)[1]
    return [{"what": "%s is named on its official page" % row["canonical_id"], "source": number in page.body.decode("utf-8", "replace"),
             "stored": number, "match": number in page.body.decode("utf-8", "replace")},
            {"what": "all parsed register rows are stored", "source": expected, "stored": stored, "match": expected == stored}]


def check_gus(store: SourceStore, adapter: Any) -> list[dict[str, Any]]:
    """Unemployment rate for the newest stored month, read again straight from DBW."""
    series_id = "gus:dbw:875:143:95"
    rows = store.observations(series_id)
    if not rows:
        return [{"what": "registered unemployment rate", "source": None, "stored": None, "match": False}]
    newest = rows[-1]
    year, month = (int(part) for part in newest["period"].split("-"))
    ids = (store.checkpoint(adapter.source_id, "period_ids") or {}).get("ids", {})
    polska = (store.checkpoint(adapter.source_id, "positions.unemployment-rate") or {})
    client = HttpClient(allowed_hosts=adapter.allowed_hosts, minimum_interval_seconds=1.0, max_response_bytes=6_000_000, timeout_seconds=75.0)
    data, _response = client.get_json("https://api-dbw.stat.gov.pl/api/variable/variable-data-section?id-zmienna=875&id-przekroj=143"
                                      "&id-rok=%d&id-okres=%d&ile-na-stronie=5000&numer-strony=0&lang=pl" % (year, ids["M%02d" % month]))
    wanted = set(polska.values())
    national = [row["wartosc"] for row in data["data"] if row.get("id-pozycja-1") in wanted and row.get("id-sposob-prezentacji-miara") == 95]
    return [{"what": "registered unemployment rate, Poland, %s" % newest["period"], "source": national, "stored": newest["value_text"],
             "match": len(national) == 1 and float(newest["value_text"]) == float(national[0])}]


CHECKS: dict[str, Callable[[SourceStore, Any], list[dict[str, Any]]]] = {
    "gus-dbw-indicators": check_gus,
    "gov-rm-legislative-agenda": check_government,
    "nbp-exchange-rates": check_nbp, "nbp-gold-price": check_gold, "sejm-votings": check_votings,
    "sejm-legislative-processes": check_processes, "sejm-eli-legal-acts": check_acts,
    "sejm-interpellations": check_interpellations, "sejm-members": check_members, "sejm-proceedings": check_proceedings,
}


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(prog="gi_sources.live_check")
    parser.add_argument("--out", required=True)
    parser.add_argument("--source", action="append")
    args = parser.parse_args(argv)
    adapters = build_adapters()
    selected = args.source or sorted(adapters)
    unknown = [source_id for source_id in selected if source_id not in adapters]
    if unknown:
        parser.error("unknown source: " + ", ".join(unknown))
    if replaces_database(args.out, store_path()):
        parser.error("--out would replace a SQLite database, its side file or a file that cannot be read to check it")
    directory = Path(tempfile.mkdtemp(prefix="gi-sources-live-"))
    report: dict[str, Any] = {"started_at": utc_text(utc_now()), "sources": {}}
    try:
        with SourceStore(directory / "live.sqlite3") as store:
            for source_id in selected:
                adapter = adapters[source_id]
                result = run_source(store, adapter, trigger="live-check")
                entry: dict[str, Any] = {"run_status": result.status, "error_code": result.error_code,
                                         "counters": dict(result.counters or {}), "duration_ms": result.duration_ms,
                                         "comparisons": []}
                network_down = result.error_code in ("DNS_FAILURE", "NETWORK_UNAVAILABLE", "TIMEOUT")
                if result.ok and source_id in CHECKS:
                    try:
                        entry["comparisons"] = CHECKS[source_id](store, adapter)
                    except (TransportError, KeyError, IndexError, TypeError, ValueError) as error:
                        entry["comparisons"] = [{"what": "comparison", "match": False, "error": type(error).__name__}]
                if network_down:
                    entry["verdict"] = "LIVE_NOT_RUN"
                elif result.ok and all(item["match"] for item in entry["comparisons"]):
                    entry["verdict"] = "LIVE_PASS" if entry["comparisons"] else "LIVE_RUN_OK_NO_COMPARISON"
                else:
                    entry["verdict"] = "LIVE_FAIL"
                report["sources"][source_id] = entry
            report["store_integrity"] = store.integrity()
    finally:
        shutil.rmtree(directory, ignore_errors=True)
    verdicts = {entry["verdict"] for entry in report["sources"].values()}
    report["finished_at"] = utc_text(utc_now())
    report["verdict"] = ("LIVE_FAIL" if "LIVE_FAIL" in verdicts else "LIVE_NOT_RUN" if verdicts == {"LIVE_NOT_RUN"}
                         else "LIVE_PARTIAL" if verdicts != {"LIVE_PASS"} else "LIVE_PASS")
    Path(args.out).write_text(json.dumps(report, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(json.dumps({source_id: entry["verdict"] for source_id, entry in report["sources"].items()} | {"overall": report["verdict"]}, indent=1))
    return 0 if report["verdict"] == "LIVE_PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
