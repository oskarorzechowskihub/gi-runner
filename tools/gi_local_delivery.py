"""IND-008/010: codzienna dostawa redakcyjna na własnym komputerze — z bazy lokalnego harmonogramu do prywatnego folderu.

Te same narzędzia i ta sama kolejność co w .github/workflows/gi-drive-daily.yml (potwierdź gotową, porównaj z poprzednią,
zbuduj, dostarcz z odczytem zwrotnym, oceń jakość), bez GitHub Actions, KV i Google Drive. Można uruchamiać dowolnie często,
także dwa razy naraz: gotowa dostawa jest tylko potwierdzana, a przerwana kończona z plików już zapisanych. Nie publikuje
i nie nadaje praw: w zatwierdzonym oknie 13-22 XII 2026 obowiązuje ten sam przypięty katalog praw co w chmurze.

Treść wydania to stan bazy z chwili zamknięcia (20:45), więc pakiet zbudowany później niesie to samo, a to, co źródła podadzą
po zamknięciu, należy do następnego wydania. Dlatego wystarcza pierwszy przebieg po zamknięciu, a wydanie pominięte, bo
komputer był wyłączony także przez następne zamknięcie, jest oddawane po powrocie.

Wynik: jeden wiersz JSON na wydanie, od najstarszego. Kod 1 = błąd (nic nie uznano za gotowe), 3 = ostatnie wydanie jeszcze
nie gotowe (WAITING) albo bez żadnego odczytu w swoim oknie (EMPTY), 0 = dostarczone albo już gotowe.
"""
from argparse import ArgumentParser
from datetime import datetime, timedelta
from functools import partial
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory

from CloudGiWindow import CUTOFF, WARSAW, planned_window
from private_editorial_scope import CATALOG_SHA256, in_scope

TOOLS = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS.parent))
from runner.local_runtime import LocalRuntime  # noqa: E402

STEP_SECONDS = 300
LOOKBACK_DAYS = 31


class StepFailed(RuntimeError):
    pass


def run_tool(temp, name, *args, accept=(0,)):
    """Pliki tymczasowe narzędzi (kopia bazy, pakiet) leżą w jednym katalogu, który znika także po zatrzymaniu usługi."""
    try:
        done = subprocess.run([sys.executable, str(TOOLS / name), *map(str, args)], capture_output=True, text=True,
                              encoding='utf-8', timeout=STEP_SECONDS, env={**os.environ, 'TMPDIR': temp})
    except subprocess.TimeoutExpired:
        raise StepFailed(f'{name}: przekroczony limit {STEP_SECONDS} s') from None
    if done.returncode not in accept:
        raise StepFailed(f'{name}: ' + ((done.stderr.strip().splitlines() or [f'kod {done.returncode}'])[-1][:300]))
    return done


def editions(folder, last):
    """Od najstarszego: wydania bez pokwitowania od pierwszego rozpoczętego w folderze (najwyżej z miesiąca) i ostatnie zamknięte."""
    started = {path.name: (path / 'REDAKCJA_READY.json').exists() for path in folder.glob('20??-??-??')}
    days = [last - timedelta(days=back) for back in range(LOOKBACK_DAYS, 0, -1)]
    return [day for day in days if min(started, default='~') <= day.isoformat() and not started.get(day.isoformat())] + [last]


def deliver(args, edition, last, temp):
    """Raport o wydaniu albo None: wcześniejsze wydanie, w którego oknie komputer nie pracował, nie ma czego oddać."""
    tool, report = partial(run_tool, temp), {'edition': edition.isoformat()}
    if TOOLS.parent in (folder := args.folder.resolve(), *folder.parents):
        raise StepFailed('Folder dostaw musi leżeć poza repozytorium: pakiet jest prywatny.')
    since, cutoff = planned_window(edition)
    run = LocalRuntime.last_run(args.data_dir)
    collected = LocalRuntime.answered(args.data_dir, since, cutoff)
    if edition != last and not collected:
        return None
    build_rights, expected = [], []
    if in_scope(edition):
        if args.rights_catalog is None:
            raise StepFailed('Wydania 13-22 XII 2026 wymagają przypiętego katalogu praw (--rights-catalog).')
        build_rights = ['--rights-catalog', args.rights_catalog, '--rights-catalog-sha256', CATALOG_SHA256]
        expected = ['--expected-rights-catalog-sha256', CATALOG_SHA256]
    if args.rights_ledger is not None:
        build_rights += ['--rights-ledger', args.rights_ledger, '--rights-ledger-sha256', args.rights_ledger_sha256]
    target = ['--date', edition, '--folder', args.folder]
    if tool('Deliver-GiDrive.py', *target, '--check-existing', *expected, accept=(0, 3)).returncode == 0:
        return {**report, 'delivery': 'READY'}
    if run is None or datetime.fromisoformat(run['finished_at']) < cutoff:
        return {**report, 'delivery': 'WAITING'}
    if not collected:
        return {**report, 'delivery': 'EMPTY'}
    package, before = Path(temp) / 'package', Path(temp) / 'GI_PAKIET.json'
    status = json.loads(tool('Deliver-GiDrive.py', *target, '--fetch-previous', before).stdout)['status']
    previous = ['--previous-package', before] if status == 'PREVIOUS_VERIFIED' else ['--previous-status', status]
    tool('Build-CloudGiPackage.py', '--date', edition, '--planned-window', '--repo', TOOLS.parent, '--tools', TOOLS,
         '--local-data', args.data_dir, '--out', package, *build_rights, *previous)
    tool('Deliver-GiDrive.py', *target, '--package', package, *expected)
    breaks = json.loads((package / 'GI_PAKIET.json').read_bytes()).get('collection_breaks')
    quality = json.loads(tool('gi_package_quality.py', '--dir', package, '--previous', before).stdout.splitlines()[0])
    return {**report, 'delivery': 'DELIVERED', 'previous': status, **({'collection_breaks': breaks} if breaks else {}), **quality}


def clean_up_when_stopped():
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))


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
    now, codes = datetime.now(WARSAW), []
    last = now.date() if now.time() > CUTOFF else now.date() - timedelta(days=1)
    for edition in editions(args.folder, last):
        try:
            with TemporaryDirectory() as temp:
                report = deliver(args, edition, last, temp)
        except (StepFailed, OSError, RuntimeError, ValueError, KeyError, sqlite3.Error) as error:
            report = {'edition': edition.isoformat(), 'delivery': 'FAILED', 'error': str(error) or type(error).__name__}
        if report is not None:
            print(json.dumps(report, ensure_ascii=False), flush=True)
            codes.append({'FAILED': 1, 'WAITING': 3, 'EMPTY': 3}.get(report['delivery'], 0))
    return 1 if 1 in codes else codes[-1]


if __name__ == '__main__':
    clean_up_when_stopped()
    raise SystemExit(main())
