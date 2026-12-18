"""Review 2026-12-18: the loopback server's fetch-votes queue update must be one transaction.

Same fix as global-intelligence#30 (gi_sources is shared code). Before the fix the handler read
priority_details and wrote it back outside any transaction, so concurrent requests could lose a
queued voting and a worker _dequeue could be undone.
"""
from __future__ import annotations

import http.client
import json
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from gi_sources.api import PREFIX
from gi_sources.server import make_app
from gi_sources.store import SourceStore


class FetchVotesQueue(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = Path(tempfile.mkdtemp(prefix="gi-runner-server-"))
        self.addCleanup(shutil.rmtree, self.directory, True)
        self.path = self.directory / "store.sqlite3"
        SourceStore(self.path, data_nature="TEST_FIXTURE").close()
        self.app = make_app(0, self.path, {}, auto=False)          # the worker is never started here
        self.thread = threading.Thread(target=self.app.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop)
        self.port = self.app.server_port

    def stop(self) -> None:
        self.app.shutdown()
        self.app.server_close()
        self.thread.join(timeout=5)

    def call(self, method: str, path: str, *, headers: dict | None = None, body: bytes | None = None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        try:
            connection.request(method, path, body=body, headers={"Host": "127.0.0.1:%d" % self.port, **(headers or {})})
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            connection.close()

    def session(self) -> dict:
        status, headers, raw = self.call("GET", PREFIX + "/session")
        self.assertEqual(status, 200)
        return {"X-CSRF-Token": json.loads(raw)["csrfToken"], "Cookie": headers["Set-Cookie"].split(";")[0],
                "Origin": "http://127.0.0.1:%d" % self.port, "Content-Type": "application/json"}

    def queue(self) -> list:
        with SourceStore(self.path) as store:
            return store.checkpoint("sejm-votings", "priority_details") or []

    def test_read_happens_inside_the_write_transaction(self) -> None:
        headers = self.session()
        seen = []
        original = SourceStore.checkpoint

        def spy(store, source_id, name, default=None):
            if name == "priority_details":
                seen.append(store.db.in_transaction)
            return original(store, source_id, name, default)

        with mock.patch.object(SourceStore, "checkpoint", spy):
            status = self.call("POST", PREFIX + "/poland/sejm/votings/fetch-votes",
                               body=b'{"sitting": 67, "number": 5}', headers=headers)[0]
        self.assertEqual((status, seen), (202, [True]))
        self.assertEqual(self.queue(), [[67, 5]])

    def test_concurrent_requests_are_all_queued(self) -> None:
        headers = self.session()
        statuses = []

        def post(number: int) -> None:
            body = json.dumps({"sitting": 68, "number": number}).encode()
            statuses.append(self.call("POST", PREFIX + "/poland/sejm/votings/fetch-votes", body=body, headers=headers)[0])

        threads = [threading.Thread(target=post, args=(number,)) for number in range(1, 9)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertEqual(statuses, [202] * 8)
        self.assertEqual(sorted(map(tuple, self.queue())), [(68, number) for number in range(1, 9)])


if __name__ == "__main__":
    unittest.main()
