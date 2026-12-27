"""Runs one source at a time: lease, journal, limits, failure handling, schedule.

Scheduling semantics follow durable_schedule.Schedule in this repository
(register, due time, lease, backoff on failure) but live in the sources store,
because the root scheduler is bound to the gated GEOFON runtime.
"""
from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import time
import traceback
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable, Mapping

from . import APP_VERSION
from .adapter import Limits, RunContext, SchemaError, SourceAdapter
from .store import FUTURE_TOLERANCE_SECONDS, Observation, SourceStore, StoreError, parse_utc, utc_text
from .transport import (SLOW_RETRY_CEILING_SECONDS, Attempt, HttpClient, RequestBudget, Sender, TransportError,
                        https_sender)

COMPONENT = "gi.sources"
MAX_FAILURE_BACKOFF_SECONDS = 6 * 3600
# The run's own ceilings (requests, bytes, time), not the source's failure: PARTIAL once something was stored.
RUN_BUDGET_ERRORS = frozenset({"REQUEST_BUDGET_EXHAUSTED", "BYTE_BUDGET_EXHAUSTED", "TIME_BUDGET_EXHAUSTED"})
# Retry-After (from the source or an adapter's own pause, e.g. ABS: a week after HTTP 429) is honoured up to 30 days,
# never years (nor an overflow in timedelta).
MAX_RETRY_AFTER_SECONDS = 30 * 86400
DEFAULT_RATE_LIMIT_BACKOFF_SECONDS = 900
SUCCESS_STATUSES = frozenset({"OK", "OK_NO_CHANGE", "PARTIAL"})
# A source the invocation did not start because its worst case would end after the invocation's deadline: not a run
# and not a failure. Its state is untouched, so it stays due and, being the most overdue, goes first next time.
DEFERRED_STATUS = "DEFERRED_CYCLE_TIME"
# Każde źródło ma własny backoff po porażce (do 6 h), choć kilka źródeł bije w ten sam host. Po awarii hosta (np. API Sejmu
# przeciążone 19 XII 2026) udany przebieg jednego źródła dowodzi, że host znów odpowiada, a pozostałe czekały do końca
# swojego backoffu: wydanie 19 XII miało luki posiedzeń (backoff do 23:52Z) i głosowań (do 19:52Z), choć procesy
# legislacyjne z tego hosta przeszły o 18:07Z, przed zamknięciem 19:45Z; tak samo 25.11, 27.11, 6.12 i 12.12.
# Dlatego pełny sukces (OK, OK_NO_CHANGE) źródła zwalnia backoff innych źródeł z tym samym hostem, których ostatni
# przebieg zawiódł transportowo (FAILED_SOURCE_UNAVAILABLE: timeout, sieć, 5xx, strona HTML dostawcy zamiast JSON-u)
# przed tym sukcesem: dostają jedną próbę w następnym cyklu. Najwyżej raz na serię porażek (zdarzenie w dzienniku),
# więc źródło z własną awarią przy zdrowym
# hoście nie jest odpytywane częściej niż raz ponad backoff; kolejna porażka liczy backoff dalej jak dotąd. Bez 429,
# Retry-After, błędów formatu i polityki: tam czekanie jest właściwe.
RELEASABLE_FAILURES = frozenset({"FAILED_SOURCE_UNAVAILABLE"})
RELEASING_SUCCESSES = frozenset({"OK", "OK_NO_CHANGE"})
BACKOFF_RELEASE_ACTION = "source.backoff.released"


def worst_run_seconds(limits: Limits, *, max_wait_seconds: float = 30.0) -> float:
    """The longest one run of a source can take: its fetch budget (no new request after it), then one request started
    just before the end of that budget with every attempt at its longest limit (HttpClient.retry_timeout: longer after a
    timeout, up to the ceiling), the pacing pause before each attempt and the longest wait between attempts (Retry-After
    is honoured up to max_wait_seconds). GI-034: the transport keeps every attempt — DNS, connect, all redirect hops and
    the body — within that attempt's limit (formerly the body alone could run to 4x the limit)."""
    ceiling = max(limits.timeout_seconds, SLOW_RETRY_CEILING_SECONDS)
    attempts = [limits.timeout_seconds] + [min(limits.timeout_seconds * attempt, ceiling)
                                           for attempt in range(2, limits.max_attempts + 1)]
    return (limits.max_fetch_seconds + sum(attempts) + max_wait_seconds * (limits.max_attempts - 1)
            + limits.minimum_interval_seconds * limits.max_attempts)
