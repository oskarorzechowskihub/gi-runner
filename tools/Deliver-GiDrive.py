import argparse
from contextlib import contextmanager, nullcontext
from datetime import date, datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from CloudGiWindow import planned_window
from gi_source_rights import CATALOG_PIN, SHA256, SIDECAR, seal, verify_sidecar


FOLDER_MIME = 'application/vnd.google-apps.folder'
SCOPE = 'https://www.googleapis.com/auth/drive.file'
API = 'https://www.googleapis.com/drive/v3/files'
UPLOAD = 'https://www.googleapis.com/upload/drive/v3/files'
NAMES = {'GI_PAKIET.json', 'GI_PAKIET.md'}
EDITORIAL_READY = 'REDAKCJA_READY.json'
WARSAW = ZoneInfo('Europe/Warsaw')


def sha(content):
    return hashlib.sha256(content).hexdigest()


def read_package(folder):
    names = NAMES | {'MANIFEST.json'}
    if (folder / SIDECAR).exists():
        names.add(SIDECAR)
    return {name: (folder / name).read_bytes() for name in names}


def verify_package(folder, edition):
    return verify_parts(read_package(folder), edition)


def verify_parts(parts, edition, *, delivered=False):
    # delivered: wydanie już dostarczone (przegląd archiwum); cofnięty zegar komputera nie robi z niego uszkodzonego.
    payload_names = NAMES | ({SIDECAR} if SIDECAR in parts else set())
    if set(parts) != payload_names | {'MANIFEST.json'} or not all(isinstance(value, bytes) for value in parts.values()):
        raise ValueError('Niekompletny zestaw plików pakietu.')
    manifest_raw = parts['MANIFEST.json']
    report = json.loads(manifest_raw)
    if report.get('contract') != 'gi-editorial-handoff/1' or report.get('edition_date') != edition.isoformat():
        raise ValueError('Niezgodny kontrakt lub data pakietu.')
    cutoff = planned_window(edition)[1]
    if (datetime.fromisoformat(report['cutoff']) != cutoff or (not delivered and datetime.now(WARSAW) <= cutoff)
            or report.get('edition_status') != 'GI_PACKAGE_READY' or report.get('published') is not False
            or report.get('approval_required') is not True):
        raise ValueError('Pakiet GI nie przeszedł bramki cutoffu i prywatności.')
    if len(report['files']) != len(payload_names) or {row['name'] for row in report['files']} != payload_names:
        raise ValueError('Manifest nie odpowiada plikom pakietu GI.')
    for row in report['files']:
        data = parts[row['name']]
        if len(data) != row['bytes'] or sha(data) != row['sha256']:
            raise ValueError('Pakiet GI nie zgadza się z manifestem.')
    package = json.loads(parts['GI_PAKIET.json'])
    generation = report.get('gi_generation')
    feed_sha = report.get('feed_sha256')
    if (package['contract'] != report['contract'] or package['edition_date'] != edition.isoformat()
            or package['approval']['published'] is not False or package['plan_status'] != 'CUTOFF_REACHED'
            or datetime.fromisoformat(package['window']['until']) != cutoff
            or datetime.fromisoformat(package['window']['effective_until']) != cutoff
            or type(generation) is not int or generation <= 0
            or not isinstance(feed_sha, str) or not re.fullmatch(r'[a-f0-9]{64}', feed_sha)
            or package.get('delivery_snapshot') != {'gi_generation': generation, 'feed_sha256': feed_sha}):
        raise ValueError('Treść pakietu nie zgadza się z manifestem.')
    if (CATALOG_PIN in package) != (SIDECAR in parts):
        raise ValueError('Brak wymaganego widoku praw GI albo jego przypięcia w paczce.')
    if SIDECAR in parts:
        verify_sidecar(parts[SIDECAR], parts['GI_PAKIET.json'])
    return parts


def http(url, method='GET', body=None, headers=None):
    with urlopen(Request(url, method=method, data=body, headers=headers or {}), timeout=30) as reply:
        return reply.read()


