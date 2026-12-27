"""GI-195. Real closed package from a synthetic store. No cloud, network, or public export."""
from contextlib import redirect_stdout
from datetime import datetime
import importlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tools")]
from gi_sources.store import SourceStore  # noqa: E402
from runner.kv import KV  # noqa: E402
import gi_editorial_handoff as handoff  # noqa: E402

cloud = importlib.import_module("Build-CloudGiPackage")
CUT = "2026-12-27T19:45:00Z"
LATER = "2026-12-27T19:45:01Z"
SOURCE = "gov-rm-legislative-agenda"
FAILURE = "FAILED_SOURCE_UNAVAILABLE"


class GapAtCutoff(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / "data" / "gi_sources.sqlite3"
        self.db.parent.mkdir()

    def record(self, name, code, *, at=CUT, status=FAILURE, source=SOURCE):
        with SourceStore(self.db) as store:
            store.ensure_source(source, 3600)
            store.start_run(run_id=name, source_id=source, trigger="test", correlation_id=name,
                            now=at, app_version="1", parser_version="1")
            with store.unit():
                store.finish_run(name, now=at, status=status, duration_ms=1, counters={},
                                 error_code=code, error_detail="private-detail", notes={"private": "private-note"})
                store.update_state_after_run(source, status=status, now=at, success=status == "OK",
                                             changed=False, next_due_at=at, backoff_until=None)

    def packages(self):
        out = self.root / "out"
        argv = ["build", "--date", "2026-12-27", "--planned-window", "--out", str(out),
                "--repo", str(ROOT), "--tools", str(ROOT / "tools")]
        with mock.patch.object(handoff, "GI_CODE", self.root / "code"):
            local = handoff.source_gaps("2026-12-27T20:45:00+01:00")
        snapshot = ({"generation": 1, "breaks": [], "later": LATER}, self.db.read_bytes())
        for option in ([], ["--local-data", str(self.root)]):
            with mock.patch.object(sys, "argv", argv + option), mock.patch.object(sys, "path", sys.path.copy()), \
                    mock.patch.object(cloud, "datetime", wraps=datetime) as clock, mock.patch.object(KV, "from_env"), \
                    mock.patch.object(cloud, "load_consistent", return_value=snapshot), \
                    mock.patch.object(cloud, "load_local", return_value=snapshot), redirect_stdout(io.StringIO()):
                clock.now.return_value = datetime.fromisoformat(LATER)
                cloud.main()
            package = json.loads((out / "GI_PAKIET.json").read_bytes())
            self.assertEqual(package["source_gaps"], local)
            self.assertTrue(package["approval"]["required"])
            self.assertFalse(package["approval"]["published"])
            self.assertEqual(package["rights_catalog_status"]["public_use"], "HOLD")
            for path in out.iterdir():
                self.assertNotIn(b"private-", path.read_bytes())
        return {gap["source_id"]: gap for gap in local}

    def test_read_only_snapshot_without_error_column_keeps_the_gap(self):
        self.record("old", "NETWORK_UNAVAILABLE")
        with SourceStore(self.db) as store:
            store.db.execute("ALTER TABLE runs DROP COLUMN error_code")
        with SourceStore(self.db, readonly=True) as snapshot:
            state = snapshot.source_state_at(SOURCE, CUT)
            self.assertEqual(state["last_status"], FAILURE)
            self.assertNotIn("error_code", state)
            self.assertEqual(snapshot.source_states_at(CUT), [state])
        with mock.patch.object(handoff, "GI_CODE", self.root / "code"):
            gap = next(g for g in handoff.source_gaps(CUT) if g["source_id"] == SOURCE)
        self.assertEqual(gap["last_status"], FAILURE)
        self.assertNotIn("error_code", gap)

    def test_only_known_transport_codes_in_private_gaps(self):
        codes = {SOURCE: "DNS_FAILURE", "sejm-members": "DNS_TIMEOUT", "sejm-votings": "TIMEOUT",
                 "sejm-proceedings": "NETWORK_UNAVAILABLE"}
        for sid, code in codes.items():
            self.record(sid, code, source=sid)
        self.record("other", "DNS_FAILURE: private-message", source="ec-press-corner")
        self.record("limited", "TIMEOUT", status="FAILED_RATE_LIMITED", source="fed-press-releases")
        gaps = self.packages()
        self.assertEqual({sid: g["error_code"] for sid, g in gaps.items() if "error_code" in g}, codes)
        self.assertIn("GI nie ustaliło adresu źródła", (self.root / "out" / "GI_PAKIET.md").read_text(encoding="utf-8"))

    def test_recovery_or_a_different_failure_after_cutoff_does_not_change_the_reason(self):
        self.record("first", "NETWORK_UNAVAILABLE")
        self.record("retry", None, at=LATER, status="OK")
        self.record("second", "TIMEOUT", source="sejm-members")
        self.record("later", "DNS_FAILURE", at=LATER, source="sejm-members")
        gaps = self.packages()
        self.assertEqual(gaps[SOURCE].get("error_code"), "NETWORK_UNAVAILABLE")
        self.assertEqual(gaps["sejm-members"].get("error_code"), "TIMEOUT")

    def test_later_failure_does_not_add_a_code_to_an_older_or_missing_run(self):
        self.record("legacy", None)
        self.record("after", "DNS_FAILURE", at=LATER)
        self.record("future", "NETWORK_UNAVAILABLE", at=LATER, source="sejm-members")
        gaps = self.packages()
        self.assertNotIn("error_code", gaps[SOURCE])
        self.assertNotIn("error_code", gaps["sejm-members"])
