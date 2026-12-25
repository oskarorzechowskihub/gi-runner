"""NOAA SWPC: poprawka komunikatu i odwołanie prognozy to nie odrzucone wiersze — regresje 19 XII 2026.

Cykl 19 XII 16:22Z (pole `rejected` z #48): `noaa-swpc-geomagnetic` 3 odrzucone przy 4 przyjętych —
NOAA_ALERT_CONFLICT ×2, NOAA_ALERT_ID_OR_SCALE ×1. Pomiar tym samym zapytaniem z sieci runnera (gałąź diagnostyczna
claude/diag-noaa-konflikty-20261219, 16:24Z i 16:27Z):

- WATA20:1143 występuje w kanale dwa razy: 17 XII 08:36:08 (oryginał) i 08:37:23 — ta sama prognoza G1 z linią
  „CORRECTED” (zmienione: Issue Time, Comment, wiersz prognozy po dniach). To poprawka NOAA pod tym samym numerem, a nie
  dwa sprzeczne komunikaty: późniejsze odwołanie 1144 podaje „Original Issue Time: 2026 Dec 17 0837 UTC”.
- WATA20:1144 to „CANCEL WATCH: Geomagnetic Storm Category G1 Predicted” z „Cancel Serial Number: 1143” — osobny typ
  komunikatu, a nie prognoza bez skali.

Skutki przed poprawką, w każdym przebiegu (co 30 min) przez 21 dni okna adaptera, przy każdej poprawce i każdym
odwołaniu prognozy NOAA:
- poprawiona wersja nie trafia do magazynu (zostaje oryginał 08:36, a gdy obie wersje są w kanale od początku — żadna);
- licznik `rejected` i `summary.rejected` zaszumione, prawdziwa zmiana formatu kanału ginie w szumie;
- brief codziennie zgłasza „Niepełny przebieg źródła noaa-swpc-geomagnetic … dane mogą być niekompletne”.

Poprawka: najpóźniejsza wersja z linią „CORRECTED” zastępuje wcześniejsze wersje tej samej tożsamości (zapisany oryginał
staje się rewizją tego samego komunikatu); odwołanie prognozy jest liczone w notatkach (`watch_cancellations`), nie
zapisywane i nie odrzucane. Dwie różne wersje bez rozstrzygającej poprawki pozostają konfliktem (bez zmian).

Bez sieci.
"""
from __future__ import annotations

import json
import sys
import unittest
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

from gi_sources.adapters.noaa_space_weather import NoaaSpaceWeather  # noqa: E402
from gi_sources.briefing import build_brief  # noqa: E402
from gi_sources.store import utc_text  # noqa: E402
from test_claude_review_sources_20261218 import START, StoreCase, reply  # noqa: E402

SOURCE = "noaa-swpc-geomagnetic"
FEED = r"services\.swpc\.noaa\.gov/products/alerts\.json"


def at(hours_before_start: float) -> tuple[str, str]:
    """(issue_datetime w formacie kanału, linia Issue Time) dla chwili przed START (2026-11-25 08:00Z)."""
    moment = START - timedelta(hours=hours_before_start)
    return moment.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3], moment.strftime("%Y %b %d %H%M UTC")


def message(serial: int, issued_line: str, body: list[str]) -> str:
    return "\r\n".join(["Space Weather Message Code: WATA20", "Serial Number: %d" % serial, "Issue Time: " + issued_line, ""] + body)


def watch(serial: int, hours: float, scale: str = "G1", *, corrected: bool = False, comment: str = "") -> dict:
    issued, line = at(hours)
    body = ["WATCH: Geomagnetic Storm Category %s Predicted" % scale, "", "Highest Storm Level Predicted by Day:",
            "Nov 25:  None (Below G1)   Nov 26:  None (Below G1)   Nov 27:  %s (Minor)" % scale, "",
            "THIS SUPERSEDES ANY/ALL PRIOR WATCHES IN EFFECT", "", "Comment: " + comment]
    if corrected:
        body += ["", "CORRECTED"]
    body += ["", "NOAA Space Weather Scale descriptions can be found at", "www.swpc.noaa.gov/noaa-scales-explanation"]
    return {"product_id": "A20F", "issue_datetime": issued, "message": message(serial, line, body)}


def cancel(serial: int, hours: float, cancels: int | None) -> dict:
    issued, line = at(hours)
    body = ["CANCEL WATCH: Geomagnetic Storm Category G1 Predicted"]
    if cancels is not None:
        body += ["Cancel Serial Number: %d" % cancels, "Original Issue Time: 2026 Nov 24 0737 UTC"]
    body += ["", "Cancelled Level Predicted:", "Nov 25  : None (Below G1)  Nov 26  : None (Below G1)", "",
             "This watch is superseded by a subsequent Watch to add G1 Watch for 28 Nov."]
    return {"product_id": "A20F", "issue_datetime": issued, "message": message(serial, line, body)}


ORIGINAL_1143 = watch(1143, 24.4)                                           # 2026-11-24 07:36:00
CORRECTED_1143 = watch(1143, 24.38, corrected=True, comment="Potential impact of a CME.")   # 07:37:12, ta sama skala
CANCEL_1144 = cancel(1144, 0.06, 1143)
WATCH_1145 = watch(1145, 0.05)
# kolejność jak w kanale: najnowsze pierwsze (19 XII 16:24Z: 1145, 1144, 1143 poprawiony, 1143 oryginał)
FEED_19_XII = [WATCH_1145, CANCEL_1144, CORRECTED_1143, ORIGINAL_1143]


