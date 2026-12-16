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
from urllib.error import HTTPError, URLError

TOOLS = Path(__file__).resolve().parents[1] / "tools"
sys.path.insert(0, str(TOOLS))
job = runpy.run_path(str(TOOLS / "Project-GiDrive.py"))
from gi_drive_promotion_ledger import DriveLedgerConflict, DrivePromotionLedger, LEDGER_SCHEMA, intended_pointer
from gi_projection_input import input_name, pack_input, restore_input
from gi_promotion_ledger import encoded
from ScopedProjectionKv import POINTER, ScopedKv
import ScopedProjectionKv

DATE = date(2026, 12, 11)
NOW = datetime(2026, 12, 11, 20, tzinfo=timezone.utc)
GENERATED = "2026-12-11T19:55:00Z"


class WorkerClientTests(unittest.TestCase):
    def test_scoped_writer_checks_fresh_sha_before_constructing_write_client(self):
        publisher = (
            'import json\n'
            'def read_projection(directory):\n'
            '    return dict(json.loads((directory / "index.json").read_bytes()), files={}), {}\n'
            'def publish(store, manifest, files):\n'
            '    return "POINTER_VERIFIED"\n'
            'def encoded(manifest):\n'
            '    return json.dumps(manifest).encode()\n'
        ).encode()
        with TemporaryDirectory() as work:
            root = Path(work)
            script = root / "publisher.py"
            script.write_bytes(publisher)
            (root / "index.json").write_text(json.dumps({
                "generation": 91, "generated_at": datetime.now(timezone.utc).isoformat(),
            }), encoding="utf-8")
            digest = sha256(pack_input(root)).hexdigest()
            arguments = ["ScopedProjectionKv.py", "--publisher", str(script), "--projection", str(root),
                         "--fresh-generation", "91", "--fresh-input-sha256"]
            env = {"GITHUB_ACTIONS": "true", "GITHUB_REF": "refs/heads/main", "GITHUB_JOB": "portal-projection"}
            with patch.dict(os.environ, env), patch("gi_publisher_gate.EXPECTED_SHA256", sha256(publisher).hexdigest()), \
                    patch.object(ScopedProjectionKv, "ScopedKv") as client, patch("builtins.print"):
                with patch.object(sys, "argv", [*arguments, "0" * 64]), self.assertRaisesRegex(SystemExit, "SHA-256"):
                    ScopedProjectionKv.main()
                client.assert_not_called()
                with patch.object(sys, "argv", [*arguments, digest]):
                    ScopedProjectionKv.main()
                client.assert_called_once_with(staged_only=False)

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

    def test_staged_only_mode_never_writes_missing_snapshot_files(self):
        with patch.dict(os.environ, {"GI_PROJECTION_WRITER_TOKEN": "fixture-" * 5}):
            store = ScopedKv(staged_only=True)
            inspector = job["Inspection"]()
        with patch.object(store, "put") as write:
            with self.assertRaisesRegex(RuntimeError, "requires all immutable v1"):
                store.put_files({"gi-public/v1/snapshots/1157/index.json": b"{}"})
            write.assert_not_called()
        with patch.object(inspector, "key", return_value=None), patch.object(inspector.store, "put") as write:
            with self.assertRaisesRegex(ValueError, "requires the immutable v2"):
                inspector.stage_v2("1157", b"{}", require_staged=True)
            write.assert_not_called()

    @patch("ScopedProjectionKv.sleep")
    def test_pointer_write_waits_for_consistency_without_rewriting(self, _sleep):
        intended = {"schema": "sd-gi-public-pointer/1", "current": "1157", "previous": None}
        with patch.dict(os.environ, {"GI_PROJECTION_WRITER_TOKEN": "fixture-" * 5}):
            store = ScopedKv(staged_only=True)
        with patch.object(store, "pointer", side_effect=[None, None, intended]), patch.object(store, "put") as write:
            store.put_pointer(intended)
            write.assert_called_once_with(POINTER, json.dumps(intended, separators=(",", ":")).encode())
        with patch.object(store, "pointer", return_value={"current": "1158"}), patch.object(store, "put") as write:
            with self.assertRaisesRegex(RuntimeError, "changed before"):
                store.put_pointer(intended)
            write.assert_not_called()


