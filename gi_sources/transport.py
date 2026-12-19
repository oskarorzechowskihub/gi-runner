"""Bounded HTTPS client for public GI sources.

Follows the reviewed shape of vendor/gi_backend/source_ingestion/http.py
(SafeHttpClient): https only, exact host allowlist, port 443, no userinfo,
response size cap, minimum interval between requests. Differences, all stricter:

* redirects are followed manually and every hop is validated against the allowlist,
* DNS answers must be public addresses and the socket connects to the validated address,
* Retry-After is honoured up to a cap, otherwise surfaced to the scheduler,
* every wire attempt is reported to an observer (fetch receipts) and charged to a budget.

The response body is returned to the caller and never persisted by this module.
"""
from __future__ import annotations

import email.utils
import hashlib
import http.client
import ipaddress
import json
import socket
import ssl
import time
import zlib
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Mapping
from urllib.parse import urljoin, urlsplit

USER_AGENT = "GlobalIntelligenceSources/0.1 (local reader of official open data)"
RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})
# Longest wait for an attempt after a timeout (HttpClient.retry_timeout); a source's own longer limit is kept.
SLOW_RETRY_CEILING_SECONDS = 65.0
REDIRECT_STATUS = frozenset({301, 302, 303, 307, 308})
MAX_URL_LENGTH = 2000


class TransportError(RuntimeError):
    """A refused or failed fetch. ``transient`` marks conditions worth retrying later."""

    def __init__(self, code: str, *, status: int | None = None, attempts: int = 0,
                 retry_after: float | None = None, transient: bool = False) -> None:
        super().__init__(code)
        self.code = code
        self.status = status
        self.attempts = attempts
        self.retry_after = retry_after
        self.transient = transient


@dataclass(frozen=True)
class WireResponse:
    status: int
    headers: dict[str, str]
    body: bytes


@dataclass(frozen=True)
class Response:
    url: str
    final_url: str
    status: int
    headers: dict[str, str]
    body: bytes
    sha256: str
    attempts: int
    elapsed_ms: int
    requested_at: float


@dataclass(frozen=True)
class Attempt:
    """One wire request, reported to the observer whether it succeeded or not."""

    url: str
    requested_at: float
    attempt: int
    status: int | None
    outcome: str
    byte_length: int
    elapsed_ms: int
    sha256: str | None
    etag: str | None
    last_modified: str | None


Sender = Callable[[str, Mapping[str, str], float, int], WireResponse]


class RequestBudget:
    """Per-run ceiling on wire requests and downloaded bytes.

    ``max_requests`` bounds the run's own requests (first attempts and their redirect hops). ``max_retries`` is a separate,
    small allowance for repeating a request after a transient failure (5xx, 429 within the wait cap, timeout, reset).
    Without it a run whose ceiling equals the requests it needs (one feed; a list + N indicators) could never retry, so
    every single 502 or timeout became a source failure although the transport allows ``max_attempts``. A retry beyond the
    allowance is paid from ``max_requests`` while that has room, as before. ``requests`` counts every wire request."""

    def __init__(self, max_requests: int, max_bytes: int, max_retries: int = 0, *, deadline: float | None = None,
                 monotonic: Callable[[], float] = time.monotonic) -> None:
        self.max_requests = max_requests
        self.max_bytes = max_bytes
        self.max_retries = max(0, max_retries)
        self.requests = 0          # every wire request of the run
        self.charged = 0           # requests paid from max_requests
        self.retries = 0           # requests paid from the retry allowance
        self.bytes = 0
        # Run time budget (monotonic seconds): past it the run starts no new request, so a source that answers slowly
        # but successfully cannot stretch one run until the cycle is killed. A request already started still gets
        # its retries: the deadline never turns a request that would have been retried into a failure.
        self.deadline = deadline
        self.monotonic = monotonic

    @property
    def expired(self) -> bool:
        return self.deadline is not None and self.monotonic() >= self.deadline

    def take(self, retry: bool = False) -> None:
        if not retry and self.expired:
            raise TransportError("TIME_BUDGET_EXHAUSTED")
        if retry and self.retries < self.max_retries:
            self.retries += 1
        elif self.charged >= self.max_requests:
            raise TransportError("REQUEST_BUDGET_EXHAUSTED")
        else:
            self.charged += 1
        self.requests += 1

    def add_bytes(self, count: int) -> None:
        self.bytes += count
        if self.bytes > self.max_bytes:
            raise TransportError("BYTE_BUDGET_EXHAUSTED")

    @property
    def remaining(self) -> int:
        """Requests the run may still start (0 once the time budget is spent: adapters then stop and mark PARTIAL)."""
        return 0 if self.expired else max(self.max_requests - self.charged, 0)

    @property
    def can_retry(self) -> bool:
        return self.retries < self.max_retries or self.charged < self.max_requests


