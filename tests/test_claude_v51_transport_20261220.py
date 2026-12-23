"""V51 GI-020…022 (runner/kv.py), GI-028…035 i GI-047…049 (gi_sources/transport.py, runner.py). Bez sieci zewnętrznej:
atrapy nadawcy, strumienia i resolvera, kontrolowany zegar, dwa lokalne serwery HTTP na 127.0.0.1 z tokenem testowym.
python -m unittest tests.test_claude_v51_transport_20261220 -v"""
import email.message, email.utils, gzip, http.server, importlib.util, io, sys, threading, time, unittest, urllib.error
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from gi_sources import transport  # noqa: E402
from gi_sources.adapter import Limits  # noqa: E402
from gi_sources.runner import run_source, worst_run_seconds  # noqa: E402
from gi_sources.store import SourceStore  # noqa: E402
from gi_sources.transport import HttpClient, RequestBudget, TransportError, WireResponse  # noqa: E402
from runner import kv as kvmod  # noqa: E402

TOKEN = 'token-testowy-nie-sekret'


class Clock:
    def __init__(self, t=1000.0):
        self.t = t
        self.sleeps = []

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.sleeps.append(s)
        self.t += s


def http_error(code, headers=None):
    msg = email.message.Message()
    for k, v in (headers or {}).items():
        msg[k] = v
    return urllib.error.HTTPError('https://kv.invalid/v/x', code, 'x', msg, io.BytesIO(b''))


class Reply:
    def __init__(self, status=200, body=b'ok'):
        self.status, self.body = status, body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self, size=-1):
        if size < 0: size = len(self.body)
        part, self.body = self.body[:size], self.body[size:]
        return part




class KvDeadline(unittest.TestCase):
    """GI-020: jeden termin dla wszystkich prób KV; bez czekania 300 s i bez snu ponad termin."""

    def test_slow_first_answer_and_retry_stop_at_the_deadline(self):
        clock, timeouts = Clock(), []

        def opener(req, timeout):
            timeouts.append(timeout)
            clock.t += timeout            # odpowiedź przychodzi dopiero po pełnym limicie próby
            raise http_error(503)
        kv = kvmod.KV('https://kv.invalid', TOKEN, deadline=clock.t + 30, monotonic=clock, sleep=clock.sleep, opener=opener)
        with self.assertRaises(kvmod.KVTimeout):
            kv.get('gi/meta.json')
        self.assertEqual(timeouts, [30])                    # min(300, reszta), nie 300
        self.assertLessEqual(clock.t, 1000 + 30)
        self.assertEqual(clock.sleeps, [])                   # po terminie bez snu

    def test_retry_waits_only_while_it_fits(self):
        clock, calls = Clock(), []

        def opener(req, timeout):
            calls.append(timeout)
            clock.t += 1
            if len(calls) < 3:
                raise http_error(502)
            return Reply(200, b'dane')
        kv = kvmod.KV('https://kv.invalid', TOKEN, deadline=clock.t + 60, monotonic=clock, sleep=clock.sleep, opener=opener)
        self.assertEqual(kv.get('k'), b'dane')
        self.assertEqual(clock.sleeps, [5.0, 10.0])
        kv2 = kvmod.KV('https://kv.invalid', TOKEN, deadline=clock.t + 4, monotonic=clock, sleep=clock.sleep,
                       opener=lambda req, timeout: (_ for _ in ()).throw(http_error(502)))
        with self.assertRaises(kvmod.KVTimeout):           # czekanie 5 s nie mieści się w 4 s terminu
            kv2.get('k')

    def test_no_deadline_keeps_the_former_behaviour(self):
        clock = Clock()
        kv = kvmod.KV('https://kv.invalid', TOKEN, monotonic=clock, sleep=clock.sleep,
                      opener=lambda req, timeout: (_ for _ in ()).throw(http_error(500)))
        with self.assertRaises(kvmod.KVError) as e:
            kv.get('k')
        self.assertEqual(e.exception.http_status, 500)
        self.assertEqual(clock.sleeps, [5.0, 10.0, 15.0])
        self.assertNotIsInstance(e.exception, SystemExit)    # GI-026: biblioteka nie kończy procesu; robi to granica CLI


