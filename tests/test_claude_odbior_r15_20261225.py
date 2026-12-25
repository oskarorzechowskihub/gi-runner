"""Odbiór Astry R15: strona, która nie posuwa odczytu naprzód, kończy dowód błędem, a nie pętlą bez końca."""
from unittest.mock import patch

import test_claude_r52_tomy_20261223 as tomes
from gi_sources.api import Api, PREFIX
from runner import volumes_proof


class Progress(tomes.Case):
    DAYS = 2

    def test_a_page_that_does_not_advance_ends_the_proof(self):
        real = Api.get
        for following in (0, 200):                       # first page: the same offset; second page: 200 again
            asked = []

            def answer(api, path, query):
                if path != PREFIX + "/events":
                    return real(api, path, query)
                asked.append(int(query["offset"]))
                if len(asked) > 3:
                    raise AssertionError("the same page is read again and again")
                return 200, {"data": {"next_offset": following}}

            with self.subTest(following=following), patch.object(Api, "get", answer):
                with self.assertRaisesRegex(RuntimeError, "Incomplete API page /events at %d" % following):
                    volumes_proof.answers(self.db, [tomes.FIRST.date()], 1)
                self.assertEqual(asked, sorted(set(asked)))
