"""IND-008/010: codzienna dostawa redakcyjna na własnym komputerze — z bazy lokalnego harmonogramu do prywatnego folderu.

Te same narzędzia i ta sama kolejność co w .github/workflows/gi-drive-daily.yml (potwierdź gotową, porównaj z poprzednią,
zbuduj, dostarcz z odczytem zwrotnym, oceń jakość), bez GitHub Actions, KV i Google Drive. Można uruchamiać dowolnie często,
także dwa razy naraz: gotowa dostawa jest tylko potwierdzana, a przerwana kończona z plików już zapisanych. Nie publikuje
i nie nadaje praw: w zatwierdzonym oknie 13-22 XII 2026 obowiązuje ten sam przypięty katalog praw co w chmurze.

Wydanie to stan bazy z chwili zamknięcia (20:45). Harmonogram uruchamia to narzędzie przed pierwszym pobraniem po zamknięciu,
więc pakiet powstaje dokładnie z tego stanu, także rano po nocy z wyłączonym komputerem i dla wydań pominiętych przez dłuższą
przerwę. Gdy ta próba się nie uda, a baza ma już późniejsze odczyty, wydarzenia i dane są te same, ale terminy skreślone przez
źródło po zamknięciu i odłożone szczegóły są według nowszego stanu; pakiet mówi o tym wprost (read_after_cutoff).

Wynik: jeden wiersz JSON na wydanie, od najstarszego. Kod 1 = błąd (tego wydania nie uznano za gotowe), 3 = któreś wydanie nie
jest gotowe z innego powodu: trwa przebieg sprzed zamknięcia (WAITING), brak odczytów w oknie (EMPTY), dostawa zaczęta z innej
bazy (UNFINISHED), baza odtworzona z kopii sprzed zamknięcia wydania (RESTORE_UNCONFIRMED, V51 R32), zaległe wydanie 13-22 XII bez katalogu praw (NO_RIGHTS_CATALOG) albo dostarczone wcześniej wydanie, którego
folderu nie ma już w całości (ARCHIVE_MISSING / ARCHIVE_DAMAGED, R6-I1), 0 = dostarczone albo już gotowe. Wydania,
do których folderów to konto nie ma dostępu, są razem w ostatnim wierszu (NO_ACCESS, kod 1).
"""
from argparse import ArgumentParser
from datetime import date, datetime, timedelta
from functools import partial
from importlib import import_module
import json
import os
from pathlib import Path
import signal
import sqlite3
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory

from CloudGiWindow import CUTOFF, WARSAW, planned_window
from private_editorial_scope import CATALOG_SHA256, in_scope

TOOLS = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS.parent))
from runner.local_copies import permitted, taken_at  # noqa: E402
from runner.local_runtime import NO_ACCESS_HELP, SLOT_SECONDS, LocalRuntime  # noqa: E402

STEP_SECONDS = 300
LOOKBACK_DAYS = 31
LOCAL_NOTES = ('collection_breaks', 'read_after_cutoff')
ARCHIVE_HELP = ('Dostarczone wydanie jest niekompletne lub niespójne i nie zostało odzyskane. Przywrócić jego folder z własnej '
                'kopii; regeneracja z bazy nie odtwarza oryginału (informacji usuniętych od tamtej pory ze źródła ani danych '
                'sprzed odtworzenia bazy ze starszej kopii).')
RESTORE_HELP = ('Baza odtworzona z kopii zrobionej przed zamknięciem tego wydania: odczytów z czasu między kopią a odtworzeniem w niej '
                'nie ma, więc kompletności pakietu nie da się potwierdzić i nie jest on budowany. Przywrócić oryginalny folder wydania '
                'z własnej kopii (w całości, z ukrytymi plikami) — wtedy zostanie potwierdzony. Wydanie z dnia odtworzenia oryginału mieć '
                'nie musi: to, co pobrał ten komputer, jest w bazie, a następne wydania powstają zwyczajnie. Zbudowanie wydania z odtworzonej bazy '
                'wymaga decyzji właściciela.')
WRITER = '.sd_writer'           # Deliver-GiDrive.py oznacza tak folder wydania, który założyło; cudzy o nazwie daty go nie ma
stopped, working = [], []       # kod wyjścia po sygnale zatrzymania; działające narzędzie


class StepFailed(RuntimeError):
    pass


class NoAccess(StepFailed):
    pass


