"""V51-RUN-08: lista cyklu legislacyjnego w API obejmuje wszystkie procesy, a `total` podaje ich prawdziwą liczbę.

Przyczyna: /poland/legislation/lifecycle brało 400 ostatnio zmienionych procesów i z nich liczyło `total`. Czterystu pierwszego nie
było na żadnej stronie, także przy filtrze etapu, a odpowiedź nic o tym nie mówiła. Lista /poland/sejm/processes podawała wtedy
prawdziwą liczbę. W bazie z końca grudnia 2026 r. jest ok. 200 procesów, a przybywa ich co miesiąc.

Oczekiwanie (zapisane przed poprawką; dane fikcyjne, bez sieci): strony razem dają każdy proces dokładnie raz, od ostatnio
zmienionego; liczba jest taka jak w liście procesów; filtr etapu znajduje także najstarszy; rozwijana jest tylko widoczna strona.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from gi_sources import api as api_module  # noqa: E402
from gi_sources.api import PREFIX, Api  # noqa: E402
from gi_sources.store import Record, SourceStore  # noqa: E402

COUNT = 430


class WholeList(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        temp = TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        path = Path(temp.name) / "store.sqlite3"
        veto = [{"depth": 0, "type": "Veto", "name": "Weto Prezydenta", "date": "2026-11-01"}]
        with SourceStore(path, data_nature="TEST_FIXTURE") as store, store.unit():
            for n in range(COUNT):                                  # po trzy procesy z tą samą chwilą zmiany; zerowy najstarszy
                stamp = "2026-12-%02dT%02d:%02d:00Z" % (1 + n // 3 // 24 // 4, n // 3 // 4 % 24, n // 3 % 4 * 15)
                store.put_record(Record("sejm:10:process:%d" % n, "sejm_process", "sejm-legislative-processes", str(n),
                                        {"term": 10, "number": str(n), "stages": veto if n == 0 else []}, "a" * 64, title="Proces %d" % n,
                                        source_updated_at=stamp), run_id="r", now="2026-12-31T10:00:00Z", parser_version="1", rights_ref="t")
        cls.api = Api(path, {})

    def read(self, route: str = "/poland/legislation/lifecycle", **query: object) -> dict:
        status, body = self.api.get(PREFIX + route, {key: str(value) for key, value in query.items()})
        self.assertEqual(status, 200)
        return body["data"]

    def test_the_pages_give_every_process_once_and_the_true_number(self) -> None:
        pages = [self.read(limit=100, offset=offset) for offset in range(0, COUNT + 100, 100)]
        self.assertEqual({page["total"] for page in pages}, {COUNT})
        self.assertEqual(self.read("/poland/sejm/processes", limit=1)["total"], COUNT)
        numbers = [int(item["number"]) for page in pages for item in page["items"]]
        self.assertEqual(sorted(numbers), list(range(COUNT)))
        self.assertEqual([n // 3 for n in numbers], sorted((n // 3 for n in numbers), reverse=True))

    def test_the_phase_filter_sees_the_oldest_process(self) -> None:
        found = self.read(phase="PRESIDENT_DECISION")
        self.assertEqual((found["total"], [item["number"] for item in found["items"]]), (1, ["0"]))
        others = [self.read(phase="PRINT", limit=100, offset=offset) for offset in range(0, COUNT, 100)]
        self.assertEqual({page["total"] for page in others}, {COUNT - 1})
        self.assertEqual(len({item["number"] for page in others for item in page["items"]}), COUNT - 1)

    def test_only_the_visible_page_is_expanded(self) -> None:
        with mock.patch.object(api_module, "process_lifecycle", wraps=api_module.process_lifecycle) as expand:
            self.assertEqual(len(self.read(limit=7, offset=COUNT - 5)["items"]), 5)
        self.assertEqual(expand.call_count, 5)


if __name__ == "__main__":
    unittest.main()
