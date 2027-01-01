"""V51-RUN-04 (GIA-09): numer posiedzenia komisji użyty na dwa dni zostaje przy identyfikatorze z datą, gdy pierwszy dzień minie.

INF 306 na 1 i 4 XII: pierwszy dzień ma identyfikator źródła, drugi identyfikator z datą. Gdy 1 XII wypadał z okna, posiedzenie
z 4 XII przejmowało identyfikator pierwszego: fałszywa korekta daty 1→4 XII, brak posiedzenia w dniu 1 XII i dwa rekordy na
4 XII. Oczekiwanie: każde posiedzenie zostaje przy swoim rekordzie, bez rewizji; numer użyty raz dalej może zmienić datę
(przeniesienie); baza, w której zamiana już zaszła, pokazuje 4 XII jeden raz. Dane TEST_FIXTURE, bez sieci.
"""
from __future__ import annotations

from datetime import datetime, timezone

from tests import test_claude_review_sources_20261218 as review
from gi_sources.adapters.sejm import SejmProceedings
from gi_sources.api import PREFIX, Api

BASE = "sejm:10:committee-sitting:INF:306"
LATER = BASE + ":2026-12-04"


def sitting(day: str, title: str, number: int = 306) -> dict:
    return {"code": "INF", "num": number, "date": day, "startDateTime": day + "T13:15:00", "agenda": "<p>%s</p>" % title}


class OneNumberTwoDays(review.SejmCase):
    def setUp(self) -> None:
        super().setUp()
        self.source.on(review.SEJM + r"/term10/proceedings$", review.reply([]))
        self.source.on(review.SEJM + r"/term10/committees$", review.reply([]))
        self.source.on(review.SEJM + r"/term10/committees/sittings/(\d{4}-\d{2}-\d{2})$",
                       lambda _url, match: review.reply(self.days.get(match.group(1), [])))
        self.days = {"2026-12-01": [sitting("2026-12-01", "Informacja Ministra Finansów")],
                     "2026-12-04": [sitting("2026-12-04", "Przewoźnicy kolejowi")]}
        self.run_on(28, 11)

    def run_on(self, day: int, month: int = 12) -> None:
        self.clock.moment = datetime(2026, month, day, 9, 0, tzinfo=timezone.utc)
        self.assertIn(self.run_adapter(SejmProceedings()).status, ("OK", "OK_NO_CHANGE"))

    def stored(self) -> dict[str, str]:
        return dict(self.store.db.execute("SELECT canonical_id, effective_from FROM records WHERE record_type='sejm_committee_sitting'"))

    def calendar(self) -> dict[str, list[str]]:
        api = Api(self.path, {SejmProceedings.source_id: SejmProceedings()}, now=self.clock.now)
        _status, body = api.get(PREFIX + "/calendar", {"from": "2026-11-25", "to": "2026-12-31"})
        days: dict[str, list[str]] = {}
        for entry in body["data"]["entries"]:
            days.setdefault(entry["date"], []).append(entry["title"])
        return days

    def test_each_sitting_keeps_its_record_after_the_first_day(self) -> None:
        for day in (2, 3, 4):
            self.run_on(day)
        self.assertEqual(self.stored(), {BASE: "2026-12-01", LATER: "2026-12-04"})
        self.assertEqual(self.count("SELECT COUNT(*) FROM changes WHERE kind='REVISED'"), 0)
        self.assertEqual(self.calendar(), {"2026-12-01": ["Informacja Ministra Finansów"], "2026-12-04": ["Przewoźnicy kolejowi"]})

    def test_the_later_sitting_moved_again_is_not_a_correction_of_the_first(self) -> None:
        self.days = {"2026-12-05": [sitting("2026-12-05", "Przewoźnicy kolejowi")],
                     "2026-12-04": [sitting("2026-12-04", "Inna sprawa", 307)]}
        self.run_on(2)
        self.assertEqual(self.stored()[BASE], "2026-12-01")
        self.assertEqual(self.calendar(), {"2026-12-01": ["Informacja Ministra Finansów"], "2026-12-04": ["Inna sprawa"],
                                           "2026-12-05": ["Przewoźnicy kolejowi"]})

    def test_a_number_used_once_still_moves_with_its_sitting(self) -> None:
        self.days = {"2026-12-02": [sitting("2026-12-02", "Budżet", 310)]}
        self.run_on(29, 11)
        self.days = {"2026-12-03": [sitting("2026-12-03", "Budżet", 310)]}
        self.run_on(30, 11)
        moved = "sejm:10:committee-sitting:INF:310"
        self.assertEqual({key: day for key, day in self.stored().items() if key.startswith(moved)}, {moved: "2026-12-03"})
        self.assertEqual(self.count("SELECT COUNT(*) FROM changes WHERE kind='REVISED' AND entity_id=?", moved), 1)

    def test_a_store_where_the_ids_were_already_swapped_shows_the_day_once(self) -> None:
        # stan po przebiegach poprzedniej wersji: identyfikator źródła ma już datę 4 XII, obok rekord z datą
        record = SejmProceedings._committee_sitting(10, self.days["2026-12-04"][0], "a" * 64, "t")
        self.store.put_record(record, run_id="former", now="2026-12-02T08:00:00Z", parser_version="sejm-proceedings/2", rights_ref="t")
        del self.days["2026-12-01"]
        self.run_on(3)
        self.assertEqual(self.stored(), {BASE: "2026-12-04", LATER: "2026-12-04"})
        self.assertEqual(self.calendar(), {"2026-12-04": ["Przewoźnicy kolejowi"]})
        self.assertEqual(self.count("SELECT COUNT(*) FROM changes WHERE kind='REVISED' AND run_id<>'former'"), 0)


if __name__ == "__main__":
    import unittest
    unittest.main()
