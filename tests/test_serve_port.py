import errno
import json
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from gi_sources.registry import store_path
from gi_sources.server import make_app, serve
from gi_sources.store import SourceStore


class ServePortTest(unittest.TestCase):
    def test_busy_port_then_retry(self):
        with tempfile.TemporaryDirectory() as folder:
            path = store_path(folder)
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                listener.listen()
                port = listener.getsockname()[1]
                result = subprocess.run(
                    [sys.executable, "-B", "-m", "gi_sources", "--data-dir", folder,
                     "serve", "--no-auto", "--port", str(port)],
                    capture_output=True, text=True, timeout=15)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stdout, "")
                self.assertEqual(list(Path(folder).iterdir()), [])
                self.assertEqual(json.loads(result.stderr), {"error": "PORT_IN_USE", "port": port})

            with make_app(port, path, {}, auto=False) as app:
                self.assertEqual(app.server_port, port)
                with SourceStore(path, readonly=True) as store:
                    self.assertTrue(store.integrity())

    def test_only_the_bind_itself_is_a_busy_port(self):
        with tempfile.TemporaryDirectory() as folder:
            with patch("gi_sources.server.SourceStore", side_effect=OSError(errno.EADDRINUSE, "store")):
                with self.assertRaises(OSError):                 # błąd bazy nie udaje zajętego portu
                    serve(store_path(folder), {}, port=0, auto=False)

    def test_other_bind_errors_are_not_a_busy_port(self):
        with tempfile.TemporaryDirectory() as folder:
            with patch("socketserver.TCPServer.server_bind", side_effect=PermissionError(errno.EACCES, "bind")):
                with self.assertRaises(PermissionError):
                    serve(store_path(folder), {}, port=0, auto=False)
            self.assertEqual(list(Path(folder).iterdir()), [])

    def test_a_busy_port_leaves_an_existing_store_untouched(self):
        with tempfile.TemporaryDirectory() as folder, socket.socket() as listener:
            path = store_path(folder)
            SourceStore(path).close()
            before = {item.name: item.read_bytes() for item in path.parent.iterdir()}
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            with patch("sys.stderr"):
                self.assertEqual(serve(path, {}, port=listener.getsockname()[1], auto=False), 1)
            self.assertEqual({item.name: item.read_bytes() for item in path.parent.iterdir()}, before)

    def test_interrupted_store_open_releases_port(self):
        with tempfile.TemporaryDirectory() as folder:
            path = store_path(folder)
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                port = probe.getsockname()[1]
            with patch("gi_sources.server.SourceStore", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    make_app(port, path, {}, auto=False)
            with make_app(port, path, {}, auto=False) as app:
                self.assertEqual(app.server_port, port)


if __name__ == "__main__":
    unittest.main()