def clean_up_when_stopped():
    """SIGTERM, Ctrl+C albo zamknięcie terminala kończy działające narzędzie, a potem to, po zwykłym sprzątaniu. Bez wyjątku
    z obsługi sygnału: sygnał przychodzi nieraz dwa razy (do całej grupy procesów i od harmonogramu) i drugi przerywałby usuwanie
    prywatnej kopii bazy. Pod nohup zamknięcie terminala nadal niczego nie zatrzymuje. Na Windows tak działa tylko Ctrl+C
    i Ctrl+Break: zamknięcie okna zabija proces od razu."""
    def stop(number, _frame):
        stopped.append(128 + number)
        for process in working:
            process.kill()
    for name in ('SIGTERM', 'SIGINT', 'SIGHUP', 'SIGBREAK'):
        number = getattr(signal, name, None)            # SIGHUP nie istnieje na Windows, a SIGBREAK poza nim
        if number is not None and (name != 'SIGHUP' or signal.getsignal(number) != signal.SIG_IGN):
            signal.signal(number, stop)


def run_tool(temp, name, *args, accept=(0,)):
    """Pliki tymczasowe narzędzi (kopia bazy, pakiet) leżą w jednym katalogu, który znika także po zatrzymaniu usługi."""
    command = [sys.executable, str(TOOLS / name), *map(str, args)]
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding='utf-8',
                          env={**os.environ, 'TMPDIR': temp, 'PYTHONIOENCODING': 'utf-8'}) as process:
        working[:] = [process]
        try:
            if stopped:         # sygnał przyszedł przed uruchomieniem narzędzia albo w jego trakcie
                process.kill()
            output, errors = process.communicate(timeout=STEP_SECONDS)
        except subprocess.TimeoutExpired:
            process.kill()
            raise StepFailed(f'{name}: przekroczony limit {STEP_SECONDS} s') from None
        finally:
            working.clear()
    if stopped:
        raise SystemExit(stopped[0])
    if process.returncode not in accept:
        raise StepFailed(f'{name}: ' + ((errors.strip().splitlines() or [f'kod {process.returncode}'])[-1][:300]))
    return subprocess.CompletedProcess(command, process.returncode, output, errors)


def _edition_folder(path):
    """Tylko folder rzeczywistego dnia wyznacza początek kolejki. Niedostępny dzień nadal zgłosi próba dostawy."""
    try:
        if date.fromisoformat(path.name).isoformat() != path.name:
            return False
        return stat.S_ISDIR(path.stat().st_mode)
    except (ValueError, FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True


def editions(folder, last, first):
    """Od najstarszego: wydania bez pokwitowania od dnia pierwszego kwadransa harmonogramu albo pierwszej dostawy w folderze
    (najwyżej z miesiąca) i ostatnie zamknięte. Gdy folderu nie da się przeczytać (np. odłączony dysk), tylko ostatnie, żeby błąd
    był jeden. Wydanie, do którego nie wolno zajrzeć, też tu jest: o pokwitowaniu nic nie wiadomo, a powie to próba dostawy."""
    try:
        os.scandir(folder).close()
    except OSError:
        return [last]
    started = {path.name: os.path.exists(path / 'REDAKCJA_READY.json') for path in folder.glob('20??-??-??') if _edition_folder(path)}
    days = [last - timedelta(days=back) for back in range(LOOKBACK_DAYS, 0, -1)]
    return [day for day in days if min([*started, first.isoformat()]) <= day.isoformat() and not started.get(day.isoformat())] + [last]


def delivered_state(path):
    """Wydanie w folderze dostaw: 'OK' (pokwitowanie i pliki z nim zgodne), 'MISSING' (brak folderu albo pokwitowania), 'DAMAGED'
    (pokwitowanie nieczytelne albo plik niezgodny z nim lub z manifestem) albo None, gdy nie wolno zajrzeć. Tylko odczyt."""
    return _checked_delivery(path)[0]


def _checked_delivery(path):
    """Status i dokładnie te bajty JSON, które potwierdziło pokwitowanie."""
    drive = import_module('Deliver-GiDrive')
    try:
        try:
            ticket = (path / drive.EDITORIAL_READY).read_bytes()
        except FileNotFoundError:
            return 'MISSING', None
        # Tylko lokalny zapisujący dodaje ukryte pliki. Starsze kopie samej treści nadal sprawdzamy jak dotychczas.
        mark = path / f'.{drive.EDITORIAL_READY}.sha256'
        if (path / WRITER).exists() or mark.exists():
            if mark.read_bytes() != drive.sha(ticket).encode('ascii'):
                return 'DAMAGED', None
        parts = drive.read_package(path)
        expected = drive.editorial_ticket(parts, date.fromisoformat(path.name), delivered=True)
        return ('OK', parts['GI_PAKIET.json']) if ticket == expected else ('DAMAGED', None)
    except PermissionError:
        return None, None
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError):
        return 'DAMAGED', None


