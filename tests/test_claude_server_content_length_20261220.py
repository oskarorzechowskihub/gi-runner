"""Loopback server: a Content-Length made of a non-ASCII digit is a 400, not a 500 (20 XII 2026).

HTTP headers are decoded as Latin-1, so a byte 0xB2 arrives as "²". ``str.isdigit()`` accepted it and ``int()`` then
raised ValueError, which the server answered with 500 INTERNAL_ERROR. Same class as the read API fix (#59/#60);
same fix as in global-intelligence (gi_sources is shared code).
"""
from __future__ import annotations

import http.client
import json
import shutil
import tempfile
import threading
import unittest
from pathlib import Path

from gi_sources.api import PREFIX
from gi_sources.server import make_app
from gi_sources.store import SourceStore


class ContentLength(unittest.TestCase):
    def setUp(self) -> None:
        directory = Path(tempfile.mkdtemp(prefix="gi-sources-content-length-"))
        self.addCleanup(shutil.rmtree, directory, True)
        path = directory / "store.sqlite3"
        SourceStore(path, data_nature="TEST_FIXTURE").close()
        self.app = make_app(0, path, {}, auto=False)          # the worker is never started here
        thread = threading.Thread(target=self.app.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(self.app.server_close)
        self.addCleanup(self.app.shutdown)
        self.port = self.app.server_port

    def call(self, method: str, path: str, headers: dict, body: bytes | None = None) -> tuple[int, dict, bytes]:
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        try:
            connection.request(method, path, body=body, headers={"Host": "127.0.0.1:%d" % self.port, **headers})
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            connection.close()

    def session(self) -> dict:
        status, headers, raw = self.call("GET", PREFIX + "/session", {})
        self.assertEqual(status, 200)
        return {"X-CSRF-Token": json.loads(raw)["csrfToken"], "Cookie": headers["Set-Cookie"].split(";")[0],
                "Origin": "http://127.0.0.1:%d" % self.port, "Content-Type": "application/json"}

    def test_superscript_content_length_is_400(self) -> None:
        for value in ("²", "1²", "¹"):          # Latin-1 bytes 0xB2, 0xB9: isdigit() is True, int() refuses
            with self.subTest(value=value):
                headers = {**self.session(), "Content-Length": value}
                status, _headers, raw = self.call("POST", PREFIX + "/poland/sejm/votings/fetch-votes", headers, b"{}")
                self.assertEqual(status, 400, raw)
                self.assertEqual(json.loads(raw)["error"], "CONTENT_LENGTH_INVALID")

    def test_ordinary_content_length_still_reaches_the_route(self) -> None:
        body = b'{"sitting": 1, "number": 1}'
        status, _headers, raw = self.call("POST", PREFIX + "/poland/sejm/votings/fetch-votes",
                                          {**self.session(), "Content-Length": str(len(body))}, body)
        self.assertNotEqual(status, 500, raw)
        self.assertNotEqual(json.loads(raw).get("error"), "CONTENT_LENGTH_INVALID")


if __name__ == "__main__":
    unittest.main()