def validate_url(url: str, allowed_hosts: Iterable[str]) -> str:
    """Return the lower-case host or raise. Mirrors SafeHttpClient.validate_url."""
    if not isinstance(url, str) or len(url) > MAX_URL_LENGTH or any(ord(c) < 0x21 or ord(c) > 0x7E for c in url):
        raise TransportError("URL_NOT_ALLOWED")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise TransportError("URL_NOT_ALLOWED") from exc
    host = (parts.hostname or "").lower()
    allowed = {item.lower() for item in allowed_hosts}
    if parts.scheme != "https" or not host or parts.username or parts.password or host not in allowed:
        raise TransportError("URL_NOT_ALLOWED")
    if port not in (None, 443):
        raise TransportError("URL_PORT_NOT_ALLOWED")
    if parts.fragment:
        raise TransportError("URL_NOT_ALLOWED")
    return host


def parse_retry_after(value: str | None, now: float) -> float | None:
    """Seconds to wait from a Retry-After header (delta-seconds or HTTP-date)."""
    if value is None:
        return None
    text = value.strip()
    if text.isascii() and text.isdecimal():
        return float(text)
    try:
        moment = email.utils.parsedate_to_datetime(text)
    except (TypeError, ValueError, OverflowError):
        return None
    if moment is None:
        return None
    if moment.tzinfo is None:
        return None
    try:
        return max(moment.timestamp() - now, 0.0)
    except (ValueError, OverflowError, OSError):
        return None


def is_markup(body: bytes) -> bool:
    """Treść zaczynająca się (po BOM i białych znakach) od „<” nie jest JSON-em: to strona HTML/XML dostawcy, np. strona
    blokady zapory przed API (8–10 XII 2026: API Sejmu odpowiedziało 36 razy HTTP 200 z 244-bajtową stroną z numerem
    zgłoszenia, całymi cyklami jednego runnera). To odmowa dostępu, nie zmiana formatu źródła: MARKUP_INSTEAD_OF_JSON
    daje FAILED_SOURCE_UNAVAILABLE (CHECK_PROVIDER, zwalnialne po sukcesie sąsiada z tego hostu), a nie
    FAILED_SOURCE_FORMAT (REVIEW_PARSER). Bez ponowienia: blokada obejmowała runner, nie pojedyncze zapytanie."""
    head = body[:64]
    if head.startswith(b"\xef\xbb\xbf"):
        head = head[3:]
    return head.lstrip(b" \t\r\n").startswith(b"<")


def decode_json(body: bytes) -> Any:
    """Strict JSON decoding of an external payload; never evaluates content."""
    def reject(_value: str) -> None:
        raise ValueError("nonfinite JSON constant")
    try:
        return json.loads(body.decode("utf-8-sig"), parse_constant=reject)
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise TransportError("MALFORMED_RESPONSE") from exc


def _resolve_public(host: str) -> list[tuple[int, tuple]]:
    try:
        infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
    except socket.gaierror as exc:
        raise TransportError("DNS_FAILURE", transient=True) from exc
    result = []
    for family, _kind, _proto, _canonical, sockaddr in infos:
        address = ipaddress.ip_address(str(sockaddr[0]).split("%", 1)[0])
        if not address.is_global:
            raise TransportError("ADDRESS_NOT_PUBLIC")
        result.append((family, sockaddr))
    if not result:
        raise TransportError("DNS_FAILURE", transient=True)
    return result


