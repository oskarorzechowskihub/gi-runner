"""V51 GI-154 (decyzja właściciela nr 14): prognoza NOAA, którą zastąpiła nowsza, przestaje wyglądać na obowiązującą.

Na 1404d30 stan zmieniało tylko odwołanie („CANCEL WATCH”). Prognoza zastąpiona nowszą zostawała ze stanem WATCH bez końca,
choć nowsza mówi wprost „THIS SUPERSEDES ANY/ALL PRIOR WATCHES IN EFFECT” (wzór w NWS Instruction 10-1101). Teraz dostaje
stan WATCH_SUPERSEDED jako nowa wersja tego samego wpisu, z numerem i chwilą nowszej; wcześniejsze wersje zostają. Prognoza,
której ostatni zapowiadany dzień burzy minął przed nową, wygasła sama i nie zmienia stanu. Dane TEST_FIXTURE, bez sieci.
"""
from __future__ import annotations

import json
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_claude_noaa_correction_cancel_20261219 import FEED, SOURCE, cancel, watch  # noqa: E402
from test_claude_noaa_silne_prognozy_20261225 import strong, walk  # noqa: E402
from test_claude_review_sources_20261218 import StoreCase, reply  # noqa: E402

from gi_sources.adapters.noaa_space_weather import NOTE_LIMIT, NoaaSpaceWeather, last_storm_day  # noqa: E402
from gi_sources.newsroom import build_feed, classify  # noqa: E402
from gi_sources.portal_export import build_export  # noqa: E402
from gi_sources.store import utc_text  # noqa: E402

ID, NEWER = "noaa:swpc:WATA20:1143", "noaa:swpc:WATA20:1145"
LINE = "THIS SUPERSEDES ANY/ALL PRIOR WATCHES IN EFFECT"
REASON = "prognoza zastąpiona nowszą przez NOAA przed zamknięciem wydania"


def days(row: dict, line: str) -> dict:
    """Ten sam komunikat z innym wierszem prognozy po dniach."""
    old = next(text for text in row["message"].split("\r\n") if text.startswith("Nov 25:"))
    return {**row, "message": row["message"].replace(old, line)}


OLDER, LATER = watch(1143, 30.0, "G2"), watch(1145, 2.0, "G1")       # start testu: 25 XI 08:00; burza zapowiadana na 27 XI
SUPERSEDED = ("WATCH_SUPERSEDED", "Prognoza burzy geomagnetycznej G2 — zastąpiona nowszą")


class NoaaCase(StoreCase):
    def setUp(self) -> None:
        super().setUp()
        self.adapters = {SOURCE: NoaaSpaceWeather()}

    def read(self, *rows: dict):
        self.source.on(FEED, reply(list(rows)))
        result = self.run_adapter(self.adapters[SOURCE])
        self.assertEqual(result.counters["rejected"], 0)
        self.clock.advance(1800)
        return result

    def state(self, identifier: str = ID) -> tuple:
        record = self.store.record(identifier)
        return record["status"], record["title"], record["revision"]


