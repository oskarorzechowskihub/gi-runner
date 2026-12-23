"""IND-008 odbiór (Claude, 20 XII): rutynowe zatrzymanie SIGTERM (systemd stop, wyłączenie hosta, timeout)
w trakcie przebiegu źródła nie może zostawić blokad harmonogramu (30 min) i źródła w bazie.

Bez obsługi sygnału Python kończy proces bez bloków finally: kolejny slot raportuje BLOCKED
(SCHEDULER_ALREADY_RUNNING, kod 1) aż do wygaśnięcia blokady. Test uruchamia prawdziwy proces CLI
(`main(... once)`), wysyła SIGTERM w trakcie przebiegu (także w otwartej transakcji źródła) i sprawdza
bazę oraz następny slot. Na Windows tym samym jest Ctrl+Break; SIGTERM to tam zabicie bez sprzątania, opisane w
test_codex_local_runtime. Dane syntetyczne, bez sieci."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from gi_sources.registry import DB_NAME
from gi_sources.runner import Scheduler
from gi_sources.store import SourceStore
from runner.local_runtime import LocalRuntime
from test_claude_review_sources_20261218 import Clock, FakeSource, reply
from test_claude_backoff_host_20261219 import feed

CHILD = """
import sys,time
from datetime import datetime
from gi_sources.adapter import SourceAdapter,Limits,Rights,SchedulePolicy
from gi_sources.store import Record
import runner.local_runtime as lr
moment=datetime.fromisoformat(sys.argv[2]); in_unit=sys.argv[3]=='unit'
# Krótkie kroki, nie jedno sleep(60): Ctrl+Break na Windows go nie przerywa, a na Linuksie sygnał, który przyjdzie tuż przed nim, jest
# obsłużony dopiero po nim (zmierzone: 4 z 154 023 prób, przy krokach 0 z 171 932).
def wait():
    for _ in range(1200): time.sleep(.05)
class Slow(SourceAdapter):
    source_id='local-fixture'
    title='fixture'
    allowed_hosts=('api.example-sejm.gov.pl',)
    limits=Limits(minimum_interval_seconds=0,max_requests_per_run=1,max_run_seconds=600)
    rights=Rights(ref='test',attribution='test',terms_url='https://example.gov.pl/',public_projection='ALLOW')
    schedule=SchedulePolicy(interval_seconds=900,freshness_seconds=86400)
    def run(self,ctx):
        if in_unit:
            with ctx.unit():
                ctx.put_record(Record(canonical_id='test:local-fixture:stopped',record_type='test_item',
                    source_id=self.source_id,source_record_id='stopped',payload={'id':'stopped'},
                    response_sha256='0'*64,title='test'))
                print('IN_RUN',flush=True); wait()
        print('IN_RUN',flush=True); wait()
class Fixed(lr.LocalRuntime):
    def __init__(self,directory,**kw):
        super().__init__(directory,now=lambda:moment,adapters={'local-fixture':Slow()},nature='TEST_FIXTURE',**kw)
lr.LocalRuntime=Fixed
sys.exit(lr.main(['--data-dir',sys.argv[1],'--initialize','once']))
"""
STOP = getattr(signal, "CTRL_BREAK_EVENT", signal.SIGTERM)


@unittest.skipUnless(sys.platform in ("linux", "win32"), "lokalny harmonogram działa na Linuksie i Windows")
class SigtermStopTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="gi-ind008-sigterm-")
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name) / "private"
        self.clock = Clock(datetime(2026, 12, 20, 10, 4, tzinfo=timezone.utc))
        self.sender = FakeSource(self.clock)
        adapter = feed("local-fixture", interval=900)
        self.adapters = {adapter.source_id: adapter}
        self.sender.on(r"/local-fixture$", reply({"items": [1]}))

    def factory(self, path, adapters, now):
        return Scheduler(path, adapters, sender=self.sender, now=now,
                         monotonic=self.clock.monotonic, sleeper=self.clock.sleep)

    def stop_during_run(self, where):
        child = subprocess.Popen([sys.executable, "-c", CHILD, str(self.directory), self.clock.now().isoformat(), where],
                                 cwd=Path(__file__).resolve().parents[1], stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, text=True, creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
        try:
            self.assertEqual(child.stdout.readline().strip(), "IN_RUN")
            child.send_signal(STOP)
            child.communicate(timeout=30)
        finally:
            if child.poll() is None:
                child.kill()
                child.communicate(timeout=10)
        return child.returncode

    def assert_recovers_next_slot(self):
        con = sqlite3.connect(self.directory / DB_NAME)
        try:
            self.assertEqual(con.execute("SELECT name FROM leases").fetchall(), [],
                             "SIGTERM zostawił blokady w bazie — kolejny slot byłby BLOCKED")
        finally:
            con.close()
        with SourceStore(self.directory / DB_NAME, readonly=True) as store:
            self.assertIsNone(store.record("test:local-fixture:stopped"))
        self.clock.advance(900)
        with LocalRuntime(self.directory, now=self.clock.now, scheduler_factory=self.factory,
                          adapters=self.adapters, nature="TEST_FIXTURE") as runtime:
            result = runtime.run_slot()
        self.assertEqual(result["status"], "SUCCESS", result)
        self.assertEqual(len(self.sender.calls), 1)
        statuses = [row["status"] for row in LocalRuntime.status(self.directory)]
        self.assertEqual(statuses, ["SUCCESS", "INTERRUPTED"])

    def test_sigterm_during_source_run_releases_leases(self):
        code = self.stop_during_run("run")
        self.assert_recovers_next_slot()
        self.assertEqual(code, 0)  # łagodne zatrzymanie, jak Ctrl+C w main()

    def test_sigterm_inside_source_transaction_rolls_back_and_releases_leases(self):
        code = self.stop_during_run("unit")
        self.assert_recovers_next_slot()
        self.assertEqual(code, 0)


if __name__ == "__main__":
    unittest.main()