class _PinnedConnection(http.client.HTTPSConnection):
    """Connects only to addresses that were validated as public for this host."""

    def __init__(self, host: str, addresses: list[tuple[int, tuple]], timeout: float, context: ssl.SSLContext) -> None:
        super().__init__(host, 443, timeout=timeout, context=context)
        self._gi_addresses = addresses
        self._gi_context = context

    def connect(self) -> None:
        failure: OSError | None = None
        for family, sockaddr in self._gi_addresses:
            sock = socket.socket(family, socket.SOCK_STREAM)
            sock.settimeout(self.timeout)
            try:
                sock.connect(sockaddr)
            except OSError as exc:
                sock.close()
                failure = exc
                continue
            self.sock = self._gi_context.wrap_socket(sock, server_hostname=self.host)
            return
        raise failure or OSError("no reachable address")


def _read_capped(response: http.client.HTTPResponse, limit: int, deadline: float) -> bytes:
    encoding = (response.getheader("Content-Encoding") or "identity").strip().lower()
    if encoding not in ("identity", "gzip"):
        raise TransportError("CONTENT_ENCODING_REJECTED")
    declared = response.getheader("Content-Length")
    if declared is not None:
        if not (declared.strip().isascii() and declared.strip().isdigit()):
            raise TransportError("INVALID_CONTENT_LENGTH")
        if int(declared) > limit:
            raise TransportError("RESPONSE_TOO_LARGE")
    decoder = zlib.decompressobj(16 + zlib.MAX_WBITS) if encoding == "gzip" else None
    chunks: list[bytes] = []
    total = 0
    wire_total = 0
    while True:
        if time.monotonic() > deadline:
            raise TransportError("TIMEOUT", transient=True)
        chunk = response.read(65536)
        if not chunk:
            break
        wire_total += len(chunk)
        if wire_total > limit:
            raise TransportError("RESPONSE_TOO_LARGE")
        if decoder is not None:
            try:
                chunk = decoder.decompress(chunk, limit + 1 - total)
            except zlib.error as exc:
                raise TransportError("MALFORMED_RESPONSE") from exc
            if decoder.unconsumed_tail:
                raise TransportError("RESPONSE_TOO_LARGE")
        total += len(chunk)
        if total > limit:
            raise TransportError("RESPONSE_TOO_LARGE")
        chunks.append(chunk)
    if decoder is not None:
        try:
            tail = decoder.flush()
        except zlib.error as exc:
            raise TransportError("MALFORMED_RESPONSE") from exc
        if not decoder.eof:
            raise TransportError("MALFORMED_RESPONSE")
        total += len(tail)
        if total > limit:
            raise TransportError("RESPONSE_TOO_LARGE")
        chunks.append(tail)
    return b"".join(chunks)