FORMAT_ERRORS = frozenset({"MALFORMED_RESPONSE", "CONTENT_ENCODING_REJECTED", "INVALID_CONTENT_LENGTH", "RESPONSE_TOO_LARGE"})


@dataclass(frozen=True)
class RunResult:
    source_id: str
    status: str
    run_id: str | None = None
    error_code: str | None = None
    counters: Mapping[str, int] | None = None
    duration_ms: int = 0

    @property
    def ok(self) -> bool:
        return self.status in SUCCESS_STATUSES


class _RunContext(RunContext):
    """Also counts observations the store already had: Counters only counts new and revised ones."""

    observations_seen = 0

    def _write_observation(self, observation: Observation) -> str:
        # liczona dopiero przy zapisie: odrzucona (także sprzeczny duplikat, GI-I35) nie dotarła do magazynu
        outcome = super()._write_observation(observation)
        self.observations_seen += 1
        return outcome

    def _tallies(self) -> Any:
        return super()._tallies(), self.observations_seen

    def _restore_tallies(self, saved: Any) -> None:
        base, self.observations_seen = saved
        super()._restore_tallies(base)

    @property
    def processed(self) -> bool:
        """At least one record or observation reached the store in this run: new, revised or unchanged."""
        return bool(self.counters.records_seen or self.observations_seen)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _failure_detail(error: BaseException) -> str:
    """Exception class, code location and, for a store refusal, what it concerns: no payload, URL parameters or source text."""
    frames = traceback.extract_tb(error.__traceback__)[-3:]
    places = ["%s:%d" % (os.path.basename(frame.filename), frame.lineno) for frame in frames]
    return "%s@%s" % (type(error).__name__, ">".join(places)) + (" " + error.detail if isinstance(error, StoreError) and error.detail else "")


