"""Audyt V51 G6: produkcyjny cykl tylko z main (GI-069) i podtrzymanie harmonogramu bez wyścigu z main (GI-070).

GI-069: statyczna analiza .github/workflows/*.yml i symulacja warunków `if` dla zdarzeń/gałęzi (bez uruchamiania
workflow i bez sekretów). GI-070: prawdziwy git na lokalnym „origin” (repozytorium bare w katalogu tymczasowym);
między checkoutem a pushem pojawia się cudzy commit.
python -m unittest tests.test_claude_v51_workflow_20261220 -v"""
from __future__ import annotations

import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

FLOWS = ROOT / ".github" / "workflows"
MAIN = "refs/heads/main"
ACCEPTANCE = "refs/heads/codex/gi-drive-personal-20261202"
_TERM = re.compile(r"^\s*(github\.[a-z_.]+)\s*(==|!=)\s*'([^']*)'\s*$")


def holds(expression: str, context: dict[str, str]) -> bool:
    """Warunki joba gi.yml: koniunkcje porównań kontekstu github.* z literałami (bez nawiasów i ||)."""
    result = True
    for term in expression.split("&&"):
        match = _TERM.match(term)
        if not match:
            raise AssertionError("nieobsługiwany warunek: %r" % term)
        name, op, value = match.groups()
        actual = context.get(name, "")
        result = result and ((actual == value) if op == "==" else (actual != value))
    return result


def load(name: str) -> dict:
    return yaml.safe_load((FLOWS / name).read_text(encoding="utf-8"))


class ProductionCycleOnlyFromMain(unittest.TestCase):
    """GI-069: job z sekretami produkcji nie wykona się na nieautoryzowanym ref."""

    def setUp(self) -> None:
        self.flow = load("gi.yml")
        self.triggers = self.flow.get(True) or self.flow.get("on")

    def runs(self, job: str, event: str, ref: str, schedule: str = "") -> bool:
        return holds(self.flow["jobs"][job]["if"], {"github.event_name": event, "github.ref": ref, "github.event.schedule": schedule})

    def test_cycle_by_event_and_ref(self) -> None:
        cases = {("schedule", MAIN): True, ("workflow_dispatch", MAIN): True,
                 ("workflow_dispatch", "refs/heads/claude/diag-sejm-20261220"): False,
                 ("workflow_dispatch", "refs/heads/claude/audyt-workflow-20261220"): False,
                 ("workflow_dispatch", ACCEPTANCE): False,
                 ("workflow_dispatch", "refs/tags/v1"): False,
                 ("workflow_dispatch", "refs/pull/94/merge"): False}
        for (event, ref), expected in cases.items():
            with self.subTest(event=event, ref=ref):
                self.assertIs(self.runs("cycle", event, ref, "4,19,34,49 * * * *" if event == "schedule" else ""), expected)

    def test_no_pull_request_trigger(self) -> None:
        """PR (także z forka) nie uruchamia gi.yml — diagnostyka PR to osobny workflow testów bez sekretów."""
        self.assertFalse({"pull_request", "pull_request_target"} & set(self.triggers))
        tests = load("gi-drive-tests.yml")
        self.assertNotIn("secrets.", (FLOWS / "gi-drive-tests.yml").read_text(encoding="utf-8"))
        self.assertEqual(tests.get("permissions"), {"contents": "read"})

    def test_acceptance_branch_keeps_its_own_job(self) -> None:
        self.assertTrue(self.runs("drive-acceptance", "workflow_dispatch", ACCEPTANCE))
        self.assertFalse(self.runs("drive-acceptance", "workflow_dispatch", MAIN))
        self.assertFalse(self.runs("drive-acceptance", "schedule", ACCEPTANCE))

    def test_every_job_with_secrets_names_its_ref(self) -> None:
        """Każdy job z sekretami w każdym workflow wymaga main albo (jedyny wyjątek) ręcznego odbioru na gałęzi odbioru;
        workflow wywoływany (workflow_call) dostaje sekrety tylko od takiego joba."""
        allowed = {"gi.yml:drive-acceptance": "github.event_name == 'workflow_dispatch' && github.ref == '%s'" % ACCEPTANCE}
        for path in sorted(FLOWS.glob("*.yml")):
            flow = yaml.safe_load(path.read_text(encoding="utf-8"))
            triggers = flow.get(True) or flow.get("on")
            for name, job in (flow.get("jobs") or {}).items():
                if "secrets" not in yaml.safe_dump(job):
                    continue
                with self.subTest(workflow=path.name, job=name):
                    if set(triggers) == {"workflow_call"}:
                        continue
                    condition = " ".join(str(job.get("if", "")).split())
                    key = "%s:%s" % (path.name, name)
                    if key in allowed:
                        self.assertEqual(condition, allowed[key])
                    else:
                        self.assertTrue(condition.startswith("github.ref == '%s' &&" % MAIN) or condition == "github.ref == '%s'" % MAIN,
                                        condition)
        callers = [p.name for p in FLOWS.glob("*.yml") if "gi-drive-cloud-acceptance.yml" in p.read_text(encoding="utf-8")]
        self.assertEqual(callers, ["gi.yml"])