def wire_json(url, method='GET', body=None, headers=None):
    return json.loads(http(url, method, body, headers))


class Drive:
    def __init__(self, credential):
        if credential['scope'] != SCOPE:
            raise ValueError('Klient powinien mieć wyłącznie drive.file.')
        self.root_folder = credential['folder_id']
        if not re.fullmatch(r'[A-Za-z0-9_-]{20,120}', self.root_folder):
            raise ValueError('Poświadczenie nie zawiera prawidłowego identyfikatora folderu.')
        form = urlencode({key: credential[key] for key in ('client_id', 'client_secret', 'refresh_token')})
        token = wire_json('https://oauth2.googleapis.com/token', 'POST',
                          (form + '&grant_type=refresh_token').encode(), {'Content-Type': 'application/x-www-form-urlencoded'})
        if set(token.get('scope', '').split()) != {SCOPE}:
            raise ValueError('Google zwrócił inny zestaw zakresów.')
        self.headers = {'Authorization': 'Bearer ' + token['access_token']}

    def metadata(self, ident):
        required = urlencode({'supportsAllDrives': 'true', 'fields': 'id,name,mimeType,parents,capabilities(canAddChildren)'})
        return wire_json(f'{API}/{ident}?{required}', headers=self.headers)

    def by_name(self, parent, name):
        # Callers use the pinned root, a newly verified direct child, and names from verify_package.
        query = urlencode({
            'q': f"'{parent}' in parents and name='{name}' and trashed=false",
            'fields': 'nextPageToken,files(id,mimeType,parents,appProperties)', 'pageSize': 100, 'spaces': 'drive',
            'supportsAllDrives': 'true', 'includeItemsFromAllDrives': 'true',
        })
        result = wire_json(f'{API}?{query}', headers=self.headers)
        if result.get('nextPageToken') or len(result['files']) > 1:
            raise ValueError('W folderze są duplikaty nazwy. Wstrzymano zapis.')
        return next(iter(result['files']), None)

    def mkdir(self, name):
        metadata = {'name': name, 'mimeType': FOLDER_MIME, 'parents': [self.root_folder],
                    'appProperties': {'sd_writer': 'gi-delivery-v1'}}
        return wire_json(API + '?supportsAllDrives=true&fields=id,parents,mimeType,appProperties', 'POST',
                         json.dumps(metadata).encode(), {**self.headers, 'Content-Type': 'application/json'})

    def media(self, ident):
        return http(f'{API}/{ident}?alt=media&supportsAllDrives=true', headers=self.headers)

    def put(self, parent, name, data):
        metadata = json.dumps({'name': name, 'parents': [parent], 'appProperties': {'sd_sha256': sha(data)}}).encode()
        if name.endswith('.json'):
            mime = 'application/json'
        else:
            mime = 'text/markdown'
        boundary = 'gidrive-' + secrets.token_hex(18)
        delimiter = ('--' + boundary + '\r\n').encode()
        blob = delimiter + b'Content-Type: application/json; charset=utf-8\r\n\r\n' + metadata + b'\r\n'
        blob += delimiter + f'Content-Type: {mime}\r\n\r\n'.encode() + data + b'\r\n'
        blob += ('--' + boundary + '--\r\n').encode()
        url = UPLOAD + '?uploadType=multipart&supportsAllDrives=true&fields=id,parents'
        return wire_json(url, 'POST', blob, {**self.headers, 'Content-Type': 'multipart/related; boundary=' + boundary})


def patiently(action, *args):
    """Na Windows program, który właśnie czyta świeży plik (antywirus, indeks wyszukiwania), nie pozwala przez chwilę przenieść
    ani usunąć pliku lub katalogu, w którym on leży. Gdzie indziej odmowa jest od razu błędem."""
    deadline = time.monotonic() + 5
    while True:
        try:
            return action(*args)
        except PermissionError:
            if os.name != 'nt' or time.monotonic() > deadline:
                raise
        time.sleep(0.25)


