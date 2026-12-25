"""IND-009: niezależna, sprawdzona kopia bazy lokalnego harmonogramu i jej odtworzenie. Bez KV, Drive i sieci.

Kopia to katalog `gi-<kwadrans UTC>` z bazą źródeł, dziennikiem kwadransów i spisem KOPIA.json. Powstaje pod nazwą roboczą,
jest odczytywana z dysku i dopiero sprawdzona dostaje swoją nazwę, więc każdy widoczny katalog jest kompletny. Znika tylko
wcześniejszy stan tej samej bazy, i to dopiero wtedy, gdy dwie jej najnowsze kopie zgadzają się ze swoimi sumami i ten program je
otworzy. Kopia, w której właściciel położył plik ZACHOWAJ, nie znika nigdy.
"""
from __future__ import annotations

from contextlib import closing, contextmanager, suppress
from datetime import datetime, timezone
import glob
import hashlib
from itertools import takewhile
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import stat

from gi_sources.registry import DB_NAME, data_dir
from gi_sources.store import utc_text
from runner import local_windows
from runner.dbstore import schema_problem

LEDGER = "local-runtime.sqlite3"
MANIFEST = "KOPIA.json"
SCHEMA = "gi-local-copy/1"
LEDGER_VERSION = 1
LAST_RESULTS = "CREATE TABLE IF NOT EXISTS last_results (what TEXT PRIMARY KEY, at TEXT NOT NULL, result TEXT NOT NULL)"
KEEP = "ZACHOWAJ"
NAME = re.compile(r"gi-\d{8}T\d{4}Z")
FILES = (DB_NAME, LEDGER)
WORK_FILES = {MANIFEST, *(name + end for name in FILES for end in ("", "-journal", "-wal", "-shm"))}   # końcówki dodaje SQLite; zostają po zabitym procesie
UNREADABLE = (OSError, ValueError, KeyError, TypeError, RecursionError, sqlite3.Error)   # ValueError: także napis, którego nie da się zdekodować; RecursionError: spis z tysiącami nawiasów


class CopyError(RuntimeError):
    def __init__(self, code, names=(), help=""):
        super().__init__(code)
        self.names, self.help = list(names), help                # kopie, o które chodzi, i co zrobić


def no_access(error):
    """Czy system nie daje temu kontu pliku albo katalogu. Zwykle założyło go inne konto (poprzedni komputer, system od nowa), a na
    Windows może go też trzymać inny program. Sam PermissionError nie wystarcza: Windows zgłasza tak również błąd odczytu sektora."""
    return isinstance(error, PermissionError) and getattr(error, "winerror", None) in (None, 5, 32)


def not_read(copy, error):
    """Czy system nie oddał bajtów kopii (nośnik, sieć), więc nic o nich nie wiadomo. Brak pliku to wiadomość dopiero wtedy, gdy lista plików
    kopii daje się odczytać i go nie ma: tak samo nazywa się też dysk albo udział, który właśnie zniknął. SQLite czyta dopiero plik o dobrej
    sumie, a pod tą sumą kopia była sprawdzona, zanim dostała nazwę: jego błąd nie świadczy więc o innych bajtach."""
    if isinstance(error, FileNotFoundError):
        try:
            return {MANIFEST, *FILES} <= set(os.listdir(copy))
        except OSError:
            return True
    return isinstance(error, (OSError, sqlite3.Error))


@contextmanager
def permitted(code, kind=CopyError):
    """Odmowa dostępu pod własną nazwą: nie znaczy ani „uszkodzone”, ani „nie ma”."""
    try:
        yield
    except PermissionError as error:
        if no_access(error):
            raise kind(code) from error
        raise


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


def _workplace(parent, prefix):
    """Katalog roboczy tylko dla tego konta. Nie mkdtemp: na Windows w folderze bez prawa zapisu starsze wydania Pythona 3.13 próbują
    kolejnych nazw bez końca, zajmując procesor."""
    work = parent / f"{prefix}{secrets.token_hex(8)}.czesc"
    work.mkdir(mode=0o700)
    return work


def _rename(source, target):
    (local_windows.move if os.name == "nt" else os.rename)(source, target)


