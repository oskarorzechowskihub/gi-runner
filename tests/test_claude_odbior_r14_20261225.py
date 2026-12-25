"""Odbiór Astry R14 i R14b: jedna reguła końca listy we wszystkich pięciu listach ze stronami.

`next_offset: null` bez `truncated` = koniec listy. Z `truncated: true` = są dalsze pozycje, ale za granicą przesunięcia.
Granice są tu zmniejszone, żeby czytać całe listy; prawdziwe (100000 i 1000000) sprawdza test_astra_pages.
"""
from datetime import timedelta
from unittest.mock import patch

import test_claude_r52_tomy_20261223 as tomes
from gi_sources import api as module
from gi_sources.api import Api, PREFIX
from gi_sources.registry import build_adapters
from gi_sources.store import Record, SourceStore, utc_text
from runner import volumes_proof


class OneRule(tomes.Case):
    DAYS = 5

    def setUp(self):
        super().setUp()
        end = tomes.FIRST + timedelta(days=self.DAYS)
        with SourceStore(self.db) as store:
            for n in range(9):
                stamp = utc_text(tomes.FIRST + timedelta(hours=n))
                store.put_record(Record("eli:DU/2026/%d" % (100 + n), "legal_act", source_id="sejm-eli-legal-acts",
                                        source_record_id="DU/2026/%d" % (100 + n), title="Ustawa próbna %d" % n, payload={},
                                        published_at=stamp[:10], response_sha256="%064x" % n), now=stamp, **tomes.WHEN)
                store.log_event(now=stamp, log_class="audit", component="test", action="x", status="OK", correlation_id=str(n),
                                app_version="1")
        self.api = Api(self.db, build_adapters(), now=lambda: end)
        window = {"since": utc_text(tomes.FIRST - timedelta(days=1)), "until": utc_text(end)}
        self.lists = {"/changes": ({"all": "1"}, "changes"), "/events": ({}, "events"), "/search": ({"q": "ustawa"}, "results"),
                      "/ecosystem/audit": ({}, "events"),
                      "/editorial/brief/list": ({"list": "acts_published", **window}, "items")}

    def walk(self, route, limit=2):
        """Czytelnik, który idzie za next_offset do końca: (pozycje, ostatnia strona)."""
        fixed, key = self.lists[route]
        rows, offset = [], 0
        while offset is not None:
            status, body = self.api.get(PREFIX + route, {**fixed, "limit": str(limit), "offset": str(offset)})
            self.assertEqual(status, 200, (route, offset, body))      # a cursor given by the API is never refused by it
            data = body["data"]
            rows += data[key]
            offset = data["next_offset"]
        return rows, data

    def test_a_reader_reaches_the_cap_without_an_error_and_is_told_the_list_is_partial(self):
        for route in self.lists:
            with self.subTest(route=route):
                full, last = self.walk(route)
                self.assertNotIn("truncated", last)
                self.assertGreater(len(full), 6, "the fixture list is too short to test the cap")
                with patch.object(module, "MAX_OFFSET", 4), patch.object(module, "MAX_AUDIT_OFFSET", 4):
                    part, last = self.walk(route)
                self.assertEqual((part, last["next_offset"], last["truncated"]), (full[:6], None, True))

    def test_a_list_that_ends_exactly_at_the_cap_is_complete(self):
        for route in self.lists:
            with self.subTest(route=route):
                full, _last = self.walk(route, limit=1)
                with patch.object(module, "MAX_OFFSET", len(full) - 1), patch.object(module, "MAX_AUDIT_OFFSET", len(full) - 1):
                    same, last = self.walk(route, limit=1)
                self.assertEqual(same, full)
                self.assertNotIn("truncated", last)

    def test_the_proof_refuses_a_really_capped_list(self):
        with patch.object(module, "MAX_OFFSET", 2), patch.object(volumes_proof, "PAGE", 2):
            with self.assertRaisesRegex(RuntimeError, "Incomplete API page /changes at 2"):
                volumes_proof.answers(self.db, [tomes.FIRST.date()], 1)
