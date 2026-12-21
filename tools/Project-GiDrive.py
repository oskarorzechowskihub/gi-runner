"""Verify durable intent and public readback for the serialized GI projection job."""

import argparse
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import runpy
import sys
from time import sleep
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from gi_drive_promotion_ledger import DrivePromotionLedger, recover_promotion
from gi_promotion_ledger import SCHEMA
from CloudGiWindow import planned_window
from gi_projection_input import input_name, pack_input, restore_input, save_input, verify_fresh_input
from gi_retention_plan import pointer_ids
from ScopedProjectionKv import READBACK_DELAYS, ScopedKv, WORKER_USER_AGENT

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from gi_sources.portal_contract_v2 import upgrade

TOOLS = Path(__file__).parent
PREFIX = "gi-public/v1"
PUBLIC_ORIGIN = "https://sd-portal.oskarorzechowski02.workers.dev"
PUBLIC_FILES = ("index.json", "countries/PL.json")
V2_FILE = "v2/current.json"
V2_MAX_BYTES = 2_000_000          # the public Worker withholds larger v2 (404); bytes >= its UTF-16 length
PUBLIC_HEADERS = {"Cache-Control": "no-cache", "User-Agent": WORKER_USER_AGENT}


class ProjectionReadPending(RuntimeError):
    """Public reads have not observed the pointer that the writer confirmed."""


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

    ledger = DrivePromotionLedger(
        request=request,
        assert_exclusive=serialized_job,
        file_id=os.environ["GI_PROJECTION_LEDGER_ID"],
        parent_id=drive.root_folder,
    )
    return ledger, drive, delivery["read_part"]


class Inspection:
    def __init__(self):
        self.store = ScopedKv()

    def key(self, key, *, missing_ok=False):
        return self.store.key(key, missing_ok=missing_ok)

    def stage_v2(self, generation, data, *, require_staged=False):
        key = f"gi-public/v2/snapshots/{generation}/current.json"
        existing = self.key(key, missing_ok=True)
        if existing is None:
            if require_staged:
                raise ValueError("Staged-only promotion requires the immutable v2 file to exist")
            self.store.put(key, data)
            existing = self.key(key)
        if existing != data:
            raise ValueError("Immutable v2 snapshot does not match the durable intent")

    def legacy_v2(self):
        url = PUBLIC_ORIGIN + "/gi/" + V2_FILE
        with urlopen(Request(url, headers=PUBLIC_HEADERS), timeout=30) as reply:
            if (reply.geturl() != url or reply.headers.get("X-SD-GI-V2-Reader") != "1"
                    or reply.headers.get("X-SD-GI-Generation") is not None):
                raise ValueError("Production Worker must support the shared projection pointer first")
            return json.loads(reply.read())

    def pointer(self):
        raw = self.key(PREFIX + "/current", missing_ok=True)
        return raw.decode("utf-8") if raw is not None else None

    def snapshot_file(self, generation, path):
        if path == V2_FILE:
            return self.key(f"gi-public/v2/snapshots/{generation}/current.json")
        return self.key(f"{PREFIX}/snapshots/{generation}/{path}")

    def public_file(self, generation, path):
        url = PUBLIC_ORIGIN + "/gi/" + (path if path == V2_FILE else "current/" + path)
        if path not in {"index.json", V2_FILE}:
            url += f"?generation={generation}"
        with urlopen(Request(url, headers=PUBLIC_HEADERS), timeout=30) as reply:
            if reply.geturl() != url:
                raise ValueError("Unexpected redirect during public projection readback")
            if reply.headers.get("X-SD-GI") != "kv" or reply.headers.get("X-SD-GI-Generation") != generation:
                raise ProjectionReadPending("Public endpoint has not adopted the intended GI generation")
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
    if "v2_sha256" in pending:
        public_v2 = inspection.public_file(generation, V2_FILE)
        if (sha256(public_v2).hexdigest() != pending["v2_sha256"]
                or public_v2 != inspection.snapshot_file(generation, V2_FILE)):
            raise ValueError("Public v2 does not match the durable intent")
        v2 = json.loads(public_v2)
        if (v2.get("contract") != "gi-portal-current/2"
                or v2.get("generation") != int(generation)
                or v2.get("edition_date") != pending["edition_date"]
                or v2.get("generated_at") != pending["generated_at"]):
            raise ValueError("Public v2 belongs to another edition or generation")
    if inspection.pointer() != pointer:
        raise ValueError("Public pointer changed during readback")
    receipt = {
        "schema": SCHEMA, "status": "POINTER_VERIFIED", "generation": generation,
        "manifest_sha256": promotion["manifest_sha256"],
        "pointer_sha256": sha256(pointer.encode("utf-8")).hexdigest(),
        "promoted_at_utc": now.isoformat().replace("+00:00", "Z"),
    }
    if "v2_sha256" in pending:
        receipt["v2_sha256"] = pending["v2_sha256"]
    return ledger.record(receipt)


