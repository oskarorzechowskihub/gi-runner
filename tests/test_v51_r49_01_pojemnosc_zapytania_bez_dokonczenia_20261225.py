"""V51 R49-01: przebieg niepełny z powodu własnej, stałej pojemności zapytania GI nie jest „następny przebieg dokończy”.

K-1 (#159, uzgodnione z portalem i Sergio): „następny przebieg dokończy” tylko tam, gdzie to prawda. Dwa powody pozostały przy
ogólnym kroku CONTINUE_NEXT_RUN i domyślnym wczesnym ponowieniu (partial_retry_seconds = 300 s), choć kolejny przebieg zadaje
TO SAMO zapytanie bez kursora i nie może przeczytać niczego więcej:
- FCDO_RECENT_FEED_LIMIT (fcdo.py): jedno zapytanie o 250 najnowszych stron (CAPACITY); gdy całe 250 mieści się w 14 dniach,
  starsze aktualizacje okna są poza zasięgiem — każdy kolejny odczyt daje te same 250 (albo nowsze);
- WORLD_BANK_PROJECT_PAGE_LIMIT (worldbank_projects.py): dwie strony po 120 najnowszych zatwierdzeń; gdy nie sięgają początku
  okna 30 dni, kolejny przebieg czyta te same dwie strony.
Skutek na d106f92: krok CONTINUE_NEXT_RUN w stanie kanału i zdarzeniu audytu (fałszywy) oraz ponowienie co 5 min zamiast co 6 h,
za każdym razem z tym samym wynikiem (jak R41-01 dla ALL_ROWS_REJECTED). Oczekiwanie: REVIEW_PARSER (usunięcie luki wymaga
zmiany pojemności/stronicowania adaptera — kod GI, nie dostawca), bez wczesnego ponowienia; powrót do pełnego odczytu czyści krok.
Słownik next_action i schemat bez zmian. Dane TEST_FIXTURE, bez sieci.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from gi_sources import audit_export
from gi_sources.adapters.fcdo import CAPACITY, FcdoAdviceUpdates
from gi_sources.adapters.worldbank_projects import PAGE_SIZE, WorldBankProjects
from gi_sources.runner import freshness
from tests.test_claude_review_sources_20261218 import StoreCase, reply

FCDO_API = r"/api/search\.json\?"
WB_API = r"search\.worldbank\.org/api/v3/projects"


def moment(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


class FixedCapacityPartial(StoreCase):
    def step(self, adapter):
        state = self.store.source_state(adapter.source_id)
        return audit_export.module_status(self.store, adapter, freshness(state, adapter, self.clock.now())).get("next_action")

    def wait(self, adapter) -> float:
        run = self.store.runs(adapter.source_id, 1)[0]
        return (moment(self.store.source_state(adapter.source_id)["next_due_at"]) - moment(run["finished_at"])).total_seconds()

    def go(self, adapter):
        result = self.run_adapter(adapter)
        return result, self.wait(adapter), self.step(adapter)

    # ------------------------------------------------------------------ FCDO
    def fcdo_rows(self, count: int) -> list[dict]:
        rows = [{"title": "Kenya travel advice", "link": "/foreign-travel-advice/kenya",
                 "public_timestamp": (self.clock.now() - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")}]
        for index in range(1, count):
            stamp = self.clock.now() - timedelta(hours=1, minutes=index * 4)          # all inside the 14-day window
            rows.append({"title": "Country %d travel advice" % index, "link": "/foreign-travel-advice/country-%d" % index,
                         "public_timestamp": stamp.strftime("%Y-%m-%dT%H:%M:%SZ")})
        return rows

    def test_fcdo_partial_partial_then_full(self) -> None:
        adapter = FcdoAdviceUpdates()
        self.source.on(FCDO_API, reply({"results": self.fcdo_rows(CAPACITY), "total": 300}))
        first, wait, step = self.go(adapter)
        self.assertEqual((first.status, self.store.runs(adapter.source_id, 1)[0]["notes_json"].count("FCDO_RECENT_FEED_LIMIT")), ("PARTIAL", 1))
        self.assertEqual(step, "REVIEW_PARSER")                                   # d106f92: CONTINUE_NEXT_RUN
        self.assertGreaterEqual(wait, adapter.schedule.interval_seconds - 60)     # d106f92: 300 s
        self.clock.advance(wait)
        second, _wait, step = self.go(adapter)
        urls = self.source.urls("/api/search")
        self.assertEqual((second.status, step, len(urls), urls[0] == urls[1]), ("PARTIAL", "REVIEW_PARSER", 2, True))
        self.clock.advance(adapter.schedule.interval_seconds)
        self.source.on(FCDO_API, reply({"results": self.fcdo_rows(226), "total": 226}))
        back, wait, step = self.go(adapter)
        self.assertIn(back.status, ("OK", "OK_NO_CHANGE"))
        self.assertIsNone(step)                                                   # a full read clears the step
        self.assertGreaterEqual(wait, adapter.schedule.interval_seconds - 60)

    # ------------------------------------------------------------ World Bank
    def wb_page(self, start: int, count: int) -> dict:
        projects = {}
        for number in range(start, start + count):
            key = "P%06d" % (500000 + number)
            day = (self.clock.now() - timedelta(days=1 + number % 20)).strftime("%Y-%m-%dT00:00:00Z")
            projects[key] = {"id": key, "project_name": "Project " + key, "countrycode": ["KE"], "boardapprovaldate": day,
                             "status": "Active", "regionname": "Eastern and Southern Africa"}
        return {"os": str(start), "projects": projects}

    def test_world_bank_partial_partial_then_full(self) -> None:
        adapter = WorldBankProjects()
        self.source.on(WB_API, reply(self.wb_page(0, PAGE_SIZE)))
        self.source.on(WB_API + r".*os=%d" % PAGE_SIZE, reply(self.wb_page(PAGE_SIZE, PAGE_SIZE)))
        first, wait, step = self.go(adapter)
        self.assertEqual(first.status, "PARTIAL")
        self.assertEqual(step, "REVIEW_PARSER")                                   # d106f92: CONTINUE_NEXT_RUN
        self.assertGreaterEqual(wait, adapter.schedule.interval_seconds - 60)     # d106f92: 300 s
        self.clock.advance(wait)
        second, _wait, step = self.go(adapter)
        urls = self.source.urls("api/v3/projects")
        self.assertEqual((second.status, step, urls[:2] == urls[2:]), ("PARTIAL", "REVIEW_PARSER", True))
        self.clock.advance(adapter.schedule.interval_seconds)
        self.source.on(WB_API, reply(self.wb_page(0, 60)))                        # fewer than a page: the window is read whole
        back, _wait, step = self.go(adapter)
        self.assertIn(back.status, ("OK", "OK_NO_CHANGE"))
        self.assertIsNone(step)

    def test_reasons_a_next_run_does_finish_keep_continue_next_run(self) -> None:
        for reason in ("REQUEST_BUDGET", "MORE_PAGES", "SEARCH_INCOMPLETE", "CHANGES_INCOMPLETE", "VOTE_DETAILS_PENDING"):
            notes = '{"partial_reason": "%s"}' % reason
            self.assertEqual(audit_export.next_action_of("PARTIAL", None, notes), "CONTINUE_NEXT_RUN", reason)


if __name__ == "__main__":
    import unittest
    unittest.main()
