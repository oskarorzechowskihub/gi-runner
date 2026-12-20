"""Self-check: no route of the read API ends in an exception (a 500 for the reader), whatever a query parameter holds.

Generalises test_claude_api_edge_input_20261220 (five 500s found by fuzzing, 20 XII 2026) to the whole class: every route
in ``Api.routes``, every query parameter it declares, a list of hostile values. A route added later is covered without
editing this test. Paths with parameters are built from candidate segments that the route's own pattern accepts.
Same test as in global-intelligence (gi_sources is shared code).
"""
from __future__ import annotations

import itertools
import shutil
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from gi_sources.adapters.eli import EliLegalActs
from gi_sources.adapters.nbp import NbpExchangeRates
from gi_sources.adapters.sejm import SejmInterpellations, SejmLegislation, SejmMembers, SejmProceedings, SejmVotings
from gi_sources.api import PREFIX, Api
from gi_sources.store import SourceStore

HOSTILE = ("", " ", "0", "-1", "1e3", " 5", "²", "1²", "٣", "9" * 25, "0001-01-01", "9999-12-31", "2026-02-30",
           "2026-12-17T10:00:00Z", "0001-01-01T00:00:00Z", "9999-12-31T23:59:59Z", "x" * 121, "../a", "%", "_", "'\"",
           "\\", "\x00x", "ąę", "true")
SEGMENTS = ("1", "0", "69", "9999", "99999", "٣", "DU", "MP", "2026", "0000", "ABC", "x-1", "UD" + "9" * 14)
ADAPTERS = (SejmProceedings, SejmVotings, SejmLegislation, SejmMembers, SejmInterpellations, EliLegalActs,
            NbpExchangeRates)


def concrete_paths(pattern, limit: int = 6) -> list[str]:
    """Paths the route accepts, built from SEGMENTS (at most ``limit``)."""
    source = pattern.pattern
    groups = pattern.groups
    if groups == 0:
        return [source[1:-1]]
    found: list[str] = []
    skeleton = source[1:-1]
    for combo in itertools.product(SEGMENTS, repeat=groups):
        path = skeleton
        for value in combo:                                   # replace each "(…)" group, left to right
            start = path.index("(")
            depth, end = 0, start
            for end, char in enumerate(path[start:], start):
                depth += char == "("
                depth -= char == ")"
                if depth == 0:
                    break
            path = path[:start] + value + path[end + 1:]
        if pattern.match(path):
            found.append(path)
            if len(found) >= limit:
                break
    return found


class EveryRouteSurvivesHostileInput(unittest.TestCase):
    def setUp(self) -> None:
        directory = Path(tempfile.mkdtemp(prefix="gi-runner-api-no500-"))
        self.addCleanup(shutil.rmtree, directory, True)
        path = directory / "store.sqlite3"
        SourceStore(path, data_nature="TEST_FIXTURE").close()
        self.api = Api(path, {cls.source_id: cls() for cls in ADAPTERS},
                       now=lambda: datetime(2026, 12, 17, 20, 0, tzinfo=timezone.utc))

    def test_no_route_raises_or_answers_500(self) -> None:
        failures: list[str] = []
        calls = 0
        for pattern, _handler, allowed in self.api.routes:
            paths = concrete_paths(pattern)
            self.assertTrue(paths, f"no sample path for route {pattern.pattern}")
            for path in paths:
                queries = [{}] + [{name: value} for name in allowed for value in HOSTILE]
                queries += [{name: value for name in allowed} for value in HOSTILE if allowed]
                for query in queries:
                    calls += 1
                    try:
                        status, _body = self.api.get(PREFIX + path, query)
                    except Exception as error:  # the loopback server would answer 500 INTERNAL_ERROR
                        failures.append(f"{path} {query!r}: {type(error).__name__}: {str(error)[:80]}")
                        continue
                    if status >= 500 and status != 503:
                        failures.append(f"{path} {query!r}: HTTP {status}")
        self.assertGreater(calls, 1000)
        self.assertEqual(failures[:20], [], f"{len(failures)} of {calls} calls failed")


if __name__ == "__main__":
    unittest.main()
