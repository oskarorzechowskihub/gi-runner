"""GI-I11: metadane szczegółów niepobranych podlegają tym samym zasadom co rekordy pakietu.

Przyczyna: Build-CloudGiPackage wywoływał `incomplete.for_package(entries, adapters)`, więc identyfikatory szczegółów
(`given_up[].where`, `deferred[].id`) były pokazywane według samego atrybutu kodu `public_projection`. Rekordy pakietu
podlegają dodatkowo:
- rejestrowi praw: źródło bez ważnej zgody na zbieranie lub użycie prywatne wypada z dostawy (`withheld_sources`);
- przypiętemu katalogowi: pieczęć dopuszcza tylko źródła PRODUCTION.

Źródło wstrzymane w dostawie albo spoza PRODUCTION pokazywało więc w pakiecie identyfikatory swoich szczegółów.

Oczekiwane:
- `for_package(entries, adapters, policy=..., production=...)` pokazuje identyfikatory tylko dla źródła, którego rekordy
  pakiet może nieść. Dla pozostałych zostają same liczby (`withheld`) z powodem: CODE_RIGHTS, RIGHTS_LEDGER albo
  CATALOG_STAGE. Reguły nie da się pominąć, bo `policy` i `production` są wymagane;
- pieczęć katalogu odrzuca pakiet z identyfikatorami szczegółów źródła spoza PRODUCTION;
- Build-CloudGiPackage z rejestrem, który wstrzymuje źródło, albo z katalogiem, w którym źródło jest LAB: identyfikator
  nie trafia ani do GI_PAKIET.json, ani do GI_PAKIET.md, a liczby zostają.

Dane fikcyjne, kontrolowany zegar, bez sieci:
python3 -m unittest discover -s tests -p test_claude_r42_szczegoly_prawa_20261221.py -v
"""
from __future__ import annotations

import io
import json
import sys
import unittest
from contextlib import closing, redirect_stdout
from datetime import date, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_claude_v51_rights_ledger_20261220 import ROOT, boot, build_cloud, clock, profile  # noqa: E402

from CloudGiWindow import planned_window  # noqa: E402
import gi_editorial_handoff as handoff  # noqa: E402
import gi_source_rights as rights  # noqa: E402
from gi_sources.incomplete import for_package  # noqa: E402
from gi_sources.registry import build_adapters  # noqa: E402
from gi_sources.store import SourceStore, utc_text  # noqa: E402

ADAPTERS = build_adapters()
VOTINGS, LEGISLATION, NBP = "sejm-votings", "sejm-legislative-processes", "nbp-exchange-rates"
DAY = date(2026, 12, 23)
HIDDEN, SHOWN = "votings/48/12", "druk/1234"


def entry(source_id: str, where: str = HIDDEN) -> dict:
    return {"source_id": source_id, "given_up": [{"where": where, "reason": "HTTP_503", "at": "2026-12-22T21:00:05Z"}],
            "given_up_total": 3, "deferred": [{"id": where + "/d", "reason": "TIMEOUT", "attempts": 2,
                                                "next": "2026-12-22T23:00:00Z"}], "deferred_total": 1}


def code_policy(**public: bool) -> dict:
    """Polityka jak w Build-CloudGiPackage: prawo kodu, zawężone rejestrem (public=False dla źródła wstrzymanego)."""
    policy = {sid: {"public": adapter.rights.public_projection == "ALLOW", "attribution": adapter.rights.attribution}
              for sid, adapter in ADAPTERS.items()}
    for sid, value in public.items():
        policy[sid] = {**policy[sid], "public": policy[sid]["public"] and value}
    return policy


def catalog_view(**stages: str):
    pins = [{"source_id": sid, "scope": "GI_RECORDS_ONLY", "stage": stage, "rule_id": "R-" + sid, "version": 1,
             "owner_decision": None, "grants": []} for sid, stage in sorted(stages.items())]
    raw = json.dumps({"schema": "sd-ecosystem-rights/1", "version": "1.0-test", "active_owner_decisions": [],
                      "gi_profiles": pins}).encode()
    return raw, sha256(raw).hexdigest()


