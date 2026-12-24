"""V51 R19: kontrakt lokalnego eksportu v1 dla listy/mapy kraju i szczegółów zdarzenia — scenariusz na istniejącym eksporterze.

Cel: S1 (aplikacja, widok mapy/listy, Sergio) dostaje sprawdzone wejście bez nowego formatu. Test opisuje to, co eksport
gi-portal-current/1 (+ snapshot R12) dziś gwarantuje; nic nie dopisuje do formatu. Dane fikcyjne (źródła src-a/src-b z testów
newsroom), bez sieci, zegar stały.

Ustalenia zapisane jako oczekiwania:
- zdarzenie ma stabilny id (canonical_id), tytuł, kind/topic, when (sam dzień albo chwila UTC — godzina nie jest dopisywana),
  url na hoście źródła, source_id, attribution, terms_url; kraj = nazwa pliku countries/<KOD>.json; brak współrzędnych
  (żadnej geometrii — punkty na mapie = HOLD MAP-K);
- ten sam rekord zapisany ponownie = jedno zdarzenie; aktualizacja = ten sam id z nowym tytułem w następnej generacji;
- link spoza hostów źródła nie trafia do eksportu;
- wartość z oznaczeniem nieodczytanym innym niż poprzednie: liczba i flaga zostają, zmiana null z powodem (R15);
- awaria źródła: sources[id].freshness UNAVAILABLE, last_status FAILED, a jego zdarzenia znikają z bieżącej generacji;
  po powrocie wracają z tymi samymi id;
- generacja i generated_at nie udają świeżości: ten sam zestaw czytany po 2 h = STALE; nieudany eksport = poprzedni zestaw;
- stary czytelnik (katalog główny index.json + countries/) widzi ten sam zestaw co read_export.
"""
from __future__ import annotations

import errno
import json
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
from gi_sources import portal_export as pe  # noqa: E402
from gi_sources.store import Observation, Record, Series  # noqa: E402
from test_claude_v51_newsroom_20261220 import Base, EDITION, GOOD, NOW  # noqa: E402

EVENT_KEYS = {"id", "title", "kind", "topic", "when", "fact", "url", "source_id", "attribution", "terms_url"}
GEOMETRY = {"lat", "lon", "lng", "latitude", "longitude", "geometry", "coordinates", "point"}


