"""V51-RUN-03 (GIA-03): etap procesu legislacyjnego jest w dokładnie jednym wydaniu, także dopisany przez Sejm po dniach.

Pakiet wybierał etapy tylko po dacie etapu z [dzień poprzedniego zamknięcia, dzień zamknięcia]. Etap z dnia granicy był w dwóch
wydaniach, a „Prezydent podpisał ustawę” z 16 XII, dopisany przez Sejm 18 XII, w żadnym. Reguła aktów z GI-I24:
- etap z dnia granicy jest w wydaniu tylko, gdy GI odczytało go po poprzednim zamknięciu;
- etap do 7 dni starszy, odczytany dopiero w oknie, wchodzi do tego wydania; nigdy z pierwszego odczytu całego rejestru;
- brief_list (pełna lista) podaje te same pozycje co pakiet;
- pakiet budowany po zamknięciu opisuje proces z chwili zamknięcia;
- etapy z dnia wydania, odczytane na czas, są wybierane tak jak dotąd.
Dane fikcyjne, wydania zamykane 16–19 XII o 18:45 UTC, bez sieci.
"""
from __future__ import annotations

from datetime import timedelta

from tests import test_claude_v51_brief_20261220 as base
from gi_sources.adapters.sejm import SejmLegislation
from gi_sources.store import Record, utc_text

SOURCE = SejmLegislation.source_id
CLOSES = [base.NOW + timedelta(days=days) for days in range(-1, 4)]            # 16, 17, 18, 19, 20 XII
FILED = ("Projekt wpłynął do Sejmu", "2026-11-03")
SIGNED = ("Prezydent podpisał ustawę", "2026-12-16")
SENATE = ("Stanowisko Senatu", "2026-12-18")


def process(*stages, number: int = 1, decision: str | None = None) -> Record:
    return Record("sejm:10:process:%d" % number, "sejm_process", SOURCE, "10/%d" % number,
                  {"term": 10, "number": str(number), "eli": None,
                   "stages": [{"name": name, "date": day, "depth": 0, **({"decision": decision} if decision else {})} for name, day in stages]},
                  "d" * 64, title="Projekt %d" % number, document_url="https://www.sejm.gov.pl/%d" % number)


class Steps(base.Base):
    def first_import(self, at: str = "2026-12-01T10:00:00Z") -> None:
        self.store.ensure_source(SOURCE, 900)
        self.store.start_run(run_id="first", source_id=SOURCE, trigger="schedule", correlation_id="c", now=at,
                             app_version="t", parser_version="1")
        self.store.finish_run("first", now=at, status="OK", duration_ms=1, counters={}, error_code=None, error_detail=None, notes={})

    def steps(self, close, built=None) -> list[tuple[str, str]]:
        """Etapy wydania zamykanego o `close`; pełna lista musi być ta sama."""
        since = utc_text(close - timedelta(days=1))
        items = self.brief(since=since, now=built or close)["legislation"]["process_steps"]
        if built is None:
            pages = self.pages("process_steps", since=since, until=utc_text(close), size=1)
            self.assertEqual([item["canonical_id"] + item["stage"] for item in pages], [item["canonical_id"] + item["stage"] for item in items])
        return [(item["stage"], item["stage_date"]) for item in items]

    def editions(self) -> dict[int, list[str]]:
        """{dzień XII: nazwy etapów} dla kolejnych wydań 16–20 XII."""
        return {close.day: [name for name, _day in self.steps(close)] for close in CLOSES}


