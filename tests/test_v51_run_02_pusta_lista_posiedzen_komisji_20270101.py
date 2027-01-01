"""V51-RUN-02 (GIA-02): dzień, z którego lista zniknęły wszystkie posiedzenia komisji, nie podaje ich dalej jako aktualnych.

Dowodem, że posiedzenie odwołano, było dotąd tylko odświeżenie innego posiedzenia tego samego dnia. Gdy lista dnia stała się
pusta, nic się nie odświeżało: ABC 5 przeniesione na następny dzień jako ABC 6 było w briefie, kalendarzu i przeglądzie dnia
dwa razy, a odwołane ZDR 188 dalej miało termin. Oczekiwanie:
- pusta lista (200 []) obok posiedzeń innych dni jest dowodem od razu;
- 404 i pustka w całym oknie są wątpliwe: dopiero powtórzone w następnym przebiegu (co najmniej godzinę później); 404 dla
  wszystkich dni i uszkodzona odpowiedź niczego nie wycofują;
- wiersz, którego GI nie umie odczytać, to posiedzenie dalej podawane;
- baza zapisana przed poprawką (bez punktu committee_days) daje te same wyniki co dotąd.
Dane TEST_FIXTURE, bez sieci; zegar 25 XI 2026, 09:00 w Warszawie.
"""
from __future__ import annotations

from tests import test_claude_review_sources_20261218 as review
from gi_sources.adapters.sejm import SejmProceedings
from gi_sources.api import PREFIX, Api
from gi_sources.briefing import build_brief
from gi_sources.newsroom import build_feed
from gi_sources.store import utc_text

reply = review.reply
DAY_1, DAY_2, DAY_3 = "2026-11-26", "2026-11-27", "2026-11-28"
MARKS = "committee_days"
SOURCE = SejmProceedings.source_id


def sitting(code: str, number: int, day: str, title: str, **fields) -> dict:
    return {"code": code, "num": number, "date": day, "startDateTime": day + "T10:00:00", "status": "PLANNED",
            "agenda": "<p>%s</p>" % title, **fields}


class CommitteeDays(review.SejmCase):
    def setUp(self) -> None:
        super().setUp()
        self.source.on(review.SEJM + r"/term10/proceedings$", reply([]))
        self.source.on(review.SEJM + r"/term10/committees$", reply([]))
        self.source.on(review.SEJM + r"/term10/committees/sittings/(\d{4}-\d{2}-\d{2})$", self.day)
        self.adapters = {SOURCE: SejmProceedings()}
        self.api = Api(self.path, self.adapters, now=self.clock.now)
        self.other: object = []                                        # odpowiedź dla dni, których nie ma w self.days
        self.days: dict[str, object] = {DAY_1: [sitting("ABC", 5, DAY_1, "Informacja ministra"),
                                                sitting("ZDR", 188, DAY_1, "Uchwała Senatu")],
                                        DAY_2: [sitting("PET", 11, DAY_2, "Petycje")]}
        self.run_hours(0)
        self.moved = [sitting("PET", 11, DAY_2, "Petycje"), sitting("ABC", 6, DAY_2, "Informacja ministra")]

    def day(self, _url, match):
        listed = self.days.get(match.group(1), self.other)
        return reply(listed) if listed is not None else reply({"message": "not found"}, 404)

    def run_hours(self, hours: float = 4):
        self.clock.advance(hours * 3600)
        result = self.run_adapter(SejmProceedings())
        self.assertIn(result.status, ("OK", "OK_NO_CHANGE"), result)
        return result

    def get(self, path: str, **query) -> dict:
        status, body = self.api.get(PREFIX + path, query)
        self.assertEqual(status, 200, body)
        return body["data"]

    def current(self) -> list[str]:
        """Aktualne posiedzenia według magazynu; brief, kalendarz i przegląd dnia muszą mówić to samo."""
        stored = self.store.records("sejm_committee_sitting", limit=100)
        listed = sorted(record["canonical_id"].split(":", 3)[-1] for record in stored if self.store.still_listed(record))
        calendar = self.get("/calendar", **{"from": "2026-11-20", "to": "2026-12-20"})
        self.assertEqual(sorted(entry["canonical_id"].split(":", 3)[-1] for entry in calendar["entries"]
                                if entry["kind"] == "COMMITTEE_SITTING"), listed)
        overview = [item["canonical_id"].split(":", 3)[-1] for day in (DAY_1, DAY_2)
                    for item in self.get("/poland/sejm/overview", date=day)["committee_sittings"]]
        self.assertEqual(sorted(overview), listed)
        return listed

    def marks(self) -> dict:
        return self.store.checkpoint(SOURCE, MARKS) or {}


