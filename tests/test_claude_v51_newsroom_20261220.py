"""Audyt V51 G5c: plan wydania (gi_sources/newsroom.py) — GI-056…062.

Bez sieci: magazyn tymczasowy (TEST_FIXTURE), źródła-fixture z kompletem dowodów, kontrolowany zegar.
python -m unittest tests.test_claude_v51_newsroom_20261220 -v"""
from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path

from gi_sources import newsroom
from gi_sources.adapter import Rights, SchedulePolicy, SourceAdapter
from gi_sources.api import PREFIX, Api
from gi_sources.store import Link, Record, Series, SourceStore

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

EDITION = date(2026, 12, 17)
SINCE, UNTIL = newsroom.edition_window(EDITION)               # (16 XII 19:45Z, 17 XII 19:45Z]
NOW = datetime(2026, 12, 17, 19, 54, tzinfo=timezone.utc)
GOOD = "a" * 64


def source(source_id: str, host: str | None = None, projection: str = "ALLOW") -> SourceAdapter:
    return type("Fixture", (SourceAdapter,), {
        "source_id": source_id, "title": source_id, "homepage": "https://%s/" % (host or source_id + ".gov.pl"),
        "allowed_hosts": (host or source_id + ".gov.pl",),
        "rights": Rights("fixture", "Źródło " + source_id, "https://%s.gov.pl/terms" % source_id, projection),
        "schedule": SchedulePolicy(interval_seconds=900, freshness_seconds=6 * 3600)})()


class Base(unittest.TestCase):
    SOURCES = ("src-a",)

    def setUp(self) -> None:
        directory = Path(tempfile.mkdtemp(prefix="gi-v51-newsroom-"))
        self.addCleanup(shutil.rmtree, directory, True)
        self.path = directory / "store.sqlite3"
        self.store = SourceStore(self.path, data_nature="TEST_FIXTURE")
        self.addCleanup(self.store.close)
        self.adapters = {source_id: source(source_id) for source_id in self.SOURCES}
        for source_id in self.SOURCES:
            self.ready(source_id)

    def ready(self, source_id: str, *, fresh: bool = True, sha: str = GOOD) -> None:
        self.store.ensure_source(source_id, 900)
        self.store.update_state_after_run(source_id, status="OK", now="2026-12-17T19:30:00Z" if fresh else "2026-12-16T01:00:00Z",
                                          success=True, changed=True, next_due_at="2026-12-17T19:45:00Z", backoff_until=None)
        self.receipt(source_id, sha)

    def receipt(self, source_id: str, sha: str, at: str = "2026-12-17T08:00:00Z") -> None:
        self.store.record_fetch(run_id="fixture", source_id=source_id, url="https://%s.gov.pl/feed" % source_id, requested_at=at,
                                attempt=1, status=200, outcome="OK", byte_length=1, elapsed_ms=1, response_sha256=sha,
                                etag=None, last_modified=None)

    def first_import_done(self, source_id: str, at: str = "2026-12-01T10:00:00Z") -> None:
        run = "first-" + source_id
        self.store.start_run(run_id=run, source_id=source_id, trigger="schedule", correlation_id="c", now=at, app_version="t",
                             parser_version="1")
        self.store.finish_run(run, now=at, status="OK", duration_ms=1, counters={}, error_code=None, error_detail=None, notes={})

    def press(self, canonical_id: str, source_id: str = "src-a", *, occurred: str = "2026-12-17T09:00:00Z", sha: str = GOOD,
              title: str | None = None, published: str | None = None, record_type: str = "press_release") -> Record:
        return Record(canonical_id, record_type, source_id, canonical_id.rsplit(":", 1)[1], {"institution": source_id}, sha,
                      title=title or "Komunikat " + canonical_id, occurred_at=occurred, published_at=published,
                      document_url="https://%s.gov.pl/%s" % (source_id, canonical_id.rsplit(":", 1)[1]), status="komunikat")

    def put(self, record: Record, at: str = "2026-12-17T10:00:00Z") -> None:
        self.store.put_record(record, run_id="fixture", now=at, parser_version="1", rights_ref="fixture")

    def feed(self) -> dict:
        return newsroom.build_feed(self.store, self.adapters, edition=EDITION, now=NOW)

    def event(self, feed: dict, canonical_id: str) -> dict:
        found = [e for e in feed["events"] if e["canonical_id"] == canonical_id]
        self.assertEqual(len(found), 1, canonical_id)
        return found[0]


