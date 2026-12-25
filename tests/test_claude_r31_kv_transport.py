"""R31-A: macierz transportu KV na prawdziwym http.client przez pętlę zwrotną (bez sieci, bez atrap wyjątków).

Każdy przypadek: skryptowana sekwencja odpowiedzi serwera na kolejne połączenia. Sprawdzane: wynik, liczba żądań
(ponowienia ograniczone), brak sukcesu z niepełnej treści, termin. Emulator zapisu warunkowego odtwarza kontrakt
gi-store z runner/kv.py: PUT z If-Generation = 204 przy zgodnej generacji meta, 409 przy niezgodnej.
"""
import json
import socket
import threading
import unittest
import urllib.request
from unittest import mock

from runner import kv as kvmod
from runner.kv import KV, Conflict, KVError, KVTimeout


def _response(status, body=b'', headers=()):
    head = [f'HTTP/1.1 {status} X', f'Content-Length: {len(body)}', 'Connection: close', *headers]
    return ('\r\n'.join(head) + '\r\n\r\n').encode() + body


def _read_request(conn):
    data = b''
    while b'\r\n\r\n' not in data:
        chunk = conn.recv(65536)
        if not chunk:
            return None, {}, b''
        data += chunk
    head, _, body = data.partition(b'\r\n\r\n')
    lines = head.decode('latin-1').split('\r\n')
    headers = {k.strip().lower(): v.strip() for k, v in (line.split(':', 1) for line in lines[1:] if ':' in line)}
    length = int(headers.get('content-length', '0'))
    while len(body) < length:
        body += conn.recv(65536)
    return lines[0], headers, body


class Server:
    """script: lista funkcji (conn, request_line, headers, body, store) wywoływanych dla kolejnych połączeń;
    ostatnia powtarza się. store: emulowany magazyn gi-store (klucz → bajty)."""

    def __init__(self, script, store=None):
        self.script, self.requests, self.store = list(script), [], dict(store or {})
        self.lock, self.closing = threading.Lock(), False
        self.sock = socket.socket()
        self.sock.bind(('127.0.0.1', 0))
        self.sock.listen(16)
        self.url = f'http://127.0.0.1:{self.sock.getsockname()[1]}'
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        while True:
            conn, _ = self.sock.accept()
            if self.closing:
                return conn.close()
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()   # każde połączenie osobno

    def _handle(self, conn):
        with conn:
            line, headers, body = _read_request(conn)
            if line is None:
                return
            with self.lock:
                self.requests.append(line.split(' ')[0])
                step = self.script[min(len(self.requests) - 1, len(self.script) - 1)]
            try:
                step(conn, line, headers, body, self.store)
            except OSError:
                pass

    def close(self):
        """Najpierw koniec wątku, potem gniazdo. Samo zamknięcie zostawiało spóźnione accept(), które trafiało w ten sam numer
        deskryptora, czyli w serwer następnego testu, i odbierało mu połączenie."""
        self.closing = True
        socket.create_connection(self.sock.getsockname()).close()
        self.thread.join()
        self.sock.close()


def send(raw):
    return lambda conn, *_: conn.sendall(raw)


def drop(conn, *_):          # połączenie zamknięte bez żadnej odpowiedzi
    return None


def gi_store(conn, line, headers, body, store, respond=True):
    """Kontrakt gi-store: GET → 200/404; PUT z If-Generation → 409, gdy generacja bieżącej meta się różni."""
    method, path = line.split(' ')[:2]
    key = path.split('/v/', 1)[1]
    if method == 'GET':
        raw = _response(200, store[key]) if key in store else _response(404)
    else:
        want = headers.get('if-generation')
        current = json.loads(store.get(key, b'{}')).get('generation', 0) if want is not None else None
        if want is not None and str(current) != want:
            raw = _response(409)
        else:
            store[key] = body
            raw = _response(204)
    if respond:
        conn.sendall(raw)


def gi_store_lost_reply(conn, line, headers, body, store):
    """Zapis wykonany, odpowiedź utracona (zerwanie po stronie sieci)."""
    gi_store(conn, line, headers, body, store, respond=False)


def client(server, **kw):
    return KV(server.url, 'fixture', sleep=lambda _s: None,
              opener=urllib.request.build_opener(urllib.request.ProxyHandler({})).open, **kw)


CHUNKED_CUT = (b'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n'
               b'5\r\nhel')
OK = _response(200, b'hello')