def run_source(store: SourceStore, adapter: SourceAdapter, *, trigger: str,
               sender: Sender = https_sender, now: Callable[[], datetime] = utc_now,
               sleeper: Callable[[float], None] = time.sleep,
               monotonic: Callable[[], float] = time.monotonic,
               correlation_id: str | None = None, holder: str | None = None,
               answered: set[str] | None = None) -> RunResult:
    """Execute one adapter run. Safe to call again after any interruption. A finished run adds to `answered` the hosts
    that gave a response the source accepted (GI-I33: the evidence Scheduler.release_host_backoffs needs)."""
    source_id = adapter.source_id
    store.ensure_source(source_id, adapter.schedule.interval_seconds)
    state = store.source_state(source_id) or {}
    started = now()
    stamp = utc_text(started)
    if trigger == "schedule" and not state.get("enabled", 1):
        return RunResult(source_id, "SKIPPED_DISABLED")
    _due, backoff_until = planned(store, state, started)
    if backoff_until and backoff_until > stamp and (trigger == "schedule" or state.get("last_status") == "FAILED_RATE_LIMITED"):
        return RunResult(source_id, "SKIPPED_BACKOFF")
    limits = adapter.limits
    holder = holder or "%d-%s" % (os.getpid(), uuid.uuid4().hex[:12])
    lease_name = "source:" + source_id
    if not store.acquire_lease(lease_name, holder, started, limits.max_run_seconds):
        return RunResult(source_id, "SKIPPED_ALREADY_RUNNING")
    # GI-I08: everything between taking the lease and the run's own try/finally (quota read, client, context) gives the
    # lease back if it raises; the error still reaches the caller, and the next run does not wait for the lease to expire.
    try:
        # GI-049: the rolling quota is read only while holding the source's lease, so a run that finished while this one
        # waited for the lease is already counted (its fetch receipts); a run without room releases the lease it took.
        # Every rolling quota of the provider is checked; the run gets what is left in the tightest one.
        windows = ([(limits.window_seconds, limits.window_max_requests)] if limits.window_seconds and limits.window_max_requests else [])
        windows += [w for w in limits.extra_windows if w[0] > 0 and w[1] > 0]
        window_room: int | None = None     # requests left in the tightest rolling window (fetch receipts count every retry)
        # GI-I43: a receipt dated later than this comes from a clock that ran ahead; it is in no window that ends now, and
        # counting it would keep the source waiting until that date.
        until = utc_text(started + timedelta(seconds=FUTURE_TOLERANCE_SECONDS))
        for seconds, ceiling in windows:
            used = store.requests_since(source_id, utc_text(started - timedelta(seconds=seconds)), until)
            if used >= ceiling:
                store.release_lease(lease_name, holder)
                return RunResult(source_id, "SKIPPED_REQUEST_WINDOW")
            window_room = ceiling - used if window_room is None else min(window_room, ceiling - used)
        window_left = limits.max_requests_per_run if window_room is None else min(limits.max_requests_per_run, window_room)
        # retries never take a provider's rolling quota beyond its ceiling
        retries = limits.max_retries_per_run if window_room is None else min(limits.max_retries_per_run, window_room - window_left)
        run_id = uuid.uuid4().hex
        correlation = correlation_id or run_id
        budget = RequestBudget(window_left, limits.max_bytes_per_run, max_retries=retries,
                               deadline=monotonic() + limits.max_fetch_seconds, monotonic=monotonic)

        def observe(attempt: Attempt) -> None:
            store.record_fetch(run_id=run_id, source_id=source_id, url=attempt.url,
                               requested_at=utc_text(datetime.fromtimestamp(attempt.requested_at, timezone.utc)),
                               attempt=attempt.attempt, status=attempt.status, outcome=attempt.outcome,
                               byte_length=attempt.byte_length, elapsed_ms=attempt.elapsed_ms,
                               response_sha256=attempt.sha256, etag=attempt.etag, last_modified=attempt.last_modified)

        client = HttpClient(allowed_hosts=adapter.allowed_hosts, sender=sender, sleeper=sleeper, monotonic=monotonic,
                            clock=lambda: now().timestamp(), timeout_seconds=limits.timeout_seconds,
                            max_response_bytes=limits.max_response_bytes, max_attempts=limits.max_attempts,
                            minimum_interval_seconds=limits.minimum_interval_seconds, observer=observe, budget=budget)
        ctx = _RunContext(store=store, adapter=adapter, run_id=run_id, client=client, budget=budget, now=now,
                          lease=(lease_name, holder, limits.max_run_seconds), trigger=trigger)
    except BaseException:
        store.release_lease(lease_name, holder)
        raise
    clock_started = monotonic()
    status = "OK"
    error_code: str | None = None
    error_detail: str | None = None
    retry_after: float | None = None
    try:
        store.start_run(run_id=run_id, source_id=source_id, trigger=trigger, correlation_id=correlation, now=stamp,
                        app_version=APP_VERSION, parser_version=adapter.parser_version)
        store.log_event(now=stamp, log_class="operational", component=COMPONENT, action="source.run.started",
                        status="STARTED", correlation_id=correlation, subject=source_id, app_version=APP_VERSION,
                        detail={"run_id": run_id, "trigger": trigger})
        try:
            adapter.run(ctx)
        except TransportError as error:
            error_code = error.code
            retry_after = error.retry_after
            # Our own rolling quota (not the source) left this run fewer requests than one run may use.
            cut_by_window = window_left < limits.max_requests_per_run
            if error.code in RUN_BUDGET_ERRORS and not ctx.processed:
                # A cut window or previous success does not prove data arrived this run.
                status = "FAILED_SOURCE_UNAVAILABLE"
            elif error.code in RUN_BUDGET_ERRORS:
                status = "PARTIAL"
                ctx.mark_partial(error.code)
                if cut_by_window:
                    ctx.notes["request_window_left"] = window_left
            elif error.code == "RATE_LIMITED":
                status = "FAILED_RATE_LIMITED"
            elif error.code in FORMAT_ERRORS:
                status = "FAILED_SOURCE_FORMAT"
            elif error.code in ("URL_NOT_ALLOWED", "URL_PORT_NOT_ALLOWED", "ADDRESS_NOT_PUBLIC", "TOO_MANY_REDIRECTS",
                                "REDIRECT_WITHOUT_LOCATION", "TLS_VERIFICATION_FAILED", "HEADER_NOT_ALLOWED"):
                status = "FAILED_BLOCKED_BY_POLICY"
            else:
                status = "FAILED_SOURCE_UNAVAILABLE"
            if error.status is not None:
                error_detail = "http_status=%d attempts=%d" % (error.status, error.attempts)
            else:
                error_detail = "attempts=%d" % error.attempts + (" phase=%s" % error.phase if error.phase else "")
        except SchemaError as error:
            status, error_code, error_detail = "FAILED_SOURCE_FORMAT", error.code, error.where[:160]
        except (StoreError, sqlite3.Error) as error:
            status, error_code, error_detail = "FAILED_INTERNAL", getattr(error, "code", "STORE_ERROR"), _failure_detail(error)
        except Exception as error:  # noqa: BLE001 - the journal must record every outcome
            status, error_code, error_detail = "FAILED_INTERNAL", "INTERNAL_ERROR", _failure_detail(error)
        # GI-I13: observations are committed one by one, so whatever ended the adapter (success, a source error, a store
        # error or a bug), the ones it stored get their OBSERVATION_NEW entries before the run ends. When that write fails,
        # the run says so (series_changes_pending) and the next start of the source writes them (store.start_run).
        try:
            ctx.flush_series_changes()
        except (StoreError, sqlite3.Error) as error:
            ctx.notes["series_changes_pending"] = True
            if status == "OK":
                status, error_code, error_detail = "FAILED_INTERNAL", getattr(error, "code", "STORE_ERROR"), _failure_detail(error)
        counters = ctx.counters.as_dict()
        counters["requests"] = budget.requests
        counters["bytes_fetched"] = budget.bytes
        changed = bool(counters["records_new"] or counters["records_revised"] or
                       counters["observations_new"] or counters["observations_revised"] or ctx.observations_metadata or
                       ctx.links_retracted)
        if status == "OK":
            if ctx.partial_reason:
                status = "PARTIAL"
            elif not changed:
                status = "OK_NO_CHANGE"
        finished = now()
        finished_text = utc_text(finished)
        duration_ms = int((monotonic() - clock_started) * 1000)
        notes = dict(ctx.notes)
        if status == "PARTIAL":
            # The journal already counts unchanged records, but not unchanged observations.
            notes["observations_seen"] = ctx.observations_seen
        if ctx.observations_metadata:
            notes["observations_metadata_updated"] = ctx.observations_metadata   # GI-I27: not a correction, but stored
        if ctx.links_retracted:
            notes["links_retracted"] = ctx.links_retracted     # GI-I38: links no longer stated by a complete record
        if budget.expired:
            notes["time_budget_seconds"] = limits.max_fetch_seconds
        if ctx.partial_reason:
            notes["partial_reason"] = ctx.partial_reason
        if ctx.rejections:
            notes["rejections"] = ctx.rejections
        success = status in SUCCESS_STATUSES
        current = store.source_state(source_id) or {}
        interval = int(current.get("interval_seconds") or adapter.schedule.interval_seconds)
        next_backoff: str | None = None
        if success:
            # GI-I39: an inconsistent total in a fully fetched response is a gap, not an unfinished page.
            delay = adapter.schedule.partial_retry_seconds if status == "PARTIAL" and ctx.partial_retry_early else interval
            if status == "PARTIAL" and ctx.partial_retry_after is not None:
                delay = min(delay, ctx.partial_retry_after)
        else:
            failures = int(current.get("consecutive_failures") or 0) + 1
            delay = min(interval * (2 ** min(failures - 1, 6)), MAX_FAILURE_BACKOFF_SECONDS)
            wait = min(retry_after, MAX_RETRY_AFTER_SECONDS) if retry_after else None
            if status == "FAILED_RATE_LIMITED":
                delay = max(delay, int(wait or DEFAULT_RATE_LIMIT_BACKOFF_SECONDS))
            elif wait:
                delay = max(delay, int(wait))
            if wait:
                # źródło samo podało, kiedy wrócić: sukces innego źródła z tego hosta nie skraca tej przerwy
                notes["retry_after_seconds"] = int(wait)
            next_backoff = utc_text(finished + timedelta(seconds=delay))
        if status in ("OK", "OK_NO_CHANGE"):
            # rytm wydłuża tylko odpytywanie o nowe dane po pełnym sukcesie: PARTIAL ma zaległą pracę
            # (partial_retry_seconds), a porażka wraca dotychczasowym backoffem — źródło w stanie FAILED w chwili
            # zamknięcia wydania jest luką w pakiecie, więc powrót po porażce nie może czekać na rytm
            delay = quiet_delay(store, adapter, finished, delay, notes)
        # GI-I09: the result, the source state and the journal entry of the end are one transaction. An interruption
        # between them left a run recorded as OK next to the old state (last success, next due, failure streak) or
        # without its end in the journal; now it leaves the run RUNNING and the next start closes it (store.start_run).
        with store.unit():
            store.finish_run(run_id, now=finished_text, status=status, duration_ms=duration_ms, counters=counters,
                             error_code=error_code, error_detail=error_detail, notes=notes)
            ctx.acknowledge_notices(status)
            store.update_state_after_run(source_id, status=status, now=finished_text, success=success, changed=changed,
                                         next_due_at=utc_text(finished + timedelta(seconds=delay)), backoff_until=next_backoff)
            store.log_event(now=finished_text, log_class="operational", component=COMPONENT, action="source.run.finished",
                            status=status, correlation_id=correlation, subject=source_id, duration_ms=duration_ms,
                            error_code=error_code, app_version=APP_VERSION,
                            detail={"run_id": run_id, "trigger": trigger, **counters})
        if answered is not None:
            answered.update(client.answered_hosts)
        return RunResult(source_id, status, run_id, error_code, counters, duration_ms)
    finally:
        try:
            store.release_lease(lease_name, holder)
        except sqlite3.Error:
            pass