class Folder:
    """IND-010: ten sam interfejs co Drive, ale prywatny folder na dysku — bez sieci i konta Google. Plik pojawia się pod
    swoją nazwą dopiero w całości, utrwalony, i nigdy nie jest zastępowany. `.NAZWA.sha256` to suma zapisującego (na Drive:
    sd_sha256), `.sd_writer` oznacza folder tego obiegu. Folder główny musi już istnieć (np. dysk jest podłączony).
    Suma i plik to dwa zapisy, więc cała dostawa odbywa się pod `writing()`."""
    WRITER, LOCK = '.sd_writer', '.sd_lock'

    def __init__(self, root):
        self.root = Path(root).resolve()
        self.root_folder = str(self.root)

    @contextmanager
    def writing(self):
        """Jedna dostawa naraz: druga czeka, a potem potwierdza gotową. Blokadę zwalnia system, także po zabiciu procesu.
        Windows nie blokuje katalogu, więc tam blokada jest na pliku, który zostaje w folderze."""
        if not self.root.is_dir():
            yield
            return
        windows = os.name == 'nt'
        handle = os.open(self.root / self.LOCK, os.O_RDWR | os.O_CREAT) if windows else os.open(self.root, os.O_RDONLY)
        try:
            if windows:
                import msvcrt
                while True:
                    try:
                        msvcrt.locking(handle, msvcrt.LK_NBLCK, 1)
                        break
                    except PermissionError:         # zajęta; flock czeka sam, a tu trzeba pytać
                        time.sleep(0.25)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX)
            yield
        finally:
            os.close(handle)

    def metadata(self, ident):
        return {'id': ident, 'mimeType': FOLDER_MIME if Path(ident).is_dir() else None,
                'capabilities': {'canAddChildren': os.access(ident, os.W_OK | os.X_OK)}}

    def by_name(self, parent, name):
        path = Path(parent) / name
        if not path.exists():
            return None
        key, mark = ('sd_writer', path / self.WRITER) if path.is_dir() else ('sd_sha256', path.with_name(f'.{name}.sha256'))
        return {'id': str(path), 'mimeType': FOLDER_MIME if path.is_dir() else None, 'parents': [parent],
                'appProperties': {key: mark.read_text(encoding='ascii')} if mark.is_file() else {}}

    def mkdir(self, name):
        made = Path(tempfile.mkdtemp(prefix=f'.{name}-', dir=self.root))
        try:
            self._write(made / self.WRITER, b'gi-delivery-v1')
            patiently(os.rename, made, self.root / name)    # widoczny od razu ze znacznikiem, także po przerwaniu
        except OSError:
            shutil.rmtree(made, ignore_errors=True)
            raise
        self._sync(self.root)
        return self.by_name(self.root_folder, name)

    def media(self, ident):
        return Path(ident).read_bytes()

    def put(self, parent, name, data):
        path = Path(parent) / name
        if path.exists():
            raise FileExistsError(path)             # suma istniejącego pliku zostaje nietknięta
        self._write(path.with_name(f'.{name}.sha256'), sha(data).encode(), replace=True)
        self._write(path, data)
        return self.by_name(parent, name)

    @classmethod
    def _write(cls, path, data, replace=False):
        handle, temp = tempfile.mkstemp(dir=path.parent, prefix='.', suffix='.czesc')
        try:
            with open(handle, 'wb') as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            if replace:
                patiently(os.replace, temp, path)
            else:
                try:
                    os.link(temp, path)             # odmawia, gdy plik już istnieje
                except FileExistsError:
                    raise
                except OSError:                     # dysk bez twardych dowiązań (exFAT, udział sieciowy); jeden zapisujący
                    if path.exists():
                        raise FileExistsError(path) from None
                    patiently(os.rename, temp, path)
        finally:
            patiently(Path(temp).unlink, True)      # True: może już go nie być
        cls._sync(path.parent)

    @staticmethod
    def _sync(folder):
        if os.name == 'posix':                      # nazwa pliku ma przetrwać zanik zasilania
            handle = os.open(folder, os.O_RDONLY)
            try:
                os.fsync(handle)
            finally:
                os.close(handle)


