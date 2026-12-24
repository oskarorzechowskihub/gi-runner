"""V51 R18 (C): alarm magazynu nie zamyka zgłoszenia, gdy stan magazynu nie został odczytany.

Przyczyna (POTWIERDZONE testem na kodzie przed poprawką): wiersz podsumowania cyklu z polem size_state o wartości spoza
ok/warn/alarm/refused (null, pusty, literówka, inna wielkość liter) był traktowany jak pomiar bez alarmu: otwarte zgłoszenie
magazynu zamykało się jako „Magazyn w normie”, a nowe nie powstawało — zielony status bez odczytu metryki.

Oczekiwanie (zapisane przed poprawką; bez sieci, atrapa GitHuba z test_claude_storage_watch_20261219):
- taki wiersz jest pomijany jak cykl bez podsumowania: decyzję daje poprzedni cykl z poprawnym odczytem, a bez niego
  nie ma decyzji (zgłoszenie zostaje otwarte, w logu ostrzeżenie);
- poprawne stany działają jak dotąd (ok zamyka, warn/alarm otwierają).
"""
import io, os, sys, unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_claude_storage_watch_20261219 import FakeGitHub, NOW, cycle_run, log, watch  # noqa: E402

UNREAD = (None, "", "OK", "nieznany", 0)


class UnreadStorageState(unittest.TestCase):
    def run_main(self, gh):
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"GI_DRIVE_FIRST_CLOUD_EDITION": ""}):
            self.assertEqual(watch.main([], now=NOW, github=gh, out=out), 0)
        return out.getvalue()

    def test_an_unread_state_never_closes_an_open_issue(self):
        for value in UNREAD:
            with self.subTest(size_state=value):
                gh = FakeGitHub([cycle_run(1, 5)], {1: log(value)}, {watch.STORAGE_TITLE: {"number": 21}})
                out = self.run_main(gh)
                self.assertFalse([c for c in gh.calls if c[0] == "resolve"], out)
                self.assertIn("brak wiersza podsumowania", out)

    def test_an_unread_state_falls_back_to_the_previous_reading(self):
        runs = [cycle_run(1, 5), cycle_run(2, 20)]
        gh = FakeGitHub(runs, {1: log(None), 2: log("warn")})
        st = watch.evaluate_storage(gh, runs, NOW)
        self.assertEqual((st["checked"], st["run"], st["size_state"]), (True, 2, "warn"))
        self.assertEqual([a["code"] for a in st["alarms"]], ["STORAGE_SIZE"])

    def test_known_states_unchanged(self):
        for value, alarms in (("ok", []), ("warn", ["STORAGE_SIZE"]), ("alarm", ["STORAGE_SIZE"]), ("refused", ["STORAGE_SIZE"])):
            with self.subTest(size_state=value):
                gh = FakeGitHub([cycle_run(1, 5)], {1: log(value)})
                st = watch.evaluate_storage(gh, gh._runs, NOW)
                self.assertEqual((st["checked"], [a["code"] for a in st["alarms"]]), (True, alarms))


if __name__ == "__main__":
    unittest.main()
