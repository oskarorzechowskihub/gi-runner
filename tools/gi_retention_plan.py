"""Plan public-GI snapshot retention from a complete, read-only KV inventory."""
import argparse
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import re

from gi_promotion_ledger import PromotionLedger, SCHEMA as RECEIPT_SCHEMA

PREFIX = "gi-public/v1/snapshots/"
KEEP_COUNT = 14
MAX_SAFE_ID = 2**53 - 1
INVENTORY_KEY = re.compile(re.escape(PREFIX) + r"([1-9][0-9]{0,15})/(.+)")
PUBLIC_FILE = re.compile(r"(?:index\.json|countries/[A-Z]{2}\.json)")
DIGEST = re.compile(r"[0-9a-f]{64}")


def valid_id(value):
    return isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,15}", value) and int(value) <= MAX_SAFE_ID


def pointer_ids(raw):
    if raw is None:
        return ()
    pointer = json.loads(raw)
    if (
        not isinstance(pointer, dict) or set(pointer) != {"schema", "current", "previous"}
        or pointer["schema"] != "sd-gi-public-pointer/1" or not valid_id(pointer["current"])
    ):
        raise ValueError("invalid or unrecognized public pointer")
    if pointer["previous"] is None:
        return (pointer["current"],)
    if not valid_id(pointer["previous"]) or pointer["previous"] == pointer["current"]:
        raise ValueError("invalid previous generation")
    return pointer["current"], pointer["previous"]


def authority_fingerprint(pointer, rollback_pointers, staging_ids, history):
    protected = set(pointer_ids(pointer))
    for raw in rollback_pointers:
        protected.update(pointer_ids(raw))
    if any(not valid_id(value) for value in staging_ids):
        raise ValueError("invalid staged generation ID")
    protected.update(staging_ids)
    receipts = [(generation, promoted.isoformat(), digest)
                for generation, (promoted, digest) in sorted(history.items(), key=lambda item: int(item[0]))]
    exact = json.dumps([pointer, list(rollback_pointers), sorted(staging_ids), receipts],
                       separators=(",", ":"), ensure_ascii=False)
    return protected, sha256(exact.encode("utf-8")).hexdigest()


def promotion_history(receipts):
    history = {}
    for item in receipts:
        generation, digest, timestamp = (item[key] for key in ("generation", "manifest_sha256", "promoted_at_utc"))
        if (
            item.get("status") != "POINTER_VERIFIED" or not valid_id(generation)
            or not isinstance(digest, str) or not DIGEST.fullmatch(digest)
            or not isinstance(timestamp, str) or not timestamp.endswith("Z")
        ):
            raise ValueError("unverified or invalid published-generation receipt")
        promoted = datetime.fromisoformat(timestamp)
        previous = history.get(generation)
        if previous is not None and previous[1] != digest:
            raise ValueError("different manifest hashes for one promoted generation")
        history[generation] = (max(previous[0], promoted) if previous else promoted, digest)
    return history


def manifested_keys(generation, raw, expected_digest):
    if not isinstance(raw, str) or sha256(raw.encode("utf-8")).hexdigest() != expected_digest:
        return None
    manifest = json.loads(raw)
    if (
        not isinstance(manifest, dict) or manifest.get("schema") != "sd-gi-public-snapshot/1"
        or type(manifest.get("generation")) is not int or manifest["generation"] != int(generation)
        or not isinstance(manifest.get("files"), dict) or "index.json" not in manifest["files"]
    ):
        return None
    for name, info in manifest["files"].items():
        if (
            not PUBLIC_FILE.fullmatch(name) or not isinstance(info, dict)
            or type(info.get("bytes")) is not int or info["bytes"] <= 0
            or not isinstance(info.get("sha256"), str) or not DIGEST.fullmatch(info["sha256"])
        ):
            return None
    prefix = f"{PREFIX}{generation}/"
    return {prefix + name for name in manifest["files"]} | {prefix + "manifest.json"}


def plan_retention(*, pointer, rollback_pointers, staging_ids, receipts, inventory, inventory_complete,
                   manifests, deletes_available):
    if not isinstance(rollback_pointers, list) or not isinstance(staging_ids, list):
        raise ValueError("rollback pointers and staged IDs must be explicit lists")
    history = promotion_history(receipts)
    keep, guard = authority_fingerprint(pointer, rollback_pointers, staging_ids, history)
    live = pointer_ids(pointer)
    newest = sorted(history, key=lambda generation: (history[generation][0], int(generation)), reverse=True)
    keep.update(newest[:KEEP_COUNT])
    plan = {"mode": "PLAN_ONLY", "keep_count": KEEP_COUNT, "protected": sorted(keep, key=int),
            "authority_sha256": guard, "generation": None, "data_keys": [], "manifest_key_last": None}

    if inventory_complete is not True:
        return plan | {"status": "HOLD_INCOMPLETE_INVENTORY"}
    if not live:
        return plan | {"status": "NO_ACTIVE_POINTER"}
    if any(generation not in history for generation in live):
        return plan | {"status": "HOLD_UNCONFIRMED_CURRENT_OR_PREVIOUS"}
    if type(deletes_available) is not int or not 0 <= deletes_available <= 1000:
        return plan | {"status": "HOLD_DELETE_BUDGET_UNKNOWN"}

    present = {}
    for key in inventory:
        match = INVENTORY_KEY.fullmatch(key)
        if match and valid_id(match[1]):
            present.setdefault(match[1], set()).add(key)
    required = set(live) | set(newest[:KEEP_COUNT])
    for raw in rollback_pointers:
        required.update(pointer_ids(raw))
    for generation in sorted(required, key=int):
        receipt = history.get(generation)
        if not receipt or manifested_keys(generation, manifests.get(generation), receipt[1]) != present.get(generation, set()):
            return plan | {"status": "HOLD_UNCONFIRMED_PROTECTED_SNAPSHOT", "generation_to_check": generation}
    for generation in newest[KEEP_COUNT:][::-1]:
        if generation in keep or int(generation) >= int(live[0]):
            continue
        keys = manifested_keys(generation, manifests.get(generation), history[generation][1])
        if not keys or keys != present.get(generation):
            continue
        if len(keys) > deletes_available:
            return plan | {"status": "HOLD_INSUFFICIENT_DELETE_BUDGET", "required_deletes": len(keys)}
        manifest_key = f"{PREFIX}{generation}/manifest.json"
        return plan | {"status": "ELIGIBLE_FOR_SEPARATE_APPROVAL", "generation": generation,
                       "data_keys": sorted(keys - {manifest_key}), "manifest_key_last": manifest_key,
                       "required_deletes": len(keys)}
    return plan | {"status": "NO_VERIFIED_CANDIDATE"}


