"""IND-008/010: codzienna dostawa redakcyjna na własnym komputerze — z bazy lokalnego harmonogramu do prywatnego folderu.

Te same narzędzia i ta sama kolejność co w .github/workflows/gi-drive-daily.yml (potwierdź gotową, porównaj z poprzednią,
zbuduj, dostarcz z odczytem zwrotnym, oceń jakość), bez GitHub Actions, KV i Google Drive. Można uruchamiać dowolnie często:
gotowa dostawa jest tylko potwierdzana, a przerwana kończona z plików już zapisanych. Nie publikuje i nie nadaje praw:
w zatwierdzonym oknie 13-22 XII 2026 obowiązuje ten sam przypięty katalog praw co w chmurze.

Dostawy nie da się zastąpić lepszą, więc czeka na przebieg po zamknięciu wydania, w którym źródła odpowiadają i żadne nie
zostało odłożone (komputer wrócił do sieci, nadrobił przerwę). Od 6:00 oddaje to, co jest; braki źródeł są w pakiecie.

Wynik: jeden wiersz JSON. Kod 0 = dostarczona albo już gotowa, 3 = jeszcze nie pora, 1 = błąd (nic nie uznano za gotowe).
"""
from argparse import ArgumentParser
from datetime import datetime, timedelta
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from CloudGiWindow import CUTOFF, WARSAW, planned_window
from private_editorial_scope import CATALOG_SHA256, REGULAR_DEADLINE, in_scope

TOOLS = Path(__file__).resolve().parent
STEP_SECONDS = 300


class StepFailed(RuntimeError):
    pass


def tool(name, *args, accept=(0,)):
    try:
        done = subprocess.run([sys.executable, str(TOOLS / name), *map(str, args)], capture_output=True, text=True,
                              encoding='utf-8', timeout=STEP_SECONDS)
    except subprocess.TimeoutExpired:
        raise StepFailed(f'{name}: przekroczony limit {STEP_SECONDS} s') from None
    if done.returncode not in accept:
        raise StepFailed(f'{name}: ' + ((done.stderr.strip().splitlines() or [f'kod {done.returncode}'])[-1][:300]))
    return done


def patience_end(edition):
    return datetime.combine(edition + timedelta(days=1), REGULAR_DEADLINE, WARSAW)


def deliver(args, now):
    edition = now.date() if now.time() > CUTOFF else now.date() - timedelta(days=1)
    report = {'edition': edition.isoformat()}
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
    sys.path.insert(0, str(TOOLS.parent))
    from runner.local_runtime import LocalRuntime
    run = LocalRuntime.last_run(args.data_dir, settled=now < patience_end(edition))
    if run is None or datetime.fromisoformat(run['finished_at']) < planned_window(edition)[1]:
        return {**report, 'delivery': 'WAITING'}
    with TemporaryDirectory() as temp:
        package, before = Path(temp) / 'package', Path(temp) / 'GI_PAKIET.json'
        status = json.loads(tool('Deliver-GiDrive.py', *target, '--fetch-previous', before).stdout)['status']
        previous = ['--previous-package', before] if status == 'PREVIOUS_VERIFIED' else ['--previous-status', status]
        tool('Build-CloudGiPackage.py', '--date', edition, '--planned-window', '--repo', TOOLS.parent, '--tools', TOOLS,
             '--local-data', args.data_dir, '--out', package, *build_rights, *previous)
        tool('Deliver-GiDrive.py', *target, '--package', package, *expected)
        quality = json.loads(tool('gi_package_quality.py', '--dir', package, '--previous', before).stdout.splitlines()[0])
    return {**report, 'delivery': 'DELIVERED', 'previous': status, **quality}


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
    try:
        report = deliver(args, datetime.now(WARSAW))
    except (StepFailed, OSError, RuntimeError, ValueError, KeyError) as error:
        report = {'delivery': 'FAILED', 'error': str(error) or type(error).__name__}
    print(json.dumps(report, ensure_ascii=False))
    return {'FAILED': 1, 'WAITING': 3}.get(report['delivery'], 0)


if __name__ == '__main__':
    raise SystemExit(main())