def https_sender(url: str, headers: Mapping[str, str], timeout_seconds: float, max_response_bytes: int) -> WireResponse:
    """The only function in this package that opens an outbound socket."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    addresses = _resolve_public(host)
    context = ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    connection = _PinnedConnection(host, addresses, timeout_seconds, context)
    deadline = time.monotonic() + timeout_seconds * 4
    target = (parts.path or "/") + ("?" + parts.query if parts.query else "")
    try:
        connection.request("GET", target, headers={**headers, "Connection": "close"})
        response = connection.getresponse()
        body = _read_capped(response, max_response_bytes, deadline)
        return WireResponse(int(response.status), {k.lower(): v for k, v in response.getheaders()}, body)
    finally:
        connection.close()


class HttpClient:
    """Policy layer: allowlist, pacing, budget, retries, Retry-After, redirects."""

    def __init__(self, *, allowed_hosts: Iterable[str], sender: Sender = https_sender,
                 sleeper: Callable[[float], None] = time.sleep,
                 monotonic: Callable[[], float] = time.monotonic,
                 clock: Callable[[], float] = time.time,
                 timeout_seconds: float = 20.0, max_response_bytes: int = 2_000_000,
                 max_attempts: int = 3, minimum_interval_seconds: float = 1.0,
                 backoff_base_seconds: float = 2.0, max_wait_seconds: float = 30.0,
                 max_redirects: int = 3, user_agent: str = USER_AGENT,
                 observer: Callable[[Attempt], None] | None = None,
                 budget: RequestBudget | None = None, slow_retry_ceiling_seconds: float = SLOW_RETRY_CEILING_SECONDS) -> None:
        self.allowed_hosts = tuple(sorted({host.lower() for host in allowed_hosts}))
        if not self.allowed_hosts:
            raise ValueError("allowed_hosts must not be empty")
        if not 1 <= max_attempts <= 4:
            raise ValueError("max_attempts must be between 1 and 4")
        self.sender = sender
        self.sleeper = sleeper
        self.monotonic = monotonic
        self.clock = clock
        self.timeout_seconds = timeout_seconds
        self.max_response_bytes = max_response_bytes
        self.max_attempts = max_attempts
        self.minimum_interval_seconds = minimum_interval_seconds
        self.backoff_base_seconds = backoff_base_seconds
        self.max_wait_seconds = max_wait_seconds
        self.max_redirects = max_redirects
        self.user_agent = user_agent
        self.observer = observer
        self.budget = budget
        self.slow_retry_ceiling_seconds = max(timeout_seconds, slow_retry_ceiling_seconds)
        self._last_request: float | None = None

    def _pace(self) -> None:
        if self._last_request is not None:
            remaining = self.minimum_interval_seconds - (self.monotonic() - self._last_request)
            if remaining > 0:
                self.sleeper(remaining)

    def _report(self, url: str, requested_at: float, attempt: int, started: float, *, status: int | None,
                outcome: str, body: bytes | None = None, headers: Mapping[str, str] | None = None) -> None:
        if self.observer is None:
            return
        headers = headers or {}
        self.observer(Attempt(
            url=url, requested_at=requested_at, attempt=attempt, status=status, outcome=outcome,
            byte_length=len(body) if body is not None else 0,
            elapsed_ms=int((self.monotonic() - started) * 1000),
            sha256=hashlib.sha256(body).hexdigest() if body is not None else None,
            etag=headers.get("etag"), last_modified=headers.get("last-modified")))

    def retry_timeout(self, attempt: int) -> float:
        """Time limit for attempt ``attempt`` (2, 3, ...) after the previous attempt timed out.

        A timeout shows the server is slow right now, not that it will not answer: measured from the GitHub runner on
        19 XII 2026 (10:32-11:02Z), the Sejm API answered 26% of requests within 20 s, 41% within 40 s and 44% within
        60 s; its own gateway gave up with 502 at ~60.6 s. Three fresh 20 s attempts abort three requests the server
        keeps working on; a retry that waits longer asks it less and gets more answers. Grows with the attempt
        (20, 40, 60 s for a 20 s source) up to the ceiling (65 s, just past the gateway's ~60.6 s); a source whose own
        limit is longer keeps it."""
        return min(self.timeout_seconds * attempt, self.slow_retry_ceiling_seconds)

    def _send_once(self, url: str, headers: Mapping[str, str], limit: int, attempt: int,
                   timeout_seconds: float | None = None) -> tuple[str, WireResponse, float, float]:
        """One logical attempt: follows validated redirects, each hop charged and reported."""
        timeout_seconds = timeout_seconds or self.timeout_seconds
        current = url
        for _hop in range(self.max_redirects + 1):
            validate_url(current, self.allowed_hosts)
            if self.budget is not None:
                self.budget.take(retry=attempt > 1)   # every hop of a repeated attempt is a retry
            self._pace()
            requested_at = self.clock()
            started = self.monotonic()
            try:
                wire = self.sender(current, headers, timeout_seconds, limit)
            except TransportError as exc:
                self._last_request = self.monotonic()
                self._report(current, requested_at, attempt, started, status=exc.status, outcome=exc.code)
                raise
            except ssl.SSLCertVerificationError as exc:
                self._last_request = self.monotonic()
                self._report(current, requested_at, attempt, started, status=None, outcome="TLS_VERIFICATION_FAILED")
                raise TransportError("TLS_VERIFICATION_FAILED") from exc
            except (TimeoutError, socket.timeout) as exc:
                self._last_request = self.monotonic()
                self._report(current, requested_at, attempt, started, status=None, outcome="TIMEOUT")
                raise TransportError("TIMEOUT", transient=True) from exc
            except (http.client.HTTPException, OSError) as exc:
                self._last_request = self.monotonic()
                self._report(current, requested_at, attempt, started, status=None, outcome="NETWORK_UNAVAILABLE")
                raise TransportError("NETWORK_UNAVAILABLE", transient=True) from exc
            self._last_request = self.monotonic()
            if len(wire.body) > limit:
                self._report(current, requested_at, attempt, started, status=wire.status, outcome="RESPONSE_TOO_LARGE")
                raise TransportError("RESPONSE_TOO_LARGE", status=wire.status)
            if self.budget is not None:
                self.budget.add_bytes(len(wire.body))
            if wire.status in REDIRECT_STATUS:
                self._report(current, requested_at, attempt, started, status=wire.status, outcome="REDIRECT")
                location = wire.headers.get("location")
                if not location:
                    raise TransportError("REDIRECT_WITHOUT_LOCATION", status=wire.status)
                current = urljoin(current, location)
                continue
            self._report(current, requested_at, attempt, started, status=wire.status,
                         outcome="HTTP_%d" % wire.status, body=wire.body, headers=wire.headers)
            return current, wire, requested_at, started
        raise TransportError("TOO_MANY_REDIRECTS")

    def get(self, url: str, *, accept: str = "application/json", max_response_bytes: int | None = None,
            ok_statuses: Iterable[int] = (200,), conditional: Mapping[str, str | None] | None = None,
            encoding: str = "gzip") -> Response:
        validate_url(url, self.allowed_hosts)
        limit = max_response_bytes or self.max_response_bytes
        accepted = set(ok_statuses)
        # "identity" for servers whose gzip+chunked stream ends without a clean TLS close (EC Press Corner, 25.11.2026:
        # Python ssl raised FileNotFoundError mid-body); the response is still size-capped and hashed the same way.
        headers = {"Accept": accept, "User-Agent": self.user_agent, "Accept-Encoding": "identity" if encoding == "identity" else "gzip"}
        if conditional:
            if conditional.get("etag"):
                headers["If-None-Match"] = str(conditional["etag"])
                accepted.add(304)
            if conditional.get("last_modified"):
                headers["If-Modified-Since"] = str(conditional["last_modified"])
                accepted.add(304)
        attempt = 0
        timeout_seconds = self.timeout_seconds
        while True:
            attempt += 1
            delay: float | None = None
            failure: TransportError | None = None
            try:
                final_url, wire, requested_at, started = self._send_once(url, headers, limit, attempt, timeout_seconds)
            except TransportError as exc:
                if not exc.transient:
                    exc.attempts = attempt
                    raise
                failure = exc
            else:
                if wire.status in accepted:
                    return Response(url=url, final_url=final_url, status=wire.status, headers=wire.headers,
                                    body=wire.body, sha256=hashlib.sha256(wire.body).hexdigest(), attempts=attempt,
                                    elapsed_ms=int((self.monotonic() - started) * 1000), requested_at=requested_at)
                if wire.status not in RETRYABLE_STATUS:
                    raise TransportError("HTTP_STATUS_BLOCKED", status=wire.status, attempts=attempt)
                delay = parse_retry_after(wire.headers.get("retry-after"), self.clock())
                failure = TransportError("RATE_LIMITED" if wire.status == 429 else "UPSTREAM_UNAVAILABLE",
                                         status=wire.status, retry_after=delay, transient=True)
            backoff = self.backoff_base_seconds * (2 ** (attempt - 1))
            wait = max(backoff, delay or 0.0)
            # A retry the budget cannot pay for (no retry allowance and no request left) is not attempted: the source's own
            # failure is reported instead of REQUEST_BUDGET_EXHAUSTED. A new request or a first-attempt redirect hop with no
            # request left still raises REQUEST_BUDGET_EXHAUSTED.
            unaffordable = self.budget is not None and not self.budget.can_retry
            if attempt >= self.max_attempts or wait > self.max_wait_seconds or unaffordable:
                failure.attempts = attempt
                if failure.retry_after is None and delay is not None:
                    failure.retry_after = delay
                raise failure
            # after a timeout the next attempt waits longer; after any other transient failure the usual limit
            timeout_seconds = self.retry_timeout(attempt + 1) if failure.code == "TIMEOUT" else self.timeout_seconds
            self.sleeper(wait)

    def get_json(self, url: str, **kwargs: Any) -> tuple[Any, Response]:
        response = self.get(url, **kwargs)
        if response.status in (204, 304, 404) or not response.body:
            return None, response
        if is_markup(response.body):
            raise TransportError("MARKUP_INSTEAD_OF_JSON", status=response.status, attempts=response.attempts)
        return decode_json(response.body), response
