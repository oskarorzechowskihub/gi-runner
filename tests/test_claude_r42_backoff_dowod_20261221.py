"""GI-I33: backoff innego źródła zwalnia tylko potwierdzona odpowiedź wspólnego hosta, nie sam pełny sukces.

Przyczyna (audyt Codexa A–D, 21 XII 2026): Scheduler.release_host_backoffs zwalniał backoff każdego źródła, którego
allowed_hosts przecina się z allowed_hosts źródła zakończonego OK/OK_NO_CHANGE. Przebieg bez zapytań (NBP złoto po dojściu
do bieżącej daty i pełnej historii: requests 0) albo przebieg wielohostowy z odpowiedzią tylko z innego hosta nie dowodzi,
że host znów odpowiada — a zwolnienie przysługuje raz na serię porażek, więc zużywało się bez dowodu.

Oczekiwanie (zapisane przed poprawką; dane fikcyjne, zegar 25 XI 2026 09:00 w Warszawie, bez sieci):
- rzeczywiste adaptery NBP: kursy kończą się TIMEOUT (FAILED_SOURCE_UNAVAILABLE, backoff); złoto z checkpointami na dziś
  i pełnej historii daje pełny sukces bez żadnego zapytania — backoff kursów bez zmian, brak zdarzenia zwolnienia;
- złoto, które naprawdę pobrało dzień z api.nbp.pl (200), zwalnia backoff kursów jak dotąd (by=nbp-gold-price);
- odpowiedź przyjęta przez semantykę źródła (NBP: 404 = brak notowania w zakresie) też jest odpowiedzią hosta;
- adapter wielohostowy z odpowiedzią tylko z innego hosta nie zwalnia; z odpowiedzią ze wspólnego hosta zwalnia;
- odpowiedź, której źródło nie przyjęło (503 albo strona HTML zamiast JSON-u, przechwycone przez adapter), nie jest
  dowodem, nawet gdy przebieg kończy się OK.
Polityka Retry-After, 429, statusy przebiegów i limit raz na serię porażek bez zmian.
"""
from __future__ import annotations

import json
import sys
import unittest
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import test_claude_review_sources_20261218 as review  # noqa: E402
from gi_sources.adapter import Limits, RunContext, SchedulePolicy, SourceAdapter  # noqa: E402
from gi_sources.adapters.nbp import NbpExchangeRates, NbpGoldPrice  # noqa: E402
from gi_sources.runner import BACKOFF_RELEASE_ACTION, Scheduler  # noqa: E402
from gi_sources.store import Record  # noqa: E402
from gi_sources.transport import TransportError, WireResponse  # noqa: E402
from test_claude_backoff_host_20261219 import OTHER, RIGHTS, SEJM, feed  # noqa: E402

reply = review.reply
TODAY = "2026-11-25"
GOLD = r"/cenyzlota/(\d{4}-\d{2}-\d{2})/(\d{4}-\d{2}-\d{2})/"
TABLES = r"/exchangerates/tables/"
RATES, GOLD_ID = "nbp-exchange-rates", "nbp-gold-price"


def timed_out(_url, _match):
    raise TimeoutError("read timed out")


class Evidence(review.StoreCase):
    def setUp(self) -> None:
        super().setUp()
        self.build(*self.make_adapters())

    def make_adapters(self):
        return ()

    def build(self, *adapters) -> None:
        self.adapters = {adapter.source_id: adapter for adapter in adapters}
        self.scheduler = Scheduler(self.path, self.adapters, sender=self.source, now=self.clock.now,
                                   sleeper=self.clock.sleep, monotonic=self.clock.monotonic)
        self.scheduler.register(self.store)

    def go(self, source_id: str):
        return self.scheduler.run_one(self.store, source_id, "schedule")

    def releases(self) -> list[tuple[str, dict]]:
        rows = self.store.db.execute("SELECT subject, detail_json FROM event_log WHERE action=? AND status='OK' ORDER BY occurred_at",
                                     (BACKOFF_RELEASE_ACTION,))
        return [(subject, json.loads(detail)) for subject, detail in rows]

    def requests(self, run_id: str) -> int:
        return self.count("SELECT COUNT(*) FROM fetch_receipts WHERE run_id=?", run_id)

    def backoff(self, source_id: str):
        return self.store.source_state(source_id)["backoff_until"]