class TransportMatrix(unittest.TestCase):
    def run_get(self, script, **kw):
        server = Server(script)
        self.addCleanup(server.close)
        return server, client(server, **kw)

    def test_full_body(self):
        server, kv = self.run_get([send(OK)])
        self.assertEqual(kv.get('k'), b'hello')
        self.assertEqual(len(server.requests), 1)

    def test_chunked_truncated_then_full_is_retried(self):
        server, kv = self.run_get([send(CHUNKED_CUT), send(OK)])
        self.assertEqual(kv.get('k'), b'hello')
        self.assertEqual(len(server.requests), 2)

    def test_connection_closed_without_reply_then_full(self):
        server, kv = self.run_get([drop, send(OK)])
        self.assertEqual(kv.get('k'), b'hello')
        self.assertEqual(len(server.requests), 2)

    def test_malformed_status_line_then_full(self):
        server, kv = self.run_get([send(b'GARBAGE\r\n\r\n'), send(OK)])
        self.assertEqual(kv.get('k'), b'hello')
        self.assertEqual(len(server.requests), 2)

    def test_stall_mid_body_times_out_then_full(self):
        head = b'HTTP/1.1 200 OK\r\nContent-Length: 5\r\nConnection: close\r\n\r\nhe'
        gave_up = threading.Event()

        def stall(conn, *_):                 # część treści, potem cisza, aż klient sam zrezygnuje
            conn.sendall(head)
            conn.settimeout(10)
            try:
                conn.recv(1)
            except ConnectionError:
                pass
            gave_up.set()

        with mock.patch.object(kvmod, 'ATTEMPT_TIMEOUT', 0.5):
            server, kv = self.run_get([stall, send(OK)])
            kv.sleep = lambda _s: setattr(kvmod, 'ATTEMPT_TIMEOUT', 300)     # krótki limit tylko dla próby, która utknęła
            self.assertEqual(kv.get('k'), b'hello')
        self.assertTrue(gave_up.wait(10))
        self.assertEqual(len(server.requests), 2)

    def test_429_with_retry_after_then_full(self):
        server, kv = self.run_get([send(_response(429, headers=['Retry-After: 0'])), send(OK)])
        self.assertEqual(kv.get('k'), b'hello')
        self.assertEqual(len(server.requests), 2)

    def test_persistent_503_is_bounded_and_typed(self):
        server, kv = self.run_get([send(_response(503))])
        with self.assertRaises(KVError) as caught:
            kv.get('k')
        self.assertEqual(caught.exception.http_status, 503)
        self.assertEqual(len(server.requests), kvmod.ATTEMPTS)

    def test_persistent_reset_is_bounded_and_typed(self):
        server, kv = self.run_get([drop])
        with self.assertRaises(KVError):
            kv.get('k')
        self.assertEqual(len(server.requests), kvmod.ATTEMPTS)

    def test_declared_size_over_limit_refused_without_retry(self):
        raw = b'HTTP/1.1 200 OK\r\nContent-Length: %d\r\nConnection: close\r\n\r\nx' % (kvmod.VALUE_READ_LIMIT + 1)
        server, kv = self.run_get([send(raw)])
        with self.assertRaises(KVError):
            kv.get('k')
        self.assertEqual(len(server.requests), 1)

    def test_deadline_bounds_attempts_and_wait(self):
        clock, sleeps = [1000.0], []

        def drop_near_the_deadline(conn, *_):
            clock[0] += 96                            # do terminu zostają 4 s

        server, kv = self.run_get([drop_near_the_deadline], deadline=1100.0, monotonic=lambda: clock[0])
        kv.sleep = sleeps.append
        with self.assertRaises(KVTimeout):
            kv.get('k')
        self.assertEqual((server.requests, sleeps), (['GET'], []))     # czekanie 5 s się nie mieści: bez snu i bez kolejnej próby


class ConditionalWrite(unittest.TestCase):
    META = 'gi/meta.json'

    def setUp(self):
        self.old = json.dumps({'generation': 7}).encode()
        self.new = json.dumps({'generation': 8, 'run': 'r1'}).encode()

    def test_lost_reply_of_applied_conditional_write_is_success_after_readback(self):
        server = Server([gi_store_lost_reply, gi_store], {self.META: self.old})
        self.addCleanup(server.close)
        client(server).put(self.META, self.new, if_generation=7)
        self.assertEqual(server.store[self.META], self.new)
        self.assertEqual(server.requests, ['PUT', 'PUT', 'GET'])

    def test_real_conflict_still_raises(self):
        other = json.dumps({'generation': 8, 'run': 'other'}).encode()
        server = Server([gi_store], {self.META: other})
        self.addCleanup(server.close)
        with self.assertRaises(Conflict):
            client(server).put(self.META, self.new, if_generation=7)
        self.assertEqual(server.store[self.META], other)
        self.assertEqual(server.requests, ['PUT', 'GET'])

    def test_lost_reply_then_other_writer_raises_conflict(self):
        other = json.dumps({'generation': 9, 'run': 'other'}).encode()

        def lost_then_other(conn, line, headers, body, store):
            gi_store_lost_reply(conn, line, headers, body, store)
            store[self.META] = other            # inny zapisujący zdążył przed ponowieniem
        server = Server([lost_then_other, gi_store], {self.META: self.old})
        self.addCleanup(server.close)
        with self.assertRaises(Conflict):
            client(server).put(self.META, self.new, if_generation=7)
        self.assertEqual(server.store[self.META], other)

    def test_lost_reply_and_failed_readback_stays_conflict(self):
        # Odczyt zwrotny nie dowodzi zatwierdzenia (trwałe 503) → zachowanie sprzed poprawki: Conflict, nie sukces.
        server = Server([gi_store_lost_reply, gi_store, send(_response(503))], {self.META: self.old})
        self.addCleanup(server.close)
        with self.assertRaises(Conflict):
            client(server).put(self.META, self.new, if_generation=7)
        self.assertEqual(server.requests, ['PUT', 'PUT'] + ['GET'] * kvmod.ATTEMPTS)

    def test_unconditional_write_lost_reply_is_idempotent(self):
        server = Server([gi_store_lost_reply, gi_store], {})
        self.addCleanup(server.close)
        client(server).put('gi/db/A/0.xz', b'part')
        self.assertEqual(server.store['gi/db/A/0.xz'], b'part')
        self.assertEqual(server.requests, ['PUT', 'PUT'])


if __name__ == '__main__':
    unittest.main()
