from hashlib import sha256
import json
from pathlib import Path
import runpy
import sys
import unittest
from urllib.error import HTTPError

TOOLS = Path(__file__).resolve().parents[1] / "tools"
sys.path.insert(0, str(TOOLS))
bootstrap = runpy.run_path(str(TOOLS / "Prepare-GiDriveLedger.py"))
ROOT = "root-test-existing-scope"
IDENT = "file-test-reserved-ledger"


class Drive:
    root_folder = ROOT
    headers = {"Authorization": "Synthetic test only"}

    def __init__(self):
        self.payload = None
        self.existing_id = None
        self.writes = 0

    def metadata(self, file_id):
        return {"id": ROOT, "mimeType": "folder", "capabilities": {"canAddChildren": True}}

    def by_name(self, parent, name):
        return {"id": self.existing_id} if self.existing_id else None

    def http(self, url, method, body, headers):
        assert method == "GET"
        if not self.payload:
            raise HTTPError(url, 404, "", None, None)
        if "alt=media" in url:
            return self.payload
        return json.dumps({
            "id": IDENT, "parents": [ROOT], "mimeType": "application/json", "trashed": False,
            "version": "1", "sha256Checksum": sha256(self.payload).hexdigest(),
            "appProperties": {"sdGiProjectionLedger": "1"}, "capabilities": {"canEdit": True},
        }).encode()

    def wire(self, url, method="GET", body=None, headers=None):
        if method == "GET":
            assert "generateIds" in url
            return {"ids": [IDENT]}
        assert method == "POST"
        self.writes += 1
        self.existing_id = IDENT
        boundary = headers["Content-Type"].split("boundary=", 1)[1]
        parts = body.split(("--" + boundary).encode())
        metadata = json.loads(parts[1].split(b"\r\n\r\n", 1)[1].strip())
        assert metadata["id"] == IDENT
        assert metadata["parents"] == [ROOT]
        assert metadata["appProperties"] == {"sdGiProjectionLedger": "1"}
        self.payload = parts[2].split(b"\r\n\r\n", 1)[1].removesuffix(b"\r\n")
        return {"id": IDENT, "parents": [ROOT]}

    def delivery(self):
        return {"FOLDER_MIME": "folder", "SCOPE": "drive.file",
                "API": "https://drive.invalid", "UPLOAD": "https://drive.invalid/upload",
                "wire_json": self.wire, "http": self.http}


class BootstrapTest(unittest.TestCase):
    def test_create_and_retry_existing_binding(self):
        drive = Drive()
        proof = bootstrap["proof"](drive, None, drive.delivery(), create=True)
        self.assertEqual(proof["status"], "EMPTY_LEDGER_VERIFIED")
        self.assertEqual(proof["file_id"], IDENT)
        self.assertEqual(proof["sha256"], sha256(bootstrap["INITIAL"]).hexdigest())
        again = bootstrap["proof"](drive, None, drive.delivery(), create=True)
        self.assertEqual(again["status"], "EXISTING_LEDGER_VERIFIED")
        self.assertEqual(drive.writes, 1)

    def test_different_name_collision_refuses_before_write(self):
        drive = Drive()
        drive.existing_id = "other-drive-file-same-name"
        with self.assertRaisesRegex(ValueError, "different ledger ID"):
            bootstrap["proof"](drive, IDENT, drive.delivery(), create=True)
        self.assertEqual(drive.writes, 0)

