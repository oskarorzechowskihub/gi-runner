import argparse
from datetime import date, datetime, time
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo


FOLDER_MIME = 'application/vnd.google-apps.folder'
SCOPE = 'https://www.googleapis.com/auth/drive.file'
API = 'https://www.googleapis.com/drive/v3/files'
UPLOAD = 'https://www.googleapis.com/upload/drive/v3/files'
NAMES = {'GI_PAKIET.json', 'GI_PAKIET.md'}
WARSAW = ZoneInfo('Europe/Warsaw')


def sha(content):
    return hashlib.sha256(content).hexdigest()


def verify_package(folder, edition):
    manifest_raw = (folder / 'MANIFEST.json').read_bytes()
    report = json.loads(manifest_raw)
    if report.get('contract') != 'gi-editorial-handoff/1' or report.get('edition_date') != edition.isoformat():
        raise ValueError('Niezgodny kontrakt lub data pakietu.')
    cutoff = datetime.combine(edition, time(20, 45), WARSAW)
    if (datetime.fromisoformat(report['cutoff']) != cutoff or datetime.now(WARSAW) <= cutoff
            or report.get('edition_status') != 'GI_PACKAGE_READY' or report.get('published') is not False
            or report.get('approval_required') is not True):
        raise ValueError('Pakiet GI nie przeszedł bramki cutoffu i prywatności.')
    if len(report['files']) != 2 or {row['name'] for row in report['files']} != NAMES:
        raise ValueError('Manifest wymaga dokładnie dwóch formatów i pliku kontrolnego.')
    parts = {}
    for row in report['files']:
        data = (folder / row['name']).read_bytes()
        if len(data) != row['bytes'] or sha(data) != row['sha256']:
            raise ValueError('Pakiet GI nie zgadza się z manifestem.')
        parts[row['name']] = data
    package = json.loads(parts['GI_PAKIET.json'])
    if (package['contract'] != report['contract'] or package['edition_date'] != edition.isoformat()
            or package['approval']['published'] is not False or package['plan_status'] != 'CUTOFF_REACHED'
            or datetime.fromisoformat(package['window']['effective_until']) != cutoff):
        raise ValueError('Treść pakietu nie zgadza się z manifestem.')
    return {**parts, 'MANIFEST.json': manifest_raw}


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


def deliver(drive, folder, parts):
    parent = drive.root_folder
    root = drive.metadata(parent)
    if root['id'] != parent or root['mimeType'] != FOLDER_MIME or not root['capabilities']['canAddChildren']:
        raise ValueError('Nie potwierdzono możliwości zapisu do folderu redakcji.')
    child = drive.by_name(parent, folder) or drive.mkdir(folder)
    if (child['mimeType'] != FOLDER_MIME or child['parents'] != [parent]
            or child.get('appProperties', {}).get('sd_writer') != 'gi-delivery-v1'):
        raise ValueError('Datowany folder istnieje w innym obiegu. Wstrzymano zapis.')
    receipts = []
    for name in sorted(parts, key=lambda x: x == 'MANIFEST.json'):
        data = parts[name]
        result = drive.by_name(child['id'], name)
        created = result is None
        if created:
            result = drive.put(child['id'], name, data)
        if result.get('parents') != [child['id']] or drive.media(result['id']) != data:
            raise ValueError('Odczyt po zapisie jest niezgodny. Nie zastępuję pliku.')
        receipts.append({'name': name, 'sha256': sha(data), 'verified': True, 'created': created})
    return {'pinned_parent_verified': True, 'files': receipts}


def main():
    parser = argparse.ArgumentParser(description='Wysłanie i odczyt zwrotny ukończonego pakietu GI.')
    parser.add_argument('--date', required=True, type=date.fromisoformat)
    parser.add_argument('--package', required=True, type=Path)
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--acceptance', action='store_true',
                        help='Zapisuje próbę rzeczywistego pakietu w osobnym podfolderze.')
    args = parser.parse_args()
    parts = verify_package(args.package, args.date)
    if args.dry_run:
        print(json.dumps({'prepared': {key: sha(data) for key, data in parts.items()}}))
        return
    if not args.acceptance and args.date < date.fromisoformat(os.environ['GI_DRIVE_FIRST_CLOUD_EDITION']):
        raise SystemExit('Ta data należy do istniejącego mechanizmu dostawy.')
    auth = json.loads(os.environ['GI_DRIVE_OAUTH'])
    name = args.date.isoformat()
    if args.acceptance:
        name = 'PROBA_CHMUROWA-' + name
    receipt = deliver(Drive(auth), name, parts)
    if os.environ.get('GITHUB_ACTIONS') == 'true':
        # Public runner logs contain the result only. The package and Drive IDs remain private.
        print(json.dumps({'acceptance': args.acceptance, 'files_read_back': len(receipt['files']),
                          'pinned_parent_verified': receipt['pinned_parent_verified']}))
    else:
        print(json.dumps(receipt))


if __name__ == '__main__':
    main()
