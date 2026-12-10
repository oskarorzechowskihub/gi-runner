"""Verify the initial projection state without writing to Drive or Cloudflare."""

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import runpy
from urllib.error import HTTPError, URLError

from ScopedProjectionKv import POINTER, ScopedKv


def verify_ledger():
    tools = Path(__file__).parent
    bootstrap = runpy.run_path(str(tools / "Prepare-GiDriveLedger.py"))
    delivery = runpy.run_path(str(tools / "Deliver-GiDrive.py"))
    file_id = os.environ["GI_PROJECTION_LEDGER_ID"]
    if not file_id:
        raise ValueError("A pinned ledger is required")
    drive = delivery["Drive"](json.loads(os.environ["GI_DRIVE_OAUTH"]))
    value = bootstrap["proof"](drive, file_id, delivery)
    if (value["status"] != "EXISTING_LEDGER_VERIFIED" or value["has_pending"] or value["receipts"]
            or value["sha256"] != sha256(bootstrap["INITIAL"]).hexdigest()):
        raise ValueError("The projection ledger is outside its initial state")
    return {"status": "INITIAL_LEDGER_VERIFIED", "sha256": value["sha256"], "receipts": 0}


def verify_adapter():
    kv = ScopedKv()
    if kv.key(POINTER, missing_ok=True) is not None:
        raise ValueError("A projection pointer is already present")
    # This pre-existing legacy value belongs to the portal, outside the adapter's allowed keys.
    if kv.key("gi-public/v2/current.json", missing_ok=True) is not None:
        raise ValueError("The adapter exposed a key outside its scope")
    return {"status": "ADAPTER_READ_VERIFIED", "pointer": "absent", "legacy_key": "denied"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("component", choices=("ledger", "adapter"))
    args = parser.parse_args()
    try:
        value = verify_ledger() if args.component == "ledger" else verify_adapter()
    except HTTPError as error:
        parser.exit(1, f"Projection readiness read failed: HTTP {error.code}\n")
    except (ValueError, KeyError, URLError, OSError):
        parser.exit(1, f"Projection readiness read failed for {args.component}\n")
    print(json.dumps(value))


if __name__ == "__main__":
    main()