class DriveTransport:
    def __init__(self):
        self.version = 1
        self.raw = encoded({"schema": LEDGER_SCHEMA, "pending": None, "receipts": []})
        self.stale_reads = 0
        self.patch_attempts = 0
        self.apply_patch = True
        self.lose_patch_response = True
        self.unavailable_reads = 0

    def request(self, method, path, body=None, mime=None):
        if method == "PATCH":
            self.patch_attempts += 1
            if self.apply_patch:
                self.old_raw, self.raw = self.raw, body
                self.version += 1
            if self.lose_patch_response:
                raise URLError("response lost")
        if "alt=media" in path:
            if self.unavailable_reads:
                self.unavailable_reads -= 1
                raise HTTPError(path, 503, "Unstable backend", {}, None)
            if self.patch_attempts and self.stale_reads:
                self.stale_reads -= 1
                return self.old_raw
            return self.raw
        return {
            "id": "l" * 20, "parents": ["p" * 20], "mimeType": "application/json",
            "trashed": False, "version": str(self.version),
            "sha256Checksum": sha256(self.raw).hexdigest(),
            "appProperties": {"sdGiProjectionLedger": "1"}, "capabilities": {"canEdit": True},
        }

    def client(self):
        return DrivePromotionLedger(request=self.request, assert_exclusive=lambda: None,
                                    file_id="l" * 20, parent_id="p" * 20)


class ProductionRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.transport = DriveTransport()
        self.intent = {"generation": "1157", "edition_date": DATE.isoformat(), "generated_at": GENERATED,
                       "manifest_sha256": "a" * 64, "v2_sha256": "c" * 64, "files": 218,
                       "before_pointer": None}

    @patch("gi_drive_promotion_ledger.sleep")
    def test_1157_write_survives_lost_response_and_stale_media_1158_still_blocked(self, _sleep):
        self.transport.unavailable_reads = 1
        self.transport.stale_reads = 1
        self.assertEqual(self.transport.client().prepare(self.intent), "INTENT_RECORDED")
        self.assertEqual(self.transport.patch_attempts, 1)

        restarted = self.transport.client()
        with self.assertRaisesRegex(DriveLedgerConflict, "blocks a new intent"):
            restarted.prepare(dict(self.intent, generation="1158", manifest_sha256="b" * 64))
        self.assertEqual(restarted.prepare(self.intent), "INTENT_ALREADY_RECORDED")
        self.assertEqual(self.transport.patch_attempts, 1)

        self.transport.stale_reads = 1
        result = restarted.record({"schema": "sd-gi-promotion-receipt/1", "status": "POINTER_VERIFIED",
                                   "generation": "1157", "manifest_sha256": self.intent["manifest_sha256"],
                                   "pointer_sha256": sha256(intended_pointer(self.intent).encode()).hexdigest(),
                                   "v2_sha256": self.intent["v2_sha256"], "promoted_at_utc": GENERATED})
        self.assertEqual(result["status"], "RECORDED")
        self.assertIsNone(restarted.pending())
        self.assertEqual(self.transport.patch_attempts, 2)

    @patch("gi_drive_promotion_ledger.sleep")
    def test_unknown_write_is_not_replayed_and_same_intent_remains_possible(self, _sleep):
        self.transport.apply_patch = False
        with self.assertRaisesRegex(DriveLedgerConflict, "outcome is unresolved"):
            self.transport.client().prepare(self.intent)
        self.assertEqual(self.transport.patch_attempts, 1)
        self.assertIsNone(self.transport.client().pending())
        self.transport.apply_patch = True
        self.assertEqual(self.transport.client().prepare(self.intent), "INTENT_RECORDED")

    def test_restore_copies_exact_bytes_and_uses_the_pending_generation_identity(self):
        with TemporaryDirectory() as directory:
            source, target = Path(directory) / "source", Path(directory) / "restored"
            (source / "countries").mkdir(parents=True)
            (source / "index.json").write_bytes(b'{"generation":1157}\n')
            (source / "countries/PL.json").write_bytes(b'{"country":"PL","generation":1157}\n')
            raw = pack_input(source)
            restore_input(raw, target)
            self.assertEqual(pack_input(target), raw)
            self.assertNotEqual(input_name(self.intent), input_name(dict(self.intent, generation="1158")))
            with self.assertRaisesRegex(ValueError, "empty target"):
                restore_input(raw, target)


