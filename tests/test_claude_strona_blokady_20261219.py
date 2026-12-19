"""Strona HTML w miejscu JSON-u to odmowa dostawcy, nie zmiana formatu źródła — regresja 8–10 XII 2026.

Baza gen1739 (fetch_receipts): od 8 XII 09:22Z do 10 XII 06:22Z API Sejmu odpowiedziało 36 razy HTTP 200 z treścią
długości dokładnie 244 B, za każdym razem inną (36 różnych sha256) — szablon strony z numerem zgłoszenia, jak strona
blokady zapory F5 (przed api.sejm.gov.pl stoi F5: ciasteczko TS… w pomiarze 19 XII 22:00Z). Dotyczyło każdego
endpointu (/sejm/term, głosowania, procesy, posiedzenia, interpelacje, posłowie, ELI) i całych cykli: 27 cykli
zablokowanych w całości, 42 bez blokady, 0 mieszanych — blokada obejmowała runner (adres IP), nie pojedyncze zapytanie,
więc szybkie ponowienie w tym samym przebiegu nic by nie dało. Po 10 XII 06:22Z: 0 z 1307 zapytań.

Wszystkie 36 przebiegów skończyło się FAILED_SOURCE_FORMAT / MALFORMED_RESPONSE: eksport audytu dla portalu podawał
next_action REVIEW_PARSER (przegląd parsera, który był poprawny), a #55 nie zwalniał backoffu sąsiednich źródeł Sejmu,
gdy kolejny cykl na innym runnerze już przechodził (zwalnia tylko porażki transportowe).

Poprawka (gi_sources.transport.HttpClient.get_json): treść, która po BOM i białych znakach zaczyna się od „<”, nie może
być JSON-em — to strona HTML/XML dostawcy. Kod MARKUP_INSTEAD_OF_JSON, bez ponowień (jedna próba, jak dotąd), status
FAILED_SOURCE_UNAVAILABLE, next_action CHECK_PROVIDER, zwalnialny przez #55. Uszkodzony JSON zostaje MALFORMED_RESPONSE
(FAILED_SOURCE_FORMAT). Porażka pozostaje porażką: kod wyjścia cyklu i powiadomienia bez zmian.

Bez sieci: skryptowany nadawca, kontrolowany zegar.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

from gi_sources.adapters.sejm import SejmVotings  # noqa: E402
from gi_sources.audit_export import audit_from_run  # noqa: E402
from gi_sources.transport import HttpClient, TransportError, WireResponse  # noqa: E402
import test_claude_backoff_host_20261219 as host_backoff  # noqa: E402  (moduł, nie klasa: bez podwójnego uruchomienia)
from test_claude_review_sources_20261218 import StoreCase, reply  # noqa: E402

# strona blokady w kształcie z 8–10 XII: HTTP 200, 244 B, numer zgłoszenia zmienny przy stałej długości
BLOCK = (b"<html><head><title>Request Rejected</title></head><body>The requested URL was rejected. Please consult "
         b"with your administrator.<br><br>Your support ID is: %s<br><br><a href='javascript:history.back();'>"
         b"[Go Back]</a></body></html>")


def block_page(support_id: str = "12345678901234567") -> WireResponse:
    body = BLOCK % support_id.encode("ascii")
    assert len(body) == 244, len(body)
    return WireResponse(200, {"content-type": "text/html; charset=utf-8", "cache-control": "no-cache"}, body)


class Client(unittest.TestCase):
    def client(self, *answers) -> tuple[HttpClient, list[str]]:
        calls: list[str] = []
        queue = list(answers)

        def sender(url, headers, timeout_seconds, max_response_bytes):
            calls.append(url)
            return queue.pop(0) if len(queue) > 1 else queue[0]
        return HttpClient(allowed_hosts=("api.sejm.gov.pl",), sender=sender, sleeper=lambda _s: None), calls

    def test_block_page_is_markup_not_malformed_and_is_not_retried(self) -> None:
        client, calls = self.client(block_page(), reply([{"num": 10, "current": True}]))
        with self.assertRaises(TransportError) as caught:
            client.get_json("https://api.sejm.gov.pl/sejm/term10/votings")
        error = caught.exception
        # przed poprawką: MALFORMED_RESPONSE → FAILED_SOURCE_FORMAT → REVIEW_PARSER
        self.assertEqual((error.code, error.status, error.attempts, error.transient), ("MARKUP_INSTEAD_OF_JSON", 200, 1, False))
        self.assertEqual(len(calls), 1)          # blokada obejmuje runner: ponowienie po sekundach nic nie daje

    def test_any_markup_start_after_bom_or_whitespace(self) -> None:
        for body in (b"\xef\xbb\xbf<!DOCTYPE html><html></html>", b"\r\n  <?xml version='1.0'?><error/>", b"<"):
            with self.subTest(body=body):
                client, _calls = self.client(WireResponse(200, {"content-type": "application/json"}, body))
                with self.assertRaises(TransportError) as caught:
                    client.get_json("https://api.sejm.gov.pl/sejm/term")
                self.assertEqual(caught.exception.code, "MARKUP_INSTEAD_OF_JSON")

    def test_broken_json_stays_a_format_error_and_valid_json_is_untouched(self) -> None:
        for body in (b'{"num": 10,', b"Request Rejected", b"\xff\xfe{}", b"NaN"):
            with self.subTest(body=body):
                client, _calls = self.client(WireResponse(200, {"content-type": "application/json"}, body))
                with self.assertRaises(TransportError) as caught:
                    client.get_json("https://api.sejm.gov.pl/sejm/term")
                self.assertEqual(caught.exception.code, "MALFORMED_RESPONSE")
        for value in ([{"title": "<b>pogrubienie</b> w tekście"}], "<to jest napis JSON>", {"a": "<"}):
            with self.subTest(value=value):
                client, _calls = self.client(reply(value))
                self.assertEqual(client.get_json("https://api.sejm.gov.pl/sejm/term")[0], value)
        client, _calls = self.client(WireResponse(404, {"content-type": "text/html"}, b"<html>404</html>"))
        self.assertIsNone(client.get_json("https://api.sejm.gov.pl/sejm/term", ok_statuses=(200, 404))[0])


class RealAdapter(StoreCase):
    def test_votings_behind_a_block_page_fail_as_unavailable_with_check_provider(self) -> None:
        self.source.on(r"/sejm/term$", block_page())
        result = self.run_adapter(SejmVotings())
        self.assertEqual((result.status, result.error_code), ("FAILED_SOURCE_UNAVAILABLE", "MARKUP_INSTEAD_OF_JSON"))
        run = self.store.runs("sejm-votings", 1)[0]
        self.assertEqual(run["error_detail"], "http_status=200 attempts=1")
        event = audit_from_run(run, execution="SYNTHETIC", environment="CI")
        self.assertEqual((event["status"], event["error_code"], event["next_action"]),
                         ("FAIL", "MARKUP_INSTEAD_OF_JSON", "CHECK_PROVIDER"))   # przed poprawką: REVIEW_PARSER
        self.assertEqual(self.count("SELECT COUNT(*) FROM fetch_receipts WHERE source_id='sejm-votings'"), 1)


class BlockedRunner(host_backoff.HostRecovery):
    """Jak 8 XII: cykl na zablokowanym runnerze, następny cykl na innym runnerze przechodzi."""

    def test_a_blocked_source_is_released_when_the_next_runner_gets_through(self) -> None:
        for source_id in self.adapters:
            self.go(source_id)
        self.later(180)
        blocked = self.go("proceedings", block_page())
        self.assertEqual((blocked.status, blocked.error_code), ("FAILED_SOURCE_UNAVAILABLE", "MARKUP_INSTEAD_OF_JSON"))
        self.source.on(r"/proceedings$", reply({"items": [1]}))
        self.later(15)
        self.assertNotIn("proceedings", self.scheduler.due(self.store))
        self.assertEqual(self.go("legislative").status, "OK_NO_CHANGE")     # następny cykl, inny runner
        # przed poprawką: FAILED_SOURCE_FORMAT nie jest zwalniany — posiedzenia czekały cały backoff
        self.assertIn("proceedings", self.scheduler.due(self.store))
        self.assertEqual([(s, d["error_code"]) for s, d in self.releases()], [("proceedings", "MARKUP_INSTEAD_OF_JSON")])

    def test_real_format_errors_still_keep_their_wait(self) -> None:
        for source_id in self.adapters:
            self.go(source_id)
        self.later(180)
        broken = self.go("proceedings", WireResponse(200, {"content-type": "application/json"}, b'{"items": ['))
        self.assertEqual((broken.status, broken.error_code), ("FAILED_SOURCE_FORMAT", "MALFORMED_RESPONSE"))
        self.later(15)
        self.go("legislative")
        self.assertNotIn("proceedings", self.scheduler.due(self.store))
        self.assertEqual(self.releases(), [])



for _name in [name for name in vars(host_backoff.HostRecovery) if name.startswith("test")]:
    setattr(BlockedRunner, _name, None)          # odziedziczone testy biegną we własnym module, nie drugi raz tutaj


if __name__ == "__main__":
    unittest.main()
