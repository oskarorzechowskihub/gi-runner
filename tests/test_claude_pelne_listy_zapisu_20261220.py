"""Listy ucinane przy zapisie bez śladu — regresja 20 XII 2026.

Kopia magazynu produkcyjnego (stan 17 XII) i pomiar publicznego API Sejmu (gałąź diagnostyczna, 20 XII):
- porządek obrad komisji był zapisywany najwyżej w 30 liniach: w całej 10. kadencji 135 z 4891 posiedzeń ma ich więcej
  (najdłuższe 82); PET 159 i PET 164 (1 i 18 XII) mają 34 i 35 linii, w magazynie po 30, ostatnia urwana w środku listy;
- interpelacja 18055 ma 18 adresatów i 25 odpowiedzi — zapisano 12 i 20; nowa odpowiedź na dalszej pozycji nie zmieniała
  rekordu (brak rewizji, brak zdarzenia); pięć interpelacji podpisało 42–49 posłów — zapisano 40;
- akty DU/2026/1324 i DU/2026/1421 (teksty jednolite) wdrażają 25 i 38 dyrektyw — zapisano 20.

Poprawka: limity zgodne z danymi (porządek komisji 140 linii jak porządek posiedzenia Sejmu, autorzy 460, adresaci 60,
odpowiedzi 200, dyrektywy 200); lista dłuższa od limitu zostawia ślad `lists_cut` (pełna długość), dodawany tylko wtedy,
gdy coś ucięto — pozostałe rekordy i ich skróty treści są bez zmian. Nowe wersje parserów: uzupełnienie dawniej uciętego
rekordu jest zmianą sposobu odczytu w GI (BACKFILL), a nie zdarzeniem dnia.

Każdy test pada na 15b5525 i przechodzi z poprawką. Bez sieci.
"""
from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gi_sources.adapters.eli import EliLegalActs, act_record  # noqa: E402
from gi_sources.adapters.sejm import SejmInterpellations, SejmProceedings  # noqa: E402
from gi_sources.store import REREAD_SQL, SourceStore  # noqa: E402

SHA = "0" * 64


def committee_sitting(lines: int) -> dict:
    return {"code": "PET", "num": 164, "date": "2026-12-18", "startDateTime": "2026-12-18T10:00:00", "status": "FINISHED",
            "agenda": "".join("<p>Rozpatrzenie petycji nr %d</p>" % index for index in range(1, lines + 1))}


def interpellation(replies: int, addressees: int = 18, authors: int = 1) -> dict:
    return {"num": 18055, "title": "Interpelacja w sprawie testowej", "lastModified": "2026-11-25T22:00:16",
            "receiptDate": "2026-07-10", "sentDate": "2026-07-11",
            "from": [str(index) for index in range(1, authors + 1)], "to": ["Minister %d" % index for index in range(addressees)],
            "replies": [{"key": "R%d" % index, "receiptDate": "2026-%02d-%02d" % (1 + index % 12, 1 + index % 28),
                         "from": "Minister %d" % index, "prolongation": index < 7, "onlyAttachment": False}
                        for index in range(replies)]}


def act(directives: int) -> dict:
    return {"ELI": "DU/2026/1421", "address": "WDU20260001421", "title": "Obwieszczenie w sprawie tekstu jednolitego",
            "promulgation": "2026-10-10", "directives": [{"address": "3%04dL%04d" % (2000 + index, index),
                                                         "title": "Dyrektywa %d" % index, "date": "2001-01-01"}
                                                        for index in range(directives)]}


class CommitteeAgenda(unittest.TestCase):
    def test_agenda_longer_than_30_lines_is_stored_whole(self) -> None:
        for lines in (35, 82):                     # PET 164; najdłuższy porządek kadencji
            record = SejmProceedings._committee_sitting(10, committee_sitting(lines), SHA, "t")
            self.assertEqual(len(record.payload["agenda"]), lines)
            self.assertEqual(record.payload["agenda"][-1], "Rozpatrzenie petycji nr %d" % lines)
            self.assertNotIn("lists_cut", record.payload)

    def test_agenda_over_the_limit_leaves_a_trace(self) -> None:
        record = SejmProceedings._committee_sitting(10, committee_sitting(150), SHA, "t")
        self.assertEqual(len(record.payload["agenda"]), 140)
        self.assertEqual(record.payload["lists_cut"], {"agenda": 150})