def destination(drive, folder, create=False):
    parent = drive.root_folder
    root = drive.metadata(parent)
    if root['id'] != parent or root['mimeType'] != FOLDER_MIME or not root['capabilities']['canAddChildren']:
        raise ValueError('Nie potwierdzono możliwości zapisu do folderu redakcji.')
    child = drive.by_name(parent, folder)
    if child is None:
        if not create:
            return None
        child = drive.mkdir(folder)
    if (child['mimeType'] != FOLDER_MIME or child['parents'] != [parent]
            or child.get('appProperties', {}).get('sd_writer') != 'gi-delivery-v1'):
        raise ValueError('Datowany folder istnieje w innym obiegu. Wstrzymano zapis.')
    return child['id']


def read_part(drive, folder, name):
    item = drive.by_name(folder, name)
    if item is None:
        return None
    if item['parents'] != [folder]:
        raise ValueError('Zwrócono plik z innego folderu.')
    raw = drive.media(item['id'])
    if item.get('appProperties', {}).get('sd_sha256') != sha(raw):
        raise ValueError('Zapisana suma kontrolna pliku GI jest niezgodna.')
    return raw


def validate_window(parts, edition):
    # I1: pakiet daty D niesie okno planowane (D−1 20:45, D 20:45] Europe/Warsaw; dawny znacznik nie jest przyjmowany (I5).
    start, cutoff = planned_window(edition)
    window = json.loads(parts['GI_PAKIET.json'])['window']
    if (window['since_source'] != 'PLANNED_WINDOW' or datetime.fromisoformat(window['since']) != start
            or datetime.fromisoformat(window['until']) != cutoff
            or datetime.fromisoformat(window['effective_until']) != cutoff):
        raise ValueError('Okno pakietu różni się od planowanego okna wydania.')


def recover_package(snapshot, edition, rights_sidecar=None, markdown=None):
    # The first uploaded file fixes the complete delivery payload across runner retries. `markdown`: the rendering already
    # written next to it (GI-I29), kept byte for byte instead of rendering again.
    from gi_editorial_handoff import render

    package = json.loads(snapshot)
    parts = {'GI_PAKIET.json': snapshot, 'GI_PAKIET.md': render(package).encode() if markdown is None else markdown}
    if CATALOG_PIN in package:
        if rights_sidecar is None:
            raise ValueError('Nie można odtworzyć przypiętego widoku praw bez jego danych.')
        parts[SIDECAR] = seal(json.loads(rights_sidecar), snapshot)
    elif rights_sidecar is not None:
        raise ValueError('Pakiet historyczny nie zawiera przypięcia widoku praw.')
    validate_window(parts, edition)
    meta = package['delivery_snapshot']
    if type(meta['gi_generation']) is not int or not re.fullmatch(r'[a-f0-9]{64}', meta['feed_sha256']):
        raise ValueError('Brak metadanych generacji w skopiowanym pakiecie.')
    cutoff = planned_window(edition)[1]
    manifest = {
        'contract': package['contract'], 'edition_date': edition.isoformat(),
        'created_at': package['feed_generated_at'], 'edition_status': 'GI_PACKAGE_READY',
        'cutoff': cutoff.isoformat(), 'approval_required': True, 'published': False,
        'feed_sha256': meta['feed_sha256'], 'gi_generation': meta['gi_generation'],
        'files': [{'name': name, 'bytes': len(data), 'sha256': sha(data)} for name, data in parts.items()],
    }
    parts['MANIFEST.json'] = (json.dumps(manifest, ensure_ascii=False, indent=1) + '\n').encode()
    return verify_parts(parts, edition)


def editorial_ticket(parts, edition, *, delivered=False):
    verify_parts(parts, edition, delivered=delivered)
    validate_window(parts, edition)
    manifest_raw = parts['MANIFEST.json']
    manifest = json.loads(manifest_raw)
    package = json.loads(parts['GI_PAKIET.json'])
    data = {
        'schema': 'sd-editorial-ready/1',
        'status': 'RESEARCH_READY',
        'edition_date': edition.isoformat(),
        'manifest_sha256': sha(manifest_raw),
        'generation': manifest['gi_generation'],
        'window': package['window'],
        'files': manifest['files'],
        'publication': 'HOLD',
    }
    return (json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2) + '\n').encode()


