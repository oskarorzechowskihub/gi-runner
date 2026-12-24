"""Dostawa przez prawdziwego klienta Dysku Google. Dotąd testy zastępowały całą klasę Drive, więc zepsute pytanie o plik,
zły folder albo ucięty zapis wyszłyby dopiero w wieczornej dostawie. Tu udawany jest sam serwer: przyjmuje i sprawdza
gotowe żądania HTTP, odpowiada tylko tymi polami, o które klient poprosił. Bez sieci, dane fikcyjne."""
from contextlib import redirect_stdout
from email import message_from_bytes, policy
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import re
import runpy
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, parse_qsl, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_claude_r42_wznowienie_renderer_20261221 as fixture  # noqa: E402

delivery, DAY = fixture.delivery, fixture.DAY
ROOT, OTHER = 'folder-redakcji-0000000000', 'cudzy-folder-000000000000'
FOLDER = 'application/vnd.google-apps.folder'
SECRET = {'client_id': 'klient', 'client_secret': 'tajne', 'refresh_token': 'odnowienie',
          'scope': 'https://www.googleapis.com/auth/drive.file', 'folder_id': ROOT}
FILES = ['GI_PAKIET.json', 'GI_PAKIET.md', 'MANIFEST.json', 'REDAKCJA_READY.json']


class Google:
    """Tyle Dysku, ile używa dostawa: token, folder, szukanie po nazwie, zapis wieloczęściowy i odczyt treści."""

    def __init__(self):
        self.items = {ROOT: {'id': ROOT, 'name': 'Redakcja', 'mimeType': FOLDER, 'parents': ['dysk'], 'trashed': False,
                             'capabilities': {'canAddChildren': True, 'canShare': True}}}
        self.content, self.asked, self.scope, self.lose_reply_to = {}, [], SECRET['scope'], None

    def add(self, name, parent, mime, data=None, **more):
        ident = f'plik-{len(self.items):020d}'
        self.items[ident] = {'id': ident, 'name': name, 'mimeType': mime, 'parents': [parent], 'trashed': False, **more}
        if data is not None:
            self.content[ident] = data
        return self.items[ident]

    def names(self, parent):
        return sorted(i['name'] for i in self.items.values() if i['parents'] == [parent] and not i['trashed'])

    def __call__(self, request, timeout=None):
        assert timeout, 'żądanie bez limitu czasu'
        url = urlsplit(request.full_url)
        assert (url.scheme, request.host) in {('https', 'oauth2.googleapis.com'), ('https', 'www.googleapis.com')}, request.full_url
        self.asked.append((request.get_method(), url.path))
        if request.host == 'oauth2.googleapis.com':
            form = dict(parse_qsl(request.data.decode()))
            assert form == {**{k: SECRET[k] for k in ('client_id', 'client_secret', 'refresh_token')}, 'grant_type': 'refresh_token'}, form
            assert request.get_header('Content-type') == 'application/x-www-form-urlencoded'
            return io.BytesIO(json.dumps({'access_token': 'przepustka', 'scope': self.scope}).encode())
        if request.get_header('Authorization') != 'Bearer przepustka':
            raise HTTPError(request.full_url, 401, 'brak przepustki', {}, None)
        query = {k: v[0] for k, v in parse_qs(url.query, strict_parsing=True).items()}
        assert query.get('supportsAllDrives') == 'true', request.full_url
        reply = self.handle(request, url.path, query)
        return io.BytesIO(reply if isinstance(reply, bytes) else json.dumps(reply).encode())

    def only(self, item, fields):
        wanted = [f.split('(')[0] for f in re.findall(r'\w+(?:\([^)]*\))?', fields)]
        return {k: item[k] for k in wanted if k in item}

    def handle(self, request, path, query):
        method = request.get_method()
        if path == '/upload/drive/v3/files' and method == 'POST':
            assert query['uploadType'] == 'multipart'
            message = message_from_bytes(b'Content-Type: ' + request.get_header('Content-type').encode() + b'\r\n\r\n' + request.data,
                                         policy=policy.HTTP)
            assert not message.defects and message.get_content_type() == 'multipart/related', message.defects
            about, body = message.iter_parts()
            meta = json.loads(about.get_payload(decode=True))
            # treść z żądania, bajt po bajcie: parser poczty zmieniałby końce wierszy
            mark = b'--' + message.get_boundary().encode()
            data = request.data.split(b'\r\n\r\n', 2)[2].removesuffix(b'\r\n' + mark + b'--\r\n')
            assert mark not in data, 'granica w treści'
            made = self.add(meta['name'], meta['parents'][0], body.get_content_type(), data, appProperties=meta['appProperties'])
            if self.lose_reply_to == meta['name']:
                self.lose_reply_to = None
                raise URLError('zerwane po zapisie')
            return self.only(made, query['fields'])
        if path == '/drive/v3/files' and method == 'POST':
            meta = json.loads(request.data)
            assert request.get_header('Content-type') == 'application/json'
            return self.only(self.add(meta['name'], meta['parents'][0], meta['mimeType'], appProperties=meta['appProperties']), query['fields'])
        assert method == 'GET', (method, path)
        if path == '/drive/v3/files':
            parent, name = re.fullmatch(r"'([^']+)' in parents and name='([^']+)' and trashed=false", query['q']).groups()
            assert query['includeItemsFromAllDrives'] == 'true'
            token, fields = re.fullmatch(r'(nextPageToken),files\((.+)\)', query['fields']).groups()
            found = [self.only(i, fields) for i in self.items.values() if i['parents'] == [parent] and i['name'] == name and not i['trashed']]
            return {'files': found}
        item = self.items.get(path.removeprefix('/drive/v3/files/'))
        if item is None:
            raise HTTPError(request.full_url, 404, 'nie ma', {}, None)
        return self.content[item['id']] if query.get('alt') == 'media' else self.only(item, query['fields'])


