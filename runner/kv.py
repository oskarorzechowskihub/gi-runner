"""Magazyn runnera przez pośrednika gi-store (dostęp tylko do przestrzeni KV GI; bez tokenu Cloudflare). Biblioteka standardowa.
Zmienne: GI_STORE_URL, GI_STORE_TOKEN. Test lokalny: KV_MOCK_DIR=<katalog> zamiast pośrednika."""
import email.utils, os, re, time, urllib.error, urllib.parse, urllib.request
from pathlib import Path


class Conflict(Exception):
    pass


class KVError(Exception):
    """Błąd operacji magazynu z typem (GI-020/021/022/026). Zwykły wyjątek, nie SystemExit: biblioteka nie kończy procesu.
    Kroki, które mogą trwać mimo błędu (retencja, odczyt zwrotny pakietu), łapią KVError; granice CLI (`python -m
    runner.cycle`, `python -m runner.dbstore`, tools/Build-CloudGiPackage.py) zamieniają go na komunikat i kod 1 jak dotąd."""

    def __init__(self, message, code=None):
        super().__init__(message)
        self.http_status = code


class KVTimeout(KVError):
    """Wspólny termin operacji KV minął: bez kolejnej próby i bez czekania (GI-020)."""


class KVRateLimited(KVError):
    """HTTP 429 po ponowieniach mieszczących się w terminie, albo Retry-After dłuższy niż dopuszczalne czekanie (GI-021)."""


class KVRedirectRefused(KVError):
    """Pośrednik odpowiedział przekierowaniem: żądanie z tokenem nie idzie pod inny adres (GI-022)."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):   # noqa: D401 — żadnego automatycznego przejścia
        return None


ATTEMPTS = 4
ATTEMPT_TIMEOUT = 300.0
RETRY_AFTER_MAX = 60.0        # dłuższe Retry-After = limit pośrednika na dłużej niż cykl może czekać: od razu KVRateLimited


def retry_after_seconds(value, now=None):
    """Sekundy z nagłówka Retry-After (ASCII liczba albo data HTTP ze strefą); None przy wartości niepoprawnej."""
    if value is None:
        return None
    text = value.strip()
    if re.fullmatch(r'[0-9]{1,9}', text):
        return float(text)
    try:
        moment = email.utils.parsedate_to_datetime(text)
    except (TypeError, ValueError, OverflowError, IndexError):
        return None
    if moment is None or moment.tzinfo is None:
        return None
    try:
        return max(moment.timestamp() - (time.time() if now is None else now), 0.0)
    except (ValueError, OverflowError, OSError):
        return None


class KV:
    """deadline: chwila (time.monotonic) — po niej żadna nowa próba ani czekanie; każda próba dostaje min(300 s, resztę).
    Żądania z tokenem nie podążają za przekierowaniami, a token idzie tylko po HTTPS (wyjątek: localhost w testach)."""

    def __init__(self, url='', token='', mock='', *, deadline=None, monotonic=time.monotonic, sleep=time.sleep,
                 opener=None, clock=time.time):
        self.url, self.token, self.mock = url.rstrip('/'), token, Path(mock) if mock else None
        self.deadline, self.monotonic, self.sleep, self.clock = deadline, monotonic, sleep, clock
        if self.mock is None and self.url:
            parts = urllib.parse.urlsplit(self.url)
            local = parts.hostname in ('127.0.0.1', 'localhost', '::1')
            if parts.scheme != 'https' and not (parts.scheme == 'http' and local):
                raise KVError('GI_STORE_URL musi być adresem https:// — token nie idzie otwartym tekstem')
        self._open = opener or urllib.request.build_opener(_NoRedirect()).open

    @classmethod
    def from_env(cls, **kw):
        if os.environ.get('KV_MOCK_DIR'):
            return cls(mock=os.environ['KV_MOCK_DIR'], **kw)
        if not os.environ.get('GI_STORE_URL') or not os.environ.get('GI_STORE_TOKEN'):
            raise KVError('brak zmiennych GI_STORE_URL / GI_STORE_TOKEN')
        return cls(os.environ['GI_STORE_URL'], os.environ['GI_STORE_TOKEN'], **kw)

    def left(self):
        return float('inf') if self.deadline is None else self.deadline - self.monotonic()

    def _req(self, method, key, data=None, headers=None):
        req = urllib.request.Request(f'{self.url}/v/{urllib.parse.quote(key, safe="/")}', data=data, method=method,
                                     headers={'Authorization': f'Bearer {self.token}', 'User-Agent': 'gi-runner/1', **(headers or {})})
        for attempt in range(ATTEMPTS):  # chwilowe błędy sieci/5xx/429: ponów z odstępem w granicach terminu; inne 4xx od razu
            left = self.left()
            if left <= 0:
                raise KVTimeout(f'{method} {key}: termin operacji KV minął przed próbą {attempt + 1}')
            wait = 5.0 * (attempt + 1)
            try:
                with self._open(req, timeout=min(ATTEMPT_TIMEOUT, left)) as r:
                    return r.status, r.read()
            except urllib.error.HTTPError as e:
                if 300 <= e.code < 400:
                    raise KVRedirectRefused(f'{method} {key}: przekierowanie HTTP {e.code} odrzucone (żądanie z tokenem)', e.code)
                if e.code == 429:
                    hinted = retry_after_seconds(e.headers.get('Retry-After') if e.headers else None, self.clock())
                    if hinted is not None and hinted > RETRY_AFTER_MAX:
                        raise KVRateLimited(f'{method} {key}: HTTP 429, Retry-After {round(hinted)} s ponad '
                                            f'{round(RETRY_AFTER_MAX)} s', 429)
                    if attempt == ATTEMPTS - 1:
                        raise KVRateLimited(f'{method} {key}: HTTP 429 po {ATTEMPTS} próbach', 429)
                    wait = wait if hinted is None else hinted
                elif e.code < 500 or attempt == ATTEMPTS - 1:
                    return e.code, e.read()
            except urllib.error.URLError as e:
                if attempt == ATTEMPTS - 1:
                    raise
                if isinstance(getattr(e, 'reason', None), TimeoutError) and self.left() <= 0:
                    raise KVTimeout(f'{method} {key}: termin operacji KV minął w trakcie próby') from e
            except TimeoutError as e:
                if self.left() <= 0 or attempt == ATTEMPTS - 1:
                    raise KVTimeout(f'{method} {key}: brak odpowiedzi w terminie') from e
            if wait >= self.left():         # czekanie przekroczyłoby termin: bez snu i bez kolejnej próby
                raise KVTimeout(f'{method} {key}: kolejna próba nie zmieści się w terminie')
            self.sleep(wait)

    def get(self, key):
        if self.mock:
            p = self.mock / key.replace('/', '__')
            return p.read_bytes() if p.exists() else None
        code, body = self._req('GET', key)
        if code == 404:
            return None
        if code != 200:
            raise KVError(f'odczyt {key}: HTTP {code}', code)
        return body

    def put(self, key, data: bytes, if_generation=None):
        if len(data) > 25 * 1024 * 1024:
            raise KVError(f'wartość {key} ma {len(data)} B — powyżej 25 MiB limitu KV')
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
            raise KVError(f'zapis {key}: HTTP {code}', code)
