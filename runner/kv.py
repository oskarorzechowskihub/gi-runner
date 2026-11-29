"""Magazyn runnera przez pośrednika gi-store (dostęp tylko do przestrzeni KV GI; bez tokenu Cloudflare). Biblioteka standardowa.
Zmienne: GI_STORE_URL, GI_STORE_TOKEN. Test lokalny: KV_MOCK_DIR=<katalog> zamiast pośrednika."""
import os, time, urllib.error, urllib.parse, urllib.request
from pathlib import Path


class Conflict(Exception):
    pass


class KV:
    def __init__(self, url='', token='', mock=''):
        self.url, self.token, self.mock = url.rstrip('/'), token, Path(mock) if mock else None

    @classmethod
    def from_env(cls):
        if os.environ.get('KV_MOCK_DIR'):
            return cls(mock=os.environ['KV_MOCK_DIR'])
        if not os.environ.get('GI_STORE_URL') or not os.environ.get('GI_STORE_TOKEN'):
            raise SystemExit('brak zmiennych GI_STORE_URL / GI_STORE_TOKEN')
        return cls(os.environ['GI_STORE_URL'], os.environ['GI_STORE_TOKEN'])

    def _req(self, method, key, data=None, headers=None):
        req = urllib.request.Request(f'{self.url}/v/{urllib.parse.quote(key, safe="/")}', data=data, method=method,
                                     headers={'Authorization': f'Bearer {self.token}', 'User-Agent': 'gi-runner/1', **(headers or {})})
        for attempt in range(4):  # chwilowe błędy sieci/5xx: ponów z odstępem; 4xx od razu
            try:
                with urllib.request.urlopen(req, timeout=300) as r:
                    return r.status, r.read()
            except urllib.error.HTTPError as e:
                if e.code < 500 or attempt == 3:
                    return e.code, e.read()
            except urllib.error.URLError:
                if attempt == 3:
                    raise
            time.sleep(5 * (attempt + 1))

    def get(self, key):
        if self.mock:
            p = self.mock / key.replace('/', '__')
            return p.read_bytes() if p.exists() else None
        code, body = self._req('GET', key)
        if code == 404:
            return None
        if code != 200:
            raise SystemExit(f'odczyt {key}: HTTP {code}')
        return body

    def put(self, key, data: bytes, if_generation=None):
        if len(data) > 25 * 1024 * 1024:
            raise SystemExit(f'wartość {key} ma {len(data)} B — powyżej 25 MiB limitu KV')
        if self.mock:
            if if_generation is not None:
                import json
                cur = json.loads(self.get(key) or b'{}')
                if str(cur.get('generation', 0)) != str(if_generation):
                    raise Conflict(key)
            self.mock.mkdir(parents=True, exist_ok=True)
            (self.mock / key.replace('/', '__')).write_bytes(data)
            return
        code, _ = self._req('PUT', key, data, {'Content-Type': 'application/octet-stream',
                                              **({'If-Generation': str(if_generation)} if if_generation is not None else {})})
        if code == 409:
            raise Conflict(key)
        if code != 204:
            raise SystemExit(f'zapis {key}: HTTP {code}')
