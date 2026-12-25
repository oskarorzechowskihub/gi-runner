"""GI-I07/I11. Prawa pakietu mogą być węższe niż prawa adaptera."""
import io
import json
import sys
from contextlib import redirect_stdout
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_claude_r42_prawa_sprawy_20261221 import CaseBase
from test_claude_r42_szczegoly_prawa_20261221 import catalog_view
from test_claude_v51_newsroom_20261220 import EDITION, NOW
from test_claude_v51_rights_ledger_20261220 import ROOT, build_cloud, catalog, clock, profile, rights


class Fixture(CaseBase):
    PROJECTION_B = "ALLOW"

    def deliver(self, stage=None):
        folder = self.path.parent
        argv = ["Build-CloudGiPackage.py", "--date", EDITION.isoformat(), "--planned-window",
                "--out", str(folder / "out"), "--repo", str(ROOT), "--tools", str(ROOT / "tools")]
        if stage:
            raw, digest = catalog_view(**{"src-a": "PRODUCTION", "src-b": stage})
            flag = "--rights-catalog"
        else:
            raw = rights.bootstrap_ledger(*catalog(profile("src-a")), "2026-12-15T12:00:00Z", "test")
            digest, flag = sha256(raw).hexdigest(), "--rights-ledger"
        pin = folder / "pin"
        pin.write_bytes(raw)
        argv += [flag, str(pin), flag + "-sha256", digest]
        self.store.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        snapshot = ({"generation": 7, "at": NOW.isoformat()}, self.path.read_bytes())
        with patch.object(sys, "argv", argv), patch.object(sys, "path", list(sys.path)), \
                patch.object(build_cloud, "datetime", clock(NOW)), patch("runner.kv.KV.from_env", return_value=None), \
                patch.object(build_cloud, "load_consistent", return_value=snapshot), \
                patch("gi_sources.registry.build_adapters", return_value=self.adapters), redirect_stdout(io.StringIO()):
            build_cloud.main()
        self.md = (folder / "out/GI_PAKIET.md").read_text(encoding="utf-8")
        return json.loads((folder / "out/GI_PAKIET.json").read_bytes())


class Anchor(Fixture):
    def test_withheld_anchor(self):
        pkg = self.deliver()
        self.assertEqual(len(pkg["events"]), 1)
        self.assertEqual(len(pkg["cases"]), 0)
        self.assertNotIn(self.anchor, json.dumps(pkg))
        self.assertNotIn("Tytuł procesu", self.md)

    def test_permitted_context_has_attribution(self):
        pkg = self.deliver("PRODUCTION")
        self.assertIn("p:src-b:akt", self.case(pkg)["linked_records"])
        self.assertEqual([s["source_id"] for s in pkg["sources"]], ["src-a", "src-b"])


class Links(Fixture):
    ANCHOR_SOURCE = "src-a"

    def test_ledger(self):
        self.check_links(self.deliver())

    def test_lab(self):
        self.check_links(self.deliver("LAB"))

    def check_links(self, pkg):
        case = self.case(pkg)
        self.assertEqual(case["linked_records"], ["p:src-a:druk"])
        self.assertEqual((case["linked_withheld"], case["related_withheld"]), (1, 1))
        self.assertNotIn("p:src-b:akt", json.dumps(pkg))
        self.assertNotIn("Akt źródła src-b", self.md)


class Seal(Fixture):
    def test_seal_refuses_lab_history(self):
        pkg = self.deliver("PRODUCTION")
        view = rights.from_catalog(*catalog_view(**{"src-a": "PRODUCTION", "src-b": "LAB"}))
        pkg[rights.CATALOG_PIN] = view["view_of"]
        with self.assertRaises(ValueError):
            rights.seal(view, json.dumps(pkg).encode())
