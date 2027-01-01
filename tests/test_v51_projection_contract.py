"""GI-I05 / GI-I10 po #120. Tylko fikcyjne źródła, decyzje i baza SQLite."""
from contextlib import closing, redirect_stdout
from datetime import date, datetime, timezone
from hashlib import sha256
import json
from tempfile import TemporaryDirectory
import io
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from gi_sources import newsroom, portal_export
from gi_sources.adapter import WARSAW
from gi_sources.api import Api
from gi_sources.lifecycle import SEJM_SOURCE, ELI_SOURCE
from gi_sources.store import Link, Record, SourceStore
from test_claude_v51_newsroom_20261220 import Base, NOW, EDITION, GOOD
from test_claude_r42_dowody_statystyk_20261221 import StatBase, OCT
from test_claude_v51_rights_ledger_20261220 import boot, profile, grant, add, build_cloud, rights, clock
from test_claude_r42_prawa_projekcji_20261221 import adapters


class RightsAtClose(unittest.TestCase):
    def setUp(self):
        self.day = date(2026, 12, 21)
        self.sources = adapters(alpha="ALLOW")
        self.raw = boot(profile("alpha"))
        self.grant = grant("alpha", "public_display")
        self.granted = add(self.raw, self.grant)

    def permitted(self, data, **kwargs):
        return build_cloud.public_permitted(self.sources, None, rights.load_ledger(data), self.day, **kwargs)

    def test_exactly_at_close_is_valid(self):
        self.assertEqual(self.permitted(rights.append_event(
            self.raw, self.grant, "2026-12-21T19:45:00Z", "fixture")), {"alpha"})

    def test_later_permission_does_not_change_the_closed_edition(self):
        self.assertEqual(self.permitted(rights.append_event(
            self.raw, self.grant, "2026-12-21T19:45:01Z", "fixture")), set())

    def test_later_revocation_narrows_private_and_public_use(self):
        for use in ("automatic_fetch", "public_display"):
            with self.subTest(use=use):
                revoked = {"kind": "REVOCATION", "source_id": "alpha", "use": use,
                           "decision_ref": "fixture", "reason": "fixture"}
                self.assertEqual(self.permitted(rights.append_event(
                    self.granted, revoked, "2026-12-21T19:45:01Z", "fixture")), set())

    def test_valid_on_edition_day_but_expired_at_build(self):
        raw = add(self.raw, grant("alpha", "public_display", valid_until="2026-12-21"))
        self.assertEqual(self.permitted(raw), {"alpha"})
        self.assertEqual(self.permitted(raw, build_day=date(2026, 12, 22)), set())

    def test_private_consent_expired_at_build_withholds_the_public_view(self):
        for use in ("automatic_fetch", "storage"):          # zgoda publiczna trwa, ale materiału nie wolno już mieć ani pobierać
            with self.subTest(use=use):
                raw = add(self.granted, grant("alpha", use, valid_until="2026-12-21"))
                self.assertEqual(self.permitted(raw), {"alpha"})
                self.assertEqual(self.permitted(raw, build_day=date(2026, 12, 22)), set())

    def test_source_names_alone_do_not_prove_a_decision(self):
        with patch.object(portal_export, "SourceStore", side_effect=AssertionError("premature store read")), \
                patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
            portal_export.main(["--out", "never-written", "--public-sources", "alpha"])


