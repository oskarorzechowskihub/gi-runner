"""Owner-controlled GI scheduler for a dedicated local data directory (Linux or Windows).

Reuses the existing gi_sources store, scheduler, quotas, parsers and audit.
No GitHub, KV, Drive, public publication, autostart, or network service.
One UTC slot at :04/:19/:34/:49; missed slots are recorded, not replayed.
"""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing, contextmanager, suppress
from datetime import datetime, timedelta, timezone
import errno
import json
import math
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time

from gi_sources.registry import DB_NAME, build_adapters, data_dir
from gi_sources.runner import DEFERRED_STATUS, SUCCESS_STATUSES, Scheduler
from gi_sources.store import SourceStore, StoreError, utc_text
from runner import local_windows
from runner.dbstore import schema_problem
from runner.local_copies import LEDGER, LEDGER_VERSION, CopyError, copies, kept, make, permitted, restore, states, taken_at

SLOT_SECONDS = 900
SLOT_OFFSET = 240
LOCK = "local-runtime.lock"
FULL = frozenset(("OK", "OK_NO_CHANGE"))
PARTIAL = frozenset(("PARTIAL", DEFERRED_STATUS))
DEFAULT_BUDGET = 750
MAX_BUDGET = 780  # reserve time before the next 15-minute boundary
NO_ANSWER_SLOTS = 4  # an hour: in normal work some source answers at least every half an hour
DELIVERY_TOOL = Path(__file__).resolve().parents[1] / "tools" / "gi_local_delivery.py"
DELIVERY_RIGHTS = ("rights-catalog", "rights-ledger", "rights-ledger-sha256")
STOP_SECONDS = 60
BREAKS_DAYS = 31
NO_ACCESS_HELP = ("System nie daje temu kontu dostępu do tych plików. Zwykle założyło je konto z poprzedniego komputera albo sprzed "
                  "instalacji systemu od nowa, rzadziej trzyma je inny program. O uszkodzeniu to nie świadczy, więc niczego nie usuwaj. "
                  "Co zrobić: README, „Nowy komputer albo Windows od nowa”.")


class LocalRuntimeError(RuntimeError):
    def __init__(self, code, help=""):
        super().__init__(code)
        self.help = help


class RuntimeBusy(LocalRuntimeError):
    pass


class StopRequested(KeyboardInterrupt):
    """Routine stop (systemd stop, host shutdown, timeout, closed terminal) handled like Ctrl+C."""


def _stop_requested(signum, _frame):
    raise StopRequested(signum)


def install_stop_signal():
    # Without a handler, SIGTERM ends Python without running finally blocks: the
    # scheduler lease (30 min) and the source lease stay in the store and the next
    # slots report BLOCKED until they expire. As with Ctrl+C, the source unit rolls
    # back (BaseException) and both leases are released; the RUNNING slot becomes
    # INTERRUPTED on the next start, never SUCCESS. A closed terminal (SIGHUP) is
    # the same stop, unless the process was started to outlive it (nohup). Windows
    # has Ctrl+Break (SIGBREAK) instead; there a closed window, "End task" and
    # logging off leave no time to clean up, so they are the same as a power cut.
    signal.signal(signal.SIGTERM, _stop_requested)
    for name in ("SIGHUP", "SIGBREAK"):
        if hasattr(signal, name) and signal.getsignal(getattr(signal, name)) != signal.SIG_IGN:
            signal.signal(getattr(signal, name), _stop_requested)


def now_utc():
    return datetime.now(timezone.utc)