def recheck_authority(plan, *, pointer, rollback_pointers, staging_ids, receipts):
    keep, current_guard = authority_fingerprint(pointer, rollback_pointers, staging_ids, promotion_history(receipts))
    if current_guard != plan["authority_sha256"] or plan["generation"] in keep:
        raise ValueError("retention authority changed, discard the plan")


def observed_promotion(snapshot, publication, observed_at):
    status = publication.get("status")
    generation = publication.get("generation")
    live = pointer_ids(snapshot["pointer"])
    if (
        status not in {"POINTER_VERIFIED", "ALREADY_CURRENT", "CURRENT_REPAIRED"}
        or type(generation) is not int or not live or live[0] != str(generation)
        or snapshot["inventory_complete"] is not True
    ):
        raise ValueError("publication receipt does not match the observed active generation")
    generation = live[0]
    digest = publication.get("manifest_sha256")
    raw_manifest = snapshot["manifests"].get(generation)
    keys = manifested_keys(generation, raw_manifest, digest)
    prefix = f"{PREFIX}{generation}/"
    actual = {key for key in snapshot["inventory"] if key.startswith(prefix)}
    if (
        not keys or keys != actual or type(publication.get("files")) is not int
        or publication["files"] != len(keys) - 1
        or not isinstance(publication.get("generated_at"), str)
        or json.loads(raw_manifest).get("generated_at") != publication.get("generated_at")
    ):
        raise ValueError("observed snapshot does not match the publisher manifest")
    if observed_at.utcoffset() != timezone.utc.utcoffset(observed_at):
        raise ValueError("promotion observation must use UTC")
    return {
        "schema": RECEIPT_SCHEMA, "status": "POINTER_VERIFIED", "generation": generation,
        "manifest_sha256": digest, "pointer_sha256": sha256(snapshot["pointer"].encode("utf-8")).hexdigest(),
        "promoted_at_utc": observed_at.isoformat().replace("+00:00", "Z"),
    }


def snapshot_bytes(snapshot):
    return json.dumps(snapshot, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def run_local_gate(read_snapshot, ledger, *, publication=None, evaluate_plan=False, observed_at=None):
    initial = read_snapshot()
    before = snapshot_bytes(initial)
    expected_records = {item["generation"]: item for item in ledger.records()}
    result = {"mode": "LOCAL_ONLY", "receipt": None, "plan": None}
    if publication is not None:
        promotion = observed_promotion(initial, publication, observed_at or datetime.now(timezone.utc))
        if snapshot_bytes(read_snapshot()) != before:
            return result | {"status": "HOLD_STATE_CHANGED"}
        confirmed = ledger.record(promotion)
        expected_records[promotion["generation"]] = confirmed["receipt"]
        result["receipt"] = confirmed

    latest = read_snapshot()
    records = ledger.records()
    def stable(snapshot, receipts):
        return snapshot_bytes(snapshot) == before and {item["generation"]: item for item in receipts} == expected_records

    if not stable(latest, records):
        return result | {"status": "HOLD_STATE_CHANGED"}
    if evaluate_plan is not True:
        return result | {"status": "RETENTION_DISABLED"}
    if ledger.pending() is not None:
        return result | {"status": "HOLD_UNCONFIRMED_PROMOTION"}
    plan = plan_retention(**(latest | {"receipts": records}))
    if not stable(read_snapshot(), ledger.records()):
        return result | {"status": "HOLD_STATE_CHANGED"}
    status = plan["status"] if plan["status"].startswith("HOLD_") else "PLAN_ONLY"
    return result | {"status": status, "plan": plan}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("--ledger", type=Path, help="Local directory for durable promotion receipts")
    parser.add_argument("--publication", type=Path, help="Publisher result to verify against the snapshot")
    parser.add_argument("--evaluate-plan", action="store_true", help="Emit a reviewable plan, without deletion")
    args = parser.parse_args()
    if (args.publication or args.evaluate_plan) and not args.ledger:
        parser.error("--publication and --evaluate-plan require --ledger")
    try:
        def read_snapshot():
            return json.loads(args.snapshot.read_text(encoding="utf-8"))

        if args.ledger:
            publication = json.loads(args.publication.read_text(encoding="utf-8")) if args.publication else None
            result = run_local_gate(read_snapshot, PromotionLedger(args.ledger),
                                    publication=publication, evaluate_plan=args.evaluate_plan)
        else:
            result = plan_retention(**read_snapshot())
        print(json.dumps(result, indent=2))
        if result["status"].startswith("HOLD_"):
            parser.exit(1)
    except (ValueError, KeyError, TypeError, OSError):
        parser.exit(1, "Retention blocked: invalid inventory or retention authority\n")


if __name__ == "__main__":
    main()