def archive_gaps(folder):
    """R6-I1: dostarczone wydania, których folderu dostaw nie ma już w całości. Dostarczone = ma pokwitowanie albo późniejszy
    dostarczony pakiet porównano z nim (changes_vs_previous.previous_date — Deliver-GiDrive.py porównuje tylko z wydaniem
    z dokładnym pokwitowaniem). {data: {'archive': 'MISSING', 'attested_by': data pakietu} | {'archive': 'DAMAGED'}}. Dzień bez
    wydania (komputer nie pracował) nie jest brakiem: żaden pakiet o nim nie świadczy. Nie wykrywa utraty najnowszych wydań, po
    których nie ma jeszcze żadnego pakietu. Nieczytelny folder = pusty wynik (błąd poda dostawa)."""
    gaps = {}
    try:
        days = sorted(path for path in folder.glob('20??-??-??') if path.is_dir())
    except OSError:
        return gaps
    for path in days:
        state, snapshot = _checked_delivery(path)
        if state == 'DAMAGED':
            gaps[path.name] = {'archive': 'DAMAGED'}
        if state != 'OK':
            continue
        try:
            previous = (json.loads(snapshot).get('changes_vs_previous') or {}).get('previous_date')
        except (OSError, ValueError, AttributeError):
            continue
        if isinstance(previous, str) and previous not in gaps and delivered_state(folder / previous) == 'MISSING':
            gaps[previous] = {'archive': 'MISSING', 'attested_by': path.name}
    return gaps


def restored_before(directory, since, cutoff):
    """V51 R32: baza odtworzona (local_runtime restore) z kopii, której ostatni kwadrans skończył się przed zamknięciem wydania, a samo
    odtworzenie było po początku jego okna: odczytów z przerwy między kopią a odtworzeniem w tej bazie nie ma, choć na pierwotnym
    komputerze mogły być. Odtworzenie w kwadransie kopii nie zostawia takiej przerwy; wpis starszy niż sama kopia znaczy tylko, że zegar był cofnięty. Wpis 'restore' w dzienniku (last_results; zapisuje go samo odtworzenie), także wcześniejszy, albo None."""
    last = LocalRuntime.last_results(directory).get('restore')
    for restored in [last, *reversed(last.get('earlier', []))] if last else []:
        taken, at = taken_at(restored['name']), datetime.fromisoformat(restored['at'].replace('Z', '+00:00'))
        covered = taken + timedelta(seconds=SLOT_SECONDS)
        if covered <= cutoff and at > since and not taken <= at <= covered:
            return restored
    return None


def deliver(args, edition, last, temp, lost=None):
    """Raport o wydaniu albo None: wcześniejsze wydanie, w którego oknie komputer nie pracował, nie ma czego oddać, chyba że jego
    dostawę zaczęto z innej bazy. Ta kończy się z plików już zapisanych albo jest zgłaszana."""
    tool, report = partial(run_tool, temp), {'edition': edition.isoformat()}
    if TOOLS.parent in (folder := args.folder.resolve(), *folder.parents):
        raise StepFailed('Folder dostaw musi leżeć poza repozytorium: pakiet jest prywatny.')
    since, cutoff = planned_window(edition)
    collected = LocalRuntime.answered(args.data_dir, since, cutoff)
    with permitted('DELIVERY_NO_ACCESS', NoAccess):
        started = (folder / edition.isoformat() / WRITER).is_file()
    if edition != last and not (collected or started):
        return None
    build_rights, expected = [], []
    if in_scope(edition):
        if args.rights_catalog is None:
            if edition != last:     # błąd zgłoszono, gdy było ostatnie; powtarzany co kwadrans zasłaniałby nowe
                return {**report, 'delivery': 'NO_RIGHTS_CATALOG'}
            raise StepFailed('Wydania 13-22 XII 2026 wymagają przypiętego katalogu praw (--rights-catalog).')
        build_rights = ['--rights-catalog', args.rights_catalog, '--rights-catalog-sha256', CATALOG_SHA256]
        expected = ['--expected-rights-catalog-sha256', CATALOG_SHA256]
    if args.rights_ledger is not None:
        build_rights += ['--rights-ledger', args.rights_ledger, '--rights-ledger-sha256', args.rights_ledger_sha256]
    target = ['--date', edition, '--folder', args.folder]
    if tool('Deliver-GiDrive.py', *target, '--check-existing', *expected, accept=(0, 3)).returncode == 0:
        return {**report, 'delivery': 'READY'}
    if LocalRuntime.collecting(args.data_dir, cutoff):
        return {**report, 'delivery': 'WAITING'}
    if (restored := restored_before(args.data_dir, since, cutoff)) is not None:      # także bez żadnego odczytu: pierwotny komputer mógł je mieć
        return {**report, 'delivery': 'RESTORE_UNCONFIRMED', 'restored_copy': restored['name'], 'restored_at': restored['at'],
                'help': RESTORE_HELP}
    if not collected:
        return {**report, 'delivery': 'UNFINISHED' if started else 'EMPTY'}
    package, before = Path(temp) / 'package', Path(temp) / 'GI_PAKIET.json'
    status = json.loads(tool('Deliver-GiDrive.py', *target, '--fetch-previous', before).stdout)['status']
    previous = ['--previous-package', before] if status == 'PREVIOUS_VERIFIED' else ['--previous-status', status]
    replaces = ['--replaces-lost-delivery', lost['attested_by']] if lost and lost['archive'] == 'MISSING' else []
    tool('Build-CloudGiPackage.py', '--date', edition, '--planned-window', '--repo', TOOLS.parent, '--tools', TOOLS,
         '--local-data', args.data_dir, '--out', package, '--delivered-folder', args.folder, *build_rights, *previous, *replaces)
    tool('Deliver-GiDrive.py', *target, '--package', package, *expected)
    # Przy wznowieniu lub równoległym zapisie gotowe wydanie może pochodzić z innego przebiegu.
    delivered = args.folder / edition.isoformat()
    saved = json.loads((delivered / 'GI_PAKIET.json').read_bytes())
    quality = json.loads(tool('gi_package_quality.py', '--dir', delivered, '--previous', before).stdout.splitlines()[0])
    return {**report, 'delivery': 'DELIVERED', 'previous': status, **{key: saved[key] for key in LOCAL_NOTES if key in saved},
            **({'replaces_lost_delivery': saved['replaces_lost_delivery']} if 'replaces_lost_delivery' in saved else {}), **quality}


