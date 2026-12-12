"""Store only the signed publisher's exact, public-candidate input on private Drive."""

from base64 import b64decode, b64encode
from hashlib import sha256
import json
import re

from gi_promotion_ledger import DIGEST, encoded
from gi_retention_plan import valid_id


COUNTRY_FILE = re.compile(r"countries/[A-Z]{2}\.json")
MAX_BYTES = 20 * 1024**2


def input_name(identity):
    generation = str(identity["generation"])
    digest = identity["manifest_sha256"]
    if not valid_id(generation) or not isinstance(digest, str) or not DIGEST.fullmatch(digest):
        raise ValueError("Invalid projection recovery identity")
    return f"GI_PROJECTION_INPUT_{generation}_{digest}.json"


def pack_input(source):
    paths = [source / "index.json", *sorted((source / "countries").glob("*.json"))]
    return encoded({path.relative_to(source).as_posix(): b64encode(path.read_bytes()).decode("ascii")
                    for path in paths})


def verify_fresh_input(projection, generation, digest):
    if not valid_id(generation) or not isinstance(digest, str) or not DIGEST.fullmatch(digest):
        raise ValueError("A fresh projection requires an exact generation and input SHA-256")
    packed = pack_input(projection)
    if sha256(packed).hexdigest() != digest:
        raise ValueError("Fresh GI input does not match the authorized SHA-256")
    index = json.loads((projection / "index.json").read_bytes())
    if type(index.get("generation")) is not int or str(index["generation"]) != generation:
        raise ValueError("Fresh GI input does not match the authorized generation")
    return index


def restore_input(raw, target):
    if len(raw) > (MAX_BYTES + 2) // 3 * 4 + 128_000:
        raise ValueError("Projection recovery input exceeds the publisher size limit")
    files = json.loads(raw)
    if (not isinstance(files, dict) or "index.json" not in files or not 2 <= len(files) <= 677
            or any(name != "index.json" and not COUNTRY_FILE.fullmatch(name) for name in files)
            or any(not isinstance(value, str) for value in files.values()) or encoded(files) != raw):
        raise ValueError("Malformed projection recovery input")
    data = {name: b64decode(value, validate=True) for name, value in files.items()}
    if sum(map(len, data.values())) > MAX_BYTES:
        raise ValueError("Projection recovery input exceeds the publisher size limit")
    target.mkdir(parents=True, exist_ok=True)
    if any(target.iterdir()):
        raise ValueError("Projection recovery requires an empty target")
    (target / "countries").mkdir()
    for name, content in data.items():
        (target / name).write_bytes(content)


def save_input(drive, read_part, identity, raw):
    name = input_name(identity)
    existing = read_part(drive, drive.root_folder, name)
    if existing is None:
        created = drive.put(drive.root_folder, name, raw)
        if created.get("parents") != [drive.root_folder] or drive.media(created["id"]) != raw:
            raise ValueError("Drive recovery input did not match after upload")
    elif existing != raw:
        raise ValueError("Saved projection recovery input differs from the signed candidate")
    return name
