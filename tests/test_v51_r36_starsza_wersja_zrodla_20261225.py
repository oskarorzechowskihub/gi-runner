"""V51 R36: odpowiedź źródła starsza niż zapisana wersja rekordu nie cofa rekordu.

Sejm (changeDate, lastModified) i ELI (changeDate) podają chwilę ostatniej zmiany rekordu (source_updated_at). Gdy odpowiedź
przyjdzie z nieaktualnej kopii po stronie źródła (pamięć podręczna, inny węzeł, powtórzona strona), z wcześniejszą chwilą
zmiany i dawną treścią, magazyn zapisywał ją jako kolejną rewizję: bieżący stan rekordu wracał do starszego (np. proces
UCHWALONO → W KOMISJI w eksporcie i API), a następny poprawny odczyt dawał jeszcze jedną rewizję — dwie fałszywe korekty.
Na 0960169: rewizja 3 = stara treść (test pada). Oczekiwanie: wcześniejsza chwila zmiany z treścią jednej z dawnych rewizji,
tym samym czytnikiem, niczego nie zmienia (OLDER_VERSION, liczona jak bez zmian); nowa treść z wcześniejszą chwilą (powtórzona
godzina przy zmianie czasu), nowsza i równa chwila, rekord bez chwili zmiany i odczyt nowym czytnikiem — rewizja jak dotąd.
Dane TEST_FIXTURE, bez sieci.
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from gi_sources.adapters.sejm import SejmLegislation  # noqa: E402
from gi_sources.store import Record, SourceStore  # noqa: E402
from test_claude_review_sources_20261218 import SEJM, SejmCase, reply  # noqa: E402

SOURCE = "sejm-legislative-processes"


def record(status, updated, title="Projekt A"):
    return Record(canonical_id="sejm:process:X1", record_type="sejm_process", source_id=SOURCE, source_record_id="X1",
                  payload={"number": "1"}, response_sha256="0" * 64, title=title, source_updated_at=updated, status=status)


class OlderSourceVersion(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = SourceStore(Path(temp.name) / "gi.sqlite3", data_nature="TEST_FIXTURE")
        self.addCleanup(self.store.close)
        self.store.ensure_source(SOURCE, 900)
        self.put(record("W KOMISJI", "2026-12-20T10:00:00Z"), "2026-12-20T10:05:00Z")
        self.assertEqual(self.put(record("UCHWALONO", "2026-12-22T10:00:00Z"), "2026-12-22T10:05:00Z"), "REVISED")

    def put(self, rec, now, parser="p1"):
        return self.store.put_record(rec, run_id="run-" + now, now=now, parser_version=parser, rights_ref="x")

    def changes(self):
        return [row[0] for row in self.store.db.execute("SELECT kind FROM changes WHERE entity_id='sejm:process:X1' ORDER BY rowid")]

    def current(self):
        r = self.store.record("sejm:process:X1")
        return r["status"], r["source_updated_at"], r["revision"]

    def test_an_older_answer_does_not_turn_the_record_back(self):
        self.assertEqual(self.put(record("W KOMISJI", "2026-12-20T10:00:00Z"), "2026-12-22T10:20:00Z"), "OLDER_VERSION")
        self.assertEqual(self.current(), ("UCHWALONO", "2026-12-22T10:00:00Z", 2))
        self.assertEqual(self.put(record("UCHWALONO", "2026-12-22T10:00:00Z"), "2026-12-22T10:35:00Z"), "UNCHANGED")
        self.assertEqual(self.changes(), ["NEW", "REVISED"])                     # żadnej fałszywej korekty

    def test_the_same_content_with_an_older_stamp_keeps_the_later_stamp(self):
        self.assertEqual(self.put(record("UCHWALONO", "2026-12-21T09:00:00Z"), "2026-12-22T10:20:00Z"), "UNCHANGED")
        self.assertEqual(self.current(), ("UCHWALONO", "2026-12-22T10:00:00Z", 2))
        self.assertEqual(self.put(record("W KOMISJI", "2026-12-21T09:00:00Z"), "2026-12-22T10:35:00Z"), "OLDER_VERSION")

    def test_newer_and_equal_stamps_and_records_without_a_stamp_are_revised_as_before(self):
        self.assertEqual(self.put(record("OPUBLIKOWANO", "2026-12-23T08:00:00Z"), "2026-12-23T08:05:00Z"), "REVISED")
        self.assertEqual(self.put(record("OPUBLIKOWANO", "2026-12-23T08:00:00Z", title="Projekt A (popr.)"), "2026-12-23T08:20:00Z"),
                         "REVISED")                                                # ta sama chwila, inna treść: zmiana źródła
        self.assertEqual(self.put(record("W KOMISJI", None), "2026-12-23T08:35:00Z"), "REVISED")
        self.assertEqual(self.current(), ("W KOMISJI", None, 5))

    def test_new_content_with_an_earlier_stamp_is_still_a_change(self):
        # Dwie zmiany w powtórzonej godzinie jesiennej zmiany czasu: czas ścienny Warszawy drugiej może wyjść wcześniejszy.
        self.assertEqual(self.put(record("SKIEROWANO DO SENATU", "2026-12-22T09:30:00Z"), "2026-12-22T10:20:00Z"), "REVISED")
        self.assertEqual(self.current(), ("SKIEROWANO DO SENATU", "2026-12-22T09:30:00Z", 3))

    def test_a_return_to_earlier_content_with_the_same_stamp_is_a_change(self):
        self.assertEqual(self.put(record("W KOMISJI", "2026-12-22T10:00:00Z"), "2026-12-22T10:20:00Z"), "REVISED")

    def test_a_stamp_from_the_future_does_not_outrank_its_correction(self):
        self.assertEqual(self.put(record("UCHWALONO", "2062-12-22T10:00:00Z"), "2026-12-22T10:20:00Z"), "UNCHANGED")
        self.assertEqual(self.put(record("UCHWALONO", "2026-12-22T10:10:00Z"), "2026-12-22T10:35:00Z"), "UNCHANGED")
        self.assertEqual(self.current(), ("UCHWALONO", "2026-12-22T10:10:00Z", 2))
        self.put(record("UCHWALONO", "2062-12-22T10:00:00Z"), "2026-12-22T10:50:00Z")
        self.assertEqual(self.put(record("W KOMISJI", "2026-12-22T10:55:00Z"), "2026-12-22T11:00:00Z"), "REVISED")

    def test_a_new_reader_may_restate_the_record(self):
        # Nowa wersja czytnika może inaczej przeliczyć chwilę zmiany (np. strefa czasowa): to odczyt od nowa, nie stara kopia.
        self.assertEqual(self.put(record("W KOMISJI", "2026-12-22T09:00:00Z"), "2026-12-22T10:20:00Z", parser="p2"), "REVISED")


class StaleAnswerInARun(SejmCase):
    """Cały przebieg źródła: lista i szczegół procesu z nieaktualnej kopii u źródła."""

    def run_with(self, title, mark):
        process = {"number": "100", "title": title, "changeDate": mark, "documentType": "projekt ustawy",
                   "processStartDate": "2026-11-20", "documentDate": "2026-11-20"}
        self.source.on(SEJM + r"/term10/processes\?", reply([{"number": "100", "changeDate": mark}]))
        self.source.on(SEJM + r"/term10/processes/100$", reply(process))
        self.source.on(SEJM + r"/term10/prints$", reply([]))
        self.clock.advance(1800)
        self.assertIn(self.run_adapter(SejmLegislation()).status, ("OK", "OK_NO_CHANGE"))
        row = self.store.db.execute("SELECT title,revision,source_updated_at FROM records WHERE record_type='sejm_process'").fetchone()
        return tuple(row), json.loads(self.store.runs(SOURCE, 1)[0]["notes_json"] or "{}").get("older_versions_ignored")

    def test_the_ignored_answer_is_named_in_the_run(self):
        self.assertEqual(self.run_with("Projekt", "2026-11-25T08:30:00"), (("Projekt", 1, "2026-11-25T07:30:00Z"), None))
        current = ("Projekt po zmianie", 2, "2026-11-25T08:00:00Z")
        self.assertEqual(self.run_with("Projekt po zmianie", "2026-11-25T09:00:00"), (current, None))
        self.assertEqual(self.run_with("Projekt", "2026-11-25T08:30:00"), (current, 1))
        self.assertEqual(self.run_with("Projekt po zmianie", "2026-11-25T09:00:00"), (current, None))


if __name__ == "__main__":
    unittest.main()
