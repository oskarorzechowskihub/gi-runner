"""GI-182: host z kilkoma adresami, z których jeden milczy. Bez sieci.
python -m unittest tests.test_v51_r52_gi182_adresy_20261226 -v

23–26 XII 2026 wykaz prac Rady Ministrów dał dwanaście przebiegów po trzy TIMEOUT (45, 65 i 65 s) bez żadnej odpowiedzi. Tak wygląda
serwer, który milczy, ale tak samo wyglądał błąd GI: pierwszy adres hosta dostawał cały czas próby, więc gdy tylko on milczał, następnego
nikt nie pytał, w żadnej z trzech prób. Test nie rozstrzyga, co było przyczyną; usuwa drugą możliwość.
"""
import contextlib
import errno
import socket
import ssl
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from gi_sources import transport  # noqa: E402
from gi_sources.transport import HttpClient, TransportError  # noqa: E402

PAGE = 'https://www.example.gov.pl/wykaz'
FIRST, SECOND, THIRD = '93.184.216.34', '93.184.216.35', '93.184.216.36'


class Host:
    """Atrapa gniazda, TLS i zegara. `behaviour`: adres → 'dead' (nie odbiera połączeń), 'mute' (odbiera, ale milczy w TLS), 'refused',
    'badcert', 'reset' (zrywa TLS), liczba sekund, po których odpowiada, albo para (połączenie, TLS)."""

    def __init__(self, behaviour):
        self.behaviour, self.now, self.asked, self.closed = behaviour, 1000.0, [], []

    def clock(self):
        return self.now

    def wait(self, sock, seconds):
        if sock.timeout is not None and seconds > sock.timeout:
            self.now += sock.timeout
            raise TimeoutError('timed out')
        self.now += seconds

    def answers(self, mute):
        """Po połączeniu: `silent` nie przysyła nagłówków, `cut` urywa treść."""
        how = self.behaviour[self.asked[-1]]
        if isinstance(how, tuple) and how[1] == mute:
            self.wait(self.sock, float('inf'))


class Sock:
    def __init__(self, host):
        self.host, self.timeout, self.address = host, None, None
        host.sock = self

    def settimeout(self, seconds):
        self.timeout = seconds

    def connect(self, sockaddr):
        self.address = sockaddr[0]
        self.host.asked.append(self.address)
        how = self.host.behaviour[self.address]
        if how == 'unreachable':
            raise OSError(errno.ENETUNREACH, 'Network is unreachable')
        if how == 'refused':
            raise ConnectionRefusedError('odmowa')
        how = how[0] if isinstance(how, tuple) else how
        self.host.wait(self, float('inf') if how == 'dead' else how if isinstance(how, (int, float)) else 0.05)

    def close(self):
        self.host.closed.append(self.address)


class Tls:
    minimum_version = None

    def __init__(self, host):
        self.host = host

    def wrap_socket(self, sock, server_hostname):
        how = self.host.behaviour[sock.address]
        how = how[1] if isinstance(how, tuple) else how
        if how == 'mute':
            self.host.wait(sock, float('inf'))
        if how == 'badcert':
            raise ssl.SSLCertVerificationError('zły certyfikat')
        if how == 'reset':
            raise ConnectionResetError('zerwane')
        return sock


@contextlib.contextmanager
def broken(where, attempts=3):
    """GI-196: prawdziwy https_sender łączy się z gniazdem na tym komputerze, które zrywa połączenie w miejscu `where`: 'connect' (nikt
    nie słucha), 'tls' (prawdziwy ssl, zerwany po powitaniu), 'response' (po zapytaniu), 'body' (w połowie treści). Daje listę połączeń."""
    server, served = socket.create_server(('127.0.0.1', 0)), []

    def serve():
        for _ in range(attempts):
            peer, _address = server.accept()
            with peer:
                heard = peer.recv(65536)
                while where != 'tls' and not heard.endswith(b'\r\n\r\n'):
                    heard += peer.recv(65536)
                if where == 'body':
                    peer.sendall(b'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n40\r\ntajna tresc')
                served.append(where)
    thread = threading.Thread(target=serve, daemon=True)
    plain = mock.Mock(wrap_socket=lambda sock, server_hostname: sock)           # za TLS: zwykłe gniazdo zamiast szyfrowanego
    address = server.getsockname()
    if where == 'connect':
        server.close()
    else:
        thread.start()
    with mock.patch.object(transport, '_resolve_public', lambda *a, **k: [(socket.AF_INET, address)]), \
            contextlib.nullcontext() if where in ('connect', 'tls') else mock.patch.object(transport.ssl, 'create_default_context', lambda: plain):
        yield served
    if where != 'connect':
        thread.join(5)
        server.close()


