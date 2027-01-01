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
import math
import socket
import ssl
import threading
import time
import zlib
from dataclasses import dataclass
from functools import partial
from typing import Any, Callable, Iterable, Mapping
from urllib.parse import urljoin, urlsplit

USER_AGENT = "GlobalIntelligenceSources/0.1 (local reader of official open data)"
RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})
# Longest wait for an attempt after a timeout (HttpClient.retry_timeout); a source's own longer limit is kept.
SLOW_RETRY_CEILING_SECONDS = 65.0
REDIRECT_STATUS = frozenset({301, 302, 303, 307, 308})
MAX_URL_LENGTH = 2000
# GI-035: getaddrinfo nie daje się anulować — rozwiązywanie nazw idzie w osobnym wątku i czeka się na nie najwyżej do
# końca limitu próby; jednocześnie najwyżej DNS_WORKERS takich wątków (zawieszony resolver nie tworzy kolejki: brak
# wolnego miejsca = od razu DNS_TIMEOUT)
DNS_WORKERS = 4
_DNS_SLOTS = threading.BoundedSemaphore(DNS_WORKERS)
# GI-031: Content-Length dłuższy niż tyle cyfr (bez zer wiodących) i tak przekracza każdy limit odpowiedzi
MAX_LENGTH_DIGITS = 18
# GI-182: a host with several addresses: each gets an equal share of the time left, but not less than this
MIN_ADDRESS_SECONDS = 10.0