class KvRateLimit(unittest.TestCase):
    """GI-021: 429 z Retry-After — ograniczone ponowienia w granicach terminu, nigdy cichy sukces."""

    def run_with(self, retry_after, then=200, deadline=600):
        clock, seen = Clock(), []

        def opener(req, timeout):
            seen.append(clock.t)
            if len(seen) == 1 or then == 429:
                raise http_error(429, {'Retry-After': retry_after} if retry_after is not None else {})
            return Reply(200, b'x')
        kv = kvmod.KV('https://kv.invalid', TOKEN, deadline=clock.t + deadline, monotonic=clock, sleep=clock.sleep,
                      opener=opener, clock=lambda: 1_800_000_000.0)
        return kv, clock, seen

    def test_retry_after_values(self):
        for value, expected in (('0', 0.0), ('10', 10.0), (None, 5.0), ('abc', 5.0), ('-5', 5.0), ('١٠', 5.0),
                                (email.utils.formatdate(1_800_000_000 + 20, usegmt=True), 20.0)):
            with self.subTest(value=value):
                kv, clock, seen = self.run_with(value)
                self.assertEqual(kv.get('k'), b'x')
                self.assertEqual(clock.sleeps, [expected])

    def test_huge_retry_after_is_a_typed_limit_without_sleeping(self):
        for value in ('86400', '999999999', email.utils.formatdate(1_800_000_000 + 3600, usegmt=True)):
            with self.subTest(value=value):
                kv, clock, seen = self.run_with(value)
                with self.assertRaises(kvmod.KVRateLimited):
                    kv.get('k')
                self.assertEqual((clock.sleeps, len(seen)), ([], 1))

    def test_persistent_429_fails_after_bounded_attempts(self):
        kv, clock, seen = self.run_with('1', then=429)
        with self.assertRaises(kvmod.KVRateLimited) as e:
            kv.put('k', b'v')
        self.assertEqual((len(seen), e.exception.http_status), (kvmod.ATTEMPTS, 429))

    def test_retry_after_beyond_the_deadline_does_not_sleep(self):
        kv, clock, seen = self.run_with('30', deadline=20)
        with self.assertRaises(kvmod.KVTimeout):
            kv.get('k')
        self.assertEqual(clock.sleeps, [])


