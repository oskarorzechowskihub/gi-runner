"""V51 r42 GI-I10: prawa źródeł stosowane przed wygenerowaniem każdej projekcji; bez zgodności brak artefaktu publicznego.

Przyczyna: Build-CloudGiPackage stosował rejestr i katalog praw wyłącznie do prywatnego pakietu redakcyjnego. Eksport
publiczny (--public-out → portal_export.build_export, zadanie portal-projection) brał każde źródło z atrybutem kodu
public_projection == ALLOW i budował z nich cały feed, bez żadnej decyzji o użyciu publicznym. Ten sam pakiet podaje
public_use = HOLD (katalog bez decyzji właściciela, 0 zgód publicznych), a rejestr praw ma osobne użycie public_display,
które tworzy wyłącznie jawna decyzja właściciela (OWNER_DECISION). Włączenie zadania projekcji dawało więc publiczny
artefakt z 27 źródeł bez zgody.

Oczekiwanie (zapisane przed poprawką; dane fikcyjne, bez sieci, kontrolowany zegar):
- build_export generuje tylko ze źródeł wskazanych decyzją (permitted) i z prawem kodu ALLOW; feed powstaje wyłącznie z
  nich (dane innych źródeł nie trafiają do żadnej części: serie, zdarzenia, sprawy, przegląd, kraje); pusty zbiór =
  ValueError, nic nie powstaje;
- macierz decyzji (Build-CloudGiPackage.public_permitted): bez rejestru — nic (także z przypiętym katalogiem w
  zatwierdzonym zakresie); rejestr: tylko public_display dozwolone w dniu wydania (zgoda właściciela); odwołanie,
  wygaśnięcie, brak wpisu, zgoda tylko prywatna, zmienione warunki, źródło LAB w przypiętym katalogu, prawo kodu DENY —
  odmowa tego źródła;
- --public-out bez podstawy: przerwanie przed odczytem bazy, katalog publiczny nie powstaje; z podstawą: eksport dostaje
  dokładnie dozwolony zbiór.
python3 -m unittest discover -s tests -p test_claude_r42_prawa_projekcji_20261221.py -v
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

from gi_sources import newsroom, portal_export  # noqa: E402
from gi_sources.store import Observation, Series, SourceStore  # noqa: E402
from test_claude_v51_newsroom_20261220 import EDITION, NOW, Base, source  # noqa: E402
from test_claude_v51_rights_ledger_20261220 import ROOT, add, boot, build_cloud, clock, grant, observed, profile  # noqa: E402

from CloudGiWindow import planned_window  # noqa: E402
import gi_source_rights as rights  # noqa: E402

DAY = date(2026, 12, 23)


class ExportOnlyFromPermittedSources(Base):
    SOURCES = ("src-a", "src-b", "src-n")

    def setUp(self) -> None:
        super().setUp()
        self.adapters["src-n"] = source("src-n", projection="DENY_PENDING_REVIEW")
        for sid in ("src-a", "src-b", "src-n"):
            series_id = "fixture:%s:PL" % sid
            self.store.put_series(Series(series_id, sid, series_id, "Seria " + sid, "%", "M", "PL", "LEVEL",
                                         "https://%s.gov.pl/dane" % sid), now="2026-12-01T10:00:00Z",
                                  parser_version="1", rights_ref="fixture")
            self.store.put_observation(Observation(series_id, "2026-11", "2026-11-01", "2026-11-30", "7", "e" * 64),
                                       run_id="fixture", now="2026-12-01T10:00:00Z")
            self.put(self.press("%s:press:1" % sid, sid))

    def export(self, permitted):
        seen = []
        real = portal_export.build_feed

        def spy(store, adapters, **kwargs):
            seen.append(sorted(adapters))
            return real(store, adapters, **kwargs)

        with patch.object(portal_export, "build_feed", spy):
            result = portal_export.build_export(self.store, self.adapters, now=NOW, edition=EDITION, permitted=permitted)
        return result, seen

    def test_only_the_permitted_source_reaches_any_part(self) -> None:
        result, seen = self.export({"src-a"})
        self.assertEqual(seen, [["src-a"]])                       # feed z samych dozwolonych źródeł: przed generacją
        self.assertEqual(sorted(result["sources"]), ["src-a"])
        text = json.dumps(result, ensure_ascii=False)
        self.assertIn("fixture:src-a:PL", text)
        self.assertIn("src-a:press:1", text)
        for other in ("src-b", "src-n"):
            self.assertNotIn(other, text)

    def test_code_rights_still_apply_to_a_permitted_source(self) -> None:
        result, seen = self.export({"src-a", "src-n"})
        self.assertEqual(seen, [["src-a"]])
        self.assertNotIn("src-n", json.dumps(result, ensure_ascii=False))

    def test_no_permitted_source_means_no_artifact(self) -> None:
        for permitted in (set(), {"src-n"}, {"nieznane"}):
            with self.subTest(permitted=permitted), self.assertRaisesRegex(ValueError, "PUBLIC_RIGHTS_MISSING"):
                self.export(permitted)

    def test_cli_needs_an_explicit_decision(self) -> None:
        with redirect_stdout(io.StringIO()), patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
            portal_export.main(["--out", str(self.path.parent / "public")])
        self.assertFalse((self.path.parent / "public").exists())


def adapters(**projection):
    return {sid: source(sid, projection=value) for sid, value in projection.items()}


class DecisionMatrix(unittest.TestCase):
    """Build-CloudGiPackage.public_permitted: każde dozwolone i niedozwolone zastosowanie osobno."""

    def setUp(self) -> None:
        self.adapters = adapters(alpha="ALLOW", beta="ALLOW", gamma="ALLOW", delta="ALLOW", omega="DENY_PENDING_REVIEW",
                                 lab="ALLOW", terms="ALLOW", private="ALLOW", nofetch="ALLOW")
        raw = boot(profile("alpha"), profile("beta"), profile("gamma"), profile("delta"), profile("omega"),
                   profile("lab", stage="LAB"), profile("terms"), profile("private"), profile("nofetch"))
        raw = add(raw,
                  grant("alpha", "public_display", valid_from="2026-12-20"),                    # zgoda właściciela
                  grant("beta", "public_display", valid_from="2026-12-20"),
                  {"kind": "REVOCATION", "source_id": "beta", "use": "public_display", "decision_ref": "OD-T",
                   "reason": "test"},                                                           # odwołana
                  grant("gamma", "public_display", valid_until="2026-12-22", valid_from="2026-12-20"),  # wygasła
                  grant("omega", "public_display", valid_from="2026-12-20"),                    # kod: DENY
                  grant("lab", "public_display", valid_from="2026-12-20"),                      # LAB: bez użycia prywatnego
                  grant("nofetch", "public_display", valid_from="2026-12-20"),
                  {"kind": "REVOCATION", "source_id": "nofetch", "use": "automatic_fetch", "decision_ref": "OD-T",
                   "reason": "test"},                                                           # zbieranie odwołane
                  grant("terms", "public_display", valid_from="2026-12-20"), observed("terms", "f" * 64),  # warunki zmienione
                  grant("private", "derived_analysis", valid_from="2026-12-20"))                # tylko prywatne
        self.ledger = rights.load_ledger(raw, sha256(raw).hexdigest())
        pins = [{"source_id": sid, "scope": "GI_RECORDS_ONLY", "stage": stage, "rule_id": "R-" + sid, "version": 1,
                 "owner_decision": None, "grants": []} for sid, stage in (("alpha", "PRODUCTION"), ("lab", "LAB"))]
        catalog_raw = json.dumps({"schema": "sd-ecosystem-rights/1", "version": "1.0-test", "active_owner_decisions": [],
                                  "gi_profiles": pins}).encode()
        self.view = rights.from_catalog(catalog_raw, sha256(catalog_raw).hexdigest())

    def permitted(self, ledger, view, day=DAY):
        return build_cloud.public_permitted(self.adapters, view, ledger, day)

    def test_without_ledger_nothing_even_with_catalog_in_scope(self) -> None:
        self.assertEqual(self.permitted(None, None), set())
        self.assertEqual(self.permitted(None, self.view, date(2026, 12, 21)), set())     # 13–22 XII: public_use HOLD

    def test_ledger_grants_only_the_owner_decision_that_holds_that_day(self) -> None:
        self.assertEqual(self.permitted(self.ledger, None), {"alpha"})
        self.assertEqual(self.permitted(self.ledger, None, date(2026, 12, 19)), set())   # przed valid_from
        self.assertEqual(self.permitted(self.ledger, None, date(2026, 12, 21)), {"alpha", "gamma"})

    def test_public_use_needs_the_private_use_that_holds_that_day(self) -> None:
        # public_display ważne, ale zbieranie odwołane (nofetch) albo źródło LAB bez użycia prywatnego (lab): poza projekcją.
        for sid in ("nofetch", "lab"):
            with self.subTest(source=sid):
                self.assertTrue(rights.evaluate(self.ledger, sid, "public_display", DAY)["allowed"])
                self.assertNotIn(sid, rights.private_permitted(self.ledger, DAY))
                self.assertNotIn(sid, self.permitted(self.ledger, None))

    def test_pinned_catalog_keeps_only_production_sources(self) -> None:
        self.assertEqual(self.permitted(self.ledger, self.view), {"alpha"})


class BuildRefusesPublicArtifactWithoutBasis(unittest.TestCase):
    def run_build(self, ledger_raw=None, day=DAY):
        start, cutoff = planned_window(day)
        now = (cutoff + timedelta(minutes=9)).astimezone(timezone.utc)
        exports = []
        real_export = portal_export.build_export

        def export(store, adapters, **kwargs):
            exports.append(kwargs)
            return real_export(store, adapters, **kwargs)

        with TemporaryDirectory() as temp:
            temp = Path(temp)
            with closing(SourceStore(temp / "kv.sqlite3")):
                pass
            load = Mock(return_value=({"generation": 7, "at": now.strftime("%Y-%m-%dT%H:%M:%SZ")},
                                      (temp / "kv.sqlite3").read_bytes()))
            public = temp / "public"
            argv = ["Build-CloudGiPackage.py", "--date", day.isoformat(), "--planned-window", "--out", str(temp / "out"),
                    "--repo", str(ROOT), "--tools", str(ROOT / "tools"), "--public-out", str(public)]
            if ledger_raw is not None:
                (temp / "ledger.jsonl").write_bytes(ledger_raw)
                argv += ["--rights-ledger", str(temp / "ledger.jsonl"), "--rights-ledger-sha256", sha256(ledger_raw).hexdigest()]
            outcome = None
            with patch.object(sys, "argv", argv), patch.object(sys, "path", list(sys.path)), \
                    patch.object(build_cloud, "datetime", clock(now)), patch.object(build_cloud, "load_consistent", load), \
                    patch("runner.kv.KV.from_env", return_value="kv"), \
                    patch("gi_sources.portal_export.build_export", export), \
                    patch("gi_sources.portal_export.write_export", return_value={"files": 0}), \
                    redirect_stdout(io.StringIO()):
                try:
                    build_cloud.main()
                except SystemExit as stop:
                    outcome = stop
            return {"outcome": outcome, "load_calls": load.call_count, "exports": exports, "public": public.exists()}

    def test_no_basis_stops_before_reading_the_store(self) -> None:
        result = self.run_build()
        self.assertIsNotNone(result["outcome"])
        self.assertIn("public_display", str(result["outcome"]))
        self.assertEqual((result["load_calls"], result["exports"], result["public"]), (0, [], False))

    def test_owner_decision_gives_exactly_the_permitted_sources(self) -> None:
        from gi_sources.registry import build_adapters
        public = sorted(sid for sid, a in build_adapters().items() if a.rights.public_projection == "ALLOW")
        raw = add(boot(profile(public[0]), profile(public[1])), grant(public[0], "public_display", valid_from="2026-12-20"))
        result = self.run_build(raw)
        self.assertIsNone(result["outcome"])
        self.assertEqual([call["permitted"] for call in result["exports"]], [{public[0]}])


if __name__ == "__main__":
    unittest.main()
