"""Wyszukiwanie na listach API przeszukuje wszystkie rekordy — regresja 20 XII 2026.

Listy z polem „q” (głosowania, procesy, interpelacje, akty; projekty rządowe: 8000) wczytywały 5000 najnowszych całych
rekordów i filtrowały je w Pythonie: powyżej 5000 rekordów danego rodzaju starsze trafienia znikały, a `total` był zaniżony — bez żadnej
informacji. Kopia bazy (17 XII): 1300 interpelacji, przybywa ok. 45 dziennie (limit za ok. 80 dni), aktów ok. 15
dziennie, a głosowań do 145 w jeden dzień posiedzenia.

Poprawka: przeszukiwane kolumny są czytane dla wszystkich wierszy (lekki odczyt), wczytywana jest tylko strona wyników.

Każdy przypadek pada na 203b064 i przechodzi z poprawką. Bez sieci, kontrolowany zegar.
"""
from __future__ import annotations

import shutil
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from gi_sources.adapters.eli import EliLegalActs
from gi_sources.adapters.govpl import RmLegislativeAgenda
from gi_sources.adapters.sejm import SejmInterpellations, SejmLegislation, SejmVotings
from gi_sources.api import PREFIX, Api
from gi_sources.store import Record, SourceStore

NOW = "2026-12-17T20:00:00Z"
OLD, NEW = "2026-11-01T10:00:00Z", "2026-12-10T10:00:00Z"

# (ścieżka, rodzaj, źródło, kolumna kolejności listy, pole payloadu przeszukiwane obok tytułu, liczba nowszych rekordów
# = dawny limit listy, więc trafienie jest pierwszym rekordem poza nim, klucz listy w odpowiedzi)
LISTS = (
    ("/poland/sejm/interpellations", "sejm_interpellation", SejmInterpellations.source_id, "source_updated_at", None, 5000, "interpellations"),
    ("/poland/sejm/votings", "sejm_voting", SejmVotings.source_id, "occurred_at", "title", 5000, "votings"),
    ("/poland/sejm/processes", "sejm_process", SejmLegislation.source_id, "source_updated_at", "description", 5000, "processes"),
    ("/poland/law/acts", "legal_act", EliLegalActs.source_id, "published_at", None, 5000, "acts"),
    ("/poland/government/projects", "government_project", RmLegislativeAgenda.source_id, "published_at", "number", 8000, "projects"),
)


class ListSearchCoversEveryRecord(unittest.TestCase):
    def setUp(self) -> None:
        directory = Path(tempfile.mkdtemp(prefix="gi-runner-search-"))
        self.addCleanup(shutil.rmtree, directory, True)
        self.path = directory / "store.sqlite3"
        adapters = {cls.source_id: cls() for cls in (SejmInterpellations, SejmVotings, SejmLegislation, EliLegalActs,
                                                     RmLegislativeAgenda)}
        self.api = Api(self.path, adapters, now=lambda: datetime(2026, 12, 17, 20, 0, tzinfo=timezone.utc))

    def fill(self, record_type: str, source_id: str, column: str, field: str | None, needle_in_payload: bool, bulk: int) -> None:
        """Jedno trafienie (najstarsze) i `bulk` nowszych rekordów tego samego rodzaju bez trafienia."""
        def record(key: str, title: str, when: str, payload: dict) -> Record:
            times = {"occurred_at": None, "published_at": None, "source_updated_at": None}
            times[column] = when[:10] if column == "published_at" else when
            return Record("%s:%s" % (record_type, key), record_type, source_id, key, payload, "a" * 64, title=title, **times)

        hit_payload = {field: "Sprawa żółwiowa"} if needle_in_payload else {}
        hit_title = "Rekord bez słowa kluczowego" if needle_in_payload else "Interpelacja w sprawie ŻÓŁWIOWEJ hodowli"
        with closing(SourceStore(self.path, data_nature="TEST_FIXTURE")) as store:
            store.put_record(record("hit", hit_title, OLD, hit_payload), run_id="fixture", now=NOW, parser_version="1",
                             rights_ref="fixture")
            store.put_record(record("template", "Zwykły rekord", NEW, {}), run_id="fixture", now=NOW, parser_version="1",
                             rights_ref="fixture")
            columns = [row[1] for row in store.db.execute("PRAGMA table_info(records)")]
            copied = ", ".join("?||n" if name in ("canonical_id", "source_record_id") else name for name in columns)
            store.db.execute("WITH RECURSIVE seq(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM seq WHERE n<?) "
                             "INSERT INTO records SELECT " + copied + " FROM records, seq WHERE canonical_id=?",
                             (bulk - 1, record_type + ":bulk:", "bulk:", record_type + ":template"))

    def search(self, path: str) -> dict:
        status, body = self.api.get(PREFIX + path, {"q": "żółwiow"})
        self.assertEqual(status, 200, body)
        return body["data"]

    def test_the_oldest_match_is_found_past_the_old_cap(self) -> None:
        for path, record_type, source_id, column, field, bulk, key in LISTS:
            for in_payload in ((False, True) if field else (False,)):
                with self.subTest(path=path, in_payload=in_payload):
                    self.setUp()
                    self.fill(record_type, source_id, column, field, in_payload, bulk)
                    data = self.search(path)
                    self.assertEqual(data["total"], 1)
                    self.assertEqual([item["canonical_id"] for item in data[key]], [record_type + ":hit"])


if __name__ == "__main__":
    unittest.main()
