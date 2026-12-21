"""GI-I27: ponowny odczyt tej samej liczby z nowymi metadanymi źródła nie może zostać zgubiony ani udawać korekty.

Oczekiwanie (zapisane przed poprawką, dane fikcyjne, bez sieci, kontrolowany zegar):
- 15 XII: 10 bez daty publikacji i bez dokumentu źródła (dowód A); 17 XII: ta sama liczba i oznaczenie, oficjalna data
  16 XII, dokument „T/1” (dowód B) → wynik METADATA: bieżąca wersja ma datę 16 XII, „T/1” i dowód B, poprzednia wersja
  zostaje (historia), zmiana rodzaju OBSERVATION_METADATA z polami przed/po, brak OBSERVATION_REVISED (to nie korekta),
  API podaje published_at_status FROM_SOURCE (dotąd: UNCHANGED, NOT_PROVIDED_BY_SOURCE, dowód A);
- korekta okresu (period_end) albo dokumentu źródła (T/1 → T/2) przy tej samej liczbie → METADATA;
- bez zmian: ta sama liczba i metadane, tylko inny skrót odpowiedzi → UNCHANGED, bez nowej wersji i bez zmiany;
  źródło przestało podawać datę/dokument (None) albo podało późniejszą datę odświeżenia zbioru → znana wartość zostaje
  (UNCHANGED), więc odświeżenie całego zbioru nie tworzy tysięcy wersji;
- zmiana samego oznaczenia (p → brak) i inna liczba → REVISED jak dotąd;
- dokument źródła uzupełniony przy wciąż nieznanej dacie: first_seen_by_gi_at zostaje 15 XII (najwcześniejsze ujrzenie
  tej liczby), nie przesuwa się na 17 XII;
- pakiet i plan wydania: uzupełnione metadane w oknie nie są korektą ani nowym odczytem (brak w korektach, w
  STAT_REVISION, STAT_RELEASE i STAT_BACKFILL);
- przebieg, który zapisał tylko metadane, nie kończy się OK_NO_CHANGE i ma w notatkach liczbę zapisanych metadanych.
"""
from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

import test_claude_review_sources_20261218 as review
import test_claude_v51_brief_20261220 as brief_base
from unittest import mock

from gi_sources import briefing, newsroom
from gi_sources.adapter import Limits, Rights, RunContext, SchedulePolicy, SourceAdapter
from gi_sources.adapters.nbp import NbpGoldPrice
from gi_sources.api import PREFIX, Api
from gi_sources.store import Observation, Series, SourceStore

SERIES = "nbp:gold"
A, B, C = "a" * 64, "b" * 64, "c" * 64


def gold_series() -> Series:
    return Series(SERIES, "nbp-gold-price", "cenyzlota", "NBP: cena 1 g złota", "PLN za 1 g", "M", "PL", "REFERENCE_PRICE",
                  "https://api.nbp.pl/api/cenyzlota/", metadata={"dashboard": 1})


def obs(value: str = "10", sha: str = A, *, published: str | None = None, ref: str | None = None, flag: str | None = None,
        end: str = "2026-11-30") -> Observation:
    return Observation(SERIES, "2026-11", "2026-11-01", end, value, sha, published_at=published, source_ref=ref, status_flag=flag)