def quiet_delay(store: SourceStore, adapter: SourceAdapter, moment: datetime, delay: int, notes: dict[str, Any]) -> int:
    """Odstęp do następnego przebiegu z rytmem źródła: schedule.quiet_interval_seconds zamiast `delay`, gdy jest dłuższy,
    a adapter potwierdza ciszę w całym oknie aż do tego terminu. Tylko po pełnym sukcesie: porażki, ich backoff, statusy,
    kod wyjścia i powiadomienia bez zmian — rytm zmienia tylko to, kiedy działające źródło zostanie zapytane ponownie.
    Błąd odczytu kalendarza nie zmienia przebiegu: zostaje zwykły odstęp i ślad w notatkach (`quiet_error`)."""
    quiet = int(adapter.schedule.quiet_interval_seconds or 0)
    if quiet <= delay:
        return delay
    try:
        if not adapter.quiet(store, moment, moment + timedelta(seconds=quiet)):
            return delay
    except Exception as error:  # noqa: BLE001 - kalendarz nie może zepsuć zapisu przebiegu
        notes["quiet_error"] = type(error).__name__
        return delay
    notes["quiet_interval_seconds"] = quiet
    return quiet


def planned(store: SourceStore, state: Mapping[str, Any], now: datetime) -> tuple[str | None, str | None]:
    """next_due_at and backoff_until that hold now. GI-I43: when the run that set them ended later than now by more than
    FUTURE_TOLERANCE_SECONDS, its clock ran ahead and the source would wait for that date, so it is due at once. Only a
    pause the source asked for (429, Retry-After) keeps its length, counted from the first run of any source after the
    clock was corrected; until there is one, it stays as stored."""
    due, backoff = state.get("next_due_at"), state.get("backoff_until")
    until = utc_text(now + timedelta(seconds=FUTURE_TOLERANCE_SECONDS))
    if max(due or "", backoff or "") <= until:
        return due, backoff
    origin = store.schedule_set_by(state["source_id"])
    if origin is None or origin["finished_at"] <= until:
        return due, backoff
    if origin["status"] != "FAILED_RATE_LIMITED" and not json.loads(origin["notes_json"]).get("retry_after_seconds"):
        return None, None
    corrected = store.first_start_after(origin["position"], until)
    if not backoff or corrected is None:
        return due, backoff
    moved = utc_text(parse_utc(corrected) + (parse_utc(backoff) - parse_utc(origin["finished_at"])))
    return moved, moved


