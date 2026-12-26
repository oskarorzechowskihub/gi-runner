"""Common contract for source adapters and the context a run executes in.

Every source is an independent unit: its own identifier, allowlist, limits,
schedule, checkpoints, state and tests. An adapter only talks to the outside
world through RunContext, which enforces the limits and records provenance.
"""
from __future__ import annotations

import math
import re
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from fnmatch import fnmatchcase
from html.parser import HTMLParser
from typing import Any, Callable, Iterable, Iterator, Mapping
from urllib.parse import SplitResult, urlsplit
from zoneinfo import ZoneInfo

from .store import Link, Observation, Record, Series, SourceStore, StoreError, utc_text
from .transport import HttpClient, RequestBudget, Response, TransportError

WARSAW = ZoneInfo("Europe/Warsaw")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_LOCAL_DATETIME = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?$")


class SchemaError(ValueError):
    """The source returned a shape the parser does not accept."""

    def __init__(self, code: str, where: str = "") -> None:
        super().__init__(code + (":" + where if where else ""))
        self.code = code
        self.where = where


@dataclass(frozen=True)
class Rights:
    """Reuse conditions recorded with every record of a source."""

    ref: str                       # pointer to the reviewed decision or the observed notice
    attribution: str
    terms_url: str
    public_projection: str         # ALLOW, LINK_ONLY, DENY_PENDING_REVIEW
    note: str = ""
    raw_body_storage: bool = False


@dataclass(frozen=True)
class Limits:
    minimum_interval_seconds: float = 1.0
    timeout_seconds: float = 20.0
    max_response_bytes: int = 2_000_000
    max_requests_per_run: int = 60
    max_bytes_per_run: int = 30_000_000
    max_attempts: int = 3
    # repeats after transient failures, on top of max_requests_per_run (never beyond a rolling window below): without them
    # a run that needs exactly max_requests_per_run requests could not retry at all
    max_retries_per_run: int = 2
    max_run_seconds: int = 900
    # Run time budget: after this many seconds the run starts no new request and ends PARTIAL (checkpoints hold the
    # position, the source is due again after partial_retry_seconds). A request already started may still finish
    # with its retries (HttpClient: at most ~2 min). Keeps one slow source from taking the whole cycle.
    max_fetch_seconds: int = 240
    window_seconds: int = 0        # optional rolling request ceiling across runs
    window_max_requests: int = 0
    # further rolling ceilings across runs, e.g. ((43200, 900), (604800, 9000)) for documented 12 h / 7 day quotas
    extra_windows: tuple[tuple[int, int], ...] = ()


@dataclass(frozen=True)
class SchedulePolicy:
    interval_seconds: int          # default cadence; the owner can change it per source
    # Longer than this since the last successful check => STALE. A few missed checks at the cadence above, however rarely the
    # source publishes: annual data stay fresh while the checks succeed, and their age is the period given with each value.
    freshness_seconds: int
    partial_retry_seconds: int = 300
    dispatch_grace_seconds: int = 0  # eligible slightly early after a complete success
    # Rytm źródła: odstęp na czas, w którym własny kalendarz źródła wyklucza publikację (SourceAdapter.quiet), np.
    # głosowania Sejmu poza dniami posiedzeń. Każde zapytanie może zawisnąć po stronie serwera, więc odpytywanie, które
    # nie może przynieść danych, dokłada tylko porażek. 0 = źródło bez rytmu; nigdy nie skraca odstępu.
    quiet_interval_seconds: int = 0