def slot_for(moment: datetime) -> int:
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise ValueError("timezone-aware time required")
    seconds = math.floor(moment.timestamp())
    return ((seconds - SLOT_OFFSET) // SLOT_SECONDS) * SLOT_SECONDS + SLOT_OFFSET


def bounded(value, minimum, maximum, name):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not minimum <= value <= maximum:
        raise ValueError(f"{name} must be finite and in [{minimum}, {maximum}]")
    return value


@contextmanager
def process_lock(directory: Path):
    # A POSIX flock or a Windows byte lock survives a process suspension, but the
    # OS releases it on death, unlike an mtime/PID/TTL lock. Never unlink the file.
    if sys.platform not in ("linux", "win32"):
        raise LocalRuntimeError("LOCAL_RUNTIME_LINUX_OR_WINDOWS_ONLY")
    fd = os.open(directory / LOCK, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, PermissionError) as error:      # Linux, Windows
            raise RuntimeBusy("LOCAL_RUNTIME_ALREADY_RUNNING") from error
        yield
    finally:
        os.close(fd)


def check_private_directory(directory: Path):
    os.scandir(directory).close()       # closed to this account (PermissionError) is not the same as open to others
    if os.name == "nt":
        # A file moved here from another folder keeps its own access list, and Windows opens it by its full path
        # without asking about the folder, so both databases are checked too.
        private = all(local_windows.private(path) for path in (directory, directory / DB_NAME, directory / LEDGER) if path.exists())
    else:
        info = directory.stat()
        private = info.st_uid == os.geteuid() and not info.st_mode & 0o077
    if not private:
        raise LocalRuntimeError("LOCAL_RUNTIME_DIRECTORY_NOT_PRIVATE")


def checked_regular(path: Path):
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise LocalRuntimeError("LOCAL_RUNTIME_INVALID_FILE")


class LocalRuntime:
    """Exclusive supervisor for its own data directory; do not share with serve/run."""
    def __init__(self, directory, *, initialize=False, now=now_utc,
                 scheduler_factory=Scheduler, adapters=None, nature="REAL_PUBLIC_SOURCES",
                 budget=DEFAULT_BUDGET):
        self.directory = data_dir(str(directory))
        self.path = self.directory / DB_NAME
        self.ledger_path = self.directory / LEDGER
        self.initialize = initialize
        self.now = now
        self.scheduler_factory = scheduler_factory
        self.adapters = adapters
        self.nature = nature
        self.budget = bounded(budget, 60, MAX_BUDGET, "budget")
        self.lock = None
        self.journal = None

    @permitted("LOCAL_RUNTIME_NO_ACCESS", LocalRuntimeError)
    def __enter__(self):
        if not self.directory.is_dir():
            if not self.initialize:
                raise LocalRuntimeError("LOCAL_RUNTIME_NOT_INITIALIZED")
            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        check_private_directory(self.directory)
        self.lock = process_lock(self.directory)
        self.lock.__enter__()
        try:
            checked_regular(self.path)
            checked_regular(self.ledger_path)
            if self.ledger_path.exists() and not self.path.exists():
                raise LocalRuntimeError("LOCAL_RUNTIME_SOURCE_DB_MISSING")
            if not self.ledger_path.exists() and not self.initialize:
                raise LocalRuntimeError("LOCAL_RUNTIME_NOT_INITIALIZED")
            existed = self.path.exists()
            if existed:
                # Read-only validation BEFORE SourceStore could initialize a
                # zero-version/missing database. Never replace a lost DB.
                try:
                    with SourceStore(self.path, readonly=True) as store:
                        self._verify_source(store)
                except StoreError as error:                      # sam numer wersji schematu odrzuca już SourceStore
                    raise LocalRuntimeError("LOCAL_RUNTIME_SOURCE_SCHEMA", f"Bazę źródeł zapisała inna wersja programu albo jej plik jest pusty ({error}). Niczego w niej nie zmieniono. Pustą odtworzysz z kopii: restore.") from error
            else:
                with SourceStore(self.path, data_nature=self.nature) as store:
                    self._verify_source(store)
            fresh_ledger = not self.ledger_path.exists()
            self.journal = sqlite3.connect(self.ledger_path, timeout=5)
            self.journal.row_factory = sqlite3.Row
            if not fresh_ledger and self.journal.execute("PRAGMA user_version").fetchone()[0] != LEDGER_VERSION:
                raise LocalRuntimeError("LOCAL_RUNTIME_LEDGER_VERSION")
            self.journal.execute("PRAGMA journal_mode=WAL")
            self.journal.execute("PRAGMA synchronous=FULL")
            if fresh_ledger:
                with self.journal:
                    self.journal.execute("""CREATE TABLE slots (
                       slot INTEGER PRIMARY KEY,
                       started_at TEXT NOT NULL, finished_at TEXT,
                       status TEXT NOT NULL, missed_slots INTEGER NOT NULL,
                       counts TEXT NOT NULL, error TEXT)""")
                    self.journal.execute(f"PRAGMA user_version={LEDGER_VERSION}")
            if self.journal.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise LocalRuntimeError("LOCAL_RUNTIME_LEDGER_INTEGRITY")
            # Verify schema exists before accepting any work.
            self.journal.execute("SELECT slot, started_at, finished_at, status, missed_slots, counts, error FROM slots LIMIT 0")
            self._close_interrupted()
            return self
        except BaseException:
            self.__exit__(*sys.exc_info())
            raise

    def __exit__(self, *_exc):
        try:
            if self.journal is not None:
                self.journal.close()
                self.journal = None
        finally:
            if self.lock is not None:
                self.lock.__exit__(*_exc)
                self.lock = None

    def _verify_source(self, store):
        row = store.db.execute("SELECT value FROM meta WHERE key='data_nature'").fetchone()
        if not row or row[0] != self.nature:
            raise LocalRuntimeError("LOCAL_RUNTIME_DATA_NATURE_MISMATCH")
        if problem := schema_problem(store.db):
            raise LocalRuntimeError("LOCAL_RUNTIME_SOURCE_SCHEMA", f"Baza źródeł nie ma pełnego schematu tej wersji programu: {problem}. Niczego w niej nie zmieniono.")
        if not store.integrity() or store.db.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise LocalRuntimeError("LOCAL_RUNTIME_SOURCE_INTEGRITY")

    def _finish(self, slot, status, counts=None, error=None):
        with self.journal:
            result = self.journal.execute(
                "UPDATE slots SET finished_at=?,status=?,counts=?,error=? WHERE slot=? AND status='RUNNING'",
                (utc_text(self.now()), status, json.dumps(counts or {}, sort_keys=True), error, slot))
            if result.rowcount != 1:
                raise LocalRuntimeError("LOCAL_RUNTIME_LOST_SLOT")
        return {"slot": slot, "status": status, "counts": counts or {}, "error": error}

    def _close_interrupted(self):
        # Only this process holds the OS lock. A RUNNING row here means
        # a previous owner died; report uncertainty, never falsely mark
        # the prior slot successful or repeat it.
        with self.journal:
            self.journal.execute(
                "UPDATE slots SET status='INTERRUPTED',finished_at=?,error='PREVIOUS_PROCESS_INTERRUPTED' WHERE status='RUNNING'",
                (utc_text(self.now()),))

    def due(self):
        last = self.journal.execute("SELECT MAX(slot) FROM slots").fetchone()[0]
        return last is None or slot_for(self.now()) > last

    def run_slot(self):
        self._close_interrupted()
        moment = self.now()
        slot = slot_for(moment)
        with self.journal:
            last = self.journal.execute("SELECT slot,status FROM slots ORDER BY slot DESC LIMIT 1").fetchone()
            if last is not None and slot <= last["slot"]:
                # A ledger well ahead of the clock means one of them is wrong. Nothing is collected under a doubtful date,
                # so say it: otherwise harvesting would stand still, looking healthy, until that date.
                wrong_clock = {"error": "CLOCK_INCONSISTENT"} if last["slot"] - slot > SLOT_SECONDS else {}
                return {"slot": slot, "status": "NOT_DUE", "last_slot": last["slot"], "last_status": last["status"], **wrong_clock}
            missed = 0 if last is None else (slot - last["slot"]) // SLOT_SECONDS - 1
            self.journal.execute("INSERT INTO slots VALUES(?,?,NULL,'RUNNING',?,'{}',NULL)",
                                 (slot, utc_text(moment), missed))
        # The source database is authoritative for per-source due times and
        # records. We deliberately do not backfill calls for missed clock slots.
        status, counts, error_code = "FAILED", {}, None
        try:
            if not self.path.is_file():
                raise LocalRuntimeError("LOCAL_RUNTIME_SOURCE_DB_MISSING")
            # Refuse a replaced version-0 database rather than bootstrap it.
            with SourceStore(self.path, readonly=True) as check:
                self._verify_source(check)
            adapters = self.adapters if self.adapters is not None else build_adapters()
            with SourceStore(self.path) as store:
                scheduler = self.scheduler_factory(self.path, adapters, now=self.now)
                if not scheduler.acquire(store):
                    status, error_code = "BLOCKED", "SCHEDULER_ALREADY_RUNNING"
                else:
                    try:
                        # No registration writes until we own the scheduler lease.
                        scheduler.register(store)
                        # Budget remaining to the next UTC boundary, with at
                        # least 30 seconds reserve. Late invocations defer.
                        available = min(self.budget, slot + SLOT_SECONDS - 30 - self.now().timestamp())
                        if available < 60:
                            status, error_code = "PARTIAL", "SLOT_DEADLINE"
                        else:
                            results = scheduler.run_due(store, deadline_seconds=available)
                            counts = dict(Counter(item.status for item in results))
                            if not counts:
                                status = "IDLE"
                            elif set(counts) <= FULL:
                                status = "SUCCESS"
                            elif set(counts) <= FULL | PARTIAL:
                                status = "PARTIAL"
                            else:
                                status = "FAILED"
                            # Validate durable DB before the journal records the result.
                            self._verify_source(store)
                    finally:
                        scheduler.release(store)
        except Exception as error:
            status = "FAILED"
            error_code = str(error) if isinstance(error, LocalRuntimeError) else type(error).__name__
        # Journal failure is a hard failure, not another attempt to finish
        # the same slot. Never claim success if this commit fails.
        return {**self._finish(slot, status, counts, error_code), "missed_slots": missed}

    @staticmethod
    @contextmanager
    def _read(directory):
        """Rejestr kwadransów i baza źródeł (`source`), tylko do odczytu."""
        directory = data_dir(str(directory))
        path, source = directory / LEDGER, directory / DB_NAME
        with permitted("LOCAL_RUNTIME_NO_ACCESS", LocalRuntimeError):
            checked_regular(path)
            if not path.is_file():
                raise LocalRuntimeError("LOCAL_RUNTIME_NOT_INITIALIZED")
            check_private_directory(directory)
            checked_regular(source)
            if not source.is_file():
                raise LocalRuntimeError("LOCAL_RUNTIME_SOURCE_DB_MISSING")
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as con:
            con.row_factory = sqlite3.Row
            if con.execute("PRAGMA user_version").fetchone()[0] != LEDGER_VERSION:
                raise LocalRuntimeError("LOCAL_RUNTIME_LEDGER_VERSION")
            con.execute("ATTACH ? AS source", (source.as_uri() + "?mode=ro",))
            yield con

    @staticmethod
    def status(directory, *, limit=20):
        with LocalRuntime._read(directory) as con:
            return [dict(row, counts=json.loads(row["counts"])) for row in con.execute(
                "SELECT * FROM slots ORDER BY slot DESC LIMIT ?", (limit,))]

    @staticmethod
    def last_results(directory):
        """Ostatni wynik kopii (`copy`) i dostawy (`delivery`) zapisany przez remember(). Wspólną radę `status` podaje raz, na końcu."""
        with LocalRuntime._read(directory) as con:
            if not con.execute("SELECT 1 FROM main.sqlite_master WHERE name='last_results'").fetchone():
                return {}                                        # dziennik z wcześniejszej wersji albo bez kopii i dostaw
            return {what: {"at": at, **json.loads(result, object_hook=lambda said: {key: said[key] for key in said if key != "help"})}
                    for what, at, result in con.execute("SELECT what, at, result FROM main.last_results ORDER BY what")}

    @staticmethod
    def first_slot(directory):
        """Początek pierwszego kwadransa w rejestrze (UTC) albo None."""
        with LocalRuntime._read(directory) as con:
            slot = con.execute("SELECT MIN(slot) FROM slots").fetchone()[0]
        return None if slot is None else datetime.fromtimestamp(slot, timezone.utc)

    @staticmethod
    def collecting(directory, until):
        """Czy trwa jeszcze przebieg rozpoczęty najpóźniej o `until`: jego odczyty mogą należeć do okna, które się wtedy zamknęło.
        Wpis RUNNING bez działającego harmonogramu to przebieg przerwany (np. zanik zasilania), na który nie ma co czekać."""
        if not any(row["status"] == "RUNNING" and row["started_at"] <= utc_text(until) for row in LocalRuntime.status(directory, limit=1)):
            return False
        try:
            with process_lock(data_dir(str(directory))):
                return False
        except RuntimeBusy:
            return True

    @staticmethod
    def breaks(directory, since, until):
        """Okresy z (since, until], z których nie ma odczytów. NOT_RUNNING: kwadrans się nie odbył (komputer wyłączony, przebieg
        przerwany albo zablokowany). NO_ANSWER: przez godzinę lub dłużej nie odpowiedziało żadne źródło, choć próbowano
        (zwykle sieć tego komputera). O czasie sprzed rejestru (baza przejęta) mówią przebiegi źródeł zapisane w bazie."""
        first, end = slot_for(since) + SLOT_SECONDS, int(until.timestamp())
        answered, tried, idle = set(), set(), set()
        with LocalRuntime._read(directory) as con:
            for finished_at, success in con.execute(
                    "SELECT finished_at, status IN (?,?,?) FROM source.runs WHERE finished_at>? AND finished_at<=?",
                    (*SUCCESS_STATUSES, utc_text(since), utc_text(until))):
                (answered if success else tried).add(slot_for(datetime.fromisoformat(finished_at)))
            for slot, status, counts in con.execute(
                    "SELECT slot, status, counts FROM slots WHERE slot BETWEEN ? AND ? AND finished_at IS NOT NULL", (first, end)):
                counts = set(json.loads(counts)) - {DEFERRED_STATUS}
                (idle if status == "IDLE" else answered if counts & set(SUCCESS_STATUSES) else tried if counts else set()).add(slot)
        result = []
        for slot in range(first, end, SLOT_SECONDS):
            before = result[-1] if result and result[-1][1] == slot else [0, 0, None]
            if slot in answered or slot in idle and before[2] != "NO_ANSWER":
                continue
            cause = "NO_ANSWER" if slot in tried or slot in idle else "NOT_RUNNING"
            if before[2] == cause:
                before[1] += SLOT_SECONDS
            else:
                result.append([slot, slot + SLOT_SECONDS, cause])
        return [{"from": utc_text(datetime.fromtimestamp(start, timezone.utc)),
                 "to": utc_text(datetime.fromtimestamp(min(stop, end), timezone.utc)), "cause": cause}
                for start, stop, cause in result if cause == "NOT_RUNNING" or stop - start >= NO_ANSWER_SLOTS * SLOT_SECONDS]

    @staticmethod
    def recent_breaks(directory):
        """Wykaz nieprzeprowadzonych cykli: przerwy z ostatniego miesiąca, od pierwszego kwadransa w rejestrze do początku
        bieżącego, więc także ta, która jeszcze trwa. Lista kwadransów w `status` pokazuje tylko ostatnie godziny pracy."""
        first, current = LocalRuntime.first_slot(directory), datetime.fromtimestamp(slot_for(now_utc()), timezone.utc)
        if first is None:
            return []
        return LocalRuntime.breaks(directory, max(first, current - timedelta(days=BREAKS_DAYS)) - timedelta(seconds=1), current)

    @staticmethod
    def answered(directory, since, until):
        """Czy w (since, until] choć jedno źródło odpowiedziało, czyli czy wydanie z tego okna ma z czego powstać."""
        with LocalRuntime._read(directory) as con:
            return con.execute("SELECT 1 FROM source.runs WHERE status IN (?,?,?) AND finished_at>? AND finished_at<=? LIMIT 1",
                               (*SUCCESS_STATUSES, utc_text(since), utc_text(until))).fetchone() is not None

    @staticmethod
    def snapshot(directory):
        """Bajty bazy w jednym zatwierdzonym stanie, także gdy harmonogram właśnie zapisuje (kopia zapasowa SQLite), i czas
        ostatniego odczytu w tym stanie (UTC) albo None."""
        with tempfile.TemporaryDirectory() as temp:
            copy = Path(temp) / DB_NAME
            with closing(sqlite3.connect((data_dir(str(directory)) / DB_NAME).as_uri() + "?mode=ro", uri=True)) as live, \
                    closing(sqlite3.connect(copy)) as target:
                live.backup(target)
                read_at = target.execute("SELECT MAX(finished_at) FROM runs").fetchone()[0]
            return copy.read_bytes(), read_at


def remember(directory, what, result):
    """Ostatni wynik kopii i dostawy zostaje w dzienniku: pythonw nie ma gdzie go wypisać, więc pokazuje go `status`. Po CURRENT (nowa
    kopia nie była potrzebna) nadal widać, co powiedziała ostatnia zapisana, a po FAILED: która to była i co pominęła."""
    with suppress(OSError, ValueError, sqlite3.Error):           # brak tego wpisu nie może zatrzymać pobierania
        with closing(sqlite3.connect((data_dir(str(directory)) / LEDGER).as_uri() + "?mode=rw", uri=True)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS last_results (what TEXT PRIMARY KEY, at TEXT NOT NULL, result TEXT NOT NULL)")
            before = db.execute("SELECT result FROM last_results WHERE what=?", (what,)).fetchone()
            if before and (kept := {"CURRENT": ("damaged", "not_removed"), "FAILED": ("name", "damaged")}.get(result.get("copy"))):
                before = json.loads(before[0])
                if before.get("copies_to") == result.get("copies_to"):
                    result = {**result, **{key: before[key] for key in kept if key in before}}
            db.execute("INSERT OR REPLACE INTO last_results VALUES(?,?,?)", (what, utc_text(now_utc()), json.dumps(result, ensure_ascii=False)))


def deliver(args):
    """Przed kwadransem: dostawa zamkniętych wydań (tools/gi_local_delivery.py) w osobnym procesie, jeden wiersz wyniku na
    wydanie. Pierwsza próba po zamknięciu trafia więc na bazę dokładnie z chwili zamknięcia, także po nocy z wyłączonym
    komputerem. Błąd dostawy nie zatrzymuje pobierania; przed następnym kwadransem próba się powtarza i kończy to, co zapisano."""
    command = [sys.executable, str(DELIVERY_TOOL), "--data-dir", args.data_dir, "--folder", args.deliver_to]
    for name in DELIVERY_RIGHTS:
        value = getattr(args, name.replace("-", "_"))
        if value:
            command += ["--" + name, value]
    process = subprocess.Popen(command, stdout=subprocess.PIPE, text=True, encoding="utf-8")
    try:
        output = process.communicate()[0].strip()
    except BaseException:
        # Nie kill: narzędzie usuwa jeszcze prywatną kopię bazy. Na Windows to kill, ale tam Ctrl+C dostaje też samo narzędzie,
        # a odczyt powyżej kończy się dopiero razem z nim, czyli po sprzątaniu.
        process.terminate()
        try:
            process.wait(STOP_SECONDS)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        raise
    output = output or json.dumps({"delivery": "FAILED", "error": f"exit {process.returncode}"})
    print(output, flush=True)
    with suppress(ValueError):
        remember(args.data_dir, "delivery", {"editions": [json.loads(line) for line in output.split("\n")]})
    return process.returncode


def copy(args):
    """Po kwadransie: sprawdzona kopia bazy na innym nośniku (runner/local_copies.py), wynik w jednym wierszu. Błąd kopii nie
    zatrzymuje pobierania i nie rusza wcześniejszych kopii. Kod 1: nie powstała albo w folderze jest coś, czym trzeba się zająć."""
    try:
        result = make(args.data_dir, args.copies_to, hours=args.copy_hours, keep=args.copies_keep)
    except (CopyError, OSError, ValueError, sqlite3.Error) as error:
        name = str(error) if isinstance(error, CopyError) else getattr(error, "strerror", None) or getattr(error, "sqlite_errorname", None)
        result = {"copy": "FAILED", "error": name or type(error).__name__, **named(error)}
    print(json.dumps(result, ensure_ascii=False), flush=True)
    remember(args.data_dir, "copy", {**result, "copies_to": os.path.abspath(args.copies_to), "copy_hours": args.copy_hours})
    return int(result["copy"] == "FAILED" or "damaged" in result or "not_removed" in result)


def newest_copy(report, hours):
    """Najnowsza dobra kopia i jej wiek; NO_ACCESS, gdy najnowszej nie da się otworzyć i nie wiadomo, czy jest dobra;
    SCHEMA_UNSUPPORTED, gdy `restore` by jej odmówił, bo zrobiła ją inna wersja programu. TOO_OLD: minęły dwa
    odstępy między kopiami i godzina na sam kwadrans, więc cała następna przepadła. `cause`: NOT_RUNNING, gdy zestarzała się, kiedy
    harmonogram stał (np. wyłączony komputer); FAILED, gdy ostatnia próba się nie udała (powód w `last`); NOT_ATTEMPTED, gdy po
    ostatnim kwadransie próby nie było, np. zadanie nie ma --copies-to."""
    last = report.get("last", {}).get("copy", {})
    limit = 2 * last.get("copy_hours", hours) + 1                # odstęp, z którym pracuje harmonogram, a nie domyślny z tego wywołania
    name = next((name for name, state in report["copies"].items() if state in ("OK", "STORE_UNREADABLE", "NO_ACCESS", "SCHEMA_UNSUPPORTED")), None)
    if name and report["copies"][name] in ("NO_ACCESS", "SCHEMA_UNSUPPORTED"):
        return {"name": name, "state": report["copies"][name]}
    found, age = {"state": "NONE"}, math.inf
    if name:
        age = (now_utc() - taken_at(name)).total_seconds() / 3600
        found = {"name": name, "age_hours": round(age, 1), "limit_hours": limit,
                 "state": "CLOCK_INCONSISTENT" if age * 3600 < -SLOT_SECONDS else "TOO_OLD" if age > limit else "OK"}
    finished = [row for row in report["slots"] if row["status"] != "RUNNING"] if isinstance(report["slots"], list) else []
    if finished and age > limit:
        if name and finished[0]["slot"] + SLOT_SECONDS - taken_at(name).timestamp() < limit * 3600:
            found["cause"] = "NOT_RUNNING"                       # ostatni kwadrans skończył się, zanim kopia była za stara
        elif last.get("copy") == "FAILED":
            found["cause"] = "FAILED"
        elif last.get("at", "") < finished[0]["finished_at"]:
            found["cause"] = "NOT_ATTEMPTED"
    return found


def error_name(error):
    if isinstance(error, OSError) and error.errno == errno.ENOSPC:
        return "LOCAL_RUNTIME_DISK_FULL"
    return str(error) if isinstance(error, (LocalRuntimeError, CopyError)) else type(error).__name__


def named(error):
    """Kopie, o które chodzi, żeby właściciel wiedział, co przenieść, i co zrobić, gdy brakuje tylko prawa dostępu."""
    return {**({"copies": error.names} if getattr(error, "names", None) else {}),
            **({"help": text} if (text := NO_ACCESS_HELP if str(error).endswith("_NO_ACCESS") else getattr(error, "help", "")) else {})}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", required=True, help="dedicated private local directory, outside checkout")
    parser.add_argument("--initialize", action="store_true", help="explicitly create a new store/ledger or adopt validated existing store")
    parser.add_argument("--budget", type=float, default=DEFAULT_BUDGET)
    parser.add_argument("--poll", type=float, default=10)
    parser.add_argument("--deliver-to", metavar="FOLDER",
                        help="existing private folder: before each slot deliver the closed editions' editorial packages there")
    for name in DELIVERY_RIGHTS:
        parser.add_argument("--" + name, help="passed to tools/gi_local_delivery.py")
    parser.add_argument("--copies-to", metavar="FOLDER",
                        help="existing private folder, best on another disk: verified copies of the store; `restore` reads them")
    parser.add_argument("--copy-hours", type=float, default=6, help="time between copies")
    parser.add_argument("--copies-keep", type=int, default=8, help="how many copies stay (at least 2)")
    parser.add_argument("command", choices=("once", "watch", "status", "restore"))
    args = parser.parse_args(argv)
    # Private artifacts on the owner's host. Never write production
    # secrets or configure a service from this CLI.
    os.umask(0o077)
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):      # a Windows code page cannot write every character; pythonw has no streams
            stream.reconfigure(encoding="utf-8", errors="replace")
    install_stop_signal()
    try:
        bounded(args.poll, 1, 60, "poll")
        bounded(args.copy_hours, 0, 24, "copy-hours")          # each new copy re-reads the two newest, so damage shows within a day
        bounded(args.copies_keep, 2, 1000, "copies-keep")
        if args.command == "restore":
            if not args.copies_to:
                parser.error("restore needs --copies-to")
            result = restore(args.copies_to, args.data_dir)
            print(json.dumps(result))
            remember(args.data_dir, "copy", {**result, "copies_to": os.path.abspath(args.copies_to)})       # kopie pominięte teraz nie zatrzymają nowych
            # V51 R32: osobny, trwały wpis (kolejne kopie nadpisują "copy"): dostawa wydań zamkniętych po tej kopii nie potwierdzi kompletności
            remember(args.data_dir, "restore", {"restore": result["restore"], "name": result["name"]})
            return 0
        if args.command == "status":
            if args.initialize:
                parser.error("status is read-only")
            parts, report, code = {"slots": lambda: LocalRuntime.status(args.data_dir),
                                   "breaks": lambda: LocalRuntime.recent_breaks(args.data_dir),
                                   "last": lambda: LocalRuntime.last_results(args.data_dir)}, {}, 0
            if os.name == "nt":
                parts["privacy"] = lambda: local_windows.PRIVACY
            if args.copies_to:
                parts["copies"] = lambda: states(args.data_dir, args.copies_to)
                parts["kept_copies"] = lambda: [copy.name for copy in copies(args.copies_to) if report["copies"].get(copy.name) != "NO_ACCESS" and kept(copy)]
                parts["newest_copy"] = lambda: newest_copy(report, args.copy_hours)
            for part, read in parts.items():                     # each on its own: after losing a disk one of them is gone
                if part in ("breaks", "last", "privacy") and isinstance(report["slots"], dict):
                    continue                                     # the store cannot be read, and `slots` already says why
                if part in ("newest_copy", "kept_copies") and "error" in report["copies"]:
                    continue
                try:
                    report[part] = read()
                    code |= part == "copies" and any(state not in ("OK", "SCHEMA_UNSUPPORTED") for state in report[part].values())   # o tym drugim decyduje newest_copy
                    code |= part == "newest_copy" and report[part]["state"] != "OK"
                except (LocalRuntimeError, CopyError, ValueError, OSError, sqlite3.Error) as error:
                    if part == "slots" and not args.copies_to:
                        raise
                    report[part], code = {"error": error_name(error)}, 1
            if not report.get("last"):
                report.pop("last", None)                         # neither copying nor delivery is in use
            if not report.get("kept_copies"):
                report.pop("kept_copies", None)
            if "NO_ACCESS" in json.dumps(report):
                report["help"] = NO_ACCESS_HELP
            print(json.dumps(report, ensure_ascii=False))
            return int(code)
        with LocalRuntime(args.data_dir, initialize=args.initialize, budget=args.budget) as runtime:
            previous, delivered, uncopied = None, 0, 0
            while True:
                if args.deliver_to and (previous is None or runtime.due()):
                    delivered = deliver(args)
                result = runtime.run_slot()
                if result != previous:
                    print(json.dumps(result, ensure_ascii=False), flush=True)
                    if args.copies_to:
                        uncopied = copy(args)
                previous = result
                if args.command == "once":
                    effective_status = result.get("last_status") if result["status"] == "NOT_DUE" else result["status"]
                    failed = effective_status in ("FAILED", "BLOCKED", "INTERRUPTED") or result.get("error") == "CLOCK_INCONSISTENT"
                    return 1 if failed or delivered not in (0, 3) or uncopied else 0
                time.sleep(args.poll)
    except KeyboardInterrupt:
        return 0
    except (LocalRuntimeError, CopyError, ValueError, OSError, sqlite3.Error) as error:
        print(json.dumps({"status": "FAILED", "error": error_name(error), **named(error)}, ensure_ascii=False), file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