class NbpHostEvidence(Evidence):
    """Rzeczywiste adaptery NBP (kursy i złoto: ten sam host api.nbp.pl)."""

    def make_adapters(self):
        return NbpExchangeRates(), NbpGoldPrice()

    def setUp(self) -> None:
        super().setUp()
        self.source.on(TABLES, timed_out)
        self.gold_answer(200)

    def gold_answer(self, status: int) -> None:
        def answer(_url, match):
            begin, stop = match.groups()
            if status == 200 and begin <= TODAY <= stop:
                return reply([{"data": TODAY, "cena": 512.34}])
            return WireResponse(404, {}, b"")
        self.source.on(GOLD, answer)

    def gold_checkpoints(self, last: str) -> None:
        earliest = (date.fromisoformat(TODAY) - timedelta(days=NbpGoldPrice.history_days)).isoformat()
        self.store.set_checkpoint(GOLD_ID, "gold.last_date", last, self.now_text())
        self.store.set_checkpoint(GOLD_ID, "gold.earliest_date", earliest, self.now_text())

    def fail_rates(self) -> str:
        result = self.go(RATES)
        self.assertEqual((result.status, result.error_code), ("FAILED_SOURCE_UNAVAILABLE", "TIMEOUT"))
        backoff = self.backoff(RATES)
        self.assertTrue(backoff and backoff > self.now_text())
        self.clock.advance(60)
        return backoff

    def test_a_run_without_requests_is_no_evidence(self) -> None:
        backoff = self.fail_rates()
        self.gold_checkpoints(TODAY)                       # dojście do dziś i pełna historia: nic do pobrania
        gold = self.go(GOLD_ID)
        self.assertIn(gold.status, ("OK", "OK_NO_CHANGE"))
        self.assertEqual(self.source.urls("cenyzlota"), [])
        self.assertEqual(self.requests(gold.run_id), 0)
        self.assertEqual(self.backoff(RATES), backoff)
        self.assertEqual(self.releases(), [])
        self.assertNotIn(RATES, self.scheduler.due(self.store))

    def test_a_confirmed_answer_from_the_host_still_releases(self) -> None:
        self.fail_rates()
        self.gold_checkpoints("2026-11-24")                # jeden dzień do pobrania
        gold = self.go(GOLD_ID)
        self.assertEqual(gold.status, "OK")
        self.assertEqual(len(self.source.urls("cenyzlota")), 1)
        self.assertIn(RATES, self.scheduler.due(self.store))
        [(subject, detail)] = self.releases()
        self.assertEqual((subject, detail["by"], detail["hosts"]), (RATES, GOLD_ID, ["api.nbp.pl"]))

    def test_a_no_data_answer_the_source_accepts_is_an_answer(self) -> None:
        self.fail_rates()
        self.gold_answer(404)                              # NBP: 404 = brak notowania w zakresie (ok_statuses 200, 404)
        self.gold_checkpoints("2026-11-24")
        gold = self.go(GOLD_ID)
        self.assertIn(gold.status, ("OK", "OK_NO_CHANGE"))
        self.assertEqual(len(self.source.urls("cenyzlota")), 1)
        self.assertIn(RATES, self.scheduler.due(self.store))
        self.assertEqual([subject for subject, _ in self.releases()], [RATES])

    def test_after_a_run_without_requests_the_next_real_answer_still_releases(self) -> None:
        self.fail_rates()
        self.gold_checkpoints(TODAY)
        self.go(GOLD_ID)
        self.assertEqual(self.releases(), [])
        self.clock.advance(60)
        self.gold_checkpoints("2026-11-24")
        self.go(GOLD_ID)
        self.assertEqual([subject for subject, _ in self.releases()], [RATES])