class Store(unittest.TestCase):
    def setUp(self) -> None:
        directory = Path(tempfile.mkdtemp(prefix="gi-r42-i27-"))
        self.addCleanup(shutil.rmtree, directory, True)
        self.path = directory / "store.sqlite3"
        self.store = SourceStore(self.path, data_nature="TEST_FIXTURE")
        self.addCleanup(self.store.close)
        self.store.put_series(gold_series(), now="2026-12-01T00:00:00Z", parser_version="1", rights_ref="fixture")

    def put(self, observation: Observation, at: str) -> str:
        return self.store.put_observation(observation, run_id="fixture", now=at)

    def current(self) -> dict:
        return dict(self.store.db.execute("SELECT * FROM observations WHERE series_id=? AND is_current=1", (SERIES,)).fetchone())

    def kinds(self) -> list[str]:
        return [row[0] for row in self.store.db.execute("SELECT kind FROM changes ORDER BY change_id")]

    def revisions(self) -> int:
        return self.store.db.execute("SELECT COUNT(*) FROM observations WHERE series_id=?", (SERIES,)).fetchone()[0]

    def test_publication_date_and_document_filled_in_later(self) -> None:
        self.assertEqual(self.put(obs(), "2026-12-15T10:00:00Z"), "NEW")
        self.assertEqual(self.put(obs(sha=B, published="2026-12-16", ref="T/1"), "2026-12-17T10:00:00Z"), "METADATA")
        row = self.current()
        self.assertEqual((row["value_text"], row["published_at"], row["source_ref"], row["response_sha256"]),
                         ("10", "2026-12-16", "T/1", B))
        self.assertEqual(self.revisions(), 2)                       # the earlier version is kept
        self.assertEqual(self.kinds(), ["OBSERVATION_METADATA"])     # not a correction
        detail = json.loads(self.store.db.execute("SELECT detail_json FROM changes").fetchone()[0])
        self.assertEqual(detail["period"], "2026-11")
        self.assertEqual({entry["field"]: (entry["before"], entry["after"]) for entry in detail["changed"]},
                         {"published_at": (None, "2026-12-16"), "source_ref": (None, "T/1")})

    def test_period_or_document_correction_with_the_same_number(self) -> None:
        self.put(obs(ref="T/1"), "2026-12-15T10:00:00Z")
        self.assertEqual(self.put(obs(ref="T/1", end="2026-11-29"), "2026-12-16T10:00:00Z"), "METADATA")
        self.assertEqual(self.put(obs(ref="T/2", end="2026-11-29"), "2026-12-17T10:00:00Z"), "METADATA")
        row = self.current()
        self.assertEqual((row["period_end"], row["source_ref"]), ("2026-11-29", "T/2"))
        self.assertEqual(self.kinds(), ["OBSERVATION_METADATA", "OBSERVATION_METADATA"])

    def test_nothing_new_stays_unchanged(self) -> None:
        self.put(obs(published="2026-12-16", ref="T/1"), "2026-12-15T10:00:00Z")
        self.assertEqual(self.put(obs(sha=B, published="2026-12-16", ref="T/1"), "2026-12-16T10:00:00Z"), "UNCHANGED")
        self.assertEqual(self.put(obs(sha=C), "2026-12-17T10:00:00Z"), "UNCHANGED")             # source dropped them
        self.assertEqual(self.put(obs(sha=C, published="2026-12-20", ref="T/1"), "2026-12-18T10:00:00Z"), "UNCHANGED")
        row = self.current()
        self.assertEqual((row["published_at"], row["source_ref"], row["response_sha256"]), ("2026-12-16", "T/1", A))
        self.assertEqual((self.revisions(), self.kinds()), (1, []))

    def test_flag_only_and_other_number_are_revisions(self) -> None:
        self.put(obs(flag="p"), "2026-12-15T10:00:00Z")
        self.assertEqual(self.put(obs(), "2026-12-16T10:00:00Z"), "REVISED")
        self.assertEqual(self.put(obs("11"), "2026-12-17T10:00:00Z"), "REVISED")
        self.assertEqual(self.kinds(), ["OBSERVATION_REVISED", "OBSERVATION_REVISED"])

    def test_first_seen_stays_the_earliest(self) -> None:
        self.put(obs(), "2026-12-15T10:00:00Z")
        self.put(obs(sha=B, ref="T/1"), "2026-12-17T10:00:00Z")
        self.store.close()
        api = Api(self.path, {NbpGoldPrice.source_id: NbpGoldPrice()}, now=lambda: datetime(2026, 12, 17, 20, 0, tzinfo=timezone.utc))
        status, body = api.get(PREFIX + "/economy/observations", {"id": SERIES})
        self.assertEqual(status, 200)
        (item,) = body["data"]["observations"]
        self.assertEqual((item["source_ref"], item["published_at_status"]), ("T/1", "NOT_PROVIDED_BY_SOURCE"))
        self.assertEqual(item["first_seen_by_gi_at"], "2026-12-15T10:00:00Z")

    def test_publication_date_reaches_the_api(self) -> None:
        self.put(obs(), "2026-12-15T10:00:00Z")
        self.put(obs(sha=B, published="2026-12-16"), "2026-12-17T10:00:00Z")
        self.store.close()
        api = Api(self.path, {NbpGoldPrice.source_id: NbpGoldPrice()}, now=lambda: datetime(2026, 12, 17, 20, 0, tzinfo=timezone.utc))
        _status, body = api.get(PREFIX + "/economy/observations", {"id": SERIES})
        (item,) = body["data"]["observations"]
        self.assertEqual((item["published_at"], item["published_at_status"]), ("2026-12-16", "FROM_SOURCE"))