class LocalExport(unittest.TestCase):
    def test_only_links_from_an_eligible_source_and_public_revision(self):
        raw = add(boot(profile("alpha"), profile("beta")), grant("alpha", "public_display"))
        now = datetime(2026, 12, 21, 20, 42, tzinfo=timezone.utc)
        with TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "ledger").write_bytes(raw)
            with closing(SourceStore(root / "gi_sources.sqlite3", data_nature="TEST_FIXTURE")) as store:
                for sid in ("alpha", "beta"):
                    store.put_record(Record(sid + ":1", "press_release", sid, "1", {}, GOOD, title="Raport",
                                            document_url="https://example.invalid/report"),
                                     run_id="fx", now="2026-12-01T10:00:00Z", parser_version="1", rights_ref="fixture")
            public = "2026-12-20/r1"
            relation = {"kind": "REPORTED_IN", "edition_revision": public, "article_id": "a03",
                        "evidence_url": "https://example.invalid/report"}
            pairs = [dict(relation, gi_id=sid + ":1") for sid in ("alpha", "beta", "missing")]
            pairs.append(dict(relation, gi_id="alpha:1", edition_revision="2026-12-20/r2"))
            (root / "links.json").write_text(json.dumps(pairs))
            argv = ["--data-dir", temp, "--out", str(root / "v1"), "--v2-out", str(root / "v2"),
                    "--date", "2026-12-21", "--rights-ledger", str(root / "ledger"),
                    "--rights-ledger-sha256", sha256(raw).hexdigest(), "--relations", str(root / "links.json"),
                    "--public-revision", public]
            with patch.object(portal_export, "datetime", clock(now)), redirect_stdout(io.StringIO()), \
                    patch("gi_sources.registry.build_adapters", return_value=adapters(alpha="ALLOW", beta="ALLOW")):
                self.assertEqual(portal_export.main(argv), 0)
                data = json.loads((root / "v2" / "current.json").read_bytes())
                self.assertEqual(list(data["sources"]), ["alpha"])
                self.assertEqual(data["relations"]["items"], pairs[:1])
                with patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
                    portal_export.main(argv + ["--public-sources", "beta"])


