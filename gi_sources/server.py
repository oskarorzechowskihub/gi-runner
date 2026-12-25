"""Loopback-only local application: read API, manual refresh and the web views.

Security posture mirrors server.py in the repository root: bound to 127.0.0.1,
exact Host check, same-origin Origin for writes, CSRF token, strict CSP, no
request or source text in logs. It is a private single-user tool, not an
authenticated public service.
"""
from __future__ import annotations

import errno
import json
import queue
import re
import secrets
import socket
import sqlite3
import sys
import threading
import time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import parse_qs, unquote, urlsplit

from . import APP_VERSION
from .adapter import SourceAdapter
from .api import PREFIX, Api
from .runner import COMPONENT, Scheduler, utc_now
from .store import SourceStore, StoreError, is_store_failure, utc_text

WEB = Path(__file__).resolve().parent / "web"
STATIC = {"/": ("index.html", "text/html; charset=utf-8"), "/index.html": ("index.html", "text/html; charset=utf-8"),
          "/app.js": ("app.js", "text/javascript; charset=utf-8"), "/styles.css": ("styles.css", "text/css; charset=utf-8")}
MAX_BODY = 4096
# GI-044: the shape of every token this server issues (secrets.token_urlsafe(32)): anything else is refused before the
# constant-time compare, which raises TypeError on non-ASCII text
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; "
       "object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")


class HttpError(Exception):
    def __init__(self, status: int, code: str, message: str = "") -> None:
        super().__init__(code)
        self.status, self.code, self.message = status, code, message


class Worker(threading.Thread):
    """The only writer: serves manual requests first, then scheduled runs, one at a time."""

    def __init__(self, store_path: Path, adapters: Mapping[str, SourceAdapter], *, auto: bool, tick_seconds: float = 20.0) -> None:
        super().__init__(name="gi-sources-worker", daemon=True)
        self.store_path = store_path
        self.scheduler = Scheduler(store_path, adapters)
        self.auto = auto
        self.tick_seconds = tick_seconds
        self.requests: "queue.Queue[tuple[str, str]]" = queue.Queue(maxsize=50)
        self.stop_event = threading.Event()
        self.current: str | None = None
        self.holds_schedule = False
        self.queued: set[str] = set()
        self.lock = threading.Lock()

    def snapshot(self) -> dict[str, Any]:
        """GI-046: the running source and the queue read under the same lock as their changes (request, run), so a reader
        never iterates the set while the worker or another request changes it; serialization happens after release."""
        with self.lock:
            return {"auto": self.auto, "running": self.current, "queued": sorted(self.queued)}

    def request(self, source_id: str, correlation_id: str) -> bool:
        with self.lock:
            if source_id in self.queued or self.current == source_id:
                return False
            try:
                self.requests.put_nowait((source_id, correlation_id))
            except queue.Full:
                return False
            self.queued.add(source_id)
            return True

    def stop(self, timeout: float = 5.0) -> None:
        """Ends the wait for the next request at once and lets the thread give the schedule lease back; left behind, the lease
        keeps the next start from collecting for up to half an hour. A run in progress is not waited for beyond `timeout`."""
        self.stop_event.set()
        try:
            self.requests.put_nowait(("", ""))
        except queue.Full:
            pass                                            # then get() returns at once anyway
        self.join(timeout)

    def run(self) -> None:
        with SourceStore(self.store_path) as store:
            self.scheduler.register(store)
            while not self.stop_event.is_set():
                try:
                    source_id, correlation = self.requests.get(timeout=self.tick_seconds if self.auto else 2.0)
                except queue.Empty:
                    source_id = None
                if self.stop_event.is_set():
                    break
                try:
                    if source_id:
                        with self.lock:
                            self.queued.discard(source_id)
                            self.current = source_id
                        self.scheduler.run_one(store, source_id, "manual", correlation)
                    elif self.auto:
                        self.holds_schedule = self.scheduler.acquire(store)
                        if self.holds_schedule:
                            due = self.scheduler.due(store)
                            if due:
                                with self.lock:
                                    self.current = due[0]
                                self.scheduler.run_one(store, due[0], "schedule")
                except Exception as error:  # noqa: BLE001 - the worker must survive any single failure
                    print(json.dumps({"workerFailure": type(error).__name__}), file=sys.stderr, flush=True)
                    time.sleep(5)
                finally:
                    with self.lock:
                        self.current = None
            if self.holds_schedule:
                self.scheduler.release(store)


class PortInUse(OSError):
    """The bind itself found the port taken: by another program, or for about a minute by connections of the previous run.
    The store is not opened then."""