class SourceAdapter:
    """Base class. Subclasses set the descriptors and implement run()."""

    source_id = ""
    title = ""
    publisher = ""
    homepage = ""
    documentation_url = ""
    allowed_hosts: tuple[str, ...] = ()
    parser_version = "1"
    rights: Rights
    limits = Limits()
    schedule: SchedulePolicy
    domain = ""                    # grouping in the UI: poland-parliament, poland-law, economy...
    # GI-I36: what the source dates. OBSERVATION: a published_at it gives belongs to that value. DATASET: it dates only the
    # whole dataset or answer (WDI lastupdated, BDL lastUpdate, Eurostat updated) — kept with the series as
    # metadata.dataset_updated_at, never as a value's publication date; published_at of such series (also one stored
    # before) is not shown as one (comparison.publication).
    observation_dates = "OBSERVATION"

    def run(self, ctx: "RunContext") -> None:
        raise NotImplementedError

    def quiet(self, store: SourceStore, start: datetime, end: datetime) -> bool:
        """True tylko, gdy kalendarz źródła wyklucza nowe dane w całym oknie [start, end] i źródło nie ma zaległej
        pracy; wtedy runner odpytuje je co schedule.quiet_interval_seconds. Brak pewności = False (zwykły odstęp)."""
        return False

    def cite(self, accessed: str | None = None) -> str:
        """The notice to show with the data. `accessed` = UTC time of the fetch behind it, for the sources whose required
        citation names the day of access; without it the notice stands as it is, never with an invented date."""
        return self.rights.attribution

    def descriptor(self) -> dict[str, Any]:
        return {
            "source_id": self.source_id, "title": self.title, "publisher": self.publisher,
            "homepage": self.homepage, "documentation_url": self.documentation_url,
            "allowed_hosts": list(self.allowed_hosts), "parser_version": self.parser_version,
            "domain": self.domain,
            "rights": {"ref": self.rights.ref, "attribution": self.rights.attribution,
                       "terms_url": self.rights.terms_url, "public_projection": self.rights.public_projection,
                       "note": self.rights.note, "raw_body_storage": self.rights.raw_body_storage},
            "limits": {"minimum_interval_seconds": self.limits.minimum_interval_seconds,
                       "max_requests_per_run": self.limits.max_requests_per_run,
                       "max_response_bytes": self.limits.max_response_bytes},
            "schedule": {"default_interval_seconds": self.schedule.interval_seconds,
                         "freshness_seconds": self.schedule.freshness_seconds},
        }


@dataclass
class Counters:
    records_seen: int = 0
    records_new: int = 0
    records_revised: int = 0
    records_unchanged: int = 0
    observations_new: int = 0
    observations_revised: int = 0
    rejected: int = 0

    def as_dict(self) -> dict[str, int]:
        return dict(self.__dict__)


# Outcomes of put_record after which the store does not hold this version of the record as the current one: a second, different
# copy in the same answer, or a stale copy at the source. The links such a copy states (or no longer states) prove nothing.
NOT_KEPT = frozenset({"REJECTED", "OLDER_VERSION"})


