"""V51-RUN-01 (GIA-01): GUS DBW — korekta okresu starszego niż trzy najnowsze trafia do magazynu.

GUS koryguje szereg wstecz (np. stopę bezrobocia po spisie), a adapter czytał ponownie tylko 3 najnowsze opublikowane okresy.
Starsze zostawały sprzed korekty jako wartości bieżące, źródło było świeże, a wykres mieszał obie wersje. Oczekiwanie:
- zmiana „aktualizacja-ostatnia” w metadanych zmiennej = ponowny odczyt całego okna history_periods, raz na zmianę;
- bez zmiany tej daty (albo bez daty) ponowny odczyt okna najwyżej raz na 30 dni;
- najnowsze okresy WSZYSTKICH wskaźników są czytane przed ponownym odczytem starszych; limit zapytań przebiegu (34) dzieli pracę
  na przebiegi PARTIAL, a następny przebieg kończy ją bez pytania drugi raz o to samo;
- okres, na którym źródło zawodzi, nie zatrzymuje pozostałych;
- stan zapisany przez poprzednią wersję (bez pola „revisions”) otwiera się i dostaje jeden pełny odczyt: korekty sprzed
  poprawki też wracają; rekordy, których źródło nie zmieniło, zostają bez rewizji.
Dane TEST_FIXTURE, bez sieci.
"""
from __future__ import annotations

from datetime import timedelta

from tests import test_claude_review_sources_20261218 as review
from gi_sources.adapters.gus_dbw import INDICATORS, GusDbwIndicators

reply, dbw_row = review.reply, review.dbw_row
SOURCE = "gus-dbw-indicators"
UNEMPLOYMENT = "gus:dbw:875:143:95"
WAGES = "gus:dbw:376:16:243"
HALF_DAY = 12 * 3600
OLD = ["2025-%02d" % month for month in range(1, 13)] + ["2026-%02d" % month for month in range(1, 7)]
NEWEST = ["2026-07", "2026-08", "2026-09"]


class Unemployment(GusDbwIndicators):
    indicators = (INDICATORS[0],)


class Revisions(review.DbwCase):
    """Okresy 2025-01 … 2026-09; zegar 25 XI 2026."""

    def setUp(self) -> None:
        super().setUp()
        self.values: dict[tuple[int, str], float] = {}
        self.last_update: dict[int, str | None] = {875: "2026-10-23", 376: "2026-10-23"}
        self.source.on(r"/variable/variable-meta\?id-zmiennej=(\d+)", self.meta)
        self.source.on(review.DATA_SECTION, self.data)

    def meta(self, _url, match):
        variable = int(match.group(1))
        name, section, section_name = review.VARIABLES[variable]
        return reply({"id-zmienna": variable, "nazwa": name, "pojecia": [{"definicja": "<p>Definicja.</p>"}],
                      "przekroje": [{"id-przekroj": section, "nazwa-przekroj": section_name, "nazwa-czestotliwosc": "Miesiąc",
                                     "aktualizacja-ostatnia": self.last_update[variable], "aktualizacja-kolejna": None}]})

    def data(self, url, match):
        variable, _section, year, period = (int(group) for group in match.groups())
        corrected = self.values.get((variable, "%d-%02d" % (year, period - 246)))
        if corrected is None:
            return super().data(url, match)
        presentation, section = (95, 143) if variable == 875 else (243, 16)
        rows = [dbw_row(variable, section, presentation, corrected, period, year)]
        if variable == 376:
            rows.append(dbw_row(376, 16, 184, 106.1, period, year))
        return reply({"page-number": 0, "page-size": 5000, "page-count": 0, "data": rows})

    def correct(self, variable: int, value: float, periods=tuple(OLD + NEWEST)) -> None:
        self.values.update({(variable, period): value for period in periods})

    def current(self, series: str = UNEMPLOYMENT) -> dict[str, str]:
        return {row["period"]: row["value_text"] for row in self.store.observations(series)}

    def asked(self, since: int, variable: int = 875) -> list[str]:
        """Okresy danych, o które pytano od podanego wywołania, w kolejności pytań."""
        found = []
        for url in self.source.calls[since:]:
            if "variable-data-section?id-zmienna=%d&" % variable in url:
                parts = dict(part.split("=") for part in url.split("?")[1].split("&"))
                found.append("%s-%02d" % (parts["id-rok"], int(parts["id-okres"]) - 246))
        return found

    def runs(self, adapter, count: int = 1, step: float = HALF_DAY) -> list[str]:
        statuses = []
        for _ in range(count):
            self.clock.advance(step)
            statuses.append(self.run_adapter(adapter).status)
        return statuses


