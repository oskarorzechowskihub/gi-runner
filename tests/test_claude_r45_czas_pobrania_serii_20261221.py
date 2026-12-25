"""Nieudane pobranie nie odświeża serii: ani czasu „ostatnie pobranie”, ani daty zbioru.

Oczekiwanie (zapisane przed poprawką, dane fikcyjne, bez sieci):
- HICP strefy euro, stopy EBC i złoto NBP: po udanym odczycie awaria źródła (HTTP 404/500, treść bez danych) zostawia
  `last_fetched_at` serii z udanego odczytu; dotąd definicja była zapisywana PRZED pobraniem i awaria przesuwała ten czas;
- HICP: awaria zostawia `metadata.dataset_updated_at` (dotąd kasowana, bo zapis przed pobraniem nie znał daty);
- pierwszy w ogóle odczyt nieudany nie tworzy serii bez danych;
- kolejny udany odczyt przesuwa czas pobrania i datę zbioru;
- złoto NBP: 404 dla okresu bez notowań jest poprawną odpowiedzią źródła, więc przesuwa czas pobrania.
"""
from __future__ import annotations

import test_claude_review_sources_20261218 as review
from gi_sources.adapters.europe import EcbKeyInterestRates, EurostatHicpEuroArea
from gi_sources.adapters.nbp import NbpGoldPrice
from gi_sources.transport import WireResponse

reply = review.reply
HICP, ECB, GOLD = r"ec\.europa\.eu/eurostat", r"data-api\.ecb\.europa\.eu", r"api\.nbp\.pl/api/cenyzlota"


def hicp(updated: str, value: float = 2.1) -> WireResponse:
    dims = {"freq": ["M"], "unit": list(EurostatHicpEuroArea.UNITS), "coicop18": ["TOTAL"], "geo": ["EA20"], "time": ["2026-09"]}
    size = [len(codes) for codes in dims.values()]
    return reply({"class": "dataset", "updated": updated, "id": list(dims), "size": size,
                  "dimension": {n: {"category": {"index": {c: i for i, c in enumerate(cs)}}} for n, cs in dims.items()},
                  "value": {str(i): value for i in range(len(EurostatHicpEuroArea.UNITS))}})


def ecb(day: str) -> WireResponse:
    rows = ["KEY,TIME_PERIOD,OBS_VALUE"] + ["%s,%s,2.15" % (EcbKeyInterestRates.key(code), day) for code in EcbKeyInterestRates.SERIES]
    return WireResponse(200, {"content-type": "text/csv"}, "\n".join(rows).encode("utf-8"))


def gold(url, _match) -> WireResponse:
    day = url.split("/cenyzlota/")[1].split("/")[1]                # ostatni dzień zapytania
    return reply([{"data": day, "cena": 512.34}])


class SeriesFetchTime(review.StoreCase):
    def series(self, source_id: str) -> dict[str, dict]:
        ids = [row[0] for row in self.store.db.execute("SELECT series_id FROM series WHERE source_id=? ORDER BY 1", (source_id,))]
        return {sid: self.store.series(sid) for sid in ids}

    def times(self, source_id: str) -> set[str]:
        return {item["last_fetched_at"] for item in self.series(source_id).values()}

    def check(self, adapter, pattern: str, good, bad, expected: int) -> None:
        self.source.on(pattern, good)
        first = self.run_adapter(adapter)
        self.assertIn(first.status, ("OK", "OK_NO_CHANGE"), self.store.runs(adapter.source_id, 1))
        fetched = self.times(adapter.source_id)
        self.assertEqual((len(self.series(adapter.source_id)), len(fetched)), (expected, 1))
        for answer in bad:
            with self.subTest(status=answer.status, body=answer.body[:20]):
                self.clock.advance(86400)
                self.source.on(pattern, answer)
                self.assertTrue(self.run_adapter(adapter).status.startswith("FAILED"))
                self.assertEqual(self.times(adapter.source_id), fetched)
        self.clock.advance(86400)
        self.source.on(pattern, good)
        self.assertFalse(self.run_adapter(adapter).status.startswith("FAILED"))
        self.assertGreater(min(self.times(adapter.source_id)), max(fetched))

    def test_hicp(self) -> None:
        self.check(EurostatHicpEuroArea(), HICP, hicp("2026-11-19T11:00:00+0100"),
                   [reply({}, status=404), reply({}, status=500), reply([])], 3)

    def test_ecb(self) -> None:
        self.check(EcbKeyInterestRates(), ECB, ecb("2026-11-24"),
                   [reply({}, status=404), reply({}, status=500), WireResponse(200, {"content-type": "text/csv"}, b"")], 3)

    def test_gold(self) -> None:
        self.check(NbpGoldPrice(), GOLD, gold, [reply({}, status=500), reply({"error": "x"})], 1)

    def test_hicp_failure_keeps_the_dataset_date_and_success_moves_it(self) -> None:
        def dates() -> set:
            return {item["metadata"].get("dataset_updated_at") for item in self.series("eurostat-hicp-euro-area").values()}

        self.source.on(HICP, hicp("2026-11-19T11:00:00+0100"))
        self.run_adapter(EurostatHicpEuroArea())
        self.assertEqual(dates(), {"2026-11-19"})
        self.clock.advance(86400)
        self.source.on(HICP, reply({}, status=404))
        self.assertTrue(self.run_adapter(EurostatHicpEuroArea()).status.startswith("FAILED"))
        self.assertEqual(dates(), {"2026-11-19"})
        self.clock.advance(86400)
        self.source.on(HICP, hicp("2026-11-26T11:00:00+0100", 2.2))
        self.run_adapter(EurostatHicpEuroArea())
        self.assertEqual(dates(), {"2026-11-26"})

    def test_a_first_failure_creates_no_series_without_data(self) -> None:
        for adapter, pattern in ((EurostatHicpEuroArea(), HICP), (EcbKeyInterestRates(), ECB), (NbpGoldPrice(), GOLD)):
            with self.subTest(adapter.source_id):
                self.source.on(pattern, reply({}, status=500))
                self.assertTrue(self.run_adapter(adapter).status.startswith("FAILED"))
                self.assertEqual(self.series(adapter.source_id), {})

    def test_gold_period_without_quotations_is_an_answer(self) -> None:
        self.source.on(GOLD, gold)
        self.run_adapter(NbpGoldPrice())
        before = max(self.times("nbp-gold-price"))
        self.clock.advance(3 * 86400)
        self.source.on(GOLD, reply({}, status=404))
        self.assertFalse(self.run_adapter(NbpGoldPrice()).status.startswith("FAILED"))
        self.assertGreater(min(self.times("nbp-gold-price")), before)
