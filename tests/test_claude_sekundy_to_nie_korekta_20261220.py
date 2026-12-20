"""Zaokrąglenie czasu przez źródło nie jest korektą — regresja 20 XII 2026.

GOV.UK po pewnym czasie obcina sekundy w `public_timestamp` komunikatu (07:01:07 → 07:01:00). Kopia bazy (25 XI–17 XII):
42 z 57 rewizji komunikatów GOV.UK to wyłącznie to. Plan wydania pokazywał każdą jako aktualizację wydarzenia
(„korekta wcześniejszej informacji”) — w sześciu wydaniach 23 takie pozycje, ok. 4 na wydanie; brief redakcyjny
wymieniał je wśród „korekt u źródła”.

Poprawka (comparison.time_rounding_only): rewizja, która zmienia wyłącznie czasy rekordu (occurred_at, published_at,
source_updated_at), każdy o mniej niż minutę, trafia do BACKFILL z powodem, a w briefie nie jest korektą. Rewizja zostaje
w magazynie i w strumieniu zmian. Zmiana treści w tej samej rewizji albo późniejsza rewizja w tym samym oknie nadal jest
aktualizacją. Na kopii bazy: znika 23 aktualizacji z samymi sekundami, Ekspres i czołówka spraw bez zmian.

Testy klasyfikacji i briefu padają na 3644ebf (test funkcji: ERROR — brak funkcji) i przechodzą z poprawką.
"""
from __future__ import annotations

import shutil
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from gi_sources import comparison
from gi_sources.adapters.governments import GovUkPressReleases
from gi_sources.briefing import build_brief
from gi_sources.newsroom import classify
from gi_sources.store import Record, SourceStore

SOURCE = GovUkPressReleases.source_id
SINCE, UNTIL = "2026-12-15T19:45:00Z", "2026-12-16T19:45:00Z"     # okno wydania 16 XII (20:45 w Warszawie)
NOW = datetime(2026, 12, 16, 19, 50, tzinfo=timezone.utc)


def release(slug: str, stamp: str, title: str = "Minister announces plan", excerpt: str = "Plan.") -> Record:
    return Record("govuk:news:" + slug, "gov_press_release", SOURCE, slug, {"excerpt": excerpt, "organisations": ["HM Treasury"]},
                  "d" * 64, title=title, document_url="https://www.gov.uk/government/news/" + slug,
                  occurred_at=stamp, published_at=stamp)


class TimeRoundingIsNotACorrection(unittest.TestCase):
    def setUp(self) -> None:
        directory = Path(tempfile.mkdtemp(prefix="gi-runner-seconds-"))
        self.addCleanup(shutil.rmtree, directory, True)
        self.path = directory / "store.sqlite3"
        with closing(SourceStore(self.path, data_nature="TEST_FIXTURE")) as store:
            def put(record: Record, at: str) -> None:
                store.put_record(record, run_id="run-" + at, now=at, parser_version="1", rights_ref="fixture")
            # opublikowane dzień wcześniej (poprzednie wydanie), w tym oknie źródło obcina sekundy
            put(release("seconds-only", "2026-12-15T10:08:07Z"), "2026-12-15T10:22:00Z")
            put(release("seconds-only", "2026-12-15T10:08:00Z"), "2026-12-16T08:07:00Z")
            # sekundy i zmiana tytułu w jednej rewizji — to jest korekta
            put(release("seconds-and-title", "2026-12-15T11:00:10Z", title="Flu hit hospitals"), "2026-12-15T11:22:00Z")
            put(release("seconds-and-title", "2026-12-15T11:00:00Z", title="Flu-hit hospitals"), "2026-12-16T09:07:00Z")
            # najpierw same sekundy, później w tym samym oknie zmiana treści — aktualizacja nie może zniknąć
            put(release("seconds-then-text", "2026-12-15T12:00:05Z"), "2026-12-15T12:22:00Z")
            put(release("seconds-then-text", "2026-12-15T12:00:00Z"), "2026-12-16T10:07:00Z")
            put(release("seconds-then-text", "2026-12-15T12:00:00Z", excerpt="Plan, corrected figures."), "2026-12-16T15:07:00Z")
            # przesunięcie o kilka godzin (ponowna publikacja) — nadal aktualizacja
            put(release("republished", "2026-12-15T07:00:00Z"), "2026-12-15T07:22:00Z")
            put(release("republished", "2026-12-15T13:44:57Z"), "2026-12-16T11:07:00Z")

    def test_newsroom_keeps_only_real_updates(self) -> None:
        with closing(SourceStore(self.path, readonly=True)) as store:
            found = classify(store, {SOURCE: GovUkPressReleases()}, since=SINCE, until=UNTIL, now=NOW)
        updates = sorted(item["canonical_id"] for item in found["EVENT_UPDATE"])
        self.assertEqual(updates, ["govuk:news:republished", "govuk:news:seconds-and-title", "govuk:news:seconds-then-text"])
        rounded = [item for item in found["BACKFILL"] if item["canonical_id"] == "govuk:news:seconds-only"]
        self.assertEqual(len(rounded), 1)
        self.assertIn("zaokrągliło czas", rounded[0]["reason"])

    def test_brief_does_not_list_rounding_as_a_correction(self) -> None:
        with closing(SourceStore(self.path, readonly=True)) as store:
            brief = build_brief(store, {SOURCE: GovUkPressReleases()}, since=SINCE, now=NOW)
        corrected = sorted({item["canonical_id"] for item in brief["corrections_since_previous_edition"]})
        self.assertEqual(corrected, ["govuk:news:republished", "govuk:news:seconds-and-title", "govuk:news:seconds-then-text"])

    def test_rule_bounds(self) -> None:
        def change(field: str, before: str, after: str) -> dict:
            return {"field": field, "before": before, "after": after}
        rule = comparison.time_rounding_only
        self.assertTrue(rule([change("published_at", "2026-12-15T10:08:59Z", "2026-12-15T10:08:00Z")]))
        self.assertFalse(rule([change("published_at", "2026-12-15T10:09:00Z", "2026-12-15T10:08:00Z")]))   # minuta
        self.assertFalse(rule([change("published_at", "2026-12-15", "2026-12-16")]))                        # sama data
        self.assertFalse(rule([change("published_at", "2026-12-15T10:08:07Z", "2026-12-15T10:08:00Z"),
                               change("title", "A", "B")]))
        self.assertFalse(rule([change("payload.start_local", "2026-12-15T10:08:07", "2026-12-15T10:08:00")]))
        self.assertFalse(rule([change("published_at", None, "2026-12-15T10:08:00Z")]))
        self.assertFalse(rule([]))


if __name__ == "__main__":
    unittest.main()