class SameRuleAsRecords(unittest.TestCase):
    def test_identifiers_only_for_sources_whose_records_the_package_may_carry(self) -> None:
        entries = [entry(VOTINGS), entry(LEGISLATION, SHOWN), entry(NBP), entry("retired-source")]
        withheld, shown, code, unknown = for_package(entries, ADAPTERS, policy=code_policy(**{VOTINGS: False}),
                                                     production=None)
        self.assertEqual((shown["given_up"], shown["deferred"]), (entries[1]["given_up"], entries[1]["deferred"]))
        self.assertNotIn("withheld", shown)
        for item, reason in ((withheld, "RIGHTS_LEDGER"), (code, "CODE_RIGHTS"), (unknown, "CODE_RIGHTS")):
            with self.subTest(source=item["source_id"]):
                self.assertEqual((item["given_up"], item["deferred"], item["withheld"], item["withheld_reason"],
                                  item["given_up_total"], item["deferred_total"]), ([], [], True, reason, 3, 1))
                self.assertNotIn(HIDDEN, json.dumps(item))

    def test_pinned_catalog_keeps_identifiers_only_for_production(self) -> None:
        shown, lab = for_package([entry(LEGISLATION, SHOWN), entry(VOTINGS)], ADAPTERS, policy=code_policy(),
                                 production={LEGISLATION})
        self.assertEqual(shown["given_up"][0]["where"], SHOWN)
        self.assertEqual((lab["given_up"], lab["deferred"], lab["withheld"], lab["withheld_reason"]),
                         ([], [], True, "CATALOG_STAGE"))

    def test_the_rule_cannot_be_skipped(self) -> None:
        with self.assertRaises(TypeError):
            for_package([entry(VOTINGS)], ADAPTERS)  # bez polityki pakietu: brak cichego powrotu do samego prawa kodu

    def test_markdown_names_the_reason_without_identifiers(self) -> None:
        items = for_package([entry(VOTINGS), entry(LEGISLATION)], ADAPTERS, policy=code_policy(**{VOTINGS: False}),
                            production={VOTINGS})
        text = "\n".join(handoff.unrecovered_lines({"unrecovered_details": items}))
        self.assertNotIn(HIDDEN, text)
        self.assertIn("porzucone w oknie: 3; odłożone, czekają na ponowienie: 1 (bez identyfikatorów: źródło wstrzymane "
                      "w tej dostawie przez rejestr praw)", text)
        self.assertIn("(bez identyfikatorów: źródło bez profilu PRODUCTION w przypiętym katalogu praw)", text)


class SealChecksDetails(unittest.TestCase):
    def setUp(self) -> None:
        raw, digest = catalog_view(**{LEGISLATION: "PRODUCTION", VOTINGS: "LAB"})
        self.view = rights.from_catalog(raw, digest)

    def payload(self, details) -> bytes:
        package = {rights.CATALOG_PIN: self.view["view_of"],
                   "delivery_snapshot": {"gi_generation": 7, "feed_sha256": "0" * 64},
                   "events": [], "dates_ahead": [], "statistics": {"releases": [], "revisions_not_news": []},
                   "unrecovered_details": details}
        return json.dumps(package).encode()

    def test_identifiers_of_a_source_outside_production_break_the_seal(self) -> None:
        with self.assertRaises(ValueError):
            rights.seal(self.view, self.payload([entry(VOTINGS)]))

    def test_counts_only_and_production_identifiers_are_sealed(self) -> None:
        counts = {**entry(VOTINGS), "given_up": [], "deferred": [], "withheld": True, "withheld_reason": "CATALOG_STAGE"}
        for details in ([entry(LEGISLATION, SHOWN), counts], [], None):
            with self.subTest(details=details):
                sealed = json.loads(rights.seal(self.view, self.payload(details)))
                self.assertEqual(sealed["generation"], 7)


