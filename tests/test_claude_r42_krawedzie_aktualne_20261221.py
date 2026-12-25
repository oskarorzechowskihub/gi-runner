"""GI-I38: korekta relacji w źródle wycofuje aktualną krawędź grafu, wcześniejszy odczyt zachowuje ówczesną wiedzę.

Przyczyna (audyt Codexa, runda 4, 21 XII 2026): magazyn miał dla krawędzi wyłącznie UPSERT (SourceStore.put_link), a odczyty
(links_from/links_to, zapytania pakietu redakcyjnego) zwracały każdą krawędź od jej pierwszego pojawienia się. Kiedy pełny
rekord źródła przestawał podawać powiązanie (akt ELI z `prints=[]` po wcześniejszym druku 123, poseł przeniesiony z klubu A do
B), stara krawędź zostawała aktualna obok nowej: cykl legislacyjny procesu 123 dalej pokazywał publikację aktu, a pakiet
redakcyjny łączył akt ze sprawą procesu.

Oczekiwanie (zapisane przed poprawką; dane fikcyjne, zegar od 25 XI 2026 09:00 w Warszawie, bez sieci):
- ELI: akt DU/2026/100 z drukiem 123 (kadencja 10), potem pełny rekord z jawnym `prints=[]` — aktualny odczyt bez
  PUBLISHED_AS, odczyt na chwilę pierwszego przebiegu z nim; druk wraca — krawędź znowu aktualna, przerwa zostaje w historii;
- odpowiedź niepełna (brak pola `prints`, wadliwa pozycja listy, brak `references`, grupa ucięta przez źródło) niczego
  nie wycofuje; grupa odwołań jawnie pusta wycofuje swoje krawędzie;
- posłowie: klub A, potem B — aktualnie tylko B, wcześniej A; rekord bez pola `club` nie wycofuje B;
- krawędź podana także przez niezależne źródło (proces Sejmu z polem ELI) zostaje aktualna, gdy ELI ją wycofa;
- stara kopia odpowiedzi po stronie źródła (OLDER_VERSION, V51 R36) nie jest aktualnym rekordem, więc ani nie wycofuje
  krawędzi, ani jej nie przywraca (odbiór 25 XII 2026: bez tego akt z drukiem 456 zostawał przy dawnym druku 123);
- cykl legislacyjny (api.process_lifecycle) i grupowanie spraw w pakiecie redakcyjnym po korekcie; wydanie sprzed korekty
  nadal grupuje tak, jak wtedy;
- magazyn sprzed poprawki (bez tabeli okresów) otwiera się bez zmiany wersji schematu, wszystkie dawne krawędzie aktualne,
  kopia przechodzi kontrolę przywracania (dodatkowa tabela).
"""
from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import test_claude_review_sources_20261218 as review  # noqa: E402
from gi_sources.adapter import RunContext  # noqa: E402
from gi_sources.adapters.eli import EliLegalActs  # noqa: E402
from gi_sources.adapters.sejm import SejmMembers, process_record  # noqa: E402
from gi_sources.api import process_lifecycle  # noqa: E402
from gi_sources.newsroom import build_feed  # noqa: E402
from gi_sources.store import SCHEMA, SCHEMA_VERSION, Link, SourceStore  # noqa: E402
from runner import dbstore  # noqa: E402

reply = review.reply
ELI_SOURCE, PROCESS_SOURCE = "sejm-eli-legal-acts", "sejm-legislative-processes"
ACT_ID, PROCESS_ID = "eli:DU/2026/100", "sejm:10:process:123"
ACT = {"ELI": "DU/2026/100", "address": "WDU20260000100", "title": "Ustawa fikcyjna", "promulgation": "2026-11-25",
       "inForce": "IN_FORCE", "changeDate": "2026-11-25T08:00:00", "prints": [{"term": 10, "number": "123"}]}
EMPTY = {"count": 0, "items": [], "offset": 0, "totalCount": 0}
DROPPED = object()


def act(**changes) -> dict:
    item = dict(ACT)
    for key, value in changes.items():
        if value is DROPPED:
            item.pop(key, None)
        else:
            item[key] = value
    return item


def page(items: list) -> dict:
    return {"count": len(items), "items": items, "offset": 0, "totalCount": len(items)}