class MapListScenario(Base):
    SOURCES = ("src-a", "src-b")

    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.out = Path(self.tmp.name)

    def rec(self, cid, geo, occurred, url=None, title=None):
        sid, number = cid.split(":")
        return Record(cid, "press_release", sid, number, {"institution": sid, "geo": geo}, GOOD,
                      title=title or "[TEST/SYNTHETIC] " + cid, occurred_at=occurred,
                      document_url=url or "https://%s.gov.pl/%s" % (sid, number), status="komunikat")

    def export(self):
        result = pe.build_export(self.store, self.adapters, now=NOW, edition=EDITION, permitted=set(self.SOURCES))
        pe.write_export(result, self.out, snapshot=True)
        return pe.read_export(self.out, now=NOW, attempts=1, wait=0)

    def events(self, r):
        return {e["id"]: dict(e, country=code) for code, page in r["countries"].items() for e in page["events"]}

    def failed(self, sid):
        self.store.update_state_after_run(sid, status="FAILED", now="2026-12-17T19:40:00Z", success=False, changed=False,
                                          next_due_at="2026-12-17T20:00:00Z", backoff_until="2026-12-17T21:00:00Z")

    def test_scenario(self):
        self.put(self.rec("src-a:1", "PL", "2026-12-17T09:00:00Z"))
        self.put(self.rec("src-a:2", "DE", "2026-12-17"))
        self.put(self.rec("src-b:3", "PL", "2026-12-17T11:00:00Z", url="https://obcy.example/3"))   # link spoza hostów źródła
        self.put(self.rec("src-a:1", "PL", "2026-12-17T09:00:00Z"), at="2026-12-17T11:00:00Z")    # ten sam rekord ponownie
        self.store.put_series(Series("test:r19:poziom", "src-a", "r19", "[TEST/SYNTHETIC] poziom", "szt.", "M", "PL", "LEVEL",
                                     "https://src-a.gov.pl/seria"), now="2026-12-17T10:00:00Z", parser_version="1", rights_ref="fixture")
        for period, value, flag in (("2026-10", "5", None), ("2026-11", "0", "no_value=1")):
            self.store.put_observation(Observation("test:r19:poziom", period, period + "-01", period + "-28", value, GOOD,
                                                   status_flag=flag), run_id="fixture", now="2026-12-17T10:00:00Z")

        # 1. świeża generacja: dwa zdarzenia, pola szczegółu, brak geometrii
        r1 = self.export()
        self.assertEqual((r1["state"], r1["mode"], r1["generation"]), ("OK", "snapshot", 1))
        ev = self.events(r1)
        self.assertEqual(set(ev), {"src-a:1", "src-a:2"})
        self.assertEqual({i: e["country"] for i, e in ev.items()}, {"src-a:1": "PL", "src-a:2": "DE"})
        self.assertEqual((ev["src-a:1"]["when"], ev["src-a:2"]["when"]), ("2026-12-17T09:00:00Z", "2026-12-17"))
        for e in ev.values():
            self.assertTrue(EVENT_KEYS <= set(e), e)
            self.assertFalse(GEOMETRY & set(e))
            self.assertIn(urlsplit(e["url"]).hostname, self.adapters[e["source_id"]].allowed_hosts)
        self.assertFalse(any(GEOMETRY & set(page) for page in r1["countries"].values()))
        src = r1["index"]["sources"]["src-a"]
        self.assertEqual((src["freshness"], src["last_status"]), ("FRESH", "OK"))
        ind = {i["series_id"]: i for i in r1["countries"]["PL"]["indicators"]}["test:r19:poziom"]
        self.assertEqual((ind["value"], ind["flag"], ind["change"], ind["change_unavailable_reason"]),
                         ("0", "no_value=1", None, "SOURCE_STATUS_DIFFERS"))

        # 2. stary czytelnik (katalog główny) widzi ten sam zestaw
        index = json.loads((self.out / "index.json").read_bytes())
        legacy = {code: json.loads((self.out / "countries" / (code + ".json")).read_bytes()) for code in index["countries_available"]}
        self.assertEqual({c: p["events"] for c, p in legacy.items()}, {c: p["events"] for c, p in r1["countries"].items()})
        self.assertEqual({p["generation"] for p in legacy.values()} | {index["generation"]}, {1})

        # 3. aktualizacja: ten sam id, nowy tytuł, następna generacja
        self.put(self.rec("src-a:1", "PL", "2026-12-17T09:00:00Z", title="[TEST/SYNTHETIC] src-a:1 poprawiony"), at="2026-12-17T12:00:00Z")
        r2 = self.export()
        self.assertEqual(r2["generation"], 2)
        self.assertEqual(self.events(r2)["src-a:1"]["title"], "[TEST/SYNTHETIC] src-a:1 poprawiony")
        self.assertEqual(set(self.events(r2)), {"src-a:1", "src-a:2"})

        # 4. nieudany eksport: czytelnik ma poprzedni pełny zestaw, bez udawania świeżości po 2 h
        with mock.patch.object(pe, "_commit_generation", side_effect=OSError(errno.ENOSPC, "symulacja")), self.assertRaises(OSError):
            self.export()
        r = pe.read_export(self.out, now=NOW, attempts=1, wait=0)
        self.assertEqual((r["state"], r["generation"]), ("OK", 2))
        late = pe.read_export(self.out, now=NOW + timedelta(hours=2, seconds=1), attempts=1, wait=0)
        self.assertEqual((late["state"], late["generation"], late["generated_at"]), ("STALE", 2, r["generated_at"]))

        # 5. awaria źródła: stan jawny, zdarzenia źródła poza bieżącą generacją
        self.failed("src-a")
        r3 = self.export()
        self.assertEqual({k: r3["index"]["sources"]["src-a"][k] for k in ("freshness", "last_status")},
                         {"freshness": "UNAVAILABLE", "last_status": "FAILED"})
        self.assertEqual(set(self.events(r3)), set())

        # 6. powrót źródła: te same id
        self.ready("src-a")
        r4 = self.export()
        self.assertEqual(set(self.events(r4)), {"src-a:1", "src-a:2"})
        self.assertEqual(r4["index"]["sources"]["src-a"]["freshness"], "FRESH")
        self.assertGreater(r4["generation"], r3["generation"])


if __name__ == "__main__":
    unittest.main()
