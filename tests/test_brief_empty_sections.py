"""Empty lists describe the selected material, not the state of the world."""
import unittest
from datetime import datetime, timezone

from gi_sources.briefing import build_brief, render_markdown
from gi_sources.registry import build_adapters
from gi_sources.store import SourceStore


RM = "gov-rm-legislative-agenda"
GUS = "gus-bdl-statistics"


def sample(key, status, last=None):
    adapters = build_adapters()
    with SourceStore(":memory:") as store:
        store.ensure_source(key, 3600)
        if last:
            store.start_run(run_id="demo", source_id=key, now=last, trigger="TEST_FIXTURE",
                            correlation_id="demo", app_version="test", parser_version="test")
            store.finish_run("demo", now=last, status="PARTIAL" if status == "PARTIAL" else "OK_NO_CHANGE",
                             duration_ms=1, counters={}, error_code=None, error_detail=None, notes={})
        store.db.execute("UPDATE source_state SET last_status=?, last_success_at=? WHERE source_id=?",
                         (status, last, key))
        store.db.commit()
        return build_brief(store, {key: adapters[key]}, since="2026-04-04T17:00:00Z",
                           now=datetime(2026, 4, 5, 17, tzinfo=timezone.utc))


class EmptySections(unittest.TestCase):
    def test_unreachable_agenda_is_not_reported_as_unchanged(self):
        brief = sample(RM, "FAILED_SOURCE_UNAVAILABLE", "2026-04-02T15:00:00Z")
        self.assertEqual(brief["sources"][0]["freshness"], "UNAVAILABLE")
        md = render_markdown(brief)
        self.assertIn("Nie można wykluczyć zmian w wykazie", md)
        self.assertNotIn("Brak zmian w wykazie", md)
        self.assertIn("2026-04-02T15:00:00Z", md)

    def test_incomplete_or_missing_agenda_and_recovery(self):
        for state, last in [("PARTIAL", "2026-04-05T16:59:00Z"), ("OK", "2026-03-01T10:00:00Z"), ("", None)]:
            with self.subTest(state=state):
                self.assertIn("Nie można wykluczyć zmian w wykazie", render_markdown(sample(RM, state, last)))
        recovered = sample(RM, "OK_NO_CHANGE", "2026-04-05T16:59:00Z")
        md = render_markdown(recovered)
        self.assertNotIn("Nie można wykluczyć zmian w wykazie", md)
        self.assertIn("W pobranych danych z tego okresu nie ma zmian w wykazie", md)

        recovered.update(truncated=True, oldest_change_read="2026-04-04T20:00:00Z")
        self.assertIn("Nie można wykluczyć zmian w wykazie", render_markdown(recovered))

    def test_empty_shortlist_and_corrections_do_not_claim_no_source_updates(self):
        brief = sample(GUS, "FAILED_RATE_LIMITED", "2026-04-03T12:00:00Z")
        brief["counts"]["other_series_updated"] = 2
        md = render_markdown(brief)
        self.assertIn("Na tej liście nie ma nowych wartości", md)
        self.assertIn("Pozostałe zaktualizowane szeregi (bez listy): 2", md)
        self.assertIn("W pobranych danych nie wykryto korekt", md)
        self.assertNotIn("Źródła nie zmieniły", md)
        self.assertNotIn("Brak nowych wartości w oknie", md)

    def test_real_agenda_entry_still_printed(self):
        brief = sample(RM, "FAILED_SOURCE_UNAVAILABLE")
        brief["government"] = [{"canonical_id": "test:ABC", "title": "Projekt testowy",
                                "change": "NEW", "responsible": "", "planned_adoption": ""}]
        md = render_markdown(brief)
        self.assertIn("ABC — Projekt testowy", md)
        self.assertNotIn("W pobranych danych z tego okresu nie ma zmian w wykazie", md)
