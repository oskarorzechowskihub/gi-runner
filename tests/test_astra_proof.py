from unittest.mock import patch

import test_claude_r52_tomy_20261223 as tomes
from gi_sources.api import Api, PREFIX
from runner import volumes_proof


class Completeness(tomes.Case):
    DAYS = 2

    def test_capped_pages_do_not_prove_full_read(self):
        real = Api.get
        for route, status, data in [
                ("/search", 200, {"next_offset": None, "truncated": True}),
                ("/events", 400, {}),
                ("/ecosystem/audit", 200, {"next_offset": None, "total": 1000002, "offset": 1000000, "events": [{}]}),
                ("/editorial/brief/list", 200, {"next_offset": None, "total": 100002, "offset": 100000, "items": [{}]})]:
            def answer(api, path, query):
                if path == PREFIX + route:
                    return status, {"data": data}
                return real(api, path, query)

            with self.subTest(route=route), patch.object(Api, "get", answer):
                with self.assertRaisesRegex(RuntimeError, "Incomplete API"):
                    volumes_proof.answers(self.db, [tomes.FIRST.date()], 1)