def item(**overrides) -> dict:
    base = {"official_url": "https://src-a.gov.pl/1", "detected_at": "2026-12-17T10:00:00Z", "validation_status": "VALID",
            "evidence": {"response_sha256": GOOD, "receipt": True}}
    base.update(overrides)
    return base


class DirectVerify(unittest.TestCase):
    """GI-056/057/058 na samej funkcji verify — żaden niepełny dowód nie daje VERIFIED."""

    def setUp(self) -> None:
        self.adapter = source("src-a")
        self.state = {"last_success_at": "2026-12-17T19:30:00Z", "last_status": "OK"}

    def status(self, entry: dict) -> str:
        return newsroom.verify(entry, self.adapter, self.state, NOW, UNTIL, 0)["status"]

    def test_full_evidence_is_verified(self) -> None:
        self.assertEqual(self.status(item()), "VERIFIED_OFFICIAL_SOURCE")

    def test_validation_must_be_valid(self) -> None:
        for value in ("PARTIAL", "INVALID", "", None, "valid"):
            with self.subTest(value=value):
                self.assertEqual(self.status(item(validation_status=value)), "NEEDS_CHECK")
        entry = item()
        del entry["validation_status"]
        result = newsroom.verify(entry, self.adapter, self.state, NOW, UNTIL, 0)
        self.assertEqual((result["status"], result["missing"]), ("NEEDS_CHECK", ["validation_valid"]))

    def test_digest_shape_and_receipt(self) -> None:
        for value in ("abc", "a" * 63, "a" * 65, "g" * 64, "A" * 64, " " + "a" * 63, None, 64):
            with self.subTest(value=value):
                self.assertEqual(self.status(item(evidence={"response_sha256": value, "receipt": True})), "NEEDS_CHECK")
        self.assertEqual(self.status(item(evidence={"response_sha256": GOOD})), "NEEDS_CHECK")            # brak powiązania
        self.assertEqual(self.status(item(evidence={"response_sha256": GOOD, "receipt": False})), "NEEDS_CHECK")
        self.assertEqual(self.status(item(evidence={"response_sha256": GOOD, "receipt": "yes"})), "NEEDS_CHECK")

    def test_detection_time(self) -> None:
        for value in (None, "", "2026-02-30T10:00:00Z", "2026-12-17T25:00:00Z", "2026-12-17", "2026-12-17T10:00:00+00:00",
                      "٢٠٢٦-12-17T10:00:00Z", "2026-12-17T19:45:01Z"):
            with self.subTest(value=value):
                self.assertEqual(self.status(item(detected_at=value)), "NEEDS_CHECK")
        entry = item()
        del entry["detected_at"]
        self.assertEqual(self.status(entry), "NEEDS_CHECK")
        self.assertEqual(self.status(item(detected_at=UNTIL)), "VERIFIED_OFFICIAL_SOURCE")              # granica włącznie


class ValidationThroughTheFeed(Base):
    """GI-056 przez classify/build_feed i odbiorcę (przegląd portalu)."""

    def test_partial_record_is_never_verified(self) -> None:
        self.put(self.press("p:src-a:1"))
        self.put(self.press("p:src-a:2"))
        self.store.db.execute("UPDATE records SET validation_status='PARTIAL' WHERE canonical_id='p:src-a:2'")
        feed = self.feed()
        self.assertEqual(self.event(feed, "p:src-a:1")["verification"]["status"], "VERIFIED_OFFICIAL_SOURCE")
        partial = self.event(feed, "p:src-a:2")["verification"]
        self.assertEqual((partial["status"], partial["missing"]), ("NEEDS_CHECK", ["validation_valid"]))
        status, body = Api(self.path, self.adapters, now=lambda: NOW).get(PREFIX + "/overview/current", {"date": "2026-12-17"})
        self.assertEqual(status, 200, body)
        shown = str(body["data"])
        self.assertIn("p:src-a:1", shown)
        self.assertNotIn("p:src-a:2", shown)


