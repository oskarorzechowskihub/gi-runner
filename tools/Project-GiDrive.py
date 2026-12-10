"""Verify durable intent and public readback for the serialized GI projection job."""

import argparse
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import runpy
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from gi_drive_promotion_ledger import DrivePromotionLedger, recover_promotion
from gi_promotion_ledger import SCHEMA
from gi_retention_plan import pointer_ids

TOOLS = Path(__file__).parent
PREFIX = "gi-public/v1"
PUBLIC_ORIGIN = "https://sd-portal.oskarorzechowski02.workers.dev"
PUBLIC_FILES = ("index.json", "countries/PL.json")


def serialized_job():
    if (
        os.environ.get("GITHUB_ACTIONS") != "true"
        or os.environ.get("GITHUB_REF") != "refs/heads/main"
        or os.environ.get("GITHUB_JOB") != "portal-projection"
    ):
        raise ValueError("This ledger belongs to the serialized projection job on main")


def drive_ledger():
    delivery = runpy.run_path(str(TOOLS / "Deliver-GiDrive.py"))
    drive = delivery["Drive"](json.loads(os.environ["GI_DRIVE_OAUTH"]))

    def request(method, path, body=None, mime=None):
        headers = dict(drive.headers)
        if mime:
            headers["Content-Type"] = mime
        raw = delivery["http"]("https://www.googleapis.com" + path, method, body, headers)
        return raw if "alt=media" in path else json.loads(raw)

    return DrivePromotionLedger(
        request=request,
        assert_exclusive=serialized_job,
        file_id=os.environ["GI_PROJECTION_LEDGER_ID"],
        parent_id=drive.root_folder,
    )


class Inspection:
    def __init__(self):
        account = os.environ["CLOUDFLARE_ACCOUNT_ID"]
        namespace = os.environ["SD_PORTAL_FILES_KV_NAMESPACE_ID"]
        if not all(re.fullmatch(r"[a-f0-9]{32}", value) for value in (account, namespace)):
            raise ValueError("Invalid production KV binding")
        self.base = f"https://api.cloudflare.com/client/v4/accounts/{account}/storage/kv/namespaces/{namespace}"
        self.token = os.environ["CLOUDFLARE_API_TOKEN"]

    def key(self, key, *, missing_ok=False):
        request = Request(self.base + "/values/" + quote(key, safe=""),
                          headers={"Authorization": "Bearer " + self.token})
        try:
            with urlopen(request, timeout=30) as reply:
                return reply.read()
        except HTTPError as error:
            if missing_ok and error.code == 404:
                return None
            raise

    def pointer(self):
        raw = self.key(PREFIX + "/current", missing_ok=True)
        return raw.decode("utf-8") if raw is not None else None

    def snapshot_file(self, generation, path):
        return self.key(f"{PREFIX}/snapshots/{generation}/{path}")

    def public_file(self, generation, path):
        url = f"{PUBLIC_ORIGIN}/gi/current/{path}"
        if path != "index.json":
            url += f"?generation={generation}"
        with urlopen(Request(url, headers={"Cache-Control": "no-cache"}), timeout=30) as reply:
            if (reply.geturl() != url or reply.headers.get("X-SD-GI") != "kv"
                    or reply.headers.get("X-SD-GI-Generation") != generation):
                raise ValueError("Public endpoint has not adopted the intended GI generation")
            return reply.read()


def recover(ledger, inspection, pending, pointer, now):
    if pointer == pending["before_pointer"]:
        return None
    generation = pending["generation"]
    snapshot = {
        "pointer": pointer,
        "manifests": {generation: inspection.snapshot_file(generation, "manifest.json").decode("utf-8")},
    }
    public = {path: inspection.public_file(generation, path) for path in PUBLIC_FILES}
    promotion = recover_promotion(pending, snapshot, public)
    if inspection.pointer() != pointer:
        raise ValueError("Public pointer changed during readback")
    receipt = {
        "schema": SCHEMA, "status": "POINTER_VERIFIED", "generation": generation,
        "manifest_sha256": promotion["manifest_sha256"],
        "pointer_sha256": sha256(pointer.encode("utf-8")).hexdigest(),
        "promoted_at_utc": now.isoformat().replace("+00:00", "Z"),
    }
    return ledger.record(receipt)


def should_build(ledger, inspection, edition, now):
    pointer = inspection.pointer()
    pending = ledger.pending()
    if pending and recover(ledger, inspection, pending, pointer, now) is None:
        if pending["edition_date"] != edition.isoformat():
            raise ValueError("A prior edition has an unresolved promotion intent")
        return True
    active = pointer_ids(pointer)
    if not active:
        return True
    generation = active[0]
    index = json.loads(inspection.snapshot_file(generation, "index.json"))
    if (index.get("contract") != "gi-portal-current/1" or type(index.get("generation")) is not int
            or str(index["generation"]) != generation):
        raise ValueError("Active index does not match the GI pointer")
    if not any(item["generation"] == generation and
               item["pointer_sha256"] == sha256(pointer.encode("utf-8")).hexdigest()
               for item in ledger.records()):
        raise ValueError("Active GI generation has no matching durable receipt")
    return date.fromisoformat(index["edition_date"]) < edition


def prepare(ledger, inspection, edition, projection, receipt, now):
    index = json.loads((projection / "index.json").read_bytes())
    if (index.get("contract") != "gi-portal-current/1" or index.get("edition_date") != edition.isoformat()
            or "PL" not in index["countries_available"] or receipt.get("status") != "VALIDATED_ONLY"
            or receipt["generation"] != index["generation"] or receipt["generated_at"] != index["generated_at"]):
        raise ValueError("Projection candidate and signed publisher validation disagree")
    generated = datetime.fromisoformat(receipt["generated_at"])
    if not -timedelta(minutes=5) <= now - generated <= timedelta(hours=36):
        raise ValueError("Projection candidate is outside its freshness window")
    return ledger.prepare({
        "generation": str(receipt["generation"]), "edition_date": edition.isoformat(),
        "generated_at": receipt["generated_at"], "manifest_sha256": receipt["manifest_sha256"],
        "files": receipt["files"], "before_pointer": inspection.pointer(),
    })


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("check", "prepare", "finalize"))
    parser.add_argument("--date", type=date.fromisoformat, required=True)
    parser.add_argument("--projection", type=Path)
    parser.add_argument("--receipt", type=Path)
    args = parser.parse_args()
    try:
        serialized_job()
        ledger, inspection, now = drive_ledger(), Inspection(), datetime.now(timezone.utc)
        if args.action == "check":
            print(f"required={str(should_build(ledger, inspection, args.date, now)).lower()}")
        elif args.action == "prepare":
            if args.projection is None or args.receipt is None:
                parser.error("prepare requires the local projection and validation receipt")
            print(prepare(ledger, inspection, args.date, args.projection,
                          json.loads(args.receipt.read_bytes()), now))
        else:
            pending = ledger.pending()
            if not pending or pending["edition_date"] != args.date.isoformat():
                raise ValueError("No matching durable intent to finalize")
            recorded = recover(ledger, inspection, pending, inspection.pointer(), now)
            if recorded is None:
                raise ValueError("GI pointer has not advanced; retain the durable intent")
            print(json.dumps(recorded))
    except HTTPError as error:
        raise SystemExit(f"GI projection readback HTTP {error.code}; retry through the same job") from None
    except (ValueError, KeyError, TypeError, OSError, URLError, RuntimeError) as error:
        raise SystemExit(f"GI projection ledger: {error}") from None


if __name__ == "__main__":
    main()
