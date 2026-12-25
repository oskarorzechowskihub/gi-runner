"""V51 H-R39-a (potwierdzona na kopii prawdziwej bazy): katalog projektów Banku Światowego podaje część krajów dawnym kodem.

Trzy projekty zatwierdzone w listopadzie 2026 miały kod GZ (Zachodni Brzeg i Gaza) albo ZR (Demokratyczna Republika Konga). Zapisane
bez zamiany nie należały do żadnego kraju: brakowało ich na mapie i w danych kraju pod PS i CD. Bez sieci."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from gi_sources.adapters import worldbank_projects  # noqa: E402
from gi_sources.adapters.worldbank_projects import WorldBankProjects  # noqa: E402
from test_claude_review_sources_20261218 import StoreCase, reply  # noqa: E402
from test_claude_wb_regional_projects_20261219 import API, project  # noqa: E402


class OldCountryCodes(StoreCase):
    def read(self, reader, codes):
        self.source.on(API, reply({"os": "0", "projects": {"P51%04d" % n: project("P51%04d" % n, [code]) for n, code in enumerate(codes)}}))
        result = self.run_adapter(reader)
        self.assertEqual((result.status, result.counters["rejected"]), ("OK", 0))
        return [self.store.record("worldbank:project:P51%04d" % n)["payload"]["geo"] for n in range(len(codes))]

    def test_old_codes_are_stored_as_iso_and_the_others_stay(self):
        self.assertEqual(self.read(WorldBankProjects(), ["GZ", "ZR", "RY", "TP", "KE", "XK", "PS", "CD"]),
                         ["PS", "CD", "YE", "TL", "KE", "XK", "PS", "CD"])

    def test_records_read_before_the_correction_are_a_reread_not_a_change_at_the_source(self):
        before = WorldBankProjects()
        before.parser_version = "worldbank-projects/1"
        with mock.patch.dict(worldbank_projects.OLD_CODES, clear=True):
            self.assertEqual(self.read(before, ["GZ"]), ["GZ"])
        self.clock.advance(7 * 3600)
        self.assertEqual(self.read(WorldBankProjects(), ["GZ"]), ["PS"])
        detail = self.store.db.execute("SELECT detail_json FROM changes WHERE kind='REVISED'").fetchall()
        self.assertEqual(len(detail), 1)
        self.assertIn('"reread":true', detail[0][0])


if __name__ == "__main__":
    unittest.main()
