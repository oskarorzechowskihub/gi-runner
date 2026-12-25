"""Lokalny serwer ma pomieścić falę 16 połączeń przed pierwszym accept()."""
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from gi_sources.server import make_app


class Burst(unittest.TestCase):
    def test_listen_backlog_for_sixteen_readers(self):
        listen = socket.socket.listen
        sizes = []

        def observe(sock, size):
            sizes.append(size)
            return listen(sock, size)

        with tempfile.TemporaryDirectory() as folder, patch.object(socket.socket, "listen", observe):
            with make_app(0, Path(folder) / "empty.db", {}, auto=False):
                self.assertGreaterEqual(sizes[-1], 16)