class DigestBoundToItsReceipt(Base):
    """GI-057: skrót musi pochodzić z pokwitowania tego samego źródła."""

    SOURCES = ("src-a", "src-b")

    def test_only_the_bound_digest_passes(self) -> None:
        other = "b" * 64
        self.receipt("src-b", other)                                       # dobry skrót, ale pokwitowanie innego źródła
        self.put(self.press("p:src-a:1"))
        self.put(self.press("p:src-a:2", sha=other))
        self.put(self.press("p:src-a:3", sha="c" * 64))                    # poprawny kształt, brak pokwitowania
        self.receipt("src-a", "d" * 64, at="2026-12-17T20:00:00Z")          # pokwitowanie dopiero po zamknięciu
        self.put(self.press("p:src-a:4", sha="d" * 64))
        feed = self.feed()
        statuses = {cid: self.event(feed, cid)["verification"]["status"] for cid in ("p:src-a:1", "p:src-a:2", "p:src-a:3", "p:src-a:4")}
        self.assertEqual(statuses, {"p:src-a:1": "VERIFIED_OFFICIAL_SOURCE", "p:src-a:2": "NEEDS_CHECK",
                                    "p:src-a:3": "NEEDS_CHECK", "p:src-a:4": "NEEDS_CHECK"})
        self.assertEqual(self.event(feed, "p:src-a:2")["evidence"]["receipt"], False)       # wynik audytowalny w JSON


class BoundaryBelongsToOneEdition(Base):
    """GI-058: zmiana dokładnie o cutoffie jest w wydaniu, które się wtedy zamyka, i tylko w nim."""

    def test_exact_cutoff(self) -> None:
        self.put(self.press("p:src-a:1", occurred="2026-12-17T19:00:00Z"), at=UNTIL)
        this = newsroom.classify(self.store, self.adapters, since=SINCE, until=UNTIL, now=NOW)
        next_since, next_until = newsroom.edition_window(date(2026, 12, 18))
        following = newsroom.classify(self.store, self.adapters, since=next_since, until=next_until, now=NOW)
        self.assertEqual([e["canonical_id"] for e in this["EVENT"]], ["p:src-a:1"])
        self.assertEqual(following["EVENT"] + following["AFTER_CUTOFF"], [])


class StatisticRevisions(Base):
    """GI-059: rewizje różnych okresów i kolejne rewizje jednego okresu zostają (pozycja na serię, wszystkie rewizje w niej)."""

    def test_every_revision_is_accounted(self) -> None:
        for series_id in ("s:1", "s:2"):
            self.store.put_series(Series(series_id, "src-a", series_id, "Seria " + series_id, "%", "M", "PL", "LEVEL",
                                         "https://src-a.gov.pl/" + series_id), now="2026-12-01T10:00:00Z", parser_version="1",
                                  rights_ref="fixture")
        revisions = [("s:1", "2026-09", "1", "2"), ("s:1", "2026-10", "3", "4"), ("s:1", "2026-10", "4", "5"), ("s:2", "2026-09", "7", "8")]
        for n, (series_id, period, before, after) in enumerate(revisions):
            self.store.add_change(now="2026-12-17T1%d:00:00Z" % n, run_id="fixture", source_id="src-a", kind="OBSERVATION_REVISED",
                                  entity_kind="series", entity_id=series_id, record_type=None, title=None,
                                  detail={"period": period, "before": before, "after": after, "revision": n + 2})
        found = newsroom.classify(self.store, self.adapters, since=SINCE, until=UNTIL, now=NOW)["STAT_REVISION"]
        rows = [(e["series_id"], r["period"], r["after"]) for e in found for r in e.get("revisions", [e])]
        self.assertEqual(rows, [("s:1", "2026-09", "2"), ("s:1", "2026-10", "4"), ("s:1", "2026-10", "5"), ("s:2", "2026-09", "8")])
        ids = [row[0] for row in self.store.db.execute("SELECT change_id FROM changes WHERE kind='OBSERVATION_REVISED' ORDER BY change_id")]
        self.assertEqual(sorted(r["change_id"] for e in found for r in e["revisions"]), ids)          # każda zmiana rozliczona
        self.assertEqual([(e["series_id"], e["revisions_count"]) for e in found], [("s:1", 3), ("s:2", 1)])
        self.assertEqual((found[0]["period"], found[0]["before"], found[0]["after"]), ("2026-09", "1", "2"))   # pola jak dotąd
        import gi_editorial_handoff                                                                   # pakiet podaje liczbę rewizji
        self.assertEqual(gi_editorial_handoff.pick(found[0], gi_editorial_handoff.STAT_KEYS)["revisions_count"], 3)