class CorrectionOfAnOldPeriod(Revisions):
    def test_a_changed_update_date_reads_the_whole_window_again(self) -> None:
        adapter = Unemployment()
        self.assertEqual(self.complete(adapter).status, "OK")
        self.correct(875, 5.6)
        self.last_update[875] = "2026-11-24"
        self.runs(adapter, 2)
        self.assertEqual(self.current(), {period: "5.6" for period in OLD + NEWEST})
        revisions = self.count("SELECT COUNT(*) FROM observations WHERE series_id=? AND is_current=0", UNEMPLOYMENT)
        self.assertEqual(revisions, 21)                                 # historia: 5,8 zostaje jako wersja sprzed korekty

    def test_the_window_is_read_once_for_one_update(self) -> None:
        adapter = Unemployment()
        self.complete(adapter)
        self.last_update[875] = "2026-11-24"
        self.runs(adapter, 2)
        before = len(self.source.calls)
        self.runs(adapter, 10)                                          # pięć dni bez nowej daty: tylko 3 najnowsze
        self.assertEqual(set(self.asked(before)) & set(OLD), set())
        self.assertEqual(self.store.source_state(SOURCE)["last_status"], "OK_NO_CHANGE")

    def test_a_correction_without_a_new_date_comes_with_the_periodic_read(self) -> None:
        adapter = Unemployment()
        self.complete(adapter)
        self.correct(875, 5.6)                                          # data w metadanych bez zmian
        self.runs(adapter, 56)                                          # 28 dni
        self.assertEqual(self.current()["2025-06"], "5.8")
        self.runs(adapter, 8)
        self.assertEqual(self.current(), {period: "5.6" for period in OLD + NEWEST})

    def test_a_missing_update_date_still_gives_the_periodic_read(self) -> None:
        self.last_update[875] = None
        adapter = Unemployment()
        self.complete(adapter)
        before = len(self.source.calls)
        self.runs(adapter, 10)
        self.assertEqual(set(self.asked(before)) & set(OLD[2:]), set())
        self.correct(875, 5.6)
        self.runs(adapter, 54)
        self.assertEqual(self.current()["2025-06"], "5.6")


class WithinTheRequestLimits(Revisions):
    def setUp(self) -> None:
        super().setUp()
        self.complete(GusDbwIndicators())
        self.correct(875, 5.6)
        self.correct(376, 9500.5)
        self.last_update = {875: "2026-11-24", 376: "2026-11-24"}
        self.clock.advance(HALF_DAY)                                    # metadane zmiennej są czytane raz na dobę

    def test_the_newest_periods_of_every_indicator_come_first(self) -> None:
        before = len(self.source.calls)
        self.assertEqual(self.runs(GusDbwIndicators()), ["PARTIAL"])    # 34 zapytania: nie mieści się całe okno obu
        self.assertLessEqual(len(self.source.calls) - before, 34)
        self.assertEqual({self.current(WAGES)[period] for period in NEWEST}, {"9500.5"})
        first_old = min(index for index, url in enumerate(self.source.calls[before:]) if "id-rok=2025" in url)
        last_new = max(index for index, url in enumerate(self.source.calls[before:])
                       if "id-zmienna=376" in url and "id-rok=2026&id-okres=255&" in url)
        self.assertLess(last_new, first_old)

    def test_the_next_run_goes_on_where_the_limit_cut_the_first(self) -> None:
        adapter = GusDbwIndicators()
        before = len(self.source.calls)
        self.runs(adapter)
        self.assertEqual(self.runs(adapter, step=1200), ["OK"])
        for variable, series, value in ((875, UNEMPLOYMENT, "5.6"), (376, WAGES, "9500.5")):
            asked = [period for period in self.asked(before, variable) if period in OLD]
            self.assertEqual(sorted(asked), OLD)                        # każdy starszy okres raz
            self.assertEqual(set(self.current(series).values()), {value})

    def test_a_period_that_fails_does_not_stop_the_others(self) -> None:
        adapter = GusDbwIndicators()
        corrected = self.data

        def failing(url, match):
            if "id-zmienna=875" in url and "id-rok=2025&id-okres=252&" in url:     # czerwiec 2025
                raise TimeoutError("fixture")
            return corrected(url, match)

        self.source.on(review.DATA_SECTION, failing)
        statuses = self.runs(adapter, 4)
        self.assertEqual(statuses.count("FAILED_SOURCE_UNAVAILABLE"), 1)
        self.assertEqual({period for period, value in self.current().items() if value == "5.8"}, {"2025-06"})
        self.source.on(review.DATA_SECTION, corrected)
        self.runs(adapter, 14)                                          # po tygodniu pytany jeszcze raz
        self.assertEqual(self.current()["2025-06"], "5.6")


class StateOfThePreviousVersion(Revisions):
    """Punkt kontrolny w postaci z 42162e4: published, missing, gaps_checked, bez „revisions”."""

    def setUp(self) -> None:
        super().setUp()
        self.complete(Unemployment())
        state = self.store.checkpoint(SOURCE, "periods.unemployment-rate")
        state.pop("revisions", None)
        self.assertEqual(sorted(set(state) - {"incomplete"}), ["gaps_checked", "missing", "published"])
        self.store.set_checkpoint(SOURCE, "periods.unemployment-rate", state, self.now_text())

    def test_corrections_made_before_the_fix_are_collected_once(self) -> None:
        self.correct(875, 5.6)                                          # skorygowane dawno: data w metadanych ta sama
        self.runs(Unemployment(), 2)
        self.assertEqual(self.current(), {period: "5.6" for period in OLD + NEWEST})
        before = len(self.source.calls)
        self.runs(Unemployment(), 4)
        self.assertEqual(set(self.asked(before)) & set(OLD), set())

    def test_values_the_source_did_not_change_stay_as_they_are(self) -> None:
        rows = [tuple(row) for row in self.store.db.execute("SELECT series_id, period, value_text, recorded_at, is_current FROM observations"
                                                            " ORDER BY series_id, period")]
        self.assertEqual(self.runs(Unemployment(), 2), ["OK_NO_CHANGE", "OK_NO_CHANGE"])
        self.assertEqual(rows, [tuple(row) for row in self.store.db.execute(
            "SELECT series_id, period, value_text, recorded_at, is_current FROM observations ORDER BY series_id, period")])


if __name__ == "__main__":
    import unittest
    unittest.main()
