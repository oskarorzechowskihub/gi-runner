"""V51 R10 (audytor, R6-I1): dostarczone wydanie, którego folderu nie ma już w całości, jest zgłaszane i nigdy nie udaje odzyskanego.
Dostarczone = ma dokładne pokwitowanie albo późniejszy pakiet porównano z nim (changes_vs_previous.previous_date). Bez sieci.
Próba całego obiegu (8 dni, 37 dni, baza ze starszej kopii, uszkodzenie, przerwany zapis, ponowienie): narzedzia_r10/proba_r10_archiwum.py.
python -m unittest tests.test_v51_r10_archiwum_20261224 -v"""
import base64
import contextlib
import hashlib
import io
import json
import sys
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tools"), str(ROOT / "tests")]
import gi_editorial_handoff as handoff  # noqa: E402
import gi_local_delivery as delivery  # noqa: E402
from test_claude_previous_package_20261219 import delivery as drive, package  # noqa: E402
from CloudGiWindow import WARSAW  # noqa: E402


def wydanie(folder, day, previous=None):
    path = folder / day
    path.mkdir(parents=True)
    edition = date.fromisoformat(day)
    data = dict(package(edition, []), changes_vs_previous={"previous_date": previous})
    parts = drive.recover_package(json.dumps(data).encode(), edition, markdown=b"# GI")
    parts[drive.EDITORIAL_READY] = drive.editorial_ticket(parts, edition)
    for name, raw in parts.items():
        (path / name).write_bytes(raw)
    return path