class WindowBeforeDeduplication(Base):
    """GI-060: późniejsza zmiana tego samego rodzaju po cutoffie nie znika za wcześniejszą."""

    def test_later_change_is_deferred_not_lost(self) -> None:
        self.first_import_done("src-a")
        self.put(self.press("p:src-a:1"), at="2026-12-15T10:00:00Z")
        for n, at in enumerate(("2026-12-17T10:00:00Z", "2026-12-17T11:00:00Z", "2026-12-17T20:00:00Z")):
            self.put(self.press("p:src-a:1", title="Komunikat wersja %d" % n), at=at)
        this = newsroom.classify(self.store, self.adapters, since=SINCE, until=UNTIL, now=NOW)
        self.assertEqual(len(this["EVENT_UPDATE"]), 1)                                   # dwie korekty w oknie: jedna pozycja
        self.assertEqual([(e["entity_id"], e["change_kind"]) for e in this["AFTER_CUTOFF"]], [("p:src-a:1", "REVISED")])
        next_since, next_until = newsroom.edition_window(date(2026, 12, 18))
        following = newsroom.classify(self.store, self.adapters, since=next_since, until=next_until,
                                      now=datetime(2026, 12, 18, 19, 54, tzinfo=timezone.utc))
        self.assertEqual([(e["canonical_id"], e["detected_at"]) for e in following["EVENT_UPDATE"]], [("p:src-a:1", "2026-12-17T20:00:00Z")])
        deferred = this["AFTER_CUTOFF"][0]["change_id"]
        self.assertEqual(following["EVENT_UPDATE"][0]["change_id"], deferred)          # ta sama zmiana, jedno wydanie


class EventTimeHasAnUpperBound(Base):
    """GI-061: zdarzenie w oknie, opóźnione, stare, przyszłe, na granicy i pierwszy import — każde w swojej kategorii."""

    SOURCES = ("src-a", "src-new")

    def test_categories(self) -> None:
        self.first_import_done("src-a")
        cases = {"w-oknie": "2026-12-17T09:00:00Z", "opoznione-2-dni": "2026-12-15T09:00:00Z", "stare-9-dni": "2026-12-08T09:00:00Z",
                 "przyszle": "2026-12-20T09:00:00Z", "na-granicy": UNTIL, "tuz-po-granicy": "2026-12-17T19:45:01Z"}
        for name, occurred in cases.items():
            self.put(self.press("p:src-a:" + name, occurred=occurred))
        # akt podpisany wcześniej, z datą ogłoszenia po zamknięciu: nie wydarzenie, rozliczony z powodem
        self.put(Record("eli:src-a:akt", "legal_act", "src-a", "akt", {"display_address": "Dz.U. 2026 poz. 1"}, GOOD,
                        title="Ustawa", occurred_at="2026-12-10", published_at="2026-12-21",
                        document_url="https://src-a.gov.pl/akt"))
        self.put(self.press("p:src-new:import", source_id="src-new", occurred="2026-12-15T09:00:00Z"))      # pierwszy import
        found = newsroom.classify(self.store, self.adapters, since=SINCE, until=UNTIL, now=NOW)
        where = {}
        for category, entries in found.items():
            for entry in entries:
                where[entry.get("canonical_id") or entry.get("entity_id")] = category
        self.assertEqual(where["p:src-a:w-oknie"], "EVENT")
        self.assertEqual(where["p:src-a:opoznione-2-dni"], "EVENT")                      # #84: późne wykrycie zostaje
        self.assertEqual(where["p:src-a:stare-9-dni"], "BACKFILL")
        self.assertEqual(where["p:src-a:przyszle"], "AHEAD")
        self.assertEqual(where["p:src-a:na-granicy"], "EVENT")
        self.assertEqual(where["p:src-a:tuz-po-granicy"], "AHEAD")
        self.assertEqual(where["eli:src-a:akt"], "BACKFILL")
        self.assertEqual(where["p:src-new:import"], "BACKFILL")
        self.assertNotIn("p:src-a:przyszle", [e["canonical_id"] for e in found["EVENT"] + found["EVENT_UPDATE"]])

    def test_act_signed_in_the_future_stays_on_the_list_with_a_warning(self) -> None:
        # DU/2026/1760 z 23 XII 2026: źródło podało podpisanie 2027-12-17, a pakiet wypisał akt jak zwykły termin
        import gi_editorial_handoff as handoff
        self.first_import_done("src-a")
        self.put(self.press("p:src-a:przyszle", occurred="2026-12-20T09:00:00Z"))
        self.put(Record("eli:src-a:rok", "legal_act", "src-a", "rok", {"display_address": "Dz.U. 2026 poz. 2"}, GOOD,
                        title="Rozporządzenie z dnia 15 grudnia 2026 r.", occurred_at="2027-12-15", published_at="2027-12-17",
                        document_url="https://src-a.gov.pl/rok"))
        package = handoff.build(self.feed(), {"src-a": {"public": True, "attribution": "Fixture"}})
        self.assertEqual([(a["canonical_id"], "date_note" in a) for a in package["dates_ahead"]],
                         [("p:src-a:przyszle", False), ("eli:src-a:rok", True)])
        self.assertEqual([line for line in handoff.render(package).splitlines() if line.startswith("- 202")],
                         ["- 2027-12-15: Rozporządzenie z dnia 15 grudnia 2026 r. (**data podpisania ze źródła jest w przyszłości — "
                          "błąd do sprawdzenia, nie termin**)", "- 2026-12-20T09:00:00Z: Komunikat p:src-a:przyszle"])
        package["dates_ahead"] = package["dates_ahead"][:1] * 42 + package["dates_ahead"][1:]      # limit 30 wierszy: ostrzeżenie zostaje
        self.assertIn("błąd do sprawdzenia, nie termin", handoff.render(package))


