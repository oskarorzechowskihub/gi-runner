"""R42: GI-I43 (sukces „z przyszłości” nie jest świeżością) i rozszerzenie GI-I14/GI-068/R10-R4-01 (luki liczone od całej
skonfigurowanej populacji źródeł, nie od tabeli stanu). Bez sieci, magazyn syntetyczny, zegar kontrolowany.
python -m unittest tests.test_claude_r42_zegar_20261221 -v
"""
from __future__ import annotations

import importlib.util
import io
import json
import shutil
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import jsonschema

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))
from CloudGiWindow import planned_window  # noqa: E402
from gi_sources import audit_export, runner  # noqa: E402
from gi_sources.adapters.sejm import SejmVotings  # noqa: E402
from gi_sources.store import SourceStore  # noqa: E402
import gi_editorial_handoff  # noqa: E402

NOW = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)


def stamp(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


class FreshnessClock(unittest.TestCase):
    """GI-I43: przyszły sukces poza tolerancją = FUTURE; granice tolerancji, brak sukcesu i zwykłe starzenie."""

    def setUp(self) -> None:
        self.adapter = SejmVotings()

    def fresh(self, success: datetime | None, status: str = "OK") -> str:
        return runner.freshness({"last_success_at": stamp(success) if success else None, "last_status": status}, self.adapter, NOW)

    def test_future_success_is_clock_skew_not_fresh(self) -> None:
        self.assertEqual(self.fresh(NOW + timedelta(hours=48)), "FUTURE")
        self.assertEqual(self.fresh(NOW + timedelta(hours=48), status="FAILED_TIMEOUT"), "FUTURE")   # zegar przed porażką

    def test_tolerance_boundaries(self) -> None:
        self.assertEqual(self.fresh(NOW), "FRESH")
        self.assertEqual(self.fresh(NOW + timedelta(seconds=300)), "FUTURE")
        self.assertEqual(self.fresh(NOW + timedelta(seconds=runner.FUTURE_TOLERANCE_SECONDS)), "FRESH")                          # koniec tolerancji włącznie
        self.assertEqual(self.fresh(NOW + timedelta(seconds=runner.FUTURE_TOLERANCE_SECONDS) + timedelta(seconds=1)), "FUTURE")

    def test_no_success_and_normal_ageing_are_unchanged(self) -> None:
        self.assertEqual(self.fresh(None), "NEVER_FETCHED")
        self.assertEqual(self.fresh(None, status="FAILED_TIMEOUT"), "UNAVAILABLE")
        limit = timedelta(seconds=self.adapter.schedule.freshness_seconds)
        self.assertEqual(self.fresh(NOW - limit), "FRESH")
        self.assertEqual(self.fresh(NOW - limit - timedelta(seconds=1)), "STALE")
        self.assertEqual(self.fresh(NOW - timedelta(days=365)), "STALE")

    def test_module_status_for_clock_skew_is_unknown_with_a_blocker_and_matches_the_contract(self) -> None:
        directory = Path(tempfile.mkdtemp(prefix="gi-r42-zegar-"))
        self.addCleanup(shutil.rmtree, directory, True)
        with closing(SourceStore(directory / "store.sqlite3", data_nature="TEST_FIXTURE")) as store:
            store.ensure_source(self.adapter.source_id, 900)
            status = audit_export.module_status(store, self.adapter, "FUTURE")
        jsonschema.validate(status, audit_export.load_schema("module-status.v1.json"))
        self.assertEqual((status["status"], status["blocker"], status["next_action"]), ("UNKNOWN", "CLOCK_INCONSISTENT", "CHECK_CLOCK"))


def finished_ok(store: SourceStore, source_id: str, at: str) -> None:
    store.ensure_source(source_id, 900)
    store.start_run(run_id="r-" + source_id, source_id=source_id, trigger="schedule", correlation_id="c", now=at,
                    app_version="t", parser_version="1")
    store.finish_run("r-" + source_id, now=at, status="OK", duration_ms=1, counters={}, error_code=None, error_detail=None, notes={})
    store.update_state_after_run(source_id, status="OK", now=at, success=True, changed=False, next_due_at=at, backoff_until=None)


class HandoffGapsCoverTheConfiguredPopulation(unittest.TestCase):
    """Źródło skonfigurowane, ale bez wiersza stanu, jest luką w pakiecie lokalnym i w Markdownie."""

    def test_equivalent_offsets_never_count_a_later_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            data = Path(temp) / "gi" / "data"
            data.mkdir(parents=True)
            with closing(SourceStore(data / "gi_sources.sqlite3", data_nature="TEST_FIXTURE")) as store:
                finished_ok(store, "sejm-votings", "2026-12-21T12:15:00Z")
            with patch.object(gi_editorial_handoff, "GI_CODE", data.parent / "code"):
                def read_at(at):
                    return {g["source_id"]: g for g in gi_editorial_handoff.source_gaps(at)}
                earlier = read_at("2026-12-21T12:00:00Z")
                self.assertIn("sejm-votings", earlier)
                self.assertEqual(earlier, read_at("2026-12-21T13:00:00+01:00"))
                self.assertNotIn("sejm-votings", read_at("2026-12-21T12:15:00+00:00"))

    def test_source_without_a_state_row_is_a_gap(self) -> None:
        directory = Path(tempfile.mkdtemp(prefix="gi-r42-luki-"))
        self.addCleanup(shutil.rmtree, directory, True)
        data = directory / "gi" / "data"
        data.mkdir(parents=True)
        with closing(SourceStore(data / "gi_sources.sqlite3", data_nature="TEST_FIXTURE")) as store:
            finished_ok(store, "sejm-votings", stamp(NOW - timedelta(minutes=10)))
        with patch.object(gi_editorial_handoff, "GI_CODE", directory / "gi" / "code"):
            gaps = {g["source_id"]: g for g in gi_editorial_handoff.source_gaps(stamp(NOW))}
        self.assertNotIn("sejm-votings", gaps)
        self.assertEqual(gaps["sejm-proceedings"], {"source_id": "sejm-proceedings", "title": gaps["sejm-proceedings"]["title"],
                                                    "last_success_at": None, "last_status": None, "in_backoff": False,
                                                    "state_missing": True})
        # Markdown z tym samym wierszem sprawdza test pakietu chmurowego (ten sam render).


def load_tool(name: str):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_") + "_r42_zegar", ROOT / "tools" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class CloudPackageGapsCoverTheConfiguredPopulation(unittest.TestCase):
    """Build-CloudGiPackage.main: ta sama reguła w dostawie chmurowej (KV i zegar podmienione jak w testach praw)."""

    def test_cloud_package_lists_configured_sources_without_state(self) -> None:
        build_cloud = load_tool("Build-CloudGiPackage")
        day = date(2026, 12, 22)
        _, cutoff = planned_window(day)
        now = (cutoff + timedelta(minutes=9)).astimezone(timezone.utc)

        class Clock(build_cloud.datetime):
            @classmethod
            def now(cls, tz=None):
                return now.astimezone(tz)

        with tempfile.TemporaryDirectory() as temp:
            temp = Path(temp)
            with closing(SourceStore(temp / "kv.sqlite3")) as store:
                finished_ok(store, "sejm-votings", stamp(cutoff.astimezone(timezone.utc) - timedelta(minutes=5)))
            load = Mock(return_value=({"generation": 7, "at": stamp(now)}, (temp / "kv.sqlite3").read_bytes()))
            out = temp / "out"
            argv = ["Build-CloudGiPackage.py", "--date", day.isoformat(), "--planned-window", "--out", str(out),
                    "--repo", str(ROOT), "--tools", str(ROOT / "tools")]
            with patch.object(sys, "argv", argv), patch.object(sys, "path", list(sys.path)), \
                    patch.object(build_cloud, "datetime", Clock), patch.object(build_cloud, "load_consistent", load), \
                    patch("runner.kv.KV.from_env", return_value="kv"), redirect_stdout(io.StringIO()):
                build_cloud.main()
            packages = [json.loads(p.read_text(encoding="utf-8")) for p in out.iterdir() if p.suffix == ".json"]
            markdown = "".join(p.read_text(encoding="utf-8") for p in out.iterdir() if p.suffix == ".md")
        package = next(p for p in packages if "source_gaps" in p)
        gaps = {g["source_id"]: g for g in package["source_gaps"]}
        self.assertNotIn("sejm-votings", gaps)
        self.assertTrue(gaps["sejm-proceedings"]["state_missing"])
        self.assertIn("`sejm-proceedings`): ostatni sukces nigdy, stan brak wpisu w magazynie", markdown)


if __name__ == "__main__":
    unittest.main()