def check_rights_pin(parts, expected_rights):
    if expected_rights is not None and (
        SIDECAR not in parts or json.loads(parts[SIDECAR])['view_of']['sha256_read'] != expected_rights
    ):
        raise SystemExit('Dostawa nie zawiera widoku przypiętego katalogu praw.')


def has_exact_ticket(drive, folder, parts, edition):
    """GI-I30: jedna definicja zakończonej dostawy (wznowienie, weryfikacja istniejącej, porównanie z poprzednią): pliki
    zgodne z manifestem i oknem wydania (editorial_ticket to sprawdza) i dokładne pokwitowanie REDAKCJA_READY.json, które
    deliver zapisuje na końcu. Pokwitowanie jest przy każdej dostawie od pierwszych wydań chmurowych (7 XII 2026)."""
    return read_part(drive, folder, EDITORIAL_READY) == editorial_ticket(parts, edition)


def verify_existing_delivery(drive, folder, edition, expected_generation, expected_rights=None):
    if folder is None:
        raise ValueError('Nie ma zatwierdzonego folderu dostawy dziennej.')
    names = (*NAMES, 'MANIFEST.json')
    parts = {name: read_part(drive, folder, name) for name in names}
    rights_name = 'GI_SOURCE_RIGHTS.json'
    rights = read_part(drive, folder, rights_name)
    if rights is not None:
        parts[rights_name] = rights
    verify_parts(parts, edition)
    check_rights_pin(parts, expected_rights)
    if not has_exact_ticket(drive, folder, parts, edition):
        raise ValueError('Niekompletna dostawa: brak dokładnego pokwitowania.')
    manifest = json.loads(parts['MANIFEST.json'])
    if manifest['gi_generation'] != expected_generation:
        raise ValueError('Generacja dostawy różni się od przypięcia projekcji.')
    return {'status': 'VERIFIED_EXISTING_DELIVERY', 'generation': expected_generation,
            'manifest_sha256': sha(parts['MANIFEST.json'])}


def deliver(drive, folder, parts, ticket=None):
    receipts = []
    names = ['GI_PAKIET.json', 'GI_PAKIET.md']
    if SIDECAR in parts:
        names.append(SIDECAR)
    names.append('MANIFEST.json')
    writes = {name: parts[name] for name in names}
    if ticket is not None:
        # Nie uzupełniaj nawet brakującego manifestu, gdy zastane pokwitowanie jest uszkodzone.
        existing = read_part(drive, folder, EDITORIAL_READY)
        if existing is not None and existing != ticket:
            raise ValueError('Odczyt po zapisie jest niezgodny. Nie zastępuję pliku.')
        writes[EDITORIAL_READY] = ticket
    for name, data in writes.items():
        result = drive.by_name(folder, name)
        created = result is None
        if created:
            result = drive.put(folder, name, data)
        if result.get('parents') != [folder] or drive.media(result['id']) != data:
            raise ValueError('Odczyt po zapisie jest niezgodny. Nie zastępuję pliku.')
        # Przy ponowieniu folder i Drive zwracają też sumę zapisującego. Nowy upload Drive zwraca tylko id i parents.
        if not created and name == EDITORIAL_READY and result.get('appProperties', {}).get('sd_sha256') != sha(data):
            raise ValueError('Zapisana suma kontrolna pokwitowania GI jest niezgodna.')
        receipts.append({'name': name, 'sha256': sha(data), 'verified': True, 'created': created})
    return {'pinned_parent_verified': True, 'files': receipts}


