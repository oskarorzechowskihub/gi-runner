"""V51 R47-01: przerwy w wykazie prac RM (gov-rm-legislative-agenda) — co jest awarią dostawcy, co formatem, co błędem GI.

Materiały dostępne audytowi nie zawierają ani jednego rzeczywistego przebiegu tego źródła (pakiety i stany operatora:
NEVER_FETCHED), więc przyczyn przerw nie da się ustalić z logów. Scenariusz na danych TEST_FIXTURE (bez sieci) sprawdza ścieżki:
powtarzane niepowodzenia (HTTP 503, timeout, HTTP 429, plik ucięty w połowie), częściowy cykl (strona jest, pliku nie ma), powrót
z danymi i korektą dat, a obok drugie źródło w tym samym magazynie. Ostatnia dobra generacja zostaje (rekordy, last_success_at),
seria porażek rośnie i zeruje się po powrocie, drugie źródło nie jest dotknięte.

Błąd GI (RED na 9641f94): strona HTML w miejscu pliku CSV (np. strona blokady zapory albo przerwy technicznej z HTTP 200) dawała
FAILED_SOURCE_FORMAT/CSV_HEADER, czyli „zmienił się format, popraw czytnik” (REVIEW_PARSER). Zasada repozytorium (569fc2b,
transport.is_markup): strona HTML w miejscu danych to odmowa dostawcy, nie zmiana formatu — FAILED_SOURCE_UNAVAILABLE
(CHECK_PROVIDER). Polityka ponowień bez zmian (jak dla MARKUP_INSTEAD_OF_JSON: bez ponowienia w przebiegu, zwykły backoff).
"""
from __future__ import annotations

import json
from datetime import timedelta

from gi_sources.adapters.fcdo import FcdoAdviceUpdates
from gi_sources.adapters.govpl import COLUMNS, RmLegislativeAgenda
from gi_sources.api import Api
from gi_sources.audit_export import next_action_of
from gi_sources.store import utc_text
from gi_sources.transport import WireResponse
from tests.test_claude_review_sources_20261218 import StoreCase, reply

SOURCE = "gov-rm-legislative-agenda"
PAGE = WireResponse(200, {"content-type": "text/html"}, b'<a href="/register-file/Rejestr_20261225.csv">Pobierz dane do pliku csv</a>')
BLOCK = WireResponse(200, {"content-type": "text/html"}, b"<html><body>The requested URL was rejected. Support ID: 1234</body></html>")


def register(plans: dict[str, str]) -> WireResponse:
    header = ";".join(COLUMNS.values())
    rows = []
    for number, plan in plans.items():
        row = {key: "" for key in COLUMNS}
        row.update(number=number, title="Projekt ustawy o zmianie ustawy %s" % number, published="2026-12-20 10:00",
                   planned_adoption=plan)
        rows.append(";".join('"%s"' % row[key] for key in COLUMNS))
    return WireResponse(200, {"content-type": "text/csv"}, ("\n".join([header] + rows) + "\n").encode("utf-8"))


def timeout(_url, _match):
    raise TimeoutError("fixture timeout")


GOOD = register({"UD101": "IV kwartał 2026", "UD102": "I kwartał 2027"})