def main(argv=None):
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--data-dir', required=True, type=Path, help='prywatny katalog runner.local_runtime')
    parser.add_argument('--folder', required=True, type=Path, help='istniejący prywatny folder dostaw (datowane podfoldery)')
    parser.add_argument('--rights-catalog', type=Path)
    parser.add_argument('--rights-ledger', type=Path)
    parser.add_argument('--rights-ledger-sha256')
    args = parser.parse_args(argv)
    if bool(args.rights_ledger) != bool(args.rights_ledger_sha256):
        parser.error('Rejestr praw i jego dokładna suma SHA-256 są wymagane razem.')
    now, codes, closed, done = datetime.now(WARSAW), [], [], set()
    last = now.date() if now.time() > CUTOFF else now.date() - timedelta(days=1)
    try:
        first = LocalRuntime.first_slot(args.data_dir)
    except (OSError, RuntimeError, sqlite3.Error):
        first = None        # powód poda próba ostatniego wydania
    lost = archive_gaps(args.folder)       # przed dostawami: wydanie zbudowane teraz od nowa nie jest odzyskanym oryginałem
    for edition in editions(args.folder, last, first.astimezone(WARSAW).date() if first else last):
        try:
            with TemporaryDirectory() as temp:
                report = deliver(args, edition, last, temp, lost.get(edition.isoformat()))
        except NoAccess:
            closed.append(edition.isoformat())
            continue
        except (StepFailed, OSError, RuntimeError, ValueError, KeyError, sqlite3.Error) as error:
            report = {'edition': edition.isoformat(), 'delivery': 'FAILED', 'error': str(error) or type(error).__name__}
            if 'NO_ACCESS' in report['error'] or 'PermissionError' in report['error']:     # katalog danych; to, czego nie otworzyło narzędzie
                report['help'] = NO_ACCESS_HELP
        if report is not None:
            print(json.dumps(report, ensure_ascii=False), flush=True)
            codes.append({'FAILED': 1, 'DELIVERED': 0, 'READY': 0}.get(report['delivery'], 3))
            if report['delivery'] in ('DELIVERED', 'READY'):
                done.add(report['edition'])
    for day, gap in sorted(lost.items()):  # R6-I1: każdy przebieg, dopóki folder wydania nie wróci z kopii
        if day not in done:
            print(json.dumps({'edition': day, 'delivery': 'ARCHIVE_' + gap['archive'], **{k: v for k, v in gap.items() if k != 'archive'},
                              'help': ARCHIVE_HELP}, ensure_ascii=False), flush=True)
            codes.append(3)
    if closed:
        print(json.dumps({'delivery': 'NO_ACCESS', 'editions': closed, 'help': NO_ACCESS_HELP}, ensure_ascii=False), flush=True)
        codes.append(1)
    return 1 if 1 in codes else max(codes)


if __name__ == '__main__':
    if sys.stdout is not None:          # harmonogram czyta UTF-8, a strona kodowa Windows nie ma wszystkich znaków
        sys.stdout.reconfigure(encoding='utf-8')
    clean_up_when_stopped()
    raise SystemExit(main())
