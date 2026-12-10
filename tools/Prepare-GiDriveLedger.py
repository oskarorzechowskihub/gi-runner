"""Provision or verify the fixed GI projection ledger through its existing Drive app.

The normal daily workflow only reads or updates the approved file ID. This is
a separate owner operation, with no Cloudflare calls and no changes to ACLs.
"""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import runpy
import secrets
from urllib.error import HTTPError
from urllib.parse import urlencode

from gi_drive_promotion_ledger import APP_PROPERTY, DrivePromotionLedger, FILE_ID, LEDGER_SCHEMA, MIME
from gi_promotion_ledger import encoded

NAME = "GI_PROJECTION_LEDGER.json"
INITIAL = encoded({"schema": LEDGER_SCHEMA, "pending": None, "receipts": []})


def open_ledger(drive, base_url, http, file_id):
    def request(method, path, body=None, mime=None):
        headers = dict(drive.headers)
        if mime:
            headers["Content-Type"] = mime
        raw = http(base_url + path, method, body, headers)
        return raw if "alt=media" in path else json.loads(raw)

    return DrivePromotionLedger(request=request, assert_exclusive=lambda: None,
                                file_id=file_id, parent_id=drive.root_folder)


def create_ledger(drive, wire_json, upload_url, file_id):
    boundary = "gi-ledger-" + secrets.token_hex(18)
    delimiter = ("--" + boundary + "\r\n").encode()
    metadata = json.dumps({
        "id": file_id, "name": NAME, "mimeType": MIME,
        "parents": [drive.root_folder], "appProperties": {APP_PROPERTY: "1"},
    }, separators=(",", ":")).encode()
    media = (delimiter + b"Content-Type: application/json; charset=utf-8\r\n\r\n" + metadata + b"\r\n"
             + delimiter + b"Content-Type: application/json\r\n\r\n" + INITIAL + b"\r\n"
             + ("--" + boundary + "--\r\n").encode())
    target = upload_url + "?" + urlencode({
        "uploadType": "multipart", "supportsAllDrives": "true", "fields": "id,parents",
    })
    try:
        result = wire_json(target, "POST", media, {
            **drive.headers, "Content-Type": "multipart/related; boundary=" + boundary,
        })
    except HTTPError as error:
        # A previous request may have committed the exact reserved ID. Verify
        # that ID and its bytes at the normal read-back below.
        if error.code != 409:
            raise
        return
    if result.get("id") != file_id or result.get("parents") != [drive.root_folder]:
        raise ValueError("Drive created an unexpected ledger identity")


def proof(drive, file_id, delivery, create=False):
    root = drive.metadata(drive.root_folder)
    if root.get("mimeType") != delivery["FOLDER_MIME"] or root.get("id") != drive.root_folder:
        raise ValueError("The configured Drive folder does not match")
    found = drive.by_name(drive.root_folder, NAME)
    if file_id is None and found is not None:
        file_id = found.get("id")
    if file_id is None and create and root.get("capabilities", {}).get("canAddChildren"):
        reserved = delivery["wire_json"](delivery["API"] + "/generateIds?count=1&space=drive&type=files",
                                         headers=drive.headers).get("ids", [])
        if len(reserved) != 1:
            raise ValueError("Drive did not reserve exactly one file ID")
        file_id = reserved[0]
    if not isinstance(file_id,str) or not FILE_ID.fullmatch(file_id) or file_id == drive.root_folder:
        raise ValueError("A fixed dedicated ledger file ID is required")
    if found is not None and found.get("id") != file_id:
        raise ValueError("A different ledger ID already uses the reserved name")
    ledger = open_ledger(drive, "https://www.googleapis.com", delivery["http"], file_id)
    try:
        version, digest, pending, indexed = ledger.snapshot()
        status = "EXISTING_LEDGER_VERIFIED"
    except HTTPError as missing:
        if not create or missing.code != 404 or found is not None:
            raise
        if not root.get("capabilities", {}).get("canAddChildren"):
            raise ValueError("The existing OAuth client cannot add a file to this folder")
        create_ledger(drive, delivery["wire_json"], delivery["UPLOAD"], file_id)
        version, digest, pending, indexed = ledger.snapshot()
        if digest != sha256(INITIAL).hexdigest() or pending is not None or indexed:
            raise ValueError("New ledger does not contain the exact empty document")
        status = "EMPTY_LEDGER_VERIFIED"
    return {"status": status, "file_id": file_id, "version": version,
            "sha256": digest, "receipts": len(indexed), "has_pending": pending is not None,
            "scope": delivery["SCOPE"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--file-id", help="Pinned or pre-generated file ID. Lookup by dedicated name when omitted.")
    parser.add_argument("--create", action="store_true", help="Create the exact empty ledger under its configured folder")
    parser.add_argument("--out", type=Path, required=True, help="New local private receipt file")
    args = parser.parse_args()
    if os.environ.get("GITHUB_ACTIONS") == "true" and (
        os.environ.get("GITHUB_REF") != "refs/heads/main"
        or os.environ.get("GITHUB_EVENT_NAME") != "workflow_dispatch"
        or os.environ.get("GITHUB_JOB") != "bootstrap-gi-projection-ledger"
        or os.environ.get("GI_PROJECTION_RUNTIME_FLAG") == "true"
    ):
        parser.error("Cloud bootstrap requires the dedicated manual job on main while projection is disabled")
    if args.out.exists():
        parser.error("Use a fresh private output file")
    try:
        delivery = runpy.run_path(str(Path(__file__).with_name("Deliver-GiDrive.py")))
        drive = delivery["Drive"](json.loads(os.environ["GI_DRIVE_OAUTH"]))
        value = proof(drive, args.file_id, delivery, args.create)
    except HTTPError as error:
        parser.exit(1, f"Drive ledger operation failed: HTTP {error.code}\n")
    except (ValueError, KeyError) as error:
        parser.exit(1, f"Drive ledger operation failed: {error}\n")
    with args.out.open("xb") as target:
        target.write(encoded(value))
    print(json.dumps({key: value[key] for key in ("status", "version", "sha256", "scope")}))


if __name__ == "__main__":
    main()