class SupersededWatch(NoaaCase):
    def test_a_newer_watch_makes_a_new_version_and_the_history_stays(self) -> None:
        self.read(OLDER)
        self.assertEqual(self.read(LATER, OLDER).counters["records_revised"], 1)
        self.assertEqual(self.state(), (*SUPERSEDED, 2))
        self.assertEqual(self.state(NEWER), ("WATCH", "Prognoza burzy geomagnetycznej G1", 1))
        record = self.store.record(ID)
        self.assertEqual(record["payload"], {"code": "WATA20", "serial": "1143", "scale": "G2", "superseded_by": "WATA20:1145",
                                             "superseded_at": "2026-11-25T06:00:00Z"})
        self.assertEqual(record["published_at"], "2026-11-24T02:00:00Z")          # the bulletin's own date does not move
        self.assertEqual([(v["revision"], v["status"]) for v in sorted(self.store.record_history(ID), key=lambda v: v["revision"])],
                         [(1, "WATCH"), (2, "WATCH_SUPERSEDED")])

    def test_the_state_stays_whatever_the_feed_still_lists(self) -> None:
        self.read(LATER, OLDER)
        for rows in ([LATER, OLDER], [OLDER], [LATER], [watch(1146, 0.5), LATER, OLDER], []):
            with self.subTest(rows=len(rows)):
                self.read(*rows)
                self.assertEqual(self.state(), (*SUPERSEDED, 1))
        self.assertEqual(self.store.record(ID)["payload"]["superseded_by"], "WATA20:1145")       # the first newer one settles it

    def test_a_watch_that_ran_out_before_the_newer_one_is_left_alone(self) -> None:
        for day, expected in (("Nov 24:  G2 (Moderate)   Nov 25:  None (Below G1)", "WATCH"),
                              ("Nov 24:  G2 (Moderate)   Nov 25:  G1 (Minor)", "WATCH_SUPERSEDED")):
            with self.subTest(day=day):
                self.setUp()
                self.read(LATER, days(OLDER, day))
                self.assertEqual(self.state()[0], expected)

    def test_without_noaas_own_words_nothing_changes(self) -> None:
        silent = {**LATER, "message": LATER["message"].replace(LINE, "")}
        self.read(silent, OLDER)
        self.assertEqual(self.state()[0], "WATCH")
        self.read(LATER, days(OLDER, "to be determined"), days(watch(1142, 40.0), "Foo 27:  G1 (Minor)"))
        self.assertEqual((self.state()[0], self.state("noaa:swpc:WATA20:1142")[0]), ("WATCH", "WATCH"))

    def test_an_upgrade_under_another_code_replaces_it_too(self) -> None:
        self.read(strong(watch(90, 2.0), "WATA50", "G3", "A50F"), OLDER)
        self.assertEqual((self.state()[0], self.store.record(ID)["payload"]["superseded_by"]), ("WATCH_SUPERSEDED", "WATA50:90"))
        self.assertEqual(self.state("noaa:swpc:WATA50:90")[0], "WATCH")

    def test_a_cancellation_says_more_and_goes_first(self) -> None:
        gone = cancel(1144, 2.01, 1143)                                            # NOAA cancels, then issues the next one
        steps = {"together": [(LATER, gone, OLDER)], "cancelled first": [(gone, OLDER), (LATER, gone, OLDER)],
                 "superseded first": [(LATER, OLDER), (LATER, gone, OLDER), (LATER, OLDER)],
                 "watch gone from the feed": [(LATER, OLDER), (LATER, gone)]}
        for name, readings in steps.items():
            with self.subTest(name):
                self.setUp()
                for rows in readings:
                    self.read(*rows)
                self.assertEqual(self.state()[:2], ("WATCH_CANCELLED", "Prognoza burzy geomagnetycznej G2 — odwołana"))
                self.assertNotIn("superseded_by", self.store.record(ID)["payload"])

    def test_a_version_issued_after_the_newer_watch_is_current_again(self) -> None:
        self.read(LATER, OLDER)
        self.read(watch(1143, 1.0, "G3", corrected=True), LATER, OLDER)
        self.assertEqual(self.state(), ("WATCH", "Prognoza burzy geomagnetycznej G3", 2))
        self.assertEqual(self.state(NEWER)[0], "WATCH")                            # a correction counts from its first version

    def test_a_late_correction_of_an_older_watch_never_hides_a_stronger_one(self) -> None:
        stronger, corrected = strong(watch(90, 2.0), "WATA50", "G3", "A50F"), watch(1143, 1.9, "G1", corrected=True)
        for readings in ([[stronger, OLDER], [corrected, stronger, OLDER], [stronger, OLDER], [corrected, stronger]],
                         [[corrected, stronger, OLDER]], [[stronger, OLDER], [corrected, stronger]]):
            self.setUp()
            for number, rows in enumerate(readings):
                with self.subTest(readings=len(readings), number=number):
                    self.read(*rows)
                    self.assertEqual(self.state("noaa:swpc:WATA50:90")[0], "WATCH")
                    self.assertEqual(self.state()[0], "WATCH" if corrected in rows else "WATCH_SUPERSEDED")

    def test_a_correction_without_its_first_version_replaces_nothing(self) -> None:
        # The store keeps only the correction when both versions come in one answer, so once the feed drops the first one
        # its moment is unknown: read as a new watch it would hide the stronger one issued before the correction.
        stronger, corrected = strong(watch(90, 2.0), "WATA50", "G3", "A50F"), watch(1143, 1.9, "G1", corrected=True)
        for readings in ([[corrected, stronger, OLDER], [corrected, stronger], [corrected, stronger]], [[corrected, stronger]]):
            self.setUp()
            for number, rows in enumerate(readings):
                with self.subTest(readings=len(readings), number=number):
                    self.read(*rows)
                    self.assertEqual((self.state("noaa:swpc:WATA50:90")[0], self.state()[0]), ("WATCH", "WATCH"))

    def test_a_corrected_newer_watch_replaces_the_older_one_from_its_first_version(self) -> None:
        for readings in ([[watch(1145, 1.9, "G1", corrected=True), LATER, OLDER]],
                         [[LATER, OLDER], [watch(1145, 1.9, "G1", corrected=True), LATER, OLDER]]):
            with self.subTest(readings=len(readings)):
                self.setUp()
                for rows in readings:
                    self.read(*rows)
                self.assertEqual((self.state()[0], self.store.record(ID)["payload"]["superseded_at"]),
                                 ("WATCH_SUPERSEDED", "2026-11-25T06:00:00Z"))

    def test_the_first_of_several_newer_watches_is_named(self) -> None:
        self.read(watch(1147, 0.5), OLDER, watch(1146, 1.0), LATER)
        self.assertEqual(self.store.record(ID)["payload"]["superseded_by"], "WATA20:1145")
        self.assertEqual(self.store.record(NEWER)["payload"]["superseded_by"], "WATA20:1146")

    def test_a_changed_template_is_noted_in_the_run(self) -> None:
        def noted() -> list[str]:
            return json.loads(self.store.runs(SOURCE, 1)[0]["notes_json"] or "{}").get("watch_wording_unknown", [])
        self.read(LATER, OLDER)
        self.assertEqual(noted(), [])
        silent = {**watch(1146, 0.5), "message": watch(1146, 0.5)["message"].replace(LINE, LINE + ".")}
        self.read(silent, LATER, days(OLDER, "to be determined"))
        self.assertEqual(noted(), ["WATA20:1146", "WATA20:1143"])
        many = [days(watch(1200 + number, 1.0 + number / 10), "to be determined") for number in range(NOTE_LIMIT + 3)]
        self.read(*many, *many[:2])
        self.assertEqual(noted(), [f"WATA20:{1200 + number}" for number in range(NOTE_LIMIT)])      # each once, up to the limit

    def test_an_observed_storm_is_never_superseded(self) -> None:
        issued = (self.clock.now() - timedelta(hours=9)).strftime("%Y-%m-%d %H:%M:%S.000")
        text = "Space Weather Message Code: ALTK05\r\nSerial Number: 2064\r\n\r\nNOAA Scale: G1 - Minor\r\n" + LINE
        self.read(LATER, {"product_id": "K05A", "issue_datetime": issued, "message": text})
        self.assertEqual(self.state("noaa:swpc:ALTK05:2064")[0], "OBSERVED_ALERT")

    def test_the_last_storm_day_is_read_across_the_new_year(self) -> None:
        head = "Highest Storm Level Predicted by Day:\r\n"
        for issued, line, expected in (
                ((2026, 12, 31), "Jan 01:  None (Below G1)   Jan 02:  G1 (Minor)   Jan 03:  None (Below G1)   ", "2027-01-02"),
                ((2026, 12, 17), "Dec 18 :  G1 (Minor)   Dec 19 :  G2 (Moderate)   Dec 20 :  None (Below G1)   ", "2026-12-19"),
                ((2028, 2, 28), "Feb 28:  G1 (Minor)   Feb 29:  G4 (Severe)   Mar 01:  None (Below G1)", "2028-02-29"),
                ((2026, 12, 17), "Dec 18:  None (Below G1)", None), ((2026, 12, 17), "Dec 16:  G1 (Minor)", None),
                ((2026, 12, 17), "Feb 30:  G1 (Minor)", None), ((2026, 12, 17), "Dec 29:  G1 (Minor)", None)):
            with self.subTest(line=line):
                self.assertEqual(last_storm_day(head + line + "\r\n" + LINE, datetime(*issued, 12, tzinfo=timezone.utc)), expected)
        self.assertIsNone(last_storm_day("Dec 18:  G1 (Minor)", datetime(2026, 12, 17, tzinfo=timezone.utc)))