def freshness_limit(state: Mapping[str, Any], adapter: SourceAdapter) -> int:
    """Seconds after the last successful check in which the source counts as fresh. One rule for freshness() and for the
    lists of source gaps in the edition package (gi-runner: Build-CloudGiPackage.py, gi_editorial_handoff.py)."""
    limit = adapter.schedule.freshness_seconds
    interval = int(state.get("interval_seconds") or 0)
    if interval > adapter.schedule.interval_seconds:
        # The owner slowed the source down: before its next planned check, and the retry after a failed one, nothing is late.
        limit = max(limit, interval + MAX_FAILURE_BACKOFF_SECONDS)
    return limit


def freshness(state: Mapping[str, Any] | None, adapter: SourceAdapter, now: datetime) -> str:
    """FRESH, STALE, UNAVAILABLE, NEVER_FETCHED or FUTURE (last success beyond FUTURE_TOLERANCE_SECONDS ahead of now).
    Absence of new data is never implied by a failure."""
    if not state or not state.get("last_success_at"):
        if state and state.get("last_status", "") and str(state["last_status"]).startswith("FAILED"):
            return "UNAVAILABLE"
        return "NEVER_FETCHED"
    age = (now - parse_utc(state["last_success_at"])).total_seconds()
    if age < -FUTURE_TOLERANCE_SECONDS:
        return "FUTURE"
    failing = str(state.get("last_status") or "").startswith("FAILED")
    if failing:
        return "UNAVAILABLE"
    if age > freshness_limit(state, adapter):
        return "STALE"
    return "FRESH"