class InterpellationLists(unittest.TestCase):
    def test_all_replies_addressees_and_authors_are_stored(self) -> None:
        record = SejmInterpellations._record(10, interpellation(25, addressees=18, authors=49), SHA, "t")
        self.assertEqual((len(record.payload["replies"]), len(record.payload["to"]), len(record.payload["from_mp_ids"])),
                         (25, 18, 49))
        self.assertNotIn("lists_cut", record.payload)

    def test_a_new_reply_past_the_old_limit_changes_the_record(self) -> None:
        before = SejmInterpellations._record(10, interpellation(25), SHA, "t")
        after = SejmInterpellations._record(10, interpellation(26), SHA, "t")
        self.assertNotEqual(before.payload, after.payload)

    def test_lists_over_the_limit_leave_a_trace(self) -> None:
        record = SejmInterpellations._record(10, interpellation(250, addressees=70, authors=500), SHA, "t")
        self.assertEqual(record.payload["lists_cut"], {"from_mp_ids": 500, "to": 70, "replies": 250})
        self.assertEqual(len(record.payload["replies"]), 200)


class ActDirectives(unittest.TestCase):
    def test_all_directives_are_stored(self) -> None:
        record, _links = act_record(act(38), SHA, "t")
        self.assertEqual(len(record.payload["directives"]), 38)
        self.assertNotIn("lists_cut", record.payload)


class FillingACutRecordIsNotNews(unittest.TestCase):
    """Uzupełnienie rekordu uciętego przez starszy parser: zmiana sposobu odczytu (BACKFILL), nie zdarzenie dnia."""

    def setUp(self) -> None:
        directory = Path(tempfile.mkdtemp(prefix="gi-runner-lists-"))
        self.addCleanup(shutil.rmtree, directory, True)
        self.store = SourceStore(directory / "store.sqlite3", data_nature="TEST_FIXTURE")
        self.addCleanup(self.store.close)

    def put(self, record, parser_version: str, now: str) -> str:
        return self.store.put_record(record, run_id="t", now=now, parser_version=parser_version, rights_ref="t")

    def test_parsers_have_new_versions(self) -> None:
        self.assertEqual((SejmProceedings.parser_version, SejmInterpellations.parser_version, EliLegalActs.parser_version),
                         ("sejm-proceedings/2", "sejm-interpellations/2", "eli-acts/2"))

    def test_completed_record_is_a_reread_and_a_whole_record_is_unchanged(self) -> None:
        full = SejmInterpellations._record(10, interpellation(25), SHA, "t")
        cut = SejmInterpellations._record(10, interpellation(25), SHA, "t")
        cut.payload["replies"], cut.payload["to"] = cut.payload["replies"][:20], cut.payload["to"][:12]   # zapis starszego parsera
        self.assertEqual(self.put(cut, "sejm-interpellations/1", "2026-12-17T10:00:00Z"), "NEW")
        self.assertEqual(self.put(full, SejmInterpellations.parser_version, "2026-12-20T10:00:00Z"), "REVISED")
        reread = self.store.db.execute("SELECT " + REREAD_SQL + " FROM changes c WHERE c.kind='REVISED'").fetchall()
        self.assertEqual([row[0] for row in reread], [1])

        short = SejmInterpellations._record(10, dict(interpellation(3, addressees=2), num=18056), SHA, "t")
        self.assertEqual(self.put(short, "sejm-interpellations/1", "2026-12-17T10:00:00Z"), "NEW")
        self.assertEqual(self.put(short, SejmInterpellations.parser_version, "2026-12-20T10:00:00Z"), "UNCHANGED")


if __name__ == "__main__":
    unittest.main()