class DeliveryThroughTheRealClient(unittest.TestCase):
    def setUp(self):
        self.google = Google()
        self.package = delivery.recover_package(json.dumps(fixture.bundle()).encode(), DAY)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.source = Path(temp.name)
        for name, raw in self.package.items():
            (self.source / name).write_bytes(raw)

    def command(self, *args, secret=SECRET, first='2026-12-02', **more):
        out = io.StringIO()
        clean = {k: v for k, v in os.environ.items() if k != 'GITHUB_ACTIONS'}
        clean |= {'GI_DRIVE_OAUTH': json.dumps(secret), 'GI_DRIVE_FIRST_CLOUD_EDITION': first, **more}
        with patch.object(delivery, 'urlopen', self.google), patch.dict(os.environ, clean, clear=True), redirect_stdout(out), \
                patch.object(sys, 'argv', ['Deliver-GiDrive.py', '--date', DAY.isoformat(), *args]):
            delivery.main()
        self.printed = out.getvalue()
        return json.loads(self.printed)

    def rewrite(self, name, change):
        """Ktoś zmienił plik na Dysku razem z jego sumą, więc sama suma niczego nie zdradza."""
        item = next(i for i in self.google.items.values() if i['name'] == name and i['parents'] == [self.folder()])
        raw = change(self.google.content[item['id']])
        self.google.content[item['id']], item['appProperties'] = raw, {'sd_sha256': sha256(raw).hexdigest()}

    def folder(self):
        return next(i['id'] for i in self.google.items.values() if i['name'] == DAY.isoformat())

    def stored(self):
        inside = [i for i in self.google.items.values() if i['parents'] == [self.folder()]]
        self.assertEqual(len(inside), len({i['name'] for i in inside}), 'dwa pliki o tej samej nazwie')
        return {i['name']: self.google.content[i['id']] for i in inside}

    def test_the_whole_delivery_arrives_byte_for_byte_and_is_not_repeated(self):
        receipt = self.command('--package', str(self.source))
        self.assertEqual([(f['name'], f['created'], f['verified']) for f in receipt['files']], [(n, True, True) for n in FILES])
        expected = {**self.package, 'REDAKCJA_READY.json': delivery.editorial_ticket(self.package, DAY)}
        self.assertEqual(self.stored(), expected)
        self.assertEqual(self.google.names(ROOT), [DAY.isoformat()])
        types = {i['name']: i['mimeType'] for i in self.google.items.values()}
        self.assertEqual((types['GI_PAKIET.json'], types['GI_PAKIET.md'], types[DAY.isoformat()]), ('application/json', 'text/markdown', FOLDER))
        for item in self.google.items.values():
            if item['parents'] == [self.folder()]:
                self.assertEqual(item['appProperties'], {'sd_sha256': sha256(expected[item['name']]).hexdigest()})
        writes = sum(m == 'POST' for m, _ in self.google.asked)
        self.assertFalse(any(f['created'] for f in self.command('--package', str(self.source))['files']))
        self.assertFalse(any(f['created'] for f in self.command('--check-existing')['files']))
        self.assertEqual(self.command('--verify-existing-generation', '2')['status'], 'VERIFIED_EXISTING_DELIVERY')
        self.assertEqual(sum(m == 'POST' and p != '/token' for m, p in self.google.asked), writes - 1, 'odczyt niczego nie zapisuje')

    def test_a_reply_lost_after_the_write_ends_in_one_complete_delivery(self):
        for name in FILES:
            with self.subTest(name):
                self.google = Google()
                self.google.lose_reply_to = name
                with self.assertRaises(URLError):
                    self.command('--package', str(self.source))
                created = {f['name']: f['created'] for f in self.command('--package', str(self.source))['files']}
                self.assertFalse(created[name])
                self.assertEqual(sorted(self.stored()), FILES)

    def test_a_cut_off_file_is_never_accepted_nor_replaced(self):
        self.command('--package', str(self.source))
        page = next(i for i in self.google.items.values() if i['name'] == 'GI_PAKIET.md')
        self.google.content[page['id']] = cut = self.package['GI_PAKIET.md'][:-5]
        for args in (('--package', str(self.source)), ('--check-existing',), ('--verify-existing-generation', '2')):
            with self.subTest(args[0]), self.assertRaisesRegex(ValueError, 'suma kontrolna'):
                self.command(*args)
        self.assertEqual(self.stored()['GI_PAKIET.md'], cut)

    def test_two_files_of_one_name_stop_the_delivery(self):
        self.command('--package', str(self.source))
        self.google.add('MANIFEST.json', self.folder(), 'application/json', b'{}')
        with self.assertRaisesRegex(ValueError, 'duplikaty'):
            self.command('--check-existing')

    def test_files_of_the_same_name_elsewhere_or_in_the_bin_do_not_count(self):
        self.google.add('MANIFEST.json', ROOT, 'application/json', b'{}')
        self.google.add('MANIFEST.json', OTHER, 'application/json', b'{}')
        self.google.add(DAY.isoformat(), ROOT, FOLDER)['trashed'] = True
        self.google.add(DAY.isoformat(), OTHER, FOLDER)
        receipt = self.command('--package', str(self.source))
        self.assertTrue(all(f['created'] for f in receipt['files']))

    def test_a_dated_folder_of_somebody_else_is_left_alone(self):
        self.google.add(DAY.isoformat(), ROOT, FOLDER)
        with self.assertRaisesRegex(ValueError, 'w innym obiegu'):
            self.command('--package', str(self.source))
        self.assertEqual(self.google.names(self.folder()), [])

    def test_nothing_is_read_when_the_delivery_is_not_there(self):
        with self.assertRaises(SystemExit) as end:
            self.command('--check-existing')
        self.assertEqual(end.exception.code, 3)
        self.assertEqual(self.google.names(ROOT), [])

    def test_the_client_refuses_wider_access_and_a_folder_it_cannot_write_to(self):
        with self.assertRaisesRegex(ValueError, 'drive.file'):
            self.command('--package', str(self.source), secret={**SECRET, 'scope': 'https://www.googleapis.com/auth/drive'})
        with self.assertRaisesRegex(ValueError, 'identyfikatora folderu'):
            self.command('--package', str(self.source), secret={**SECRET, 'folder_id': "x' or name='y"})
        self.assertEqual(self.google.asked, [])
        self.google.scope += ' https://www.googleapis.com/auth/drive'
        with self.assertRaisesRegex(ValueError, 'inny zestaw zakresów'):
            self.command('--package', str(self.source))
        self.google.scope = SECRET['scope']
        for change in ({'capabilities': {'canAddChildren': False}}, {'mimeType': 'text/plain'}):
            with self.subTest(change), patch.dict(self.google.items[ROOT], change), self.assertRaisesRegex(ValueError, 'możliwości zapisu'):
                self.command('--package', str(self.source))
        self.assertEqual(self.google.names(ROOT), [])

    def test_a_delivered_package_is_checked_again_and_not_taken_on_trust(self):
        def published(raw):
            return json.dumps({**json.loads(raw), 'published': True}).encode()

        def other_window(raw):
            package = json.loads(raw)
            package['window']['since'] = '2026-12-01T19:44:00Z'
            return json.dumps(package).encode()
        ways = (('--check-existing',), ('--verify-existing-generation', '2'), ('--package', str(self.source)))
        self.command('--package', str(self.source))
        self.rewrite('MANIFEST.json', published)
        for args in ways:
            with self.subTest('opublikowany', args=args[0]), self.assertRaisesRegex(ValueError, 'prywatności'):
                self.command(*args)
        self.google = Google()
        self.command('--package', str(self.source))
        self.rewrite('GI_PAKIET.json', other_window)
        for args in ways:
            with self.subTest('inna treść', args=args[0]), self.assertRaisesRegex(ValueError, 'nie zgadza się z manifestem'):
                self.command(*args)

        def follow(raw):                                    # także manifest dopasowany do zmienionej treści
            report, changed = json.loads(raw), self.stored()['GI_PAKIET.json']
            next(f for f in report['files'] if f['name'] == 'GI_PAKIET.json').update(bytes=len(changed), sha256=sha256(changed).hexdigest())
            return json.dumps(report).encode()
        self.rewrite('MANIFEST.json', follow)
        for args in ways:
            with self.subTest('inne okno', args=args[0]), self.assertRaisesRegex(ValueError, 'Okno pakietu'):
                self.command(*args)
        self.google = Google()
        self.command('--package', str(self.source))
        with self.assertRaisesRegex(ValueError, 'Generacja dostawy'):
            self.command('--verify-existing-generation', '3')
        self.rewrite('REDAKCJA_READY.json', lambda raw: raw.replace(b'HOLD', b'OPEN'))
        with self.assertRaisesRegex(ValueError, 'dokładnego pokwitowania'):
            self.command('--verify-existing-generation', '2')

    def test_the_previous_edition_for_comparison_is_checked_the_same_way(self):
        self.command('--package', str(self.source))
        target = self.source / 'poprzedni.json'

        def previous(first='2026-12-02'):
            target.unlink(missing_ok=True)
            out = io.StringIO()
            env = {'GI_DRIVE_OAUTH': json.dumps(SECRET), 'GI_DRIVE_FIRST_CLOUD_EDITION': first}
            with patch.object(delivery, 'urlopen', self.google), patch.dict(os.environ, env), redirect_stdout(out), \
                    patch.object(sys, 'argv', ['Deliver-GiDrive.py', '--date', '2026-12-03', '--fetch-previous', str(target)]):
                delivery.main()
            return json.loads(out.getvalue())['status'], target.exists()
        self.assertEqual(previous(), ('PREVIOUS_VERIFIED', True))
        self.assertEqual(target.read_bytes(), self.package['GI_PAKIET.json'])
        self.assertEqual(previous(first='2026-12-03'), ('NO_PREVIOUS_DELIVERY', False))
        self.rewrite('MANIFEST.json', lambda raw: json.dumps({**json.loads(raw), 'approval_required': False}).encode())
        self.assertEqual(previous(), ('PREVIOUS_UNAVAILABLE', False))

    def test_a_rights_view_without_its_package_stops_everything(self):
        self.command('--package', str(self.source))
        for item in self.google.items.values():
            if item['parents'] == [self.folder()]:
                item['trashed'] = True
        self.google.add('GI_SOURCE_RIGHTS.json', self.folder(), 'application/json', b'{}', appProperties={'sd_sha256': sha256(b'{}').hexdigest()})
        with self.assertRaisesRegex(ValueError, 'bez utrwalonej paczki'):
            self.command('--package', str(self.source))

    def test_a_package_that_does_not_follow_from_its_own_json_is_not_sent(self):
        page = self.package['GI_PAKIET.md'] + 'dopisane ręcznie\n'.encode()
        report = json.loads(self.package['MANIFEST.json'])
        next(f for f in report['files'] if f['name'] == 'GI_PAKIET.md').update(bytes=len(page), sha256=sha256(page).hexdigest())
        (self.source / 'GI_PAKIET.md').write_bytes(page)
        (self.source / 'MANIFEST.json').write_text(json.dumps(report), encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'nie dają się odtworzyć'):
            self.command('--package', str(self.source))
        self.assertNotIn('GI_PAKIET.md', [i['name'] for i in self.google.items.values()])

    def test_options_that_do_not_belong_together_are_refused_before_any_connection(self):
        for args in (['--verify-existing-generation', '0'], ['--verify-existing-generation', '2', '--acceptance'],
                     ['--verify-existing-generation', '2', '--dry-run'], ['--check-existing', '--acceptance'], ['--check-existing', '--dry-run'],
                     ['--check-existing', '--expected-rights-catalog-sha256', 'A' * 64],
                     ['--fetch-previous', 'x.json', '--acceptance'], []):
            with self.subTest(args), patch('sys.stderr', io.StringIO()), self.assertRaises(SystemExit) as end:
                self.command(*args)
            self.assertEqual(end.exception.code, 2)
        with self.assertRaisesRegex(SystemExit, 'istniejącego mechanizmu'):
            self.command('--package', str(self.source), first='2026-12-03')
        with self.assertRaisesRegex(SystemExit, 'katalogu praw'):
            self.command('--package', str(self.source), '--expected-rights-catalog-sha256', 'a' * 64)
        self.assertEqual(self.google.asked, [])
        prepared = self.command('--package', str(self.source), '--dry-run')['prepared']
        self.assertEqual(prepared, {name: sha256(raw).hexdigest() for name, raw in self.package.items()})
        self.assertEqual(self.google.asked, [])

    def test_a_trial_goes_to_its_own_folder_without_a_receipt(self):
        self.command('--package', str(self.source), '--acceptance', first='2026-12-03')
        name = 'PROBA_CHMUROWA-' + DAY.isoformat()
        self.assertEqual(self.google.names(ROOT), [name])
        trial = next(i['id'] for i in self.google.items.values() if i['name'] == name)
        self.assertEqual(self.google.names(trial), FILES[:3])

    def test_the_public_log_shows_the_result_only(self):
        for args, ready in ((('--package', str(self.source)), True), (('--check-existing',), True), (('--package', str(self.source), '--acceptance'), False)):
            with self.subTest(args[-1]):
                self.assertEqual(self.command(*args, GITHUB_ACTIONS='true'), {'acceptance': not ready, 'files_read_back': 3, 'research_ready': ready,
                                                                             'pinned_parent_verified': True})
                for secret in (ROOT, 'plik-0', 'przepustka', SECRET['client_secret'], *FILES):
                    self.assertNotIn(secret, self.printed)

    def test_a_refusal_by_google_is_one_sentence_without_the_address(self):
        tool = Path(delivery.__file__)
        for error, sentence in ((HTTPError('https://www.googleapis.com/tajny-adres', 403, 'nie', {}, None), 'Google Drive HTTP 403.'),
                                (URLError('tajny-adres'), 'Blad transportu Google Drive.')):
            env = {'GI_DRIVE_OAUTH': json.dumps(SECRET), 'GI_DRIVE_FIRST_CLOUD_EDITION': '2026-12-02'}
            with self.subTest(sentence), patch('urllib.request.urlopen', side_effect=error), patch.dict(os.environ, env), \
                    patch.object(sys, 'argv', [str(tool), '--date', DAY.isoformat(), '--package', str(self.source)]), \
                    self.assertRaises(SystemExit) as end:
                runpy.run_path(str(tool), run_name='__main__')
            self.assertEqual(end.exception.code, sentence)
            self.assertTrue(end.exception.__suppress_context__)


if __name__ == '__main__':
    unittest.main()
