import argparse
from datetime import date, datetime
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from CloudGiWindow import planned_window


FOLDER_MIME = 'application/vnd.google-apps.folder'
SCOPE = 'https://www.googleapis.com/auth/drive.file'
API = 'https://www.googleapis.com/drive/v3/files'
UPLOAD = 'https://www.googleapis.com/upload/drive/v3/files'
NAMES = {'GI_PAKIET.json', 'GI_PAKIET.md'}
EDITORIAL_READY = 'REDAKCJA_READY.json'
WARSAW = ZoneInfo('Europe/Warsaw')


def sha(content):
    return hashlib.sha256(content).hexdigest()


def verify_package(folder, edition):
    return verify_parts({name: (folder / name).read_bytes() for name in (*NAMES, 'MANIFEST.json')}, edition)


def verify_parts(parts, edition):
    if set(parts) != NAMES | {'MANIFEST.json'} or not all(isinstance(value, bytes) for value in parts.values()):
        raise ValueError('Niekompletny zestaw plików pakietu.')
    manifest_raw = parts['MANIFEST.json']
    report = json.loads(manifest_raw)
    if report.get('contract') != 'gi-editorial-handoff/1' or report.get('edition_date') != edition.isoformat():
        raise ValueError('Niezgodny kontrakt lub data pakietu.')
    cutoff = planned_window(edition)[1]
    if (datetime.fromisoformat(report['cutoff']) != cutoff or datetime.now(WARSAW) <= cutoff
            or report.get('edition_status') != 'GI_PACKAGE_READY' or report.get('published') is not False
            or report.get('approval_required') is not True):
        raise ValueError('Pakiet GI nie przeszedł bramki cutoffu i prywatności.')
    if len(report['files']) != 2 or {row['name'] for row in report['files']} != NAMES:
        raise ValueError('Manifest wymaga dokładnie dwóch formatów i pliku kontrolnego.')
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


def recover_package(snapshot, edition):
    # The first uploaded file fixes the complete delivery payload across runner retries.
    from gi_editorial_handoff import render

    package = json.loads(snapshot)
    parts = {'GI_PAKIET.json': snapshot, 'GI_PAKIET.md': render(package).encode()}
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


def editorial_ticket(parts, edition):
    verify_parts(parts, edition)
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


def verify_existing_delivery(drive, folder, edition, expected_generation):
    if folder is None:
        raise ValueError('Nie ma zatwierdzonego folderu dostawy dziennej.')
    names = (*NAMES, 'MANIFEST.json')
    parts = {name: read_part(drive, folder, name) for name in names}
    rights_name = 'GI_SOURCE_RIGHTS.json'
    rights = read_part(drive, folder, rights_name)
    if rights is not None:
        parts[rights_name] = rights
    verify_parts(parts, edition)
    ticket = editorial_ticket(parts, edition)
    if read_part(drive, folder, EDITORIAL_READY) != ticket:
        raise ValueError('Niekompletna dostawa: brak dokładnego pokwitowania.')
    manifest = json.loads(parts['MANIFEST.json'])
    if manifest['gi_generation'] != expected_generation:
        raise ValueError('Generacja dostawy różni się od przypięcia projekcji.')
    return {'status': 'VERIFIED_EXISTING_DELIVERY', 'generation': expected_generation,
            'manifest_sha256': sha(parts['MANIFEST.json'])}


def deliver(drive, folder, parts, ticket=None):
    receipts = []
    writes = {name: parts[name] for name in ('GI_PAKIET.json', 'GI_PAKIET.md', 'MANIFEST.json')}
    if ticket is not None:
        writes[EDITORIAL_READY] = ticket
    for name, data in writes.items():
        result = drive.by_name(folder, name)
        created = result is None
        if created:
            result = drive.put(folder, name, data)
        if result.get('parents') != [folder] or drive.media(result['id']) != data:
            raise ValueError('Odczyt po zapisie jest niezgodny. Nie zastępuję pliku.')
        receipts.append({'name': name, 'sha256': sha(data), 'verified': True, 'created': created})
    return {'pinned_parent_verified': True, 'files': receipts}


def main():
    parser = argparse.ArgumentParser(description='Wysłanie i odczyt zwrotny ukończonego pakietu GI.')
    parser.add_argument('--date', required=True, type=date.fromisoformat)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--package', type=Path)
    mode.add_argument('--check-existing', action='store_true')
    mode.add_argument('--verify-existing-generation', type=int)
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--acceptance', action='store_true',
                        help='Zapisuje próbę rzeczywistego pakietu w osobnym podfolderze.')
    args = parser.parse_args()
    if args.verify_existing_generation is not None and (
        args.verify_existing_generation < 1 or args.acceptance or args.dry_run
    ):
        parser.error('Przypięty odczyt wymaga istniejącej dodatniej generacji w zwykłym obiegu.')
    if args.check_existing and (args.acceptance or args.dry_run):
        parser.error('Odczyt gotowej dostawy dotyczy zwykłego obiegu.')
    parts = verify_package(args.package, args.date) if args.package else None
    if args.dry_run:
        print(json.dumps({'prepared': {key: sha(data) for key, data in parts.items()}}))
        return
    if not args.acceptance and args.date < date.fromisoformat(os.environ['GI_DRIVE_FIRST_CLOUD_EDITION']):
        raise SystemExit('Ta data należy do istniejącego mechanizmu dostawy.')
    drive = Drive(json.loads(os.environ['GI_DRIVE_OAUTH']))
    name = args.date.isoformat()
    if args.acceptance:
        name = 'PROBA_CHMUROWA-' + name
    verify_only = args.verify_existing_generation is not None
    folder = destination(drive, name, create=not (args.check_existing or verify_only))
    if verify_only:
        print(json.dumps(verify_existing_delivery(drive, folder, args.date, args.verify_existing_generation)))
        return
    if not args.acceptance:
        frozen = read_part(drive, folder, 'GI_PAKIET.json') if folder else None
        committed = read_part(drive, folder, 'MANIFEST.json') if folder else None
        if committed is not None:
            markdown = read_part(drive, folder, 'GI_PAKIET.md')
            parts = verify_parts({'GI_PAKIET.json': frozen, 'GI_PAKIET.md': markdown, 'MANIFEST.json': committed}, args.date)
            validate_window(parts, args.date)
        elif frozen is not None:
            parts = recover_package(frozen, args.date)
        elif args.check_existing:
            raise SystemExit(3)
        else:
            validate_window(parts, args.date)
            recovered = recover_package(parts['GI_PAKIET.json'], args.date)
            if any(parts[k] != recovered[k] for k in NAMES):
                raise ValueError('Markdown nie daje się odtworzyć z pakietu.')
            parts = recovered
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