class LegislativeRights(Base):
    SOURCES = (SEJM_SOURCE, ELI_SOURCE)

    def test_only_permitted_sources_contribute_to_the_current_phase(self):
        self.put(Record("fixture:process:1", "sejm_process", SEJM_SOURCE, "1",
                        {"number": "1", "document_date": "2026-12-15"}, GOOD,
                        title="Proces", document_url="https://sejm.gov.pl/1"))
        self.put(Record("fixture:eli:1", "legal_act", ELI_SOURCE, "1", {}, GOOD,
                        title="Akt", document_url="https://eli.gov.pl/1", published_at="2026-12-16",
                        effective_from="2027-01-02"))
        self.store.put_link(Link("fixture:process:1", "PUBLISHED_AS", "fixture:eli:1", {}),
                            source_id=SEJM_SOURCE, now="2026-12-17T10:01:00Z")

        def export(permitted):
            result = portal_export.build_export(self.store, self.adapters, now=NOW, edition=EDITION, permitted=permitted)
            return result["legislation"]["items"][0]

        # R52-GI-162: ogłoszona ustawa nie obowiązuje przed swoim dniem. Eksport podaje ten dzień, ale etap dopiero czeka.
        both = export(self.SOURCES)
        self.assertEqual((both["current_phase"], both["current_state"], both["current_date"]), ("PUBLICATION", "CONFIRMED", "2026-12-16"))
        self.assertEqual(both["phases"][-1], {"phase": "IN_FORCE", "state": "PENDING", "date": "2027-01-02", "source_id": ELI_SOURCE})
        sejm = export({SEJM_SOURCE})
        self.assertEqual((sejm["current_phase"], sejm["current_date"]), ("PRINT", "2026-12-15"))
        self.assertNotIn(ELI_SOURCE, [p["source_id"] for p in sejm["phases"]])
        self.assertNotIn("2027-01-02", [p["date"] for p in sejm["phases"]])

    def test_an_announced_act_is_in_force_from_its_day_in_poland(self) -> None:
        """R52-GI-162: 38 z 197 procesów w prawdziwej bazie z 25 XII miało „wejście w życie” potwierdzone z przyszłą datą."""
        self.put(Record("sejm:10:process:1", "sejm_process", SEJM_SOURCE, "1", {"term": 10, "number": "1", "stages": [], "document_date": "2026-12-15"}, GOOD,
                        title="Proces", document_url="https://sejm.gov.pl/1"))
        self.put(Record("eli:DU/2026/1", "legal_act", ELI_SOURCE, "1", {}, GOOD, title="Akt", document_url="https://eli.gov.pl/1",
                        published_at="2026-12-16", effective_from="2027-01-02"))
        self.store.put_link(Link("sejm:10:process:1", "PUBLISHED_AS", "eli:DU/2026/1", {}), source_id=SEJM_SOURCE, now="2026-12-17T10:01:00Z")
        waiting = ("PUBLICATION", "CONFIRMED", "2026-12-16", "PENDING")
        in_force = ("IN_FORCE", "CONFIRMED", "2027-01-02", "CONFIRMED")
        # Granicą jest północ w Polsce (23:00 UTC), a nie w Londynie. V51-RUN-05 (GIA-10): eksport opisuje dzień swojego wydania,
        # więc o dzień bieżący pyta wydanie bieżące; zamknięte wydanie z 17 XII także w styczniu mówi o stanie z 17 XII.
        for now, expected in ((datetime(2027, 1, 1, 22, 59, tzinfo=timezone.utc), waiting), (datetime(2027, 1, 1, 23, 0, tzinfo=timezone.utc), in_force),
                              (datetime(2027, 1, 9, 12, 0, tzinfo=timezone.utc), in_force)):
            with self.subTest(now=now):
                def export(edition):
                    return portal_export.build_export(self.store, self.adapters, now=now, edition=edition, permitted=self.SOURCES)["legislation"]["items"][0]
                exported, closed = export(now.astimezone(WARSAW).date()), export(EDITION)
                self.assertEqual((closed["current_phase"], closed["phases"][-1]["state"]), ("PUBLICATION", "PENDING"))
                api = Api(self.store.path, self.adapters, now=lambda: now)
                listed = api.legislation_lifecycle(self.store, {})[0]["items"][0]
                single = api.sejm_process(self.store, {}, "1")[0]["lifecycle"]
                for item in (exported, listed, single):
                    last = item["phases"][-1]
                    self.assertEqual((item["current_phase"], item["current_state"], item["current_date"], last["state"]), expected)
                    self.assertEqual((last["phase"], last["date"]), ("IN_FORCE", "2027-01-02"))      # dzień widać od razu
                found = api.legislation_lifecycle(self.store, {"phase": "IN_FORCE"})[0]["total"]
                self.assertEqual(found, int(expected is in_force))

    def test_a_cut_list_says_how_many_processes_there_are(self) -> None:
        for n in range(42):
            self.put(Record("fixture:process:%d" % n, "sejm_process", SEJM_SOURCE, str(n), {"number": str(n)}, GOOD,
                            title="Proces", document_url="https://sejm.gov.pl/%d" % n))
        for permitted, shown, total in ((self.SOURCES, 40, 42), ({ELI_SOURCE}, 0, 0)):
            result = portal_export.build_export(self.store, self.adapters, now=NOW, edition=EDITION, permitted=permitted)
            self.assertEqual((len(result["legislation"]["items"]), result["legislation"]["total"]), (shown, total))


class CountryLimits(StatBase):
    def test_zero_is_a_number_with_evidence(self):
        self.series(value="0")
        self.receipt("src-a", OCT)
        self.assertEqual(self.release(self.feed())["verification"]["status"], "VERIFIED_OFFICIAL_SOURCE")

    def test_each_group_has_its_own_cap_and_unique_order(self):
        row = dict(verification={"status": "VERIFIED_OFFICIAL_SOURCE"}, geo="PL")
        events = [dict(row, canonical_id="z%03d" % i) for i in reversed(range(52))]
        releases = [dict(row, series_id="a%03d" % i) for i in reversed(range(51))]
        result = newsroom.portal_projection([], events * 2, releases * 2)
        self.assertEqual(result["countries"]["PL"],
                         ["z%03d" % i for i in range(50)] + ["a%03d" % i for i in range(50)])