class Reply:
    status = 200

    def getheaders(self):
        return []


class Addresses(unittest.TestCase):
    def get(self, behaviour, limit=45.0, attempts=3, dns=None):
        """(wynik, próby). Wynik: 'OK' albo kod błędu."""
        self.host, tries = Host(behaviour), []
        client = HttpClient(allowed_hosts=['www.example.gov.pl'], timeout_seconds=limit, max_attempts=attempts, monotonic=self.host.clock,
                            sleeper=lambda seconds: None, minimum_interval_seconds=0, observer=tries.append)
        def lookup(*args, **kwargs):
            addresses = behaviour if dns is None else next(dns)
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', (address, 443)) for address in addresses]

        with mock.patch.object(transport.time, 'monotonic', self.host.clock), \
                mock.patch.object(transport.socket, 'socket', lambda *a: Sock(self.host)), \
                mock.patch.object(transport, '_getaddrinfo_bounded', lookup), \
                mock.patch.object(transport.ssl, 'create_default_context', lambda: Tls(self.host)), \
                mock.patch.object(transport._PinnedConnection, 'request', lambda conn, *a, **k: conn.connect()), \
                mock.patch.object(transport._PinnedConnection, 'getresponse', lambda conn: self.host.answers('silent') or Reply()), \
                mock.patch.object(transport, '_read_capped', lambda *a, **k: self.host.answers('cut') or b'dane'):
            try:
                return client.get(PAGE).body.decode().replace('dane', 'OK'), tries
            except TransportError as error:
                self.phase = error.phase
                return error.code, tries

    def test_a_dead_first_address_does_not_hide_the_second(self):
        for how in ('dead', 'mute', 'refused'):
            with self.subTest(how=how):
                result, tries = self.get({FIRST: how, SECOND: 0.05})
                self.assertEqual((result, [t.outcome for t in tries]), ('OK', ['HTTP_200']))
                self.assertEqual(self.host.asked, [FIRST, SECOND])
                self.assertIn(FIRST, self.host.closed)                        # gniazdo milczącego adresu jest zamknięte

    def test_all_addresses_silent_is_still_a_timeout_within_the_limit(self):
        result, tries = self.get({FIRST: 'dead', SECOND: 'mute', THIRD: 'dead'})
        self.assertEqual((result, [t.outcome for t in tries]), ('TIMEOUT', ['TIMEOUT'] * 3))
        self.assertEqual([t.elapsed_ms for t in tries], [45000, 65000, 65000])      # twarda granica próby bez zmian (GI-034)
        self.assertEqual(self.host.asked, [FIRST, SECOND, THIRD] * 3)

    def test_a_single_address_keeps_the_whole_limit(self):
        self.assertEqual(self.get({FIRST: 44})[0], 'OK')
        self.assertEqual([t.elapsed_ms for t in self.get({FIRST: 'dead'})[1]], [45000, 65000, 65000])

    def test_a_slow_connection_and_a_mute_tls_share_one_limit(self):
        """Dotąd każde z nich miało cały limit osobno: 40 s połączenia i 45 s ciszy w TLS dawało próbę o długości 85 s przy granicy 45 s."""
        self.assertEqual([t.elapsed_ms for t in self.get({FIRST: (40, 'mute')}, attempts=1)[1]], [45000])

    def test_a_timeout_says_where_it_stopped(self):
        """GI-183: sam kod TIMEOUT nie mówił, czy połączenia nie ma, czy serwer je przyjął i milczy."""
        for behaviour, phase in ((('dead', None), 'connect'), ((0.05, 'mute'), 'tls'), ((0.05, 'silent'), 'response'), ((0.05, 'cut'), 'body')):
            with self.subTest(phase=phase):
                result, tries = self.get({FIRST: behaviour})
                self.assertEqual((result, self.phase, [t.elapsed_ms for t in tries]), ('TIMEOUT', phase, [45000, 65000, 65000]))

    def test_a_broken_connection_says_where_it_broke(self):
        """GI-196: NETWORK_UNAVAILABLE nie mówiło, czy połączenia nie ma, czy serwer je przyjął i zerwał. Liczba prób i wynik bez zmian."""
        for where in ('connect', 'tls', 'response', 'body'):
            with self.subTest(where=where), broken(where) as served:
                tries = []
                client = HttpClient(allowed_hosts=['www.example.gov.pl'], timeout_seconds=5, max_attempts=3, sleeper=lambda seconds: None,
                                    minimum_interval_seconds=0, observer=tries.append)
                with self.assertRaises(TransportError) as caught:
                    client.get(PAGE)
                self.assertEqual((caught.exception.code, caught.exception.phase, caught.exception.attempts), ('NETWORK_UNAVAILABLE', where, 3))
                self.assertEqual([(t.outcome, t.status, t.byte_length) for t in tries], [('NETWORK_UNAVAILABLE', None, 0)] * 3)
            self.assertEqual(len(served), 0 if where == 'connect' else 3)

    def test_a_silent_address_before_a_refusing_one(self):
        """GI-197: pierwsza odmowa jak w cyklu 52072932123. Kolejne próby dają milczącemu adresowi resztę czasu."""
        for first, phase in (('dead', 'connect'), ('mute', 'tls')):
            with self.subTest(first=first):
                result, tries = self.get({FIRST: first, SECOND: 'refused'}, attempts=1)
                self.assertEqual((result, self.phase, [t.elapsed_ms for t in tries]), ('NETWORK_UNAVAILABLE', 'connect', [22500]))
                result, tries = self.get({FIRST: first, SECOND: 'refused'})
                self.assertEqual((result, self.phase, [t.elapsed_ms for t in tries]), ('TIMEOUT', phase, [22500, 45000, 65000]))

    def test_a_slow_address_before_a_fast_failure_can_answer_on_retry(self):
        """GI-197: adres potrzebujący ponad połowy limitu nie mógł odpowiedzieć w żadnej z trzech prób."""
        for failure in ('refused', 'unreachable'):
            for seconds in (30, 44):
                with self.subTest(failure=failure, seconds=seconds):
                    result, tries = self.get({FIRST: seconds, SECOND: failure})
                    self.assertEqual((result, [t.outcome for t in tries]), ('OK', ['NETWORK_UNAVAILABLE', 'HTTP_200']))
                    self.assertEqual([t.elapsed_ms for t in tries], [22500, seconds * 1000])
                    self.assertEqual(self.host.asked, [FIRST, SECOND, SECOND, FIRST])

    def test_retry_uses_only_fresh_validated_addresses(self):
        behaviour = {FIRST: 30, SECOND: 'refused', THIRD: 1}
        self.assertEqual(self.get(behaviour, dns=iter([[FIRST, SECOND], [THIRD]]))[0], 'OK')
        self.assertEqual(self.host.asked, [FIRST, SECOND, THIRD])
        self.assertEqual(self.get(behaviour, dns=iter([[FIRST, SECOND], [SECOND, '127.0.0.1']]))[0], 'ADDRESS_NOT_PUBLIC')
        self.assertEqual(self.host.asked, [FIRST, SECOND])

    def test_bad_certificate_after_a_slow_connect_still_stops_the_retry(self):
        result, tries = self.get({FIRST: (30, 'badcert'), SECOND: 'refused'})
        self.assertEqual((result, len(tries)), ('TLS_VERIFICATION_FAILED', 2))
        self.assertEqual(self.host.asked, [FIRST, SECOND, SECOND, FIRST])

    def test_many_addresses_leave_a_slow_one_enough_time(self):
        many = {'93.184.216.%d' % n: 9 for n in range(1, 21)}                 # 45 s / 20 adresów = 2,25 s: za mało dla wolnego łącza
        self.assertEqual(self.get(many, attempts=1)[0], 'OK')
        self.assertEqual(len(self.host.asked), 1)

    def test_a_bad_certificate_is_not_passed_over(self):
        """Odmowa bezpieczeństwa nie szuka „lepszego” adresu, a zerwane TLS jest ponawiane jak dotąd."""
        self.assertEqual(self.get({FIRST: 'badcert', SECOND: 0.05})[0], 'TLS_VERIFICATION_FAILED')
        self.assertEqual((self.host.asked, self.phase), ([FIRST], None))
        self.assertEqual(self.get({FIRST: 'reset', SECOND: 0.05}, attempts=1)[0], 'NETWORK_UNAVAILABLE')


if __name__ == '__main__':
    unittest.main()
