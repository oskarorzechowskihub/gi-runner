"""The first real change at the source after a parser update is a change, not a reread (GI-ODCZYT-BEZ-ZMIAN).

REREAD_SQL compared the parser of a revision with the parser of the revision before it. A record the new parser read and
found unchanged keeps its last revision from the old parser (no revision is written for identical content, and revisions
are append-only), so the next change at the source — days later — was a "reread": out of the edition as "zmiana sposobu
odczytu w GI — brak dowodu zmiany u źródła". 20 XII 2026 that held for every record of sejm-proceedings/2,
sejm-interpellations/2, eli-acts/2 and ec-press/2 not changed by the update itself.

The store now records the reader of the last reading of a record (also an unchanged one) and says in the change whether
its previous reading came from another parser. Changes stored before carry no flag and are judged as before.
"""
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from gi_sources.newsroom import build_feed
from gi_sources.store import REREAD_SQL, Record, SourceStore

NOW = datetime.fromisoformat("2026-12-17T19:54:00+00:00")
ACT = Record("eli:DU/2026/1706", "legal_act", "fixture-source", "1706",
             {"display_address": "Dz.U. 2026 poz. 1706", "entry_into_force": "2027-01-01"}, "a" * 64,
             title="Rozporządzenie 1706", document_url="https://example.test/1706", published_at="2026-12-17")
CHANGED = replace(ACT, payload={**ACT.payload, "entry_into_force": "2027-02-01"}, response_sha256="b" * 64)


def put(store, record, when, parser):
    return store.put_record(record, run_id="fixture-" + when, now=when, parser_version=parser, rights_ref="fixture")


class FirstChangeAfterParserUpdate(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.store = SourceStore(Path(self.temp.name) / "gi.sqlite", data_nature="TEST_FIXTURE")

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def test_change_after_an_unchanged_reading_by_the_new_parser_is_the_sources(self):
        self.assertEqual(put(self.store, ACT, "2026-12-17T10:00:00Z", "p/1"), "NEW")
        self.assertEqual(put(self.store, ACT, "2026-12-17T11:00:00Z", "p/2"), "UNCHANGED")   # new reader, same content
        self.assertEqual(put(self.store, CHANGED, "2026-12-17T12:00:00Z", "p/2"), "REVISED")  # the source changed it
        self.assertEqual([(c["kind"], c["reader_changed"]) for c in self.store.changes()], [("REVISED", False), ("NEW", False)])
        feed = build_feed(self.store, {}, edition=date(2026, 12, 17), now=NOW)
        self.assertEqual(sorted(e["change_kind"] for e in feed["events"]), ["NEW", "REVISED"])

    def test_unchanged_reading_records_its_reader(self):
        put(self.store, ACT, "2026-12-17T10:00:00Z", "p/1")
        put(self.store, ACT, "2026-12-17T11:00:00Z", "p/2")
        self.assertEqual(self.store.record(ACT.canonical_id)["parser_version"], "p/2")
        self.assertEqual(self.store.record(ACT.canonical_id)["revision"], 1)             # no revision for the same content

    def test_change_at_the_first_reading_by_the_new_parser_is_still_a_reread(self):
        put(self.store, ACT, "2026-12-17T10:00:00Z", "p/1")
        put(self.store, replace(ACT, payload={**ACT.payload, "read_more": True}), "2026-12-17T11:00:00Z", "p/2")
        self.assertEqual([(c["kind"], c["reader_changed"]) for c in self.store.changes()], [("REVISED", True), ("NEW", False)])
        feed = build_feed(self.store, {}, edition=date(2026, 12, 17), now=NOW)
        self.assertEqual([e["change_kind"] for e in feed["events"]], ["NEW"])

    def test_changes_stored_before_the_flag_are_judged_as_before(self):
        put(self.store, ACT, "2026-12-17T10:00:00Z", "p/1")
        put(self.store, CHANGED, "2026-12-17T11:00:00Z", "p/2")                             # revision 2, other parser
        put(self.store, ACT, "2026-12-17T12:00:00Z", "p/2")                                 # revision 3, same parser
        for revision in (2, 3):
            self.store.add_change(now="2026-12-17T13:00:00Z", run_id="legacy", source_id=ACT.source_id, kind="REVISED",
                                  entity_kind="record", entity_id=ACT.canonical_id, record_type=ACT.record_type,
                                  title=ACT.title, detail={"revision": revision, "changed": []})
        legacy = self.store.db.execute("SELECT json_extract(c.detail_json,'$.revision'), " + REREAD_SQL +
                                       " FROM changes c WHERE c.run_id='legacy' ORDER BY 1").fetchall()
        self.assertEqual([tuple(row) for row in legacy], [(2, 1), (3, 0)])


if __name__ == "__main__":
    unittest.main()
