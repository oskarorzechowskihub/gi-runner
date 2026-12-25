"""IND-010. Copy a complete, already receipted editorial package between private folders.

Single writer. No network, publication, new rights, new receipt or change to the original.
The destination is a dated folder in a separate private location, never a latest alias.
"""
from argparse import ArgumentParser
from hashlib import sha256
import json
from pathlib import Path
import runpy
from tempfile import TemporaryDirectory

from private_editorial_scope import CATALOG_SHA256, canonical_date, in_scope

delivery = runpy.run_path(str(Path(__file__).with_name('Deliver-GiDrive.py')))


def read_complete(folder, edition, manifest_sha):
    parts = delivery['verify_package'](folder, edition)
    if sha256(parts['MANIFEST.json']).hexdigest() != manifest_sha:
        raise ValueError('Unexpected manifest')
    if in_scope(edition):
        delivery['check_rights_pin'](parts, CATALOG_SHA256)
    ticket = delivery['EDITORIAL_READY']
    original = (folder / ticket).read_bytes()
    if original != delivery['editorial_ticket'](parts, edition):
        raise ValueError('Incomplete handoff')
    return {**parts, ticket: original}


def transfer(source, destination, edition, manifest_sha):
    parts = read_complete(source, edition, manifest_sha)
    target = destination / edition.isoformat()
    if target.resolve() == source.resolve():
        raise ValueError('Use a separate destination')
    if target.exists():
        if read_complete(target, edition, manifest_sha) != parts:
            raise ValueError('Different dated package')
        return 'IDENTICAL'
    destination.mkdir(parents=True, mode=0o700, exist_ok=True)
    with TemporaryDirectory(dir=destination) as tmp:
        staged = Path(tmp) / 'package'
        staged.mkdir(mode=0o700)
        for name, raw in parts.items():
            with (staged / name).open('xb') as stream:
                stream.write(raw)
        if read_complete(staged, edition, manifest_sha) != parts:
            raise ValueError('Incomplete local copy')
        if target.exists():
            raise FileExistsError(target)
        staged.rename(target)
    if read_complete(target, edition, manifest_sha) != parts:
        raise ValueError('Local readback mismatch')
    return 'COPIED_PRIVATE'


if __name__ == '__main__':
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--source', required=True, type=Path)
    parser.add_argument('--destination', required=True, type=Path)
    parser.add_argument('--date', required=True, type=canonical_date)
    parser.add_argument('--manifest-sha256', required=True)
    args = parser.parse_args()
    status = transfer(args.source, args.destination, args.date, args.manifest_sha256)
    print(json.dumps(dict(status=status, edition=args.date.isoformat(), publication='HOLD')))
