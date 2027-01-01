"""V51-RUN-05 (GIA-10): eksport zamkniętego wydania ma wartości i etapy z chwili zamknięcia, a nie z chwili budowy.

Przyczyna: portal_export._build_export brał wydarzenia i sprawy z planu wydania (stan na 20:45), ale wskaźniki krajów, listę procesów
Sejmu i ich etapy z bazy takiej, jaką zastał. Wydanie z 17 XII zbudowane 18 XII o 11:00 (Project-GiDrive.py dopuszcza 36 h opóźnienia)
miało przegląd z 17 XII i obok niego liczbę za okres, który źródło podało dopiero 18 XII.

Oczekiwanie (zapisane przed poprawką; dane fikcyjne, bez sieci):
- to samo zamknięte wydanie zbudowane później ma te same kraje, obszary, przegląd i legislację; nowe odczyty są w następnym wydaniu;
- korekta wartości i zmiana procesu, powiązania, aktu albo projektu RM po zamknięciu nie zmieniają wydania;
- wydanie otwarte opisuje chwilę budowy, jak dotąd; odczyt przebiegu, który przeszedł przez 20:45, należy do następnego;
- zestaw pól się nie zmienia, więc czytnik Portalu (kontrakt v2) przyjmuje eksport tak jak wcześniej;
- baza w starym układzie (bez okresów powiązań) daje ten sam wynik.
"""
from __future__ import annotations

import json
import sys
import unittest
from datetime import date, datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from gi_sources import portal_contract_v2, portal_export  # noqa: E402
from gi_sources.lifecycle import ELI_SOURCE, GOV_SOURCE, SEJM_SOURCE  # noqa: E402
from gi_sources.store import Link, Observation, Record, Series, SourceStore  # noqa: E402
from test_claude_r42_dowody_statystyk_20261221 import LATER, StatBase  # noqa: E402
from test_claude_v51_newsroom_20261220 import EDITION, GOOD, NOW, Base  # noqa: E402

BEFORE = "2026-12-17T10:00:00Z"
AFTER = "2026-12-18T08:00:00Z"
MORNING = datetime(2026, 12, 18, 10, 0, tzinfo=timezone.utc)        # 11:00 w Warszawie, wydanie z 17 XII jest od 14 h zamknięte
SERIES = "fixture:rate:PL"
SEJM = (SEJM_SOURCE, ELI_SOURCE, GOV_SOURCE)


def content(result: dict) -> dict:
    return {key: result[key] for key in ("edition_date", "window", "plan_status", "overview", "topics", "countries", "areas",
                                         "companies", "legislation")}


