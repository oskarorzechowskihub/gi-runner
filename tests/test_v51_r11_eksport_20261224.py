"""V51 R11 (audytor): przerwany zapis lokalnego eksportu v1 nie zostawia indeksu z krajem bez pliku ani uciętego pliku.
Przed poprawką index.json powstawał pierwszy, a pliki krajów zapisywane w miejscu: przerwanie dawało index z krajem, którego
pliku nie ma (FileNotFoundError u odbiorcy), albo kraj z poprzedniej generacji pod nowym indeksem. Generację każdego pliku
odbiorca sprawdza po generated_at (narzędzie audytora sprawdz_eksport_gi.py). Bez sieci.
python -m unittest tests.test_v51_r11_eksport_20261224 -v"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from gi_sources import portal_export as pe


def result(at, codes):
    return {"contract": pe.CONTRACT, "generated_at": at, "sources": [], "overview": [], "areas": {},
            "countries": {c: {"events": [{"id": c + at}]} for c in codes}}


class InterruptedExport(unittest.TestCase):
    def test_an_interrupted_export_never_names_a_country_it_did_not_write(self):
        real = Path.write_text
        for stop in range(0, 8):
            with self.subTest(stop=stop), tempfile.TemporaryDirectory() as tmp:
                out = Path(tmp)
                pe.write_export(result("2026-12-24T10:00:00Z", ["JP", "PL"]), out)
                calls = []

                def write_text(path, *args, **kwargs):
                    calls.append(path.name)
                    if len(calls) > stop:
                        raise KeyboardInterrupt
                    return real(path, *args, **kwargs)
                with mock.patch.object(Path, "write_text", write_text):
                    try:
                        pe.write_export(result("2026-12-24T11:00:00Z", ["DE", "JP", "PL"]), out)
                    except KeyboardInterrupt:
                        pass
                index = json.loads((out / "index.json").read_text(encoding="utf-8"))
                files = {c: json.loads((out / "countries" / (c + ".json")).read_text(encoding="utf-8"))
                         for c in index["countries_available"]}
                self.assertEqual(sorted(files), index["countries_available"])
                if index["generated_at"] == "2026-12-24T11:00:00Z":
                    self.assertEqual({f["generated_at"] for f in files.values()}, {"2026-12-24T11:00:00Z"})
                self.assertEqual([p.name for p in out.rglob("*.tmp")], [])