class App(ThreadingHTTPServer):
    # Bursts from local views should not wait for TCP retransmission before accept().
    request_queue_size = max(16, ThreadingHTTPServer.request_queue_size)
    daemon_threads = True
    allow_reuse_address = False

    def __init__(self, port: int, store_path: Path, adapters: Mapping[str, SourceAdapter], *, auto: bool) -> None:
        self.store_path = Path(store_path)
        self.adapters = dict(adapters)
        self.api = Api(self.store_path, self.adapters)
        self.sessions: dict[str, tuple[str, float]] = {}
        self.session_lock = threading.Lock()
        self.worker = Worker(self.store_path, self.adapters, auto=auto)
        super().__init__(("127.0.0.1", port), Handler)
        self.origin = "http://127.0.0.1:%d" % self.server_port
        # Exact loopback names only; anything else (including rebinding hostnames) is refused.
        self.hosts = frozenset({"127.0.0.1:%d" % self.server_port, "localhost:%d" % self.server_port})

    def server_bind(self) -> None:
        try:
            super().server_bind()
        except OSError as error:
            if error.errno == errno.EADDRINUSE or getattr(error, "winerror", None) == 10048:
                raise PortInUse(*error.args) from error
            raise

    def server_activate(self) -> None:
        # TCPServer has bound the port and will close it if initialization fails.
        with SourceStore(self.store_path) as store:      # creates the store on first start
            for adapter in self.adapters.values():
                store.ensure_source(adapter.source_id, adapter.schedule.interval_seconds)
            if not store.integrity():
                raise StoreError("STORE_INTEGRITY_FAILED")
        super().server_activate()


