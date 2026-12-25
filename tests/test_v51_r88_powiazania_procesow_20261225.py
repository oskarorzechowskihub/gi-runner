"""GI-I38, reszta: powiązania podane przez proces sejmowy i druk domykają się po korekcie, a wspólne powiązanie aktu z
procesem zostaje, dopóki podaje je choć jedno z dwóch źródeł.

Przyczyna (odbiór 25 XII 2026): zamykanie okresów działało tylko dla aktów ELI i klubów poselskich. Proces, któremu Sejm
poprawił ELI, numer RCL albo głosowanie, i druk przeniesiony do innego procesu miały odtąd dwa aktualne powiązania: stare i
nowe. Osobno: powiązanie zapisane przed tabelą okresów pamięta tylko pierwsze źródło, więc wycofanie przez ELI zamykało je
całe, choć proces sejmowy nadal je podawał.

Dane fikcyjne, zegar od 25 XI 2026 09:00 w Warszawie, bez sieci.
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for folder in (ROOT, ROOT / "tests"):
    if str(folder) not in sys.path:
        sys.path.insert(0, str(folder))

import test_claude_review_sources_20261218 as review  # noqa: E402
from gi_sources.adapters.eli import EliLegalActs  # noqa: E402
from gi_sources.adapters.sejm import SejmLegislation  # noqa: E402
from gi_sources.store import Link  # noqa: E402

reply = review.reply
API = r"https://api\.sejm\.gov\.pl/sejm"
LAW, ELI_SOURCE = "sejm-legislative-processes", "sejm-eli-legal-acts"
PROCESS, ACT, PRINT = "sejm:10:process:123", "eli:DU/2026/100", "sejm:10:print:123-A"
EMPTY = {"count": 0, "items": [], "offset": 0, "totalCount": 0}


def vote(number: int, **changes) -> dict:
    return {"stageName": "III czytanie", "stageType": "Voting", "date": "2026-11-20", "voting": {
        "sitting": 5, "votingNumber": number, "yes": 230, "no": 200, "abstain": 1, "majorityVotes": 216, **changes}}


class ProcessEdges(review.StoreCase):
    minute = 0

    def law(self, detail: dict | None = None, prints: list | None = None, status: str = "", mark: str = "") -> str:
        """One run of the legislation source: process 123 with `detail`, or the list of `prints` (every 6 hours)."""
        self.minute += 1
        mark = mark or "2026-11-25T08:%02d:00" % self.minute
        process = {"number": "123", "title": "Projekt fikcyjny", "changeDate": mark, "processStartDate": "2026-11-03",
                   "documentDate": "2026-11-03", **(detail or {})}
        self.source.on(API + r"/term$", reply([{"num": 10, "current": True, "from": "2023-11-13"}]))
        self.source.on(API + r"/term10/processes\?", reply([] if detail is None else [{"number": "123", "changeDate": mark}]))
        self.source.on(API + r"/term10/processes/123$", reply(process))
        self.source.on(API + r"/term10/prints$", reply(prints or []))
        result = self.run_adapter(SejmLegislation())
        self.assertIn(result.status, (status,) if status else ("OK", "OK_NO_CHANGE"), self.notes(LAW))
        moment = self.now_text()
        self.clock.advance(7 * 3600)
        return moment

    def eli(self, prints: list) -> str:
        self.minute += 1
        act = {"ELI": "DU/2026/100", "address": "WDU20260000100", "title": "Ustawa fikcyjna", "promulgation": "2026-11-25",
               "inForce": "IN_FORCE", "changeDate": "2026-11-25T08:%02d:00" % self.minute, "prints": prints}
        self.source.on(r"/eli/acts/search\?publisher=DU", reply({"count": 1, "items": [act], "offset": 0, "totalCount": 1}))
        self.source.on(r"/eli/acts/search\?publisher=MP", reply(EMPTY))
        self.source.on(r"/eli/changes/acts\?", reply(EMPTY))
        self.assertIn(self.run_adapter(EliLegalActs()).status, ("OK", "OK_NO_CHANGE"), self.notes(ELI_SOURCE))
        moment = self.now_text()
        self.clock.advance(3600)
        return moment

    def ends(self, relation: str, from_id: str = PROCESS, **at) -> list[str]:
        return [link["to_id"] for link in self.store.links_from(from_id, **at) if link["relation"] == relation]

    def before_the_table(self) -> None:
        """The store as a writer without link_periods left it."""
        self.store.db.executescript("DROP TRIGGER IF EXISTS link_periods_no_delete; DELETE FROM link_periods;")

    # ------------------------------------------------------------------ process

    def test_corrected_process_has_only_the_new_links(self) -> None:
        first = self.law({"ELI": "DU/2026/100", "rclNum": "RM-0610-1-26", "stages": [vote(1), vote(2)]})
        self.assertEqual(self.ends("DECIDED_IN_VOTING"), ["sejm:10:voting:5:1", "sejm:10:voting:5:2"])
        second = self.law({"ELI": "DU/2026/101", "rclNum": "RM-0610-2-26", "stages": [vote(2), vote(3)]})
        expected = {"PUBLISHED_AS": (["eli:DU/2026/100"], ["eli:DU/2026/101"]),
                    "HAS_GOVERNMENT_STAGE": (["rcl:project:RM-0610-1-26"], ["rcl:project:RM-0610-2-26"]),
                    "DECIDED_IN_VOTING": (["sejm:10:voting:5:1", "sejm:10:voting:5:2"], ["sejm:10:voting:5:2", "sejm:10:voting:5:3"]),
                    "INITIATED_BY_PRINT": (["sejm:10:print:123"], ["sejm:10:print:123"])}
        for relation, (before, after) in expected.items():
            with self.subTest(relation=relation):
                self.assertEqual(self.ends(relation), after)
                self.assertEqual(self.ends(relation, at=first), before)               # ówczesna wiedza zachowana
                self.assertEqual(self.ends(relation, at=second), after)
        self.assertEqual(json.loads(self.store.runs(LAW, 1)[0]["notes_json"]).get("links_retracted"), 3)

    def test_votings_all_withdrawn_when_the_stages_no_longer_name_any(self) -> None:
        self.law({"stages": [vote(1)]})
        self.law({"stages": [{"stageName": "I czytanie", "date": "2026-11-20"}]})
        self.assertEqual(self.ends("DECIDED_IN_VOTING"), [])

    def test_incomplete_process_withdraws_nothing(self) -> None:
        full = {"ELI": "DU/2026/100", "rclNum": "RM-0610-1-26", "stages": [vote(1), vote(2)]}
        self.law(full)
        deep = {"stageName": "poziom 5"}
        for level in range(4, -1, -1):
            deep = {"stageName": "poziom %d" % level, "children": [deep]}
        for name, stages in (("brak etapów", None), ("pusta lista", []),
                             ("głosowanie bez liczby głosów", [vote(1), vote(2, yes="?")]),
                             ("etap głosowania bez głosowania", [vote(1), {"stageName": "III czytanie", "stageType": "Voting"}]),
                             ("etap głosowania z pustym polem", [vote(1), {"stageName": "III czytanie", "stageType": "Voting", "voting": None}]),
                             ("głosowanie innego typu", [vote(1), {"stageName": "III czytanie", "voting": "5/2"}]),
                             ("lista ucięta", [vote(1)] + [{"stageName": "etap %d" % n} for n in range(160)]),
                             ("etapy ucięte w głąb", [vote(1), deep])):
            with self.subTest(name):
                self.law({"stages": stages})                                          # bez pól ELI i rclNum
                self.assertEqual(self.ends("PUBLISHED_AS"), ["eli:DU/2026/100"])
                self.assertEqual(self.ends("HAS_GOVERNMENT_STAGE"), ["rcl:project:RM-0610-1-26"])
                self.assertEqual(self.ends("DECIDED_IN_VOTING"), ["sejm:10:voting:5:1", "sejm:10:voting:5:2"])

    def test_a_text_that_is_no_rcl_number_does_not_replace_one(self) -> None:
        self.law({"rclNum": "RM-0610-1-26"})
        for text in ("brak", "?", "RM-0610-1-26, RM-0610-2-26"):
            self.law({"rclNum": text})
            self.assertIn("rcl:project:RM-0610-1-26", self.ends("HAS_GOVERNMENT_STAGE"))

    def test_an_answer_out_of_date_withdraws_nothing(self) -> None:
        """Lista zmian podaje świeży znacznik, a szczegół pochodzi ze starszej kopii: nieznanej GI albo już zapisanej."""
        self.law({"stages": [vote(1)]})                                               # 08:01
        self.minute += 1
        self.law({"stages": [vote(1), vote(2)]})                                      # 08:03
        both = ["sejm:10:voting:5:1", "sejm:10:voting:5:2"]
        for mark in ("2026-11-25T08:02:00", "2026-11-25T08:01:00"):
            with self.subTest(mark):
                self.law({"stages": [vote(1)], "changeDate": mark}, status="PARTIAL")
                self.assertEqual(self.ends("DECIDED_IN_VOTING"), both)
        self.law({"stages": [vote(1)]}, mark="2026-11-25T08:01:00")                   # stara kopia listy i szczegółu
        self.assertEqual(self.ends("DECIDED_IN_VOTING"), both)

    # ------------------------------------------------------------------ prints

    def test_print_moved_to_another_process(self) -> None:
        item = {"number": "123-A", "title": "Druk fikcyjny", "deliveryDate": "2026-11-20", "attachments": []}
        first = self.law(prints=[{**item, "processPrint": ["123", "124"]}])
        both = ["sejm:10:process:123", "sejm:10:process:124"]
        self.assertEqual(self.ends("PART_OF_PROCESS", PRINT), both)
        for incomplete in ({}, {"processPrint": None}, {"processPrint": "1"}, {"processPrint": {}}, {"processPrint": ["124", 5]}, {"processPrint": ["124", "?"]}):
            with self.subTest(incomplete):
                self.law(prints=[{**item, **incomplete}])
                self.assertEqual(self.ends("PART_OF_PROCESS", PRINT), both)
        self.law(prints=[{**item, "processPrint": ["124"]}])
        self.assertEqual(self.ends("PART_OF_PROCESS", PRINT), ["sejm:10:process:124"])
        self.assertEqual(self.ends("PART_OF_PROCESS", PRINT, at=first), both)
        self.law(prints=[{**item, "processPrint": []}])
        self.assertEqual(self.ends("PART_OF_PROCESS", PRINT), [])

    def test_an_older_copy_of_a_print_withdraws_nothing(self) -> None:
        item = {"number": "123-A", "title": "Druk fikcyjny", "deliveryDate": "2026-11-20", "attachments": []}
        old = {**item, "changeDate": "2026-11-25T08:00:00", "processPrint": ["123"]}
        self.law(prints=[old])
        self.law(prints=[{**item, "changeDate": "2026-11-25T08:30:00", "processPrint": ["123", "124"]}])
        self.law(prints=[old])
        self.assertEqual(self.ends("PART_OF_PROCESS", PRINT), ["sejm:10:process:123", "sejm:10:process:124"])

    # ------------------------------------------------------------------ one link, two sources

    def test_link_of_two_sources_from_before_the_table_stays_with_the_other_one(self) -> None:
        stated, gone = [{"term": 10, "number": "123"}], []
        for name, steps, withdraw, restate in (
                ("najpierw ELI, wycofuje ELI", (lambda: self.eli(stated), lambda: self.law({"ELI": "DU/2026/100"})),
                 lambda: self.eli(gone), lambda: self.law({"ELI": "DU/2026/101"})),
                ("najpierw proces, wycofuje proces", (lambda: self.law({"ELI": "DU/2026/100"}), lambda: self.eli(stated)),
                 lambda: self.law({"ELI": "DU/2026/101"}), lambda: self.eli(gone))):
            with self.subTest(name):
                self.store.db.executescript("DELETE FROM links;")
                self.before_the_table()
                for step in steps:
                    moment = step()
                self.before_the_table()
                self.assertEqual(self.ends("PUBLISHED_AS"), [ACT])
                withdraw()
                source = ELI_SOURCE if "wycofuje ELI" in name else LAW
                self.assertEqual(json.loads(self.store.runs(source, 1)[0]["notes_json"]).get("links_retracted"), 1)
                self.assertIn(ACT, self.ends("PUBLISHED_AS"))                         # drugie źródło nadal je podaje
                self.assertIn(ACT, self.ends("PUBLISHED_AS", at=moment))
                restate()                                                             # teraz wycofało je i drugie
                self.assertNotIn(ACT, self.ends("PUBLISHED_AS"))
                self.assertIn(ACT, self.ends("PUBLISHED_AS", at=moment))

    def test_link_the_other_source_does_not_state_is_withdrawn(self) -> None:
        self.eli([{"term": 10, "number": "123"}])
        self.law({"ELI": "DU/2026/999"})                                              # proces podaje inny akt
        self.before_the_table()
        self.eli([])
        self.assertEqual(self.ends("PUBLISHED_AS"), ["eli:DU/2026/999"])
        self.eli([{"term": 10, "number": "124"}])                                      # akt podaje inny druk
        self.before_the_table()
        self.store.db.executescript("DELETE FROM links;")
        self.law({"ELI": "DU/2026/100"})
        self.law({"ELI": "DU/2026/999"})
        self.assertEqual(self.ends("PUBLISHED_AS"), ["eli:DU/2026/999"])

    def test_an_act_with_more_prints_than_kept_may_state_the_link(self) -> None:
        self.law({"ELI": "DU/2026/100"})
        self.eli([{"term": 10, "number": str(number)} for number in (*range(200, 211), 123)])
        self.assertNotIn("sejm:10:process:123", json.dumps(self.store.record(ACT)["payload"]["prints"]))
        self.before_the_table()
        self.law({"ELI": "DU/2026/999"})
        self.assertEqual(self.ends("PUBLISHED_AS"), [ACT, "eli:DU/2026/999"])

    def test_a_second_withdrawal_leaves_the_first_period_as_it_was(self) -> None:
        link = Link(PROCESS, "PUBLISHED_AS", ACT, {})
        for day in (1, 3):
            self.store.put_link(link, source_id=LAW, now="2026-11-%02dT08:00:00Z" % day)
            self.store.retract_links(LAW, anchor=PROCESS, side="from", relation="PUBLISHED_AS", keep=set(),
                                     now="2026-11-%02dT08:00:00Z" % (day + 1), run_id="r%d" % day)
        self.assertEqual([tuple(row) for row in self.store.db.execute(
            "SELECT valid_from, valid_to, closed_run_id FROM link_periods ORDER BY 1")],
            [("2026-11-01T08:00:00Z", "2026-11-02T08:00:00Z", "r1"), ("2026-11-03T08:00:00Z", "2026-11-04T08:00:00Z", "r3")])

    def test_the_second_of_a_change_belongs_to_the_later_state(self) -> None:
        link, times = Link(PROCESS, "PUBLISHED_AS", ACT, {}), ["2026-11-0%dT08:00:00Z" % day for day in (1, 2, 3)]
        self.store.put_link(link, source_id=LAW, now=times[0])
        self.store.retract_links(LAW, anchor=PROCESS, side="from", relation="PUBLISHED_AS", keep=set(), now=times[1], run_id="r")
        self.store.put_link(link, source_id=LAW, now=times[2])
        self.assertEqual([self.ends("PUBLISHED_AS", at=moment) for moment in times], [[ACT], [], [ACT]])


if __name__ == "__main__":
    unittest.main()