class Edition(brief_base.Base):
    """The filled-in metadata inside the edition window is neither a correction nor a new reading."""

    def setUp(self) -> None:
        super().setUp()
        self.store.put_series(gold_series(), now="2026-12-01T00:00:00Z", parser_version="1", rights_ref="fixture")
        self.store.put_observation(obs(), run_id="fixture", now="2026-12-10T10:00:00Z")
        self.store.add_change(now="2026-12-10T10:00:00Z", run_id="fixture", source_id="nbp-gold-price", kind="OBSERVATION_NEW",
                              entity_kind="series", entity_id=SERIES, record_type=None, title=None,
                              detail={"period_start": "2026-11-01", "value": "10"})
        self.store.put_observation(obs(sha=B, published="2026-12-16", ref="T/1"), run_id="fixture", now="2026-12-17T10:00:00Z")
        self.store.db.commit()

    def test_not_a_correction_in_the_package(self) -> None:
        package = self.brief()
        self.assertEqual([item for item in package["corrections_since_previous_edition"] if SERIES in json.dumps(item)], [])
        self.assertEqual([item for item in package["indicators"] if item["series_id"] == SERIES], [])   # nothing new to show

    def test_bulk_metadata_does_not_use_up_the_series_cap(self) -> None:
        other = "nbp:A:EUR"
        self.store.put_series(Series(other, "nbp-rates", "A/EUR", "NBP: kurs EUR", "PLN", "D", "PL", "REFERENCE_RATE_MID",
                                     "https://api.nbp.pl/", metadata={"dashboard": 1}),
                              now="2026-12-01T00:00:00Z", parser_version="1", rights_ref="fixture")
        self.store.put_observation(Observation(other, "2026-12-17", "2026-12-17", "2026-12-17", "4.21", A), run_id="fixture",
                                   now="2026-12-17T09:00:00Z")
        self.store.add_change(now="2026-12-17T09:00:00Z", run_id="fixture", source_id="nbp-rates", kind="OBSERVATION_NEW",
                              entity_kind="series", entity_id=other, record_type=None, title=None,
                              detail={"period_start": "2026-12-17", "value": "4.21"})
        self.store.put_observation(obs(sha=C, published="2026-12-16", ref="T/2"), run_id="fixture", now="2026-12-17T11:00:00Z")
        self.store.db.commit()
        with mock.patch.object(briefing, "CHANGES_LIMIT", 1):
            package = self.brief()
        self.assertEqual([item["series_id"] for item in package["indicators"]], [other])

    def test_not_a_reading_in_the_edition_plan(self) -> None:
        since, until = brief_base.SINCE, brief_base.UNTIL
        plan = newsroom.classify(self.store, {}, since=since, until=until, now=datetime(2026, 12, 17, 19, 0, tzinfo=timezone.utc))
        for lane in ("STAT_REVISION", "STAT_RELEASE", "STAT_BACKFILL"):
            self.assertEqual([item for item in plan[lane] if item.get("series_id") == SERIES], [], lane)


FEED = "https://api.example.gov.pl/zloto"


class Feed(SourceAdapter):
    source_id = "nbp-gold-price"
    title = "Test"
    allowed_hosts = ("api.example.gov.pl",)
    rights = Rights(ref="test", attribution="test", terms_url="https://example.gov.pl/", public_projection="ALLOW")
    schedule = SchedulePolicy(interval_seconds=1800, freshness_seconds=86400)
    limits = Limits(minimum_interval_seconds=0.0, max_requests_per_run=1)

    def run(self, ctx: RunContext) -> None:
        data, response = ctx.get_json(FEED)
        with ctx.unit():
            ctx.put_series(gold_series())
            ctx.put_observation(obs(data["value"], response.sha256, published=data.get("published"), ref=data.get("ref")))


class RunStatus(review.StoreCase):
    def test_metadata_only_run_is_not_no_change(self) -> None:
        self.source.on(r"/zloto", review.reply({"value": "10"}), review.reply({"value": "10", "published": "2026-12-16", "ref": "T/1"}))
        self.assertEqual(self.run_adapter(Feed()).status, "OK")
        self.clock.advance(3600)
        result = self.run_adapter(Feed())
        self.assertEqual(result.status, "OK")
        self.assertIn("observations_metadata_updated", self.notes(Feed.source_id))


if __name__ == "__main__":
    unittest.main()