class AnEmptiedDay(CommitteeDays):
    def test_an_empty_list_withdraws_the_moved_and_the_cancelled_sitting(self) -> None:
        self.assertEqual(self.current(), ["ABC:5", "PET:11", "ZDR:188"])
        self.days = {DAY_1: [], DAY_2: self.moved}
        self.run_hours()
        self.assertEqual(self.current(), ["ABC:6", "PET:11"])
        brief = build_brief(self.store, self.adapters, since=utc_text(self.clock.now().replace(hour=0)), now=self.clock.now())
        self.assertEqual(sorted((item["date"], item["kind"]) for item in brief["dates_ahead"]),
                         [(DAY_2, "Posiedzenie komisji ABC"), (DAY_2, "Posiedzenie komisji PET")])
        feed = build_feed(self.store, self.adapters, edition=self.clock.now().date(),
                          now=self.clock.now().replace(hour=20, minute=5))
        self.assertEqual(sorted(item["canonical_id"].split(":", 3)[-1] for item in feed["dates_ahead"]), ["ABC:6", "PET:11"])
        self.assertEqual(self.count("SELECT COUNT(*) FROM records WHERE record_type='sejm_committee_sitting'"), 4)   # historia

    def test_it_comes_back_when_the_source_lists_it_again(self) -> None:
        listed = self.days[DAY_1]
        self.days[DAY_1] = []
        self.run_hours()
        self.assertEqual(self.current(), ["PET:11"])
        self.days[DAY_1] = listed
        self.run_hours()
        self.assertEqual(self.current(), ["ABC:5", "PET:11", "ZDR:188"])

    def test_it_stays_withdrawn_after_the_day_and_the_note_stays_small(self) -> None:
        self.days = {DAY_1: [], DAY_2: self.moved}
        self.run_hours()
        for _ in range(12):
            self.run_hours(24)
        self.assertEqual(self.current(), ["ABC:6", "PET:11"])
        past = {day for day in self.marks() if day < self.clock.now().date().isoformat()}
        self.assertEqual(past, {DAY_1})                                # tylko dzień, o którym same rekordy mówiłyby co innego


class AnswersInDoubt(CommitteeDays):
    def test_one_404_withdraws_nothing_a_repeated_one_does(self) -> None:
        self.days = {DAY_1: None, DAY_2: self.moved}
        self.run_hours()
        self.assertEqual(self.current(), ["ABC:5", "ABC:6", "PET:11", "ZDR:188"])
        self.run_hours(0.5)                                             # ponowienie po pół godzinie to jeszcze nie dowód
        self.assertEqual(self.current(), ["ABC:5", "ABC:6", "PET:11", "ZDR:188"])
        self.run_hours(3)
        self.assertEqual(self.current(), ["ABC:6", "PET:11"])

    def test_a_404_forgotten_after_a_proper_list_starts_again(self) -> None:
        listed = self.days[DAY_1]
        for answer in (None, listed, None):
            self.days[DAY_1] = answer
            self.run_hours()
        self.assertEqual(self.current(), ["ABC:5", "PET:11", "ZDR:188"])

    def test_404_for_every_day_withdraws_nothing_however_often(self) -> None:
        self.days, self.other = {}, None
        for _ in range(4):
            self.run_hours()
        self.assertEqual(self.current(), ["ABC:5", "PET:11", "ZDR:188"])

    def test_a_week_without_any_sitting_has_to_be_confirmed(self) -> None:
        self.days = {}
        self.run_hours()                                                # jedna pusta odpowiedź na wszystko może być awarią
        self.assertEqual(self.current(), ["ABC:5", "PET:11", "ZDR:188"])
        self.run_hours()
        self.assertEqual(self.current(), [])

    def test_a_damaged_answer_withdraws_nothing_and_is_reported(self) -> None:
        self.days = {DAY_1: {"error": "internal"}, DAY_2: self.moved}
        for _ in range(3):
            result = self.run_hours()
            self.assertEqual(result.counters["rejected"], 1)
        self.assertEqual(self.current(), ["ABC:5", "ABC:6", "PET:11", "ZDR:188"])
        self.assertIn("committees/sittings/" + DAY_1, self.notes(SOURCE))


class RowsThatCannotBeRead(CommitteeDays):
    def test_a_sitting_with_a_damaged_row_is_still_listed(self) -> None:
        self.days[DAY_1] = [sitting("ABC", 5, DAY_1, "Informacja ministra", startDateTime=12),
                            sitting("KFS", 7, DAY_1, "Inicjatywa")]
        self.run_hours()
        self.assertEqual(self.current(), ["ABC:5", "KFS:7", "PET:11"])  # ZDR 188 odwołane, ABC 5 dalej na liście

    def test_a_row_without_a_number_may_be_any_sitting(self) -> None:
        self.days[DAY_1] = [sitting("ABC", None, DAY_1, "Informacja ministra"), sitting("KFS", 7, DAY_1, "Inicjatywa")]
        self.run_hours()
        self.assertEqual(self.current(), ["ABC:5", "KFS:7", "PET:11", "ZDR:188"])


class StoreOfThePreviousVersion(CommitteeDays):
    """Punkt committee_days nie istnieje w bazach zapisanych do 42162e4."""

    def forget(self) -> None:
        self.store.db.execute("DELETE FROM checkpoints WHERE source_id=? AND name=?", (SOURCE, MARKS))
        self.store.db.commit()

    def test_without_the_note_the_former_rule_decides(self) -> None:
        self.days[DAY_1] = [sitting("ABC", 5, DAY_1, "Informacja ministra")]
        self.run_hours()
        with_notes = self.current()
        self.forget()
        self.assertEqual(self.current(), with_notes)
        self.assertEqual(with_notes, ["ABC:5", "PET:11"])              # dowód: odświeżone ABC 5 tego samego dnia

    def test_a_day_emptied_before_the_fix_is_settled_by_the_first_run(self) -> None:
        self.days = {DAY_1: [], DAY_2: self.moved}
        self.run_hours()
        self.forget()
        self.assertEqual(self.current(), ["ABC:5", "ABC:6", "PET:11", "ZDR:188"])       # tak jak w 42162e4
        self.run_hours()
        self.assertEqual(self.current(), ["ABC:6", "PET:11"])


if __name__ == "__main__":
    import unittest
    unittest.main()