class EachStageInOneEdition(Steps):
    def setUp(self) -> None:
        super().setUp()
        self.first_import()
        self.put(process(FILED), now="2026-12-01T10:00:00Z")

    def test_a_stage_added_two_days_later_is_in_the_edition_that_read_it(self) -> None:
        self.put(process(FILED, SIGNED), now="2026-12-18T09:00:00Z")
        self.assertEqual(self.editions(), {16: [], 17: [], 18: [SIGNED[0]], 19: [], 20: []})

    def test_a_stage_of_the_boundary_day_is_not_repeated(self) -> None:
        self.put(process(FILED, SENATE), now="2026-12-18T10:00:00Z")
        self.assertEqual(self.editions(), {16: [], 17: [], 18: [SENATE[0]], 19: [], 20: []})

    def test_a_stage_read_after_the_cutoff_of_its_day_is_in_the_next_edition(self) -> None:
        self.put(process(FILED, SENATE), now="2026-12-18T20:00:00Z")
        self.assertEqual(self.editions(), {16: [], 17: [], 18: [], 19: [SENATE[0]], 20: []})

    def test_a_stage_read_exactly_at_the_cutoff_belongs_to_the_closing_edition(self) -> None:
        self.put(process(FILED, SENATE), now="2026-12-18T18:45:00Z")
        self.assertEqual(self.editions(), {16: [], 17: [], 18: [SENATE[0]], 19: [], 20: []})

    def test_a_later_change_of_the_record_does_not_bring_the_stage_back(self) -> None:
        self.put(process(FILED, SENATE), now="2026-12-18T10:00:00Z")
        self.put(process(FILED, SENATE, decision="nie wniósł poprawek"), now="2026-12-19T10:00:00Z")
        self.assertEqual(self.editions(), {16: [], 17: [], 18: [SENATE[0]], 19: [], 20: []})

    def test_the_same_stage_twice_on_one_day_counts_twice(self) -> None:
        self.put(process(FILED, SENATE), now="2026-12-18T10:00:00Z")
        self.put(process(FILED, SENATE, SENATE), now="2026-12-18T20:00:00Z")            # druga pozycja o tej samej nazwie
        self.assertEqual(self.steps(CLOSES[3]), [SENATE])

    def test_a_stage_older_than_seven_days_is_history(self) -> None:
        self.put(process(FILED, ("I czytanie", "2026-12-08")), now="2026-12-18T09:00:00Z")
        self.assertEqual(self.editions(), {16: [], 17: [], 18: [], 19: [], 20: []})

    def test_a_new_process_read_late_brings_its_recent_stages(self) -> None:
        self.put(process(("Projekt wpłynął do Sejmu", "2026-12-15"), number=2), now="2026-12-18T09:00:00Z")
        self.assertEqual(self.editions(), {16: [], 17: [], 18: ["Projekt wpłynął do Sejmu"], 19: [], 20: []})


class FirstImport(Steps):
    def test_the_first_read_of_the_register_is_not_news(self) -> None:
        self.put(process(FILED, SIGNED), now="2026-12-18T09:00:00Z")
        self.first_import("2026-12-18T09:30:00Z")
        self.assertEqual(self.steps(CLOSES[2]), [])
        self.put(process(FILED, SIGNED, ("Przekazano do ogłoszenia", "2026-12-16")), now="2026-12-18T12:00:00Z")
        self.assertEqual(self.steps(CLOSES[2]), [("Przekazano do ogłoszenia", "2026-12-16")])    # dopisany po pierwszym odczycie

    def test_without_a_complete_run_nothing_old_is_called_new(self) -> None:
        self.put(process(FILED, SIGNED), now="2026-12-18T09:00:00Z")
        self.assertEqual(self.steps(CLOSES[2]), [])


class StateAtTheCutoff(Steps):
    def test_a_package_built_late_describes_the_process_as_it_stood(self) -> None:
        self.first_import()
        self.put(process(FILED, SENATE), now="2026-12-18T10:00:00Z")
        self.put(process(FILED, SENATE, ("Ogłoszono", "2026-12-18"), decision="przyjęto"), now="2026-12-18T20:00:00Z")
        since, until = utc_text(CLOSES[1]), utc_text(CLOSES[2])
        page = base.briefing.brief_list(self.store, base.ADAPTERS, name="process_steps", since=since, until=until)
        self.assertEqual([(item["stage"], item["decision"], item["evidence"]["revision"]) for item in page["items"]],
                         [(SENATE[0], None, 1)])


class AsBefore(Steps):
    """Etapy z dni po dniu granicy, odczytane na czas: ta sama lista i kolejność co zapytanie z 42162e4."""

    FORMER = ("SELECT r.canonical_id, json_extract(s.value,'$.name'), json_extract(s.value,'$.date') AS day, json_extract(s.value,'$.decision') "
              "FROM records r, json_each(r.payload_json,'$.stages') s WHERE r.record_type='sejm_process' "
              "AND json_extract(s.value,'$.date')>? AND json_extract(s.value,'$.date')<=? AND json_extract(s.value,'$.depth')=0 "
              "ORDER BY day, r.canonical_id, CAST(s.key AS INTEGER)")

    def test_stages_read_on_time_are_chosen_as_before(self) -> None:
        for number in range(1, 30):
            stages = [("Etap %d" % k, "2026-12-%02d" % (10 + (number + k) % 9)) for k in range(6)]
            record = process(*stages, number=number, decision="D%d" % number)
            record.payload["stages"][2]["depth"] = 1                                     # podetapy nie są etapami
            self.put(record, now="2026-12-10T10:00:00Z")
        since, until = CLOSES[0], CLOSES[2]                                              # okno dwóch dni
        items = self.brief(since=utc_text(since), now=until)["legislation"]["process_steps"]
        former = [tuple(row) for row in self.store.db.execute(self.FORMER, ("2026-12-16", "2026-12-18"))]
        self.assertGreater(len(former), 30)
        self.assertEqual([(item["canonical_id"], item["stage"], item["stage_date"], item["decision"]) for item in items], former)


if __name__ == "__main__":
    import unittest
    unittest.main()
