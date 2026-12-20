"""INT-002: absent catalog pin cannot enable automatic projection, even if the global switch is enabled.
No workflow dispatch, secrets or production service; inspect the exact workflow expression and exercise
the producer's date/pin logic with synthetic and non-secret pinned metadata.
"""
import sys
import unittest
from datetime import date
from pathlib import Path
import yaml

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"tools"))
from private_editorial_scope import producer_pins, CATALOG_COMMIT, CATALOG_SHA256

class AutomaticProjectionNeedsRightsPin(unittest.TestCase):
    def setUp(self):
        self.workflow=yaml.safe_load((ROOT/".github/workflows/gi-drive-daily.yml").read_text())

    def test_auto_path_requires_both_verified_pin_outputs(self):
        drive=self.workflow["jobs"]["drive"]
        gate=" ".join(self.workflow["jobs"]["portal-projection"]["if"].split())
        self.assertEqual(drive["outputs"]["rights_catalog_commit"],"${{ steps.rights.outputs.commit }}")
        self.assertEqual(drive["outputs"]["rights_catalog_sha256"],"${{ steps.rights.outputs.sha256 }}")
        self.assertIn("((inputs.staged_projection_generation == '' && vars.GI_PUBLIC_PROJECTION_ENABLED == 'true' && needs.drive.outputs.rights_catalog_commit != '' && needs.drive.outputs.rights_catalog_sha256 != '') ||",gate)
        self.assertEqual(gate.count("GI_PUBLIC_PROJECTION_ENABLED == 'true'"),1)
        self.assertIn("github.ref == 'refs/heads/main'",gate)
        self.assertIn("== vars.GI_STAGED_PROJECTION_PERMIT",gate)
        self.assertIn("== vars.GI_FRESH_PROJECTION_PERMIT",gate)
        self.assertEqual(next(x for x in drive["steps"] if x.get("id")=="rights")["if"],"steps.window.outputs.ready == 'true'")

    def test_22_23_december_pin_boundary(self):
        pin22=dict(x.split("=",1) for x in producer_pins(date(2026,12,22),CATALOG_COMMIT,CATALOG_SHA256))
        pin23=dict(x.split("=",1) for x in producer_pins(date(2026,12,23),CATALOG_COMMIT,CATALOG_SHA256))
        # Same two nonempty checks as the automatic condition in the exact workflow above.
        self.assertTrue(bool(pin22.get("commit") and pin22.get("sha256")))
        self.assertFalse(bool(pin23.get("commit") and pin23.get("sha256")))
        with self.assertRaises(ValueError):
            producer_pins(date(2026,12,22),CATALOG_COMMIT,"0"*64)

if __name__=="__main__":
    unittest.main()