class NoaaCorrectionAndCancellation(StoreCase):
    def serve(self, rows: list[dict]) -> None:
        self.source.on(FEED, reply(rows))

    def run_once(self):
        return self.run_adapter(NoaaSpaceWeather())

    def notes_of_last_run(self) -> dict:
        return json.loads(self.store.runs(SOURCE, 1)[0]["notes_json"] or "{}")

    def test_the_feed_of_19_xii_is_stored_without_rejections(self) -> None:
        self.serve(FEED_19_XII)
        result = self.run_once()
        # przed poprawką: rejected 3 (CONFLICT ×2 dla 1143, ID_OR_SCALE dla 1144), 1143 niezapisany
        self.assertEqual((result.status, result.counters["rejected"]), ("OK", 0))
        self.assertEqual(sorted(r["canonical_id"] for r in self.store.db.execute(
            "SELECT canonical_id FROM records WHERE source_id=?", (SOURCE,))), ["noaa:swpc:WATA20:1143", "noaa:swpc:WATA20:1145"])
        self.assertEqual(self.store.record("noaa:swpc:WATA20:1143")["published_at"], utc_text(START - timedelta(hours=24.38)))
        notes = self.notes_of_last_run()
        self.assertEqual(notes["superseded_by_correction"], ["WATA20:1143"])
        self.assertEqual(notes["watch_cancellations"], [{"code": "WATA20", "serial": "1144", "cancels": "1143"}])
        self.assertNotIn("rejections", notes)

    def test_a_stored_original_becomes_a_revision_of_the_same_bulletin(self) -> None:
        self.serve([ORIGINAL_1143])                  # 17 XII: najpierw w kanale był tylko oryginał
        self.assertEqual(self.run_once().counters["records_new"], 1)
        self.clock.advance(1800)
        self.serve([CORRECTED_1143, ORIGINAL_1143])
        result = self.run_once()
        # przed poprawką: rejected 2, records_revised 0 — w magazynie na 21 dni zostawał oryginał
        self.assertEqual((result.counters["rejected"], result.counters["records_revised"]), (0, 1))
        record = self.store.record("noaa:swpc:WATA20:1143")
        self.assertEqual((record["published_at"], record["revision"]), (utc_text(START - timedelta(hours=24.38)), 2))
        kinds = [c["kind"] for c in self.store.changes(source_id=SOURCE, limit=10)]
        self.assertEqual(sorted(kinds), ["NEW", "REVISED"])
        self.clock.advance(1800)                     # kolejny przebieg na tym samym kanale: nic nowego, nic odrzuconego
        again = self.run_once()
        self.assertEqual((again.status, again.counters["rejected"], again.counters["records_revised"]), ("OK_NO_CHANGE", 0, 0))

    def test_a_correction_that_changes_the_scale_is_what_gets_stored(self) -> None:
        self.serve([watch(1143, 24.38, "G2", corrected=True), ORIGINAL_1143])
        result = self.run_once()
        self.assertEqual(result.counters["rejected"], 0)            # przed poprawką: 2 × CONFLICT, nic nie zapisane
        record = self.store.record("noaa:swpc:WATA20:1143")
        self.assertEqual((record["title"], record["payload"]["scale"]), ("Prognoza burzy geomagnetycznej G2", "G2"))

    def test_two_versions_without_a_settling_correction_remain_a_conflict(self) -> None:
        # bez linii CORRECTED — jak dotąd: żadna wersja nie jest zapisana, obie zgłoszone
        self.serve([watch(1143, 24.0, "G2"), ORIGINAL_1143])
        result = self.run_once()
        self.assertEqual(result.counters["rejected"], 2)
        self.assertIsNone(self.store.record("noaa:swpc:WATA20:1143"))
        # „CORRECTED” na wcześniejszej wersji nie rozstrzyga późniejszej, innej wersji
        self.clock.advance(1800)
        self.serve([watch(1143, 24.0, "G2"), watch(1143, 24.38, corrected=True)])
        self.assertEqual(self.run_once().counters["rejected"], 2)
        self.assertIsNone(self.store.record("noaa:swpc:WATA20:1143"))
        self.assertNotIn("superseded_by_correction", self.notes_of_last_run())

    def test_a_cancellation_is_counted_not_rejected_and_a_bare_watch_code_still_is(self) -> None:
        bare = {"product_id": "A20F", "issue_datetime": at(1.0)[0],
                "message": message(1146, at(1.0)[1], ["Something else entirely"])}
        self.serve([cancel(1147, 0.5, None), CANCEL_1144, bare])
        result = self.run_once()
        # przed poprawką: 3 × NOAA_ALERT_ID_OR_SCALE
        self.assertEqual(result.counters["rejected"], 1)
        notes = self.notes_of_last_run()
        self.assertEqual([item["code"] for item in notes["rejections"]], ["NOAA_ALERT_ID_OR_SCALE"])
        self.assertEqual(notes["watch_cancellations"], [
            {"code": "WATA20", "serial": "1147", "cancels": None}, {"code": "WATA20", "serial": "1144", "cancels": "1143"}])
        self.assertEqual(self.count("SELECT COUNT(*) FROM records WHERE source_id=?", SOURCE), 0)

    def test_the_brief_does_not_call_the_source_incomplete(self) -> None:
        self.serve(FEED_19_XII)
        self.run_once()
        self.clock.advance(60)
        brief = build_brief(self.store, {SOURCE: NoaaSpaceWeather()}, since=utc_text(START), now=self.clock.now())
        flagged = [item["what"] for item in brief["needs_verification"] if SOURCE in item["what"]]
        self.assertEqual(flagged, [])            # przed poprawką: „Niepełny przebieg źródła noaa-swpc-geomagnetic”


if __name__ == "__main__":
    unittest.main()
