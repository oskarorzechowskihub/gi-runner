"""IND-009: niezależna, sprawdzona kopia bazy lokalnego harmonogramu i jej odtworzenie. Bez KV, Drive i sieci.

Kopia to katalog `gi-<kwadrans UTC>` z bazą źródeł, dziennikiem kwadransów i spisem KOPIA.json. Powstaje pod nazwą roboczą,
jest odczytywana z dysku i dopiero sprawdzona dostaje swoją nazwę, więc każdy widoczny katalog jest kompletny. Znika tylko
wcześniejszy stan tej samej bazy, i to dopiero wtedy, gdy dwie jej najnowsze kopie zgadzają się ze swoimi sumami.
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import glob
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile

from gi_sources.registry import DB_NAME, data_dir
from runner import local_windows

LEDGER = "local-runtime.sqlite3"
MANIFEST = "KOPIA.json"
SCHEMA = "gi-local-copy/1"
NAME = re.compile(r"gi-\d{8}T\d{4}Z")
FILES = (DB_NAME, LEDGER)
UNREADABLE = (OSError, ValueError, KeyError, TypeError, sqlite3.Error)   # ValueError: także napis, którego po uszkodzeniu nie da się zdekodować


class CopyError(RuntimeError):
    def __init__(self, code, names=()):
        super().__init__(code)
        self.names = list(names)                                 # kopie, o które chodzi


def _open(path):
    # immutable: sprawdzenie nie zostawia obok kopii plików -wal i -shm. Udział sieciowy Windows (file://serwer/udział) SQLite
    # przyjmuje tylko z pustą nazwą serwera, czyli jako ścieżkę //serwer/udział.
    uri = re.sub(r"^file://(?=[^/])", "file:////", path.as_uri())
    return closing(sqlite3.connect(uri + "?mode=ro&immutable=1", uri=True))


def _digest(path, *, written=False):
    """Suma tego, co jest na dysku. `written`: tego, co właśnie zapisaliśmy, czyli jeszcze z pamięci systemu."""
    if os.name == "nt" and not written:
        return local_windows.digest(path)
    with open(path, "rb") as stream:
        if not written:                                          # inaczej system oddałby bajty z pamięci, a nie z nośnika
            os.posix_fadvise(stream.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _sync(path):
    if os.name == "nt" and path.is_dir():                        # nazwy w katalogu utrwala tam _rename
        return
    handle = os.open(path, os.O_RDWR if os.name == "nt" else os.O_RDONLY)   # Windows utrwala tylko przez uchwyt do zapisu
    try:
        os.fsync(handle)
    finally:
        os.close(handle)


def _rename(source, target):
    (local_windows.move if os.name == "nt" else os.rename)(source, target)


def _history(db):
    """Zakończone kwadranse. Taki wiersz już się nie zmienia, więc dziennik wcześniejszego stanu bazy to początek jej dziennika."""
    return db.execute("SELECT slot, started_at, finished_at, status, missed_slots, counts, error FROM slots WHERE status<>'RUNNING' ORDER BY slot").fetchall()


def _manifest(copy):
    """Spis kopii. O kopii decydują sumy obu plików; liczby są tylko do pokazania po odtworzeniu, więc nie mają własnej sumy."""
    manifest = json.loads((copy / MANIFEST).read_text(encoding="utf-8"))
    if manifest["schema"] != SCHEMA or any(type(manifest[name]) is not int for name in ("slot", "revisions", "observations")):
        raise ValueError(MANIFEST)
    return manifest


def _ours(copy, history):
    """Czy kopia to wcześniejszy stan tej bazy. Nie jest nim kopia innej bazy ani drugiej gałęzi: bazy odtworzonej z tej samej
    kopii, która dalej zbierała osobno. Dziennik nieczytelny albo niezgodny ze swoją sumą: też nie, bo po uszkodzeniu mógłby
    udawać wcześniejszy stan."""
    try:
        if _digest(copy / LEDGER) != _manifest(copy)["sha256"][LEDGER]:
            return False
        with _open(copy / LEDGER) as db:
            own = _history(db)
    except UNREADABLE:
        return False
    return bool(own) and own == history[:len(own)]


def _state(copy, history):
    """OK: wcześniejszy stan tej bazy. OTHER_STORE: dobra kopia z inną historią. DAMAGED: pozostałe. Dziennik dobrej kopii jest
    czytany drugi raz, zanim będzie uznana za obcą: jeden nieudany odczyt nie świadczy o innej historii."""
    if _ours(copy, history):
        return "OK"
    return "DAMAGED" if not good(copy) else "OK" if _ours(copy, history) else "OTHER_STORE"


def _refuse_foreign(present, history, code):
    """Dobra kopia z inną historią zatrzymuje pracę, zamiast po cichu zniknąć albo zostać odtworzona za właściwą. Uszkodzona nie
    zatrzymuje: po odtworzeniu ze starszej zostaje w folderze."""
    state = {copy: _state(copy, history) for copy in present}
    foreign = [copy for copy in present if state[copy] != "OK"]
    if "OTHER_STORE" in state.values():
        raise CopyError(code, [copy.name for copy in foreign])
    return foreign


def _discard(unfinished):
    """Resztki pod nazwą roboczą. Pliku otwartego w innym programie Windows nie da usunąć: zostaje do następnego razu."""
    shutil.rmtree(unfinished, ignore_errors=os.name == "nt")


def _remove(copy):
    """Najpierw znika nazwa, potem pliki: przerwane usuwanie nie zostawia czegoś, co wygląda jak kopia. Na Windows kopia otwarta
    w innym programie zostaje do następnego razu, a nowe powstają dalej."""
    leaving = copy.with_name(f".{copy.name}.czesc")
    try:
        _rename(copy, leaving)
    except PermissionError:
        if os.name != "nt":
            raise
        return
    _discard(leaving)


def copies(folder):
    """Kompletne kopie od najnowszej (nazwa zaczyna się od daty)."""
    return sorted((p for p in Path(folder).iterdir() if NAME.fullmatch(p.name) and p.is_dir() and not (p.is_symlink() or p.is_junction())), reverse=True)


def check(copy):
    """Spis kopii, której pliki zgadzają się z sumami, a obie bazy otwierają się i są spójne; inaczej CopyError."""
    try:
        manifest = _manifest(copy)
        if any(_digest(copy / name) != manifest["sha256"][name] for name in FILES):
            raise CopyError("LOCAL_COPY_DAMAGED")
        for name in FILES:
            with _open(copy / name) as db:
                if db.execute("PRAGMA quick_check").fetchone()[0] != "ok" or db.execute("PRAGMA foreign_key_check").fetchone():
                    raise CopyError("LOCAL_COPY_DAMAGED")
    except UNREADABLE as error:
        raise CopyError("LOCAL_COPY_DAMAGED") from error
    return manifest


def good(copy):
    try:
        return bool(check(copy))
    except CopyError:
        return False


def states(directory, folder):
    """Stan każdej kopii do pokazania; OTHER_STORE zatrzymuje kopiowanie. Gdy bazy już nie ma, porównanie jest z najnowszą dobrą
    kopią, tak jak przy odtwarzaniu. Gdy jest, ale jej dziennika nie da się odczytać, nie ma z czym porównać dobrych kopii ani z
    czego robić nowych: STORE_UNREADABLE."""
    present, ledger = copies(Path(folder).resolve()), data_dir(str(directory)) / LEDGER
    usable = [copy for copy in present if good(copy)]
    try:
        with closing(sqlite3.connect(ledger.as_uri() + "?mode=ro", uri=True)) as db:
            history = _history(db)
    except UNREADABLE:
        if ledger.exists():
            return {copy.name: "STORE_UNREADABLE" if copy in usable else "DAMAGED" for copy in present}
        if usable:
            with _open(usable[0] / LEDGER) as db:
                history = _history(db)
    return {copy.name: _state(copy, history) if copy in usable else "DAMAGED" for copy in present}


def _rotate(folder, keep, history):
    """Zostaje `keep` najnowszych kopii tej bazy. Dopóki dwie najnowsze nie są dobre, nic nie znika, a kopia, której historii ta
    baza nie zawiera, nie znika nigdy. Zwraca nazwy uszkodzonych."""
    present = copies(folder)
    ours = [copy for copy in present if _ours(copy, history)]
    damaged = [copy for copy in ours[:2] if not good(copy)]
    for old in [] if damaged else ours[keep:]:
        _remove(old)
    return [copy.name for copy in present if copy in damaged or copy not in ours]


def make(directory, folder, *, hours, keep):
    """Kopia ostatniego zakończonego kwadransa, jeżeli od poprzedniej minęło co najmniej `hours` godzin."""
    source = data_dir(str(directory))
    try:
        folder = data_dir(str(folder))
    except ValueError as error:                                  # repozytorium programu jest publiczne
        raise CopyError("LOCAL_COPY_FOLDER_INSIDE_CHECKOUT") from error
    if not folder.is_dir():
        raise CopyError("LOCAL_COPY_FOLDER_MISSING")            # np. dysk nie jest podłączony; nie tworzymy go po cichu
    if folder.is_relative_to(source):
        raise CopyError("LOCAL_COPY_FOLDER_INSIDE_DATA")
    with closing(sqlite3.connect((source / LEDGER).as_uri() + "?mode=ro", uri=True)) as db:
        history = _history(db)
    if not history:
        return {"copy": "WAITING"}                               # żaden kwadrans się jeszcze nie zakończył
    present = copies(folder)
    damaged = _refuse_foreign(present, history, "LOCAL_COPY_FOLDER_OF_ANOTHER_STORE")
    moment, earlier = datetime.fromtimestamp(history[-1][0], timezone.utc), [copy for copy in present if copy not in damaged]
    final = folder / moment.strftime("gi-%Y%m%dT%H%MZ")
    if final in damaged:
        raise CopyError("LOCAL_COPY_DAMAGED", [final.name])      # nazwę zajmuje uszkodzona; następny kwadrans zrobi nową
    if earlier:
        newest = datetime.strptime(earlier[0].name, "gi-%Y%m%dT%H%MZ").replace(tzinfo=timezone.utc)
        if moment == newest or (moment - newest).total_seconds() < hours * 3600:
            return {"copy": "CURRENT", "name": earlier[0].name}
    for abandoned in folder.glob(".gi-*.czesc"):               # po przerwaniu; pracuje tu jeden proces (blokada katalogu danych)
        _discard(abandoned)
    _rotate(folder, keep, history)                             # zmniejszenie --copies-keep zwalnia miejsce, zanim będzie potrzebne
    work, sums = Path(tempfile.mkdtemp(prefix=".gi-", suffix=".czesc", dir=folder)), {}
    try:
        for name in FILES:
            with closing(sqlite3.connect((source / name).as_uri() + "?mode=ro", uri=True)) as live, closing(sqlite3.connect(work / name)) as target:
                live.backup(target)                              # jeden zatwierdzony stan, także gdy ktoś właśnie zapisuje
            sums[name] = _digest(work / name, written=True)      # check() porówna to z tym, co naprawdę zostało na dysku
            _sync(work / name)
        with _open(work / DB_NAME) as db:
            records = db.execute("SELECT count(*) FROM record_revisions").fetchone()[0]
            observations = db.execute("SELECT count(*) FROM observations").fetchone()[0]
        manifest = {"schema": SCHEMA, "slot": history[-1][0], "revisions": records, "observations": observations, "sha256": sums}
        (work / MANIFEST).write_text(json.dumps(manifest, indent=1) + "\n", encoding="utf-8")
        _sync(work / MANIFEST)
        _sync(work)
        check(work)
        _rename(work, final)
        _sync(folder)
    except BaseException:
        shutil.rmtree(work, ignore_errors=True)
        raise
    damaged = _rotate(folder, keep, history)
    return {"copy": "SAVED", "name": final.name, "revisions": records, "observations": observations,
            "same_disk": folder.stat().st_dev == source.stat().st_dev, **({"damaged": damaged} if damaged else {})}


def restore(folder, directory):
    """Najnowsza dobra kopia do nowego katalogu danych. Uszkodzone są wymieniane i pomijane, istniejące dane nigdy nie są zastępowane."""
    folder, target = Path(folder).resolve(), data_dir(str(directory))
    if not folder.is_dir():
        raise CopyError("LOCAL_COPY_FOLDER_MISSING")
    if target.is_mount():
        raise CopyError("LOCAL_RUNTIME_DIRECTORY_IS_MOUNT_POINT")   # katalog powstaje przez zmianę nazwy; podaj podkatalog dysku
    if target.exists() and (not target.is_dir() or any(target.iterdir())):
        raise CopyError("LOCAL_RUNTIME_DIRECTORY_NOT_EMPTY")
    present, damaged = copies(folder), []
    for abandoned in target.parent.glob(f".{glob.escape(target.name)}-*.czesc"):   # po przerwanym odtwarzaniu
        _discard(abandoned)
    for copy in present:
        try:
            manifest = check(copy)
        except CopyError:
            damaged.append(copy.name)
            continue
        with _open(copy / LEDGER) as db:                         # najnowsza mogłaby być z innej bazy niż utracona; wybiera właściciel
            _refuse_foreign([other for other in present if other.name not in damaged], _history(db), "LOCAL_COPY_FOLDER_OF_SEVERAL_STORES")
        target.parent.mkdir(parents=True, exist_ok=True)
        work = Path(tempfile.mkdtemp(prefix=f".{target.name}-", suffix=".czesc", dir=target.parent))
        try:
            for name in FILES:
                shutil.copyfile(copy / name, work / name)
                _sync(work / name)
                if _digest(work / name) != manifest["sha256"][name]:
                    raise CopyError("LOCAL_COPY_READBACK")
            _sync(work)
            if os.name == "nt" and target.exists():
                target.rmdir()                                   # pusty; tu zmiana nazwy nie zastępuje nawet pustego
            _rename(work, target)                                # katalog docelowy pojawia się od razu w całości
            _sync(target.parent)
        except BaseException:
            shutil.rmtree(work, ignore_errors=True)
            raise
        return {"restore": "RESTORED_FROM_OLDER_COPY" if damaged else "RESTORED", "name": copy.name, "revisions": manifest["revisions"],
                "observations": manifest["observations"], "damaged": damaged}
    raise CopyError("LOCAL_COPY_NONE_USABLE")
