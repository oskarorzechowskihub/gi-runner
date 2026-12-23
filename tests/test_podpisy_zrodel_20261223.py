"""Podpis źródła zawiera to, czego wymaga jego licencja (warunki przeczytane 23 XII 2026). Podpis trafia do pakietu i do portalu,
więc zgubione zdanie łamałoby warunki każdej publikacji. Bez sieci: python -m unittest tests.test_podpisy_zrodel_20261223"""
from __future__ import annotations

import json
import unittest
from pathlib import Path

from gi_sources.registry import build_adapters

ROOT = Path(__file__).resolve().parents[1]
OGL = "Contains public sector information licensed under the Open Government Licence v3.0."
OPEN_DATA = "Informacja sektora publicznego (ustawa o otwartych danych, Dz.U. 2023 poz. 1524)."
REQUIRED = {
    "govuk-press-releases": OGL,
    "fcdo-advice-updates": OGL,
    "ecb-key-interest-rates": "Te dane są dostępne bezpłatnie na stronie EBC.",      # warunek EBC przy płatnym produkcie
    "worldbank-wdi-core": "Bank Światowy nie popiera tego zastosowania.",
    "gleif-issued-lei-counts": "Źródło: GLEIF, Global LEI Index (CC0 1.0). Agregacja GI.",   # liczby krajów to nie publikacja GLEIF
    "sejm-eli-legal-acts": OPEN_DATA,                                                # strona Sejmu nie podaje licencji, więc podstawą jest ustawa
    "sejm-legislative-processes": OPEN_DATA,
    "sejm-votings": OPEN_DATA,
    "eurostat-hicp-euro-area": "Przy liczbie podany jest dzień, od którego GI ją ma.",
    "eurostat-eu-core": "Przy liczbie podany jest dzień, od którego GI ją ma.",
}


class RequiredWording(unittest.TestCase):
    def test_attribution_carries_the_wording_its_licence_requires(self) -> None:
        adapters = build_adapters()
        for source, text in REQUIRED.items():
            with self.subTest(source):
                self.assertIn(text, adapters[source].rights.attribution)

    def test_the_rights_supplement_says_the_same(self) -> None:
        entries = json.loads((ROOT / "gi_sources/rights/SOURCE_RIGHTS_SUPPLEMENT_V1.json").read_text(encoding="utf-8"))["entries"]
        adapters, compared = build_adapters(), 0
        for entry in entries:
            text = (entry.get("attribution") or {}).get("text") if isinstance(entry.get("attribution"), dict) else None
            if text and entry.get("sourceId") in REQUIRED:
                compared += 1
                with self.subTest(entry["sourceId"]):
                    self.assertEqual(text, adapters[entry["sourceId"]].rights.attribution)
        self.assertGreaterEqual(compared, 4)


if __name__ == "__main__":
    unittest.main()