def resume_delivery(drive, folder, edition, candidate):
    frozen = read_part(drive, folder, 'GI_PAKIET.json') if folder else None
    committed = read_part(drive, folder, 'MANIFEST.json') if folder else None
    rights = read_part(drive, folder, SIDECAR) if folder else None
    if committed is not None:
        markdown = read_part(drive, folder, 'GI_PAKIET.md')
        parts = {'GI_PAKIET.json': frozen, 'GI_PAKIET.md': markdown, 'MANIFEST.json': committed}
        if rights is not None:
            parts[SIDECAR] = rights
        parts = verify_parts(parts, edition)
        validate_window(parts, edition)
        return parts
    if frozen is not None:
        if rights is not None:
            verify_sidecar(rights, frozen)
        elif CATALOG_PIN in json.loads(frozen):
            if candidate is None:
                return None
            rights = candidate.get(SIDECAR)
        # GI-I29: a Markdown file already written next to the frozen JSON is that JSON's original rendering (deliver writes
        # the JSON first and never replaces a file; read_part checks the writer's checksum, so a damaged part still stops
        # here). It is kept as written: a renderer changed since then must not make the delivery impossible to finish.
        markdown = read_part(drive, folder, 'GI_PAKIET.md')
        return recover_package(frozen, edition, rights, markdown=markdown)
    if rights is not None:
        raise ValueError('Znaleziono widok praw bez utrwalonej paczki GI.')
    if candidate is None:
        return None
    validate_window(candidate, edition)
    recovered = recover_package(candidate['GI_PAKIET.json'], edition, candidate.get(SIDECAR))
    if any(candidate[name] != recovered[name] for name in recovered if name != 'MANIFEST.json'):
        raise ValueError('Pliki nie dają się odtworzyć z pakietu.')
    return recovered


def fetch_previous(drive, edition, first_edition, lookback=7):
    """Ostatni dostarczony pakiet sprzed wydania, tylko do odczytu, zweryfikowany jak każda dostawa (manifest, sumy, okno,
    przypięcie praw). Folder bez kompletu plików albo bez dokładnego pokwitowania (dostawa tego dnia się nie zakończyła,
    GI-I30: has_exact_ticket, ta sama definicja co verify_existing_delivery) jest pomijany; pakiet niezgodny z manifestem
    zatrzymuje szukanie — porównanie z nim albo ze starszym byłoby mylące."""
    for back in range(1, lookback + 1):
        day = edition - timedelta(days=back)
        if day < first_edition:
            break
        folder = destination(drive, day.isoformat())
        if folder is None:
            continue
        parts = {name: read_part(drive, folder, name) for name in (*sorted(NAMES), 'MANIFEST.json')}
        if any(value is None for value in parts.values()):
            continue
        rights = read_part(drive, folder, SIDECAR)
        if rights is not None:
            parts[SIDECAR] = rights
        verify_parts(parts, day)
        validate_window(parts, day)
        if not has_exact_ticket(drive, folder, parts, day):
            continue
        return day, parts['GI_PAKIET.json']
    return None, None


def write_previous(path, edition, folder=None):
    """--fetch-previous: zawsze kod 0. Porównanie jest pomocą dla redakcji, nie warunkiem dostawy."""
    try:
        if folder is not None:
            drive, first = Folder(folder), date.min
        else:
            drive, first = Drive(json.loads(os.environ['GI_DRIVE_OAUTH'])), date.fromisoformat(os.environ['GI_DRIVE_FIRST_CLOUD_EDITION'])
        day, raw = fetch_previous(drive, edition, first)
    except Exception as error:  # noqa: BLE001 — każdy błąd odczytu oznacza tylko brak porównania
        print(json.dumps({'previous_date': None, 'status': 'PREVIOUS_UNAVAILABLE', 'reason': type(error).__name__}))
        return
    if raw is None:
        print(json.dumps({'previous_date': None, 'status': 'NO_PREVIOUS_DELIVERY'}))
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name('.' + path.name + '.tmp')
    temp.write_bytes(raw)
    os.replace(temp, path)
    print(json.dumps({'previous_date': day.isoformat(), 'status': 'PREVIOUS_VERIFIED'}))


