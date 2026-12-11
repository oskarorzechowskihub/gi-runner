"""Fixed-ID Drive promotion ledger protocol, with no bundled network transport."""
from hashlib import sha256
from datetime import date, datetime
from http.client import IncompleteRead
import json
import re
from time import sleep
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode

from gi_promotion_ledger import DIGEST, IDENTITY_FIELDS, encoded, validate_record
from gi_retention_plan import manifested_keys, pointer_ids, valid_id

LEDGER_SCHEMA = "sd-gi-drive-promotion-ledger/1"
FILE_ID = re.compile(r"[A-Za-z0-9_-]{20,120}")
FIELDS = "id,parents,mimeType,trashed,version,sha256Checksum,appProperties,capabilities(canEdit)"
APP_PROPERTY = "sdGiProjectionLedger"
MIME = "application/json"
READ_DELAYS = (0, 1, 3)


class DriveLedgerConflict(ValueError):
    """Drive ledger identity or bytes changed outside this operation."""


class DriveReadUnstable(DriveLedgerConflict):
    """Drive metadata and media do not yet describe the same revision."""


def transient(error):
    if isinstance(error, HTTPError):
        return error.code in {408, 429, 500, 502, 503, 504}
    return isinstance(error, (DriveReadUnstable, URLError, TimeoutError, ConnectionError, IncompleteRead))


def parse_ledger(raw):
    ledger = json.loads(raw)
    if (
        not isinstance(ledger, dict) or set(ledger) != {"schema", "receipts", "pending"}
        or ledger["schema"] != LEDGER_SCHEMA or not isinstance(ledger["receipts"], list)
        or encoded(ledger) != raw
    ):
        raise DriveLedgerConflict("malformed fixed Drive ledger")
    pending = ledger["pending"]
    if pending is not None:
        validate_intent(pending)
    by_generation = {}
    for item in ledger["receipts"]:
        validate_record(item)
        if item["generation"] in by_generation:
            raise DriveLedgerConflict("duplicate generation in fixed Drive ledger")
        by_generation[item["generation"]] = item
    if pending is not None and pending["generation"] in by_generation:
        raise DriveLedgerConflict("pending generation is already recorded")
    return pending, by_generation


