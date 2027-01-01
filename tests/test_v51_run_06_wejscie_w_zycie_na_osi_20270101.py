"""V51-RUN-06 (GIA-11, w aplikacji R52-GI-163): oś procesu nie nazywa obowiązującym aktu, który dopiero wejdzie w życie.

Przyczyna: Dziennik Ustaw podaje dzień wejścia w życie z góry. Etapy (lifecycle) czekają na ten dzień od R52-GI-162, ale pole `axis`
tej samej odpowiedzi API miało krok ENTRY_INTO_FORCE „CONFIRMED” od chwili ogłoszenia. Poprawka jak w aplikacji (7598bbe).

Oczekiwanie (zapisane przed poprawką; dane fikcyjne, bez sieci): obie osie mówią to samo; granicą jest północ w Polsce; dzień widać
od razu; brak daty u źródła pozostaje brakiem daty.
"""
from __future__ import annotations

import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from gi_sources.api import Api  # noqa: E402
from gi_sources.lifecycle import ELI_SOURCE, SEJM_SOURCE  # noqa: E402
from gi_sources.store import Link, Record  # noqa: E402
from test_claude_v51_newsroom_20261220 import GOOD, Base  # noqa: E402

PROCESS, STARTS = "sejm:10:process:1", "2027-01-02"


class EntryIntoForce(Base):
    SOURCES = (SEJM_SOURCE, ELI_SOURCE)

    def axis(self, now: datetime, starts: str | None = STARTS) -> dict:
        self.put(Record(PROCESS, "sejm_process", SEJM_SOURCE, "1", {"term": 10, "number": "1", "stages": [], "document_date": "2026-12-15"},
                        GOOD, title="Proces", document_url="https://sejm.gov.pl/1"))
        self.put(Record("eli:DU/2026/1", "legal_act", ELI_SOURCE, "1", {"comments": "z wyjątkiem art. 5"}, GOOD, title="Akt",
                        document_url="https://eli.gov.pl/1", published_at="2026-12-16", effective_from=starts))
        self.store.put_link(Link(PROCESS, "PUBLISHED_AS", "eli:DU/2026/1", {}), source_id=SEJM_SOURCE, now="2026-12-17T10:01:00Z")
        data = Api(self.path, self.adapters, now=lambda: now).sejm_process(self.store, {}, "1")[0]
        step = next(step for step in data["axis"] if step["step"] == "ENTRY_INTO_FORCE")
        phase = data["lifecycle"]["phases"][-1]
        self.assertEqual((phase["phase"], phase["state"], phase["date"]), ("IN_FORCE", step["state"], step["date"]))
        self.assertEqual((step["identifier"], step["note"]), ("DU/2026/1", "z wyjątkiem art. 5"))
        return step

    def test_the_day_comes_at_midnight_in_poland(self) -> None:
        for now, state in ((datetime(2027, 1, 1, 22, 59, tzinfo=timezone.utc), "PENDING"),
                           (datetime(2027, 1, 1, 23, 0, tzinfo=timezone.utc), "CONFIRMED"),
                           (datetime(2027, 6, 1, 12, 0, tzinfo=timezone.utc), "CONFIRMED")):
            with self.subTest(now=now):
                step = self.axis(now)
                self.assertEqual((step["state"], step["date"]), (state, STARTS))

    def test_no_date_is_still_no_date(self) -> None:
        step = self.axis(datetime(2027, 1, 9, tzinfo=timezone.utc), starts=None)
        self.assertEqual((step["state"], step["date"]), ("NOT_STATED_IN_SOURCE", None))


if __name__ == "__main__":
    unittest.main()
