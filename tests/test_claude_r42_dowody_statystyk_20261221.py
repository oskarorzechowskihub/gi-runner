"""V51 r42 GI-I05: nowy odczyt statystyczny dostaje VERIFIED wyłącznie na pełnych dowodach.

Odczyt serii (STAT_RELEASE) nie niósł stanu walidacji ani informacji o pokwitowaniu pobrania, więc verify() nigdy nie mogło
go potwierdzić — także poprawnego (na kopii 17 XII: 65 odczytów NEEDS_CHECK, każdy z pokwitowaniem i liczbą). Odwrotnie,
dopisanie samego VALID bez sprawdzenia pokwitowania dałoby VERIFIED bez dowodu. Wymagane: liczba odczytana ze źródła
(VALID), skrót odpowiedzi zarejestrowany przez pokwitowanie tego samego źródła najpóźniej w chwili cutoffu, oficjalny
odnośnik, świeże źródło, prawa i chwila wykrycia przed cutoffem.

Bez sieci: magazyn tymczasowy (TEST_FIXTURE), fikcyjne serie i skróty, kontrolowany zegar (NOW 17 XII 19:54Z, cutoff 19:45Z).
cd tests && python3 -m unittest test_claude_r42_dowody_statystyk_20261221 -v"""
from __future__ import annotations

import sys
import unittest
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from gi_sources import newsroom  # noqa: E402
from gi_sources.portal_export import build_export  # noqa: E402
from gi_sources.store import Observation, Series  # noqa: E402
from test_claude_v51_newsroom_20261220 import EDITION, NOW, Base  # noqa: E402

OCT = "c" * 64            # skrót odpowiedzi z odczytem października (fikcyjny)
LATER = "d" * 64          # skrót późniejszej rewizji, po cutoffie
FIRST = "2026-12-01T10:00:00Z"
READ = "2026-12-17T10:00:00Z"
AFTER_CUTOFF = "2026-12-17T20:00:00Z"


class StatBase(Base):
    SOURCES = ("src-a", "src-b")

    def series(self, series_id: str = "fixture:rate:PL", *, url: str = "https://src-a.gov.pl/dane", value: str = "14",
               sha: str = OCT, source_id: str = "src-a", geo: str = "PL") -> Series:
        series = Series(series_id, source_id, series_id, "Stopa fikcyjna " + geo, "%", "M", geo, "LEVEL", url)
        self.store.put_series(series, now=FIRST, parser_version="1", rights_ref="fixture")
        self.store.put_observation(Observation(series_id, "2026-09", "2026-09-01", "2026-09-30", "12", "e" * 64),
                                   run_id="fixture", now=FIRST)
        self.store.put_observation(Observation(series_id, "2026-10", "2026-10-01", "2026-10-31", value, sha),
                                   run_id="fixture", now=READ)
        self.store.add_change(now=READ, run_id="fixture", source_id=source_id, kind="OBSERVATION_NEW", entity_kind="series",
                              entity_id=series_id, record_type=None, title=None, detail={"period_start": "2026-10-01"})
        return series

    def release(self, feed: dict, series_id: str = "fixture:rate:PL") -> dict:
        found = [r for r in feed["statistics"]["releases"] if r["series_id"] == series_id]
        self.assertEqual(len(found), 1, series_id)
        return found[0]


