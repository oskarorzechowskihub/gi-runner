import http.client
import os
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from gi_sources import api, server
from gi_sources.store import SourceStore


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux TCP RST and /proc")
class Reset(unittest.TestCase):
    size = 12000

    def test_before(self):
        self.exercise(True)

    def test_during(self):
        self.exercise(False)

    def exercise(self, before):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "case.db"
            with SourceStore(path, data_nature="TEST_FIXTURE") as store:
                store.db.execute("""WITH RECURSIVE ids(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM ids WHERE i<?)
                    INSERT INTO records SELECT i,'legal_act','test',i,'title',NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,
                    'OK',1,'hash','{}','test','1','test','2026','2026','2026' FROM ids""", (self.size,))
            initial = len(os.listdir("/proc/self/fd"))
            with server.make_app(0, path, {}, auto=False) as app:
                thread = threading.Thread(target=app.serve_forever, args=(0.01,), daemon=True)
                thread.start()
                try:
                    self.reset(app, path, before)
                finally:
                    app.shutdown()
                    thread.join(5)
            # serve_forever is over, but a daemon handler may still be closing its socket after the client read the answer
            deadline = time.monotonic() + 5
            while len(os.listdir("/proc/self/fd")) > initial and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertLessEqual(len(os.listdir("/proc/self/fd")), initial)

    def reset(self, app, path, before):
        ready, resume, done = (threading.Event() for _ in range(3))
        calls = 0
        original, params, finish = api.matches, server.Handler.params, server.Handler.finish

        def pause():
            ready.set()
            resume.wait(10)

        def parse(handler):
            result = params(handler)
            if before and result[1].get("q") == "absent":
                pause()
            return result

        def match(title, needle):
            nonlocal calls
            if needle == "absent":
                calls += 1
                if calls == 100 and not before:
                    pause()
            return original(title, needle)

        def finished(handler):
            finish(handler)
            if "absent" in handler.path:
                done.set()

        def healthy():
            with closing(http.client.HTTPConnection(*app.server_address, timeout=5)) as client:
                client.request("GET", api.PREFIX + "/search?q=title")
                response = client.getresponse()
                self.assertEqual(response.status, 200)
                response.read()

        with patch.object(server.Handler, "params", parse), patch.object(api, "matches", match), \
                patch.object(server.Handler, "finish", finished), SourceStore(path) as writer:
            try:
                with socket.create_connection(app.server_address, timeout=5) as conn:
                    conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                    conn.sendall(("GET %s/search?q=absent HTTP/1.1\r\nHost: 127.0.0.1:%d\r\n\r\n"
                                  % (api.PREFIX, app.server_port)).encode())
                    self.assertTrue(ready.wait(5))
                writer.db.execute("BEGIN IMMEDIATE")
                writer.db.execute("INSERT INTO meta VALUES('probe','committed')")
                healthy()
                writer.db.commit()
            finally:
                resume.set()
            self.assertTrue(done.wait(10))
            healthy()
            self.assertEqual(tuple(writer.db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()), (0, 0, 0))
            self.assertEqual(writer.db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(writer.db.execute("SELECT count(*) FROM records").fetchone()[0], self.size)
            self.assertEqual(writer.db.execute("SELECT value FROM meta WHERE key='probe'").fetchone()[0], "committed")
            self.assertLess(calls, 1 if before else 2500)
            # A client may finish writing and still read the complete response.
            with socket.create_connection(app.server_address, timeout=5) as conn:
                conn.sendall(("GET %s/search?q=title HTTP/1.1\r\nHost: 127.0.0.1:%d\r\n\r\n"
                              % (api.PREFIX, app.server_port)).encode())
                conn.shutdown(socket.SHUT_WR)
                with http.client.HTTPResponse(conn) as response:
                    response.begin()
                    self.assertEqual(response.status, 200)
                    self.assertIn(b'"results"', response.read())
