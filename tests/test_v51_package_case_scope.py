"""GI-I07/I11. Prawa pakietu mogą być węższe niż prawa adaptera."""
import io
import json
import sys
from contextlib import redirect_stdout
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_claude_r42_prawa_sprawy_20261221 import LINKED, CaseBase, Link
from test_claude_r42_szczegoly_prawa_20261221 import catalog_view
from test_claude_v51_newsroom_20261220 import EDITION, NOW
from test_claude_v51_rights_ledger_20261220 import ROOT, build_cloud, catalog, clock, profile, rights


class Fixture(CaseBase):
    PROJECTION_B = "ALLOW"

    def deliver(self, stage=None, *, first="PRODUCTION", generation=7, others=None):
        folder = self.path.parent
        argv = ["Build-CloudGiPackage.py", "--date", EDITION.isoformat(), "--planned-window",
                "--out", str(folder / "out"), "--repo", str(ROOT), "--tools", str(ROOT / "tools")]
        if stage:
            raw, digest = catalog_view(**{"src-a": first, "src-b": stage, **(others or {})})
            flag = "--rights-catalog"
        else:
            raw = rights.bootstrap_ledger(*catalog(profile("src-a")), "2026-12-15T12:00:00Z", "test")
            digest, flag = sha256(raw).hexdigest(), "--rights-ledger"
        pin = folder / "pin"
        pin.write_bytes(raw)
        argv += [flag, str(pin), flag + "-sha256", digest]
        self.store.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        snapshot = ({"generation": generation, "at": NOW.isoformat()}, self.path.read_bytes())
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


class AnchorOutsideTheStore(Fixture):
    """Druk albo ustawa wskazuje proces, którego baza przy zamknięciu nie miała. Brak rekordu to nie brak prawa: sprawa zostaje (24 XII
    2026 bez tego znikały cztery sprawy z druków sejmowych), a o numerze rozstrzyga prawo źródła, które go podało."""
    ANCHOR_SOURCE = "src-a"

    def outside(self, giver, later=None):
        key = "p:proces:9"
        self.put(self.press("p:src-a:2", title="Druk bez procesu w bazie"))
        self.store.put_link(Link("p:src-a:2", "PART_OF_PROCESS", key, {"rule": "fixture"}), source_id=giver, now=LINKED)
        self.store.put_link(Link(key, "PUBLISHED_AS", "p:nieznany:akt", {"rule": "fixture"}), source_id=giver, now=LINKED)
        if later:
            self.put(self.press(key, source_id=later, title="Tytuł zapisany po zamknięciu"), at=f"{EDITION}T21:30:00Z")
        pkg = self.deliver()
        self.assertNotIn("Tytuł zapisany po zamknięciu", json.dumps(pkg, ensure_ascii=False) + self.md)
        return [c for c in pkg["cases"] if "p:src-a:2" in c["items"]], pkg

    def test_case_stays_with_the_title_of_its_event(self):
        (case,), pkg = self.outside("src-a")
        self.assertEqual((case["title"], case["linked_records"], case["linked_withheld"]), ("Druk bez procesu w bazie", ["p:nieznany:akt"], 0))
        self.assertIn("Druk bez procesu w bazie", self.md)
        self.assertEqual([s["source_id"] for s in pkg["sources"]], ["src-a"])

    def test_record_stored_after_the_closing_changes_nothing(self):
        self.assertEqual(len(self.outside("src-a", later="src-b")[0]), 1)

    def test_any_source_with_rights_that_knew_the_number_by_the_closing_is_enough(self):
        self.store.put_link(Link("p:proces:9", "INITIATED_BY_PRINT", "p:src-a:2", {"rule": "fixture"}), source_id="fixture", now=LINKED)
        self.assertEqual(len(self.outside("src-a")[0]), 1)

    def test_link_stored_after_the_closing_does_not_open_the_number(self):
        self.store.put_link(Link("p:src-a:1", "MENTIONS", "p:proces:9", {"rule": "fixture"}), source_id="src-a", now=f"{EDITION}T21:30:00Z")
        self.assertEqual(self.outside("src-b")[0], [])

    def test_number_known_only_from_a_source_without_rights_is_withheld(self):
        cases, pkg = self.outside("src-b")
        self.assertEqual(cases, [])
        self.assertNotIn("p:proces:9", json.dumps(pkg))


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
