"""Czujnik poza własnym serwerem (tools/gi_server_watch.py, zadanie server-watch w gi.yml; R52-POR-111). Bez zewnętrznej sieci.
python -m unittest tests.test_claude_czujnik_serwera_20261225 -v
"""
import http.client, io, os, socket, ssl, sys, threading, time, unittest
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock
from urllib.error import URLError

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
import gi_server_watch as watch  # noqa: E402

NOW = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
SECRET = 'https://tajny-adres.example/puls.txt'


def pulse(hours):
    return 200, watch.iso(NOW - timedelta(hours=hours)) + '\n'


class FakeGitHub:
    def __init__(self, current=None):
        self.current, self.calls = current, []

    def open_alarm(self, title):
        return self.current

    def create(self, body, title):
        self.calls.append(('create', title, body))

    def update(self, number, body):
        self.calls.append(('update', number, body))

    def resolve(self, number, text):
        self.calls.append(('resolve', number, text))


class Evaluate(unittest.TestCase):
    def found(self, *answers, address=SECRET):
        """Kod kłopotu, liczba zapytań i przerw; ostatnia odpowiedź powtarza się bez końca."""
        self.asked, self.slept, left = [], [], list(answers)

        def get(url):
            self.asked.append(url)
            answer = left.pop(0) if len(left) > 1 else left[0]
            if isinstance(answer, Exception):
                raise answer
            return answer
        state = watch.evaluate(address, NOW, get, self.slept.append)
        return [alarm['code'] for alarm in state['alarms']]

    def test_a_fresh_pulse_is_the_only_good_answer(self):
        self.assertEqual((self.found(pulse(1)), len(self.asked)), ([], 1))
        self.assertEqual(self.found(pulse(3)), [])
        for answer in (pulse(3.02), pulse(-1), (200, ''), (200, '<html>portal</html>'), (200, '2026-13-45T00:00:00Z'), (404, ''), (302, ''), (502, '')):
            with self.subTest(answer=answer):
                self.assertEqual(self.found(answer), ['SERVER_SILENT'])

    def test_no_answer_is_told_apart_and_only_after_all_tries(self):
        self.assertEqual((self.found(TimeoutError()), len(self.asked), self.slept), (['SERVER_UNREACHABLE'], 3, [50, 50]))
        self.assertEqual((self.found(TimeoutError(), URLError('x'), pulse(1)), len(self.asked)), ([], 3))
        self.assertEqual(self.found(TimeoutError(), TimeoutError(), (502, '')), ['SERVER_SILENT'])
        self.assertEqual((self.found((502, ''), pulse(1)), len(self.asked)), ([], 2))      # restart za działającym Caddy

    def test_an_answer_that_is_not_http_is_an_alarm_not_a_crash(self):
        for error in (http.client.BadStatusLine('x'), http.client.LineTooLong('x'), http.client.IncompleteRead(b'')):
            with self.subTest(error=error):
                self.assertEqual((self.found(error), len(self.asked)), (['SERVER_UNREACHABLE'], 3))

    def test_a_dripping_answer_has_an_end(self):
        with mock.patch.object(watch, 'TIMEOUT_S', 0.05):
            begun = time.monotonic()
            found = watch.evaluate(SECRET, NOW, lambda url: time.sleep(5), lambda seconds: None)
        self.assertEqual([alarm['code'] for alarm in found['alarms']], ['SERVER_UNREACHABLE'])
        self.assertLess(time.monotonic() - begun, 3)

    def test_a_missing_or_open_address_is_a_problem_not_a_pass(self):
        for address in ('', 'http://a.example/puls.txt', 'https://a.example', 'puls.txt', 'https://a.example/puls txt', 'https://a.example:port/puls.txt',
                        'https://a.example:99999/puls.txt', 'https://ktos:haslo@a.example/puls.txt', 'https://[::1/puls.txt', 'https://:443/puls.txt'):
            with self.subTest(address=address):
                self.assertEqual((self.found(pulse(0), address=address), self.asked), (['SERVER_NO_ADDRESS'], []))

    def test_the_worst_case_fits_in_the_job(self):
        flow = yaml.safe_load((ROOT / '.github/workflows/gi.yml').read_text(encoding='utf-8'))
        self.assertLess(watch.TRIES * watch.TIMEOUT_S + (watch.TRIES - 1) * watch.PAUSE_S + 60, flow['jobs']['server-watch']['timeout-minutes'] * 60)