class ReleaseVerifiedOnlyOnFullEvidence(StatBase):
    def test_correct_release_with_a_real_receipt_is_verified(self) -> None:
        self.series()
        self.receipt("src-a", OCT, "2026-12-17T09:59:00Z")
        entry = self.release(self.feed())
        self.assertEqual(entry["validation_status"], "VALID")
        self.assertEqual(entry["evidence"], {"response_sha256": OCT, "revision": 1, "receipt": True})
        self.assertEqual(entry["verification"]["status"], "VERIFIED_OFFICIAL_SOURCE")
        self.assertEqual(entry["verification"]["missing"], [])

    def test_release_without_a_receipt_needs_check(self) -> None:
        self.series()
        entry = self.release(self.feed())
        self.assertIs(entry["evidence"]["receipt"], False)
        self.assertEqual(entry["verification"]["status"], "NEEDS_CHECK")
        self.assertEqual(entry["verification"]["missing"], ["evidence_sha256"])

    def test_receipt_recorded_only_after_the_cutoff_does_not_count(self) -> None:
        self.series()
        self.receipt("src-a", OCT, AFTER_CUTOFF)
        entry = self.release(self.feed())
        self.assertEqual(entry["verification"]["status"], "NEEDS_CHECK")
        self.assertEqual(entry["verification"]["missing"], ["evidence_sha256"])

    def test_receipt_of_another_source_does_not_count(self) -> None:
        self.series()
        self.receipt("src-b", OCT, "2026-12-17T09:59:00Z")
        entry = self.release(self.feed())
        self.assertEqual(entry["verification"]["status"], "NEEDS_CHECK")
        self.assertEqual(entry["verification"]["missing"], ["evidence_sha256"])

    def test_value_that_is_not_a_number_needs_check(self) -> None:
        # Eurostat ':' (brak wartości) albo '..' nie jest odczytem liczby, choć skrót i pokwitowanie są prawdziwe
        self.series(value=":")
        self.receipt("src-a", OCT, "2026-12-17T09:59:00Z")
        entry = self.release(self.feed())
        self.assertEqual(entry["validation_status"], "PARTIAL")
        self.assertEqual(entry["verification"]["status"], "NEEDS_CHECK")
        self.assertEqual(entry["verification"]["missing"], ["validation_valid"])

    def test_non_official_link_still_needs_check(self) -> None:
        self.series(url="https://example.com/dane")
        self.receipt("src-a", OCT, "2026-12-17T09:59:00Z")
        entry = self.release(self.feed())
        self.assertEqual(entry["verification"]["status"], "NEEDS_CHECK")
        self.assertEqual(entry["verification"]["missing"], ["official_link"])

    def test_evidence_is_the_revision_known_at_the_cutoff(self) -> None:
        self.series()
        self.receipt("src-a", OCT, "2026-12-17T09:59:00Z")
        self.store.put_observation(Observation("fixture:rate:PL", "2026-10", "2026-10-01", "2026-10-31", "15", LATER),
                                   run_id="fixture", now=AFTER_CUTOFF)
        self.receipt("src-a", LATER, AFTER_CUTOFF)
        entry = self.release(self.feed())
        self.assertEqual((entry["value"], entry["evidence"]), ("14", {"response_sha256": OCT, "revision": 1, "receipt": True}))
        self.assertEqual(entry["verification"]["status"], "VERIFIED_OFFICIAL_SOURCE")


class HeadlineCaseAndProjection(StatBase):
    def test_family_case_is_verified_only_when_every_member_has_full_evidence(self) -> None:
        self.series("eurostat-eu:hicp:PL", geo="PL")
        self.series("eurostat-eu:hicp:EU", geo="EU", sha=LATER)
        self.receipt("src-a", OCT, "2026-12-17T09:59:00Z")
        feed = self.feed()
        case = [c for c in feed["cases"] if c["case_id"] == "gi-case:stat:eurostat-eu:hicp"]
        self.assertEqual(len(case), 1)
        self.assertEqual(case[0]["verification"], "NEEDS_CHECK")          # EU bez pokwitowania
        self.receipt("src-a", LATER, "2026-12-17T09:59:00Z")
        case = [c for c in self.feed()["cases"] if c["case_id"] == "gi-case:stat:eurostat-eu:hicp"]
        self.assertEqual(case[0]["verification"], "VERIFIED")

    def test_projection_carries_only_the_release_with_full_evidence(self) -> None:
        self.series("fixture:rate:PL", geo="PL")
        self.series("fixture:rate:DE", geo="DE", sha=LATER)
        self.receipt("src-a", OCT, "2026-12-17T09:59:00Z")
        countries = self.feed()["portal_projection"]["countries"]
        self.assertIn("fixture:rate:PL", countries.get("PL", []))
        self.assertNotIn("fixture:rate:DE", countries.get("DE", []))


class ReleasesDoNotPushEventsOutOfTheProjection(StatBase):
    """Projekcja trzyma zdarzenia i odczyty jednego kraju na wspólnej liście z limitem 50, a eksport publiczny wybiera z niej
    zdarzenia. Zweryfikowany odczyt (identyfikator serii sortuje się przed zdarzeniem) nie może wyprzeć zdarzenia —
    na kopii 16/17 XII ubyłoby po 3 zdarzenia z eksportu publicznego (121→118, 112→109)."""

    def setUp(self) -> None:
        super().setUp()
        for number in range(50):
            canonical = "src-a:press:%03d" % number
            self.put(replace(self.press(canonical), payload={"institution": "src-a", "geo": "PL"}))
        self.series("fixture:rate:PL", geo="PL")
        self.receipt("src-a", OCT, "2026-12-17T09:59:00Z")

    def test_projection_keeps_all_fifty_events_next_to_the_release(self) -> None:
        countries = self.feed()["portal_projection"]["countries"]["PL"]
        self.assertEqual([i for i in countries if i.startswith("src-a:press:")], ["src-a:press:%03d" % n for n in range(50)])
        self.assertIn("fixture:rate:PL", countries)

    def test_public_export_keeps_all_fifty_events(self) -> None:
        result = build_export(self.store, self.adapters, now=NOW, edition=EDITION, permitted=set(self.adapters))
        events = [e["id"] for area in (result["countries"], result["areas"]) for entry in area.values() for e in entry["events"]]
        self.assertEqual(sorted(events), ["src-a:press:%03d" % n for n in range(50)])


if __name__ == "__main__":
    unittest.main()