class Handler(BaseHTTPRequestHandler):
    server: App
    server_version = "GI-Sources/" + APP_VERSION
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def respond(self, status: int, data: Any = None, content_type: str = "application/json; charset=utf-8",
                extra: Mapping[str, str] | None = None) -> None:
        body = data if isinstance(data, bytes) else json.dumps(       # GI-I26: never NaN/Infinity on the wire
            data if data is not None else {}, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", CSP)
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def guard(self, post: bool = False) -> None:
        hosts = self.headers.get_all("Host") or []
        if len(hosts) != 1 or hosts[0] not in self.server.hosts:
            raise HttpError(403, "HOST_REJECTED")
        origins = self.headers.get_all("Origin") or []
        if len(origins) > 1 or (origins and origins[0] != "http://" + hosts[0]) or (post and not origins):
            raise HttpError(403, "ORIGIN_REJECTED")
        if self.headers.get("Sec-Fetch-Site") not in (None, "same-origin", "none"):
            raise HttpError(403, "CROSS_SITE_REJECTED")

    def params(self) -> tuple[str, dict[str, str]]:
        parsed = urlsplit(self.path)
        if parsed.scheme or parsed.netloc or len(self.path) > 2048:
            raise HttpError(400, "INVALID_PATH")
        if "\\" in parsed.path or ".." in parsed.path:
            raise HttpError(404, "NOT_FOUND")
        try:
            values = parse_qs(parsed.query, keep_blank_values=True, max_num_fields=12, strict_parsing=bool(parsed.query))
        except ValueError as exc:
            raise HttpError(400, "INVALID_QUERY") from exc
        if any(len(value) != 1 for value in values.values()):
            raise HttpError(400, "DUPLICATE_PARAMETER")
        return unquote(parsed.path), {key: value[0] for key, value in values.items()}

    def session(self) -> tuple[str, str]:
        cookie = SimpleCookie()
        try:
            cookie.load(self.headers.get("Cookie", ""))
            sid = cookie["gi_sources_session"].value if "gi_sources_session" in cookie else None
        except Exception:  # noqa: BLE001
            sid = None
        now = time.time()
        with self.server.session_lock:
            current = self.server.sessions.get(sid) if sid else None
            if current and current[1] > now:
                return sid, current[0]
            self.server.sessions = {key: value for key, value in self.server.sessions.items() if value[1] > now}
            if len(self.server.sessions) >= 200:
                raise HttpError(403, "SESSION_LIMIT")
            sid, token = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
            self.server.sessions[sid] = (token, now + 12 * 3600)
            return sid, token

    def csrf(self) -> None:
        cookie = SimpleCookie()
        try:
            cookie.load(self.headers.get("Cookie", ""))
            sid = cookie["gi_sources_session"].value if "gi_sources_session" in cookie else None
        except Exception:  # noqa: BLE001
            sid = None
        with self.server.session_lock:
            session = self.server.sessions.get(sid) if sid else None
        tokens = self.headers.get_all("X-CSRF-Token") or []
        # GI-044: a token of another shape (non-ASCII, empty, too long) is refused like a wrong one — 403, never a TypeError
        # from compare_digest (500); the token itself is never logged or echoed
        if (not session or session[1] < time.time() or len(tokens) != 1 or not _TOKEN.fullmatch(tokens[0])
                or not secrets.compare_digest(tokens[0].encode("ascii"), session[0].encode("ascii"))):
            raise HttpError(403, "CSRF_REJECTED")

    def body(self) -> dict[str, Any]:
        if self.headers.get("Transfer-Encoding") is not None:
            raise HttpError(400, "TRANSFER_ENCODING_REJECTED")
        if self.headers.get("Content-Type", "").lower() not in ("application/json", "application/json; charset=utf-8"):
            raise HttpError(400, "JSON_CONTENT_TYPE_REQUIRED")
        sizes = self.headers.get_all("Content-Length") or []
        # ASCII digits only: a Latin-1 header byte 0xB2 decodes to "²", which isdigit() accepts and int() refuses.
        # GI-043: the length is bounded before int() — 5000 ASCII digits made int() raise ValueError (a 500).
        size = sizes[0].strip() if len(sizes) == 1 else ""
        significant = size.lstrip("0") or "0"
        if not (size.isascii() and size.isdigit()) or len(significant) > len(str(MAX_BODY)) or int(significant) > MAX_BODY:
            raise HttpError(400, "CONTENT_LENGTH_INVALID")
        length = int(significant)
        self.connection.settimeout(5)
        try:
            raw = self.rfile.read(length)
        except (TimeoutError, OSError) as exc:
            raise HttpError(400, "BODY_INCOMPLETE") from exc
        # GI-045: exactly the declared bytes — a client that sends "{}" after declaring 10 and closes its side is refused
        # before parsing, so a short valid JSON is never taken as the whole request
        if len(raw) != length:
            raise HttpError(400, "BODY_INCOMPLETE")
        try:
            data = json.loads(raw.decode("utf-8")) if raw else {}
        except (ValueError, UnicodeError, RecursionError) as exc:
            raise HttpError(400, "INVALID_JSON") from exc
        if not isinstance(data, dict):
            raise HttpError(400, "INVALID_JSON")
        return data

    def audit(self, action: str, subject: str, correlation: str, detail: Mapping[str, Any]) -> None:
        with SourceStore(self.server.store_path) as store:
            store.log_event(now=utc_text(utc_now()), log_class="audit", component=COMPONENT + ".api", action=action,
                            status="ACCEPTED", correlation_id=correlation, subject=subject, app_version=APP_VERSION,
                            detail=detail)

    def _client_reset(self) -> bool:
        # EOF alone can be a valid HTTP half-close. Only abandon a confirmed reset.
        return self.connection.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR) == errno.ECONNRESET

    def get(self) -> None:
        self.guard()
        route, query = self.params()
        if route == PREFIX + "/session":
            if query:
                raise HttpError(400, "UNKNOWN_PARAMETER")
            sid, token = self.session()
            worker = self.server.worker.snapshot()
            return self.respond(200, {"csrfToken": token, "auto": worker["auto"], "running": worker["running"],
                                      "note": "Aplikacja lokalna jednego użytkownika, dostępna tylko z tego komputera."},
                                extra={"Set-Cookie": "gi_sources_session=%s; Path=/; HttpOnly; SameSite=Strict" % sid})
        if route.startswith(PREFIX + "/"):
            if route == PREFIX + "/search":
                status, payload = self.server.api.get(route, query, reset=self._client_reset)
            else:
                status, payload = self.server.api.get(route, query)
            if status == 200 and route == PREFIX + "/status":
                payload["data"]["worker"] = self.server.worker.snapshot()
            return self.respond(status, payload)
        if route == "/favicon.ico":
            return self.respond(204, b"", "image/x-icon")
        if route in STATIC and not query:
            name, content_type = STATIC[route]
            path = WEB / name
            if not path.is_file():
                raise HttpError(404, "ASSET_NOT_FOUND")
            return self.respond(200, path.read_bytes(), content_type)
        raise HttpError(404, "NOT_FOUND")

    def post(self) -> None:
        self.guard(post=True)
        route, query = self.params()
        if query:
            raise HttpError(400, "UNKNOWN_PARAMETER")
        self.csrf()
        data = self.body()
        correlation = secrets.token_hex(16)
        parts = route.removeprefix(PREFIX + "/").split("/")
        if len(parts) == 3 and parts[0] == "sources" and parts[1] in self.server.adapters:
            source_id = parts[1]
            if parts[2] == "refresh" and not data:
                accepted = self.server.worker.request(source_id, correlation)
                self.audit("source.refresh.requested", source_id, correlation, {"accepted": accepted})
                return self.respond(202 if accepted else 409,
                                    {"accepted": accepted, "correlation_id": correlation,
                                     "message": "Odświeżenie przyjęte." if accepted else "To źródło już czeka na odświeżenie albo właśnie się odświeża."})
            if parts[2] == "settings" and set(data) <= {"enabled", "interval_seconds"} and data:
                enabled = data.get("enabled")
                interval = data.get("interval_seconds")
                if enabled is not None and not isinstance(enabled, bool):
                    raise HttpError(400, "INVALID_SETTINGS")
                if interval is not None and (isinstance(interval, bool) or not isinstance(interval, int) or not 300 <= interval <= 7 * 86400):
                    raise HttpError(400, "INVALID_SETTINGS", "Odstęp musi mieć od 5 minut do 7 dni.")
                with SourceStore(self.server.store_path) as store:
                    store.configure_source(source_id, enabled=enabled, interval_seconds=interval)
                self.audit("source.settings.changed", source_id, correlation, dict(data))
                return self.respond(200, {"saved": True, "correlation_id": correlation})
        if route == PREFIX + "/poland/sejm/votings/fetch-votes" and set(data) == {"sitting", "number"}:
            sitting, number = data["sitting"], data["number"]
            if any(isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 9999 for value in (sitting, number)):
                raise HttpError(400, "INVALID_VOTING")
            with SourceStore(self.server.store_path) as store, store.unit():
                # Read and write in one BEGIN IMMEDIATE unit: a concurrent request or the worker's
                # _dequeue cannot slip between them, so no queued voting is lost or resurrected.
                wanted = store.checkpoint("sejm-votings", "priority_details") or []
                if [sitting, number] not in wanted:
                    store.set_checkpoint("sejm-votings", "priority_details", ([[sitting, number]] + wanted)[:20], utc_text(utc_now()))
            accepted = self.server.worker.request("sejm-votings", correlation)
            self.audit("voting.votes.requested", "sejm-votings", correlation, {"sitting": sitting, "number": number})
            return self.respond(202, {"accepted": accepted, "correlation_id": correlation})
        raise HttpError(404, "NOT_FOUND")

    def dispatch(self, handler: Any) -> None:
        self.close_connection = True
        try:
            self._dispatch(handler)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            # The client can also disconnect while we send an error response.
            pass

    def _dispatch(self, handler: Any) -> None:
        try:
            handler()
        except HttpError as error:
            self.respond(error.status, {"error": error.code, "message": error.message})
        except StoreError as error:
            self.respond(503, {"error": error.code, "message": "Magazyn danych jest chwilowo niedostępny."})
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            raise
        except Exception as error:  # noqa: BLE001
            print(json.dumps({"failureType": type(error).__name__}), file=sys.stderr, flush=True)
            if isinstance(error, sqlite3.DatabaseError) and is_store_failure(error):       # as Api.get
                self.respond(503, {"error": "STORE_ERROR", "message": "Magazyn danych jest chwilowo niedostępny."})
                return
            self.respond(500, {"error": "INTERNAL_ERROR", "message": "Nie udało się obsłużyć żądania."})

    def do_GET(self) -> None:
        self.dispatch(self.get)

    def do_HEAD(self) -> None:
        self.dispatch(self.get)

    def do_POST(self) -> None:
        self.dispatch(self.post)

    def unsupported(self) -> None:
        self.guard()
        self.respond(405, {"error": "METHOD_NOT_ALLOWED"}, extra={"Allow": "GET, HEAD, POST"})

    def do_PUT(self) -> None:
        self.dispatch(self.unsupported)

    def do_PATCH(self) -> None:
        self.dispatch(self.unsupported)

    def do_DELETE(self) -> None:
        self.dispatch(self.unsupported)

    def do_OPTIONS(self) -> None:
        self.dispatch(self.unsupported)


def make_app(port: int, store_path: Path, adapters: Mapping[str, SourceAdapter], *, auto: bool = True) -> App:
    return App(port, store_path, adapters, auto=auto)


def serve(store_path: Path, adapters: Mapping[str, SourceAdapter], *, port: int = 8911, auto: bool = True) -> int:
    try:
        app = make_app(port, store_path, adapters, auto=auto)
    except PortInUse:
        print(json.dumps({"error": "PORT_IN_USE", "port": port}), file=sys.stderr, flush=True)
        return 1
    app.worker.start()
    print(json.dumps({"url": app.origin, "store": str(app.store_path), "auto": auto,
                      "dataNature": "REAL_PUBLIC_SOURCES", "pid": __import__("os").getpid()}), flush=True)
    try:
        app.serve_forever(poll_interval=0.3)
    except KeyboardInterrupt:
        pass
    finally:
        app.server_close()
        app.worker.stop()
    return 0