class ArchiveGaps(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        wydanie(self.folder, "2026-12-01")
        wydanie(self.folder, "2026-12-02", "2026-12-01")
        wydanie(self.folder, "2026-12-04", "2026-12-02")      # 3 XII bez wydania: komputer nie pracował
        wydanie(self.folder, "2026-12-05", "2026-12-04")

    def test_archive_uses_only_the_generation_checked_against_the_ticket(self):
        module = delivery.import_module("Deliver-GiDrive")
        original = module.read_package
        previous = self.folder / "2026-12-02"
        witness = self.folder / "2026-12-04"
        target = witness / "GI_PAKIET.json"
        saved = target.read_bytes()
        replacement = dict(package(date(2026, 12, 4), [], generation=6),
                           changes_vs_previous={"previous_date": "2026-12-03"})

        def read_then_interrupt(path):
            parts = original(path)
            if path == witness:
                if missing:
                    target.rename(self.folder / "interrupted.json")
                else:
                    target.write_bytes(json.dumps(replacement).encode())
            return parts

        for missing in (False, True):
            with self.subTest(missing=missing):
                target.write_bytes(saved)
                expected = {}
                if missing:
                    previous.rename(self.folder / "lost")
                    expected = {"2026-12-02": {"archive": "MISSING", "attested_by": witness.name}}
                with mock.patch.object(module, "read_package", side_effect=read_then_interrupt):
                    gaps = delivery.archive_gaps(self.folder)
                self.assertEqual(delivery.delivered_state(self.folder / "2026-12-01"), "OK")
                self.assertEqual(delivery.delivered_state(previous), "MISSING" if missing else "OK")
                self.assertEqual(delivery.delivered_state(witness), "DAMAGED")
                self.assertEqual(gaps, expected)

        # Ta sama data poprzednika, ale generacja 6 bez własnego pokwitowania nie świadczy o dostawie.
        replacement["changes_vs_previous"]["previous_date"] = previous.name
        target.write_bytes(json.dumps(replacement).encode())
        self.assertEqual(delivery.archive_gaps(self.folder), {witness.name: {"archive": "DAMAGED"}})

    def test_complete_folder_with_a_day_without_an_edition_has_no_gaps(self):
        self.assertEqual(delivery.archive_gaps(self.folder), {})

    def test_an_edition_delivered_under_todays_rules_stays_good_when_the_rules_change(self):
        """R52-GI-91: archiwum ocenia dawne wydania bieżącymi zasadami pakietu, pokwitowania i pliku praw. Wzorce to bajty zapisane
        25 XII 2026, a nie wynik dzisiejszego programu. Gdy ten test padnie, zmiana zasad robi z dobrych dawnych wydań uszkodzone: nowe
        zasady mają obowiązywać od swojej daty albo wersji kontraktu, a wzorce zostają takie, jakie są."""
        saved = json.loads((ROOT / "tests/fixtures/dostawy_wzorcowe_20261225.json").read_text(encoding="utf-8"))["dostawy"]
        raw = {day: {name: base64.b64decode(data) for name, data in sorted(files.items())} for day, files in sorted(saved.items())}
        self.assertEqual(hashlib.sha256(b"".join(data for files in raw.values() for data in files.values())).hexdigest(),
                         "27bb505aeefbb58268eb596054b0383df8e1d16c6d2cc4200793be5342aee86b")
        self.assertEqual([drive.SIDECAR in files for files in raw.values()], [False, True])
        for day, files in raw.items():
            with self.subTest(day=day):
                path = self.folder / day
                path.mkdir(exist_ok=True)
                for old in path.iterdir():
                    old.unlink()
                for name, data in files.items():
                    (path / name).write_bytes(data)
                self.assertEqual(delivery.delivered_state(path), "OK")
        self.assertEqual(delivery.archive_gaps(self.folder), {})

    def test_ready_cannot_hide_missing_markdown(self):
        path = self.folder / "2026-12-05"
        ready = path / drive.EDITORIAL_READY
        ticket = json.loads(ready.read_bytes())
        ticket["files"] = [r for r in ticket["files"] if r["name"] != "GI_PAKIET.md"]
        ready.write_text(json.dumps(ticket))
        (path / "GI_PAKIET.md").rename(path / "partial")
        self.assertEqual(delivery.archive_gaps(self.folder), {path.name: {"archive": "DAMAGED"}})

    def test_manifest_and_ready_cannot_override_content_generation(self):
        path = self.folder / "2026-12-05"
        manifest, ready = path / "MANIFEST.json", path / drive.EDITORIAL_READY
        report, ticket = json.loads(manifest.read_bytes()), json.loads(ready.read_bytes())
        report["gi_generation"] = ticket["generation"] = 6
        manifest.write_bytes(json.dumps(report).encode())
        ticket["manifest_sha256"] = hashlib.sha256(manifest.read_bytes()).hexdigest()
        ready.write_bytes((json.dumps(ticket, sort_keys=True, indent=2) + "\n").encode())
        self.assertEqual(delivery.delivered_state(path), "DAMAGED")

    def test_wrong_generation_in_ready_alone(self):
        path = self.folder / "2026-12-05"
        ready = path / drive.EDITORIAL_READY
        ready.write_bytes(ready.read_bytes().replace(b'"generation": 5', b'"generation": 6'))
        self.assertEqual(delivery.delivered_state(path), "DAMAGED")

    def test_the_same_ticket_written_with_other_bytes_is_not_the_delivered_one(self):
        ready = self.folder / "2026-12-05" / drive.EDITORIAL_READY
        ready.write_text(json.dumps(json.loads(ready.read_bytes())))
        self.assertEqual(delivery.delivered_state(ready.parent), "DAMAGED")

    def test_a_clock_set_back_does_not_turn_a_good_archive_into_a_damaged_one(self):
        behind = mock.Mock(wraps=datetime, now=lambda _zone=None: datetime(2026, 1, 1, 12, 0, tzinfo=WARSAW))
        used = delivery.import_module("Deliver-GiDrive")      # ten egzemplarz modułu czyta delivered_state
        with mock.patch.object(used, "datetime", behind), mock.patch.object(delivery, "datetime", behind):
            self.assertEqual(delivery.archive_gaps(self.folder), {})
            with self.assertRaises(ValueError):      # dostarczenie nadal czeka na zamknięcie wydania
                used.verify_package(self.folder / "2026-12-05", date(2026, 12, 5))

    def test_unexpected_content_of_a_package_file_is_damage_not_a_crash(self):
        path = self.folder / "2026-12-05"
        kept = (path / "MANIFEST.json").read_bytes()
        for raw in (b"[]", b"1", b'{"files": 1}', b"[" * 100000, b"\xff", json.dumps(dict(json.loads(kept), files=[1])).encode(),
                    kept.replace(b'"cutoff": "2026', b'"cutoff": "99999')):
            with self.subTest(raw=raw[:30]):
                (path / "MANIFEST.json").write_bytes(raw)
                self.assertEqual(delivery.delivered_state(path), "DAMAGED")

    def test_complete_delivery_under_wrong_date(self):
        path = (self.folder / "2026-12-05").rename(self.folder / "2026-12-06")
        self.assertEqual(delivery.delivered_state(path), "DAMAGED")

    def test_a_lost_delivered_edition_is_missing_with_its_witness(self):
        for name in ("GI_PAKIET.json", "GI_PAKIET.md", "MANIFEST.json", "REDAKCJA_READY.json"):
            (self.folder / "2026-12-02" / name).unlink()
        (self.folder / "2026-12-02").rmdir()
        self.assertEqual(delivery.archive_gaps(self.folder), {"2026-12-02": {"archive": "MISSING", "attested_by": "2026-12-04"}})

    def test_a_folder_without_its_ticket_is_missing_and_a_changed_file_is_damaged(self):
        (self.folder / "2026-12-04" / "REDAKCJA_READY.json").unlink()
        md = self.folder / "2026-12-01" / "GI_PAKIET.md"
        md.write_bytes(md.read_bytes() + b" ")
        self.assertEqual(delivery.archive_gaps(self.folder), {"2026-12-01": {"archive": "DAMAGED"},
                                                              "2026-12-04": {"archive": "MISSING", "attested_by": "2026-12-05"}})
        (self.folder / "2026-12-02" / "MANIFEST.json").unlink()
        self.assertEqual(delivery.delivered_state(self.folder / "2026-12-02"), "DAMAGED")
        (self.folder / "2026-12-05" / "REDAKCJA_READY.json").write_text("{")
        self.assertEqual(delivery.delivered_state(self.folder / "2026-12-05"), "DAMAGED")

    def test_an_unreadable_folder_gives_no_gaps(self):
        self.assertEqual(delivery.archive_gaps(self.folder / "brak"), {})

    def test_each_run_reports_a_gap_that_was_not_recovered_and_names_a_rebuilt_one(self):
        gaps = {"2026-12-02": {"archive": "MISSING", "attested_by": "2026-12-04"}, "2026-11-20": {"archive": "MISSING", "attested_by": "2026-11-21"},
                "2026-12-01": {"archive": "DAMAGED"}}
        seen = []

        def deliver(_args, edition, _last, _temp, lost=None):
            seen.append((edition.isoformat(), lost))
            return {"edition": edition.isoformat(), "delivery": "DELIVERED", **({"replaces_lost_delivery": {"attested_by": lost["attested_by"]}} if lost else {})}
        out = io.StringIO()
        with mock.patch.object(delivery, "archive_gaps", return_value=gaps), mock.patch.object(delivery, "deliver", side_effect=deliver), \
                mock.patch.object(delivery, "editions", return_value=[date(2026, 12, 2), date(2026, 12, 5)]), \
                mock.patch.object(delivery.LocalRuntime, "first_slot", return_value=None), \
                mock.patch.object(delivery, "datetime", mock.Mock(wraps=datetime, now=lambda _z: datetime(2026, 12, 5, 22, 0, tzinfo=WARSAW))), \
                contextlib.redirect_stdout(out):
            code = delivery.main(["--data-dir", str(self.folder / "dane"), "--folder", str(self.folder)])
        lines = [json.loads(x) for x in out.getvalue().splitlines()]
        self.assertEqual(seen, [("2026-12-02", gaps["2026-12-02"]), ("2026-12-05", None)])
        self.assertEqual([(x["edition"], x["delivery"], x.get("attested_by")) for x in lines],
                         [("2026-12-02", "DELIVERED", None), ("2026-12-05", "DELIVERED", None),
                          ("2026-11-20", "ARCHIVE_MISSING", "2026-11-21"), ("2026-12-01", "ARCHIVE_DAMAGED", None)])
        self.assertEqual(lines[0]["replaces_lost_delivery"], {"attested_by": "2026-12-04"})
        self.assertEqual(code, 3)
        self.assertTrue(all("nie zostało odzyskane" in x["help"] for x in lines[2:]))

    def test_the_build_of_a_lost_edition_is_told_it_replaces_the_original(self):
        calls = []

        def tool(_temp, name, *args, accept=(0,)):
            calls.append((name, [str(a) for a in args]))
            if name == "Deliver-GiDrive.py" and "--check-existing" in args:
                return mock.Mock(returncode=3)
            if name == "Deliver-GiDrive.py" and "--fetch-previous" in args:
                return mock.Mock(stdout='{"status": "NO_PREVIOUS_DELIVERY"}')
            if name == "Deliver-GiDrive.py" and "--package" in args:      # dostawa utrwala zbudowany pakiet w folderze wydania
                target = Path(args[args.index("--folder") + 1]) / str(args[args.index("--date") + 1]) / "GI_PAKIET.json"
                target.parent.mkdir(exist_ok=True)
                target.write_bytes((Path(args[args.index("--package") + 1]) / "GI_PAKIET.json").read_bytes())
            if name == "Build-CloudGiPackage.py":
                out = Path(args[args.index("--out") + 1])
                out.mkdir()
                lost = args[args.index("--replaces-lost-delivery") + 1] if "--replaces-lost-delivery" in args else None
                (out / "GI_PAKIET.json").write_text(json.dumps({"replaces_lost_delivery": {"attested_by": lost}} if lost else {}))
            return mock.Mock(returncode=0, stdout="{}")
        args = mock.Mock(folder=self.folder, data_dir=self.folder / "dane", rights_catalog=None, rights_ledger=None)
        with mock.patch.object(delivery, "run_tool", side_effect=tool), \
                mock.patch.object(delivery.LocalRuntime, "answered", return_value=True), \
                mock.patch.object(delivery.LocalRuntime, "collecting", return_value=False), \
                mock.patch.object(delivery.LocalRuntime, "last_results", return_value={}):     # V51 R32: dziennik bez odtworzenia
            for lost, flag in (({"archive": "MISSING", "attested_by": "2026-12-04"}, ["--replaces-lost-delivery", "2026-12-04"]),
                               ({"archive": "DAMAGED"}, []), (None, [])):
                with self.subTest(lost=lost), tempfile.TemporaryDirectory() as temp:
                    calls.clear()
                    report = delivery.deliver(args, date(2026, 12, 2), date(2026, 12, 5), temp, lost)
                    build = next(a for n, a in calls if n == "Build-CloudGiPackage.py")
                    self.assertEqual(build[len(build) - len(flag):] if flag else [x for x in build if x == "--replaces-lost-delivery"], flag)
                    self.assertEqual(report.get("replaces_lost_delivery"), {"attested_by": "2026-12-04"} if flag else None)

    def test_a_rebuilt_package_says_it_is_not_the_original(self):
        base = {"edition_date": "2026-12-02", "plan_status": "CUTOFF_REACHED", "rules": [], "cases": [], "events": [], "sources": [],
                "window": {"since": "s", "until": "u", "cutoff_local": "20:45"}, "source_gaps": [], "dates_ahead": [],
                "edition_plan": {"ekspres_candidates": [], "koneser_candidates": []},
                "statistics": {"releases": [], "revisions_not_news": [], "older_periods_backfilled": 0},
                "excluded": {"events_without_rights": 0, "cases_with_restricted_items": 0, "statistics_without_rights": 0,
                             "dates_ahead_without_rights": 0}}
        lines = handoff.render({**base, "replaces_lost_delivery": {"attested_by": "2026-12-04"}}).splitlines()
        self.assertIn("## UWAGA: to nie jest dostarczony oryginał tego wydania", lines)
        self.assertTrue(any("2026-12-04" in x and "zbudowano od nowa" in x for x in lines))
        self.assertFalse(any("nie jest dostarczony oryginał" in x for x in handoff.render(base).splitlines()))
        build = (ROOT / "tools" / "Build-CloudGiPackage.py").read_text(encoding="utf-8")
        self.assertIn("'--replaces-lost-delivery'", build)
        self.assertIn("package['replaces_lost_delivery']", build)


if __name__ == "__main__":
    unittest.main()