class RmInterruptions(StoreCase):
    def run_rm(self, page, csv=None):
        self.source.on(r"/web/premier/wplip-rm$", page)
        if csv is not None:
            self.source.on(r"/register-file/", csv)
        result = self.run_adapter(RmLegislativeAgenda())
        self.clock.advance(60)
        return result

    def state(self, source=SOURCE) -> dict:
        return self.store.source_state(source)

    def snapshot(self) -> list[tuple]:
        return [tuple(r) for r in self.store.db.execute(
            "SELECT canonical_id, payload_json, effective_from FROM records WHERE source_id=? ORDER BY 1", (SOURCE,))]

    def test_html_page_instead_of_the_register_file_is_a_provider_refusal_not_a_format_change(self) -> None:
        result = self.run_rm(PAGE, BLOCK)
        self.assertEqual((result.status, result.error_code), ("FAILED_SOURCE_UNAVAILABLE", "MARKUP_INSTEAD_OF_CSV"))
        self.assertEqual(next_action_of(result.status, result.error_code), "CHECK_PROVIDER")
        self.assertEqual(len(self.source.urls("/register-file/")), 1)        # no new retry policy: one request, as for JSON
        self.assertIsNone(self.store.checkpoint(SOURCE, "register_sha256"))

    def test_a_changed_csv_header_is_still_a_format_change(self) -> None:
        changed = WireResponse(200, GOOD.headers, GOOD.body.replace("Numer projektu".encode(), b"Nr projektu", 1))
        result = self.run_rm(PAGE, changed)
        self.assertEqual((result.status, result.error_code), ("FAILED_SOURCE_FORMAT", "CSV_HEADER"))

    def test_repeated_failures_keep_the_last_good_register_and_a_return_brings_the_corrections(self) -> None:
        first = self.run_rm(PAGE, GOOD)
        self.assertEqual((first.status, first.counters["records_new"]), ("OK", 2))
        good, success = self.snapshot(), self.state()["last_success_at"]
        failures = [
            (WireResponse(503, {}, b"busy"), None, "FAILED_SOURCE_UNAVAILABLE", "UPSTREAM_UNAVAILABLE"),   # page: HTTP 503
            (timeout, None, "FAILED_SOURCE_UNAVAILABLE", "TIMEOUT"),                                     # page: timeout
            (PAGE, timeout, "FAILED_SOURCE_UNAVAILABLE", "TIMEOUT"),                                      # partial cycle
            (PAGE, WireResponse(200, GOOD.headers, b"\n".join(GOOD.body.split(b"\n")[:2]) + b'\n"UD102";"Projekt us'),
             "FAILED_SOURCE_FORMAT", "MALFORMED_RESPONSE"),                                                # file cut inside a row
            (reply({}, 429, {"retry-after": "900"}), None, "FAILED_RATE_LIMITED", "RATE_LIMITED"),
        ]
        backoffs = []
        for streak, (page, csv, status, code) in enumerate(failures, start=1):
            result = self.run_rm(page, csv)
            self.assertEqual((result.status, result.error_code), (status, code), code)
            state = self.state()
            self.assertEqual((state["consecutive_failures"], state["last_success_at"]), (streak, success))
            self.assertEqual(self.snapshot(), good)                           # the last good register is untouched
            backoffs.append(state["backoff_until"])
            other = self.run_other()
            self.assertIn(other.status, ("OK", "OK_NO_CHANGE"))               # another source in the same store is not affected
            self.assertEqual(self.state("fcdo-advice-updates")["consecutive_failures"], 0)
            self.clock.advance(3600)
        self.assertEqual(backoffs, sorted(backoffs))
        envelope = Api(self.path, {SOURCE: RmLegislativeAgenda()}, now=self.clock.now).source_block(self.store, SOURCE, self.clock.now())
        self.assertEqual((envelope["last_success_at"], envelope["last_status"]), (success, "FAILED_RATE_LIMITED"))
        self.clock.advance(86400)                                              # past the backoff
        back = self.run_rm(PAGE, register({"UD101": "I kwartał 2027", "UD102": "I kwartał 2027", "UD103": "II kwartał 2027"}))
        self.assertEqual((back.status, back.counters["records_new"], back.counters["records_revised"]), ("OK", 1, 1))
        state = self.state()
        self.assertEqual((state["consecutive_failures"], state["backoff_until"]), (0, None))
        corrected = self.store.db.execute("SELECT effective_from, payload_json FROM records WHERE canonical_id='rm:agenda:UD101'").fetchone()
        self.assertEqual((corrected[0], json.loads(corrected[1])["planned_adoption"]), ("2027-01-01", "I kwartał 2027"))
        self.assertEqual(self.count("SELECT COUNT(*) FROM record_revisions WHERE canonical_id='rm:agenda:UD101'"), 2)

    def test_after_a_partial_cycle_the_file_is_read_again(self) -> None:
        self.run_rm(PAGE, GOOD)
        self.run_rm(PAGE, timeout)
        self.clock.advance(86400)
        changed = register({"UD101": "IV kwartał 2026", "UD102": "I kwartał 2027", "UD103": "II kwartał 2027"})
        result = self.run_rm(PAGE, changed)
        self.assertEqual((result.status, result.counters["records_new"]), ("OK", 1))
        self.assertNotIn("unchanged_export", self.notes(SOURCE))

    def run_other(self):
        stamp = (self.clock.now() - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.source.on(r"/api/search\.json\?", reply({"results": [{"title": "Kenya travel advice", "link": "/foreign-travel-advice/kenya",
                                                                    "public_timestamp": stamp}], "total": 1}))
        return self.run_adapter(FcdoAdviceUpdates())


if __name__ == "__main__":
    import unittest
    unittest.main()