def should_build(ledger, inspection, edition, now, *, fresh=False):
    pointer = inspection.pointer()
    pending = ledger.pending()
    if fresh and pending is not None:
        raise ValueError("Fresh GI projection requires a ledger without a pending intent")
    if pending and recover(ledger, inspection, pending, pointer, now) is None:
        if pending["edition_date"] != edition.isoformat():
            raise ValueError("A prior edition has an unresolved promotion intent")
        return True
    active = pointer_ids(pointer)
    if not active:
        if fresh:
            raise ValueError("Fresh GI projection requires an existing verified public generation")
        legacy = inspection.legacy_v2()
        if (legacy.get("contract") != "gi-portal-current/2"
                or legacy.get("relations", {}).get("items") != []):
            raise ValueError("A published v2 relation set requires explicit carry-forward")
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


def prepare(ledger, inspection, edition, projection, receipt, now, *, preserve=None, staged_generation=None,
            fresh_pin=None):
    if fresh_pin is None:
        index = json.loads((projection / "index.json").read_bytes())
    else:
        if preserve is None:
            raise ValueError("Fresh GI input requires an exact retained copy before publication")
        index = verify_fresh_input(projection, *fresh_pin)
        if not should_build(ledger, inspection, edition, now, fresh=True):
            raise ValueError("The requested GI edition already has a verified public generation")
    if (index.get("contract") != "gi-portal-current/1" or index.get("edition_date") != edition.isoformat()
            or "PL" not in index["countries_available"] or receipt.get("status") != "VALIDATED_ONLY"
            or receipt["generation"] != index["generation"] or receipt["generated_at"] != index["generated_at"]):
        raise ValueError("Projection candidate and signed publisher validation disagree")
    generated = datetime.fromisoformat(receipt["generated_at"])
    if not -timedelta(minutes=5) <= now - generated <= timedelta(hours=36):
        raise ValueError("Projection candidate is outside its freshness window")
    pointer = inspection.pointer()
    active = pointer_ids(pointer)
    if fresh_pin is not None and (generated < planned_window(edition)[1]
                                  or not active or int(index["generation"]) <= int(active[0])):
        raise ValueError("Fresh GI input must advance the verified pointer and reach the edition cutoff")
    if active:
        previous_v2 = json.loads(inspection.snapshot_file(active[0], V2_FILE))
    else:
        previous_v2 = inspection.legacy_v2()
    if (previous_v2.get("relations", {}).get("items") != []
            or not isinstance(previous_v2.get("markets"), dict) or not previous_v2["markets"]):
        raise ValueError("Current v2 includes compatibility data requiring carry-forward")
    v2 = upgrade(index, markets=previous_v2["markets"])
    v2_raw = json.dumps(v2, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(v2_raw) > V2_MAX_BYTES:
        raise ValueError("v2 exceeds what the public v2 reader serves; it would be withheld after promotion")
    generation = str(receipt["generation"])
    intent = {
        "generation": generation, "edition_date": edition.isoformat(),
        "generated_at": receipt["generated_at"], "manifest_sha256": receipt["manifest_sha256"],
        "files": receipt["files"], "before_pointer": pointer, "v2_sha256": sha256(v2_raw).hexdigest(),
    }
    if preserve is not None or staged_generation is not None:
        pending = ledger.pending()
        if fresh_pin is not None and pending is not None:
            raise ValueError("A projection intent appeared after the fresh GI input check")
        if pending is not None and pending != intent:
            raise ValueError("Signed candidate does not match the durable projection intent")
        if staged_generation is not None and (pending is None or generation != staged_generation):
            raise ValueError("Staged-only promotion requires the authorized durable intent")
    if preserve is not None:
        preserve(intent)
    status = ledger.prepare(intent)
    if staged_generation is None:
        inspection.stage_v2(generation, v2_raw)
    else:
        inspection.stage_v2(generation, v2_raw, require_staged=True)
    if inspection.pointer() != pointer:
        raise ValueError("GI pointer changed while staging")
    return status


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("check", "prepare", "finalize"))
    parser.add_argument("--date", type=date.fromisoformat, required=True)
    parser.add_argument("--projection", type=Path)
    parser.add_argument("--receipt", type=Path)
    parser.add_argument("--recovery-input", type=Path)
    parser.add_argument("--staged-generation")
    parser.add_argument("--fresh-generation")
    parser.add_argument("--fresh-input-sha256")
    parser.add_argument("--fresh-input", type=Path)
    args = parser.parse_args()
    fresh_pin = (args.fresh_generation, args.fresh_input_sha256)
    fresh = any(value is not None for value in fresh_pin) or args.fresh_input is not None
    if fresh and (not all(fresh_pin) or args.action == "finalize"
                  or (args.action == "check") != (args.fresh_input is not None)
                  or args.projection is None or args.recovery_input is not None or args.staged_generation is not None):
        parser.error("Fresh GI requires a separate complete pin and cannot use the recovery or staged route")
    try:
        serialized_job()
        ledger, drive, read_part = drive_ledger()
        inspection, now = Inspection(), datetime.now(timezone.utc)
        if args.staged_generation is not None:
            pending = ledger.pending()
            if (args.recovery_input is not None or pending is None
                    or pending["generation"] != args.staged_generation):
                raise ValueError("Staged-only promotion requires the authorized durable intent and stored Drive input")
        if args.action == "check":
            if fresh:
                raw = args.fresh_input.read_bytes()
                if sha256(raw).hexdigest() != args.fresh_input_sha256:
                    raise ValueError("Fresh GI source bytes do not match the authorized SHA-256")
                restore_input(raw, args.projection)
                verify_fresh_input(args.projection, *fresh_pin)
                if not should_build(ledger, inspection, args.date, now, fresh=True):
                    raise ValueError("The requested GI edition already has a verified public generation")
                print("required=true\nrestored=true")
                return
            seed = args.recovery_input.read_bytes() if args.recovery_input is not None else None
            seeded = seed is not None
            if seeded and ledger.pending() is None:
                raise ValueError("An explicit recovery input requires an existing durable intent")
            required = should_build(ledger, inspection, args.date, now)
            pending = ledger.pending() if required else None
            if pending is not None:
                if args.projection is None:
                    parser.error("check requires a projection directory to restore a pending generation")
                name = input_name(pending)
                raw = read_part(drive, drive.root_folder, name)
                if raw is None and seeded:
                    raw = seed
                if raw is None:
                    raise ValueError(f"Exact recovery input missing for pending generation {pending['generation']}")
                if seeded and raw != seed:
                    raise ValueError("Supplied recovery input disagrees with the copy already preserved on Drive")
                restore_input(raw, args.projection)
            print(f"required={str(required).lower()}")
            print(f"restored={str(pending is not None).lower()}")
        elif args.action == "prepare":
            if args.projection is None or args.receipt is None:
                parser.error("prepare requires the local projection and validation receipt")
            receipt = json.loads(args.receipt.read_bytes())
            def preserve(intent):
                save_input(drive, read_part, intent, pack_input(args.projection))

            print(prepare(ledger, inspection, args.date, args.projection, receipt, now,
                          preserve=None if args.staged_generation else preserve,
                          staged_generation=args.staged_generation,
                          fresh_pin=fresh_pin if fresh else None))
        else:
            pending = ledger.pending()
            if not pending or pending["edition_date"] != args.date.isoformat():
                raise ValueError("No matching durable intent to finalize")
            recorded = None
            for delay in READBACK_DELAYS:
                if delay:
                    sleep(delay)
                try:
                    recorded = recover(ledger, inspection, pending, inspection.pointer(), now)
                except ProjectionReadPending:
                    if delay == READBACK_DELAYS[-1]:
                        raise
                    continue
                # GI-I31: a pointer still read as before_pointer (None) may be a stale read; it gets the same planned
                # waits. Any other disagreement raises in recover and stops at once.
                if recorded is not None:
                    break
            if recorded is None:
                raise ValueError("GI pointer has not advanced; retain the durable intent")
            print(json.dumps(recorded))
    except HTTPError as error:
        raise SystemExit(f"GI projection readback HTTP {error.code}; retry through the same job") from None
    except (ValueError, KeyError, TypeError, OSError, URLError, RuntimeError) as error:
        raise SystemExit(f"GI projection ledger: {error}") from None


if __name__ == "__main__":
    main()
