"""V51-RUN-11 (S2-196): pismo do interpelacji bez informacji o przedłużeniu terminu nie jest zapisywane jako odpowiedź.

Przyczyna: `reply.get("prolongation") is True` zamieniało brak pola na „nie przedłużono”, a stan interpelacji czytał to jako ANSWERED,
które aplikacja pokazuje słowami „Jest odpowiedź”. Sejm tego nie powiedział. Ta sama klasa usterki co S2-186 (mandat posła).
Prawdziwej próbki bez tego pola nie ma, więc test używa odpowiedzi zmyślonej na wzór prawdziwej.

Oczekiwanie (zapisane przed poprawką; dane fikcyjne, bez sieci): brak, null i wartość innego typu znaczą „nie podano” (None), a stan
interpelacji to UNKNOWN, jak dla mandatu. Jedno pismo, które na pewno nie jest przedłużeniem, wystarcza do ANSWERED. Zapisy z
podanym polem są co do znaku takie jak dotąd, więc ponowny odczyt nie daje korekty. Baza i API znają stan UNKNOWN.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from gi_sources.adapters.sejm import SejmInterpellations  # noqa: E402
from gi_sources.api import PREFIX, Api  # noqa: E402
from gi_sources.store import Record, SourceStore  # noqa: E402

MISSING = object()


def reply(prolongation: object = MISSING) -> dict:
    item = {"key": "DAAAAA", "receiptDate": "2026-12-10", "lastModified": "2026-12-10T00:00:00", "from": "podsekretarz stanu Test",
            "onlyAttachment": False, "links": [{"rel": "web-body", "href": "https://www.sejm.gov.pl/odp1"}]}
    return item if prolongation is MISSING else {**item, "prolongation": prolongation}


def read(*replies: dict, number: int = 1) -> Record:
    return SejmInterpellations._record(10, {"num": number, "title": "Interpelacja %d" % number, "lastModified": "2026-12-10T10:00:00",
                                            "receiptDate": "2026-12-01", "sentDate": "2026-12-02", "from": ["7"], "to": ["minister testów"],
                                            "replies": list(replies)}, "a" * 64, "interpellations")


class NotStated(unittest.TestCase):
    def test_no_information_is_not_an_answer(self) -> None:
        for name, item in (("brak pola", reply()), ("null", reply(None)), ("napis", reply("true")), ("liczba", reply(0))):
            with self.subTest(name):
                record = read(item)
                self.assertEqual((record.status, record.payload["replies"][0]["prolongation"]), ("UNKNOWN", None))
        self.assertEqual(read(reply(True), reply()).status, "UNKNOWN")           # przedłużono, a drugie pismo: nie wiadomo

    def test_what_the_sejm_states_reads_as_before(self) -> None:
        for replies, status in (((), "AWAITING_REPLY"), ((reply(True),), "PROLONGED"), ((reply(False),), "ANSWERED"),
                                ((reply(True), reply(False)), "ANSWERED"), ((reply(), reply(False)), "ANSWERED")):
            with self.subTest(status=status, replies=len(replies)):
                self.assertEqual(read(*replies).status, status)

    def test_an_old_store_sees_no_change_and_the_api_lists_the_unknown(self) -> None:
        old = {"term": 10, "number": 1, "receipt_date": "2026-12-01", "sent_date": "2026-12-02", "from_mp_ids": ["7"],
               "to": ["minister testów"], "answer_delayed_days": None,
               "replies": [{"key": "DAAAAA", "receipt_date": "2026-12-10", "from": "podsekretarz stanu Test", "prolongation": False,
                            "only_attachment": False, "url": "https://www.sejm.gov.pl/odp1"}]}      # zapis sprzed poprawki
        known, unknown = read(reply(False)), read(reply(), number=2)
        self.assertEqual(known.payload, old)
        with TemporaryDirectory() as temp:
            path = Path(temp) / "store.sqlite3"
            with SourceStore(path, data_nature="TEST_FIXTURE") as store, store.unit():
                seen = [store.put_record(record, run_id="r", now=now, parser_version=SejmInterpellations.parser_version, rights_ref="t")
                        for record, now in ((known, "2026-12-10T12:00:00Z"), (known, "2026-12-10T18:00:00Z"), (unknown, "2026-12-10T18:00:00Z"))]
            self.assertEqual(seen, ["NEW", "UNCHANGED", "NEW"])
            api = Api(path, {})
            for status, numbers in (("UNKNOWN", [2]), ("ANSWERED", [1]), ("PROLONGED", [])):
                code, body = api.get(PREFIX + "/poland/sejm/interpellations", {"status": status})
                self.assertEqual((code, [item["number"] for item in body["data"]["interpellations"]]), (200, numbers))
            self.assertEqual(api.get(PREFIX + "/poland/sejm/interpellations", {"status": "INNY"})[0], 400)


if __name__ == "__main__":
    unittest.main()