def coverage(state: Mapping[str, Any] | None) -> str:
    """V51 GI-068: FULL — ostatni sukces był pełny (OK/OK_NO_CHANGE); PARTIAL — po ostatnim pełnym sukcesie (albo bez
    niego) były tylko częściowe; NONE — brak sukcesu. Świeżość (freshness) mówi, czy źródło sprawdzono niedawno, to pole o
    kompletności pobranych danych; wiek samych danych to okres podany przy każdej wartości."""
    if not state or not state.get("last_success_at"):
        return "NONE"
    # The run that gave last_success_at decides, not the dates: a full run may share its second or, after the clock was set
    # back, be dated later. Without that run in the store (archived history) only the dates are left.
    if state.get("last_success_status") == "PARTIAL":
        return "PARTIAL"
    full = state.get("last_full_success_at")
    return "FULL" if full and full >= state["last_success_at"] else "PARTIAL"


class Scheduler:
    """Sequential scheduler: at most one source runs at a time, one scheduler per store."""

    LEASE = "scheduler"

    def __init__(self, store_path: Any, adapters: Mapping[str, SourceAdapter], *, sender: Sender = https_sender,
                 now: Callable[[], datetime] = utc_now, sleeper: Callable[[float], None] = time.sleep,
                 monotonic: Callable[[], float] = time.monotonic, lease_seconds: int = 1800) -> None:
        self.store_path = store_path
        self.adapters = dict(adapters)
        self.sender = sender
        self.now = now
        self.sleeper = sleeper
        self.monotonic = monotonic
        self.lease_seconds = lease_seconds
        self.holder = "%d-%s" % (os.getpid(), uuid.uuid4().hex[:12])

    def register(self, store: SourceStore) -> None:
        for adapter in self.adapters.values():
            store.ensure_source(adapter.source_id, adapter.schedule.interval_seconds)

    def due(self, store: SourceStore) -> list[str]:
        now = self.now()
        stamp = utc_text(now)
        result = []
        for state in store.source_states():
            adapter = self.adapters.get(state["source_id"])
            if adapter is None or not state["enabled"]:
                continue
            due_at, backoff_until = planned(store, state, now)
            if backoff_until and backoff_until > stamp:
                continue
            eligible = stamp
            grace = adapter.schedule.dispatch_grace_seconds
            if grace and state["last_status"] in ("OK", "OK_NO_CHANGE"):
                eligible = utc_text(now + timedelta(seconds=min(grace, state["interval_seconds"] // 10)))
            if due_at is None or due_at <= eligible:
                result.append((due_at or "", state["source_id"]))
        return [source_id for _due, source_id in sorted(result)]

    def acquire(self, store: SourceStore) -> bool:
        return store.acquire_lease(self.LEASE, self.holder, self.now(), self.lease_seconds)

    def release(self, store: SourceStore) -> None:
        store.release_lease(self.LEASE, self.holder)

    def run_one(self, store: SourceStore, source_id: str, trigger: str, correlation_id: str | None = None) -> RunResult:
        adapter = self.adapters.get(source_id)
        if adapter is None:
            return RunResult(source_id, "UNKNOWN_SOURCE")
        started = utc_text(self.now())
        answered: set[str] = set()
        result = run_source(store, adapter, trigger=trigger, sender=self.sender, now=self.now, sleeper=self.sleeper,
                            monotonic=self.monotonic, correlation_id=correlation_id, answered=answered)
        if result.status in RELEASING_SUCCESSES:
            try:  # zwolnienie backoffu innych źródeł nie może zmienić wyniku tego przebiegu
                self.release_host_backoffs(store, adapter, started, answered_hosts=answered, correlation_id=correlation_id)
            except Exception as error:  # noqa: BLE001
                with contextlib.suppress(Exception):
                    store.log_event(now=utc_text(self.now()), log_class="operational", component=COMPONENT,
                                    action=BACKOFF_RELEASE_ACTION, status="ERROR", correlation_id=correlation_id or uuid.uuid4().hex,
                                    subject=source_id, error_code=type(error).__name__, app_version=APP_VERSION)
        return result

    def release_host_backoffs(self, store: SourceStore, adapter: SourceAdapter, started: str, *,
                              answered_hosts: Iterable[str] = (), correlation_id: str | None = None) -> list[str]:
        """After a complete success of `adapter` (its run started at `started`): every other enabled source sharing a host
        that answered that run (`answered_hosts`: a response the source accepted), in backoff after a transport failure
        (RELEASABLE_FAILURES) that ended by `started`, without Retry-After and not yet released in its current failure
        streak, becomes due now. Returns the released source ids.

        GI-I33: only an answer is evidence that a host is back. A run without requests (NBP gold already up to date) or a
        multi-host run answered only by another host released the backoff before, and the one release per failure streak
        was spent without any evidence."""
        hosts = {host.lower() for host in answered_hosts} & {host.lower() for host in adapter.allowed_hosts}
        if not hosts:
            return []
        stamp = utc_text(self.now())
        released = []
        for state in store.source_states():
            other = self.adapters.get(state["source_id"])
            if other is None or other.source_id == adapter.source_id or not state["enabled"]:
                continue
            shared = sorted(hosts & {host.lower() for host in other.allowed_hosts})
            backoff = state["backoff_until"]
            if not shared or state["last_status"] not in RELEASABLE_FAILURES or not backoff or backoff <= stamp:
                continue
            last = store.runs(other.source_id, 1)
            if (not last or last[0]["status"] not in RELEASABLE_FAILURES or not last[0]["finished_at"]
                    or last[0]["finished_at"] > started):
                continue
            try:
                notes = json.loads(last[0]["notes_json"] or "{}")
            except ValueError:
                notes = {}
            if not isinstance(notes, dict) or notes.get("retry_after_seconds"):
                continue
            if store.event_since(BACKOFF_RELEASE_ACTION, other.source_id, state["last_success_at"] or "", status="OK"):
                continue          # już zwolnione w tej serii porażek: dalej zwykły backoff
            if store.release_backoff(other.source_id, expected_backoff_until=backoff, now=stamp):
                store.log_event(now=stamp, log_class="operational", component=COMPONENT, action=BACKOFF_RELEASE_ACTION,
                                status="OK", correlation_id=correlation_id or uuid.uuid4().hex, subject=other.source_id,
                                app_version=APP_VERSION,
                                detail={"by": adapter.source_id, "hosts": shared, "backoff_until": backoff,
                                        "failed_run_id": last[0]["run_id"], "error_code": last[0]["error_code"]})
                released.append(other.source_id)
        return released

    def run_due(self, store: SourceStore, *, max_runs: int = 0, deadline_seconds: float | None = None) -> list[RunResult]:
        """Run the due sources one after another (the caller holds the scheduler lease). With deadline_seconds, a source
        whose worst case (worst_run_seconds) would end after the deadline is not started: it is reported as
        DEFERRED_CYCLE_TIME and stays due. A caller with a hard time limit (the cycle) then never has to kill the
        invocation half way, which would lose every result and leave the remaining sources unrun."""
        stop_at = None if deadline_seconds is None else self.monotonic() + deadline_seconds
        due = self.due(store)
        results = []
        for source_id in (due[:max_runs] if max_runs else due):
            adapter = self.adapters.get(source_id)
            if stop_at is not None and adapter is not None and self.monotonic() + worst_run_seconds(adapter.limits) > stop_at:
                results.append(RunResult(source_id, DEFERRED_STATUS))
                continue
            results.append(self.run_one(store, source_id, "schedule"))
        return results

    def tick(self, store: SourceStore, *, max_runs: int = 1) -> list[RunResult]:
        """Run up to max_runs due sources, sequentially. Returns [] when another scheduler holds the lease."""
        if not self.acquire(store):
            return []
        results = []
        for source_id in self.due(store)[:max_runs]:
            results.append(self.run_one(store, source_id, "schedule"))
        return results