class TransportError(RuntimeError):
    """A refused or failed fetch. ``transient`` marks conditions worth retrying later."""

    def __init__(self, code: str, *, status: int | None = None, attempts: int = 0,
                 retry_after: float | None = None, transient: bool = False, received: int = 0, phase: str | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.status = status
        self.attempts = attempts
        self.retry_after = retry_after
        self.transient = transient
        self.received = received     # bytes already read from the wire when the attempt was refused (receipts, budget)
        self.phase = phase           # GI-183/196: where a TIMEOUT or NETWORK_UNAVAILABLE stopped: connect, tls, response (no headers yet), body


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
        if self.bytes >= self.max_bytes:          # GI-047: a spent byte budget starts no further request
            raise TransportError("BYTE_BUDGET_EXHAUSTED")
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
    def bytes_left(self) -> int:
        return max(self.max_bytes - self.bytes, 0)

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
    # GI-028: cała (już ograniczona limitem odpowiedzi) sekwencja BOM + białe znaki, nie tylko 64 pierwsze bajty
    head = body[3:] if body.startswith(b"\xef\xbb\xbf") else body
    return head.lstrip(b" \t\r\n").startswith(b"<")


def decode_json(body: bytes) -> Any:
    """Strict JSON decoding of an external payload; never evaluates content. Rejected as MALFORMED_RESPONSE: NaN/Infinity
    constants, numbers that overflow to infinity (1e309, GI-029) and a name repeated within one object (GI-030: the last
    value would silently win; the same name in two different objects is fine)."""
    def reject(_value: str) -> None:
        raise ValueError("nonfinite JSON constant")

    def finite(text: str) -> float:
        value = float(text)
        if not math.isfinite(value):
            raise ValueError("JSON number overflows to infinity")
        return value

    def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in items:
            if key in result:
                raise ValueError("duplicate JSON object key")
            result[key] = value
        return result
    try:
        return json.loads(body.decode("utf-8-sig"), parse_constant=reject, parse_float=finite, object_pairs_hook=pairs)
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise TransportError("MALFORMED_RESPONSE") from exc


def _getaddrinfo_bounded(host: str, timeout: float, resolver: Callable[..., Any] | None = None) -> Any:
    """getaddrinfo with a hard wait limit (GI-035). The lookup runs in a daemon thread holding one of DNS_WORKERS slots;
    the caller waits at most ``timeout``. A lookup that never returns keeps its slot (no unbounded pool or queue); with
    every slot taken the next lookup fails at once with DNS_TIMEOUT instead of waiting."""
    resolver = resolver or socket.getaddrinfo
    if timeout <= 0 or not _DNS_SLOTS.acquire(blocking=False):
        raise TransportError("DNS_TIMEOUT", transient=True)
    outcome: dict[str, Any] = {}
    done = threading.Event()

    def work() -> None:
        try:
            outcome["infos"] = resolver(host, 443, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
        except BaseException as exc:  # noqa: BLE001 - handed to the waiting caller
            outcome["error"] = exc
        finally:
            _DNS_SLOTS.release()
            done.set()
    threading.Thread(target=work, name="gi-dns", daemon=True).start()
    if not done.wait(timeout):
        raise TransportError("DNS_TIMEOUT", transient=True)
    if "error" in outcome:
        raise outcome["error"]
    return outcome["infos"]


def _resolve_public(host: str, timeout: float = 20.0, resolver: Callable[..., Any] | None = None) -> list[tuple[int, tuple]]:
    try:
        infos = _getaddrinfo_bounded(host, timeout, resolver)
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

    def __init__(self, host: str, addresses: list[tuple[int, tuple]], timeout: float, context: ssl.SSLContext,
                 deadline: float | None = None) -> None:
        super().__init__(host, 443, timeout=timeout, context=context)
        self._gi_addresses = addresses
        self._gi_context = context
        self._gi_deadline = deadline
        self.timed_out: set[tuple[int, tuple]] = set()
        self.phase = "connect"

    def connect(self) -> None:
        failure: OSError | None = None
        for index, (family, sockaddr) in enumerate(self._gi_addresses):
            left = self.timeout if self._gi_deadline is None else min(self.timeout, self._gi_deadline - time.monotonic())
            if left <= 0:
                raise TimeoutError("attempt deadline reached before connect")
            # GI-182: a mute address (connect or TLS) used to take the whole attempt, so the next one was never tried
            share = min(left, max(left / (len(self._gi_addresses) - index), MIN_ADDRESS_SECONDS))
            until = time.monotonic() + share
            self.phase = "connect"
            sock = socket.socket(family, socket.SOCK_STREAM)
            sock.settimeout(share)
            try:
                sock.connect(sockaddr)
            except OSError as exc:
                if isinstance(exc, TimeoutError):
                    self.timed_out.add((family, sockaddr))
                sock.close()
                failure = exc
                continue
            self.phase = "tls"
            try:
                sock.settimeout(max(until - time.monotonic(), 0.001))     # TLS gets what the connection left, not a new limit
                self.sock = self._gi_context.wrap_socket(sock, server_hostname=self.host)
            except TimeoutError as exc:
                self.timed_out.add((family, sockaddr))
                sock.close()
                failure = exc
                continue
            self.phase = "response"
            return
        raise failure or OSError("no reachable address")


def _content_length(declared: str | None, limit: int) -> int | None:
    """Declared length as a bounded ASCII number (GI-031): never a ValueError from int() on thousands of digits.
    Repeated headers arrive joined by ", " and are refused like any other non-number."""
    if declared is None:
        return None
    text = declared.strip()
    if not (text.isascii() and text.isdigit()):
        raise TransportError("INVALID_CONTENT_LENGTH")
    significant = text.lstrip("0") or "0"
    if len(significant) > MAX_LENGTH_DIGITS:
        raise TransportError("RESPONSE_TOO_LARGE")
    length = int(significant)
    if length > limit:
        raise TransportError("RESPONSE_TOO_LARGE")
    return length


def _read_capped(response: http.client.HTTPResponse, limit: int, deadline: float, sock: Any = None,
                 read_timeout: float | None = None, monotonic: Callable[[], float] = time.monotonic) -> bytes:
    """Reads at most ``limit`` wire bytes and ``limit`` decoded bytes before ``deadline`` (monotonic).

    GI-033: the deadline is checked before every read and after it, the last fragment and EOF included — a body counts
    as received only if it was complete at a moment not later than the deadline; each read gets at most the time left.
    GI-032: gzip may hold several members (RFC 1952); all are decoded under one limit, a damaged or truncated member and
    trailing non-zero bytes are MALFORMED_RESPONSE, zero padding after the last member is ignored (as gzip.decompress)."""
    encoding = (response.getheader("Content-Encoding") or "identity").strip().lower()
    if encoding not in ("identity", "gzip"):
        raise TransportError("CONTENT_ENCODING_REJECTED")
    _content_length(response.getheader("Content-Length"), limit)
    gzip_mode = encoding == "gzip"
    decoder = zlib.decompressobj(16 + zlib.MAX_WBITS) if gzip_mode else None
    chunks: list[bytes] = []
    total = 0
    wire_total = 0
    padding = False

    def too_large() -> TransportError:
        return TransportError("RESPONSE_TOO_LARGE", received=wire_total)

    def decode(data: bytes) -> None:
        nonlocal decoder, total, padding
        while data:
            if padding or decoder.eof:
                if not data.strip(b"\0"):        # zero padding after a complete member
                    padding = True
                    return
                if padding:
                    raise TransportError("MALFORMED_RESPONSE", received=wire_total)
                decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)    # next gzip member
            try:
                piece = decoder.decompress(data, limit + 1 - total)
            except zlib.error as exc:
                raise TransportError("MALFORMED_RESPONSE", received=wire_total) from exc
            if decoder.unconsumed_tail:
                raise too_large()
            total += len(piece)
            if total > limit:
                raise too_large()
            chunks.append(piece)
            data = decoder.unused_data if decoder.eof else b""

    while True:
        left = deadline - monotonic()
        if left < 0:
            raise TransportError("TIMEOUT", transient=True, received=wire_total)
        if sock is not None:
            sock.settimeout(max(min(read_timeout or left, left), 0.001))
        chunk = response.read(65536)
        if monotonic() > deadline:            # also after the last fragment and after EOF
            raise TransportError("TIMEOUT", transient=True, received=wire_total + len(chunk))
        if not chunk:
            break
        wire_total += len(chunk)
        if wire_total > limit:
            raise too_large()
        if decoder is not None:
            decode(chunk)
        else:
            total += len(chunk)
            if total > limit:
                raise too_large()
            chunks.append(chunk)
    if decoder is not None:
        if not padding:
            try:
                tail = decoder.flush()
            except zlib.error as exc:
                raise TransportError("MALFORMED_RESPONSE", received=wire_total) from exc
            if not decoder.eof:
                raise TransportError("MALFORMED_RESPONSE", received=wire_total)
            total += len(tail)
            if total > limit:
                raise too_large()
            chunks.append(tail)
    return b"".join(chunks)


def https_sender(url: str, headers: Mapping[str, str], timeout_seconds: float, max_response_bytes: int, *,
                 _slow: dict[str, set[tuple[int, tuple]]] | None = None) -> WireResponse:
    """The only function in this package that opens an outbound socket."""
    # GI-034/035: one hard limit for the whole attempt — DNS, connect, TLS, request, headers and body — equal to the
    # attempt's timeout, the same bound runner.worst_run_seconds plans with (formerly timeout x 4 from after DNS).
    deadline = time.monotonic() + timeout_seconds
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    addresses = _resolve_public(host, deadline - time.monotonic())
    # GI-197: retry fast refusals first so a slow address can use the time they leave.
    # Only reorder this host's newly validated DNS answers, never reuse earlier addresses.
    if _slow and host in _slow:
        addresses.sort(key=_slow[host].__contains__)
    context = ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    connection = _PinnedConnection(host, addresses, timeout_seconds, context, deadline)
    target = (parts.path or "/") + ("?" + parts.query if parts.query else "")
    try:
        connection.request("GET", target, headers={**headers, "Connection": "close"})
        if connection.sock is not None:
            connection.sock.settimeout(max(min(timeout_seconds, deadline - time.monotonic()), 0.001))
        response = connection.getresponse()
        connection.phase = "body"
        body = _read_capped(response, max_response_bytes, deadline, sock=connection.sock, read_timeout=timeout_seconds)
        return WireResponse(int(response.status), {k.lower(): v for k, v in response.getheaders()}, body)
    except (TimeoutError, TransportError) as exc:
        if isinstance(exc, TransportError) and exc.code != "TIMEOUT":
            raise
        raise TransportError("TIMEOUT", transient=True, received=getattr(exc, "received", 0), phase=connection.phase) from exc
    except ssl.SSLCertVerificationError:
        raise                                 # a refusal, not a broken connection: _send_once names it
    except (http.client.HTTPException, OSError) as exc:
        if _slow is not None and connection.phase == "connect" and connection.timed_out:
            _slow[host] = connection.timed_out
        raise TransportError("NETWORK_UNAVAILABLE", transient=True, phase=connection.phase) from exc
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
        # GI-I33: hosts that gave a response this source accepted (its ok_statuses; JSON that decoded) — the evidence
        # that a host answers again. A run without requests, or with only failed answers from a host, proves nothing.
        self.answered_hosts: set[str] = set()
        self._last_request: float | None = None

    def _pause(self) -> float:
        """Seconds the next request still has to wait for the minimum interval (0 or less: none)."""
        return 0.0 if self._last_request is None else self.minimum_interval_seconds - (self.monotonic() - self._last_request)

    def _pace(self) -> None:
        remaining = self._pause()
        if remaining > 0:
            self.sleeper(remaining)

    def _report(self, url: str, requested_at: float, attempt: int, started: float, *, status: int | None,
                outcome: str, body: bytes | None = None, headers: Mapping[str, str] | None = None,
                byte_length: int | None = None) -> None:
        if self.observer is None:
            return
        headers = headers or {}
        self.observer(Attempt(
            url=url, requested_at=requested_at, attempt=attempt, status=status, outcome=outcome,
            byte_length=byte_length if byte_length is not None else len(body) if body is not None else 0,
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
                   timeout_seconds: float | None = None, sender: Sender | None = None) -> tuple[str, WireResponse, float, float]:
        """One logical attempt: follows validated redirects, each hop charged and reported.

        GI-034: all hops of one attempt share one limit (``timeout_seconds`` from the attempt's start), so an attempt
        never outlasts the bound runner.worst_run_seconds plans with. GI-047: each hop may read at most what is left of
        the run's byte budget; a larger answer ends the attempt as BYTE_BUDGET_EXHAUSTED. GI-048: every started wire
        request gets exactly one receipt (observer), refusals and unexpected errors included."""
        timeout_seconds = timeout_seconds or self.timeout_seconds
        attempt_deadline: float | None = None
        current = url
        for _hop in range(self.max_redirects + 1):
            validate_url(current, self.allowed_hosts)
            # V51-RUN-09: a hop for which the attempt has no time left is not sent, so it is not charged to the run either:
            # runs.requests stays the number of receipts (audit_export.retry_counts reads any difference as lost evidence).
            if attempt_deadline is not None and attempt_deadline - self.monotonic() <= max(self._pause(), 0.0):
                raise TransportError("TIMEOUT", transient=True)
            if self.budget is not None:
                self.budget.take(retry=attempt > 1)   # every hop of a repeated attempt is a retry
            self._pace()
            if attempt_deadline is None:          # the attempt's clock starts with its first wire request
                attempt_deadline = self.monotonic() + timeout_seconds
                hop_timeout = timeout_seconds
            else:
                hop_timeout = max(attempt_deadline - self.monotonic(), 0.001)    # a wait that overslept: sent and reported, then TIMEOUT
            cap = limit if self.budget is None else min(limit, self.budget.bytes_left)
            requested_at = self.clock()
            started = self.monotonic()
            reported = False

            def report(**kwargs: Any) -> None:
                nonlocal reported
                if not reported:
                    reported = True
                    self._report(current, requested_at, attempt, started, **kwargs)

            def over_cap(received: int, status: int | None) -> TransportError:
                """Past the per-hop cap: the run's byte budget if that was the tighter limit, else the response limit."""
                if self.budget is not None and cap < limit:
                    self.budget.bytes += received
                    return TransportError("BYTE_BUDGET_EXHAUSTED", status=status, received=received)
                return TransportError("RESPONSE_TOO_LARGE", status=status, received=received)
            try:
                try:
                    send = self.sender if sender is None else sender
                    wire = send(current, headers, min(timeout_seconds, hop_timeout), cap)
                except TransportError as exc:
                    self._last_request = self.monotonic()
                    if exc.code == "RESPONSE_TOO_LARGE":
                        exc = over_cap(exc.received, exc.status)
                    report(status=exc.status, outcome=exc.code, byte_length=exc.received)
                    raise exc
                except ssl.SSLCertVerificationError as exc:
                    self._last_request = self.monotonic()
                    report(status=None, outcome="TLS_VERIFICATION_FAILED")
                    raise TransportError("TLS_VERIFICATION_FAILED") from exc
                except (TimeoutError, socket.timeout) as exc:
                    self._last_request = self.monotonic()
                    report(status=None, outcome="TIMEOUT")
                    raise TransportError("TIMEOUT", transient=True) from exc
                except (http.client.HTTPException, OSError) as exc:
                    self._last_request = self.monotonic()
                    report(status=None, outcome="NETWORK_UNAVAILABLE")
                    raise TransportError("NETWORK_UNAVAILABLE", transient=True) from exc
                self._last_request = self.monotonic()
                if len(wire.body) > cap:
                    error = over_cap(len(wire.body), wire.status)
                    report(status=wire.status, outcome=error.code, byte_length=len(wire.body))
                    raise error
                if self.budget is not None:
                    try:
                        self.budget.add_bytes(len(wire.body))
                    except TransportError as exc:
                        report(status=wire.status, outcome=exc.code, body=wire.body, headers=wire.headers)
                        raise
                if wire.status in REDIRECT_STATUS:
                    report(status=wire.status, outcome="REDIRECT")
                    location = wire.headers.get("location")
                    if not location:
                        raise TransportError("REDIRECT_WITHOUT_LOCATION", status=wire.status)
                    current = urljoin(current, location)
                    continue
                report(status=wire.status, outcome="HTTP_%d" % wire.status, body=wire.body, headers=wire.headers)
                return current, wire, requested_at, started
            finally:
                if not reported:          # an unexpected error after the request started still leaves its receipt
                    self._last_request = self.monotonic()
                    report(status=None, outcome="INTERRUPTED")
        raise TransportError("TOO_MANY_REDIRECTS")

    def get(self, url: str, *, accept: str = "application/json", max_response_bytes: int | None = None,
            ok_statuses: Iterable[int] = (200,), conditional: Mapping[str, str | None] | None = None,
            encoding: str = "gzip") -> Response:
        response = self._get(url, accept=accept, max_response_bytes=max_response_bytes, ok_statuses=ok_statuses,
                             conditional=conditional, encoding=encoding)
        self._answered(response)
        return response

    def _answered(self, response: Response) -> None:
        self.answered_hosts.add((urlsplit(response.final_url).hostname or "").lower())

    def _get(self, url: str, *, accept: str = "application/json", max_response_bytes: int | None = None,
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
        # GI-197: hints belong to one logical GET, never the client or another request.
        sender = partial(https_sender, _slow={}) if self.sender is https_sender else self.sender
        attempt = 0
        timeout_seconds = self.timeout_seconds
        while True:
            attempt += 1
            delay: float | None = None
            failure: TransportError | None = None
            try:
                final_url, wire, requested_at, started = self._send_once(url, headers, limit, attempt, timeout_seconds, sender)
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
        response = self._get(url, **kwargs)
        if response.status in (204, 304, 404) or not response.body:
            self._answered(response)
            return None, response
        if is_markup(response.body):
            raise TransportError("MARKUP_INSTEAD_OF_JSON", status=response.status, attempts=response.attempts)
        data = decode_json(response.body)
        self._answered(response)
        return data, response