class RunContext:
    """Everything an adapter may do during one run."""

    def __init__(self, *, store: SourceStore, adapter: SourceAdapter, run_id: str, client: HttpClient,
                 budget: RequestBudget, now: Callable[[], datetime],
                 lease: tuple[str, str, int] | None = None, trigger: str = "manual") -> None:
        self.store = store
        self.adapter = adapter
        self.run_id = run_id
        self.trigger = trigger             # "schedule" or who asked for this run
        self.client = client
        self.budget = budget
        self._now = now
        self.counters = Counters()
        self.notes: dict[str, Any] = {}
        self._pending_notices: dict[str, str] = {}
        self.rejections: list[dict[str, str]] = []
        self.partial_reason: str | None = None
        self.partial_retry_early = True
        self.partial_retry_after: int | None = None      # R70-01: seconds to the next run, when sooner than the policy says
        self._series_updates: dict[str, tuple[str, str]] = {}
        self.observations_metadata = 0     # GI-I27: versions that only filled in or corrected metadata
        self.links_retracted = 0           # GI-I38: links a complete source record no longer states
        # GI-I35: observations of the open outermost unit, by (series, period, response), written when the unit ends
        self._pending: dict[tuple[str, str, str], list[Observation]] | None = None
        # V51 R40-02: (content digest, stated last change) of every record this run kept, by (canonical_id, response)
        self._records_put: dict[tuple[str, str], tuple[str, str | None]] = {}
        self._series_read: set[str] = set()      # R52-GI-131: series that this run read a value for, new or not
        # (name, holder, ttl_seconds) of the source lease the runner took for this run; renewed while the run works
        self._lease = lease
        self._lease_renewed = now() if lease else None

    # ---------------------------------------------------------------- clock

    def now(self) -> datetime:
        return self._now()

    def now_text(self) -> str:
        return utc_text(self._now())

    def today_warsaw(self) -> date:
        return self._now().astimezone(WARSAW).date()

    # ---------------------------------------------------------------- fetch

    def get_json(self, url: str, *, max_response_bytes: int | None = None,
                 ok_statuses: Iterable[int] = (200,)) -> tuple[Any, Response]:
        self._keep_lease()
        return self.client.get_json(url, max_response_bytes=max_response_bytes, ok_statuses=ok_statuses)

    def get_bytes(self, url: str, *, accept: str, max_response_bytes: int | None = None,
                  conditional: Mapping[str, str | None] | None = None) -> Response:
        self._keep_lease()
        return self.client.get(url, accept=accept, max_response_bytes=max_response_bytes, conditional=conditional,
                               encoding=getattr(self.adapter, "accept_encoding", "gzip"))

    def can_fetch(self, reserve: int = 0) -> bool:
        return self.budget.remaining > reserve

    def _keep_lease(self) -> None:
        """Extend the source lease while the run is working (a third of its TTL at most between renewals), so a run
        that outlives one TTL is never taken over by another process. A lease already taken over stops this run.
        Only outside a unit: a renewal inside one would be undone by its rollback."""
        if self._lease is None or self._lease_renewed is None or self.store._depth:
            return
        name, holder, ttl_seconds = self._lease
        moment = self._now()
        if 0 <= (moment - self._lease_renewed).total_seconds() < ttl_seconds / 3:      # below 0: the clock was set back
            return
        if not self.store.acquire_lease(name, holder, moment, ttl_seconds):
            raise StoreError("LEASE_LOST")
        self._lease_renewed = moment

    # ---------------------------------------------------------------- writes

    _UNIT_COUNTERS = ("records_seen", "records_new", "records_revised", "records_unchanged",
                      "observations_new", "observations_revised")

    @contextmanager
    def unit(self) -> Iterator[None]:
        """store.unit(). When the outermost unit rolls back, the run's in-memory tallies of what it stored roll back
        with it: no counter and no change-feed entry is left for data that never reached the store. Inner units have
        no savepoints (they join the outer transaction), so only the outermost one restores. `rejected` stays: a
        rejection was reported whatever happened to the unit."""
        if self.store._depth:
            with self.store.unit():
                yield
            return
        self._keep_lease()
        saved = self._tallies()
        self._pending = {}
        try:
            with self.store.unit():
                yield
                self._write_pending()
        except BaseException:
            self._restore_tallies(saved)
            raise
        finally:
            self._pending = None

    def _tallies(self) -> Any:
        return ({name: getattr(self.counters, name) for name in self._UNIT_COUNTERS}, dict(self._series_updates),
                self.observations_metadata, dict(self._records_put), set(self._series_read), self.links_retracted)

    def _restore_tallies(self, saved: Any) -> None:
        (counters, series_updates, self.observations_metadata, self._records_put, self._series_read,
         self.links_retracted) = saved
        for name, value in counters.items():
            setattr(self.counters, name, value)
        self._series_updates = series_updates

    def put_record(self, record: Record) -> str:
        # V51 R40-02: one answer, one version of a record (as GI-I35 for observations). The same identifier twice in one
        # answer with different content (e.g. one link twice in a feed) was stored as two revisions in every run, without
        # end; the first is kept and the conflicting one is reported. Not a conflict: the same content twice; a version whose
        # stated last change is later than the kept one's (but not in the future: the store does not trust such a stamp, V51
        # R36, and the two would alternate in every run); another answer of the same run — an item that changed between two
        # pages is the newer one, and the cursor moves past it, so a rejected change would never be read again.
        key, content, stated = (record.canonical_id, record.response_sha256), self.store._content(record)[1], record.source_updated_at
        kept = self._records_put.get(key)
        if kept and kept[0] == content:
            stated = kept[1] and stated and max(kept[1], stated)
        elif kept and not (kept[1] and stated and kept[1] < stated <= utc_text(self._now() + timedelta(hours=1))):
            self.reject(record.canonical_id, "CONFLICTING_DUPLICATE")
            return "REJECTED"
        outcome = self.store.put_record(record, run_id=self.run_id, now=self.now_text(),
                                        parser_version=self.adapter.parser_version, rights_ref=self.adapter.rights.ref)
        self._records_put[key] = (content, stated)
        self.counters.records_seen += 1
        if outcome == "NEW":
            self.counters.records_new += 1
        elif outcome == "REVISED":
            self.counters.records_revised += 1
        else:
            self.counters.records_unchanged += 1
            if outcome == "OLDER_VERSION":               # V51 R36: the record stays, but the stale answer leaves a trace in the run
                self.notes["older_versions_ignored"] = self.notes.get("older_versions_ignored", 0) + 1
        return outcome

    def put_link(self, link: Link) -> None:
        self.store.put_link(link, source_id=self.adapter.source_id, now=self.now_text(), run_id=self.run_id)

    def settle_links(self, anchor: str, side: str, relation: str, keep: Iterable[str], basis: Mapping[str, Any],
                     stated_by: Callable[[str], str | None] | None = None) -> int:
        """GI-I38: the record `anchor` read just now states its `relation` links in full (side "from": links from it,
        "to": links to it) and their other ends are `keep`; a link this source stated before and not any more stops
        being current (history kept). Only for a complete list: a field the answer lacks or cut is no retraction.
        `stated_by`: see SourceStore.retract_links; needed for a relation that another source states as well."""
        retracted = self.store.retract_links(self.adapter.source_id, anchor=anchor, side=side, relation=relation,
                                             keep=frozenset(keep), now=self.now_text(), run_id=self.run_id, basis=basis,
                                             stated_by=stated_by)
        self.links_retracted += retracted
        return retracted

    def put_series(self, series: Series) -> None:
        self.store.put_series(series, now=self.now_text(), parser_version=self.adapter.parser_version,
                              rights_ref=self.adapter.rights.ref)

    def put_observation(self, observation: Observation) -> str:
        """Inside ctx.unit() the observation is kept until the unit ends (returns PENDING): only then is it known whether
        the answer states its (series, period) once. Outside a unit it is written at once."""
        try:
            number = float(observation.value_text)
        except (TypeError, ValueError):
            number = None                      # tekst nieliczbowy: value NULL, jak dotąd w magazynie
        if number is not None and not math.isfinite(number):
            # R31: GI-029 odrzuca 1e309/NaN tylko jako liczby JSON; liczba podana TEKSTEM („Infinity”, „1e999”, „+inf” —
            # CSV EBC, tekstowe pola Skarbu USA) dawała observations.value = ±Inf, a API (json.dumps) zwracało `Infinity`,
            # którego JSON.parse nie przyjmuje. Jeden rekord: odrzucony i policzony, nie zapisany, nie wywraca źródła.
            self.reject("%s@%s" % (observation.series_id, observation.period), "VALUE_RANGE")
            return "REJECTED"
        if self._pending is None:
            return self._write_observation(observation)
        self._pending.setdefault((observation.series_id, observation.period, observation.response_sha256), []).append(observation)
        return "PENDING"

    def _write_pending(self) -> None:
        """GI-I35: one answer, one fact per (series, period). The same observation stated twice is one fact, written once.
        Different statements of one key in one answer (another value, flag, date or document) carry no order of versions:
        a conflict, so none of them is written — the value kept before stays, no revision and no change-feed entry is made,
        and every statement is reported (DUPLICATE_CONFLICT). Before, each read stored them one after another as
        corrections (100 → 200 → 100 …), and the order of the rows decided the current value."""
        pending, self._pending = self._pending or {}, {}
        for (series_id, period, _response), statements in pending.items():
            if len(set(statements)) > 1:
                for _statement in statements:
                    self.reject("%s@%s" % (series_id, period), "DUPLICATE_CONFLICT")
                continue
            self._write_observation(statements[0])

    def _write_observation(self, observation: Observation) -> str:
        outcome = self.store.put_observation(observation, run_id=self.run_id, now=self.now_text())
        self._series_read.add(observation.series_id)
        if outcome == "NEW":
            self.counters.observations_new += 1
            previous = self._series_updates.get(observation.series_id)
            if previous is None or observation.period_start > previous[0]:
                self._series_updates[observation.series_id] = (observation.period_start, observation.value_text)
        elif outcome == "REVISED":
            self.counters.observations_revised += 1
        elif outcome == "METADATA":
            self.observations_metadata += 1
        return outcome

    def reject(self, where: str, code: str) -> None:
        """A single malformed record: counted and reported, never stored, never fatal."""
        self.counters.rejected += 1
        if len(self.rejections) < 25:
            self.rejections.append({"where": where[:120], "code": code[:60]})

    def mark_partial(self, reason: str, *, retry_early: bool = True, retry_after: int | None = None) -> None:
        """Retry pending work early. Completed responses with inconsistent totals wait for the next regular run, or for
        `retry_after` seconds when the work left has its own, nearer time."""
        if reason == "REQUEST_BUDGET" and self.budget.expired:
            reason = "TIME_BUDGET"     # can_fetch() said no because the run's time is up, not its request count
        self.partial_reason = reason
        self.partial_retry_early = retry_early
        self.partial_retry_after = retry_after

    def check_values(self, parts: Mapping[str, str], since: str) -> None:
        """R52-GI-131: a part of the source (label -> GLOB of its series ids) that had values for a period from `since` on
        and gave none in this run is not "no change": every row of it was rejected, or a renamed field made the rows look
        unpublished. The kept values stay. A part that never had a value in these periods, or lost only some, is no alarm.
        Call it after the last unit and before a reason that says more (a missing page, everything rejected)."""
        lost = [label for label, pattern in parts.items()
                if not any(fnmatchcase(series_id, pattern) for series_id in self._series_read)
                and self.store.db.execute("SELECT 1 FROM observations WHERE series_id GLOB ? AND is_current=1 AND period_start>=?"
                                          " LIMIT 1", (pattern, since)).fetchone()]
        if lost:
            self.notes["series_without_values"] = lost
            self.mark_partial("SERIES_WITHOUT_VALUES", retry_early=False)

    def checkpoint(self, name: str, default: Any = None) -> Any:
        return self.store.checkpoint(self.adapter.source_id, name, default)

    def set_checkpoint(self, name: str, value: Any) -> None:
        self.store.set_checkpoint(self.adapter.source_id, name, value, self.now_text())

    def pending_notice(self, name: str) -> Any:
        return self.checkpoint("notice:" + name)

    def report_notice(self, name: str, value: Any, reason: str) -> None:
        """Keep a warning durable while pages or completion marks advance."""
        self.set_checkpoint("notice:" + name, value)
        self._pending_notices[name] = reason
        self.notes[name] = value
        self.mark_partial(reason, retry_early=False)

    def acknowledge_notices(self, status: str) -> None:
        """Only inside the transaction that logs the matching partial result."""
        for name, reason in self._pending_notices.items():
            if status == "PARTIAL" and self.partial_reason == reason:
                self.set_checkpoint("notice:" + name, None)

    def flush_series_changes(self) -> None:
        """One change-feed entry per series that received new observations in this run. GI-I13: the entry is derived from
        the observations the store holds for this run (store.add_series_changes), so a repeated call, or the recovery of an
        interrupted run by the next start, never writes it twice; the in-memory tally only says which series to look at."""
        if not self._series_updates:
            return
        self.store.add_series_changes(run_id=self.run_id, source_id=self.adapter.source_id, now=self.now_text(),
                                      series_ids=self._series_updates)
        self._series_updates.clear()


