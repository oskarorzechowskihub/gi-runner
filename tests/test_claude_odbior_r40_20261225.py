"""Odbiór V51 R40: układy, w których powtórzony rekord nadal dawał rewizje bez końca, zostawiał powiązania odrzuconej wersji
albo sprzeczne wartości uchodziły za „bez zmian”. Dane TEST_FIXTURE, bez sieci."""
from __future__ import annotations

import json
import sys
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_claude_r42_strony_wdi_20261221 as wdi  # noqa: E402
import test_v51_r40_04_bdl_wszystkie_odrzucone_20261225 as bdl  # noqa: E402
from gi_sources.adapters.eli import EliLegalActs  # noqa: E402
from gi_sources.adapters.governments import FederalRegisterDocuments  # noqa: E402
from gi_sources.adapters.gus_bdl import GusBdlRegional  # noqa: E402
from gi_sources.adapters.worldbank import WorldBankCoreIndicators  # noqa: E402
from gi_sources.store import StoreError  # noqa: E402
from tests.test_claude_review_sources_20261218 import SEJM, SejmCase, StoreCase, reply  # noqa: E402

DU = "eli:DU/2026/100"


def act(title: str, change: str, changed_act: str | None = None) -> dict:
    return {"ELI": "DU/2026/100", "address": "WDU20260000100", "title": title, "promulgation": "2026-11-20", "changeDate": change,
            "references": {"Akty zmienione": [{"id": changed_act}] if changed_act else []}}


def listing(*items: dict):
    return reply({"count": len(items), "items": list(items), "offset": 0, "totalCount": len(items)})


class OneActTwiceInOneAnswer(StoreCase):
    def runs(self, *items: dict) -> list[int]:
        """Four runs on the same answer: revisions made by each of them."""
        self.source.on(r"/eli/acts/search\?publisher=MP", listing())
        self.source.on(r"/eli/acts/search\?publisher=DU", listing(*items))
        self.source.on(r"/eli/changes/acts\?", listing())
        made = []
        for _ in range(4):
            made.append(self.run_adapter(EliLegalActs()).counters["records_revised"])
            self.clock.advance(7200)
        return made

    def test_a_change_stated_in_the_future_does_not_alternate_with_the_real_one(self) -> None:
        self.assertEqual(self.runs(act("A", "2026-11-24T12:00:00"), act("B", "2027-11-24T12:00:00")), [0, 0, 0, 0])
        self.assertEqual(self.store.record(DU)["title"], "A")

    def test_an_older_repeat_of_the_same_content_does_not_lower_the_stated_change(self) -> None:
        made = self.runs(act("A", "2026-11-24T12:00:00"), act("A", "2026-11-24T10:00:00"), act("B", "2026-11-24T12:00:00"))
        self.assertEqual(made, [0, 0, 0, 0])

    def test_a_rejected_version_leaves_no_links(self) -> None:
        self.runs(act("A", "2026-11-24T12:00:00", "DU/2020/1"), act("B", "2026-11-24T12:00:00", "DU/2020/2"))
        self.assertEqual([row[0] for row in self.store.db.execute("SELECT to_id FROM links")], ["eli:DU/2020/1"])


class TwoAnswersWithoutAStatedChange(StoreCase):
    def test_a_document_changed_between_two_pages_keeps_the_later_title(self) -> None:
        def page(title: str, following: str | None):
            return reply({"results": [{"document_number": "2026-1", "type": "Notice", "title": title, "publication_date": "2026-11-24",
                                       "html_url": "https://www.federalregister.gov/documents/x/2026-1/x", "agencies": [], "abstract": ""}],
                          "next_page_url": following})
        self.source.on(r"documents\.json", page("Tytuł przed zmianą", "https://www.federalregister.gov/api/v1/documents.json?page=2"))
        self.source.on(r"page=2", page("Tytuł po zmianie", None))
        result = self.run_adapter(FederalRegisterDocuments())
        self.assertEqual((result.counters["rejected"], self.store.record("usfr:2026-1")["title"]), (0, "Tytuł po zmianie"))


class MembersOfParliament(SejmCase):
    def test_a_rejected_version_of_a_member_leaves_no_club(self) -> None:
        from gi_sources.adapters.sejm import SejmMembers
        member = {"id": 1, "firstLastName": "Jan Testowy", "active": True}
        self.source.on(SEJM + r"/term10/MP$", reply([dict(member, club="K1"), dict(member, club="K2")]))
        self.source.on(SEJM + r"/term10/clubs$", reply([]))
        self.run_adapter(SejmMembers())
        self.assertEqual([row[0] for row in self.store.db.execute("SELECT to_id FROM links")], ["sejm:10:club:K1"])