class IndependentConfirmation(Base):
    """GI-062: CROSS_SOURCE tylko od niezależnego, sprawdzonego rekordu znanego na cutoff."""

    SOURCES = ("src-a", "src-b", "src-c", "src-d", "src-e", "src-f", "src-g")

    def setUp(self) -> None:
        super().setUp()
        self.adapters["src-f"] = source("src-f", host="src-a.gov.pl")          # ta sama proweniencja (te same hosty)
        self.ready("src-d", fresh=False)
        self.put(self.press("p:src-a:1"))
        others = {"src-b": "relacja-bez-potwierdzenia", "src-c": "partial", "src-d": "przeterminowany", "src-f": "to-samo-pochodzenie",
                  "src-g": "niezalezny"}
        for source_id, name in others.items():
            self.put(self.press("p:%s:%s" % (source_id, name), source_id=source_id), at="2026-12-16T10:00:00Z")
        self.put(self.press("p:src-e:po-cutoffie", source_id="src-e"), at="2026-12-17T20:00:00Z")
        self.store.db.execute("UPDATE records SET validation_status='PARTIAL' WHERE canonical_id='p:src-c:partial'")
        links = [("p:src-b:relacja-bez-potwierdzenia", "PART_OF_PROCESS")] + [
            (cid, "SAME_EVENT_AS") for cid in ("p:src-c:partial", "p:src-d:przeterminowany", "p:src-e:po-cutoffie",
                                               "p:src-f:to-samo-pochodzenie")]
        for other, relation in links:
            self.store.put_link(Link("p:src-a:1", relation, other, {"rule": "fixture"}, status="CANDIDATE_BY_PROXIMITY"),
                                source_id="fixture", now="2026-12-17T10:30:00Z")

    def test_none_of_the_weak_links_confirms(self) -> None:
        verification = self.event(self.feed(), "p:src-a:1")["verification"]
        self.assertEqual((verification["status"], verification["confirmations"]), ("VERIFIED_OFFICIAL_SOURCE", 0))

    def test_only_the_complete_independent_version_confirms(self) -> None:
        self.store.put_link(Link("p:src-a:1", "SAME_EVENT_AS", "p:src-g:niezalezny", {"rule": "fixture"}, status="CANDIDATE_BY_PROXIMITY"),
                            source_id="fixture", now="2026-12-17T10:30:00Z")
        verification = self.event(self.feed(), "p:src-a:1")["verification"]
        self.assertEqual((verification["status"], verification["confirmations"]), ("VERIFIED_CROSS_SOURCE", 1))


if __name__ == "__main__":
    unittest.main()
