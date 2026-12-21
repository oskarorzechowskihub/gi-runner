"""GI-I18: deklaracja 27 państw bez wartości nie daje pełnego sukcesu Eurostatu EU-27.

Oczekiwanie (zapisane przed poprawką, dane fikcyjne, zegar 25 XI 2026, bez sieci):
- wszystkie 4 odpowiedzi z kompletnym wymiarem geo i pustym value={} → FAILED_SOURCE_FORMAT (NO_VALUES), 0 obserwacji,
  stan źródła nie jest świeżym sukcesem (dotąd OK_NO_CHANGE i last_status=OK_NO_CHANGE);
- jeden zbiór pusty, trzy pełne → FAILED_SOURCE_FORMAT, nic nie zapisane (walidacja przed zapisem);
- wartości tylko dla części państw → zapis tego, co jest, status PARTIAL i lista brakujących państw w notatkach;
- jawne null przy wartościach w innych okresach tego samego państwa jest dopuszczalne → OK;
- pełne dane → OK.
"""
from __future__ import annotations

import json
from urllib.parse import parse_qsl

import test_claude_review_sources_20261218 as review
from gi_sources.adapters.europe import EU27, EurostatEuCore

reply = review.reply
GEOS = list(EU27) + ["EU27_2020"]
TIMES = {"prc_hicp_minr": "2026-09", "une_rt_m": "2026-09", "namq_10_gdp": "2026-Q2", "demo_pjan": "2025"}


def cube(times: list[str], values: dict[tuple[str, str], float | None]) -> dict:
    dims = [("geo", GEOS), ("time", times)]
    value = {str(GEOS.index(g) * len(times) + times.index(t)): v for (g, t), v in values.items()}
    return {"class": "dataset", "id": ["geo", "time"], "size": [len(GEOS), len(times)],
            "dimension": {n: {"category": {"index": {c: i for i, c in enumerate(cs)}}} for n, cs in dims}, "value": value}


def declared(dataset: str, data: dict) -> dict:
    """GI-I34 (rozszerzenie fikstury): Eurostat deklaruje każdy wymiar zbioru, także zawężone zapytaniem (jedna kategoria).
    Wymiary rozmiaru 1 dodane z przodu nie zmieniają numerów komórek."""
    asked = dict(parse_qsl(next(query for name, query, *_ in EurostatEuCore.DATASETS.values() if name == dataset)))
    return dict(data, id=list(asked) + data["id"], size=[1] * len(asked) + data["size"],
                dimension={**{name: {"category": {"index": {code: 0}}} for name, code in asked.items()}, **data["dimension"]})


class EuCoreDeclaredButEmpty(review.StoreCase):
    def script(self, make) -> None:
        self.source.on(r"eurostat/api/dissemination/statistics/1\.0/data/(\w+)\?",
                       lambda url, m: reply(declared(m.group(1), make(m.group(1)))))

    def run_core(self):
        result = self.run_adapter(EurostatEuCore())
        return result, dict(self.store.runs("eurostat-eu-core", 1)[0])

    def observations(self) -> int:
        return self.count("SELECT COUNT(*) FROM observations WHERE series_id LIKE 'eurostat-eu:%'")

    def test_all_answers_empty_is_not_a_success(self) -> None:
        self.script(lambda dataset: cube([TIMES[dataset]], {}))
        result, run = self.run_core()
        self.assertEqual(result.status, "FAILED_SOURCE_FORMAT", run)
        self.assertEqual(run["error_code"], "NO_VALUES")
        self.assertEqual(self.observations(), 0)
        self.assertNotEqual(self.store.source_state("eurostat-eu-core")["last_status"], "OK_NO_CHANGE")

    def test_one_empty_dataset_stores_nothing(self) -> None:
        self.script(lambda d: cube([TIMES[d]], {} if d == "namq_10_gdp" else {(g, TIMES[d]): 1.0 for g in GEOS}))
        result, run = self.run_core()
        self.assertEqual(result.status, "FAILED_SOURCE_FORMAT", run)
        self.assertEqual(self.observations(), 0)

    def test_values_for_part_of_the_members_is_partial_and_named(self) -> None:
        def make(d):
            return cube([TIMES[d]], {(g, TIMES[d]): 1.0 for g in GEOS if not (d == "une_rt_m" and g in ("PL", "DE"))})
        self.script(make)
        result, run = self.run_core()
        self.assertEqual(result.status, "PARTIAL", run)
        notes = json.loads(run["notes_json"])
        self.assertEqual(notes["partial_reason"], "MEMBERS_WITHOUT_VALUES")
        self.assertEqual(notes["members_without_values"], {"unemployment": ["DE", "PL"]})
        self.assertEqual(self.observations(), 4 * 28 - 2)

    def test_explicit_null_next_to_a_value_of_the_same_member_is_fine(self) -> None:
        def make(d):
            times = [TIMES[d], "2024"] if d == "demo_pjan" else [TIMES[d]]
            values = {(g, TIMES[d]): 1.0 for g in GEOS}
            if d == "demo_pjan":
                values.update({(g, "2024"): None for g in GEOS})
            return cube(times, values)
        self.script(make)
        result, run = self.run_core()
        self.assertEqual(result.status, "OK", run)
        self.assertEqual(self.observations(), 4 * 28)