def _history(db):
    """Zakończone kwadranse. Taki wiersz już się nie zmienia, więc dziennik wcześniejszego stanu bazy to początek jej dziennika."""
    return db.execute("SELECT slot, started_at, finished_at, status, missed_slots, counts, error FROM slots WHERE status<>'RUNNING' ORDER BY slot").fetchall()


def _name(folder):
    """Ścieżka do zapisu w bazie. Na Linuksie może mieć bajty spoza UTF-8, których baza nie przyjmie: zapisujemy je jako \\xNN."""
    return os.fsencode(folder).decode("utf-8", "backslashreplace")


def _known(db, folder):
    """Kopie w tym folderze, które ta baza zapisała albo pominęła jako uszkodzone: z jej dziennika (_remember) i z ostatniego wyniku, bo tylko
    on mówi o pominiętych przez restore i o kopiach sprzed wprowadzenia tego spisu."""
    known = set()
    with suppress(sqlite3.Error):                                # dziennik z wcześniejszej wersji nie ma tej tabeli
        known.update(name for name, in db.execute("SELECT name FROM known_copies WHERE folder=?", (_name(folder),)))
    with suppress(*UNREADABLE):                                  # bez harmonogramu nie ma takiego wpisu
        last = json.loads(db.execute("SELECT result FROM last_results WHERE what='copy'").fetchone()[0])
        if Path(last["copies_to"]).resolve() == folder:
            known.update((last.get("name"), *last.get("damaged", ())))
    return known