class CloudBuild(unittest.TestCase):
    """Build-CloudGiPackage od argumentów do plików: braki szczegółów obu źródeł w oknie, jedno wstrzymane."""

    def build(self, *, ledger_raw: bytes | None = None, catalog: tuple[bytes, str] | None = None) -> dict:
        start, cutoff = planned_window(DAY)
        now = (cutoff + timedelta(minutes=9)).astimezone(timezone.utc)
        with TemporaryDirectory() as temp:
            temp = Path(temp)
            with closing(SourceStore(temp / "kv.sqlite3")) as store:
                for serial, (source_id, where) in enumerate(((VOTINGS, HIDDEN), (LEGISLATION, SHOWN)), 1):
                    at = start + timedelta(hours=serial)
                    run_id = "run-%d" % serial
                    store.start_run(run_id=run_id, source_id=source_id, trigger="schedule", correlation_id="c",
                                    now=utc_text(at), app_version="test", parser_version="1")
                    store.finish_run(run_id, now=utc_text(at + timedelta(seconds=5)), status="OK", duration_ms=5000,
                                     counters={"rejected": 1}, error_code=None, error_detail=None,
                                     notes={"rejections": [{"where": where, "code": "HTTP_503:GIVEN_UP"}]})
            load = Mock(return_value=({"generation": 7, "at": now.strftime("%Y-%m-%dT%H:%M:%SZ")},
                                      (temp / "kv.sqlite3").read_bytes()))
            out = temp / "out"
            argv = ["Build-CloudGiPackage.py", "--date", DAY.isoformat(), "--planned-window", "--out", str(out),
                    "--repo", str(ROOT), "--tools", str(ROOT / "tools")]
            if ledger_raw is not None:
                (temp / "ledger.jsonl").write_bytes(ledger_raw)
                argv += ["--rights-ledger", str(temp / "ledger.jsonl"), "--rights-ledger-sha256",
                         sha256(ledger_raw).hexdigest()]
            if catalog is not None:
                (temp / "catalog.json").write_bytes(catalog[0])
                argv += ["--rights-catalog", str(temp / "catalog.json"), "--rights-catalog-sha256", catalog[1]]
            with patch.object(sys, "argv", argv), patch.object(sys, "path", list(sys.path)), \
                    patch.object(build_cloud, "datetime", clock(now)), patch.object(build_cloud, "load_consistent", load), \
                    patch("runner.kv.KV.from_env", return_value="kv"), redirect_stdout(io.StringIO()):
                build_cloud.main()
            parts = {path.name: path.read_bytes() for path in out.iterdir()}
        package = json.loads(parts["GI_PAKIET.json"])
        return {"package": package, "json": parts["GI_PAKIET.json"].decode(), "md": parts["GI_PAKIET.md"].decode(),
                "details": {item["source_id"]: item for item in package["unrecovered_details"]}}

    def assert_withheld(self, result: dict, reason: str) -> None:
        self.assertNotIn(HIDDEN, result["json"])
        self.assertNotIn(HIDDEN, result["md"])
        hidden, shown = result["details"][VOTINGS], result["details"][LEGISLATION]
        self.assertEqual((hidden["withheld"], hidden["withheld_reason"], hidden["given_up_total"]), (True, reason, 1))
        self.assertEqual([item["where"] for item in shown["given_up"]], [SHOWN])
        self.assertIn(SHOWN, result["md"])

    def test_source_withheld_by_the_ledger_keeps_only_counts(self) -> None:
        raw = boot(profile(LEGISLATION))                       # sejm-votings bez wpisu: brak zgody na zbieranie
        state = rights.load_ledger(raw)
        self.assertEqual(rights.private_permitted(state, DAY), {LEGISLATION})
        result = self.build(ledger_raw=raw)
        self.assertIn(VOTINGS, result["package"]["source_rights_ledger"]["withheld_sources"])
        self.assert_withheld(result, "RIGHTS_LEDGER")

    def test_lab_source_of_the_pinned_catalog_keeps_only_counts(self) -> None:
        result = self.build(catalog=catalog_view(**{LEGISLATION: "PRODUCTION", VOTINGS: "LAB"}))
        self.assert_withheld(result, "CATALOG_STAGE")

    def test_without_ledger_and_catalog_the_code_rule_still_shows_identifiers(self) -> None:
        result = self.build()
        self.assertEqual(result["details"][VOTINGS]["given_up"][0]["where"], HIDDEN)
        self.assertNotIn("withheld", result["details"][VOTINGS])


if __name__ == "__main__":
    unittest.main()
