"""Small, local-only immutable promotion receipt ledger."""
from datetime import datetime
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile

SCHEMA = "sd-gi-promotion-receipt/1"
GENERATION = re.compile(r"[1-9][0-9]{0,15}")
DIGEST = re.compile(r"[a-f0-9]{64}")
IDENTITY_FIELDS = ("generation", "manifest_sha256", "pointer_sha256", "v2_sha256")


def encoded(record):
    return (json.dumps(record, sort_keys=True, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


def validate_record(record):
    if (
        not isinstance(record, dict)
        or set(record) - {"v2_sha256"} != {"schema", "status", "generation", "manifest_sha256", "promoted_at_utc", "pointer_sha256"}
        or record["schema"] != SCHEMA or record["status"] != "POINTER_VERIFIED"
        or not isinstance(record["generation"], str) or not GENERATION.fullmatch(record["generation"])
        or int(record["generation"]) >= 2**53
        or not all(isinstance(record[key], str) and DIGEST.fullmatch(record[key])
                   for key in ("manifest_sha256", "pointer_sha256"))
        or not isinstance(record["promoted_at_utc"], str) or not record["promoted_at_utc"].endswith("Z")
    ):
        raise ValueError("malformed promotion receipt")
    if "v2_sha256" in record and not DIGEST.fullmatch(str(record["v2_sha256"])):
        raise ValueError("malformed v2 receipt digest")
    datetime.fromisoformat(record["promoted_at_utc"])


class PromotionLedger:
    def __init__(self, directory):
        self.directory = Path(directory)

    def path(self, generation):
        if not isinstance(generation, str) or not GENERATION.fullmatch(generation) or int(generation) >= 2**53:
            raise ValueError("invalid generation for promotion receipt")
        return self.directory / f"promotion-{generation}.json"

    def decode(self, path, raw):
        record = json.loads(raw)
        validate_record(record)
        if self.path(record["generation"]) != path or encoded(record) != raw:
            raise ValueError("malformed promotion receipt")
        return record

    def read(self, path):
        raw = path.read_bytes()
        return self.decode(path, raw), sha256(raw).hexdigest()

    def records(self):
        return [self.read(path)[0] for path in sorted(self.directory.glob("promotion-*.json"))]

    def pending(self):
        return None

    def record(self, receipt):
        target = self.path(receipt["generation"])
        data = encoded(receipt)
        self.decode(target, data)
        self.directory.mkdir(exist_ok=True)
        created = False
        if not target.exists():
            temporary = None
            try:
                with NamedTemporaryFile(dir=self.directory, prefix=".promotion-", suffix=".pending", delete=False) as out:
                    temporary = Path(out.name)
                    out.write(data)
                    out.flush()
                    os.fsync(out.fileno())
                # A hard link publishes the already synced file without replacing a concurrent receipt.
                try:
                    os.link(temporary, target)
                    created = True
                except FileExistsError:
                    pass
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
        saved, digest = self.read(target)
        if any(saved.get(key) != receipt.get(key) for key in IDENTITY_FIELDS):
            raise ValueError("existing durable receipt disagrees with the verified promotion")
        return {"status": "RECORDED" if created else "ALREADY_RECORDED", "sha256": digest, "receipt": saved}
