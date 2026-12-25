"""V51 R48-01 (dane): odwołana prognoza NOAA dostaje stan WATCH_CANCELLED jako nowa wersja tego samego komunikatu.

Na 4f58900 odwołanie zostawało tylko w notatkach przebiegu, a rekord prognozy miał status WATCH bez końca: ani API, ani
eksport nie odróżniały prognozy odwołanej od obowiązującej. Wymaganie portalu (wariant b): ten sam canonical_id, stan
WATCH_CANCELLED, tytuł z dopiskiem „— odwołana”, wcześniejsze wersje w historii; tylko gdy „Cancel Serial Number” wskazuje
prognozę z magazynu albo z tej samej odpowiedzi. Dane TEST_FIXTURE, bez sieci.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_claude_noaa_correction_cancel_20261219 import FEED, SOURCE, cancel, watch  # noqa: E402
from test_claude_review_sources_20261218 import StoreCase, reply  # noqa: E402

from gi_sources.adapters.noaa_space_weather import NoaaSpaceWeather  # noqa: E402

ID = "noaa:swpc:WATA20:1143"
ISSUED, CORRECTED, CANCEL = watch(1143, 3.0, "G1"), watch(1143, 2.9, "G2", corrected=True), cancel(1144, 1.0, 1143)


class CancelledWatch(StoreCase):
    def read(self, *rows: dict):
        self.source.on(FEED, reply(list(rows)))
        result = self.run_adapter(NoaaSpaceWeather())
        self.assertEqual(result.counters["rejected"], 0)
        self.clock.advance(1800)
        return result

    def state(self, identifier: str = ID) -> tuple:
        record = self.store.record(identifier)
        return record["status"], record["title"], record["revision"]

    def test_a_cancellation_is_a_new_version_and_the_history_stays(self) -> None:
        self.read(ISSUED)
        self.read(CORRECTED, ISSUED)
        self.assertEqual(self.read(CANCEL, CORRECTED, ISSUED).counters["records_revised"], 1)
        self.assertEqual(self.state(), ("WATCH_CANCELLED", "Prognoza burzy geomagnetycznej G2 — odwołana", 3))
        record = self.store.record(ID)
        self.assertEqual(record["payload"], {"code": "WATA20", "serial": "1143", "scale": "G2", "cancelled_by": "1144",
                                             "cancelled_at": "2026-11-25T07:00:00Z"})
        self.assertEqual(record["published_at"], "2026-11-25T05:06:00Z")          # the bulletin's own date does not move
        self.assertEqual([(v["revision"], v["status"], v["title"]) for v in sorted(self.store.record_history(ID), key=lambda v: v["revision"])],
                         [(1, "WATCH", "Prognoza burzy geomagnetycznej G1"), (2, "WATCH", "Prognoza burzy geomagnetycznej G2"),
                          (3, "WATCH_CANCELLED", "Prognoza burzy geomagnetycznej G2 — odwołana")])

    def test_reading_the_same_feed_again_adds_no_version(self) -> None:
        self.read(CANCEL, ISSUED)
        for _ in range(3):
            result = self.read(CANCEL, ISSUED)
            self.assertEqual((result.status, result.counters["records_revised"]), ("OK_NO_CHANGE", 0))
        self.assertEqual(self.state(), ("WATCH_CANCELLED", "Prognoza burzy geomagnetycznej G1 — odwołana", 1))

    def test_the_watch_may_already_be_gone_from_the_feed(self) -> None:
        self.read(ISSUED)
        self.read(CANCEL)
        self.assertEqual(self.state()[::2], ("WATCH_CANCELLED", 2))
        self.read(CANCEL)
        self.read(watch(1145, 0.5))
        self.assertEqual(self.state()[::2], ("WATCH_CANCELLED", 2))

    def test_a_feed_without_the_cancellation_does_not_bring_the_watch_back(self) -> None:
        self.read(CANCEL, ISSUED)
        self.assertEqual(self.read(ISSUED).counters["records_revised"], 0)
        self.assertEqual(self.read(cancel(1146, 0.5, 1143), ISSUED).counters["records_revised"], 0)   # the first one settles it
        self.assertEqual(self.state()[::2], ("WATCH_CANCELLED", 1))

    def test_of_two_cancellations_in_one_answer_the_earlier_counts(self) -> None:
        self.read(cancel(1146, 0.5, 1143), CANCEL, ISSUED)
        self.assertEqual(self.store.record(ID)["payload"]["cancelled_by"], "1144")

    def test_a_version_issued_after_the_cancellation_is_current_again(self) -> None:
        self.read(CANCEL, ISSUED)
        self.read(watch(1143, 0.5, "G3", corrected=True), CANCEL, ISSUED)
        self.assertEqual(self.state(), ("WATCH", "Prognoza burzy geomagnetycznej G3", 2))

    def test_a_version_issued_after_a_cancellation_can_be_cancelled_too(self) -> None:
        again, second = watch(1143, 0.8, "G3", corrected=True), cancel(1146, 0.5, 1143)
        self.read(second, again, CANCEL, ISSUED)                                   # all in one answer: never shown as current
        self.assertEqual((self.state(), self.store.record(ID)["payload"]["cancelled_by"]),
                         (("WATCH_CANCELLED", "Prognoza burzy geomagnetycznej G3 — odwołana", 1), "1146"))

    def test_the_same_one_reading_after_another(self) -> None:
        again, second = watch(1143, 0.8, "G3", corrected=True), cancel(1146, 0.5, 1143)
        steps = [(CANCEL, ISSUED), (again, CANCEL, ISSUED), (second, again, CANCEL, ISSUED), (second, CANCEL)]
        states = []
        for rows in steps:
            self.read(*rows)
            states.append(self.state()[::2])
        self.assertEqual(states, [("WATCH_CANCELLED", 1), ("WATCH", 2), ("WATCH_CANCELLED", 3), ("WATCH_CANCELLED", 3)])

    def test_a_corrected_cancellation_counts_for_the_watch_it_names_last(self) -> None:
        self.read(cancel(1146, 0.4, 1143), cancel(1146, 0.5, 1145), ISSUED, watch(1145, 2.0))
        self.assertEqual((self.state()[0], self.state("noaa:swpc:WATA20:1145")[0]), ("WATCH_CANCELLED", "WATCH"))

    def test_a_watch_rebuilt_from_the_store_is_the_same_bulletin(self) -> None:
        self.read(ISSUED)
        before = self.store.record(ID)
        cancelled = self.read(CANCEL)                                              # the watch itself is no longer listed
        after = self.store.record(ID)
        kept = ("record_type", "source_id", "source_record_id", "document_url", "api_url", "occurred_at", "published_at", "validation_status")
        self.assertEqual({name: after[name] for name in kept}, {name: before[name] for name in kept})
        self.assertEqual(after["title"], before["title"] + " — odwołana")
        self.assertNotEqual(after["response_sha256"], before["response_sha256"])    # the evidence is the answer with the cancellation
        self.assertTrue(self.store.receipt_bound(SOURCE, after["response_sha256"], self.store.runs(SOURCE, 1)[0]["finished_at"]))
        self.assertEqual(self.read(CANCEL, ISSUED).counters["records_revised"], 0)
        self.assertEqual(cancelled.counters["records_revised"], 1)

    def test_cancellations_found_by_the_new_reader_are_a_reread(self) -> None:
        with mock.patch.object(NoaaSpaceWeather, "parser_version", "noaa-swpc-geomagnetic/1"):
            self.read(ISSUED, watch(1145, 2.0))
        self.read(CANCEL, ISSUED, watch(1145, 2.0))
        self.read(cancel(1146, 0.5, 1145), CANCEL, ISSUED, watch(1145, 2.0))
        reread = {change["entity_id"]: change["detail"]["reread"] for change in self.store.changes(source_id=SOURCE, limit=10)
                  if change["kind"] == "REVISED"}
        self.assertEqual(reread, {ID: True, "noaa:swpc:WATA20:1145": False})       # only the second is NOAA's own change

    def test_no_number_or_an_unknown_number_touches_no_record(self) -> None:
        self.read(ISSUED, watch(1145, 2.0))
        result = self.read(cancel(1146, 1.0, None), cancel(1147, 1.0, 999), ISSUED, watch(1145, 2.0))
        self.assertEqual((result.status, result.counters["records_revised"]), ("OK_NO_CHANGE", 0))
        self.assertEqual((self.state()[0], self.state("noaa:swpc:WATA20:1145")[0]), ("WATCH_SUPERSEDED", "WATCH"))   # by 1145 (GI-154)
        self.assertIsNone(self.store.record("noaa:swpc:WATA20:999"))
        self.assertEqual(self.count("SELECT COUNT(*) FROM records WHERE source_id=?", SOURCE), 2)
        self.assertIn('"cancels": null'.replace(" ", ""), self.store.runs(SOURCE, 1)[0]["notes_json"].replace(" ", ""))


if __name__ == "__main__":
    unittest.main()
