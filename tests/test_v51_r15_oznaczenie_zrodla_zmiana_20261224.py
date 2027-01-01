"""V51 R15 (H-1, część techniczna): zmiana między dwiema wartościami o różnym, nieodczytanym oznaczeniu źródła.

Przyczyna (proba_138 G.H1, R13): GUS DBW podał 0 z id-brak-wartosci=1 po zwykłym 5,8. Eksport portalu (indicators[].change)
i karta API (change_from_previous) liczyły z tej liczby zastępczej zmianę -5,8 (-100 %), czyli spadek, którego źródło nie
podało. Znaczenia kodów GUS nie znamy (słownik: HOLD), więc nie wolno ani zgadywać, ani blokować wszystkich serii GUS:
wiersze w atrapie DBW (test_claude_review_sources_20261218.dbw_row) mają przy każdej wartości te same kody 36/253/43.

Oczekiwanie (zapisane przed poprawką; dane fikcyjne, bez sieci):
- różne oznaczenia przy dwóch wartościach, z których co najmniej jedno jest kodem nieodczytanym → brak zmiany (None)
  i jawny powód SOURCE_STATUS_DIFFERS w eksporcie i w API; liczby i flagi same w sobie bez zmian;
- ten sam kod przy obu wartościach (w tym zwykłe wiersze GUS 36/253/43), brak flagi, flagi znane (wstępna, szacunkowa,
  ostateczna, „A”, dzień notowania NBP) → zmiana liczona jak dotąd; prawdziwe zero bez flagi to zwykła zmiana;
- powód bazy indeksu (BASE_CHANGED) ma pierwszeństwo.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import test_claude_review_sources_20261218 as review  # noqa: E402
from gi_sources import comparison  # noqa: E402
from gi_sources.adapters.gus_dbw import GusDbwIndicators  # noqa: E402
from gi_sources.api import Api  # noqa: E402
from gi_sources.portal_export import build_export  # noqa: E402
from gi_sources.store import Observation, Series, SourceStore  # noqa: E402

LEVEL = comparison.rule("LEVEL", "szt.")
GUS_NORMAL = "flag=36;no_value=253;confidentiality=43"
GUS_NO_VALUE = "flag=36;no_value=1;confidentiality=43"


class Matrix(unittest.TestCase):
    def change(self, latest_flag, previous_flag, latest="0", previous="5", rule=LEVEL, periods=("2026-10", "2026-09")):
        return (comparison.change(rule, latest, previous, *periods, latest_flag, previous_flag),
                comparison.not_comparable(rule, *periods, latest_flag, previous_flag))

    def test_a_true_zero_is_an_ordinary_change(self):
        self.assertEqual(self.change(None, None), ({"absolute": -5.0, "absolute_unit": "szt.", "percent": -100.0}, None))

    def test_a_different_unread_source_code_is_not_a_change(self):
        for latest_flag, previous_flag in (("no_value=1", None), (GUS_NO_VALUE, GUS_NORMAL), (None, "no_value=1"),
                                           ("b", None), ("no_value=1", "p")):
            with self.subTest(latest=latest_flag, previous=previous_flag):
                self.assertEqual(self.change(latest_flag, previous_flag), (None, "SOURCE_STATUS_DIFFERS"))

    def test_the_same_code_and_known_flags_change_as_before(self):
        for latest_flag, previous_flag in ((GUS_NORMAL, GUS_NORMAL), ("no_value=1", "no_value=1"), ("p", None), ("final", "p"),
                                           ("e", None), ("A", None), ("A", "A"), ("trading_date=2026-12-23", "trading_date=2026-12-22")):
            with self.subTest(latest=latest_flag, previous=previous_flag):
                got, reason = self.change(latest_flag, previous_flag, "7", "5")
                self.assertEqual((got["absolute"], reason), (2.0, None))

    def test_the_base_reason_comes_first(self):
        rule = comparison.rule("INDEX_DECEMBER_PREVIOUS_YEAR_100", "")
        self.assertEqual(self.change("no_value=1", None, "100.5", "104", rule, ("2026-01", "2025-12")), (None, "BASE_CHANGED"))

    def test_callers_without_flags_are_unchanged(self):
        self.assertEqual(comparison.change(LEVEL, "0", "5", "2026-10", "2026-09")["absolute"], -5.0)
        self.assertIsNone(comparison.not_comparable(LEVEL, "2026-10", "2026-09"))


class PortalExport(review.DbwCase):
    def test_gus_value_with_no_value_code_after_a_normal_value(self):
        adapter = GusDbwIndicators()
        self.assertIn(self.complete(adapter).status, ("OK", "OK_NO_CHANGE"))
        self.last_month = 10
        self.clock.advance(12 * 3600)

        def data(url, match):
            variable, _section, year, period = (int(group) for group in match.groups())
            if variable == 875 and year == 2026 and period == 246 + 10:
                return review.reply({"page-number": 0, "page-count": 0, "data": [
                    dict(review.dbw_row(875, 143, 95, 0, period, year), **{"id-brak-wartosci": 1})]})
            return self.data(url, match)
        self.source.on(review.DATA_SECTION, data)
        self.run_adapter(adapter)
        # V51-RUN-05 (GIA-10): odczyt jest wieczorny, po 20:45 w Warszawie, więc należy do wydania następnego dnia.
        self.clock.advance(12 * 3600)
        export = build_export(self.store, {adapter.source_id: adapter}, permitted={adapter.source_id}, now=self.clock.now())
        entries = {e["series_id"]: e for e in export["countries"]["PL"]["indicators"]}
        marked = entries["gus:dbw:875:143:95"]
        self.assertEqual((marked["period"], marked["value"], marked["flag"], marked["previous_value"]),
                         ("2026-10", "0", GUS_NO_VALUE, "5.8"))
        self.assertIsNone(marked["change"])
        self.assertEqual(marked["change_unavailable_reason"], "SOURCE_STATUS_DIFFERS")
        wages = entries["gus:dbw:376:16:243"]                            # zwykłe wiersze GUS: ten sam kod 36/253/43
        self.assertEqual(wages["flag"], GUS_NORMAL)
        self.assertIsNotNone(wages["change"])
        self.assertNotIn("change_unavailable_reason", wages)


class EconomyCard(unittest.TestCase):
    def test_card_reports_the_reason(self):
        with TemporaryDirectory() as temp:
            store = SourceStore(Path(temp) / "gi.sqlite")
            try:
                sid = "gus:dbw:test-no-value"
                store.put_series(Series(sid, "gus-dbw", "t/1", "[TEST/SYNTHETIC] seria", "szt.", "M", "PL", "LEVEL",
                                        "https://example.test/s", metadata={"dashboard": 1}),
                                 now="2026-11-01T10:00:00Z", parser_version="1", rights_ref="fixture")
                for period, start, end, value, flag in (("2026-09", "2026-09-01", "2026-09-30", "5", None),
                                                        ("2026-10", "2026-10-01", "2026-10-31", "0", "no_value=1")):
                    store.put_observation(Observation(sid, period, start, end, value, "c" * 64, status_flag=flag),
                                          run_id="r", now="2026-11-01T10:00:00Z")
                card = Api(Path(temp) / "gi.sqlite", {}).economy_poland(store, {})[0]["cards"][0]
            finally:
                store.close()
        self.assertIsNone(card["change_from_previous"])
        self.assertEqual(card["change_unavailable_reason"], "SOURCE_STATUS_DIFFERS")
        self.assertEqual((card["latest"]["value"], card["latest"]["status_flag"]), (0, "no_value=1"))


if __name__ == "__main__":
    unittest.main()
