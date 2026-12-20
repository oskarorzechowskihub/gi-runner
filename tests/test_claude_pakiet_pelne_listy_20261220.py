"""Pakiet redakcyjny nie obcina list po cichu i podaje prawdziwe liczby — regresja 20 XII 2026.

Kopia bazy (17 XII): 3 i 4 XII Sejm przeprowadził 84 + 145 = 229 głosowań. Pakiet z okna od 2 XII 20:45 (redakcja
wybiera początek okna w aplikacji) czytał najwyżej 200 głosowań, najwcześniejszych: podawał „Głosowań w oknie: 200”
i listę 18 głosowań nad całością projektów zamiast 22 — cztery ostatnie zniknęły bez śladu. Etapy procesów (limit 300)
i akty ogłoszone (limit 200) urywały się tak samo przy dłuższym oknie (miesiąc od 15 XI: 383 etapy, 315 aktów).

Poprawka: liczba głosowań to COUNT, głosowania nad całością pochodzą z całego okna; listy z limitem (etapy, akty) zostają
przy limicie, ale pakiet mówi wprost, że są skrócone (lists_cut, „Do dalszej weryfikacji”, nagłówek Markdown).
Domyślne okna wydań z kopii bazy dają ten sam pakiet co przed poprawką (poza pustym lists_cut).

Każdy test pada na cdf820b i przechodzi z poprawką. Bez sieci, kontrolowany zegar.
"""
from __future__ import annotations

import shutil
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from gi_sources.briefing import build_brief, render_markdown
from gi_sources.store import Record, SourceStore

NOW = datetime(2026, 12, 4, 19, 45, tzinfo=timezone.utc)       # zamknięcie wydania 4 XII (20:45 w Warszawie)
SINCE = "2026-12-03T19:45:00Z"
FIXTURE_TIME = "2026-12-04T19:40:00Z"


class BriefListsAreWholeOrSaySo(unittest.TestCase):
    def setUp(self) -> None:
        directory = Path(tempfile.mkdtemp(prefix="gi-runner-brief-lists-"))
        self.addCleanup(shutil.rmtree, directory, True)
        self.path = directory / "store.sqlite3"

    def put(self, store: SourceStore, record: Record) -> None:
        store.put_record(record, run_id="fixture", now=FIXTURE_TIME, parser_version="1", rights_ref="fixture")

    def votings(self, store: SourceStore, count: int, whole_at_end: int) -> None:
        for number in range(1, count + 1):
            topic = ("głosowanie nad całością projektu" if number > count - whole_at_end else "poprawka %d" % number)
            self.put(store, Record("sejm:10:voting:70:%d" % number, "sejm_voting", "sejm-votings", "70/%d" % number,
                                   {"topic": topic, "yes": 230, "no": 200, "abstain": 5}, "a" * 64,
                                   title="Głosowanie nr %d" % number,
                                   occurred_at="2026-12-04T%02d:%02d:00Z" % (8 + number // 60, number % 60)))

    def brief(self) -> dict:
        with closing(SourceStore(self.path, readonly=True)) as store:
            return build_brief(store, {}, since=SINCE, now=NOW)

    def test_votings_total_and_whole_bill_votings_cover_the_whole_window(self) -> None:
        with closing(SourceStore(self.path, data_nature="TEST_FIXTURE")) as store:
            self.votings(store, 205, whole_at_end=3)      # ostatnie trzy, nad całością, były poza limitem 200
        brief = self.brief()
        self.assertEqual(brief["sejm"]["votings_total"], 205)
        self.assertEqual([item["canonical_id"] for item in brief["sejm"]["votings_on_whole_bills"]],
                         ["sejm:10:voting:70:203", "sejm:10:voting:70:204", "sejm:10:voting:70:205"])
        self.assertEqual(brief.get("lists_cut"), [])
        markdown = render_markdown(brief)
        self.assertIn("Głosowań w oknie: **205**, w tym nad całością projektów: **3**", markdown)
        self.assertNotIn("Listy skrócone", markdown)

    def test_capped_lists_are_stated_with_true_totals(self) -> None:
        with closing(SourceStore(self.path, data_nature="TEST_FIXTURE")) as store:
            for number in range(201):
                self.put(store, Record("eli:DU/2026/%d" % (3000 + number), "legal_act", "sejm-eli-legal-acts",
                                       "DU/2026/%d" % (3000 + number),
                                       {"display_address": "Dz.U. 2026 poz. %d" % (3000 + number), "position": 3000 + number},
                                       "b" * 64, title="Rozporządzenie %d" % number, published_at="2026-12-04"))
            stages = [{"name": "Etap %d" % number, "date": "2026-12-04", "depth": 0} for number in range(301)]
            self.put(store, Record("sejm:10:process:999", "sejm_process", "sejm-legislative-processes", "10/999",
                                   {"stages": stages, "eli": None}, "c" * 64, title="Projekt ustawy 999"))
        brief = self.brief()
        # GI-050: każdy wpis ma też nazwę listy, pod którą brief_list / /editorial/brief/list zwraca całość
        self.assertEqual(brief.get("lists_cut"), [{"list": "etapy procesów legislacyjnych", "shown": 300, "total": 301,
                                                   "name": "process_steps"},
                                                  {"list": "akty ogłoszone", "shown": 200, "total": 201, "name": "acts_published"}])
        self.assertEqual(len(brief["legislation"]["process_steps"]), 300)
        self.assertEqual(len(brief["legislation"]["acts_published"]), 200)
        what = [entry["what"] for entry in brief["needs_verification"]]
        self.assertIn("Lista skrócona: etapy procesów legislacyjnych — pokazano 300 z 301", what)
        self.assertIn("Lista skrócona: akty ogłoszone — pokazano 200 z 201", what)
        self.assertIn("**Listy skrócone:** etapy procesów legislacyjnych (300 z 301); akty ogłoszone (200 z 201)",
                      render_markdown(brief))


if __name__ == "__main__":
    unittest.main()
