"""R30: ucięta odpowiedź GET (Content-Length) to błąd transportu jak zerwane połączenie — ponawiana w terminie.

Prawdziwy http.client przez pętlę zwrotną, nie atrapa: HTTPResponse.read1 przy zamkniętym gnieździe przed końcem
Content-Length zwraca b'' (nie zgłasza IncompleteRead), więc atrapa rzucająca IncompleteRead nie odtwarza tej ścieżki.
"""
import socket
import threading
import unittest
import urllib.request

from runner.kv import KV, KVError


class _Server:
    """Każde połączenie dostaje kolejną surową odpowiedź z listy, potem gniazdo jest zamykane."""

    def __init__(self, replies):
        self.replies, self.requests, self.closing = list(replies), 0, False
        self.sock = socket.socket()
        self.sock.bind(('127.0.0.1', 0))
        self.sock.listen(8)
        self.url = f'http://127.0.0.1:{self.sock.getsockname()[1]}'
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        while True:
            conn, _ = self.sock.accept()
            with conn:
                if self.closing:
                    return
                conn.recv(65536)
                reply = self.replies[min(self.requests, len(self.replies) - 1)]
                self.requests += 1
                conn.sendall(reply)

    def close(self):
        """Najpierw koniec wątku, potem gniazdo: spóźnione accept() odbierało połączenie serwerowi następnego testu."""
        self.closing = True
        socket.create_connection(self.sock.getsockname()).close()
        self.thread.join()
        self.sock.close()


def _client(server):
    # bez pośrednika z otoczenia: żądanie idzie wprost na pętlę zwrotną
    return KV(server.url, 'fixture', sleep=lambda _s: None,
              opener=urllib.request.build_opener(urllib.request.ProxyHandler({})).open)


TRUNCATED = b'HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n' + b'x' * 50
COMPLETE = b'HTTP/1.1 200 OK\r\nContent-Length: 5\r\nConnection: close\r\n\r\nhello'


class TruncatedGet(unittest.TestCase):
    def test_truncated_body_is_retried_like_a_reset_connection(self):
        server = _Server([TRUNCATED, COMPLETE])
        self.addCleanup(server.close)
        self.assertEqual(_client(server).get('gi/meta.json'), b'hello')
        self.assertEqual(server.requests, 2)

    def test_truncated_on_every_attempt_is_a_typed_error_after_the_attempt_budget(self):
        server = _Server([TRUNCATED])
        self.addCleanup(server.close)
        with self.assertRaises(KVError) as caught:
            _client(server).get('gi/meta.json')
        self.assertIn('IncompleteRead', str(caught.exception))
        self.assertEqual(server.requests, 4)


if __name__ == '__main__':
    unittest.main()
