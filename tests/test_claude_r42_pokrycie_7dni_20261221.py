"""GI-I28: „bieżące zdarzenia w ostatnich 7 dniach” liczą tylko to, co już się wydarzyło, w rzeczywistym oknie 7 dób.

Oczekiwanie (zapisane przed poprawką, dane fikcyjne, raport 21 XII 2026 12:00 UTC, bez sieci):
- akt ELI z datą publikacji 15 I 2027 (przyszłość) nie liczy się: recent_events_7d bez PL,
  countries_with_current_events_7d bez PL (dotąd PL=1); trafia do osobnego future_dated_events {PL: 1};
- komunikat ze znacznikiem czasu 21 XII 12:30 UTC (pół godziny po raporcie) — też przyszły;
- znacznik 14 XII 11:59 UTC (7 dób i minuta wcześniej) nie liczy się, choć dzień 14 XII był dotąd dolną granicą;
  znacznik dokładnie 14 XII 12:00 UTC i data 14 XII (sama data, dzień częściowo w oknie) się liczą;
- data dzisiejsza (21 XII) i znacznik dokładnie o chwili raportu się liczą;
- zdarzenie sprzed 8 dni nie liczy się.
"""
from __future__ import annotations

import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from gi_sources.coverage import coverage_matrix
from gi_sources.store import Record, SourceStore

NOW = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)
SOURCE = "eli-legal-acts"          # jurysdykcja PL ze stałego przypisania źródła


def adapters():
    schedule = SimpleNamespace(interval_seconds=86400, freshness_seconds=3 * 86400)
    rights = SimpleNamespace(public_projection="ALLOW")
    return {SOURCE: SimpleNamespace(title="Akty prawne", domain="legislation", rights=rights, schedule=schedule)}


class RecentEvents(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = SourceStore(Path(self.temp.name) / "gi.sqlite")
        self.addCleanup(self.store.close)
        self.n = 0

    def act(self, published: str | None, occurred: str | None = None) -> None:
        self.n += 1
        self.store.put_record(Record("eli:test:%d" % self.n, "legal_act", SOURCE, str(self.n), {"n": self.n}, "e" * 64,
                                     title="Akt %d" % self.n, published_at=published, occurred_at=occurred),
                              run_id="fixture", now="2026-12-21T11:00:00Z", parser_version="1", rights_ref="fixture")

    def matrix(self) -> dict:
        return coverage_matrix(self.store, NOW, adapters())

    def test_future_act_is_not_a_current_event(self) -> None:
        self.act("2027-01-15")
        result = self.matrix()
        self.assertEqual(result["recent_events_7d"], {})
        self.assertEqual(result["summary"]["countries_with_current_events_7d"], [])
        self.assertEqual(result["future_dated_events"], {"PL": 1})

    def test_timestamp_after_the_report_is_future(self) -> None:
        self.act("2026-12-21T12:30:00Z")
        self.assertEqual(self.matrix()["recent_events_7d"], {})

    def test_lower_bound_is_seven_days_not_the_whole_day(self) -> None:
        self.act("2026-12-14T11:59:00Z")
        self.act("2026-12-13")
        self.assertEqual(self.matrix()["recent_events_7d"], {})

    def test_exact_bounds_count(self) -> None:
        for published in ("2026-12-14T12:00:00Z", "2026-12-14", "2026-12-21", "2026-12-21T12:00:00Z"):
            self.act(published)
        result = self.matrix()
        self.assertEqual(result["recent_events_7d"], {"PL": 4})
        self.assertEqual(result["summary"]["countries_with_current_events_7d"], ["PL"])
        self.assertEqual(result["future_dated_events"], {})

    def test_occurred_at_used_when_no_publication(self) -> None:
        self.act(None, "2026-12-20")
        self.act(None, "2026-12-28")
        result = self.matrix()
        self.assertEqual((result["recent_events_7d"], result["future_dated_events"]), ({"PL": 1}, {"PL": 1}))


if __name__ == "__main__":
    unittest.main()