class SupersededWatchInTheEdition(NoaaCase):
    def places(self, since: str, until: str, identifier: str = ID) -> list[tuple]:
        found = classify(self.store, self.adapters, since=since, until=until, now=self.clock.now())
        return [(lane, item.get("reason")) for lane, items in found.items() for item in items if item.get("canonical_id") == identifier]

    def closing(self) -> str:
        """Zamknięcie wydania teraz; następny odczyt wypada po nim."""
        until = utc_text(self.clock.now())
        self.clock.advance(60)
        return until

    def test_replaced_in_the_same_window_it_is_not_news(self) -> None:
        start = utc_text(self.clock.now() - timedelta(hours=48))
        self.read(OLDER)
        self.read(LATER, OLDER)
        until = self.closing()
        self.assertEqual(self.places(start, until), [("BACKFILL", REASON)] * 2)            # the new version and its revision
        self.assertEqual(self.places(start, until, NEWER), [("EVENT", None)])
        text = json.dumps(build_export(self.store, self.adapters, now=self.clock.now(), permitted={SOURCE}), ensure_ascii=False)
        self.assertNotIn("burzy geomagnetycznej G2", text)
        self.assertIn("Prognoza burzy geomagnetycznej G1", text)

    def test_replaced_in_the_next_window_the_editors_learn_it(self) -> None:
        start = utc_text(self.clock.now() - timedelta(hours=48))
        self.read(watch(1143, 3.0, "G2"))
        first = self.closing()
        self.read(LATER, watch(1143, 3.0, "G2"))
        second = self.closing()
        self.assertEqual(self.places(start, first), [("EVENT", None)])                     # an edition closed earlier stays
        self.assertEqual(self.places(first, second), [("EVENT_UPDATE", None)])
        self.read(LATER, cancel(1146, 0.5, 1143), watch(1143, 3.0, "G2"))
        self.assertEqual(self.places(second, self.closing()), [("BACKFILL", "prognoza odwołana przez NOAA przed zamknięciem wydania")])

    def test_the_editors_sentence_names_the_newer_watch(self) -> None:
        self.read(watch(1143, 3.0, "G2"))
        self.clock.advance(86400)
        self.read(LATER, watch(1143, 3.0, "G2"))
        feed = build_feed(self.store, self.adapters, edition=self.clock.now().date(), now=self.clock.now())
        sentences = [text for text in walk(feed) if "WATA20 nr 1143" in text]
        self.assertTrue(sentences)
        for text in sentences:
            self.assertIn("G2 — zastąpiona nowszą. NOAA SWPC, biuletyn WATA20 nr 1143, 2026-11-25 05:00 UTC; "
                          "zastąpiony 2026-11-25 06:00 UTC biuletynem WATA20 nr 1145.", text)

    def test_what_the_new_reader_finds_in_old_messages_is_not_news(self) -> None:
        with mock.patch.object(NoaaSpaceWeather, "parser_version", "noaa-swpc-geomagnetic/2"):
            self.read(watch(1143, 3.0, "G2"))
        first = self.closing()
        self.read(LATER, watch(1143, 3.0, "G2"))
        self.assertEqual(self.state()[0], "WATCH_SUPERSEDED")
        self.assertEqual(self.places(first, self.closing()), [("BACKFILL", "zmiana sposobu odczytu w GI — brak dowodu zmiany u źródła")])


if __name__ == "__main__":
    unittest.main()
