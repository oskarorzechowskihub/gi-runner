"""Podtrzymanie harmonogramu gi-runner (job keepalive w .github/workflows/gi.yml) — V51 GI-070.

GitHub wyłącza zaplanowane workflow publicznego repozytorium po 60 dniach bez aktywności. Dawny krok robił
`git commit && git push` z checkoutu z chwili startu: gdy main w międzyczasie się zmienił, push był odrzucany, przebieg
czerwony, a podtrzymanie w tym tygodniu nie zachodziło. Teraz:

* main zmieniony w ostatnich MAX_AGE_DAYS dniach → nic nie zapisujemy (NOT_NEEDED; aktywność już jest),
* inaczej commit `.keepalive` na ŚWIEŻYM origin/main i push bez force; odrzucony → ponowne pobranie main i próba od nowa
  (najwyżej ATTEMPTS razy, w terminie DEADLINE_SECONDS),
* po pushu odczyt zwrotny refs/heads/main z origin: raport PUSHED tylko, gdy origin wskazuje nasz commit albo jego potomka.

Nigdy force push ani przepisywanie cudzych commitów. Wynik jako jedna linia JSON; kod 0 tylko dla NOT_NEEDED i PUSHED.
python3 -I -B tools/gi_keepalive.py <katalog repozytorium>"""
from __future__ import annotations

import json
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

MAX_AGE_DAYS = 30
ATTEMPTS = 3
DEADLINE_SECONDS = 120
BRANCH = "main"


def git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=check, timeout=60)


def fetch(repo: Path) -> str:
    # bez „+” w refspec: fetch nie nadpisze lokalnego obrazu origin/main historią, która nie jest jego kontynuacją
    git(repo, "fetch", "--no-tags", "origin", "refs/heads/%s:refs/remotes/origin/%s" % (BRANCH, BRANCH))
    return git(repo, "rev-parse", "refs/remotes/origin/" + BRANCH).stdout.strip()


def keepalive(repo: Path, *, now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
              before_push: Callable[[int], None] | None = None, max_age_days: int = MAX_AGE_DAYS,
              attempts: int = ATTEMPTS, deadline_seconds: float = DEADLINE_SECONDS,
              clock: Callable[[], float] = time.monotonic) -> dict:
    start = clock()
    head = fetch(repo)
    last = datetime.fromisoformat(git(repo, "log", "-1", "--format=%cI", head).stdout.strip())
    if now() - last < timedelta(days=max_age_days):
        return {"status": "NOT_NEEDED", "main": head, "last_commit_at": last.isoformat(), "attempts": 0}
    tried = 0
    reasons: list[str] = []
    while tried < attempts and clock() - start < deadline_seconds:
        tried += 1
        git(repo, "checkout", "-q", "--detach", head)
        (repo / ".keepalive").write_text(now().strftime("%Y-%m-%dT%H:%M:%SZ") + "\n", encoding="utf-8")
        git(repo, "add", ".keepalive")
        git(repo, "commit", "-q", "-m", "keepalive")
        ours = git(repo, "rev-parse", "HEAD").stdout.strip()
        if before_push:
            before_push(tried)
        pushed = git(repo, "push", "origin", "HEAD:refs/heads/" + BRANCH, check=False)    # zwykły push, bez wymuszania
        if pushed.returncode == 0:
            remote = fetch(repo)
            if git(repo, "merge-base", "--is-ancestor", ours, remote, check=False).returncode == 0:
                return {"status": "PUSHED", "main": remote, "commit": ours, "attempts": tried}
            reasons.append("READBACK_MISMATCH")
            break
        reasons.append("REJECTED")
        head = fetch(repo)                                    # ktoś zapisał main w międzyczasie: od nowa na jego stanie
        last = datetime.fromisoformat(git(repo, "log", "-1", "--format=%cI", head).stdout.strip())
        if now() - last < timedelta(days=max_age_days):       # ten nowy commit już jest aktywnością
            return {"status": "NOT_NEEDED", "main": head, "last_commit_at": last.isoformat(), "attempts": tried,
                    "reasons": reasons}
    return {"status": "FAILED", "main": head, "attempts": tried, "reasons": reasons or ["DEADLINE"]}


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    result = keepalive(Path(argv[0] if argv else ".").resolve())
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] in ("NOT_NEEDED", "PUSHED") else 1


if __name__ == "__main__":
    raise SystemExit(main())