class _Origin(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        self.server.seen.append((self.path, self.headers.get('Authorization')))
        target = self.server.redirect_to
        if target and self.path.startswith('/v/'):
            self.send_response(302)
            self.send_header('Location', target + self.path)
            self.end_headers()
            return
        body = b'wartosc'
        self.send_response(200)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def origin(redirect_to=None):
    srv = http.server.HTTPServer(('127.0.0.1', 0), _Origin)
    srv.seen, srv.redirect_to = [], redirect_to
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f'http://127.0.0.1:{srv.server_port}'


class KvRedirects(unittest.TestCase):
    """GI-022: token testowy nie wychodzi poza dopuszczony adres; przekierowanie = odmowa."""

    def setUp(self):
        self.b, self.b_url = origin()
        self.a, self.a_url = origin(redirect_to=self.b_url)
        self.ok, self.ok_url = origin()

    def tearDown(self):
        for s in (self.a, self.b, self.ok):
            s.shutdown(); s.server_close()

    def test_legal_origin_works(self):
        self.assertEqual(kvmod.KV(self.ok_url, TOKEN).get('gi/meta.json'), b'wartosc')
        self.assertEqual(self.ok.seen, [('/v/gi/meta.json', f'Bearer {TOKEN}')])

    def test_redirect_to_another_origin_is_refused_and_the_token_stays(self):
        with self.assertRaises(kvmod.KVRedirectRefused):
            kvmod.KV(self.a_url, TOKEN).get('gi/meta.json')
        self.assertEqual(self.b.seen, [])

    def test_plain_http_to_a_remote_host_is_refused(self):
        with self.assertRaises(kvmod.KVError):
            kvmod.KV('http://kv.example.org', TOKEN)

    def test_24h_check_does_not_carry_the_token_over_a_redirect(self):
        spec = importlib.util.spec_from_file_location('c24', ROOT / 'tools' / 'Check-GiRunner24h.py')
        c24 = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(c24)
        self.assertEqual(c24.request(self.a_url + '/v/gi/meta.json', TOKEN), b'wartosc')
        self.assertEqual(self.a.seen[0][1], f'Bearer {TOKEN}')
        self.assertEqual(self.b.seen, [('/v/gi/meta.json', None)])


class Markup(unittest.TestCase):
    """GI-028: strona HTML po dowolnie długim (w granicach limitu odpowiedzi) prefiksie BOM + białych znaków."""

    def test_prefix_lengths(self):
        for n in (0, 64, 65, 4096):
            for bom in (b'', b'\xef\xbb\xbf'):
                with self.subTest(n=n, bom=bool(bom)):
                    self.assertTrue(transport.is_markup(bom + b' ' * n + b'<html>blokada</html>'))
                    body = bom + b'\n' * n + b'{"a": 1}'
                    self.assertFalse(transport.is_markup(body))
                    self.assertEqual(transport.decode_json(body), {'a': 1})

    def test_get_json_reports_markup_not_malformed(self):
        client = HttpClient(allowed_hosts=['api.example.gov.pl'], sleeper=lambda s: None, minimum_interval_seconds=0,
                            sender=lambda u, h, t, m: WireResponse(200, {}, b' ' * 100 + b'<html>x</html>'))
        with self.assertRaises(TransportError) as e:
            client.get_json('https://api.example.gov.pl/x')
        self.assertEqual(e.exception.code, 'MARKUP_INSTEAD_OF_JSON')


class StrictJson(unittest.TestCase):
    """GI-029/030: liczby nieskończone i powtórzone nazwy w jednym obiekcie = MALFORMED_RESPONSE."""

    def bad(self, text):
        with self.assertRaises(TransportError) as e:
            transport.decode_json(text.encode())
        self.assertEqual(e.exception.code, 'MALFORMED_RESPONSE')

    def test_nonfinite_everywhere(self):
        for value in ('NaN', 'Infinity', '-Infinity', '1e309', '-1e309', '1E400'):
            with self.subTest(value=value):
                self.bad('{"a": %s}' % value)
                self.bad('[1, %s]' % value)
                self.bad('{"a": {"b": [%s]}}' % value)

    def test_finite_numbers_unchanged(self):
        doc = transport.decode_json(b'{"a": 1e308, "b": 5e-324, "c": 0.1, "d": 12345678901234567890, "e": -0.0}')
        self.assertEqual(doc, {'a': 1e308, 'b': 5e-324, 'c': 0.1, 'd': 12345678901234567890, 'e': -0.0})

    def test_duplicates(self):
        self.bad('{"a": 1, "a": 1}')
        self.bad('{"a": 1, "a": 2}')
        self.bad('{"x": {"a": 1, "a": 2}}')
        self.bad('[{"a": 1}, {"b": {"c": 1, "c": 1}}]')
        self.assertEqual(transport.decode_json(b'[{"a": 1}, {"a": 2}]'), [{'a': 1}, {'a': 2}])
        self.assertEqual(transport.decode_json(b'{"a": {"a": 1}}'), {'a': {'a': 1}})


class FakeResponse:
    def __init__(self, chunks, headers=None, clock=None, step=0.0):
        self.chunks, self.headers, self.clock, self.step = list(chunks), headers or {}, clock, step

    def getheader(self, name):
        return self.headers.get(name)

    def read(self, n):
        if self.clock is not None:
            self.clock.t += self.step
        return self.chunks.pop(0) if self.chunks else b''


class ContentLength(unittest.TestCase):
    """GI-031: Content-Length jako ograniczona liczba ASCII — bez ValueError z int()."""

    def read(self, value, body=b'abc'):
        return transport._read_capped(FakeResponse([body], {'Content-Length': value}), 100, time.monotonic() + 60)

    def test_values(self):
        cases = {'9' * 4301: 'RESPONSE_TOO_LARGE', '0' * 5000 + '3': None, '٣': 'INVALID_CONTENT_LENGTH',
                 '-1': 'INVALID_CONTENT_LENGTH', '3, 3': 'INVALID_CONTENT_LENGTH', '3,4': 'INVALID_CONTENT_LENGTH',
                 '101': 'RESPONSE_TOO_LARGE', '3': None, ' 3 ': None}
        for value, code in cases.items():
            with self.subTest(value=value[:12]):
                if code is None:
                    self.assertEqual(self.read(value), b'abc')
                else:
                    with self.assertRaises(TransportError) as e:
                        self.read(value)
                    self.assertEqual(e.exception.code, code)


class GzipMembers(unittest.TestCase):
    """GI-032: wszystkie człony gzip pod jednym limitem; uszkodzenie i śmieci = odmowa, nigdy samo „a”."""

    def read(self, data, limit=1000, chunk=7):
        chunks = [data[i:i + chunk] for i in range(0, len(data), chunk)]
        return transport._read_capped(FakeResponse(chunks, {'Content-Encoding': 'gzip'}), limit, time.monotonic() + 60)

    def code(self, data, **kw):
        with self.assertRaises(TransportError) as e:
            self.read(data, **kw)
        return e.exception.code

    def test_members(self):
        a, b = gzip.compress(b'a'), gzip.compress(b'b')
        for chunk in (1, 7, 1000):
            self.assertEqual(self.read(a + b, chunk=chunk), b'ab')
            self.assertEqual(self.read(gzip.compress(b'') + b, chunk=chunk), b'b')
            self.assertEqual(self.read(a + b + b'\0' * 9, chunk=chunk), b'ab')       # dopełnienie zerami jak gzip.decompress
        broken = bytearray(b)
        broken[-5] ^= 0xFF                                       # CRC/ISIZE drugiego członu
        self.assertEqual(self.code(a + bytes(broken)), 'MALFORMED_RESPONSE')
        self.assertEqual(self.code(a + b'smieci'), 'MALFORMED_RESPONSE')
        self.assertEqual(self.code(a + b[:-3]), 'MALFORMED_RESPONSE')            # ucięty drugi człon
        self.assertEqual(self.code(a + b'\0\0' + b), 'MALFORMED_RESPONSE')       # po dopełnieniu nie ma kolejnego członu

    def test_bomb_over_all_members_is_limited(self):
        bomb = gzip.compress(b'0' * 600) + gzip.compress(b'0' * 600)
        self.assertEqual(self.code(bomb, limit=1000), 'RESPONSE_TOO_LARGE')
        self.assertEqual(len(self.read(bomb, limit=1200)), 1200)


class ReadDeadline(unittest.TestCase):
    """GI-033: termin sprawdzany przed i po każdym odczycie, także po ostatnim fragmencie i EOF (warunek: now > deadline)."""

    def test_eof_after_the_deadline_is_a_timeout(self):
        clock = Clock()
        resp = FakeResponse([b'abc', b''], clock=clock, step=6.0)
        with self.assertRaises(TransportError) as e:
            transport._read_capped(resp, 100, clock.t + 10, monotonic=clock)
        self.assertEqual(e.exception.code, 'TIMEOUT')

    def test_last_fragment_exactly_at_the_deadline_is_accepted(self):
        clock = Clock()
        resp = FakeResponse([b'abc', b'def'], clock=clock, step=5.0)
        resp.chunks.append(b'')
        # odczyty o 1005, 1010 (ostatni fragment dokładnie w terminie), EOF w 1015 → po terminie
        with self.assertRaises(TransportError):
            transport._read_capped(resp, 100, clock.t + 10, monotonic=clock)
        clock = Clock()
        resp = FakeResponse([b'abc', b'def'], clock=clock, step=5.0)
        resp.step = 0.0
        self.assertEqual(transport._read_capped(resp, 100, clock.t + 10, monotonic=clock), b'abcdef')

    def test_socket_gets_at_most_the_time_left(self):
        clock, timeouts = Clock(), []

        class Sock:
            def settimeout(self, t):
                timeouts.append(t)
        transport._read_capped(FakeResponse([b'x'], clock=clock, step=4.0), 100, clock.t + 10, sock=Sock(),
                               read_timeout=20, monotonic=clock)
        self.assertEqual(timeouts, [10, 6])


class AttemptBound(unittest.TestCase):
    """GI-034: jedna twarda granica próby (DNS, połączenie, wszystkie przekierowania, treść) = limit próby, jak w
    worst_run_seconds; dawniej treść mogła trwać 4 × limit."""

    def test_https_sender_reads_within_one_timeout(self):
        seen = {}

        class Conn:
            sock = None

            def __init__(self, host, addresses, timeout, context, deadline=None):
                seen['deadline'] = deadline

            def request(self, *a, **k):
                pass

            def getresponse(self):
                return type('R', (), {'status': 200, 'getheaders': lambda self: []})()

            def close(self):
                pass

        def read(response, limit, deadline, **kw):
            seen['read_deadline'] = deadline
            return b''
        t0 = time.monotonic()
        with mock.patch.object(transport, '_resolve_public', return_value=[]), \
                mock.patch.object(transport, '_PinnedConnection', Conn), mock.patch.object(transport, '_read_capped', read):
            transport.https_sender('https://api.example.gov.pl/x', {}, 20.0, 100)
        self.assertLessEqual(t0 + 20.0, seen['read_deadline'])
        self.assertLessEqual(seen['read_deadline'], time.monotonic() + 20.0)     # liczona w trakcie wywołania, ile by ono nie trwało
        self.assertEqual(seen['deadline'], seen['read_deadline'])

    def test_redirect_hops_share_the_attempt_limit(self):
        clock, timeouts = Clock(), []

        def sender(url, headers, timeout, cap):
            timeouts.append(timeout)
            clock.t += 15
            return WireResponse(302, {'location': '/next'}, b'')
        client = HttpClient(allowed_hosts=['api.example.gov.pl'], sender=sender, sleeper=clock.sleep, monotonic=clock,
                            minimum_interval_seconds=0, max_attempts=1, timeout_seconds=20.0)
        with self.assertRaises(TransportError) as e:
            client.get('https://api.example.gov.pl/x')
        self.assertEqual(e.exception.code, 'TIMEOUT')
        self.assertEqual(timeouts, [20.0, 5.0])

    def test_worst_case_covers_timeouts_and_retry_after(self):
        limits = Limits(minimum_interval_seconds=1.0)
        for answer in ('timeout', '429'):
            with self.subTest(answer=answer):
                clock = Clock()

                def sender(url, headers, timeout, cap):
                    clock.t += timeout
                    if answer == 'timeout':
                        raise TimeoutError('wolne źródło')
                    return WireResponse(429, {'retry-after': '30'}, b'')
                client = HttpClient(allowed_hosts=['api.example.gov.pl'], sender=sender, sleeper=clock.sleep,
                                    monotonic=clock, timeout_seconds=limits.timeout_seconds, max_attempts=limits.max_attempts,
                                    minimum_interval_seconds=limits.minimum_interval_seconds)
                with self.assertRaises(TransportError):
                    client.get('https://api.example.gov.pl/x')
                self.assertLessEqual(clock.t - 1000, worst_run_seconds(limits) - limits.max_fetch_seconds)


class BoundedDns(unittest.TestCase):
    """GI-035 (R): getaddrinfo w ograniczonej liczbie wątków, czekanie najwyżej do końca limitu próby."""

    def test_blocked_resolver_returns_within_the_limit_and_slots_do_not_leak(self):
        release, looking = threading.Event(), threading.Semaphore(0)
        calls = []

        def stuck(*a, **k):
            calls.append(1)
            looking.release()
            release.wait(10)
            return [(2, 1, 6, '', ('93.184.216.34', 443))]
        for _ in range(transport.DNS_WORKERS):
            with self.assertRaises(TransportError) as e:       # czekanie bez limitu oddałoby po 10 s adresy, a nie błąd
                transport._getaddrinfo_bounded('api.example.gov.pl', 0.05, stuck)
            self.assertEqual(e.exception.code, 'DNS_TIMEOUT')
            self.assertTrue(looking.acquire(timeout=10))       # limit 0,05 s mija też, zanim wątek zdąży zapytać
        t0 = time.monotonic()
        with self.assertRaises(TransportError) as e:           # wszystkie miejsca zajęte: bez nowego wątku i bez czekania do limitu
            transport._getaddrinfo_bounded('api.example.gov.pl', 60, stuck)
        self.assertLess(time.monotonic() - t0, 30)
        self.assertEqual((e.exception.code, len(calls)), ('DNS_TIMEOUT', transport.DNS_WORKERS))
        release.set()
        for thread in threading.enumerate():                   # koniec zapytań oddaje miejsca
            if thread.name == 'gi-dns':
                thread.join(10)
        infos = transport._getaddrinfo_bounded('api.example.gov.pl', 20.0, lambda *a, **k: [(2, 1, 6, '', ('93.184.216.34', 443))])
        self.assertEqual(infos[0][4][0], '93.184.216.34')
        self.assertEqual(transport._resolve_public('api.example.gov.pl', resolver=lambda *a, **k: infos)[0][1][0], '93.184.216.34')

    def test_zero_time_left_starts_no_lookup(self):
        calls = []
        with self.assertRaises(TransportError):
            transport._getaddrinfo_bounded('x', 0, lambda *a, **k: calls.append(1))
        self.assertEqual(calls, [])


class ByteBudgetAndReceipts(unittest.TestCase):
    """GI-047/048: odczyt ograniczony resztą budżetu bajtów; jeden pokwitowanie za każde rozpoczęte zapytanie."""

    def client(self, sender, budget, receipts):
        return HttpClient(allowed_hosts=['api.example.gov.pl'], sender=sender, sleeper=lambda s: None,
                          minimum_interval_seconds=0, observer=receipts.append, budget=budget, max_attempts=3)

    def test_sender_gets_the_rest_of_the_budget_and_no_further_request_starts(self):
        caps, receipts = [], []
        budget = RequestBudget(10, 3)

        def sender(url, headers, timeout, cap):
            caps.append(cap)
            return WireResponse(200, {}, b'12345')            # nadawca łamie limit
        client = self.client(sender, budget, receipts)
        with self.assertRaises(TransportError) as e:
            client.get('https://api.example.gov.pl/a')
        self.assertEqual((e.exception.code, caps), ('BYTE_BUDGET_EXHAUSTED', [3]))
        with self.assertRaises(TransportError) as e:
            client.get('https://api.example.gov.pl/b')
        self.assertEqual((e.exception.code, len(caps)), ('BYTE_BUDGET_EXHAUSTED', 1))
        self.assertEqual([(r.outcome, r.byte_length) for r in receipts], [('BYTE_BUDGET_EXHAUSTED', 5)])
        self.assertGreaterEqual(budget.bytes, 5)

    def test_receipts_match_wire_requests_one_to_one(self):
        def refused_mid_body(url, headers, timeout, cap):
            raise TransportError('RESPONSE_TOO_LARGE', received=cap + 1)

        def timeout(url, headers, timeout_s, cap):
            raise TimeoutError()

        def broken(url, headers, timeout_s, cap):
            raise ValueError('nieoczekiwany błąd nadawcy')
        flaky = iter([WireResponse(503, {}, b''), WireResponse(200, {}, b'{}')])
        cases = {'budget': (refused_mid_body, RequestBudget(10, 20), 'BYTE_BUDGET_EXHAUSTED'),
                 'response-limit': (refused_mid_body, RequestBudget(10, 100), 'RESPONSE_TOO_LARGE'),
                 'timeout': (timeout, RequestBudget(10, 10_000_000, max_retries=2), 'TIMEOUT'),
                 'ok': (lambda u, h, t, c: WireResponse(200, {}, b'{}'), RequestBudget(10, 100), None),
                 'retry': (lambda u, h, t, c: next(flaky), RequestBudget(10, 100, max_retries=2), None),
                 'unexpected': (broken, RequestBudget(10, 100), 'ValueError')}
        for name, (fn, budget, error) in cases.items():
            with self.subTest(name=name):
                calls, receipts = [], []

                def sender(*a, fn=fn):
                    calls.append(a[0])
                    return fn(*a)
                client = self.client(sender, budget, receipts)
                try:
                    client.get('https://api.example.gov.pl/x', max_response_bytes=50)
                    outcome = None
                except TransportError as exc:
                    outcome = exc.code
                except ValueError:
                    outcome = 'ValueError'
                self.assertEqual(outcome, error)
                self.assertEqual(len(receipts), len(calls))
                self.assertEqual(budget.requests, len(calls))
        self.assertEqual(budget.bytes, 0)


class QuotaUnderLease(unittest.TestCase):
    """GI-049 (R): kwota okna liczona pod blokadą źródła — drugi przebieg, który czekał na blokadę, widzi zapytanie
    pierwszego i nie startuje (jedno pozostałe zapytanie = jeden przebieg)."""

    def test_second_worker_sees_the_first_workers_request(self):
        import tempfile
        from test_claude_retry_allowance_20261218 import OneFeed
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = Path(tmp.name) / 'gi.sqlite3'

        class Windowed(OneFeed):
            source_id = 'test-windowed'
            limits = Limits(minimum_interval_seconds=0.0, max_requests_per_run=1, max_retries_per_run=0,
                            window_seconds=3600, window_max_requests=1)
        wire = []

        def sender(url, headers, timeout, cap):
            wire.append(url)
            return WireResponse(200, {}, b'{"items": [1]}')
        store_a, store_b = SourceStore(db, data_nature='TEST_FIXTURE'), SourceStore(db, data_nature='TEST_FIXTURE')
        self.addCleanup(store_a.close)
        self.addCleanup(store_b.close)
        results = {}
        real = SourceStore.acquire_lease
        nested = []

        def acquire(store, name, holder, now, ttl):
            if store is store_b and not nested:            # B czeka na blokadę, a w tym czasie A wykonuje cały przebieg
                nested.append(1)
                results['a'] = run_source(store_a, Windowed(), trigger='manual', sender=sender, sleeper=lambda s: None)
            return real(store, name, holder, now, ttl)
        with mock.patch.object(SourceStore, 'acquire_lease', acquire):
            results['b'] = run_source(store_b, Windowed(), trigger='manual', sender=sender, sleeper=lambda s: None)
        self.assertEqual(results['a'].status, 'OK')
        self.assertEqual(results['b'].status, 'SKIPPED_REQUEST_WINDOW')
        self.assertEqual(len(wire), 1)
        self.assertIsNone(store_b.db.execute("SELECT holder FROM leases WHERE name='source:test-windowed'").fetchone())


if __name__ == '__main__':
    unittest.main()