def mp(club=DROPPED) -> dict:
    item = {"id": 17, "firstLastName": "Jan Fikcyjny", "lastFirstName": "Fikcyjny Jan", "active": True}
    if club is not DROPPED:
        item["club"] = club
    return item


class CurrentEdges(review.StoreCase):
    def eli(self, item: dict, status: str = "OK") -> str:
        """One ELI run whose DU listing gives `item` (MP listing and the change feed are empty)."""
        self.source.on(r"/eli/acts/search\?publisher=DU", reply(page([item])))
        self.source.on(r"/eli/acts/search\?publisher=MP", reply(EMPTY))
        self.source.on(r"/eli/changes/acts\?", reply(EMPTY))
        result = self.run_adapter(EliLegalActs())
        self.assertEqual(result.status, status, self.notes(ELI_SOURCE))
        moment = self.now_text()
        self.clock.advance(3600)
        return moment

    def members(self, item: dict) -> str:
        self.source.on(r"/sejm/term$", reply([{"num": 10, "current": True, "from": "2023-11-13"}]))
        self.source.on(r"/sejm/term10/MP$", reply([item]))
        self.source.on(r"/sejm/term10/clubs$", reply([{"id": "A", "name": "Klub A"}, {"id": "B", "name": "Klub B"}]))
        result = self.run_adapter(SejmMembers())
        self.assertEqual(result.status, "OK", self.notes("sejm-members"))
        moment = self.now_text()
        self.clock.advance(86400)
        return moment

    def published(self, **at) -> list[str]:
        return [link["from_id"] for link in self.store.links_to(ACT_ID, **at) if link["relation"] == "PUBLISHED_AS"]

    def amends(self, **at) -> list[str]:
        return [link["to_id"] for link in self.store.links_from(ACT_ID, **at) if link["relation"] == "AMENDS"]

    def clubs(self, **at) -> list[str]:
        return [link["to_id"] for link in self.store.links_from("sejm:10:mp:17", **at) if link["relation"] == "MEMBER_OF_CLUB"]

    # ------------------------------------------------------------------ ELI

    def test_print_removed_by_the_source_is_no_current_publication(self) -> None:
        first = self.eli(act())
        self.assertEqual(self.published(), [PROCESS_ID])
        second = self.eli(act(prints=[], changeDate="2026-11-25T10:00:00"))
        self.assertEqual(self.store.record(ACT_ID)["payload"]["prints"], [])
        self.assertEqual(self.published(), [])                                   # aktualnie: brak powiązania
        self.assertEqual(self.published(at=first), [PROCESS_ID])                 # ówczesna wiedza zachowana
        self.assertEqual(self.published(at=second), [])
        self.assertEqual(self.count("SELECT COUNT(*) FROM links"), 1)           # nic nie usunięto
        notes = json.loads(self.store.runs(ELI_SOURCE, 1)[0]["notes_json"])
        self.assertEqual(notes.get("links_retracted"), 1, notes)
        # druk wraca: krawędź znowu aktualna, przerwa zostaje w historii
        third = self.eli(act(changeDate="2026-11-25T12:00:00"))
        self.assertEqual(self.published(), [PROCESS_ID])
        self.assertEqual(self.published(at=second), [])
        self.assertEqual(self.published(at=third), [PROCESS_ID])

    def test_incomplete_answer_retracts_nothing(self) -> None:
        self.eli(act(references={"Akty zmienione": [{"id": "DU/2020/5"}]}))
        self.assertEqual((self.published(), self.amends()), ([PROCESS_ID], ["eli:DU/2020/5"]))
        for item in (act(prints=DROPPED, references=DROPPED),                         # pola nieobecne
                     act(prints=[{"term": "10", "number": "123"}], references={"Akty zmienione": [{"id": "?"}]}),
                     act(prints=None, references={"Akty zmienione": [{"id": "DU/2020/%d" % n} for n in range(100, 140)]
                                                                     + [{"id": "DU/2020/5"}]})):
            with self.subTest(item=sorted(item)):
                self.eli(item)
                self.assertEqual(self.published(), [PROCESS_ID])
                self.assertIn("eli:DU/2020/5", self.amends())
        # grupa jawnie pusta (słownik odwołań bez niej) jest pełną odpowiedzią: odwołanie wycofane
        self.eli(act(references={"Podstawa prawna": [{"id": "DU/2019/1"}]}))
        self.assertEqual(self.amends(), [])
        self.assertEqual([link["to_id"] for link in self.store.links_from(ACT_ID) if link["relation"] == "HAS_LEGAL_BASIS"],
                         ["eli:DU/2019/1"])

    def test_link_kept_by_an_independent_source_stays_current(self) -> None:
        first = self.eli(act())
        # proces Sejmu podaje to samo powiązanie w swoim rekordze (pole ELI)
        record, links = process_record(10, {"number": "123", "title": "Projekt fikcyjny", "changeDate": "2026-11-25T10:00:00",
                                            "processStartDate": "2026-11-03", "documentDate": "2026-11-03",
                                            "ELI": "DU/2026/100", "stages": []}, "b" * 64, "process")
        self.assertIn(("PUBLISHED_AS", ACT_ID), [(link.relation, link.to_id) for link in links])
        for link in links:
            self.store.put_link(link, source_id=PROCESS_SOURCE, now=self.now_text())
        self.eli(act(prints=[], changeDate="2026-11-25T10:00:00"))
        self.assertEqual(self.published(), [PROCESS_ID])                         # nadal potwierdzone przez proces
        self.assertEqual(self.published(at=first), [PROCESS_ID])                 # a wtedy: przez samo ELI

    def test_link_first_stated_by_another_source_is_not_retracted(self) -> None:
        """Krawędź zapisana najpierw przez proces Sejmu: akt ELI z pustą listą druków jej nie podał, więc jej nie wycofuje."""
        self.store.put_link(Link(PROCESS_ID, "PUBLISHED_AS", ACT_ID, {}), source_id=PROCESS_SOURCE, now=self.now_text())
        self.eli(act(prints=[]))
        self.assertEqual(self.published(), [PROCESS_ID])
        self.assertEqual(self.count("SELECT COUNT(*) FROM link_periods"), 0)

    def test_stale_copy_of_the_answer_neither_retracts_nor_restores(self) -> None:
        older = act(references={"Akty zmienione": [{"id": "DU/2020/5"}]})
        newer = act(prints=[{"term": 10, "number": "456"}], references={"Akty zmienione": [{"id": "DU/2020/6"}]},
                    changeDate="2026-11-25T08:30:00")
        expected = (["sejm:10:process:456"], ["eli:DU/2020/6"])
        self.eli(older)
        self.eli(newer)
        self.assertEqual((self.published(), self.amends()), expected)
        self.eli(older, "OK_NO_CHANGE")                                          # stara kopia u źródła
        self.assertIn("456", json.dumps(self.store.record(ACT_ID)["payload"]["prints"]))
        self.assertEqual((self.published(), self.amends()), expected)
        self.eli(newer, "OK_NO_CHANGE")
        self.assertEqual((self.published(), self.amends()), expected)

    def test_retraction_of_a_failed_unit_leaves_no_trace(self) -> None:
        self.eli(act())
        put_record = RunContext.put_record

        def broken(ctx, record):
            if record.canonical_id.endswith("/101"):
                raise sqlite3.OperationalError("disk I/O error")
            return put_record(ctx, record)
        items = [act(prints=[], changeDate="2026-11-25T08:30:00"), act(ELI="DU/2026/101", address="WDU20260000101", prints=[])]
        self.source.on(r"/eli/acts/search\?publisher=DU", reply(page(items)))
        with mock.patch.object(RunContext, "put_record", broken):
            self.assertTrue(self.run_adapter(EliLegalActs()).status.startswith("FAILED"))
        self.assertEqual(self.published(), [PROCESS_ID])
        self.assertEqual(self.count("SELECT COUNT(*) FROM link_periods WHERE valid_to IS NOT NULL"), 0)
        self.assertNotIn("links_retracted", self.store.runs(ELI_SOURCE, 1)[0]["notes_json"] or "")

    # ------------------------------------------------------------------ Sejm members

    def test_club_change_leaves_one_current_club(self) -> None:
        first = self.members(mp("A"))
        self.assertEqual(self.clubs(), ["sejm:10:club:A"])
        second = self.members(mp("B"))
        self.assertEqual(self.store.record("sejm:10:mp:17")["payload"]["club"], "B")
        self.assertEqual(self.clubs(), ["sejm:10:club:B"])
        self.assertEqual(self.clubs(at=first), ["sejm:10:club:A"])
        self.assertEqual(self.clubs(at=second), ["sejm:10:club:B"])
        self.members(mp())                                                       # rekord bez pola club
        self.assertEqual(self.clubs(), ["sejm:10:club:B"])

    def test_leftover_club_of_an_unchanged_record_is_a_change_of_the_run(self) -> None:
        """Tak wygląda pierwszy odczyt po migracji: rekord bez zmian, a z dawnych czasów zostały dwa kluby."""
        self.members(mp("B"))
        self.store.put_link(Link("sejm:10:mp:17", "MEMBER_OF_CLUB", "sejm:10:club:A", {}), source_id="sejm-members",
                            now="2026-11-01T08:00:00Z")
        self.assertEqual(self.clubs(), ["sejm:10:club:A", "sejm:10:club:B"])
        self.members(mp("B"))                                                    # status OK, nie OK_NO_CHANGE
        self.assertEqual(self.clubs(), ["sejm:10:club:B"])

    # ------------------------------------------------------------------ consumers

    def test_lifecycle_after_the_correction(self) -> None:
        record, _links = process_record(10, {"number": "123", "title": "Projekt fikcyjny", "changeDate": "2026-11-25T08:00:00",
                                             "processStartDate": "2026-11-03", "documentDate": "2026-11-03", "stages": []},
                                        "b" * 64, "process")
        self.store.put_record(record, run_id="fixture", now=self.now_text(), parser_version="1", rights_ref="fixture")
        self.eli(act())
        self.assertIn("DU/2026/100", json.dumps(process_lifecycle(self.store, self.store.record(PROCESS_ID), today=self.clock.now().date())))
        self.eli(act(prints=[], changeDate="2026-11-25T10:00:00"))
        self.assertNotIn("DU/2026/100", json.dumps(process_lifecycle(self.store, self.store.record(PROCESS_ID), today=self.clock.now().date())))

    def test_newsroom_groups_by_the_links_valid_then(self) -> None:
        self.eli(act())                                                          # 25 XI 09:00 (Warszawa)
        self.clock.advance(20 * 3600)
        self.eli(act(prints=[], changeDate="2026-11-26T08:00:00"))               # 26 XI ok. 06:00 (Warszawa)
        now = self.clock.now()

        def cases(edition: date) -> list[str]:
            feed = build_feed(self.store, {}, edition=edition, now=now)
            return [case["case_id"] for case in feed["cases"] if ACT_ID in case["items"]]
        self.assertEqual(cases(date(2026, 11, 25)), ["gi-case:" + PROCESS_ID])     # wydanie sprzed korekty: jak wtedy
        self.assertEqual(cases(date(2026, 11, 26)), ["gi-case:" + ACT_ID])         # po korekcie: akt bez sprawy procesu

    def test_newsroom_case_of_the_process_names_only_valid_links(self) -> None:
        """Drugi akt tego samego procesu trzyma sprawę procesu; akt, któremu źródło odebrało druk, nie jest jej częścią ani historią."""
        other_id = "eli:DU/2026/101"
        self.eli(act())
        self.clock.advance(20 * 3600)
        self.eli(act(ELI="DU/2026/101", address="WDU20260000101", changeDate="2026-11-26T08:00:00", promulgation="2026-11-26"))

        def case() -> dict:
            feed = build_feed(self.store, {ELI_SOURCE: EliLegalActs()}, edition=date(2026, 11, 26), now=self.clock.now())
            return next(case for case in feed["cases"] if other_id in case["items"])
        before = case()
        self.assertEqual((before["case_id"], sorted(before["linked_records"])), ("gi-case:" + PROCESS_ID, [ACT_ID, other_id]))
        self.assertIn(ACT_ID, json.dumps(before["related_earlier"]))
        self.eli(act(prints=[], changeDate="2026-11-26T08:30:00"))
        after = case()
        self.assertEqual((after["case_id"], after["linked_records"]), ("gi-case:" + PROCESS_ID, [other_id]))
        self.assertNotIn(ACT_ID, json.dumps(after["related_earlier"]))

    def test_package_names_the_sources_of_the_links_valid_then(self) -> None:
        """Pakiet dnia bierze źródło powiązania dla rekordu, którego baza nie ma (tu: procesu). Po korekcie już go nie wymienia."""
        tools = Path(__file__).resolve().parents[1] / "tools"
        spec = importlib.util.spec_from_file_location("build_cloud_gi_package_i38", tools / "Build-CloudGiPackage.py")
        module = importlib.util.module_from_spec(spec)
        sys.path.insert(0, str(tools))
        try:
            spec.loader.exec_module(module)
        finally:
            sys.path.remove(str(tools))
        before = self.eli(act())
        self.clock.advance(20 * 3600)
        self.eli(act(prints=[], changeDate="2026-11-26T08:00:00"))
        after = self.now_text()

        def sources(until: str) -> list[str]:
            feed = {"window": {"effective_until": until}, "cases": [{"case_id": "gi-case:" + ACT_ID, "linked_records": [PROCESS_ID]}]}
            return next(iter(module.package_cases(feed, self.store)))["_record_sources"][PROCESS_ID]
        self.assertEqual(sources(before), ["sejm-eli-legal-acts"])
        self.assertEqual(sources(after), [])