def _remember(source, folder, names):
    """Dopisuje kopie do spisu znanych. Własna, która przestanie się czytać, nie da się już rozpoznać po treści, a nie może zatrzymać następnych."""
    with suppress(OSError, sqlite3.Error):                       # brak tego wpisu nie może zatrzymać kopii
        with closing(sqlite3.connect((source / LEDGER).as_uri() + "?mode=rw", uri=True)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS known_copies (folder TEXT NOT NULL, name TEXT NOT NULL, PRIMARY KEY (folder, name))")
            db.executemany("INSERT OR IGNORE INTO known_copies VALUES(?,?)", [(_name(folder), name) for name in names])


def _regular(copy, name):
    # Nie otwieraj dowiązania poza kopię ani np. potoku, który może zablokować odtwarzanie.
    return stat.S_ISREG((copy / name).lstat().st_mode)


def _manifest(copy, dated=True):
    """Spis kopii. O kopii decydują sumy obu plików; liczby są tylko do pokazania po odtworzeniu, więc nie mają własnej sumy."""
    if not all(_regular(copy, name) for name in (MANIFEST, *FILES)):
        raise ValueError(MANIFEST)
    manifest = json.loads((copy / MANIFEST).read_text(encoding="utf-8"))
    if manifest["schema"] != SCHEMA or any(type(manifest[name]) is not int for name in ("slot", "revisions", "observations")):
        raise ValueError(MANIFEST)
    # Katalog roboczy nie ma jeszcze daty. Gotowe kopie są sortowane według nazwy.
    if dated and NAME.fullmatch(copy.name) and taken_at(copy.name).timestamp() != manifest["slot"]:
        raise ValueError(MANIFEST)
    return manifest


def _ours(copy, history):
    """Czy kopia to wcześniejszy stan tej bazy. Nie jest nim kopia innej bazy ani drugiej gałęzi: bazy odtworzonej z tej samej
    kopii, która dalej zbierała osobno. Dziennik nieczytelny albo niezgodny ze swoją sumą: też nie, bo po uszkodzeniu mógłby
    udawać wcześniejszy stan."""
    try:
        if _manifest(copy)["sha256"][LEDGER] != _digest(copy / LEDGER):
            return False
        with _open(copy / LEDGER) as db:
            own = _history(db)
    except UNREADABLE:
        return False
    return bool(own) and own == history[:len(own)]


def _state(copy, history, unread="DAMAGED"):
    """OK: wcześniejszy stan tej bazy. OTHER_STORE: dobra kopia z inną historią. Pozostałe jak verdict(). Dziennik dobrej kopii jest
    czytany drugi raz, zanim będzie uznana za obcą: jeden nieudany odczyt nie świadczy o innej historii."""
    if _ours(copy, history):
        return "OK"
    state = verdict(copy, unread)
    return "OTHER_STORE" if state == "OK" and not _ours(copy, history) else state


def _refuse_foreign(present, history, code):
    """Dobra kopia z inną historią zatrzymuje pracę, zamiast po cichu zniknąć albo zostać odtworzona za właściwą; tak samo ta, która
    zamknęła się przed tym kontem dopiero teraz. Uszkodzona nie zatrzymuje: po odtworzeniu ze starszej zostaje w folderze. Zwraca stan
    każdej; UNREADABLE to ta, której bajtów system nie oddał: może być dobra i cudza."""
    state = {copy: _state(copy, history, "UNREADABLE") for copy in present}
    if closed := [copy.name for copy in present if state[copy] == "NO_ACCESS"]:
        raise CopyError("LOCAL_COPY_NO_ACCESS", closed)
    if "OTHER_STORE" in state.values():
        raise CopyError(code, [copy.name for copy in present if state[copy] != "OK"])
    return state


def _closed(copy):
    """Czy temu kontu nie wolno otworzyć plików kopii. Na Windows każda ma własną listę dostępu, więc nie otworzy ich konto z nowego
    komputera ani to samo po instalacji od nowa. O stanie kopii nic to nie mówi; brak pliku i błąd nośnika oceni check()."""
    try:
        for name in (MANIFEST, *FILES):
            if not _regular(copy, name):
                continue
            (local_windows.reader(copy / name) if os.name == "nt" else open(copy / name, "rb")).close()
    except OSError as error:
        return no_access(error)
    return False


@contextmanager
def _reading(copy):
    """Odczyt kopii, który nie udał się dlatego, że to konto nie może jej teraz otworzyć, ma własną nazwę: o jej stanie nic nie wiadomo."""
    try:
        yield
    except UNREADABLE as error:
        if _closed(copy):
            raise CopyError("LOCAL_COPY_NO_ACCESS", [copy.name]) from error
        raise


def _readable(folder):
    """Kopie w folderze. Jedna zamknięta przed tym kontem zatrzymuje pracę: nie wiadomo, czyja jest ani czy jest dobra, więc nowe nie
    mogą powstawać obok niej, a przy odtwarzaniu starsza nie może jej po cichu zastąpić."""
    with permitted("LOCAL_COPY_NO_ACCESS"):
        if not folder.is_dir():
            raise CopyError("LOCAL_COPY_FOLDER_MISSING")         # np. dysk nie jest podłączony; nie tworzymy go po cichu
        try:
            present = copies(folder)
        except OSError as error:
            if no_access(error):
                raise
            raise CopyError("LOCAL_COPY_FOLDER_UNREADABLE") from error
    if closed := [copy.name for copy in present if _closed(copy)]:
        raise CopyError("LOCAL_COPY_NO_ACCESS", closed)
    return present


def _own_files(directory):
    """Pliki katalogu, jeżeli wszystkie zapisał program; None, gdy leży tu coś jeszcze."""
    files = list(directory.iterdir())
    return None if any(p.name not in WORK_FILES or p.is_symlink() or not p.is_file() for p in files) else files


def _discard(folder, prefix, *, rotation=False):
    """Sprzątaj tylko pliki GI. Sam prefiks i końcówka .czesc nie dowodzą, że katalog należy do nas."""
    left = []
    for work in folder.glob(f"{glob.escape(prefix)}*.czesc"):
        suffix = work.name[len(prefix):-len(".czesc")]
        generated = re.fullmatch(r"[0-9a-f]{16}|[a-z0-9_]{8}", suffix)            # drugi zapis: wersje do 23 XII 2026 (mkdtemp)
        rotated = rotation and NAME.fullmatch(work.name[1:-len(".czesc")])
        try:
            if work.is_symlink() or work.is_junction() or not work.is_dir():
                continue
            if not (generated or rotated):
                if rotation and not any(work.iterdir()):
                    work.rmdir()  # pusty katalog po starszej wersji w folderze kopii
                continue
            files = _own_files(work)
            if files is None:
                left.append(work.name)
                continue
            for path in files:                                   # tylko sprawdzone; dopisany w tej chwili zatrzyma rmdir
                path.unlink()
            work.rmdir()
        except OSError:
            left.append(work.name)
    return left


def copies(folder):
    """Kompletne kopie od najnowszej (nazwa zaczyna się od daty)."""
    return sorted((p for p in Path(folder).iterdir() if NAME.fullmatch(p.name) and p.is_dir() and not (p.is_symlink() or p.is_junction())), reverse=True)


def kept(copy):
    """Czy właściciel kazał tę kopię zachować: leży w niej plik ZACHOWAJ (także ZACHOWAJ.txt, bo tak zakłada go Eksplorator Windows).
    Gdy nie da się tego odczytać, też: usunięcia nie da się cofnąć."""
    try:
        return any(name.upper().startswith(KEEP) for name in os.listdir(copy))
    except OSError:
        return True


def taken_at(name):
    """Kwadrans, którego stan jest w kopii o tej nazwie."""
    return datetime.strptime(name, "gi-%Y%m%dT%H%MZ").replace(tzinfo=timezone.utc)


def check(copy, dated=True):
    """Spis kopii, której pliki zgadzają się z sumami, a obie bazy otwierają się i są spójne; inaczej CopyError. `dated`: także data w nazwie."""
    try:
        with _reading(copy):
            manifest = _manifest(copy, dated)
            if any(_digest(copy / name) != manifest["sha256"][name] for name in FILES):
                raise CopyError("LOCAL_COPY_DAMAGED")
            for name in FILES:
                with _open(copy / name) as db:
                    if (said := db.execute("PRAGMA quick_check").fetchone()[0]) != "ok":
                        raise sqlite3.DatabaseError(said)        # także błąd odczytu: SQLite podaje go tu jako tekst
                    if db.execute("PRAGMA foreign_key_check").fetchone():
                        raise CopyError("LOCAL_COPY_DAMAGED")
    except UNREADABLE as error:
        raise CopyError("LOCAL_COPY_DAMAGED") from error
    return manifest


def verdict(copy, unread="DAMAGED"):
    """OK, DAMAGED albo NO_ACCESS: zamknięta przed tym kontem. `unread`: jak nazwać tę, której bajtów system nie oddał."""
    try:
        check(copy)
    except CopyError as error:
        state = str(error).removeprefix("LOCAL_COPY_")
        return unread if state == "DAMAGED" and not_read(copy, error.__cause__) else state
    return "OK"


def states(directory, folder):
    """Stan każdej kopii do pokazania, od najnowszej; OTHER_STORE i NO_ACCESS zatrzymują kopiowanie. Gdy bazy już nie ma, porównanie
    jest z najnowszą dobrą kopią, tak jak przy odtwarzaniu. Gdy jest, ale jej dziennika nie da się odczytać, nie ma z czym porównać
    dobrych kopii ani z czego robić nowych: STORE_UNREADABLE. SCHEMA_UNSUPPORTED: cała, ale z innej wersji programu; `restore` jej odmówi."""
    with permitted("LOCAL_COPY_NO_ACCESS"):
        present = copies(Path(folder).resolve())
    ledger, state, history = data_dir(str(directory)) / LEDGER, {copy: verdict(copy) for copy in present}, None
    usable = [copy for copy in present if state[copy] == "OK"]
    try:
        with closing(sqlite3.connect(ledger.as_uri() + "?mode=ro", uri=True)) as db:
            history = _history(db)
    except UNREADABLE:
        with suppress(PermissionError):                          # katalog danych zamknięty przed tym kontem: baza może tam być
            if usable and not ledger.exists():
                with _reading(usable[0]), _open(usable[0] / LEDGER) as db:
                    history = _history(db)
    told = {copy: state[copy] if copy not in usable else "STORE_UNREADABLE" if history is None else _state(copy, history) for copy in present}
    return {copy.name: _restorable(copy) if told[copy] == "OK" else told[copy] for copy in present}


def _rotate(folder, keep, history):
    """Zostaje `keep` najnowszych kopii tej bazy, każda zachowana przez właściciela (poza tą liczbą) i nic z przerwanych. Dopóki dwie
    najnowsze nie są dobre i zgodne z tą wersją programu, żadna nie znika, a kopia, której historii ta baza nie zawiera, nie znika nigdy. Zwraca nazwy uszkodzonych
    i tego, czego nie dało się usunąć."""
    present, stuck = copies(folder), []
    ours = [copy for copy in present if _ours(copy, history)]
    stay = [copy for copy in ours if kept(copy)]                 # ta zostaje na lata, więc jej uszkodzenie też musi być widoczne
    state = {copy: verdict(copy) for copy in present if copy not in ours[2:] or copy in stay}
    # Zgodne sumy nie wystarczą, jeżeli restore odmówi otwarcia obu baz.
    try:
        safe = all(state[copy] == "OK" and not _schema_problem(copy) for copy in ours[:2])
    except (CopyError, *UNREADABLE):
        safe = False
    for old in [copy for copy in ours if copy not in stay][keep:] if safe else []:
        if kept(old):                                            # znak położony w czasie sprawdzania pozostałych też działa
            continue
        try:
            if _own_files(old) is None:                          # zostaje cała, widoczna i zdatna do odtworzenia
                stuck.append(old.name)
                continue
            _rename(old, old.with_name(f".{old.name}.czesc"))    # najpierw nazwa, potem pliki: po przerwaniu nic nie wygląda jak kopia
        except OSError:
            stuck.append(old.name)
    return [copy.name for copy in present if state.get(copy) == "DAMAGED"], stuck + _discard(folder, ".gi-", rotation=True)


def make(directory, folder, *, hours, keep):
    """Kopia ostatniego zakończonego kwadransa, jeżeli od poprzedniej minęło co najmniej `hours` godzin."""
    source = data_dir(str(directory))
    try:
        folder = data_dir(str(folder))
    except ValueError as error:                                  # repozytorium programu jest publiczne
        raise CopyError("LOCAL_COPY_FOLDER_INSIDE_CHECKOUT") from error
    present = _readable(folder)
    if folder.is_relative_to(source):
        raise CopyError("LOCAL_COPY_FOLDER_INSIDE_DATA")
    with closing(sqlite3.connect((source / LEDGER).as_uri() + "?mode=ro", uri=True)) as db:
        history, known = _history(db), _known(db, folder)
    if not history:
        return {"copy": "WAITING"}                               # żaden kwadrans się jeszcze nie zakończył
    state = _refuse_foreign(present, history, "LOCAL_COPY_FOLDER_OF_ANOTHER_STORE")
    _remember(source, folder, [copy.name for copy in present if state[copy] == "OK" or copy.name in known])
    # Nieczytelna może być dobrą kopią innej bazy, więc nowa nie powstaje obok niej. Nie zatrzymuje, gdy ta baza ją zna albo gdy jest już
    # nowsza własna: przy dobrej cudzej by nie powstała.
    if unread := [copy.name for copy in takewhile(lambda copy: state[copy] != "OK", present)
                  if state[copy] == "UNREADABLE" and copy.name not in known]:
        raise CopyError("LOCAL_COPY_UNREADABLE", unread)
    # _ours potwierdza tylko dziennik. Odstęp liczymy od pierwszej całej kopii.
    for candidate in present:
        if state[candidate] == "OK":
            state[candidate] = verdict(candidate)
            if state[candidate] == "NO_ACCESS":
                raise CopyError("LOCAL_COPY_NO_ACCESS", [candidate.name])
            if state[candidate] == "OK":
                break
    damaged = [copy for copy in present if state[copy] != "OK"]
    moment, earlier = datetime.fromtimestamp(history[-1][0], timezone.utc), [copy for copy in present if copy not in damaged]
    final = folder / moment.strftime("gi-%Y%m%dT%H%MZ")
    if final in damaged:
        raise CopyError("LOCAL_COPY_DAMAGED", [final.name])      # nazwę zajmuje uszkodzona; następny kwadrans zrobi nową
    if earlier:
        newest = taken_at(earlier[0].name)
        if moment == newest or (moment - newest).total_seconds() < hours * 3600:
            return {"copy": "CURRENT", "name": earlier[0].name}
    with permitted("LOCAL_COPY_NO_ACCESS"):                      # folder tylko do odczytu
        _rotate(folder, keep, history)                           # zmniejszenie --copies-keep zwalnia miejsce, zanim będzie potrzebne
        work, sums = _workplace(folder, ".gi-"), {}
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
        _remember(source, folder, [final.name])                  # przed zmianą nazwy: po przerwaniu nie zostaje kopia, której baza nie zna
        _rename(work, final)
        _sync(folder)
    except BaseException:
        shutil.rmtree(work, ignore_errors=True)
        raise
    damaged, left = _rotate(folder, keep, history)
    return {"copy": "SAVED", "name": final.name, "revisions": records, "observations": observations,
            "same_disk": folder.stat().st_dev == source.stat().st_dev, **({"damaged": damaged} if damaged else {}),
            **({"not_removed": left} if left else {})}


def _schema_problem(copy):
    with _reading(copy), _open(copy / DB_NAME) as db, _open(copy / LEDGER) as ledger:
        if (version := ledger.execute("PRAGMA user_version").fetchone()[0]) != LEDGER_VERSION:
            return f"dziennik kwadransów ma wersję {version}, obsługiwana {LEDGER_VERSION}"
        # run_slot zapisuje siedem wartości pozycyjnie. Sam SELECT po nazwach
        # nie wykrywa dodatkowej kolumny ani zmiany kolejności.
        columns = [row[1] for row in ledger.execute("PRAGMA table_info(slots)")]
        if columns != ["slot", "started_at", "finished_at", "status", "missed_slots", "counts", "error"]:
            return "układ kolumn dziennika kwadransów nie pasuje do zapisu slots"
        return schema_problem(db)


def _restorable(copy):
    """Stan dobrej kopii: czy ten program ją otworzy. Mogła się też zamknąć przed tym kontem od poprzedniego odczytu."""
    try:
        return "SCHEMA_UNSUPPORTED" if _schema_problem(copy) else "OK"
    except CopyError as error:
        return str(error).removeprefix("LOCAL_COPY_")
    except UNREADABLE:
        return verdict(copy)


def _require_schema(copy):
    """Kopia z innej wersji programu jest dobra, ale ten program by jej nie otworzył: odmowa, zanim zastąpi czyjąś działającą bazę.
    Starsza kopia nie może jej po cichu wyręczyć, bo właściciel straciłby nowsze dane, nie wiedząc o tym."""
    if problem := _schema_problem(copy):
        raise CopyError("LOCAL_COPY_SCHEMA_UNSUPPORTED", [copy.name],
                        f"Kopia jest cała, ale nie pasuje do tej wersji programu: {problem}. Niczego nie odtworzono. Użyj wersji, która ją zrobiła, albo nowszej.")


def _misdated(copy):
    """Kwadrans dobrej kopii, której ktoś zmienił datę w nazwie; None przy każdej innej. Spis nie ma sumy, więc kwadrans musi być też w dzienniku."""
    with suppress(*UNREADABLE):
        _manifest(copy)
        return None
    with suppress(CopyError, *UNREADABLE):
        slot = check(copy, dated=False)["slot"]
        with _open(copy / LEDGER) as db:
            if slot in {row[0] for row in _history(db)}:
                return slot
    return None


def _refuse_misdated(present, after=float("-inf")):
    """Dobra kopia nowsza niż `after`, ale z inną datą w nazwie: starsza nie może jej po cichu zastąpić, a właściciel usunąć jako uszkodzonej."""
    names = {copy.name: datetime.fromtimestamp(slot, timezone.utc).strftime("gi-%Y%m%dT%H%MZ")
             for copy in present if (slot := _misdated(copy)) is not None and slot > after}
    if names:
        taken = sorted({was for was in names.values() if (present[0].parent / was).exists()})
        raise CopyError("LOCAL_COPY_NAME_DATE", names, "Ta kopia jest dobra, ale jej katalog ma w nazwie inną datę niż zapisana w środku. Niczego nie "
                        "odtworzono. Nie usuwaj jej: przywróć nazwę i powtórz. " + "; ".join(f"{now} → {was}" for now, was in names.items()) + "."
                        + (f" Ta nazwa jest zajęta, więc najpierw przenieś poza folder kopii: {', '.join(taken)}." if taken else ""))


def _note_restore(ledger, status, name):
    """Wpis `restore` w dzienniku, zanim katalog danych dostanie swoją nazwę: bazy odtworzonej bez tego wpisu nie ma, także po zaniku
    zasilania. Kopia mogła powstać już po wcześniejszym odtworzeniu. Tamtej przerwy w odczytach ta baza też nie ma, więc zostaje w `earlier`."""
    with closing(sqlite3.connect(ledger.as_uri() + "?mode=rw", uri=True)) as db, db:
        db.execute(LAST_RESULTS)
        note = {"restore": status, "name": name}
        if before := db.execute("SELECT at, result FROM last_results WHERE what='restore'").fetchone():
            said = json.loads(before[1])
            note["earlier"] = [*said.get("earlier", []), {"at": before[0], "name": said["name"]}]
        db.execute("INSERT OR REPLACE INTO last_results VALUES('restore',?,?)", (utc_text(datetime.now(timezone.utc)), json.dumps(note)))


def restore(folder, directory):
    """Najnowsza dobra kopia do nowego katalogu danych. Uszkodzone są wymieniane i pomijane, istniejące dane nigdy nie są zastępowane."""
    folder, target = Path(folder).resolve(), data_dir(str(directory))
    present, damaged = _readable(folder), []
    with permitted("LOCAL_RUNTIME_NO_ACCESS"):
        if target.is_mount():
            raise CopyError("LOCAL_RUNTIME_DIRECTORY_IS_MOUNT_POINT")   # katalog powstaje przez zmianę nazwy; podaj podkatalog dysku
        if target.exists() and (not target.is_dir() or any(target.iterdir())):
            raise CopyError("LOCAL_RUNTIME_DIRECTORY_NOT_EMPTY")
    left = _discard(target.parent, f".{target.name}-")         # po przerwanym odtwarzaniu
    for copy in present:
        try:
            manifest = check(copy)
        except CopyError as error:
            if str(error) == "LOCAL_COPY_NO_ACCESS":
                raise
            damaged.append(copy.name)
            continue
        with _reading(copy), _open(copy / LEDGER) as db:         # najnowsza mogłaby być z innej bazy niż utracona; wybiera właściciel
            _refuse_foreign([other for other in present if other.name not in damaged], _history(db), "LOCAL_COPY_FOLDER_OF_SEVERAL_STORES")
        _refuse_misdated(present, after=manifest["slot"])
        _require_schema(copy)
        with permitted("LOCAL_RUNTIME_NO_ACCESS"):
            target.parent.mkdir(parents=True, exist_ok=True)
            work = _workplace(target.parent, f".{target.name}-")
        try:
            for name in FILES:
                with _reading(copy):
                    shutil.copyfile(copy / name, work / name)
                _sync(work / name)
                if _digest(work / name) != manifest["sha256"][name]:
                    raise CopyError("LOCAL_COPY_READBACK")
            status = "RESTORED_FROM_OLDER_COPY" if damaged else "RESTORED"
            _note_restore(work / LEDGER, status, copy.name)
            _sync(work / LEDGER)
            _sync(work)
            if os.name == "nt" and target.exists():
                target.rmdir()                                   # pusty; tu zmiana nazwy nie zastępuje nawet pustego
            _rename(work, target)                                # katalog docelowy pojawia się od razu w całości
            _sync(target.parent)
        except BaseException:
            shutil.rmtree(work, ignore_errors=True)
            raise
        return {"restore": status, "name": copy.name, "revisions": manifest["revisions"],
                "observations": manifest["observations"], "damaged": damaged, **({"not_removed": left} if left else {})}
    _refuse_misdated(present)
    raise CopyError("LOCAL_COPY_NONE_USABLE")
