"""Termin, którego źródło już nie podaje, nie jest pokazywany jako aktualny — regresja 20 XII 2026.

Kopia bazy produkcyjnej (stan 17 XII):
- posiedzenie planowane „PLANNED-2026-12-17” zostało w magazynie po nadaniu numeru 72 (źródło przestało je podawać 4 XII);
  brief (sekcja dates_ahead, budowany codziennie w cyklu) pokazywał posiedzenie 17–18 XII dwa razy: „Planowane
  posiedzenie” i „72. Posiedzenie” (odtworzone dla briefu z 10 XII i 16 XII);
- 15 z 65 posiedzeń komisji zapisanych na 17–18 XII nie było już na liście dnia: 7 przenumerowanych (ten sam tytuł
  i godzina, np. ZDR 189 → 188) i 8 odwołanych. Brief, kalendarz API i przegląd dnia Sejmu pokazywały je dalej.

Pakiet redakcyjny (sekcja terminów) przyjmował wpis, który pojawił się w oknie wydania, nawet gdy źródło usunęło go przed
budową pakietu: GI_PAKIET.md z 10 XII i 14 XII podawał to samo posiedzenie komisji dwa razy (ASW 153 i fantom ASW 156,
podany przez API raz o 07:22 i usunięty przy następnej liście dnia; FPB 374 i FPB 395).

API miało już filtr dla posiedzeń Sejmu (kalendarz, nadchodzące), ale nie dla komisji, briefu ani pakietu. Poprawka: jedno
kryterium w magazynie (SourceStore.still_listed), wyłącznie z dowodu — późniejsze pobranie listy, w którym wpisu nie
było; dzień, którego listy nie pobrano ponownie, zachowuje swoje wpisy. Rekordy zostają w magazynie (historia).

Każdy test pada na 1893fd6 i przechodzi z poprawką. Bez sieci: skryptowany nadawca, kontrolowany zegar.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

from gi_sources.adapters.sejm import SejmProceedings  # noqa: E402
from gi_sources.api import PREFIX, Api  # noqa: E402
from gi_sources.briefing import build_brief  # noqa: E402
from gi_sources.newsroom import build_feed, classify  # noqa: E402
from gi_sources.store import utc_text  # noqa: E402
from test_claude_review_sources_20261218 import SEJM, SejmCase, reply  # noqa: E402

DAY_1, DAY_2, PLENARY = "2026-11-26", "2026-11-27", ["2026-11-28", "2026-11-29"]   # zegar testu: 25 XI 09:00 w Warszawie


def committee(code: str, number: int, day: str, title: str, start: str = "10:00:00") -> dict:
    return {"code": code, "num": number, "date": day, "startDateTime": "%sT%s" % (day, start), "status": "PLANNED",
            "agenda": "<p>%s</p>" % title}


class ScheduleListing(SejmCase):
    def setUp(self) -> None:
        super().setUp()
        self.proceedings: list = []
        self.days: dict = {}
        self.source.on(SEJM + r"/term10/proceedings$", lambda _url, _match: reply(self.proceedings))
        self.source.on(SEJM + r"/term10/committees$", reply([]))
        self.source.on(SEJM + r"/term10/committees/sittings/(\d{4}-\d{2}-\d{2})$", self.day)
        self.adapters = {SejmProceedings.source_id: SejmProceedings()}
        self.api = Api(self.path, self.adapters, now=self.clock.now)
        # pierwszy przebieg: posiedzenie planowane i trzy posiedzenia komisji
        self.proceedings = [{"number": 0, "dates": PLENARY, "title": "Planowane posiedzenie Sejmu"}]
        self.days = {DAY_1: [committee("ZDR", 189, DAY_1, "Rozpatrzenie uchwały Senatu"),
                             committee("ABC", 5, DAY_1, "Informacja ministra", "12:00:00"),
                             committee("KFS", 7, DAY_1, "Dyskusja nad inicjatywą", "14:00:00")],
                     DAY_2: [committee("PET", 11, DAY_2, "Rozpatrzenie petycji")]}
        self.ran("OK")
        # cztery godziny później: numer posiedzenia, ZDR przenumerowane, KFS odwołane; lista DAY_2 chwilowo niedostępna
        self.clock.advance(4 * 3600)
        self.proceedings = [{"number": 72, "dates": PLENARY, "title": "72. Posiedzenie Sejmu"}]
        self.days = {DAY_1: [committee("ZDR", 188, DAY_1, "Rozpatrzenie uchwały Senatu"),
                             committee("ABC", 5, DAY_1, "Informacja ministra", "12:00:00")]}
        self.ran("OK")

    def day(self, _url, match):
        listed = self.days.get(match.group(1))
        return reply(listed) if listed is not None else reply({"message": "not found"}, 404)

    def ran(self, status: str) -> None:
        result = self.run_adapter(SejmProceedings())
        self.assertIn(result.status, (status, "OK_NO_CHANGE"), result)

    def get(self, path: str, **query) -> dict:
        status, body = self.api.get(PREFIX + path, query)
        self.assertEqual(status, 200, body)
        return body["data"]

    def test_the_brief_shows_each_listed_date_once(self) -> None:
        brief = build_brief(self.store, self.adapters, since=utc_text(self.clock.now().replace(hour=0)), now=self.clock.now())
        sejm = [item["title"] for item in brief["dates_ahead"] if item["kind"] == "Posiedzenie Sejmu"]
        committees = sorted((item["date"], item["kind"]) for item in brief["dates_ahead"]
                            if item["kind"].startswith("Posiedzenie komisji"))
        # przed poprawką: ["Planowane posiedzenie Sejmu", "72. Posiedzenie Sejmu"] i KFS odwołane
        self.assertEqual(sejm, ["72. Posiedzenie Sejmu"])
        self.assertEqual(committees, [(DAY_1, "Posiedzenie komisji ABC"), (DAY_1, "Posiedzenie komisji ZDR"),
                                      (DAY_2, "Posiedzenie komisji PET")])   # DAY_2 nie pobrany ponownie: zostaje

    def test_calendar_and_day_overview_skip_renumbered_and_cancelled_committee_sittings(self) -> None:
        calendar = self.get("/calendar")
        listed = sorted(entry["canonical_id"].split(":", 3)[-1] for entry in calendar["entries"]
                        if entry["kind"] == "COMMITTEE_SITTING")
        # przed poprawką także KFS:7 (odwołane) i ZDR:189 (przenumerowane)
        self.assertEqual(listed, ["ABC:5", "PET:11", "ZDR:188"])
        self.assertEqual([entry["title"] for entry in calendar["entries"] if entry["kind"] == "SEJM_SITTING"],
                         ["72. Posiedzenie Sejmu"])
        overview = self.get("/poland/sejm/overview", date=DAY_1)
        numbers = sorted("%s:%s" % (item["committee_code"], item["canonical_id"].rsplit(":", 1)[-1])
                         for item in overview["committee_sittings"])
        self.assertEqual(numbers, ["ABC:5", "ZDR:188"])
        # historia zostaje w magazynie
        self.assertEqual(self.count("SELECT COUNT(*) FROM records WHERE record_type='sejm_committee_sitting'"), 5)
        self.assertEqual(self.count("SELECT COUNT(*) FROM records WHERE record_type='sejm_sitting'"), 2)

    def test_the_package_dates_ahead_skip_entries_dropped_before_the_edition_was_built(self) -> None:
        # oba przebiegi w oknie wydania 25 XI (24 XI 20:45 – 25 XI 20:45 w Warszawie); budowa 20 min po cutoffie
        feed = build_feed(self.store, self.adapters, edition=self.clock.now().date(),
                          now=self.clock.now().replace(hour=20, minute=5))
        ahead = sorted(item["canonical_id"].split(":", 2)[-1] for item in feed["dates_ahead"])
        # przed poprawką także committee-sitting:ZDR:189, committee-sitting:KFS:7 i proceeding:PLANNED-2026-11-28
        self.assertEqual(ahead, ["committee-sitting:ABC:5", "committee-sitting:PET:11", "committee-sitting:ZDR:188",
                                 "proceeding:72"])
        # nie znikają bez śladu: rozliczone jako BACKFILL z powodem
        found = classify(self.store, self.adapters, since=feed["window"]["since"],
                         until=feed["window"]["effective_until"], now=self.clock.now())
        dropped = sorted(item["canonical_id"].split(":", 2)[-1] for item in found["BACKFILL"]
                         if item.get("reason") == "termin zniknął z listy źródła przed zamknięciem wydania")
        self.assertEqual(dropped, ["committee-sitting:KFS:7", "committee-sitting:ZDR:189", "proceeding:PLANNED-2026-11-28"])


if __name__ == "__main__":
    unittest.main()