class Prints(SejmCase):
    def test_a_rejected_version_of_a_print_leaves_no_link_and_the_next_print_is_kept(self) -> None:
        from gi_sources.adapters.sejm import SejmLegislation

        def item(number: str, title: str, process: str) -> dict:
            return {"number": number, "title": title, "changeDate": "2026-11-24T10:00:00", "deliveryDate": "2026-11-23",
                    "documentDate": "2026-11-22", "attachments": [number + ".pdf"], "processPrint": [process]}
        self.source.on(SEJM + r"/term10/processes\?", reply([]))
        self.source.on(SEJM + r"/term10/prints$", reply([item("100", "A", "100"), item("100", "B", "200"), item("101", "C", "101")]))
        result = self.run_adapter(SejmLegislation())
        self.assertEqual((result.counters["rejected"], self.store.record("sejm:10:print:100")["title"]), (1, "A"))
        links = sorted(tuple(row) for row in self.store.db.execute("SELECT from_id, to_id FROM links"))
        self.assertEqual(links, [("sejm:10:print:100", "sejm:10:process:100"), ("sejm:10:print:101", "sejm:10:process:101")])


class WorldBankValues(wdi.review.StoreCase):
    def go(self, rows) -> tuple:
        adapter = WorldBankCoreIndicators()
        self.source.on(r"/v2/country\?format=json", wdi.reply(wdi.ECONOMIES))
        for code in adapter.INDICATORS:
            self.source.on(r"/indicator/" + code.replace(".", r"\.") + r"\?", wdi.page(code, rows(code)))
        result = self.run_adapter(adapter)
        due = datetime.fromisoformat(self.store.source_state(adapter.source_id)["next_due_at"]) - self.clock.now()
        return result.status, json.loads(self.store.runs(adapter.source_id, 1)[0]["notes_json"]).get("partial_reason"), due.total_seconds()

    def test_values_that_all_contradict_each_other_are_not_no_change(self) -> None:
        status, reason, _ = self.go(lambda code: [wdi.row(code, value=1.0), wdi.row(code, value=2.0)])
        self.assertEqual((status, reason, self.count("SELECT COUNT(*) FROM observations")), ("PARTIAL", "ALL_ROWS_REJECTED", 0))

    def test_rejected_rows_wait_for_the_regular_run(self) -> None:
        status, _, due = self.go(lambda code: [dict(wdi.row(code), value="1.0")])
        self.assertEqual(status, "PARTIAL")
        self.assertGreater(due, WorldBankCoreIndicators.schedule.interval_seconds * 0.9)


class RegionalValues(bdl.AllBdlValuesRejected):
    def test_rejected_values_wait_for_the_regular_run(self) -> None:
        self.serve("10.5")
        self.run_adapter(GusBdlRegional())
        due = datetime.fromisoformat(self.store.source_state(GusBdlRegional.source_id)["next_due_at"]) - self.clock.now()
        self.assertGreater(due.total_seconds(), GusBdlRegional.schedule.interval_seconds * 0.9)

    def test_some_values_rejected_and_some_kept_is_not_partial(self) -> None:
        self.serve(10.5)
        data = self.source.routes[0][1][0]

        def one_bad(url, match):
            answer = json.loads(data(url, match).body)
            answer["results"][0]["values"].append({"year": "2023", "val": "9.5", "attrId": 1})
            return bdl.base.reply(answer)
        self.source.on(r"/data/by-variable/(\d+)\?.*unit-level=(\d)", one_bad)
        result = self.run_adapter(GusBdlRegional())
        self.assertEqual((result.status, result.counters["rejected"] > 0), ("OK", True))


class KeptOnlyWhenStored(StoreCase):
    """The rule remembers what the store holds: nothing of a rolled back unit or of a refused write."""

    def context(self, body) -> None:
        from gi_sources.adapters.governments import GovUkPressReleases
        adapter = GovUkPressReleases()
        with patch.object(type(adapter), "run", lambda _self, ctx: body(ctx)):
            result = self.run_adapter(adapter)
        self.assertEqual((result.status, result.counters["rejected"]), ("OK", 0))
        self.assertEqual([row[0] for row in self.store.db.execute("SELECT title FROM records")], ["B"])

    @staticmethod
    def record(title: str):
        from gi_sources.store import Record
        return Record(canonical_id="govuk:news:x", record_type="gov_press_release", source_id="govuk-press-releases", source_record_id="x",
                      payload={}, response_sha256="a" * 64, title=title, document_url="https://www.gov.uk/x", api_url="https://www.gov.uk/x")

    def test_a_rolled_back_unit_is_forgotten(self) -> None:
        def body(ctx) -> None:
            with self.assertRaises(ValueError), ctx.unit():
                ctx.put_record(self.record("A"))
                raise ValueError
            self.assertEqual(ctx.put_record(self.record("B")), "NEW")
        self.context(body)

    def test_a_refused_write_is_forgotten(self) -> None:
        def body(ctx) -> None:
            with patch.object(ctx.store, "put_record", side_effect=StoreError("CANONICAL_ID_CONFLICT")), self.assertRaises(StoreError):
                ctx.put_record(self.record("A"))
            self.assertEqual(ctx.put_record(self.record("B")), "NEW")
        self.context(body)


if __name__ == "__main__":
    unittest.main()
