"""Read API: an unusual but well-formed parameter is a 400 for the reader, never a 500 (fuzz of 1830 calls, 20 XII 2026).

Same fix as in global-intelligence (gi_sources is shared code). Before the fix five inputs ended in an exception, which
the loopback server turns into 500 INTERNAL_ERROR:
- a date at the edge of the calendar (``0001-01-01``, ``9999-12-31``): the edition window takes a day off and the
  calendar adds 45 days, so ``date`` arithmetic overflowed (OverflowError);
- a sitting number written with a superscript digit (``²``): ``str.isdigit`` accepts it, ``int`` does not (ValueError);
- a sitting number of 25 digits: valid for ``int``, too large for an SQLite INTEGER (OverflowError).
"""
from __future__ import annotations

import shutil
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from gi_sources.adapters.sejm import SejmLegislation, SejmProceedings, SejmVotings
from gi_sources.api import PREFIX, Api
from gi_sources.store import SourceStore

EDGE_DATES = ("0001-01-01", "0001-01-02", "1799-12-31", "3000-01-01", "9999-12-30", "9999-12-31")
EDGE_NUMBERS = ("²", "1²", "٣", "9" * 25, "1234567")
DATE_ROUTES = (("/calendar", "from"), ("/calendar", "to"), ("/editorial/newsroom", "date"), ("/overview/current", "date"),
               ("/poland/sejm/votings", "date"), ("/poland/sejm/overview", "date"))


class EdgeInput(unittest.TestCase):
    def setUp(self) -> None:
        directory = Path(tempfile.mkdtemp(prefix="gi-runner-api-edge-"))
        self.addCleanup(shutil.rmtree, directory, True)
        path = directory / "store.sqlite3"
        SourceStore(path, data_nature="TEST_FIXTURE").close()
        adapters = {cls.source_id: cls() for cls in (SejmProceedings, SejmVotings, SejmLegislation)}
        self.api = Api(path, adapters, now=lambda: datetime(2026, 12, 17, 20, 0, tzinfo=timezone.utc))

    def call(self, path: str, query: dict[str, str]) -> tuple[int, dict]:
        try:
            return self.api.get(PREFIX + path, query)
        except Exception as error:  # the server would answer 500 INTERNAL_ERROR
            self.fail(f"{path} {query}: {type(error).__name__}: {error}")

    def test_dates_at_the_edge_of_the_calendar_are_invalid_dates(self) -> None:
        for path, name in DATE_ROUTES:
            for value in EDGE_DATES:
                with self.subTest(path=path, name=name, value=value):
                    status, body = self.call(path, {name: value})
                    self.assertEqual((status, body.get("error")), (400, "INVALID_DATE"), body)

    def test_sitting_must_be_a_short_ascii_number(self) -> None:
        for value in EDGE_NUMBERS:
            with self.subTest(value=value):
                status, body = self.call("/poland/sejm/votings", {"sitting": value})
                self.assertEqual((status, body.get("error")), (400, "INVALID_SITTING"), body)

    def test_ordinary_values_still_work(self) -> None:
        for path, name in DATE_ROUTES:
            with self.subTest(path=path, name=name):
                status, body = self.call(path, {name: "2026-12-17"})
                self.assertEqual(status, 200, body)
        for value in ("1", "69", "123456"):
            with self.subTest(sitting=value):
                status, body = self.call("/poland/sejm/votings", {"sitting": value})
                self.assertEqual(status, 200, body)
        status, body = self.call("/calendar", {"from": "1800-01-01", "to": "1800-12-31"})
        self.assertEqual(status, 200, body)
        status, body = self.call("/calendar", {"from": "2999-12-01", "to": "2999-12-31"})
        self.assertEqual(status, 200, body)


if __name__ == "__main__":
    unittest.main()