class StoreBeforeTheFix(unittest.TestCase):
    """A store written before the fix (no table of link periods) keeps working: same schema version, every edge current."""

    def setUp(self) -> None:
        import shutil
        import tempfile
        self.directory = Path(tempfile.mkdtemp(prefix="gi-r42-i38-"))
        self.addCleanup(shutil.rmtree, self.directory, True)
        self.path = self.directory / "old.sqlite3"
        con = sqlite3.connect(self.path)
        con.executescript(SCHEMA + "INSERT INTO meta VALUES('data_nature','TEST_FIXTURE');PRAGMA user_version=%d;" % SCHEMA_VERSION)
        con.execute("INSERT INTO links VALUES(?,?,?,?,?,?,?,?)", ("sejm:10:mp:17", "MEMBER_OF_CLUB", "sejm:10:club:A",
                                                                 "CONFIRMED_BY_IDENTIFIER", "{}", "sejm-members",
                                                                 "2026-11-25T08:00:00Z", "2026-11-25T08:00:00Z"))
        con.commit()
        con.close()

    def tables(self, con) -> set[str]:
        return {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}

    def test_read_only_store_without_the_table(self) -> None:
        with SourceStore(self.path, readonly=True) as store:
            self.assertEqual([link["to_id"] for link in store.links_from("sejm:10:mp:17")], ["sejm:10:club:A"])
            self.assertEqual(len(store.links_from("sejm:10:mp:17", at="2026-11-25T08:00:00Z")), 1)
            self.assertEqual(store.links_from("sejm:10:mp:17", at="2026-11-25T07:59:59Z"), [])
        con = sqlite3.connect(self.path)
        self.assertNotIn("link_periods", self.tables(con))                        # odczyt niczego nie zmienia
        con.close()

    def test_writer_adds_the_table_without_a_new_schema_version(self) -> None:
        with SourceStore(self.path) as store:
            self.assertEqual(store.db.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
            self.assertIn("link_periods", self.tables(store.db))
            self.assertEqual([link["to_id"] for link in store.links_from("sejm:10:mp:17")], ["sejm:10:club:A"])
            store.put_link(Link("sejm:10:mp:17", "MEMBER_OF_CLUB", "sejm:10:club:B", {}), source_id="sejm-members",
                           now="2026-11-26T08:00:00Z")
            self.assertEqual(store.retract_links("sejm-members", anchor="sejm:10:mp:17", side="from", relation="MEMBER_OF_CLUB",
                                                 keep={"sejm:10:club:B"}, now="2026-11-26T08:00:00Z", run_id="r"), 1)
            self.assertEqual([link["to_id"] for link in store.links_from("sejm:10:mp:17")], ["sejm:10:club:B"])
            for change in ("DELETE FROM link_periods", "UPDATE link_periods SET valid_from='2020-01-01T00:00:00Z'"):
                with self.assertRaises(sqlite3.DatabaseError):                     # historia ważności tylko dopisywana
                    store.db.execute(change)
        with SourceStore(self.path) as again:                                       # drugie otwarcie: bez zmian
            self.assertEqual([link["to_id"] for link in again.links_from("sejm:10:mp:17")], ["sejm:10:club:B"])
        report = dbstore.check_gi_db(self.path.read_bytes(), nature="TEST_FIXTURE")
        self.assertEqual(report["user_version"], SCHEMA_VERSION)
        self.assertEqual(report["extra_tables"], ["link_periods"])
        self.assertEqual(report["tables"]["links"], 2)


if __name__ == "__main__":
    unittest.main()