class Values(StatBase):
    def export(self, now: datetime, edition: date | None = EDITION) -> dict:
        return portal_export.build_export(self.store, self.adapters, now=now, edition=edition, permitted=set(self.SOURCES))

    def observe(self, period: str, value: str, now: str, run_id: str = "later", start: str | None = None) -> None:
        self.store.put_observation(Observation(SERIES, period, start or period + "-01", period + "-28", value, LATER),
                                   run_id=run_id, now=now)

    def shown(self, result: dict) -> tuple:
        entry = result["countries"]["PL"]["indicators"][0]
        return entry["period"], entry["value"], entry["previous_period"], entry["previous_value"], entry["revision"]

    def test_values_read_the_next_morning_are_not_in_the_closed_edition(self) -> None:
        self.series()
        evening = self.export(NOW)
        self.observe("2026-10", "15", AFTER)                 # korekta pokazanej wartości
        self.observe("2026-11", "99", AFTER)                 # i nowy okres
        again = self.export(MORNING)
        self.assertEqual(self.shown(again), ("2026-10", "14", "2026-09", "12", 1))
        self.assertEqual(content(again), content(evening))
        self.assertEqual(self.shown(self.export(MORNING, date(2026, 12, 18))), ("2026-11", "99", "2026-10", "15", 1))

    def test_a_series_first_read_after_the_cutoff_waits_for_its_edition(self) -> None:
        self.series()
        self.series("fixture:rate:DE", geo="DE")
        self.store.put_series(Series("fixture:late:FR", "src-a", "fixture:late:FR", "Późna", "%", "M", "FR", "LEVEL",
                                     "https://src-a.gov.pl/dane"), now=AFTER, parser_version="1", rights_ref="fixture")
        self.store.put_observation(Observation("fixture:late:FR", "2026-11", "2026-11-01", "2026-11-30", "3", LATER),
                                   run_id="later", now=AFTER)
        self.assertEqual(sorted(self.export(MORNING)["countries"]), ["DE", "PL"])
        self.assertEqual(sorted(self.export(MORNING, date(2026, 12, 18))["countries"]), ["DE", "FR", "PL"])

    def test_a_reading_of_a_run_that_crossed_the_cutoff_belongs_to_the_next_edition(self) -> None:
        # Jak w pakiecie redakcyjnym: wartość zapisana o 20:44, ogłoszona (OBSERVATION_NEW) dopiero na końcu przebiegu o 20:50.
        self.series()
        self.store.start_run(run_id="crossing", source_id="src-a", trigger="schedule", correlation_id="c",
                             now="2026-12-17T19:43:00Z", app_version="t", parser_version="1")
        self.observe("2026-11", "99", "2026-12-17T19:44:00Z", run_id="crossing")
        self.store.add_change(now="2026-12-17T19:50:00Z", run_id="crossing", source_id="src-a", kind="OBSERVATION_NEW",
                              entity_kind="series", entity_id=SERIES, record_type=None, title=None,
                              detail={"period_start": "2026-11-01"})
        self.assertEqual(self.shown(self.export(MORNING))[:2], ("2026-10", "14"))
        self.assertEqual(self.shown(self.export(MORNING, date(2026, 12, 18)))[:2], ("2026-11", "99"))

    def test_an_open_edition_describes_the_present(self) -> None:
        self.series()
        self.observe("2026-11", "99", "2026-12-17T18:00:00Z")
        open_now = self.export(datetime(2026, 12, 17, 18, 30, tzinfo=timezone.utc))
        self.assertEqual(open_now["plan_status"], "OPEN_BEFORE_CUTOFF")
        self.assertEqual(self.shown(open_now), ("2026-11", "99", "2026-10", "14", 1))

    def test_the_portal_contract_sees_the_same_fields(self) -> None:
        self.series()
        evening = self.export(NOW)
        self.observe("2026-11", "99", AFTER)
        again = self.export(MORNING)

        def fields(value: object, path: str = "") -> set[str]:
            if isinstance(value, dict):
                return {path + "/" + key for key in value} | {f for key, item in value.items() for f in fields(item, path + "/" + key)}
            return {f for item in value for f in fields(item, path + "[]")} if isinstance(value, list) else set()
        self.assertEqual(fields(again), fields(evening))
        index = {key: value for key, value in again.items() if key not in ("countries", "areas")}
        index |= {"generation": 7, "countries_available": ["PL"], "areas_available": []}
        upgraded = portal_contract_v2.upgrade(index, now=MORNING)
        self.assertEqual(portal_contract_v2.validate_v2(upgraded), upgraded)
        self.assertEqual(upgraded["window"]["until"], "2026-12-17T19:45:00Z")


