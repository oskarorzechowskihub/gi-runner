"""GI → portal: compact current-information file (contract gi-portal-current/1) for countries, topics, cases and the overview.

Only sources whose rights allow public projection (ALLOW) AND that an owner decision permits for public display (`permitted`,
GI-I10: tools/Build-CloudGiPackage.py takes it from the rights ledger, use public_display) are exported — NBP, anything
REVIEW_REQUIRED and every source without such a decision stay out, and without any permitted source there is no export. For every
series only the latest value and the one before it are exported (not the history), so the file stays small; the portal links to
the official source for more. An edition already closed is described as GI knew it at its cutoff (`window.until`): events, cases,
values and phases alike; what was read later belongs to the next edition (V51-RUN-05). Only `sources` is the state at
`generated_at`. Events and cases come from the newsroom feed (VERIFIED only); the overview and the events of a
country are limited (newsroom.portal_projection), and `window` of index.json gives the numbers before the limit: cases_total and
events_total (by country or area code). `legislation` lists the most recently changed Sejm processes (LEGISLATION_LIMIT); its
`total` is the number of all of them, and `closure_date` of an item the day the Sejm closed the process (null: it did not, or
the source does not say) — without it a process closed without a stated result would look like one in progress. Nothing is
published by this module: it writes one JSON file where the caller says (e.g. the private preview's public/gi/current.json).

    python -m gi_sources.portal_export --data-dir DIR --out public/gi/current --rights-ledger FILE --rights-ledger-sha256 SHA
        [--public-sources ID[,ID...]] [--date YYYY-MM-DD]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import time
from contextlib import contextmanager
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Collection, Mapping

from . import comparison
from .adapter import WARSAW, SourceAdapter
from .api import process_lifecycle
from .coverage import AREAS, country
from .lifecycle import CONTRACT as LIFECYCLE_CONTRACT
from .newsroom import build_feed, portal_projection, shown_time
from .runner import coverage, freshness
from .store import SourceStore, parse_utc, utc_text

CONTRACT = "gi-portal-current/1"
LEGISLATION_LIMIT = 40          # most recently changed Sejm processes in the portal file (index stays small)
_COUNTRY_FILE = re.compile(r"[A-Z0-9-]{2,10}")
# V51 R12: zatwierdzona generacja lokalnego eksportu. Pliki generacji powstają raz w generations/<N>/ i nie są potem zmieniane;
# snapshot.json (podmieniany w całości) wskazuje ostatnią kompletną generację z sumą każdego pliku. Odbiorca, który czyta przez
# snapshot.json (read_export), dostaje poprzedni albo nowy pełny zestaw, nigdy mieszankę. index.json i countries/ w katalogu
# głównym zostają dla dotychczasowych czytelników (ten sam układ; od R12 z polem generation).
SNAPSHOT_CONTRACT = "gi-portal-snapshot/1"
SNAPSHOT_FILE = "snapshot.json"
GENERATIONS = "generations"
_SNAPSHOT_NAME = re.compile(r"index\.json|countries/[A-Z0-9-]{2,10}\.json")
_SHA256 = re.compile(r"[0-9a-f]{64}")
# V51 R14: jeden zapisujący naraz (blokada systemu na .export.lock) i krótkie ponowienie podmiany pliku, który Windows chwilowo
# trzyma otwarty u czytelnika (winerror 5/32). Prawdziwa odmowa dostępu (bez winerror) nie jest ponawiana.
LOCK_FILE = ".export.lock"
LOCK_WAIT_SECONDS = 120.0
REPLACE_WAIT_SECONDS = 2.0


def build_export(store: SourceStore, adapters: Mapping[str, SourceAdapter], *, now: datetime, permitted: Collection[str],
                 edition: date | None = None, since_at: datetime | None = None) -> dict[str, Any]:
    # Status źródła i treść muszą pochodzić z tego samego obrazu WAL, także przy równoległym cyklu.
    own_snapshot = not store.db.in_transaction
    if own_snapshot:
        store.db.execute("BEGIN")
    try:
        return _build_export(store, adapters, now=now, permitted=permitted, edition=edition, since_at=since_at)
    finally:
        if own_snapshot:
            store.db.rollback()


def _build_export(store: SourceStore, adapters: Mapping[str, SourceAdapter], *, now: datetime, permitted: Collection[str],
                 edition: date | None = None, since_at: datetime | None = None) -> dict[str, Any]:
    # GI-I10: the rights decide before anything is generated. Only a source with the code's public right (ALLOW) and an
    # owner decision for public display (`permitted`) feeds the export at all — the newsroom feed below is built from these
    # sources alone, so no record, case, link or series of another source reaches any part. No such source: no artifact.
    permitted = set(permitted)
    public = {sid: a for sid, a in adapters.items() if a.rights.public_projection == "ALLOW" and sid in permitted}
    if not public:
        raise ValueError("PUBLIC_RIGHTS_MISSING")
    sources = {}
    for sid, adapter in public.items():
        state = store.source_state(sid) or {}
        sources[sid] = {"title": adapter.title, "attribution": adapter.cite(state.get("last_success_at")), "terms_url": adapter.rights.terms_url,
                        "freshness": freshness(state, adapter, now), "last_success_at": state.get("last_success_at"),
                        "coverage": coverage(state), "last_full_success_at": state.get("last_full_success_at"),   # V51 GI-068
                        "last_run_id": state.get("last_run_id"), "last_status": state.get("last_status")}
    feed = build_feed(store, public, edition=edition or now.astimezone(WARSAW).date(), now=now, since_at=since_at)
    # V51-RUN-05 (GIA-10): an export of a closed edition built again the next morning had the events of the cutoff next to
    # values and phases read after it. None: the edition is still open, everything as of now.
    at = feed["window"]["effective_until"] if feed["plan_status"] == "CUTOFF_REACHED" else None
    unannounced = store.unannounced(at) if at else None
    countries: dict[str, dict[str, Any]] = {}
    marks = ",".join("?" * len(public)) or "''"
    for series in store.db.execute("SELECT * FROM series WHERE source_id IN (%s) ORDER BY series_id" % marks, tuple(public)):
        latest = store.latest_observations(series["series_id"], 2, until=at, unannounced=unannounced)
        if not latest:
            continue
        geo = series["geo"]
        target = countries.setdefault(country(geo), {"indicators": [], "regions": {}, "events": []})
        entry = {"series_id": series["series_id"], "name": series["name"], "unit": series["unit"], "frequency": series["frequency"],
                 "measure": series["measure"], "period": latest[0]["period"], "value": latest[0]["value_text"], "flag": latest[0]["status_flag"],
                 "previous_period": latest[1]["period"] if len(latest) > 1 else None,
                 "previous_value": latest[1]["value_text"] if len(latest) > 1 else None,
                 "source_id": series["source_id"], "source_url": json.loads(series["metadata_json"] or "{}").get("human_url") or series["source_url"],
                 "attribution": sources[series["source_id"]]["attribution"], "terms_url": sources[series["source_id"]]["terms_url"],
                 # gi-series-comparison/1: how to read the value, revision and whether the source states a publication date
                 "revision": latest[0]["revision"], "period_start": latest[0]["period_start"], "period_end": latest[0]["period_end"],
                 "run_id": latest[0].get("run_id"), "comparison": comparison.rule(series["measure"], series["unit"]),
                 "change": comparison.change(comparison.rule(series["measure"], series["unit"]), latest[0]["value_text"],
                                             latest[1]["value_text"] if len(latest) > 1 else None,
                                             latest[0]["period"], latest[1]["period"] if len(latest) > 1 else None,
                                             latest[0]["status_flag"], latest[1]["status_flag"] if len(latest) > 1 else None),
                 **({"change_unavailable_reason": reason} if len(latest) > 1 and (reason := comparison.not_comparable(
                     comparison.rule(series["measure"], series["unit"]), latest[0]["period"], latest[1]["period"],
                     latest[0]["status_flag"], latest[1]["status_flag"])) else {}),
                 **comparison.publication(latest[0], **comparison.series_dates(
                     public.get(series["source_id"]), json.loads(series["metadata_json"] or "{}")))}
        if country(geo) != geo:
            target["regions"].setdefault(geo, []).append(entry)
        else:
            target["indicators"].append(entry)
    # Only NEW events dated inside the edition window reach the portal; updates of older records stay in the editors' plan.
    events = {e["canonical_id"]: e for e in feed["events"] if e["verification"]["status"].startswith("VERIFIED") and e["source_id"] in public
              and e["change_kind"] == "NEW"}
    public_cases = set()
    for case in feed["cases"]:
        if case["verification"] != "VERIFIED":
            continue
        if case["case_id"].startswith("gi-case:stat:"):
            public_cases.add(case["case_id"])
        elif any(item in events for item in case["items"]):
            anchor = store.record(case["anchor"])         # only its source is read, the same at any moment
            if anchor is None or anchor["source_id"] in public:
                public_cases.add(case["case_id"])
    # The limits and the totals count what this export may show. In the feed's own projection the lists were cut first and
    # filtered here afterwards, so a corrected record or a case left out above used up a place.
    projection = portal_projection([c for c in feed["cases"] if c["case_id"] in public_cases],
                                   [dict(e, geo=country(e["geo"])) if e.get("geo") else e for e in events.values()],
                                   feed["statistics"]["releases"])
    for geo, ids in projection["countries"].items():
        for item_id in ids:
            event = events.get(item_id)
            if event:
                countries.setdefault(geo, {"indicators": [], "regions": {}, "events": []})["events"].append(
                    {"id": item_id, "title": event["title"], "kind": event["event_kind"], "topic": event["topic"], "when": shown_time(event),
                     "fact": event["draft_sentence"], "url": event.get("official_url"), "source_id": event["source_id"],
                     "attribution": sources[event["source_id"]]["attribution"], "terms_url": sources[event["source_id"]]["terms_url"]})
    # Kept in `window`: readers accept no other top-level field of index.json and no additional field in a country file.
    window = {**feed["window"], "cases_total": projection["totals"]["overview"],
              "events_total": {geo: count["events"] for geo, count in projection["totals"]["countries"].items() if count["events"]}}
    legislation, processes = [], 0
    if "sejm-legislative-processes" in public:
        processes, rows = _processes(store, at)
        for row in rows:
            if row["source_id"] not in public:
                continue
            cycle = process_lifecycle(store, row, today=(parse_utc(at) if at else now).astimezone(WARSAW).date(),
                                      permitted=public.keys(), at=at)
            for phase in cycle["phases"]:
                if phase["source_id"] not in public:
                    phase["source_id"] = None
            legislation.append({"id": row["canonical_id"], "number": row["payload"].get("number"), "title": row["title"],
                                "url": row["document_url"], "updated_at": row["source_updated_at"] or row["last_changed_at"],
                                "closure_date": row["payload"].get("closure_date"),
                                **{k: cycle[k] for k in ("current_phase", "current_label", "current_state", "current_date")},
                                "phases": [{k: p[k] for k in ("phase", "state", "date", "source_id")} for p in cycle["phases"]]})
    return {"contract": CONTRACT, "generated_at": utc_text(now), "edition_date": feed["edition_date"], "window": window, "plan_status": feed["plan_status"],
            "notice": "Dane z oficjalnych źródeł publicznych zebrane przez GI. Wartości jak opublikowane; okresy i źródła podane przy każdej liczbie.",
            "sources": sources, "overview": projection["overview"], "topics": projection["topics"],
            "legislation": {"contract": LIFECYCLE_CONTRACT, "total": processes, "items": legislation,
                            "rule": "Etapy z identyfikatorów Sejmu, wykazu RM i ELI; brak powiązania jest pokazany, nie zgadywany."},
            "countries": {k: v for k, v in sorted(countries.items()) if k not in AREAS},
            "areas": {k: v for k, v in sorted(countries.items()) if k in AREAS},
            "companies": projection["companies"], "companies_note": projection["companies_note"]}


def _processes(store: SourceStore, at: str | None) -> tuple[int, list[dict[str, Any]]]:
    """(number of all Sejm processes, the LEGISLATION_LIMIT most recently changed ones); `at`: as known at that moment."""
    source, order = "sejm-legislative-processes", "COALESCE(source_updated_at, last_changed_at) DESC"
    if at is None:
        return (store.count_records("sejm_process", where="source_id=?", params=(source,)),
                store.records("sejm_process", order=order, limit=LEGISLATION_LIMIT))
    rows = store.records("sejm_process", where="last_changed_at<=?", params=(at,), order=order, limit=LEGISLATION_LIMIT)
    changed = store.db.execute("SELECT canonical_id FROM records WHERE record_type='sejm_process' AND last_changed_at>?", (at,))
    earlier = [record for row in changed.fetchall() if (record := store.record_at(row[0], at))]
    if earlier:
        rows = sorted(rows + earlier, key=lambda row: row["source_updated_at"] or row["last_changed_at"], reverse=True)
    return (store.count_records("sejm_process", where="source_id=? AND first_fetched_at<=?", params=(source, at)),
            rows[:LEGISLATION_LIMIT])


def write_export(result: dict[str, Any], out: Path, *, generation: int | None = None, snapshot: bool = False,
                 lock_wait: float = LOCK_WAIT_SECONDS, locked: bool = False) -> dict[str, Any]:
    """index.json + countries/<ISO>.json (one small file per page). snapshot=True (lokalny eksport aplikacji, V51 R12): najpierw
    zatwierdzona generacja w generations/<N>/ + snapshot.json, potem te same pliki w katalogu głównym. Od R14 cały zapis snapshot
    trwa pod blokadą katalogu (locked=True: blokadę trzyma już wywołujący, np. main razem z v2)."""
    if generation is not None and (type(generation) is not int or not 1 <= generation < 2**53):
        raise ValueError("Invalid public GI generation")
    if snapshot and generation is not None:
        raise ValueError("snapshot: numer generacji nadaje eksport lokalny")
    folder = out / "countries"
    folder.mkdir(parents=True, exist_ok=True)
    # A country code names a file: one that is not a plain code (upstream data) is refused, never written elsewhere.
    countries = {code: data for code, data in result["countries"].items() if isinstance(code, str) and _COUNTRY_FILE.fullmatch(code)}
    refused = sorted(str(code) for code in result["countries"] if code not in countries)
    root = folder.resolve()
    targets = {code: folder / (code + ".json") for code in countries}
    for code, target in targets.items():                  # checked before anything is written
        if target.resolve().parent != root:
            raise ValueError("EXPORT_PATH_OUTSIDE_COUNTRIES:" + code)
    if snapshot and not locked:
        with _export_lock(out, lock_wait):
            return write_export(result, out, snapshot=True, locked=True)
    if snapshot:
        generation, staged_dir = _new_generation(out)
    generation_field = {} if generation is None else {"generation": generation}
    index = {k: v for k, v in result.items() if k not in ("countries", "areas")} | generation_field
    index["countries_available"] = sorted(countries)
    index["areas"] = result["areas"]
    texts = {"countries/%s.json" % code: _dump({"contract": CONTRACT, "generated_at": result["generated_at"], "country": code,
                                                 **generation_field, **data}) for code, data in countries.items()}
    texts["index.json"] = _dump(index)
    sizes = [len(text.encode("utf-8")) for name, text in texts.items() if name != "index.json"]
    summary = {"index_bytes": len(texts["index.json"].encode("utf-8")), "countries": len(sizes),
               "largest_country_bytes": max(sizes or [0]), "overview": len(result["overview"]),
               "sources": len(result["sources"])} | generation_field | ({"countries_refused": refused} if refused else {})
    if snapshot:
        committed = _commit_generation(out, staged_dir, generation, result["generated_at"], texts)
        summary["snapshot"] = {"status": committed, "path": GENERATIONS + "/" + str(generation)}
        if committed != "COMMITTED":        # nowszą generację zatwierdził już inny zapis: jej plików w katalogu głównym nie cofamy
            return summary
    # V51 R11: każdy plik podmieniany w całości, index.json na końcu. Przerwany zapis nie zostawia uciętego pliku ani indeksu
    # z krajem, którego pliku jeszcze nie ma; inną generację niż indeks odbiorca poznaje po generated_at/generation pliku kraju.
    for code in countries:
        _replace(targets[code], texts["countries/%s.json" % code])
    _replace(out / "index.json", texts["index.json"])
    # V51 R17 (grupa G3): eksport niczego nie usuwa — starsze generacje zostają. Retencja (co i kiedy usuwać) jest osobną
    # deltą G3b po decyzji S2; do tego czasu katalog rośnie o jeden zestaw na eksport (pomiar R16: ok. 0,7 MB przy 60 krajach).
    return summary


def _new_generation(out: Path) -> tuple[int, Path]:
    """Następny numer: większy od wskazanego w snapshot.json i od każdego katalogu w generations/. Katalog tworzony wyłącznie
    (mkdir), więc dwa równoległe zapisy nie dostaną tego samego numeru; istniejących generacji nic tu nie zmienia ani nie usuwa."""
    base = out / GENERATIONS
    base.mkdir(exist_ok=True)
    if base.is_symlink() or base.resolve().parent != out.resolve():
        raise ValueError("EXPORT_PATH_OUTSIDE_GENERATIONS")
    taken = [int(p.name) for p in base.iterdir() if p.name.isdigit() and p.name == str(int(p.name))]
    current = _snapshot_generation(out)
    number = max(taken + [current or 0]) + 1
    while True:
        if not 1 <= number < 2**53:
            raise ValueError("Invalid local GI generation")
        target = base / str(number)
        try:
            target.mkdir()
        except FileExistsError:
            number += 1
            continue
        return number, target


def _snapshot_generation(out: Path) -> int | None:
    try:
        number = json.loads((out / SNAPSHOT_FILE).read_bytes()).get("generation")
    except (OSError, ValueError, AttributeError):
        return None
    return number if type(number) is int and 1 <= number < 2**53 else None


def _commit_generation(out: Path, staged_dir: Path, generation: int, generated_at: str, texts: dict[str, str]) -> str:
    (staged_dir / "countries").mkdir()
    files = {}
    for name, text in texts.items():
        data = text.encode("utf-8")
        with open(staged_dir / name, "xb") as stream:        # nowy plik; nigdy nie nadpisuje
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        files[name] = {"sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}
    _sync_dir(staged_dir / "countries")
    _sync_dir(staged_dir)
    current = _snapshot_generation(out)
    if current is not None and current > generation:
        return "SUPERSEDED"
    pointer = {"contract": SNAPSHOT_CONTRACT, "export_contract": CONTRACT, "generation": generation, "generated_at": generated_at,
               "path": GENERATIONS + "/" + str(generation), "files": dict(sorted(files.items()))}
    staged = out / ("." + SNAPSHOT_FILE + ".tmp")
    staged.unlink(missing_ok=True)          # pozostałość po przerwanym zapisie; "xb" nie idzie za dowiązaniem
    try:
        with open(staged, "xb") as stream:
            stream.write(_dump(pointer).encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        _replace_file(staged, out / SNAPSHOT_FILE)
    finally:
        staged.unlink(missing_ok=True)
    _sync_dir(out)
    return "COMMITTED"


@contextmanager
def _export_lock(out: Path, wait: float):
    """Jak runner.local_runtime.process_lock: flock (POSIX) albo bajt pliku (Windows), które system zwalnia przy śmierci procesu —
    bez czasu ważności i bez PID, plik nigdy nie jest usuwany. Czeka najwyżej wait sekund, potem EXPORT_BUSY (nic nie zapisano)."""
    out.mkdir(parents=True, exist_ok=True)
    fd = os.open(out / LOCK_FILE, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        deadline = time.monotonic() + wait
        while True:
            try:
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except (BlockingIOError, PermissionError) as error:      # Linux, Windows
                if time.monotonic() >= deadline:
                    raise ValueError("EXPORT_BUSY: inny eksport do tego katalogu trwa") from error
                time.sleep(0.05)
        yield
    finally:
        os.close(fd)


def _replace_file(staged: Path, target: Path) -> None:
    deadline = time.monotonic() + REPLACE_WAIT_SECONDS
    while True:
        try:
            os.replace(staged, target)
            return
        except PermissionError as error:
            if getattr(error, "winerror", None) not in (5, 32) or time.monotonic() >= deadline:
                raise
            time.sleep(0.05)


def _sync_dir(path: Path) -> None:
    try:                                   # POSIX: trwałość nazw w katalogu; Windows nie otwiera katalogów — tam pomijane
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def read_export(out: Path, *, now: datetime | None = None, last_generation: int | None = None,
                last_generated_at: str | None = None, attempts: int = 3, wait: float = 0.5) -> dict[str, Any]:
    """Kontrakt odbiorcy lokalnego eksportu v1 (R12). Zwraca state:
    OK / STALE (pełny zestaw jednej generacji; STALE = po generated_at + 2 h) — wtedy index i countries;
    NIEPELNY (brak pełnego zestawu jednej generacji po ponowieniach), STARSZY (generacja starsza niż przyjęta wcześniej),
    BRAK (nie ma eksportu) — wtedy bez danych: odbiorca zostaje przy ostatnim pełnym zestawie, który sam przechował.
    mode: snapshot (snapshot.json) albo legacy (eksport bez snapshot.json albo nowszy od niego, np. po cofnięciu do R11)."""
    import time
    from .portal_contract_v2 import VALID_FOR
    problems: list[str] = []
    for attempt in range(max(1, attempts)):
        if attempt:
            time.sleep(wait)
        committed: list[dict[str, Any]] = []       # V51 R18: generacja z poprawnego snapshot.json — katalog główny nie może być starszy
        found = _read_snapshot(out, problems, committed) or _read_legacy(out, problems, committed[0] if committed else None)
        if found:
            break
    else:
        state = "BRAK" if problems == ["BRAK"] * len(problems) else "NIEPELNY"
        return {"state": state, "problems": sorted(set(problems))[:20]}
    mode, number, index, pages = found
    at = _utc_parse(index["generated_at"])
    if (last_generation is not None and number is not None and number < last_generation) or \
            (last_generated_at is not None and at < _utc_parse(last_generated_at)):
        return {"state": "STARSZY", "mode": mode, "generation": number, "generated_at": index["generated_at"]}
    stale = (now or datetime.now(timezone.utc)) > at + VALID_FOR
    return {"state": "STALE" if stale else "OK", "mode": mode, "generation": number, "generated_at": index["generated_at"],
            "index": index, "countries": pages}


def _utc_parse(text: Any) -> datetime:
    moment = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    if moment.tzinfo is None:
        raise ValueError("czas bez strefy")
    return moment.astimezone(timezone.utc)


def _load_page(raw: bytes, problems: list[str], name: str) -> dict[str, Any] | None:
    try:
        page = json.loads(raw)
    except ValueError:
        problems.append(name + ": JSON")
        return None
    if not isinstance(page, dict) or page.get("contract") != CONTRACT:
        problems.append(name + ": kontrakt")
        return None
    return page


def _matches_file(data: bytes, want: dict[str, Any]) -> bool:
    return len(data) == want["bytes"] and hashlib.sha256(data).hexdigest() == want["sha256"]


def _read_snapshot(out: Path, problems: list[str], committed: list[dict[str, Any]]):
    try:
        raw = (out / SNAPSHOT_FILE).read_bytes()
    except FileNotFoundError:
        return None
    except OSError:
        problems.append(SNAPSHOT_FILE + ": odczyt")
        return None
    try:
        pointer = json.loads(raw)
        number, files = pointer["generation"], pointer["files"]
        ok = (pointer.get("contract") == SNAPSHOT_CONTRACT and pointer.get("export_contract") == CONTRACT
              and type(number) is int and 1 <= number < 2**53 and pointer.get("path") == GENERATIONS + "/" + str(number)
              and isinstance(files, dict) and "index.json" in files and len(files) <= 1000
              and all(isinstance(k, str) and _SNAPSHOT_NAME.fullmatch(k) and isinstance(v, dict)
                      and isinstance(v.get("sha256"), str) and _SHA256.fullmatch(v["sha256"])
                      and type(v.get("bytes")) is int and v["bytes"] >= 0 for k, v in files.items()))
        _utc_parse(pointer["generated_at"])
    except (ValueError, KeyError, TypeError, AttributeError):
        ok = False
    if not ok:
        problems.append(SNAPSHOT_FILE + ": nieprawidłowy")
        return None
    try:                                   # eksport zapisany po snapshot.json przez kod bez generacji (np. po cofnięciu do R11)
        root = json.loads((out / "index.json").read_bytes())
        # Po cofnięciu zegara i przerwaniu zapisu starszy numer może mieć późniejszą datę.
        root_number = root.get("generation")
        covered = type(root_number) is int and 1 <= root_number <= number
        if not covered and _utc_parse(root["generated_at"]) > _utc_parse(pointer["generated_at"]):
            return None
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    committed.append(pointer)
    folder = out / GENERATIONS / str(number)
    pages, index, bad = {}, None, len(problems)
    for name, want in files.items():
        try:
            data = (folder / name).read_bytes()
        except OSError:
            problems.append(name + ": brak pliku generacji %d" % number)
            continue
        if not _matches_file(data, want):
            problems.append(name + ": suma niezgodna z snapshot.json")
            continue
        page = _load_page(data, problems, name)
        if page is None:
            continue
        if page.get("generation") != number or page.get("generated_at") != pointer["generated_at"]:
            problems.append(name + ": inna generacja")
            continue
        if name == "index.json":
            index = page
        else:
            code = name[len("countries/"):-len(".json")]
            if page.get("country") != code:
                problems.append(name + ": kraj")
                continue
            pages[code] = page
    if len(problems) == bad and index is not None and index.get("countries_available") != sorted(pages):
        problems.append("index.json: countries_available ≠ pliki generacji")
    if len(problems) != bad or index is None:
        return False
    return "snapshot", number, index, pages


def _read_legacy(out: Path, problems: list[str], committed: dict[str, Any] | None = None):
    try:
        data = (out / "index.json").read_bytes()
    except FileNotFoundError:
        problems.append("BRAK")
        return None
    except OSError:
        problems.append("index.json: odczyt")
        return None
    index, bad = _load_page(data, problems, "index.json"), len(problems)
    if index is None:
        return None
    number = index.get("generation")
    # Zapis bez generacji (sprzed R12 albo po cofnięciu do R11): przy tym samym generated_at dwóch eksportów mieszanki nie widać.
    if type(number) is not int or not 1 <= number < 2**53:
        problems.append("index.json: brak generation — jednej generacji nie da się potwierdzić")
        return None
    # V51 R18: zatwierdzona generacja (snapshot.json) jest uszkodzona, a katalog główny został przy starszej (awaria między
    # wskaźnikiem a katalogiem głównym). Starszy zestaw nie jest pokazywany jako bieżący — może zawierać treść źródła,
    # któremu nowsza generacja już jej nie pokazuje. Odbiorca zostaje przy ostatnim pełnym zestawie, który sam przechował.
    if committed is not None and number < committed["generation"]:
        problems.append("index.json: generacja %d starsza niż zatwierdzona w snapshot.json (%d)" % (number, committed["generation"]))
        return None
    codes = index.get("countries_available")
    if not isinstance(codes, list) or not all(isinstance(c, str) and _COUNTRY_FILE.fullmatch(c) for c in codes):
        problems.append("index.json: countries_available")
        return None
    # Kopia tej samej generacji podlega tym samym sumom co pliki w generations/.
    files = committed["files"] if committed and number == committed["generation"] else None
    if files and (not _matches_file(data, files["index.json"])
                  or index.get("generated_at") != committed["generated_at"]
                  or set(files) != {"index.json", *("countries/%s.json" % c for c in codes)}):
        problems.append("index.json: kopia niezgodna z snapshot.json")
        return None
    pages = {}
    for code in codes:
        try:
            name = "countries/%s.json" % code
            raw = (out / name).read_bytes()
            if files and not _matches_file(raw, files[name]):
                problems.append(name + ": kopia niezgodna z snapshot.json")
                continue
            page = _load_page(raw, problems, code)
        except OSError:
            problems.append(code + ": brak pliku")
            continue
        if page is None:
            continue
        if page.get("generated_at") != index.get("generated_at") or page.get("generation") != number or page.get("country") != code:
            problems.append(code + ": inna generacja")
            continue
        pages[code] = page
    if len(problems) != bad:
        return None
    return "legacy", number, index, pages


def _replace(target: Path, text: str) -> None:
    staged = target.with_name("." + target.name + ".tmp")
    try:
        staged.write_text(text, encoding="utf-8")
        _replace_file(staged, target)
    finally:
        staged.unlink(missing_ok=True)


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def main(argv: list[str] | None = None) -> int:
    from .registry import build_adapters, store_path
    parser = argparse.ArgumentParser(prog="gi_sources.portal_export")
    parser.add_argument("--data-dir")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--date", type=date.fromisoformat)
    parser.add_argument("--since", type=datetime.fromisoformat, help="ISO timestamp with timezone of an explicit other window start; default the planned window (D-1 20:45, D 20:45]")
    parser.add_argument("--v2-out", type=Path, help="also write gi-portal-current/2 (superset of v1) as <dir>/current.json; v1 stays unchanged")
    parser.add_argument("--relations", type=Path, help="gi-relations/1 JSON list (record ↔ newspaper article with evidence)")
    parser.add_argument("--public-revision", action="append", default=[], help="edition revision YYYY-MM-DD/rN that is public (repeatable)")
    parser.add_argument("--rights-ledger", type=Path, required=True)
    parser.add_argument("--rights-ledger-sha256", required=True)
    parser.add_argument("--public-sources", help="Optional subset of sources with a public_display decision")
    args = parser.parse_args(argv)
    from tools.gi_source_rights import load_ledger, public_permitted
    ledger = load_ledger(args.rights_ledger.read_bytes(), args.rights_ledger_sha256)
    now = datetime.now(timezone.utc)
    today = now.astimezone(WARSAW).date()
    adapters = build_adapters()
    permitted = public_permitted(adapters, None, ledger, args.date or today, build_day=today)
    if args.public_sources is not None:
        permitted &= {part.strip() for part in args.public_sources.split(",") if part.strip()}
    if not permitted:
        parser.error("PUBLIC_RIGHTS_MISSING")
    store = SourceStore(store_path(args.data_dir), readonly=True)
    try:
        # The CLI owns this read-only connection. Keep its snapshot through the v2 record lookups.
        # Closing it below ends the read transaction even when the relation input cannot be parsed.
        store.db.execute("BEGIN")
        result = build_export(store, adapters, now=now, permitted=permitted, edition=args.date, since_at=args.since)
        relations, relation_error = [], None
        if args.v2_out and args.relations:
            from .portal_contract_v2 import validate_relations
            try:
                raw_links = json.loads(args.relations.read_text(encoding="utf-8"))
                if not isinstance(raw_links, list):
                    raise ValueError("Oczekiwano listy gi-relations/1")
                # A public article can still cite a GI record from a source without a display decision.
                for link in validate_relations(raw_links, set(args.public_revision)):
                    record = store.record(link["gi_id"])
                    if record and record["source_id"] in permitted:
                        relations.append(link)
            except (OSError, ValueError) as error:
                relation_error = str(error) if isinstance(error, ValueError) else "RELATIONS_UNAVAILABLE"
    finally:
        store.close()
    # V51 R14: usunięcie starego v2, zapis v1 i nowe v2 pod jedną blokadą katalogu eksportu: równoległy, starszy eksport
    # nie podmieni v2 nowszego ani nie usunie mu generacji, z której v2 powstaje.
    with _export_lock(args.out, LOCK_WAIT_SECONDS):
        if args.v2_out:
            args.v2_out.mkdir(parents=True, exist_ok=True)
            target = args.v2_out / "current.json"
            # This is the app's local export, not the runner's shared KV promotion.
            # Withhold old v2 before updating v1, including interruption/failure cases.
            target.unlink(missing_ok=True)
        summary = write_export(result, args.out, snapshot=True, locked=True)
        if args.v2_out and summary["snapshot"]["status"] != "COMMITTED":
            summary["v2"] = {"status": "SKIPPED_SUPERSEDED"}           # nowszy zapis zatwierdził swoją generację i pisze swoje v2
        elif args.v2_out:
            from .portal_contract_v2 import upgrade
            try:
                if relation_error is not None:
                    raise ValueError(relation_error)
                # V51 R12: z zatwierdzonej generacji (niezmiennej), nie z index.json, który mógł już podmienić inny zapis
                v2 = upgrade(json.loads((args.out / summary["snapshot"]["path"] / "index.json").read_bytes()), relations=relations,
                             public_revisions=set(args.public_revision))
            except ValueError as error:
                # v1 tej generacji jest już zapisane. Starsze v2 nie może przy nim zostać (odbiorca wybrałby je zamiast nowszego v1),
                # więc znika: odbiorca czyta v1, a odmowa jest widoczna w podsumowaniu.
                target.unlink(missing_ok=True)
                summary["v2"] = {"status": "REFUSED", "reason": str(error)[:200]}
            else:
                staged = args.v2_out / ".current.json.tmp"       # odbiorca widzi stary albo nowy plik, nigdy połowę
                try:
                    staged.write_text(_dump(v2), encoding="utf-8")
                    _replace_file(staged, target)
                finally:
                    staged.unlink(missing_ok=True)
                summary["v2"] = {"status": "WRITTEN", "relations_public": len(v2["relations"]["items"]), "valid_until": v2["valid_until"]}
    print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    import sys
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")      # zachodnia strona kodowa Windows nie ma polskich liter
    raise SystemExit(main())