def validate_intent(intent):
    if (
        not isinstance(intent, dict)
        or set(intent) not in ({"generation", "manifest_sha256", "edition_date", "generated_at", "files", "before_pointer"},
                               {"generation", "manifest_sha256", "edition_date", "generated_at", "files", "before_pointer", "v2_sha256"})
        or not valid_id(intent["generation"]) or not isinstance(intent["manifest_sha256"], str)
        or not DIGEST.fullmatch(intent["manifest_sha256"])
        or not isinstance(intent["generated_at"], str) or not intent["generated_at"].endswith("Z")
        or not isinstance(intent["edition_date"], str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", intent["edition_date"])
        or type(intent["files"]) is not int or intent["files"] < 2
        or (intent["before_pointer"] is not None and not isinstance(intent["before_pointer"], str))
    ):
        raise DriveLedgerConflict("malformed promotion intent")
    if "v2_sha256" in intent and not DIGEST.fullmatch(str(intent["v2_sha256"])):
        raise DriveLedgerConflict("malformed v2 digest")
    datetime.fromisoformat(intent["generated_at"])
    date.fromisoformat(intent["edition_date"])
    before = pointer_ids(intent["before_pointer"])
    if before and int(before[0]) >= int(intent["generation"]):
        raise DriveLedgerConflict("the proposed generation must advance the saved pointer")


def intended_pointer(intent):
    before = pointer_ids(intent["before_pointer"])
    return json.dumps({
        "schema": "sd-gi-public-pointer/1", "current": intent["generation"],
        "previous": before[0] if before else None,
    }, separators=(",", ":"), ensure_ascii=False)


def recover_promotion(intent, snapshot, public_files):
    validate_intent(intent)
    if snapshot["pointer"] == intent["before_pointer"]:
        return None
    if snapshot["pointer"] != intended_pointer(intent):
        raise DriveLedgerConflict("active pointer is neither the saved pre-state nor the intended promotion")
    generation = intent["generation"]
    wire_manifest = snapshot["manifests"].get(generation)
    keys = manifested_keys(generation, wire_manifest, intent["manifest_sha256"])
    if not keys or len(keys) != intent["files"] + 1:
        raise DriveLedgerConflict("published manifest does not match the durable intent")
    manifest = json.loads(wire_manifest)
    if manifest.get("generated_at") != intent["generated_at"]:
        raise DriveLedgerConflict("published manifest timestamp does not match the durable intent")
    for path in ("index.json", "countries/PL.json"):
        raw = public_files.get(path)
        fact = manifest["files"].get(path)
        if not isinstance(raw, bytes) or fact != {"bytes": len(raw), "sha256": sha256(raw).hexdigest()}:
            raise DriveLedgerConflict("anonymous index and PL do not match the prepared generation")
        public = json.loads(raw)
        if (
            public.get("contract") != "gi-portal-current/1" or type(public.get("generation")) is not int
            or public["generation"] != int(generation)
            or (path == "index.json" and public.get("edition_date") != intent["edition_date"])
        ):
            raise DriveLedgerConflict("anonymous index or PL belongs to another edition or generation")
    return {
        "generation": int(generation), "status": "ALREADY_CURRENT",
        "manifest_sha256": intent["manifest_sha256"], "generated_at": intent["generated_at"], "files": intent["files"],
    }


class DrivePromotionLedger:
    def __init__(self, *, request, assert_exclusive, file_id, parent_id):
        if not FILE_ID.fullmatch(file_id) or not FILE_ID.fullmatch(parent_id) or file_id == parent_id:
            raise ValueError("fixed Drive ledger and parent IDs are required")
        self.request = request
        self.assert_exclusive = assert_exclusive
        self.file_id = file_id
        self.parent_id = parent_id
        path = f"/drive/v3/files/{file_id}?"
        self.metadata_path = path + urlencode({"supportsAllDrives": "true", "fields": FIELDS})
        self.media_path = path + urlencode({"supportsAllDrives": "true", "alt": "media"})
        self.update_path = "/upload" + path + urlencode({
            "supportsAllDrives": "true", "uploadType": "media", "fields": FIELDS,
        })
        self._expected = None

    def metadata(self, reply):
        if (
            reply.get("id") != self.file_id or reply.get("parents") != [self.parent_id]
            or reply.get("mimeType") != MIME or reply.get("trashed") is not False
            or reply.get("appProperties", {}).get(APP_PROPERTY) != "1"
            or reply.get("capabilities", {}).get("canEdit") is not True
            or not isinstance(reply.get("version"), str) or not re.fullmatch(r"[1-9][0-9]*", reply["version"])
        ):
            raise DriveLedgerConflict("fixed Drive ledger binding or access does not match")
        return int(reply["version"]), reply.get("sha256Checksum")

    def read_once(self):
        self.assert_exclusive()
        first = self.metadata(self.request("GET", self.metadata_path))
        raw = self.request("GET", self.media_path)
        second = self.metadata(self.request("GET", self.metadata_path))
        if not isinstance(raw, bytes):
            raise DriveLedgerConflict("Drive media read must return exact bytes")
        digest = sha256(raw).hexdigest()
        if first != second or second[1] not in {None, digest}:
            raise DriveReadUnstable("Drive version or checksum changed during media read")
        pending, indexed = parse_ledger(raw)
        return second[0], digest, pending, indexed

    def snapshot(self):
        for delay in READ_DELAYS:
            if delay:
                sleep(delay)
            try:
                return self.read_once()
            except (DriveReadUnstable, OSError, IncompleteRead) as error:
                if not transient(error) or delay == READ_DELAYS[-1]:
                    raise

    def state(self):
        version, digest, pending, indexed = self.snapshot()
        observed = version, digest
        if self._expected is not None and observed != self._expected:
            raise DriveLedgerConflict("Drive ledger changed outside the serialized writer")
        self._expected = observed
        return version, pending, indexed

    def records(self):
        _, _, indexed = self.state()
        return list(indexed.values())

    def pending(self):
        _, pending, _ = self.state()
        return pending

    def prepare(self, intent):
        validate_intent(intent)
        version, pending, indexed = self.state()
        if intent["generation"] in indexed or (pending is not None and pending != intent):
            raise DriveLedgerConflict("unresolved or already-published generation blocks a new intent")
        if pending is None:
            self.write(version, intent, indexed)
            return "INTENT_RECORDED"
        return "INTENT_ALREADY_RECORDED"

    def record(self, receipt):
        validate_record(receipt)
        version, pending, indexed = self.state()
        previous = indexed.get(receipt["generation"])
        if previous is not None:
            if any(previous.get(key) != receipt.get(key) for key in IDENTITY_FIELDS):
                raise DriveLedgerConflict("existing Drive receipt disagrees with the verified promotion")
            return self.result("ALREADY_RECORDED", previous)

        if (
            pending is None or any(pending[key] != receipt[key] for key in ("generation", "manifest_sha256"))
            or pending.get("v2_sha256") != receipt.get("v2_sha256")
            or sha256(intended_pointer(pending).encode("utf-8")).hexdigest() != receipt["pointer_sha256"]
        ):
            raise DriveLedgerConflict("promotion has no matching durable Drive intent")
        return self.result("RECORDED", self.write(version, None, indexed | {receipt["generation"]: receipt})[receipt["generation"]])

    def write(self, version, pending, indexed):
        content = encoded({"schema": LEDGER_SCHEMA, "receipts": list(indexed.values()), "pending": pending})
        digest = sha256(content).hexdigest()
        self.assert_exclusive()
        try:
            update_version, update_digest = self.metadata(self.request("PATCH", self.update_path, content, MIME))
        except (OSError, IncompleteRead, json.JSONDecodeError) as error:
            if not isinstance(error, json.JSONDecodeError) and not transient(error):
                raise
            update_version = None
        else:
            if update_version <= version or update_digest not in {None, digest}:
                raise DriveLedgerConflict("Drive write acknowledgement does not match the proposed revision")

        # A PATCH can succeed even when its response is lost. Settle it by reading
        # the same file and exact target revision, without sending a second PATCH.
        for delay in READ_DELAYS:
            if delay:
                sleep(delay)
            try:
                new_version, new_digest, saved_pending, saved = self.read_once()
            except (DriveReadUnstable, OSError, IncompleteRead) as error:
                if not transient(error):
                    raise
                continue
            if (new_version, new_digest) == self._expected:
                continue
            if (
                new_version <= version or (update_version is not None and new_version != update_version)
                or new_digest != digest or saved_pending != pending or saved != indexed
            ):
                raise DriveLedgerConflict("Drive update did not match version and exact readback")
            self._expected = new_version, new_digest
            return saved
        raise DriveLedgerConflict("Drive PATCH outcome is unresolved; retain the intent and inspect the same file")

    def result(self, status, receipt):
        version, digest = self._expected
        return {
            "status": status, "sha256": sha256(encoded(receipt)).hexdigest(), "receipt": receipt,
            "ledger_version": version, "ledger_sha256": digest,
        }
