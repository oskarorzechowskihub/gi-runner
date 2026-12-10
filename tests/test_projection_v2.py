from datetime import date, datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import runpy
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, patch

TOOLS = Path(__file__).resolve().parents[1] / "tools"
sys.path.insert(0, str(TOOLS))
job = runpy.run_path(str(TOOLS / "Project-GiDrive.py"))
from gi_drive_promotion_ledger import intended_pointer
from ScopedProjectionKv import POINTER

DATE = date(2026, 12, 11)
NOW = datetime(2026, 12, 11, 20, tzinfo=timezone.utc)
GENERATED = "2026-12-11T19:55:00Z"


class WorkerClientTests(unittest.TestCase):
    def test_worker_requests_identify_the_automation(self):
        response = MagicMock()
        response.__enter__.return_value = response
        response.status = 200
        response.read.return_value = b"{}"
        with patch.dict(os.environ, {"GI_PROJECTION_WRITER_TOKEN": "fixture-" * 5}):
            inspector = job["Inspection"]()
        with patch.object(inspector.store.connection, "open", return_value=response) as adapter:
            self.assertEqual(inspector.store.key(POINTER), b"{}")
        request = adapter.call_args.args[0]
        self.assertEqual(request.get_header("User-agent"), "Swiat-Dzisiaj-GI-Projection/1.0")
        self.assertTrue(request.get_header("Authorization").startswith("Bearer "))

        open_public = MagicMock(return_value=response)
        with patch.dict(inspector.legacy_v2.__globals__, {"urlopen": open_public}):
            response.geturl.return_value = job["PUBLIC_ORIGIN"] + "/gi/v2/current.json"
            response.headers = {"X-SD-GI-V2-Reader": "1"}
            self.assertEqual(inspector.legacy_v2(), {})
            response.geturl.return_value = job["PUBLIC_ORIGIN"] + "/gi/current/index.json"
            response.headers = {"X-SD-GI": "kv", "X-SD-GI-Generation": "91"}
            self.assertEqual(inspector.public_file("91", "index.json"), b"{}")
        for call in open_public.call_args_list:
            request = call.args[0]
            self.assertEqual(request.get_header("User-agent"), "Swiat-Dzisiaj-GI-Projection/1.0")
            self.assertIsNone(request.get_header("Authorization"))


class Ledger:
    def __init__(self):
        self.intent = None
        self.receipts = []

    def pending(self):
        return self.intent

    def prepare(self, intent):
        self.intent = intent
        return "INTENT_RECORDED"

    def record(self, receipt):
        self.receipts.append(receipt)
        return receipt


class Snapshot:
    def __init__(self):
        self.active = None
        self.kv = {}
        self.public = {}
        self.previous_relations = []

    def pointer(self):
        return self.active

    def legacy_v2(self):
        return {"contract": "gi-portal-current/2", "relations": {"items": self.previous_relations},
                "markets": {"display_rights": "NO_LICENSE"}}

    def stage_v2(self, generation, raw):
        if self.ledger.intent["v2_sha256"] != sha256(raw).hexdigest():
            raise AssertionError("v2 staged before durable intent")
        self.kv[generation, "v2/current.json"] = raw

    def snapshot_file(self, generation, name):
        return self.kv[generation, name]

    def public_file(self, generation, name):
        return self.public[name]


class SharedProjectionTests(unittest.TestCase):
    def setUp(self):
        self.ledger = Ledger()
        self.snapshot = Snapshot()
        self.snapshot.ledger = self.ledger
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.index = {"contract": "gi-portal-current/1", "generation": 91, "edition_date": DATE.isoformat(),
                      "generated_at": GENERATED, "countries_available": ["PL"], "sources": {}}
        self.projection = Path(self.directory.name)
        (self.projection / "index.json").write_text(json.dumps(self.index), encoding="utf-8")
        files = {"index.json": json.dumps(self.index).encode(), "countries/PL.json": b'{"contract":"gi-portal-current/1","generation":91}'}
        self.snapshot.public.update(files)
        self.manifest = json.dumps({"schema": "sd-gi-public-snapshot/1", "generation": 91,
                                    "generated_at": GENERATED, "files": {
                                        key: {"bytes": len(value), "sha256": sha256(value).hexdigest()}
                                        for key, value in files.items()}}).encode()
        self.receipt = {"status": "VALIDATED_ONLY", "generation": 91, "generated_at": GENERATED,
                        "files": 2, "manifest_sha256": sha256(self.manifest).hexdigest()}

    def test_v2_is_staged_before_the_shared_pointer_and_verified_afterwards(self):
        self.assertTrue(job["should_build"](self.ledger, self.snapshot, DATE, NOW))
        job["prepare"](self.ledger, self.snapshot, DATE, self.projection, self.receipt, NOW)
        prepared = self.ledger.intent
        self.assertIsNone(self.snapshot.pointer())
        v2 = self.snapshot.kv["91", "v2/current.json"]
        self.assertEqual(prepared["v2_sha256"], sha256(v2).hexdigest())
        self.assertEqual(json.loads(v2)["generated_at"], self.index["generated_at"])
        self.assertEqual(json.loads(v2)["relations"]["items"], [])
        self.snapshot.kv["91", "manifest.json"] = self.manifest
        self.snapshot.active = intended_pointer(prepared)
        self.snapshot.public["v2/current.json"] = b'{"generation":90}'
        with self.assertRaisesRegex(ValueError, "match the durable intent"):
            job["recover"](self.ledger, self.snapshot, prepared, self.snapshot.active, NOW)
        self.assertEqual(self.ledger.receipts, [])
        self.snapshot.public["v2/current.json"] = v2
        recorded = job["recover"](self.ledger, self.snapshot, prepared, self.snapshot.active, NOW)
        self.assertEqual(recorded["v2_sha256"], prepared["v2_sha256"])

    def test_carry_forward_rejects_erasing_existing_public_relations(self):
        self.snapshot.previous_relations = [{"edition_revision": "2026-11-27/r1"}]
        with self.assertRaisesRegex(ValueError, "explicit carry-forward"):
            job["should_build"](self.ledger, self.snapshot, DATE, NOW)
        with self.assertRaisesRegex(ValueError, "requiring carry-forward"):
            job["prepare"](self.ledger, self.snapshot, DATE, self.projection, self.receipt, NOW)
        self.assertIsNone(self.ledger.intent)