# ------------------------------------------------------------------ parsing helpers

def require(mapping: Any, key: str, kind: type | tuple[type, ...], where: str) -> Any:
    if not isinstance(mapping, Mapping) or key not in mapping:
        raise SchemaError("FIELD_MISSING", where + "." + key)
    value = mapping[key]
    if isinstance(value, bool) and kind is not bool and bool not in (kind if isinstance(kind, tuple) else (kind,)):
        raise SchemaError("FIELD_TYPE", where + "." + key)
    if not isinstance(value, kind):
        raise SchemaError("FIELD_TYPE", where + "." + key)
    return value


def optional(mapping: Mapping[str, Any], key: str, kind: type | tuple[type, ...], where: str) -> Any:
    if not isinstance(mapping, Mapping):
        # an entry that is not an object (null, a list, a string) is one malformed record, as in require()
        raise SchemaError("FIELD_MISSING", where + "." + key)
    value = mapping.get(key)
    if value is None:
        return None
    if isinstance(value, bool) and kind is not bool and bool not in (kind if isinstance(kind, tuple) else (kind,)):
        raise SchemaError("FIELD_TYPE", where + "." + key)
    if not isinstance(value, kind):
        raise SchemaError("FIELD_TYPE", where + "." + key)
    return value


def clean_text(value: Any, limit: int = 600) -> str | None:
    """Plain text from an external string: control characters removed, length bounded."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise SchemaError("FIELD_TYPE", "text")
    text = "".join(ch if ch >= " " or ch in "\n\t" else " " for ch in value)
    text = re.sub(r"[ \t\r\f\v]+", " ", text).strip()
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text or None


def date_text(value: Any, where: str) -> str | None:
    """Accepts YYYY-MM-DD only. A date stays a date; no time is invented."""
    if value is None or value == "":
        return None
    if not isinstance(value, str) or not _DATE.match(value):
        raise SchemaError("DATE_FORMAT", where)
    try:
        date.fromisoformat(value)
    except ValueError as exc:
        raise SchemaError("DATE_FORMAT", where) from exc
    return value


def warsaw_wall_to_utc(wall: datetime) -> datetime:
    """The earliest real instant at which a Warsaw clock showed `wall` (naive) or later, in UTC (GI-I16).

    Two hours a year are not one instant, and both are settled here rather than by zoneinfo's default reading:
    * the repeated hour (last Sunday of October, 02:00-02:59 shown twice) is its first pass (CEST), the reading the
      wall-time cursors already assume (sejm.asked_since);
    * the missing hour (last Sunday of March, 02:00-02:59 never shown) is the moment the clocks jumped (03:00 CEST).
      The default reading put 02:30 after a real 03:00-03:29 and on the same instant as 03:30, so stored times lost
      the wall-time order the sources sort and filter by.
    """
    wall = wall.replace(tzinfo=None)
    moment = wall.replace(tzinfo=WARSAW, fold=0).astimezone(timezone.utc)
    if moment.astimezone(WARSAW).replace(tzinfo=None) == wall:
        return moment                                   # an ordinary time, or the first pass of the repeated hour
    # The missing hour: read with the winter offset the instant is already past the jump, read with the summer offset
    # it is still before it. The jump is the first whole second in between whose wall time is not earlier than `wall`.
    low = int(wall.replace(tzinfo=WARSAW, fold=1).timestamp())
    high = int(moment.timestamp())
    while high - low > 1:
        middle = (low + high) // 2
        if datetime.fromtimestamp(middle, WARSAW).replace(tzinfo=None) >= wall:
            high = middle
        else:
            low = middle
    return datetime.fromtimestamp(high, timezone.utc)


def warsaw_local_to_utc(value: Any, where: str) -> str | None:
    """Sejm/ELI publish local Warsaw wall time without an offset (both clock changes: warsaw_wall_to_utc)."""
    if value is None or value == "":
        return None
    if not isinstance(value, str) or not _LOCAL_DATETIME.match(value):
        raise SchemaError("DATETIME_FORMAT", where)
    try:
        return utc_text(warsaw_wall_to_utc(datetime.fromisoformat(value.split(".", 1)[0])))
    except (ValueError, OverflowError) as exc:                      # OverflowError: 0001-01-01T00:xx is before UTC day one
        raise SchemaError("DATETIME_FORMAT", where) from exc


def link_parts(value: Any) -> SplitResult:
    """urlsplit() of a link taken from source data, for host/path checks. A value that is not text, or text urlsplit
    refuses (an unclosed "[" host raises ValueError), gives empty parts: the caller's check then rejects that one
    record instead of the ValueError/TypeError ending the whole source as FAILED_INTERNAL."""
    if isinstance(value, str):
        try:
            return urlsplit(value)
        except ValueError:
            pass
    return urlsplit("")


def https_url(value: Any, allowed_hosts: Iterable[str], where: str) -> str | None:
    """A link taken from source data is only kept when it points at an expected official host."""
    if value is None or value == "":
        return None
    if not isinstance(value, str) or len(value) > 1000:
        raise SchemaError("URL_FORMAT", where)
    match = re.match(r"^https?://([A-Za-z0-9.-]+)(?::\d+)?(/[^\s<>\"']*)?$", value)
    if not match:
        return None
    host = match.group(1).lower()
    if not any(host == allowed or host.endswith("." + allowed) for allowed in allowed_hosts):
        return None
    return "https://" + value.split("://", 1)[1]


def identity_conflict(expected: Mapping[str, Any], stated: Mapping[str, Any]) -> str | None:
    """GI-I34: the first field of a series' identity that a source row does not state as expected, else None.

    The identity of a stored number comes from the answer, not from the request: a well-formed finite number of another
    indicator, currency, frequency, sex, age group or adjustment is still another series. A field the contract requires
    that is absent counts as a conflict. The caller rejects the row (ctx.reject, "SERIES_IDENTITY:<field>") or fails the
    answer; it never assigns the number to the series that was asked for."""
    for name, value in expected.items():
        if name not in stated or stated[name] != value:
            return name
    return None


def days_ago(day: date, count: int) -> date:
    return day - timedelta(days=count)


class _TextExtractor(HTMLParser):
    """Collects visible text only. Markup, scripts and attributes are discarded, never executed."""

    BLOCKS = frozenset({"li", "p", "div", "br", "tr", "h1", "h2", "h3", "h4", "ol", "ul", "table", "center"})
    SKIPPED = frozenset({"script", "style", "noscript", "template"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.lines: list[str] = []
        self.in_list: list[bool] = []      # parallel to lines: was the line inside a list item
        self._buffer: list[str] = []
        self._skip = 0
        self._items = 0

    def _flush(self) -> None:
        text = re.sub(r"\s+", " ", "".join(self._buffer)).strip()
        self._buffer = []
        if text:
            self.lines.append(text)
            self.in_list.append(self._items > 0)

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag in self.SKIPPED:
            self._skip += 1
        elif tag in self.BLOCKS:
            self._flush()
            if tag == "li":
                self._items += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in self.SKIPPED and self._skip:
            self._skip -= 1
        elif tag in self.BLOCKS:
            self._flush()
            if tag == "li" and self._items:
                self._items -= 1

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self._buffer.append(data)


def _extract(value: Any) -> _TextExtractor:
    if not isinstance(value, str):
        raise SchemaError("FIELD_TYPE", "html")
    parser = _TextExtractor()
    try:
        parser.feed(value[:400_000])
        parser.close()
    except Exception as exc:  # noqa: BLE001 - malformed markup is a data problem, not a crash
        raise SchemaError("HTML_FORMAT", "html") from exc
    parser._flush()
    return parser


def capped(values: list[Any], limit: int, name: str, cut: dict[str, int]) -> list[Any]:
    """The first `limit` values. A longer source list is recorded in `cut` (name -> its full length): a stored list is
    never shortened without a trace (GI-PELNE-LISTY: an interpellation with 25 replies was stored with 20, a committee
    agenda of 35 lines with 30, and a new reply past the limit left the record unchanged)."""
    if len(values) > limit:
        cut[name] = len(values)
    return values[:limit]


def html_to_lines(value: Any, *, max_lines: int = 80, max_length: int = 400) -> list[str]:
    """Plain-text lines from an HTML fragment supplied by a source."""
    if value is None or value == "":
        return []
    lines = []
    for line in _extract(value).lines:
        text = clean_text(line, max_length)
        if text:
            lines.append(text)
        if len(lines) >= max_lines:
            break
    return lines


def html_agenda(value: Any, *, max_items: int = 140, max_length: int = 600) -> tuple[list[str], list[str]]:
    """(heading lines, list items) of an agenda. Without list markup everything is an item."""
    if value is None or value == "":
        return [], []
    parser = _extract(value)
    intro: list[str] = []
    items: list[str] = []
    listed = any(parser.in_list)
    for line, inside in zip(parser.lines, parser.in_list):
        text = clean_text(line, max_length)
        if not text:
            continue
        if listed and not inside and not items:
            if len(intro) < 10:
                intro.append(text)
        elif len(items) < max_items:
            items.append(text)
    return intro, items
