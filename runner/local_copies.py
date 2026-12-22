"""IND-009: niezależna, sprawdzona kopia bazy lokalnego harmonogramu i jej odtworzenie. Bez KV, Drive i sieci.

Kopia to katalog `gi-<kwadrans UTC>` z bazą źródeł, dziennikiem kwadransów i spisem KOPIA.json. Powstaje pod nazwą roboczą,
jest odczytywana z dysku i dopiero sprawdzona dostaje swoją nazwę, więc każdy widoczny katalog jest kompletny. Starsze kopie
znikają tylko wtedy, gdy dwie najnowsze zgadzają się ze swoimi sumami.
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile

from gi_sources.registry import DB_NAME, data_dir

LEDGER = "local-runtime.sqlite3"
MANIFEST = "KOPIA.json"
SCHEMA = "gi-local-copy/1"
NAME = re.compile(r"gi-\d{8}T\d{4}Z")
FILES = (DB_NAME, LEDGER)


class CopyError(RuntimeError):
    pass


def _open(path):
    # immutable: sprawdzenie nie zostawia obok kopii plików -wal i -shm.
    return closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True))


def _digest(path):
    with open(path, "rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _sync(path):
    handle = os.open(path, os.O_RDONLY)
    try:
        os.fsync(handle)
    finally:
        os.close(handle)


def _slots(path):
    """Pierwszy wiersz dziennika odróżnia bazy, które trafiłyby do jednego folderu; ostatni zakończony nazywa kopię."""
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        first = db.execute("SELECT slot, started_at FROM slots ORDER BY slot LIMIT 1").fetchone()
        last = db.execute("SELECT max(slot) FROM slots WHERE status<>'RUNNING'").fetchone()[0]
    return first and f"{first[0]} {first[1]}", last


def _origin(copy):
    try:
        return json.loads((copy / MANIFEST).read_text(encoding="utf-8")).get("origin")
    except (OSError, ValueError, AttributeError):
        return None                                              # uszkodzoną zgłosi check()


def _remove(copy):
    """Najpierw znika nazwa, potem pliki: przerwane usuwanie nie zostawia czegoś, co wygląda jak kopia."""
    leaving = copy.with_name(f".{copy.name}.czesc")
    os.rename(copy, leaving)
    shutil.rmtree(leaving)


def copies(folder):
    """Kompletne kopie od najnowszej (nazwa zaczyna się od daty)."""
    return sorted((p for p in Path(folder).iterdir() if NAME.fullmatch(p.name) and p.is_dir()), reverse=True)


def check(copy):
    """Spis kopii, której pliki zgadzają się z sumami, a obie bazy otwierają się i są spójne; inaczej CopyError."""
    try:
        manifest = json.loads((copy / MANIFEST).read_text(encoding="utf-8"))
        if manifest["schema"] != SCHEMA or any(_digest(copy / name) != manifest["sha256"][name] for name in FILES):
            raise CopyError("LOCAL_COPY_DAMAGED")
        for name in FILES:
            with _open(copy / name) as db:
                if db.execute("PRAGMA quick_check").fetchone()[0] != "ok" or db.execute("PRAGMA foreign_key_check").fetchone():
                    raise CopyError("LOCAL_COPY_DAMAGED")
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as error:
        raise CopyError("LOCAL_COPY_DAMAGED") from error
    return manifest


def _rotate(folder, keep):
    """Zostaje `keep` najnowszych kopii. Dopóki dwie najnowsze nie są dobre, nic nie znika. Zwraca nazwy uszkodzonych."""
    present, damaged = copies(folder), []
    for copy in present[:2]:
        try:
            check(copy)
        except CopyError:
            damaged.append(copy.name)
    for old in [] if damaged else present[keep:]:
        _remove(old)
    return damaged


def make(directory, folder, *, hours, keep):
    """Kopia ostatniego zakończonego kwadransa, jeżeli od poprzedniej minęło co najmniej `hours` godzin."""
    source, folder = data_dir(str(directory)), Path(folder).resolve()
    if not folder.is_dir():
        raise CopyError("LOCAL_COPY_FOLDER_MISSING")            # np. dysk nie jest podłączony; nie tworzymy go po cichu
    if folder.is_relative_to(source):
        raise CopyError("LOCAL_COPY_FOLDER_INSIDE_DATA")
    origin, slot = _slots(source / LEDGER)
    if slot is None:
        return {"copy": "WAITING"}                               # żaden kwadrans się jeszcze nie zakończył
    moment, earlier = datetime.fromtimestamp(slot, timezone.utc), copies(folder)
    if earlier:
        if _origin(earlier[0]) not in (origin, None):
            raise CopyError("LOCAL_COPY_FOLDER_OF_ANOTHER_STORE")
        newest = datetime.strptime(earlier[0].name, "gi-%Y%m%dT%H%MZ").replace(tzinfo=timezone.utc)
        if moment <= newest or (moment - newest).total_seconds() < hours * 3600:
            return {"copy": "CURRENT", "name": earlier[0].name}
    for abandoned in folder.glob(".gi-*.czesc"):               # po przerwaniu; pracuje tu jeden proces (blokada katalogu danych)
        shutil.rmtree(abandoned)
    _rotate(folder, keep)                                      # zmniejszenie --copies-keep zwalnia miejsce, zanim będzie potrzebne
    work = Path(tempfile.mkdtemp(prefix=".gi-", suffix=".czesc", dir=folder))
    try:
        for name in FILES:
            with closing(sqlite3.connect((source / name).as_uri() + "?mode=ro", uri=True)) as live, closing(sqlite3.connect(work / name)) as target:
                live.backup(target)                              # jeden zatwierdzony stan, także gdy ktoś właśnie zapisuje
            _sync(work / name)
        with _open(work / DB_NAME) as db:
            records = db.execute("SELECT count(*) FROM record_revisions").fetchone()[0]
            observations = db.execute("SELECT count(*) FROM observations").fetchone()[0]
        manifest = {"schema": SCHEMA, "slot": slot, "origin": origin, "revisions": records, "observations": observations,
                    "sha256": {name: _digest(work / name) for name in FILES}}
        (work / MANIFEST).write_text(json.dumps(manifest, indent=1) + "\n", encoding="utf-8")
        _sync(work / MANIFEST)
        _sync(work)
        check(work)
        final = folder / moment.strftime("gi-%Y%m%dT%H%MZ")
        os.rename(work, final)
        _sync(folder)
    except BaseException:
        shutil.rmtree(work, ignore_errors=True)
        raise
    damaged = _rotate(folder, keep)
    return {"copy": "SAVED", "name": final.name, "revisions": records, "observations": observations,
            "same_disk": folder.stat().st_dev == source.stat().st_dev, **({"damaged": damaged} if damaged else {})}


def restore(folder, directory):
    """Najnowsza dobra kopia do nowego katalogu danych. Uszkodzone są wymieniane i pomijane, istniejące dane nigdy nie są zastępowane."""
    folder, target = Path(folder).resolve(), data_dir(str(directory))
    if not folder.is_dir():
        raise CopyError("LOCAL_COPY_FOLDER_MISSING")
    if target.exists() and (not target.is_dir() or any(target.iterdir())):
        raise CopyError("LOCAL_RUNTIME_DIRECTORY_NOT_EMPTY")
    damaged = []
    for copy in copies(folder):
        try:
            manifest = check(copy)
        except CopyError:
            damaged.append(copy.name)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        work = Path(tempfile.mkdtemp(prefix=f".{target.name}-", dir=target.parent))
        try:
            for name in FILES:
                shutil.copyfile(copy / name, work / name)
                _sync(work / name)
                if _digest(work / name) != manifest["sha256"][name]:
                    raise CopyError("LOCAL_COPY_READBACK")
            _sync(work)
            os.rename(work, target)                              # katalog docelowy pojawia się od razu w całości
            _sync(target.parent)
        except BaseException:
            shutil.rmtree(work, ignore_errors=True)
            raise
        return {"restore": "RESTORED_FROM_OLDER_COPY" if damaged else "RESTORED", "name": copy.name, "revisions": manifest["revisions"],
                "observations": manifest["observations"], "damaged": damaged}
    raise CopyError("LOCAL_COPY_NONE_USABLE")