class Main(unittest.TestCase):
    def run_main(self, get, current=None, github=None, address=SECRET):
        github, out = github or FakeGitHub(current), io.StringIO()
        with mock.patch.dict(os.environ, {'GI_SERVER_PULSE_URL': address}):
            code = watch.main(NOW, github, get, lambda seconds: None, out)
        return code, github.calls, out.getvalue()

    def test_one_issue_opens_updates_and_closes(self):
        bad, good = lambda url: (404, ''), lambda url: pulse(1)
        code, calls, _ = self.run_main(bad)
        self.assertEqual((code, [c[:2] for c in calls]), (0, [('create', watch.TITLE)]))
        self.assertEqual([c[:2] for c in self.run_main(bad, {'number': 7})[1]], [('update', 7)])
        self.assertEqual([c[:2] for c in self.run_main(good, {'number': 7})[1]], [('resolve', 7)])
        self.assertEqual(self.run_main(good)[1], [])

    def test_the_address_never_reaches_the_public_log_or_issue(self):
        def dead(url):
            raise URLError(ssl.SSLCertVerificationError(1, f'certificate is not valid for {url}'))

        def broken(url):
            raise RuntimeError(url)
        silent = FakeGitHub()
        silent.create = mock.Mock(side_effect=RuntimeError(SECRET))
        for get, github, code in ((dead, None, 0), (broken, None, 1), (lambda url: (404, ''), silent, 1), (lambda url: (200, SECRET), None, 0)):
            found, calls, text = self.run_main(get, github=github)
            self.assertEqual(found, code)
            self.assertNotIn('tajny-adres', text + repr(calls))
        self.assertIn('SSLCertVerificationError', self.run_main(dead)[2])

    def test_the_watch_closes_only_its_own_issue(self):
        github = watch.GitHub('o/r')
        with mock.patch.object(github, 'call', return_value=[{'number': 3, 'title': 'Alarm: inny', 'user': {'login': 'github-actions[bot]'}}]):
            self.assertIsNone(github.open_alarm(watch.TITLE))


class RealAnswer(unittest.TestCase):
    """Prawdziwe HTTP na tej maszynie."""

    def setUp(self):
        test = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                test.paths.append(self.path)
                code, body = {'/puls.txt': (200, watch.iso(NOW) + '\n'), '/dalej': (302, '')}.get(self.path, (404, 'brak'))
                self.send_response(code)
                if code == 302:
                    self.send_header('Location', '/puls.txt')
                self.end_headers()
                self.wfile.write(body.encode())

            def log_message(self, *args):
                pass
        self.paths = []
        self.server = HTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        patch = mock.patch.dict(os.environ, {'no_proxy': '127.0.0.1'})
        patch.start()
        self.addCleanup(patch.stop)

    def get(self, path):
        return watch.fetch(f'http://127.0.0.1:{self.server.server_port}{path}')

    def test_answers_and_no_redirect(self):
        self.assertEqual(self.get('/puls.txt'), (200, '2026-12-25T12:00:00Z\n'))
        self.assertEqual(self.get('/brak'), (404, ''))
        self.assertEqual((self.get('/dalej'), self.paths[-1]), ((302, ''), '/dalej'))

    def test_rubbish_instead_of_http_opens_the_issue(self):
        """Na porcie odpowiada coś innego niż serwer WWW: prawdziwy błąd biblioteki, nie podstawiony."""
        gate = socket.create_server(('127.0.0.1', 0))
        self.addCleanup(gate.close)

        def rubbish():
            for _ in range(watch.TRIES):
                client = gate.accept()[0]
                client.recv(1000)
                client.sendall(b'SSH-2.0-x\r\n\r\n')
                client.close()
        threading.Thread(target=rubbish, daemon=True).start()
        found = watch.evaluate(SECRET, NOW, lambda url: watch.fetch(f'http://127.0.0.1:{gate.getsockname()[1]}/puls.txt'), lambda seconds: None)
        self.assertEqual([alarm['code'] for alarm in found['alarms']], ['SERVER_UNREACHABLE'])

    def test_a_stopped_server_is_an_exception(self):
        address = f'http://127.0.0.1:{self.server.server_port}/puls.txt'
        self.server.shutdown()
        self.server.server_close()
        with self.assertRaises(OSError):
            watch.fetch(address)


class Workflow(unittest.TestCase):
    def test_off_by_default_only_on_main_and_never_in_the_way(self):
        flow = yaml.safe_load((ROOT / '.github/workflows/gi.yml').read_text(encoding='utf-8'))
        job = flow['jobs']['server-watch']
        self.assertEqual(job['if'], "github.ref == 'refs/heads/main' && vars.GI_SERVER_WATCH == 'on'")
        self.assertIs(job['continue-on-error'], True)
        self.assertEqual(job['permissions'], {'contents': 'read', 'issues': 'write'})
        self.assertFalse([name for name, other in flow['jobs'].items() if 'server-watch' in str(other.get('needs', ''))])
        step = job['steps'][-1]
        self.assertEqual(step['env']['GI_SERVER_PULSE_URL'], '${{ secrets.GI_SERVER_PULSE_URL }}')
        self.assertNotIn('PULSE', step['run'])


if __name__ == '__main__':
    unittest.main()
