"""GI-I25: pakiet zamkniętego wydania pokazuje stan z chwili zamknięcia, nie dane wczytane po nim.

Oczekiwanie (zapisane przed poprawką, dane fikcyjne, wydanie (16 XII 18:45, 17 XII 18:45] UTC, bez sieci):
- seria panelu: 2026-09=1 (przed oknem), 2026-10=2 wczytane 17 XII 10:00, 2026-11=3 wczytane 17 XII 20:00 (po zamknięciu)
  → pakiet: ostatni okres 2026-10 = 2, poprzedni 2026-09 = 1, dowód (fetched_at) nie późniejszy niż zamknięcie
  (dotąd: 2026-11 = 3 z dowodem 20:00);
- późna rewizja 2026-10 → 2.5 o 20:00 nie zmienia liczby w pakiecie (zostaje 2);
- korekta rekordu w oknie (tytuł A → B o 12:00) pokazuje stan B, a nie stan C zapisany o 20:00.
"""
from __future__ import annotations

import test_claude_v51_brief_20261220 as base
from gi_sources.store import Observation, Record, Series

UNTIL = base.UNTIL


class BriefAsOfCutoff(base.Base):
    def observe(self, period: str, value: str, at: str) -> None:
        start = period + "-01"
        result = self.store.put_observation(Observation("gus:test:1", period, start, start, value, "d" * 64), run_id="fixture", now=at)
        kind = "OBSERVATION_REVISED" if result == "REVISED" else "OBSERVATION_NEW"
        self.store.add_change(now=at, run_id="fixture", source_id="gus-dbw-indicators", kind=kind, entity_kind="series",
                              entity_id="gus:test:1", record_type=None, title="seria", detail={"period": period})
        self.store.db.commit()

    def setUp(self) -> None:
        super().setUp()
        self.store.put_series(Series("gus:test:1", "gus-dbw-indicators", "1", "Seria panelu", "%", "M", "PL", "LEVEL",
                                     "https://example.test/1", metadata={"dashboard": 1}),
                              now="2026-12-01T00:00:00Z", parser_version="1", rights_ref="fixture")
        self.observe("2026-09", "1", "2026-12-01T00:00:00Z")

    def indicator(self) -> dict:
        found = [item for item in self.brief()["indicators"] if item["series_id"] == "gus:test:1"]
        self.assertEqual(len(found), 1)
        return found[0]

    def test_value_read_after_the_cutoff_is_not_in_the_package(self) -> None:
        self.observe("2026-10", "2", "2026-12-17T10:00:00Z")
        self.observe("2026-11", "3", "2026-12-17T20:00:00Z")
        item = self.indicator()
        self.assertEqual((item["latest_period"], item["latest_value"]), ("2026-10", "2"))
        self.assertEqual((item["previous_period"], item["previous_value"]), ("2026-09", "1"))
        self.assertLessEqual(item["evidence"]["fetched_at"], UNTIL)

    def test_late_revision_does_not_change_the_closed_package(self) -> None:
        self.observe("2026-10", "2", "2026-12-17T10:00:00Z")
        self.observe("2026-10", "2.5", "2026-12-17T20:00:00Z")
        item = self.indicator()
        self.assertEqual((item["latest_period"], item["latest_value"]), ("2026-10", "2"))

    def test_correction_shows_the_record_as_of_the_cutoff(self) -> None:
        def project(title: str) -> Record:
            return Record("gov:test:1", "legal_act", "sejm-eli-legal-acts", "1", {"position": 1}, "e" * 64, title=title,
                          published_at="2026-12-01")
        self.put(project("Tytuł A"), now="2026-12-10T10:00:00Z")
        self.put(project("Tytuł B"), now="2026-12-17T12:00:00Z")      # put_record zapisuje zmianę REVISED sam
        self.put(project("Tytuł C"), now="2026-12-17T20:00:00Z")
        titles = [item["title"] for item in self.brief()["corrections_since_previous_edition"]]
        self.assertEqual(titles, ["Tytuł B"])