class Git(unittest.TestCase):
    """Lokalny origin (bare) + checkout jak w akcji; zegar i hak przed pushem kontrolowane przez test."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="gi-keepalive-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.origin = self.root / "origin.git"
        self.sh("git", "init", "-q", "--bare", "-b", "main", str(self.origin))
        seed = self.clone("seed")
        self.commit(seed, "README", "gi-runner\n", "start", "2026-09-01T10:00:00Z")
        self.sh("git", "-C", str(seed), "push", "-q", "origin", "HEAD:refs/heads/main")
        self.work = self.clone("work")
        self.other = self.clone("other")

    def sh(self, *args: str) -> str:
        return subprocess.run(args, capture_output=True, text=True, check=True).stdout.strip()

    def clone(self, name: str) -> Path:
        path = self.root / name
        self.sh("git", "clone", "-q", str(self.origin), str(path))
        self.sh("git", "-C", str(path), "config", "user.name", "test")
        self.sh("git", "-C", str(path), "config", "user.email", "test@example.invalid")
        self.sh("git", "-C", str(path), "config", "commit.gpgsign", "false")   # niezależnie od podpisu ustawionego u wykonawcy
        return path

    def commit(self, repo: Path, name: str, text: str, message: str, when: str) -> str:
        (repo / name).write_text(text, encoding="utf-8")
        self.sh("git", "-C", str(repo), "add", name)
        env = {"GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when}
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", message], check=True, capture_output=True,
                       env={**__import__("os").environ, **env})
        return self.sh("git", "-C", str(repo), "rev-parse", "HEAD")

    def main_log(self) -> list[str]:
        return self.sh("git", "--git-dir", str(self.origin), "log", "--format=%s", "main").splitlines()


gi_keepalive = None


class KeepaliveDoesNotRaceMain(Git):
    """GI-070: cudzy commit między checkoutem a pushem zostaje; bez force; raport zgodny z origin."""

    NOW = datetime(2026, 12, 21, 3, 17, tzinfo=timezone.utc)

    def setUp(self) -> None:
        super().setUp()
        global gi_keepalive
        import gi_keepalive                       # noqa: F401 — import w teście: GI-069 sprawdzalne także bez tego modułu

    def test_foreign_commit_between_checkout_and_push(self) -> None:
        def race(attempt: int) -> None:
            if attempt == 1:      # merge PR w trakcie keepalive (stary main 2026-09-01, nowy commit z zegarem 'dziś')
                self.sh("git", "-C", str(self.other), "pull", "-q", "origin", "main")
                self.commit(self.other, "x.py", "print(1)\n", "Merge pull request #95", "2026-09-02T10:00:00Z")
                self.sh("git", "-C", str(self.other), "push", "-q", "origin", "HEAD:refs/heads/main")

        result = gi_keepalive.keepalive(self.work, now=lambda: self.NOW, before_push=race)
        self.assertEqual(result["status"], "PUSHED", result)
        self.assertEqual(result["attempts"], 2)
        self.assertEqual(self.main_log(), ["keepalive", "Merge pull request #95", "start"])     # nic nie zginęło
        self.assertEqual(result["main"], self.sh("git", "--git-dir", str(self.origin), "rev-parse", "main"))

    def test_recent_activity_needs_no_commit(self) -> None:
        self.sh("git", "-C", str(self.other), "pull", "-q", "origin", "main")
        self.commit(self.other, "y.py", "print(2)\n", "Merge pull request #96", "2026-12-20T12:00:00Z")
        self.sh("git", "-C", str(self.other), "push", "-q", "origin", "HEAD:refs/heads/main")
        result = gi_keepalive.keepalive(self.work, now=lambda: self.NOW)
        self.assertEqual(result["status"], "NOT_NEEDED")
        self.assertEqual(self.main_log(), ["Merge pull request #96", "start"])

    def test_rejected_every_time_is_reported_not_hidden(self) -> None:
        counter = iter(range(100))

        def race(_attempt: int) -> None:
            n = next(counter)
            self.sh("git", "-C", str(self.other), "pull", "-q", "origin", "main")
            self.commit(self.other, "z%d.py" % n, "pass\n", "old-style change %d" % n, "2026-09-0%dT10:00:00Z" % (n + 3))
            self.sh("git", "-C", str(self.other), "push", "-q", "origin", "HEAD:refs/heads/main")

        result = gi_keepalive.keepalive(self.work, now=lambda: self.NOW, before_push=race)
        self.assertEqual((result["status"], result["attempts"], result["reasons"]), ("FAILED", 3, ["REJECTED"] * 3))
        self.assertEqual(gi_keepalive.main.__name__, "main")
        self.assertEqual(self.main_log()[:3], ["old-style change 2", "old-style change 1", "old-style change 0"])
        self.assertNotIn("keepalive", self.main_log())

    def test_workflow_calls_the_tool_without_force(self) -> None:
        step = load("gi.yml")["jobs"]["keepalive"]["steps"][-1]["run"]
        self.assertIn("tools/gi_keepalive.py", step)
        code = (ROOT / "tools" / "gi_keepalive.py").read_text(encoding="utf-8").split('"""', 2)[2]
        for flag in ('"--force"', '"-f"', '"--force-with-lease"', '"+refs/', "'+refs/"):
            self.assertNotIn(flag, code)
        self.assertNotIn("--force", step)
        self.assertNotIn(" -f", step)


if __name__ == "__main__":
    unittest.main()