def main():
    parser = argparse.ArgumentParser(description='Wysłanie i odczyt zwrotny ukończonego pakietu GI.')
    parser.add_argument('--date', required=True, type=date.fromisoformat)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--package', type=Path)
    mode.add_argument('--check-existing', action='store_true')
    mode.add_argument('--verify-existing-generation', type=int)
    mode.add_argument('--fetch-previous', type=Path, metavar='PLIK',
                      help='Zapisuje zweryfikowany GI_PAKIET.json ostatniego wcześniejszego wydania (tylko odczyt Drive).')
    parser.add_argument('--folder', type=Path,
                        help='IND-010: istniejący prywatny folder na dysku zamiast Google Drive; ten sam obieg, bez sieci.')
    parser.add_argument('--expected-rights-catalog-sha256')
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--acceptance', action='store_true',
                        help='Zapisuje próbę rzeczywistego pakietu w osobnym podfolderze.')
    args = parser.parse_args()
    if args.fetch_previous is not None:
        if args.acceptance or args.dry_run or args.expected_rights_catalog_sha256:
            parser.error('Odczyt poprzedniego pakietu dotyczy zwykłego obiegu i nie przyjmuje innych opcji.')
        write_previous(args.fetch_previous, args.date, args.folder)
        return
    if args.verify_existing_generation is not None and (
        args.verify_existing_generation < 1 or args.acceptance or args.dry_run
    ):
        parser.error('Przypięty odczyt wymaga istniejącej dodatniej generacji w zwykłym obiegu.')
    if args.check_existing and (args.acceptance or args.dry_run):
        parser.error('Odczyt gotowej dostawy dotyczy zwykłego obiegu.')
    expected_rights = args.expected_rights_catalog_sha256
    if expected_rights is not None and not SHA256.fullmatch(expected_rights):
        parser.error('Oczekiwana suma katalogu praw musi mieć 64 znaki SHA-256.')

    parts = verify_package(args.package, args.date) if args.package else None
    if parts is not None:
        check_rights_pin(parts, expected_rights)
    if args.dry_run:
        print(json.dumps({'prepared': {key: sha(data) for key, data in parts.items()}}))
        return
    if args.folder is not None:
        drive = Folder(args.folder)
    else:
        if not args.acceptance and args.date < date.fromisoformat(os.environ['GI_DRIVE_FIRST_CLOUD_EDITION']):
            raise SystemExit('Ta data należy do istniejącego mechanizmu dostawy.')
        drive = Drive(json.loads(os.environ['GI_DRIVE_OAUTH']))
    with drive.writing() if args.folder is not None else nullcontext():
        exchange(args, drive, parts, expected_rights)


def exchange(args, drive, parts, expected_rights):
    name = args.date.isoformat()
    if args.acceptance:
        name = 'PROBA_CHMUROWA-' + name
    verify_only = args.verify_existing_generation is not None
    folder = destination(drive, name, create=not (args.check_existing or verify_only))
    if verify_only:
        receipt = verify_existing_delivery(drive, folder, args.date, args.verify_existing_generation, expected_rights)
        print(json.dumps(receipt))
        return
    if not args.acceptance:
        parts = resume_delivery(drive, folder, args.date, parts)
        if parts is None:
            raise SystemExit(3)
        check_rights_pin(parts, expected_rights)
    ticket = None if args.acceptance else editorial_ticket(parts, args.date)
    receipt = deliver(drive, folder, parts, ticket=ticket)
    if os.environ.get('GITHUB_ACTIONS') == 'true':
        # Public runner logs contain the result only. The package and Drive IDs remain private.
        print(json.dumps({'acceptance': args.acceptance, 'files_read_back': len(parts),
                          'research_ready': ticket is not None,
                          'pinned_parent_verified': receipt['pinned_parent_verified']}))
    else:
        print(json.dumps(receipt))


if __name__ == '__main__':
    try:
        main()
    except HTTPError as error:
        raise SystemExit(f'Google Drive HTTP {error.code}.') from None
    except URLError:
        raise SystemExit('Blad transportu Google Drive.') from None