class Phases(Base):
    SOURCES = SEJM

    def process(self, number: str = "1", at: str = BEFORE, updated: str | None = None, **payload: object) -> None:
        self.put(Record("sejm:10:process:" + number, "sejm_process", SEJM_SOURCE, number,
                        {"term": 10, "number": number, "document_date": "2026-12-15", "document_type": "projekt ustawy",
                         "document_type_code": "BILL", "stages": [], **payload}, GOOD, title="Proces " + number,
                        document_url="https://sejm.gov.pl/" + number, source_updated_at=updated), at)

    def act(self, at: str, effective_from: str | None = None) -> None:
        self.put(Record("eli:DU/2026/1", "legal_act", ELI_SOURCE, "1", {}, GOOD, title="Akt", document_url="https://eli.gov.pl/1",
                        published_at="2026-12-16", effective_from=effective_from), at)

    def export(self, now: datetime = MORNING, edition: date = EDITION) -> dict:
        return portal_export.build_export(self.store, self.adapters, now=now, edition=edition, permitted=set(SEJM))["legislation"]

    def phases(self, legislation: dict, number: str = "1") -> dict:
        found = [item for item in legislation["items"] if item["number"] == number]
        self.assertEqual(len(found), 1)
        return {phase["phase"]: (phase["state"], phase["date"]) for phase in found[0]["phases"]}

    def check_same(self, evening: dict) -> None:
        self.assertEqual(self.export(), evening)
        self.assertNotEqual(self.export(edition=date(2026, 12, 18)), evening)

    def test_a_stage_read_after_the_cutoff(self) -> None:
        self.process()
        evening = self.export(NOW)
        stage = {"depth": 0, "type": "SejmReading", "name": "I czytanie na posiedzeniu Sejmu", "date": "2026-12-17"}
        self.process(at=AFTER, updated="2026-12-18T07:00:00Z", stages=[stage])
        self.check_same(evening)
        self.assertEqual(self.phases(self.export())["SEJM_WORK"], ("NOT_REACHED", None))
        self.assertEqual(self.phases(self.export(edition=date(2026, 12, 18)))["SEJM_WORK"], ("IN_PROGRESS", "2026-12-17"))

    def test_a_link_and_an_act_read_after_the_cutoff(self) -> None:
        self.process()
        evening = self.export(NOW)
        self.act(AFTER)
        self.store.put_link(Link("sejm:10:process:1", "PUBLISHED_AS", "eli:DU/2026/1", {}), source_id=SEJM_SOURCE, now=AFTER)
        self.check_same(evening)
        self.assertEqual(self.phases(self.export(edition=date(2026, 12, 18)))["PUBLICATION"], ("CONFIRMED", "2026-12-16"))

    def test_a_government_project_adopted_after_the_cutoff(self) -> None:
        def project(at: str, status: str, adopted: str | None) -> None:
            self.put(Record("rm:agenda:UD1", "government_project", GOV_SOURCE, "UD1", {"number": "UD1"}, GOOD, title="Projekt",
                            document_url="https://www.gov.pl/ud1", published_at="2026-12-01", occurred_at=adopted, status=status), at)
        self.process()
        project(BEFORE, "ACTIVE", None)
        self.store.put_link(Link("sejm:10:process:1", "HAS_GOVERNMENT_STAGE", "rm:agenda:UD1", {"value": "UD1"}),
                            source_id=SEJM_SOURCE, now=BEFORE)
        evening = self.export(NOW)
        project(AFTER, "ADOPTED", "2026-12-18")
        self.check_same(evening)
        self.assertEqual(self.phases(evening)["GOVERNMENT_ADOPTED"], ("PENDING", None))

    def test_a_link_retracted_after_the_cutoff_is_still_in_the_edition(self) -> None:
        self.process()
        self.act(BEFORE)
        self.store.put_link(Link("sejm:10:process:1", "PUBLISHED_AS", "eli:DU/2026/1", {}), source_id=SEJM_SOURCE, now=BEFORE)
        evening = self.export(NOW)
        self.assertEqual(self.phases(evening)["PUBLICATION"], ("CONFIRMED", "2026-12-16"))
        self.store.retract_links(SEJM_SOURCE, anchor="sejm:10:process:1", side="from", relation="PUBLISHED_AS", keep=frozenset(),
                                 now=AFTER, run_id="later", basis={"test": True})
        self.check_same(evening)

    def test_an_act_changed_after_the_cutoff_and_the_day_of_the_edition(self) -> None:
        self.process()
        self.act(BEFORE, effective_from="2026-12-18")
        self.store.put_link(Link("sejm:10:process:1", "PUBLISHED_AS", "eli:DU/2026/1", {}), source_id=SEJM_SOURCE, now=BEFORE)
        evening = self.export(NOW)
        self.assertEqual(self.phases(evening)["IN_FORCE"], ("PENDING", "2026-12-18"))        # 17 XII jeszcze nie obowiązuje
        self.check_same(evening)
        self.assertEqual(self.phases(self.export(edition=date(2026, 12, 18)))["IN_FORCE"], ("CONFIRMED", "2026-12-18"))
        self.act(AFTER, effective_from="2027-01-01")
        self.check_same(evening)

    def test_the_list_its_order_and_its_total_are_of_the_cutoff(self) -> None:
        for n in range(1, 43):
            self.process(str(n), updated="2026-12-%02dT%02d:00:00Z" % (1 + n % 14, n % 24))
        evening = self.export(NOW)
        self.assertEqual((len(evening["items"]), evening["total"]), (40, 42))
        for n in (3, 14, 42):                                   # zmienione i zupełnie nowe po zamknięciu
            self.process(str(n), at=AFTER, updated="2026-12-18T07:00:00Z", closure_date="2026-12-18")
        self.process("99", at=AFTER, updated="2026-12-18T07:30:00Z")
        again = self.export()
        self.assertEqual([item["id"] for item in again["items"]], [item["id"] for item in evening["items"]])
        self.check_same(evening)
        later = self.export(edition=date(2026, 12, 18))
        self.assertEqual((later["items"][0]["number"], later["total"]), ("99", 43))

    def test_a_store_of_the_old_layout_gives_the_same_result(self) -> None:
        self.process()
        self.act(BEFORE)
        self.store.put_link(Link("sejm:10:process:1", "PUBLISHED_AS", "eli:DU/2026/1", {}), source_id=SEJM_SOURCE, now=BEFORE)
        expected = json.dumps(self.export(), sort_keys=True)
        self.store.db.execute("DROP TABLE link_periods")        # baza sprzed GI-I38: powiązania bez okresów
        self.store.close()
        self.store = SourceStore(self.path, readonly=True)
        self.addCleanup(self.store.close)
        self.assertFalse(self.store._link_periods)
        self.assertEqual(json.dumps(self.export(), sort_keys=True), expected)


if __name__ == "__main__":
    unittest.main()