class Ledger:
    def __init__(self):
        self.intent = None
        self.receipts = []

    def pending(self):
        return self.intent

    def records(self):
        return self.receipts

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

    def stage_v2(self, generation, raw, *, require_staged=False):
        if self.ledger.intent["v2_sha256"] != sha256(raw).hexdigest():
            raise AssertionError("v2 staged before durable intent")
        if require_staged and self.kv.get((generation, "v2/current.json")) != raw:
            raise ValueError("Staged-only promotion requires matching v2 bytes")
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

    def test_v2_larger_than_the_public_reader_accepts_is_refused_before_any_intent_or_write(self):
        item = {"case_id": "c", "title": "T" * 1000, "links": ["https://example.org/a"], "sources": ["TEST"]}
        index = dict(self.index, overview=[item] * 2100)
        (self.projection / "index.json").write_text(json.dumps(index), encoding="utf-8")
        with self.assertRaises(ValueError):
            job["prepare"](self.ledger, self.snapshot, DATE, self.projection, self.receipt, NOW)
        self.assertIsNone(self.ledger.intent)
        self.assertEqual(self.snapshot.kv, {})

    def test_multibyte_v2_rejected_before_intent(self):
        item={'case_id':'utf8','title':'ą'*1000,'links':['https://example.org/a'],'sources':['TEST']}
        index=dict(self.index,overview=[item]*1100)
        body=json.dumps(index,ensure_ascii=False)
        assert len(body)<2_000_000<len(body.encode('utf-8'))
        (self.projection/'index.json').write_text(body,encoding='utf-8')
        with self.assertRaises(ValueError):job['prepare'](self.ledger,self.snapshot,DATE,self.projection,self.receipt,NOW)
        self.assertIsNone(self.ledger.intent);self.assertEqual(self.snapshot.kv,{})

    def test_carry_forward_rejects_erasing_existing_public_relations(self):
        self.snapshot.previous_relations = [{"edition_revision": "2026-11-27/r1"}]
        with self.assertRaisesRegex(ValueError, "explicit carry-forward"):
            job["should_build"](self.ledger, self.snapshot, DATE, NOW)
        with self.assertRaisesRegex(ValueError, "requiring carry-forward"):
            job["prepare"](self.ledger, self.snapshot, DATE, self.projection, self.receipt, NOW)
        self.assertIsNone(self.ledger.intent)

    def test_exact_input_is_retained_before_staging_and_another_generation_cannot_replace_it(self):
        preserve = MagicMock(side_effect=lambda intent: self.assertIsNone(self.ledger.pending()))
        job["prepare"](self.ledger, self.snapshot, DATE, self.projection, self.receipt, NOW, preserve=preserve)
        pending = self.ledger.pending()
        self.assertEqual(preserve.call_args.args[0], pending)
        prior_v2 = self.snapshot.kv["91", "v2/current.json"]
        preserve.reset_mock()
        self.index["generation"] = 92
        (self.projection / "index.json").write_text(json.dumps(self.index), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "does not match the durable projection intent"):
            job["prepare"](self.ledger, self.snapshot, DATE, self.projection,
                           dict(self.receipt, generation=92, manifest_sha256="b" * 64), NOW, preserve=preserve)
        preserve.assert_not_called()
        self.assertEqual(self.ledger.pending(), pending)
        self.assertEqual(self.snapshot.kv, {("91", "v2/current.json"): prior_v2})
        self.assertIsNone(self.snapshot.pointer())

    def test_staged_only_cannot_create_a_new_intent_or_select_a_different_generation(self):
        with self.assertRaisesRegex(ValueError, "requires the authorized durable intent"):
            job["prepare"](self.ledger, self.snapshot, DATE, self.projection, self.receipt, NOW,
                           staged_generation="91")
        self.assertIsNone(self.ledger.pending())
        job["prepare"](self.ledger, self.snapshot, DATE, self.projection, self.receipt, NOW)
        pending = self.ledger.pending()
        with self.assertRaisesRegex(ValueError, "requires the authorized durable intent"):
            job["prepare"](self.ledger, self.snapshot, DATE, self.projection, self.receipt, NOW,
                           staged_generation="92")
        self.assertEqual(self.ledger.pending(), pending)

    def test_exact_fresh_pin_blocks_all_writes_until_candidate_and_prior_state_match(self):
        previous_pointer = encoded({"schema": "sd-gi-public-pointer/1", "current": "90", "previous": None}).decode()
        self.snapshot.active = previous_pointer
        self.snapshot.kv["90", "index.json"] = json.dumps({
            "contract": "gi-portal-current/1", "generation": 90, "edition_date": "2026-12-10",
        }).encode()
        self.snapshot.kv["90", "v2/current.json"] = json.dumps(self.snapshot.legacy_v2()).encode()
        self.ledger.receipts.append({"generation": "90", "pointer_sha256": sha256(previous_pointer.encode()).hexdigest()})
        countries = self.projection / "countries"
        countries.mkdir()
        country = countries / "PL.json"
        country.write_bytes(self.snapshot.public["countries/PL.json"])
        baseline = self.snapshot.kv.copy()
        raw = pack_input(self.projection)
        digest = sha256(raw).hexdigest()
        preserve = MagicMock(side_effect=lambda intent: self.assertIsNone(self.ledger.pending()))
        for generation, pin, expected in (("92", digest, "authorized generation"),
                                          ("91", "0" * 64, "authorized SHA-256")):
            with self.subTest(generation=generation, pin=pin), self.assertRaisesRegex(ValueError, expected):
                job["prepare"](self.ledger, self.snapshot, DATE, self.projection, self.receipt, NOW,
                               preserve=preserve, fresh_pin=(generation, pin))
        country.write_bytes(b'changed after approval')
        with self.assertRaisesRegex(ValueError, "authorized SHA-256"):
            job["prepare"](self.ledger, self.snapshot, DATE, self.projection, self.receipt, NOW,
                           preserve=preserve, fresh_pin=("91", digest))
        country.write_bytes(self.snapshot.public["countries/PL.json"])
        pending = {"generation": "91"}
        self.ledger.intent = pending
        with self.assertRaisesRegex(ValueError, "without a pending intent"):
            job["prepare"](self.ledger, self.snapshot, DATE, self.projection, self.receipt, NOW,
                           preserve=preserve, fresh_pin=("91", digest))
        self.assertEqual(self.ledger.intent, pending)
        self.assertEqual(self.snapshot.kv, baseline)
        self.assertEqual(self.snapshot.pointer(), previous_pointer)
        preserve.assert_not_called()
        self.ledger.intent = None
        job["prepare"](self.ledger, self.snapshot, DATE, self.projection, self.receipt, NOW,
                       preserve=preserve, fresh_pin=("91", digest))
        preserve.assert_called_once_with(self.ledger.pending())
        self.assertEqual(self.ledger.pending()["before_pointer"], previous_pointer)
        self.assertEqual(self.snapshot.pointer(), previous_pointer)
        self.assertEqual(self.snapshot.kv["90", "v2/current.json"], baseline["90", "v2/current.json"])
        self.assertIn(("91", "v2/current.json"), self.snapshot.kv)