def multi_host(source_id: str, plan: tuple[tuple[str, str], ...]) -> SourceAdapter:
    """Adapter z dwoma hostami. plan: (host, "need"|"try") — "try" przechwytuje porażkę jak adapter z opcjonalnym zapytaniem."""
    class MultiHost(SourceAdapter):
        title = source_id
        allowed_hosts = (SEJM, OTHER)
        rights = RIGHTS
        schedule = SchedulePolicy(interval_seconds=3600, freshness_seconds=86400, partial_retry_seconds=300)
        limits = Limits(minimum_interval_seconds=0.0, max_requests_per_run=4, max_retries_per_run=0, max_attempts=1)

        def run(self, ctx: RunContext) -> None:
            for host, mode in plan:
                try:
                    data, response = ctx.get_json("https://%s/%s" % (host, source_id))
                except TransportError:
                    if mode == "need":
                        raise
                    continue
                with ctx.unit():
                    for item in data["items"]:
                        ctx.put_record(Record(canonical_id="test:%s:%s" % (source_id, item), record_type="test_item",
                                              source_id=source_id, source_record_id=str(item), payload={"id": item},
                                              response_sha256=response.sha256, title="Pozycja %s" % item))
    adapter = MultiHost()
    adapter.source_id = source_id
    return adapter


class MultiHostEvidence(Evidence):
    def make_adapters(self):
        return (feed("proceedings", interval=3 * 3600),
                multi_host("other-only", ((OTHER, "need"),)),
                multi_host("both", ((SEJM, "need"), (OTHER, "need"))),
                multi_host("sejm-optional", ((SEJM, "try"), (OTHER, "need"))))

    def setUp(self) -> None:
        super().setUp()
        for source_id in self.adapters:
            self.source.on(r"/%s$" % source_id, reply({"items": [1]}))
        self.source.on(r"/proceedings$", timed_out)
        result = self.go("proceedings")
        self.assertEqual((result.status, result.error_code), ("FAILED_SOURCE_UNAVAILABLE", "TIMEOUT"))
        self.clock.advance(60)

    def test_an_answer_from_another_host_only_does_not_release(self) -> None:
        self.assertEqual(self.go("other-only").status, "OK")
        self.assertNotIn("proceedings", self.scheduler.due(self.store))
        self.assertEqual(self.releases(), [])

    def test_an_answer_from_the_shared_host_releases(self) -> None:
        self.assertEqual(self.go("both").status, "OK")
        self.assertIn("proceedings", self.scheduler.due(self.store))
        [(subject, detail)] = self.releases()
        self.assertEqual((subject, detail["by"], detail["hosts"]), ("proceedings", "both", [SEJM]))

    def test_a_failed_answer_the_adapter_caught_is_no_evidence(self) -> None:
        self.source.on(r"%s/sejm-optional$" % SEJM.replace(".", r"\."), WireResponse(503, {}, b"busy"))
        self.assertEqual(self.go("sejm-optional").status, "OK")
        self.assertNotIn("proceedings", self.scheduler.due(self.store))
        self.assertEqual(self.releases(), [])

    def test_markup_instead_of_json_the_adapter_caught_is_no_evidence(self) -> None:
        self.source.on(r"%s/sejm-optional$" % SEJM.replace(".", r"\."),
                       WireResponse(200, {"content-type": "text/html"}, b"<!DOCTYPE html><html><body>Przerwa techniczna</body></html>"))
        self.assertEqual(self.go("sejm-optional").status, "OK")
        self.assertNotIn("proceedings", self.scheduler.due(self.store))
        self.assertEqual(self.releases(), [])


if __name__ == "__main__":
    unittest.main()
