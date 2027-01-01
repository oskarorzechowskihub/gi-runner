"""Sejm RP: sittings, votings (with individual votes), legislative processes, prints,
members, clubs, committees and interpellations.

Official API: https://api.sejm.gov.pl/sejm.html (OpenAPI at /sejm/openapi/).
Only the API host is ever contacted. Document bodies and attachments are not
fetched; records keep identifiers, dates, counts and link-outs.

No assessment of persons is derived here: a vote is stored exactly as published.
A voting's arithmetic result is not turned into "bill passed/rejected"; the fate of
a bill comes from the legislative process record published by the Sejm.
"""
from __future__ import annotations

import dataclasses
import re
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Callable, Mapping
from urllib.parse import quote

from ..adapter import (_LOCAL_DATETIME, NOT_KEPT, WARSAW, Limits, Rights, RunContext, SchedulePolicy, SchemaError, SourceAdapter,
                       capped, clean_text, date_text, html_agenda, html_to_lines, https_url, optional, require, warsaw_local_to_utc)
from ..lifecycle import latest_stage
from ..store import COMMITTEE_DAYS, Link, Record, SourceStore, parse_utc, utc_text
from ..transport import TransportError

API = "https://api.sejm.gov.pl/sejm"
LINK_HOSTS = ("sejm.gov.pl", "eli.gov.pl", "rcl.gov.pl", "gov.pl")
SQLITE_MAX_INTEGER = 2 ** 63 - 1
VOTE_VALUES = frozenset({"YES", "NO", "ABSTAIN", "NO_VOTE", "ABSENT", "VOTE_VALID", "VOTE_INVALID", "PRESENT"})
_NUMBER = re.compile(r"^[0-9A-Za-z][0-9A-Za-z-]{0,15}$")
_ELI = re.compile(r"^(DU|MP)/\d{4}/\d{1,5}$")
COMMITTEE_AGENDA_LINES = 140
_CODE = re.compile(r"^[A-Za-z0-9ĄĆĘŁŃÓŚŹŻąćęłńóśźż_.-]{1,24}$")
# Errors of the run or of the whole source, not of one voting's detail: they still end the run.
_RUN_WIDE_TRANSPORT_ERRORS = frozenset({"REQUEST_BUDGET_EXHAUSTED", "BYTE_BUDGET_EXHAUSTED", "TIME_BUDGET_EXHAUSTED",
                                        "RATE_LIMITED"})

_CATALOG = "reference/pinned/system/source_policy/SOURCE_INGESTION_CATALOG_V4.json#sejm-legislative-processes:ALLOW"
PROCESS_RIGHTS = Rights(
    ref=_CATALOG, terms_url="https://api.sejm.gov.pl/",
    attribution="Źródło: Kancelaria Sejmu, API Sejmu RP. Informacja sektora publicznego (ustawa o otwartych danych, Dz.U. 2023 poz. 1524).",
    public_projection="ALLOW",
    note="Official material and public-sector information. Metadata, dates, identifiers and link-outs only.")
EXTENDED_RIGHTS = Rights(
    ref=_CATALOG + "+scope-extension:owner-order-2026-11-25",
    attribution="Źródło: Kancelaria Sejmu, API Sejmu RP. Informacja sektora publicznego (ustawa o otwartych danych, Dz.U. 2023 poz. 1524).",
    terms_url="https://api.sejm.gov.pl/",
    public_projection="ALLOW",
    note=("Same legal basis as the reviewed catalog entry (official material, public-sector information). "
          "The pinned entry lists process metadata only; votings, sittings, members, committees and "
          "interpellations were added by owner order of 2026-11-25 and belong in the next catalog revision."))


def tid(term: int, kind: str, *parts: Any) -> str:
    """Canonical identifier, in the scheme of the portal contract sd-official-sources/1
    (sejm:{term}:{proceeding|print|voting}:...), extended with the kinds only GI stores."""
    return "sejm:%d:%s:%s" % (term, kind, ":".join(str(part) for part in parts))


def local_stamp(moment: datetime) -> str:
    """Warsaw wall time in the form the API expects for modifiedSince."""
    return moment.astimezone(WARSAW).strftime("%Y-%m-%dT%H:%M:%S")


def asked_since(cursor: str) -> str:
    """The `since` to send for a Warsaw wall-time cursor (Sejm modifiedSince, ELI changes since).

    On the last Sunday of October the hour 02:00-03:00 is lived twice: a change made in its second pass carries an
    earlier wall time than a cursor set in its first pass, so asking from the cursor would skip that change for good.
    A cursor inside the repeated hour is asked from one real hour earlier, before the repeated hour starts (entries
    read again are UNCHANGED); every other cursor is sent as it is (GI-ZMIANA-CZASU)."""
    try:
        wall = datetime.fromisoformat(cursor.split(".", 1)[0])
    except (AttributeError, TypeError, ValueError):
        return cursor
    first = wall.replace(tzinfo=WARSAW, fold=0)
    repeated = first.utcoffset() - wall.replace(tzinfo=WARSAW, fold=1).utcoffset()
    if repeated <= timedelta(0):
        return cursor
    return local_stamp(first.astimezone(timezone.utc) - repeated)


def wall_ceiling(moment: datetime) -> str:
    """The latest acceptable wall-time mark: Warsaw wall time now plus one hour of clock skew, counted on the wall clock.
    Counted in real time, the hour before the autumn change would allow no skew at all (now + 1 h shows the same wall
    time as now)."""
    return (moment.astimezone(WARSAW).replace(tzinfo=None) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S")


def current_term(ctx: RunContext) -> int:
    """The current term is read from the API, never hard-coded; cached for a day per source."""
    cached = ctx.checkpoint("term")
    today = ctx.today_warsaw().isoformat()
    if isinstance(cached, dict) and cached.get("checked") == today and isinstance(cached.get("num"), int):
        return cached["num"]
    data, _response = ctx.get_json(API + "/term")
    if not isinstance(data, list):
        raise SchemaError("ROOT_TYPE", "term")
    current = [item for item in data if isinstance(item, dict) and item.get("current") is True]
    if len(current) != 1:
        raise SchemaError("CURRENT_TERM_AMBIGUOUS", "term")
    number = require(current[0], "num", int, "term")
    if not 1 <= number <= 99:
        raise SchemaError("VALUE_RANGE", "term.num")
    prints = current[0].get("prints") if isinstance(current[0].get("prints"), dict) else {}
    ctx.set_checkpoint("term", {"num": number, "checked": today, "from": current[0].get("from"),
                                "prints_last_changed": prints.get("lastChanged")})
    return number


def non_negative(mapping: Mapping[str, Any], key: str, where: str, default: int | None = None) -> int:
    if not isinstance(mapping, Mapping):
        # a list entry that is not an object (null, a list, a string): one malformed record, never an AttributeError
        # that would end the whole source as FAILED_INTERNAL
        raise SchemaError("FIELD_MISSING", where + "." + key)
    value = mapping.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise SchemaError("FIELD_TYPE", where + "." + key)
    return value


def links_by_rel(item: Mapping[str, Any]) -> dict[str, str]:
    result: dict[str, str] = {}
    for link in item.get("links") or []:
        if isinstance(link, dict) and isinstance(link.get("rel"), str):
            url = https_url(link.get("href"), LINK_HOSTS, "links")
            if url:
                result[link["rel"][:40]] = url
    return result


# --------------------------------------------------------------------------- rytm źródeł (kalendarz Sejmu)
#
# Każde zapytanie do api.sejm.gov.pl może zawisnąć po stronie serwera (19 XII 2026: 20 czerwonych cykli, prawie
# wyłącznie TIMEOUT pierwszego zapytania listowego). Historia 26 XI – 17 XII (baza gen1739): głosowania zmieniały się
# tylko w dni posiedzeń (12 z 166 przebiegów), 0 zmian w 509 przebiegach poza nimi, a tam 14 z 17 porażek
# transportowych; procesy legislacyjne: 0 zmian w 96 przebiegach w soboty i niedziele, 6 porażek. Odpytywanie, które
# nie może przynieść danych, dokłada tylko porażek. Kalendarz pochodzi z samego API (źródło sejm-proceedings).

SITTING_TAIL = time(6, 0)        # głosowania nocne: dzień po dniu posiedzenia liczy się do 06:00 czasu warszawskiego
CALENDAR_SOURCE = "sejm-proceedings"
CALENDAR_MAX_AGE_SECONDS = 2 * 86400


def easter_sunday(year: int) -> date:
    """Wielkanoc w kalendarzu gregoriańskim (algorytm Meeusa/Jonesa/Butchera)."""
    a, b, c = year % 19, year // 100, year % 100
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month, day = divmod(h + l - 7 * m + 114, 31)
    return date(year, month, day + 1)


def poland_day_off(day: date) -> bool:
    """Sobota, niedziela albo dzień wolny od pracy z ustawy z 18 I 1951 (od 2025 także 24 XII)."""
    if day.weekday() >= 5:
        return True
    if (day.month, day.day) in {(1, 1), (1, 6), (5, 1), (5, 3), (8, 15), (11, 1), (11, 11), (12, 25), (12, 26)}:
        return True
    if (day.month, day.day) == (12, 24) and day.year >= 2025:
        return True
    easter = easter_sunday(day.year)
    return day in (easter + timedelta(days=1), easter + timedelta(days=60))   # poniedziałek wielkanocny, Boże Ciało


def sitting_days(store: SourceStore, term: Any, moment: datetime) -> set[date] | None:
    """Dni posiedzeń kadencji z kalendarza sejm-proceedings albo None, gdy kalendarz jest niepewny: brak kadencji,
    źródło kalendarza bez sukcesu w ostatnich 2 dobach albo bez żadnego dnia posiedzenia od dziś naprzód."""
    if not isinstance(term, int) or isinstance(term, bool):
        return None
    state = store.source_state(CALENDAR_SOURCE)
    if not state or not state.get("last_success_at"):
        return None
    if (moment - parse_utc(state["last_success_at"])).total_seconds() > CALENDAR_MAX_AGE_SECONDS:
        return None
    days: set[date] = set()
    for record in store.records("sejm_sitting", where="canonical_id LIKE ?", params=("sejm:%d:proceeding:%%" % term,),
                                limit=5000):
        for value in record["payload"].get("dates") or []:
            days.add(date.fromisoformat(value))
    if not days or max(days) < moment.astimezone(WARSAW).date():
        return None
    return days


def sitting_touches(days: set[date], start: datetime, end: datetime) -> bool:
    """Czy okno [start, end] zahacza o dzień posiedzenia: od północy do 06:00 dnia następnego (czas warszawski)."""
    first = start.astimezone(WARSAW).date() - timedelta(days=1)
    last = end.astimezone(WARSAW).date()
    for day in days:
        if first <= day <= last:
            opens = datetime.combine(day, time(0, 0), WARSAW)
            closes = datetime.combine(day + timedelta(days=1), SITTING_TAIL, WARSAW)
            if opens < end and closes > start:
                return True
    return False


class _SejmBase(SourceAdapter):
    publisher = "Kancelaria Sejmu"
    homepage = "https://www.sejm.gov.pl/"
    documentation_url = "https://api.sejm.gov.pl/sejm.html"
    allowed_hosts = ("api.sejm.gov.pl",)
    rights = EXTENDED_RIGHTS
    domain = "poland-parliament"
    limits = Limits(minimum_interval_seconds=1.0, max_requests_per_run=60, max_response_bytes=3_000_000,
                    max_bytes_per_run=20_000_000)


# --------------------------------------------------------------------------- votings

def voting_record(term: int, item: Any, response_sha256: str, where: str) -> Record:
    sitting = non_negative(item, "sitting", where)
    number = non_negative(item, "votingNumber", where)
    if sitting < 1 or number < 1:
        raise SchemaError("VALUE_RANGE", where)
    local = require(item, "date", str, where)
    kind = require(item, "kind", str, where)
    payload: dict[str, Any] = {
        "term": term, "sitting": sitting, "sitting_day": non_negative(item, "sittingDay", where, 0),
        "voting_number": number, "date_local": local, "kind": kind[:30],
        "title": clean_text(item.get("title"), 500), "topic": clean_text(item.get("topic"), 500),
        "description": clean_text(item.get("description"), 300),
        # The API gives a zero as 0 (also in a quorum check and a vote on a list), so a missing number is unknown: without
        # yes/no/abstain there is no result to store, without one of the others only that number is unknown.
        "yes": non_negative(item, "yes", where), "no": non_negative(item, "no", where), "abstain": non_negative(item, "abstain", where),
        "present": non_negative(item, "present", where) if item.get("present") is not None else None,
        "not_participating": non_negative(item, "notParticipating", where) if item.get("notParticipating") is not None else None,
        "total_voted": non_negative(item, "totalVoted", where) if item.get("totalVoted") is not None else None,
        "majority_type": clean_text(item.get("majorityType"), 40),
        "majority_votes": non_negative(item, "majorityVotes", where, 0),
    }
    if "againstAll" in item and item["againstAll"] is not None:
        payload["against_all"] = non_negative(item, "againstAll", where)
    options = []
    for option in item.get("votingOptions") or []:
        if isinstance(option, dict):
            options.append({"index": option.get("optionIndex") if isinstance(option.get("optionIndex"), int) else None,
                            "option": clean_text(option.get("option"), 200),
                            "votes": option.get("votes") if isinstance(option.get("votes"), int) else None})
    if options:
        payload["options"] = options[:60]
    # Arithmetic only, as published: whether the motion put to the vote reached the stated majority.
    if kind == "ELECTRONIC" and payload["majority_votes"] > 0:
        payload["motion_majority_reached"] = payload["yes"] >= payload["majority_votes"]
    rel = links_by_rel(item)
    api_url = "%s/term%d/votings/%d/%d" % (API, term, sitting, number)
    # Agenda item first, then what exactly was put to the vote: "poprawka 8" alone says nothing.
    title = " — ".join(part for part in (payload["title"], payload["topic"]) if part) or "Głosowanie nr %d" % number
    title = clean_text(title, 420)
    return Record(
        canonical_id=tid(term, "voting", sitting, number), record_type="sejm_voting",
        source_id="sejm-votings", source_record_id="%d/%d/%d" % (term, sitting, number), payload=payload,
        response_sha256=response_sha256, title=title, document_url=rel.get("pdf") or api_url, api_url=api_url,
        occurred_at=warsaw_local_to_utc(local, where + ".date"), status=kind[:30])


class SejmVotings(_SejmBase):
    source_id = "sejm-votings"
    title = "Sejm RP — głosowania i głosy posłów"
    parser_version = "sejm-votings/1"
    schedule = SchedulePolicy(interval_seconds=1800, freshness_seconds=3 * 86400, partial_retry_seconds=300,
                              quiet_interval_seconds=3 * 3600)
    initial_sittings = 2
    max_details_per_run = 40
    max_pending = 600
    max_detail_attempts = 3              # failed fetches of one voting's detail before it is given up

    def quiet(self, store: SourceStore, start: datetime, end: datetime) -> bool:
        """Cisza = żaden dzień posiedzenia (z kalendarza Sejmu ani z dni głosowań już zapisanych w indeksie) nie
        zahacza o okno i nie czekają szczegóły głosowań. W dni posiedzeń zostaje odstęp 30 min."""
        if any(store.checkpoint(self.source_id, name) for name in ("pending_details", "priority_details")):
            return False
        term = store.checkpoint(self.source_id, "term")
        days = sitting_days(store, term.get("num") if isinstance(term, dict) else None, start)
        if days is None:
            return False
        for key in store.checkpoint(self.source_id, "day_counts") or {}:
            days.add(date.fromisoformat(str(key).split("|", 1)[1]))
        return not sitting_touches(days, start, end)

    def run(self, ctx: RunContext) -> None:
        term = current_term(ctx)
        index, _response = ctx.get_json("%s/term%d/votings" % (API, term))
        if not isinstance(index, list):
            raise SchemaError("ROOT_TYPE", "votings")
        days: dict[int, dict[str, int]] = {}
        for position, item in enumerate(index):
            where = "votings[%d]" % position
            sitting = non_negative(item, "proceeding", where)
            day = date_text(require(item, "date", str, where), where + ".date")
            days.setdefault(sitting, {})[day] = non_negative(item, "votingsNum", where)
        known = ctx.checkpoint("day_counts") or {}
        if not known:
            targets = sorted(days)[-self.initial_sittings:]
            # Older sittings are deliberately out of the initial import; remember them as seen.
            baseline = {"%d|%s" % (sitting, day): count for sitting, per_day in days.items()
                        if sitting not in targets for day, count in per_day.items()}
            ctx.set_checkpoint("day_counts", baseline)
            known = baseline
        else:
            targets = sorted(sitting for sitting, per_day in days.items()
                             if any(known.get("%d|%s" % (sitting, day)) != count for day, count in per_day.items()))
        ctx.notes["sittings_refreshed"] = targets
        for name in ("short_listings", "short_listings_read"):           # R70-01: nothing is kept of a list no longer awaited
            kept = {key: value for key, value in (ctx.checkpoint(name) or {}).items() if int(key) in targets}
            if kept != (ctx.checkpoint(name) or {}):
                ctx.set_checkpoint(name, kept)
        # V51 R70-01: a scheduled run leaves a short sitting list until that list's own time. Otherwise a run that came for
        # the details of votings, or for another sitting, uses up its attempts within minutes. A run asked for reads it.
        waits: list[int] = []
        for sitting in targets:
            wait = self._list_wait(ctx, sitting, days[sitting]) if ctx.trigger == "schedule" else 0
            if wait:
                waits.append(wait)
                ctx.notes.setdefault("sitting_list_waits", []).append(sitting)
                ctx.mark_partial("SITTING_LIST_SHORT", retry_early=False, retry_after=min(waits))
                continue
            if not ctx.can_fetch(reserve=1):
                ctx.mark_partial("REQUEST_BUDGET")
                break
            data, response = ctx.get_json("%s/term%d/votings/%d" % (API, term, sitting))
            if not isinstance(data, list):
                raise SchemaError("ROOT_TYPE", "votings/%d" % sitting)
            with ctx.unit():
                pending = ctx.checkpoint("pending_details") or []
                queued = {tuple(entry) for entry in pending}
                fresh: list[list[int]] = []
                listed: set[int] = set()                 # numbers of this sitting's votings on the list, each once
                for position, item in enumerate(data):
                    where = "votings/%d[%d]" % (sitting, position)
                    stated, number = (item.get("sitting"), item.get("votingNumber")) if isinstance(item, dict) else (None, None)
                    if type(stated) is int and stated != sitting:
                        ctx.reject(where, "OTHER_SITTING")
                        continue
                    if type(stated) is int and type(number) is int and number > 0:
                        listed.add(number)               # a rejected item with its number is on the list, not missing (R54-01)
                    try:
                        record = voting_record(term, item, response.sha256, where)
                    except SchemaError as error:
                        ctx.reject(where, error.code)
                        continue
                    ctx.put_record(record)
                    key = (record.payload["sitting"], record.payload["voting_number"])
                    if key not in queued and ctx.store.record(tid(term, "voting-votes", *key)) is None:
                        whole = "całoś" in (record.payload.get("topic") or "").lower()
                        fresh.append([key[0], key[1], 0 if whole else 1])
                        queued.add(key)
                # Final votes on whole bills first, then newest first.
                fresh.sort(key=lambda entry: (entry[2], -entry[1]))
                merged = [entry[:2] for entry in fresh] + [list(entry[:2]) for entry in pending]
                ctx.set_checkpoint("pending_details", merged[: self.max_pending])
                # V51 R54-01: a sitting list shorter than the index read just before is not the whole sitting. Its day
                # counts are not taken as read, so the sitting is read again; after max_detail_attempts it is given up.
                # R70-01: an entry repeated, without a number or of another sitting does not stand for a missing voting.
                short = ctx.checkpoint("short_listings") or {}
                read_at = ctx.checkpoint("short_listings_read") or {}
                expected = sum(days[sitting].values())
                if len(listed) < expected:
                    same = (read_at.get(str(sitting)) or {}).get("days") == days[sitting]
                    attempts = (int(short.get(str(sitting)) or 0) if same else 0) + 1      # another index: another list to wait for
                    if attempts < self.max_detail_attempts:
                        ctx.set_checkpoint("short_listings", {**short, str(sitting): attempts})
                        ctx.set_checkpoint("short_listings_read", {**read_at, str(sitting): {"at": ctx.now_text(), "days": days[sitting]}})
                        ctx.notes.setdefault("sitting_list_short", []).append(
                            {"sitting": sitting, "listed": len(listed), "index": expected, "attempt": attempts})
                        ctx.mark_partial("SITTING_LIST_SHORT", retry_early=False, retry_after=min(waits, default=None))
                        continue
                    ctx.reject("votings/%d" % sitting, "SITTING_LIST_SHORT:GIVEN_UP")
                if str(sitting) in short:
                    ctx.set_checkpoint("short_listings", {key: value for key, value in short.items() if key != str(sitting)})
                    ctx.set_checkpoint("short_listings_read", {key: value for key, value in read_at.items() if key != str(sitting)})
                known = ctx.checkpoint("day_counts") or {}
                for day, count in days[sitting].items():
                    known["%d|%s" % (sitting, day)] = count
                ctx.set_checkpoint("day_counts", known)
        self._details(ctx, term)

    def _list_wait(self, ctx: RunContext, sitting: int, days: dict[str, int]) -> int:
        """Seconds until a short sitting list is due again: an ordinary interval after it was read. 0 when it is due, was
        not short, or the index has changed since."""
        read = (ctx.checkpoint("short_listings_read") or {}).get(str(sitting))
        if not read or read["days"] != days:
            return 0
        passed = (ctx.now() - parse_utc(read["at"])).total_seconds()
        return max(1, int(self.schedule.interval_seconds - passed)) if 0 <= passed < self.schedule.interval_seconds else 0

    def _details(self, ctx: RunContext, term: int) -> None:
        done = 0
        while done < self.max_details_per_run:
            priority = ctx.checkpoint("priority_details") or []
            pending = ctx.checkpoint("pending_details") or []
            if not priority and not pending:
                return
            if not ctx.can_fetch():
                ctx.mark_partial("REQUEST_BUDGET")
                return
            from_priority = bool(priority)
            sitting, number = (priority if from_priority else pending)[0][:2]
            url = "%s/term%d/votings/%d/%d" % (API, term, int(sitting), int(number))
            key = [int(sitting), int(number)]
            try:
                data, response = ctx.get_json(url, ok_statuses=(200, 404))
            except TransportError as error:
                if error.code in _RUN_WIDE_TRANSPORT_ERRORS:
                    raise
                # This voting's detail fails, not the source: it goes to the back of the queue and is given up after
                # max_detail_attempts, so one bad voting never blocks the votes of all the others.
                self._park(ctx, key, error.code)
                break
            if response.status == 200 and self._sheet_short(data):
                # V51 R37: a list of votes shorter than the result of the same answer is not the sheet: nothing is stored
                # or erased (replace_votes would drop a complete sheet read before); retried like a failed fetch.
                self._park(ctx, key, "VOTES_INCOMPLETE")
                break
            with ctx.unit():
                if response.status == 200:
                    try:
                        if not isinstance(data, dict):
                            raise SchemaError("ROOT_TYPE", "voting")
                        self._store_details(ctx, term, data, response.sha256)
                    except SchemaError as error:
                        ctx.reject("votings/%s/%s" % (sitting, number), error.code)
                else:
                    ctx.reject("votings/%s/%s" % (sitting, number), "NOT_FOUND")
                # Re-read inside the write transaction: a "fetch votes" request the server queued while this detail
                # was being fetched must survive; only the key fetched here leaves the queues.
                self._dequeue(ctx, key)
            done += 1
        if (ctx.checkpoint("pending_details") or []) or (ctx.checkpoint("priority_details") or []):
            ctx.mark_partial("VOTE_DETAILS_PENDING")

    @staticmethod
    def _dequeue(ctx: RunContext, key: list[int]) -> None:
        """Remove one voting from both queues and from the failure counts, as they are now in the store."""
        for name in ("priority_details", "pending_details"):
            ctx.set_checkpoint(name, [entry for entry in ctx.checkpoint(name) or [] if entry[:2] != key])
        failures = ctx.checkpoint("detail_failures") or {}
        if "%d/%d" % tuple(key) in failures:
            failures.pop("%d/%d" % tuple(key))
            ctx.set_checkpoint("detail_failures", failures)

    def _park(self, ctx: RunContext, key: list[int], code: str) -> None:
        """A failed detail fetch: back of the pending queue with one more attempt counted, or given up (and reported
        as a rejection) once it has failed max_detail_attempts times."""
        name = "%d/%d" % tuple(key)
        with ctx.unit():
            failures = ctx.checkpoint("detail_failures") or {}
            attempts = int(failures.get(name) or 0) + 1
            self._dequeue(ctx, key)
            if attempts >= self.max_detail_attempts:
                ctx.reject("votings/" + name, code + ":GIVEN_UP")
                return
            queued = (ctx.checkpoint("pending_details") or []) + [key]
            ctx.set_checkpoint("pending_details", queued)
            # counts only for votings still queued (the listing may have cut the tail of the queue since)
            names = {"%d/%d" % (int(entry[0]), int(entry[1])) for entry in queued + (ctx.checkpoint("priority_details") or [])}
            failures = {other: count for other, count in (ctx.checkpoint("detail_failures") or {}).items() if other in names}
            failures[name] = attempts
            ctx.set_checkpoint("detail_failures", failures)
            ctx.notes.setdefault("details_parked", []).append({"voting": name, "error": code[:60], "attempt": attempts})

    @staticmethod
    def _sheet_short(data: Any) -> bool:
        """V51 R37: an electronic voting whose list holds fewer YES, NO or ABSTAIN votes than its own yes/no/abstain; a quorum
        check (all three are 0, the votes are PRESENT) is compared with its own `present`."""
        if not isinstance(data, dict) or data.get("kind") != "ELECTRONIC" or not isinstance(data.get("votes"), list):
            return False
        cast = [vote.get("vote") for vote in data["votes"] if isinstance(vote, dict)]      # any type: checked row by row later
        stated = {"YES": data.get("yes"), "NO": data.get("no"), "ABSTAIN": data.get("abstain")}
        if all(type(count) is int and count == 0 for count in stated.values()):
            stated = {"PRESENT": data.get("present")}
        return any(type(count) is int and cast.count(value) < count for value, count in stated.items())

    @staticmethod
    def _store_details(ctx: RunContext, term: int, data: Any, response_sha256: str) -> None:
        where = "voting"
        summary = voting_record(term, data, response_sha256, where)
        sitting, number = summary.payload["sitting"], summary.payload["voting_number"]
        votes = require(data, "votes", list, where)
        rows: list[tuple[int, str, str | None, str]] = []
        clubs: dict[str, dict[str, int]] = {}
        for position, vote in enumerate(votes):
            spot = "%s.votes[%d]" % (where, position)
            try:
                mp_id = require(vote, "MP", int, spot)
                if not 0 <= mp_id <= SQLITE_MAX_INTEGER:
                    raise SchemaError("VALUE_RANGE", spot + ".MP")     # a number SQLite cannot hold is one bad vote
                value = require(vote, "vote", str, spot)
                if value not in VOTE_VALUES:
                    raise SchemaError("VOTE_VALUE", spot)
                name = clean_text("%s %s" % (vote.get("firstName") or "", vote.get("lastName") or ""), 120)
                if not name:
                    raise SchemaError("FIELD_MISSING", spot + ".name")
                club = clean_text(vote.get("club"), 40)
            except SchemaError as error:
                ctx.reject(spot, error.code)
                continue
            rows.append((mp_id, name, club, value))
            bucket = clubs.setdefault(club or "niezrzeszeni", {})
            bucket[value] = bucket.get(value, 0) + 1
        if len({row[0] for row in rows}) != len(rows):
            raise SchemaError("DUPLICATE_MP", where)
        ctx.put_record(summary)
        canonical_id = tid(term, "voting-votes", sitting, number)
        ctx.put_record(Record(
            canonical_id=canonical_id, record_type="sejm_voting_votes", source_id="sejm-votings",
            source_record_id="%d/%d/%d/votes" % (term, sitting, number),
            payload={"voting_id": summary.canonical_id, "term": term, "sitting": sitting, "voting_number": number,
                     "votes_count": len(rows), "clubs": clubs},
            response_sha256=response_sha256, title=summary.title, document_url=summary.document_url,
            api_url=summary.api_url, occurred_at=summary.occurred_at, status="COMPLETE"))
        ctx.store.replace_votes(canonical_id, rows)
        ctx.put_link(Link(summary.canonical_id, "HAS_INDIVIDUAL_VOTES", canonical_id,
                          {"basis": "same sitting and voting number", "api": summary.api_url}))


# ------------------------------------------------------------------- sittings, committees

class SejmProceedings(_SejmBase):
    source_id = "sejm-proceedings"
    title = "Sejm RP — posiedzenia, porządek obrad, komisje"
    parser_version = "sejm-proceedings/2"   # /2: full committee agendas (up to 140 lines)
    schedule = SchedulePolicy(interval_seconds=3 * 3600, freshness_seconds=2 * 86400)
    keep_past_days = 45
    committee_days_ahead = 7

    def run(self, ctx: RunContext) -> None:
        term = current_term(ctx)
        today = ctx.today_warsaw()
        data, response = ctx.get_json("%s/term%d/proceedings" % (API, term))
        if not isinstance(data, list):
            raise SchemaError("ROOT_TYPE", "proceedings")
        cutoff = (today - timedelta(days=self.keep_past_days)).isoformat()
        with ctx.unit():
            for position, item in enumerate(data):
                where = "proceedings[%d]" % position
                try:
                    record = self._sitting(term, item, response.sha256, where)
                except SchemaError as error:
                    ctx.reject(where, error.code)
                    continue
                if record.effective_to >= cutoff or record.status == "CURRENT":
                    ctx.put_record(record)
        self._committees(ctx, term)
        listed_on: dict[str, str] = {}             # committee sitting id -> the day this run first listed it on
        empty: dict[str, int] = {}                 # day -> status of an answer without sittings (200 [] or 404)
        listed = False
        for offset in range(self.committee_days_ahead):
            if not ctx.can_fetch():
                ctx.mark_partial("REQUEST_BUDGET")
                break
            day = (today + timedelta(days=offset)).isoformat()
            data, response = ctx.get_json("%s/term%d/committees/sittings/%s" % (API, term, day), ok_statuses=(200, 404))
            if response.status == 200 and not isinstance(data, list):
                ctx.reject("committees/sittings/" + day, "ROOT_TYPE")       # a damaged answer says nothing about the day
                continue
            if response.status != 200 or not data:
                empty[day] = response.status
                continue
            listed = True
            unread: list[str | None] = []
            with ctx.unit():
                for position, item in enumerate(data):
                    where = "committees/sittings/%s[%d]" % (day, position)
                    try:
                        record = self._committee_sitting(term, item, response.sha256, where)
                    except SchemaError as error:
                        ctx.reject(where, error.code)
                        unread.append(self._committee_sitting_id(term, item))
                        continue
                    if (listed_on.setdefault(record.canonical_id, record.effective_from) != record.effective_from
                            or self._dated_before(ctx, record)):
                        # The source lists one committee number on two days at once (INF 306 on 1 and 4 XII 2026, eight
                        # runs in a row). One id for both made the record jump between the two sittings within every
                        # run (17 false revisions) and hid one of them from the schedule. The later day is kept as an
                        # entry of its own, under the id with its date (GI-JEDEN-NUMER-DWA-DNI), also when the first day
                        # is no longer listed.
                        record = dataclasses.replace(record, canonical_id=record.canonical_id + ":" + record.effective_from,
                                                     source_record_id=record.source_record_id + "/" + record.effective_from)
                        ctx.notes.setdefault("committee_number_on_two_days", []).append(record.canonical_id)
                    ctx.put_record(record)
                if None not in unread:             # a row without a readable number may be any sitting of the day
                    days = ctx.checkpoint(COMMITTEE_DAYS) or {}
                    days[day] = {"at": ctx.now_text(), **({"unread": unread} if unread else {})}
                    ctx.set_checkpoint(COMMITTEE_DAYS, days)
        self._empty_days(ctx, empty, listed)

    @staticmethod
    def _dated_before(ctx: RunContext, record: Record) -> bool:
        """V51-RUN-04 (GIA-09): this committee number was already stored for two days, and the plain id holds another day.
        When the first day left the window, the later sitting took the plain id over: a false correction 1 -> 4 XII, the
        sitting of 1 XII gone from its day and the one of 4 XII stored twice. A number used once that only changes its date
        is a sitting moved by the source, under its own id as before."""
        plain = ctx.store.db.execute("SELECT effective_from FROM records WHERE canonical_id=?", (record.canonical_id,)).fetchone()
        return bool(plain and plain[0] != record.effective_from and ctx.store.db.execute(
            "SELECT 1 FROM records WHERE canonical_id>? AND canonical_id<? LIMIT 1",         # ';' follows ':' in ASCII
            (record.canonical_id + ":", record.canonical_id + ";")).fetchone())

    def _empty_days(self, ctx: RunContext, empty: Mapping[str, int], listed: bool) -> None:
        """V51-RUN-02 (GIA-02): a day whose list of committee sittings became empty. Its sittings were cancelled or moved,
        but nothing of that day was refreshed, so they stayed current (ABC 5 moved to the next day as ABC 6 was shown on both).
        An empty list next to other days' sittings is that evidence at once. In doubt — 404, or no sittings in the whole
        window — a later run (an hour or more) has to get such an answer again; 404 for every day says nothing at all."""
        now, today = ctx.now(), ctx.today_warsaw().isoformat()
        an_hour = timedelta(hours=1)
        days = ctx.checkpoint(COMMITTEE_DAYS) or {}
        answered = listed or 200 in empty.values()
        for day, status in empty.items() if answered else ():
            doubt = (days.get(day) or {}).get("doubt") or utc_text(now)
            if status == 200 and listed or now - parse_utc(doubt) >= an_hour:
                days[day] = {"at": utc_text(now), "doubt": doubt}
            else:
                days[day] = {**(days.get(day) or {}), "doubt": doubt}
        for day in [day for day in days if day < today]:       # kept only where the records alone would say something else
            at, refreshed = days[day].get("at"), ctx.store.committee_day_refreshed(day)
            if not at or not refreshed or "unread" not in days[day] and abs(parse_utc(at) - parse_utc(refreshed)) < an_hour:
                del days[day]
        with ctx.unit():
            ctx.set_checkpoint(COMMITTEE_DAYS, days)

    @staticmethod
    def _committee_sitting_id(term: int, item: Any) -> str | None:
        """The id of a listed sitting the parser refused, when the row still names its committee and number."""
        try:
            return tid(term, "committee-sitting", require(item, "code", str, ""), non_negative(item, "num", ""))
        except SchemaError:
            return None

    @staticmethod
    def _sitting(term: int, item: Any, response_sha256: str, where: str) -> Record:
        number = non_negative(item, "number", where, 0)
        dates = [date_text(value, where + ".dates") for value in require(item, "dates", list, where)]
        dates = sorted(value for value in dates if value)
        if not dates:
            raise SchemaError("FIELD_MISSING", where + ".dates")
        title = clean_text(require(item, "title", str, where), 300)
        current = item.get("current") is True
        status = "CURRENT" if current else ("PLANNED" if number == 0 else "NUMBERED")
        canonical = tid(term, "proceeding", number) if number else tid(term, "proceeding", "PLANNED-" + dates[0])
        intro, agenda = html_agenda(item.get("agenda"))
        payload = {"term": term, "number": number or None, "dates": dates, "current": current,
                   "agenda_intro": intro, "agenda": agenda}
        return Record(
            canonical_id=canonical, record_type="sejm_sitting", source_id="sejm-proceedings",
            source_record_id="%d/%s" % (term, number or "planned-" + dates[0]), payload=payload,
            response_sha256=response_sha256, title=title,
            document_url=("%s/term%d/proceedings/%d" % (API, term, number)) if number else "%s/term%d/proceedings" % (API, term),
            api_url="%s/term%d/proceedings" % (API, term), occurred_at=dates[0], effective_from=dates[0],
            effective_to=dates[-1], status=status)

    def _committees(self, ctx: RunContext, term: int) -> None:
        today = ctx.today_warsaw().isoformat()
        if ctx.checkpoint("committees_checked") == today or not ctx.can_fetch(reserve=self.committee_days_ahead):
            return
        data, response = ctx.get_json("%s/term%d/committees" % (API, term))
        if not isinstance(data, list):
            raise SchemaError("ROOT_TYPE", "committees")
        with ctx.unit():
            for position, item in enumerate(data):
                where = "committees[%d]" % position
                try:
                    code = require(item, "code", str, where)
                    if not _CODE.match(code):
                        raise SchemaError("COMMITTEE_CODE", where)
                    name = clean_text(require(item, "name", str, where), 300)
                    payload = {"term": term, "code": code, "name": name, "type": clean_text(item.get("type"), 40),
                               "appointment_date": date_text(item.get("appointmentDate"), where),
                               "scope": clean_text(item.get("scope"), 800)}
                except SchemaError as error:
                    ctx.reject(where, error.code)
                    continue
                api_url = "%s/term%d/committees/%s" % (API, term, quote(code, safe=""))
                ctx.put_record(Record(
                    canonical_id=tid(term, "committee", code), record_type="sejm_committee",
                    source_id=self.source_id, source_record_id="%d/%s" % (term, code), payload=payload,
                    response_sha256=response.sha256, title=name, document_url=api_url, api_url=api_url,
                    effective_from=payload["appointment_date"], status=payload["type"]))
            ctx.set_checkpoint("committees_checked", today)

    @staticmethod
    def _committee_sitting(term: int, item: Any, response_sha256: str, where: str) -> Record:
        code = require(item, "code", str, where)
        if not _CODE.match(code):
            raise SchemaError("COMMITTEE_CODE", where)
        number = non_negative(item, "num", where)
        day = date_text(require(item, "date", str, where), where + ".date")
        start = optional(item, "startDateTime", str, where)
        # The whole 10th term (4891 committee sittings, API measured 20 XII 2026): 135 agendas longer than 30 lines, the
        # longest 82. The former limit of 30 cut them silently; 140 = the limit of a plenary agenda (html_agenda).
        cut: dict[str, int] = {}
        agenda = capped(html_to_lines(item.get("agenda"), max_lines=100_000, max_length=500), COMMITTEE_AGENDA_LINES, "agenda", cut)
        joint = [entry.get("code") for entry in item.get("jointWith") or []
                 if isinstance(entry, dict) and isinstance(entry.get("code"), str) and _CODE.match(entry["code"])]
        payload = {"term": term, "committee_code": code, "number": number, "date": day, "start_local": start,
                   "end_local": optional(item, "endDateTime", str, where), "room": clean_text(item.get("room"), 120),
                   "city": clean_text(item.get("city"), 80), "closed": item.get("closed") is True,
                   "remote": item.get("remote") is True, "source_status": clean_text(item.get("status"), 40),
                   "joint_with": joint[:10], "agenda": agenda}
        if cut:
            payload["lists_cut"] = cut                   # only when cut: other payloads (and their hashes) stay as they were
        api_url = "%s/term%d/committees/%s/sittings/%d" % (API, term, quote(code, safe=""), number)
        return Record(
            canonical_id=tid(term, "committee-sitting", code, number), record_type="sejm_committee_sitting",
            source_id="sejm-proceedings", source_record_id="%d/%s/%d" % (term, code, number), payload=payload,
            response_sha256=response_sha256, title=(agenda[0] if agenda else "Posiedzenie komisji %s" % code),
            document_url=api_url, api_url=api_url,
            occurred_at=warsaw_local_to_utc(start, where + ".startDateTime") if start else day,
            effective_from=day, effective_to=day, status=payload["source_status"])


# -------------------------------------------------------------------------- legislation

STAGES_LIMIT, STAGES_DEPTH = 160, 4
PRINTS_KEPT = 10
_RCL = re.compile(r"^[A-Z]{1,8}(-\d{1,6}){3}$")


def flatten_stages(term: int, stages: Any, where: str, depth: int = 0, out: list | None = None) -> list[dict[str, Any]]:
    out = [] if out is None else out
    if stages is None:
        return out
    if not isinstance(stages, list):
        raise SchemaError("FIELD_TYPE", where)
    for position, stage in enumerate(stages):
        spot = "%s[%d]" % (where, position)
        if not isinstance(stage, dict):
            raise SchemaError("FIELD_TYPE", spot)
        if len(out) >= STAGES_LIMIT or depth > STAGES_DEPTH:
            return out
        entry: dict[str, Any] = {"depth": depth, "name": clean_text(require(stage, "stageName", str, spot), 240),
                                 "date": date_text(stage.get("date"), spot + ".date"),
                                 "type": clean_text(stage.get("stageType"), 60)}
        for source_key, key, limit in (("decision", "decision", 300), ("comment", "comment", 300),
                                       ("position", "position", 200), ("organ", "organ", 200),
                                       ("proposal", "proposal", 300), ("committeeCode", "committee_code", 24),
                                       ("printNumber", "print_number", 16), ("rapporteurName", "rapporteur", 120)):
            value = stage.get(source_key)
            if isinstance(value, str) and value.strip():
                entry[key] = clean_text(value, limit)
        if isinstance(stage.get("sittingNum"), int) and not isinstance(stage.get("sittingNum"), bool):
            entry["sitting"] = stage["sittingNum"]
        for source_key, key in (("reportFile", "report_url"), ("textAfter3", "text_after_third_reading_url")):
            url = https_url(stage.get(source_key), LINK_HOSTS, spot)
            if url:
                entry[key] = url
        voting = stage.get("voting")
        if isinstance(voting, dict):
            try:
                sitting = non_negative(voting, "sitting", spot)
                number = non_negative(voting, "votingNumber", spot)
                entry["voting"] = {
                    "canonical_id": tid(term, "voting", sitting, number), "sitting": sitting, "voting_number": number,
                    "date_local": voting.get("date") if isinstance(voting.get("date"), str) else None,
                    "topic": clean_text(voting.get("topic"), 300),
                    "yes": non_negative(voting, "yes", spot), "no": non_negative(voting, "no", spot),
                    "abstain": non_negative(voting, "abstain", spot),
                    "majority_votes": non_negative(voting, "majorityVotes", spot, 0)}
            except SchemaError:
                entry["voting"] = None
        elif voting is not None:
            entry["voting"] = None                             # not understood, which is not "no voting"
        out.append(entry)
        flatten_stages(term, stage.get("children"), spot + ".children", depth + 1, out)
    return out


def process_record(term: int, item: Any, response_sha256: str, where: str, *,
                   header_mark: str | None = None) -> tuple[Record, list[Link]]:
    number = require(item, "number", str, where)
    if not _NUMBER.match(number):
        raise SchemaError("PROCESS_NUMBER", where)
    title = clean_text(require(item, "title", str, where), 600)
    passed = item.get("passed") if isinstance(item.get("passed"), bool) else None
    closure = date_text(item.get("closureDate"), where + ".closureDate")
    # Closed without a word on `passed`: how it ended is not known, and "not adopted" would be a claim of our own.
    status = "PASSED" if passed else "IN_PROGRESS" if not closure else "CLOSED_WITHOUT_ADOPTION" if passed is False else "UNKNOWN"
    eli = item.get("ELI") if isinstance(item.get("ELI"), str) and _ELI.match(item["ELI"]) else None
    stages = flatten_stages(term, item.get("stages"), where + ".stages")
    rcl_number = clean_text(item.get("rclNum"), 40)
    rcl_url = https_url(item.get("rclLink"), LINK_HOSTS, where + ".rclLink")
    change_local = header_mark or optional(item, "changeDate", str, where)
    payload: dict[str, Any] = {
        "term": term, "number": number, "document_type": clean_text(item.get("documentType"), 80),
        "document_type_code": clean_text(item.get("documentTypeEnum"), 40),
        "title_final": clean_text(item.get("titleFinal"), 400), "description": clean_text(item.get("description"), 900),
        "comments": clean_text(item.get("comments"), 400), "eu_related": clean_text(item.get("UE"), 20),
        "urgency_status": clean_text(item.get("urgencyStatus"), 30),
        "shorten_procedure": item.get("shortenProcedure") is True, "passed": passed, "closure_date": closure,
        "process_start_date": date_text(item.get("processStartDate"), where + ".processStartDate"),
        "document_date": date_text(item.get("documentDate"), where + ".documentDate"),
        "eli": eli, "display_address": clean_text(item.get("displayAddress"), 60),
        "rcl_number": rcl_number, "rcl_url": rcl_url,
        "prints_considered_jointly": [value for value in item.get("printsConsideredJointly") or []
                                      if isinstance(value, str) and _NUMBER.match(value)][:30],
        "links": links_by_rel(item), "stages": stages, "stage_count": len(stages),
        "last_stage": latest_stage(stages),
        "source_change_local": change_local,
    }
    canonical = tid(term, "process", number)
    page = "https://www.sejm.gov.pl/Sejm%d.nsf/PrzebiegProc.xsp?nr=%s" % (term, quote(number, safe=""))
    record = Record(
        canonical_id=canonical, record_type="sejm_process", source_id="sejm-legislative-processes",
        source_record_id="%d/%s" % (term, number), payload=payload, response_sha256=response_sha256, title=title,
        document_url=page, api_url="%s/term%d/processes/%s" % (API, term, quote(number, safe="")),
        occurred_at=payload["process_start_date"], published_at=payload["document_date"],
        source_updated_at=warsaw_local_to_utc(change_local, where + ".changeDate") if change_local else None,
        effective_to=closure, status=status)
    links = [Link(canonical, "INITIATED_BY_PRINT", tid(term, "print", number),
                  {"basis": "process number equals the number of the initiating print"})]
    if eli:
        links.append(Link(canonical, "PUBLISHED_AS", "eli:" + eli,
                          {"basis": "ELI identifier in the Sejm process record", "field": "ELI", "value": eli}))
    if rcl_number:
        links.append(Link(canonical, "HAS_GOVERNMENT_STAGE", "rcl:project:" + rcl_number,
                          {"basis": "RCL number in the Sejm process record", "field": "rclNum", "value": rcl_number,
                           "url": rcl_url}))
    for stage in stages:
        voting = stage.get("voting")
        if voting:
            links.append(Link(canonical, "DECIDED_IN_VOTING", voting["canonical_id"],
                              {"basis": "voting embedded in a process stage", "stage": stage["name"], "date": stage["date"]}))
    return record, links


def stated_process_links(record: Record, links: list[Link]) -> dict[str, frozenset[str]]:
    """GI-I38 for a process record: {relation: ids at the other end} for the relations it states in full. ELI and rclNum
    hold one value: a new one replaces the old, a record without the field or with another text says nothing. The votings
    count when the stages are there, are not cut, no voting stage lacks its voting and each voting was understood."""
    ends = {relation: frozenset(link.to_id for link in links if link.relation == relation)
            for relation in ("PUBLISHED_AS", "HAS_GOVERNMENT_STAGE", "DECIDED_IN_VOTING")}
    stages = record.payload["stages"]
    if not stages or len(stages) >= STAGES_LIMIT or any(
            stage["depth"] >= STAGES_DEPTH or not stage.get("voting", stage["type"] != "Voting") for stage in stages):
        del ends["DECIDED_IN_VOTING"]
    if not _RCL.match(record.payload["rcl_number"] or ""):
        del ends["HAS_GOVERNMENT_STAGE"]
    return {relation: ids for relation, ids in ends.items() if ids or relation == "DECIDED_IN_VOTING"}


def other_statement(ctx: RunContext, anchor: str, side: str) -> Callable[[str], str | None]:
    """PUBLISHED_AS is the one relation two sources state: the process (its ELI) and the act (its prints). For
    settle_links at `anchor`: the source whose stored record at the other end states the link too, or None."""
    def source(other_id: str) -> str | None:
        other = ctx.store.record(other_id)
        if other is None:
            return None
        if side == "from":
            prints = other["payload"].get("prints") or []      # an act record keeps the first PRINTS_KEPT of them
            states = len(prints) >= PRINTS_KEPT or any(entry.get("process_id") == anchor for entry in prints)
        else:
            states = "eli:%s" % other["payload"].get("eli") == anchor
        return other["source_id"] if states else None
    return source


class SejmLegislation(_SejmBase):
    source_id = "sejm-legislative-processes"
    title = "Sejm RP — procesy legislacyjne i druki"
    parser_version = "sejm-legislation/1"
    rights = PROCESS_RIGHTS
    domain = "poland-legislation"
    schedule = SchedulePolicy(interval_seconds=3600, freshness_seconds=2 * 86400, partial_retry_seconds=300,
                              quiet_interval_seconds=3 * 3600)
    limits = Limits(minimum_interval_seconds=1.0, max_requests_per_run=60, max_response_bytes=4_000_000,
                    max_bytes_per_run=20_000_000)
    initial_days = 21
    page_size = 200
    prints_every_hours = 6
    prints_keep_days = 45
    # One process whose detail the server keeps failing (19 XII 2026 09:22Z and 12:46Z: listing 200 in 3 s, then the
    # newest detail hung past the gateway three times) must not fail the whole source, hold back every other change and
    # be retried first in every run. It is deferred: tried again after 15 min, 30 min, 1 h... (at most 6 h), and given
    # up, reported as a rejection, after max_detail_attempts failed fetches; a later change of the process brings it
    # back. Errors of the run itself (budgets, rate limit) still end the run.
    max_detail_attempts = 6
    defer_first_seconds = 900
    defer_max_seconds = 6 * 3600
    max_deferred = 200

    def quiet(self, store: SourceStore, start: datetime, end: datetime) -> bool:
        """Cisza = każdy dzień okna (czas warszawski) jest wolny od pracy, żaden dzień posiedzenia o nie nie zahacza
        i nie czeka żaden odłożony szczegół procesu. W dni robocze zostaje odstęp 1 h."""
        deferred = store.checkpoint(self.source_id, "deferred_details") or {}
        if not isinstance(deferred, dict) or any(isinstance(entry, dict) and entry.get("next") is not None
                                                 for entry in deferred.values()):
            return False
        day, last = start.astimezone(WARSAW).date(), end.astimezone(WARSAW).date()
        while day <= last:
            if not poland_day_off(day):
                return False
            day += timedelta(days=1)
        term = store.checkpoint(self.source_id, "term")
        days = sitting_days(store, term.get("num") if isinstance(term, dict) else None, start)
        return days is not None and not sitting_touches(days, start, end)

    def run(self, ctx: RunContext) -> None:
        term = current_term(ctx)
        since = ctx.checkpoint("modified_since")
        if not since or since > wall_ceiling(ctx.now()):        # GI-I43: a cursor of a clock that ran ahead skips real changes
            since = local_stamp(ctx.now() - timedelta(days=self.initial_days))
        # The list is ordered by print number whatever sort is requested (checked against the
        # live API), so the cursor is the start time of a complete pass, not a position in it.
        pass_started = local_stamp(ctx.now() - timedelta(minutes=10))
        pending: list[tuple[str, str]] = []
        listed = 0
        offset = 0
        while True:
            if not ctx.can_fetch(reserve=1):
                ctx.mark_partial("REQUEST_BUDGET")
                return
            url = "%s/term%d/processes?modifiedSince=%s&limit=%d&offset=%d" % (API, term, asked_since(since),
                                                                               self.page_size, offset)
            page, _response = ctx.get_json(url)
            if not isinstance(page, list):
                raise SchemaError("ROOT_TYPE", "processes")
            for position, header in enumerate(page):
                where = "processes[%d]" % (offset + position)
                try:
                    mark = require(header, "changeDate", str, where)
                    number = require(header, "number", str, where)
                    if not _NUMBER.match(number):
                        raise SchemaError("PROCESS_NUMBER", where)
                except SchemaError as error:
                    ctx.reject(where, error.code)
                    continue
                stored = ctx.store.record(tid(term, "process", number))
                if not stored or stored["payload"].get("source_change_local") != mark:
                    pending.append((mark, number))
            listed += len(page)
            offset += len(page)
            if len(page) < self.page_size:
                break
        pending.sort(reverse=True)   # newest change first: what the reader most likely wants to see
        ctx.notes["changed_listed"] = listed
        ctx.notes["details_needed"] = len(pending)
        work = self._work(ctx, term, pending)
        complete = True
        answered = 0
        failed: TransportError | None = None
        failed_count = 0
        for mark, number in work:
            if not ctx.can_fetch(reserve=1):
                ctx.mark_partial("PROCESS_DETAILS_PENDING")
                complete = False
                break
            try:
                detail, response = ctx.get_json("%s/term%d/processes/%s" % (API, term, quote(number, safe="")),
                                                ok_statuses=(200, 404))
            except TransportError as error:
                if error.code in _RUN_WIDE_TRANSPORT_ERRORS:
                    raise
                self._defer(ctx, number, mark, error.code)
                failed, failed_count = error, failed_count + 1
                continue
            answered += 1
            # The detail states its own last change: earlier than the listing's, it is a stale copy at the source. It is kept
            # under its own mark and asked for again later; under the listing's mark the real change would never be fetched.
            own = detail.get("changeDate") if response.status == 200 and isinstance(detail, dict) else None
            stale = (isinstance(own, str) and bool(_LOCAL_DATETIME.match(own)) and bool(_LOCAL_DATETIME.match(mark))
                     and own[:19] < mark[:19])
            with ctx.unit():
                if response.status != 200:
                    ctx.reject("process/" + number, "NOT_FOUND")
                else:
                    try:
                        record, links = process_record(term, detail, response.sha256, "process",
                                                       header_mark=own if stale else mark)
                    except SchemaError as error:
                        ctx.reject("process/" + number, error.code)
                    else:
                        if ctx.put_record(record) not in NOT_KEPT:
                            for link in links:
                                ctx.put_link(link)
                            # an answer known to be out of date says what it adds, not what the source withdrew since
                            for relation, keep in ({} if stale else stated_process_links(record, links)).items():
                                ctx.settle_links(record.canonical_id, "from", relation, keep,
                                                 {"basis": "Sejm process record", "relation": relation,
                                                  "response_sha256": response.sha256},
                                                 other_statement(ctx, record.canonical_id, "from")
                                                 if relation == "PUBLISHED_AS" else None)
                if not stale:
                    self._settle(ctx, number)
            if stale:
                self._defer(ctx, number, mark, "DETAIL_OLDER_THAN_LIST")
        if failed is not None and failed_count >= 2 and not answered:
            # Not one bad process but the details as a whole: the source failed (the deferrals are kept, so the
            # next run does not start with the same detail again).
            raise failed
        # Deferred details are kept apart from the cursor: it moves on, they are fetched when due.
        if complete:
            ctx.set_checkpoint("modified_since", pass_started)
        self._prints(ctx, term)

    def _work(self, ctx: RunContext, term: int, pending: list[tuple[str, str]]) -> list[tuple[str, str]]:
        """The details to fetch in this run: listed changes newest first, then deferred details that are due.
        A deferred detail still waiting is skipped (counted in the notes); one given up is skipped until the process
        changes again (a new change mark gives it a fresh start)."""
        deferred = ctx.checkpoint("deferred_details") or {}
        if not isinstance(deferred, dict):
            deferred = {}
        now = ctx.now_text()
        fresh: list[tuple[str, str]] = []
        due: list[tuple[str, str]] = []
        waiting = given_up = 0
        listed = set()
        changed = False
        for mark, number in pending:
            listed.add(number)
            entry = deferred.get(number)
            if not isinstance(entry, dict):
                fresh.append((mark, number))
                continue
            if entry.get("mark") != mark:            # the process changed since it was deferred
                entry["mark"] = mark
                changed = True
                if entry.get("next") is None:        # given up for the old mark: a fresh start
                    entry.update(attempts=0, next=now)
            if entry.get("next") is None:
                given_up += 1
            elif str(entry.get("next")) <= now:
                due.append((mark, number))
            else:
                waiting += 1
        for number, entry in sorted(deferred.items()):
            if number in listed or not isinstance(entry, dict):
                continue
            stored = ctx.store.record(tid(term, "process", number))
            if entry.get("next") is None or (stored and stored["payload"].get("source_change_local") == entry.get("mark")):
                deferred.pop(number)                 # given up and no longer listed, or stored meanwhile
                changed = True
            elif str(entry.get("next")) <= now:
                due.append((str(entry.get("mark") or ""), number))
            else:
                waiting += 1
        if changed:
            with ctx.unit():
                ctx.set_checkpoint("deferred_details", deferred)
        if waiting:
            ctx.notes["details_deferred_waiting"] = waiting
        if given_up:
            ctx.notes["details_given_up_unchanged"] = given_up
        return fresh + due

    def _defer(self, ctx: RunContext, number: str, mark: str, code: str) -> None:
        """A failed detail fetch: tried again later with a growing delay, or given up (and reported as a rejection)
        after max_detail_attempts failures. The run goes on with the other details."""
        with ctx.unit():
            deferred = ctx.checkpoint("deferred_details") or {}
            if not isinstance(deferred, dict):
                deferred = {}
            entry = deferred.get(number) if isinstance(deferred.get(number), dict) else {}
            attempts = int(entry.get("attempts") or 0) + 1
            if attempts >= self.max_detail_attempts or (number not in deferred and len(deferred) >= self.max_deferred):
                ctx.reject("process/" + number, code[:48] + ":GIVEN_UP")
                deferred[number] = {"mark": mark, "attempts": attempts, "next": None, "error": code[:60]}
            else:
                delay = min(self.defer_first_seconds * 2 ** (attempts - 1), self.defer_max_seconds)
                deferred[number] = {"mark": mark, "attempts": attempts, "error": code[:60],
                                    "next": utc_text(ctx.now() + timedelta(seconds=delay))}
            ctx.set_checkpoint("deferred_details", deferred)
        ctx.mark_partial("PROCESS_DETAILS_DEFERRED")
        notes = ctx.notes.setdefault("details_deferred", [])
        if len(notes) < 25:
            notes.append({"process": number, "error": code[:60], "attempt": attempts})

    @staticmethod
    def _settle(ctx: RunContext, number: str) -> None:
        """The detail was answered (stored or rejected): it leaves the deferred list. Inside the caller's unit."""
        deferred = ctx.checkpoint("deferred_details") or {}
        if isinstance(deferred, dict) and number in deferred:
            deferred.pop(number)
            ctx.set_checkpoint("deferred_details", deferred)

    def _prints(self, ctx: RunContext, term: int) -> None:
        now = ctx.now()
        last = ctx.checkpoint("prints_fetched_at")
        if last and 0 <= (now - datetime.fromisoformat(last)).total_seconds() < self.prints_every_hours * 3600:      # GI-I43
            return
        if not ctx.can_fetch():
            ctx.mark_partial("REQUEST_BUDGET")
            return
        data, response = ctx.get_json("%s/term%d/prints" % (API, term))
        if not isinstance(data, list):
            raise SchemaError("ROOT_TYPE", "prints")
        cutoff = (ctx.today_warsaw() - timedelta(days=self.prints_keep_days)).isoformat()
        with ctx.unit():
            for position, item in enumerate(data):
                where = "prints[%d]" % position
                try:
                    number = require(item, "number", str, where)
                    if not _NUMBER.match(number):
                        raise SchemaError("PRINT_NUMBER", where)
                    change_local = optional(item, "changeDate", str, where)
                    delivery = date_text(item.get("deliveryDate"), where + ".deliveryDate")
                    if max(change_local or "", delivery or "")[:10] < cutoff:
                        continue
                    record, links = self._print(term, number, item, change_local, delivery, response.sha256, where)
                except SchemaError as error:
                    ctx.reject(where, error.code)
                    continue
                if ctx.put_record(record) in NOT_KEPT:
                    continue                                   # links of a version that was not kept
                for link in links:
                    ctx.put_link(link)
                stated = item.get("processPrint")
                if isinstance(stated, list) and len(stated) == len(links):      # each entry understood, none cut
                    ctx.settle_links(record.canonical_id, "from", "PART_OF_PROCESS", {link.to_id for link in links},
                                     {"basis": "processPrint field of the print record", "response_sha256": response.sha256})
            ctx.set_checkpoint("prints_fetched_at", now.isoformat())

    @staticmethod
    def _print(term: int, number: str, item: Any, change_local: str | None, delivery: str | None,
               response_sha256: str, where: str) -> tuple[Record, list[Link]]:
        title = clean_text(require(item, "title", str, where), 600)
        base = "%s/term%d/prints/%s" % (API, term, quote(number, safe=""))
        # The API lists the attachments in no fixed order (3399: "3399.pdf" first on 25 XI, last on 27 XI). Taken as given,
        # the print's official link followed the first one, so it jumped to "…-uzasadnienie.docx" or "…-ustawa.docx" and
        # each reordering stored a revision with no change at the source. Fixed order: the print itself ("<number>.pdf")
        # first, then other PDFs, then the rest by name — the link is the print whenever the source has it.
        names = sorted({name for name in item.get("attachments") or []
                        if isinstance(name, str) and re.match(r"^[0-9A-Za-z._-]{1,80}$", name)},
                       key=lambda name: (name.lower() != number.lower() + ".pdf", not name.lower().endswith(".pdf"), name))
        attachments = [{"name": name, "url": base + "/" + quote(name, safe="")} for name in names[:20]]
        stated = item.get("processPrint")
        process_prints = [value for value in (stated if isinstance(stated, list) else ())      # a text is no list of its letters
                          if isinstance(value, str) and _NUMBER.match(value)][:10]
        payload = {"term": term, "number": number, "document_date": date_text(item.get("documentDate"), where),
                   "delivery_date": delivery, "attachments": attachments, "process_prints": process_prints,
                   "additional_prints": [entry.get("number") for entry in item.get("additionalPrints") or []
                                         if isinstance(entry, dict) and isinstance(entry.get("number"), str)][:20]}
        canonical = tid(term, "print", number)
        record = Record(
            canonical_id=canonical, record_type="sejm_print", source_id="sejm-legislative-processes",
            source_record_id="%d/print/%s" % (term, number), payload=payload, response_sha256=response_sha256,
            title=title, document_url=attachments[0]["url"] if attachments else base, api_url=base,
            occurred_at=payload["document_date"], published_at=delivery,
            source_updated_at=warsaw_local_to_utc(change_local, where + ".changeDate") if change_local else None)
        links = [Link(canonical, "PART_OF_PROCESS", tid(term, "process", value),
                      {"basis": "processPrint field of the print record", "value": value}) for value in process_prints]
        return record, links


# ------------------------------------------------------------------------------ members

class SejmMembers(_SejmBase):
    source_id = "sejm-members"
    title = "Sejm RP — posłowie i kluby"
    parser_version = "sejm-members/1"
    schedule = SchedulePolicy(interval_seconds=86400, freshness_seconds=7 * 86400)

    def run(self, ctx: RunContext) -> None:
        term = current_term(ctx)
        data, response = ctx.get_json("%s/term%d/MP" % (API, term))
        if not isinstance(data, list):
            raise SchemaError("ROOT_TYPE", "MP")
        with ctx.unit():
            for position, item in enumerate(data):
                where = "MP[%d]" % position
                try:
                    mp_id = require(item, "id", int, where)
                    name = clean_text(require(item, "firstLastName", str, where), 120)
                    # Data minimisation: public mandate facts only (no birth data, e-mail, profession).
                    payload = {"term": term, "id": mp_id, "name": name,
                               "last_first_name": clean_text(item.get("lastFirstName"), 120),
                               "club": clean_text(item.get("club"), 40),
                               # None = the source does not say; only an explicit false means that the mandate has expired
                               "active": item.get("active") if isinstance(item.get("active"), bool) else None,
                               "district_number": item.get("districtNum") if isinstance(item.get("districtNum"), int) else None,
                               "district_name": clean_text(item.get("districtName"), 80),
                               "voivodeship": clean_text(item.get("voivodeship"), 60),
                               "mandate_expiry_date": date_text(item.get("mandateExpiryDate"), where)}
                except SchemaError as error:
                    ctx.reject(where, error.code)
                    continue
                api_url = "%s/term%d/MP/%d" % (API, term, mp_id)
                kept = ctx.put_record(Record(
                    canonical_id=tid(term, "mp", mp_id), record_type="sejm_mp", source_id=self.source_id,
                    source_record_id="%d/%d" % (term, mp_id), payload=payload, response_sha256=response.sha256,
                    title=name, document_url=api_url, api_url=api_url,
                    status={True: "ACTIVE", False: "INACTIVE"}.get(payload["active"], "UNKNOWN")))
                if payload["club"] and kept not in NOT_KEPT:
                    ctx.put_link(Link(tid(term, "mp", mp_id), "MEMBER_OF_CLUB", tid(term, "club", payload["club"]),
                                      {"basis": "club field of the MP record", "value": payload["club"]}))
                    # GI-I38: the record names the MP's one club now; an earlier club is no current membership. A record
                    # without a club says nothing about it: nothing retracted.
                    ctx.settle_links(tid(term, "mp", mp_id), "from", "MEMBER_OF_CLUB", {tid(term, "club", payload["club"])},
                                     {"basis": "club field of the MP record", "value": payload["club"],
                                      "response_sha256": response.sha256})
        data, response = ctx.get_json("%s/term%d/clubs" % (API, term))
        if not isinstance(data, list):
            raise SchemaError("ROOT_TYPE", "clubs")
        with ctx.unit():
            for position, item in enumerate(data):
                where = "clubs[%d]" % position
                try:
                    club_id = require(item, "id", str, where)
                    if not _CODE.match(club_id):
                        raise SchemaError("CLUB_ID", where)
                    name = clean_text(require(item, "name", str, where), 200)
                    members = item.get("membersCount") if isinstance(item.get("membersCount"), int) else None
                except SchemaError as error:
                    ctx.reject(where, error.code)
                    continue
                api_url = "%s/term%d/clubs/%s" % (API, term, quote(club_id, safe=""))
                ctx.put_record(Record(
                    canonical_id=tid(term, "club", club_id), record_type="sejm_club", source_id=self.source_id,
                    source_record_id="%d/club/%s" % (term, club_id),
                    payload={"term": term, "id": club_id, "name": name, "members_count": members},
                    response_sha256=response.sha256, title=name, document_url=api_url, api_url=api_url))


# ------------------------------------------------------------------------ interpellations

class SejmInterpellations(_SejmBase):
    source_id = "sejm-interpellations"
    title = "Sejm RP — interpelacje i odpowiedzi"
    parser_version = "sejm-interpellations/2"   # /2: full lists of authors, addressees and replies
    schedule = SchedulePolicy(interval_seconds=6 * 3600, freshness_seconds=3 * 86400, partial_retry_seconds=600)
    limits = Limits(minimum_interval_seconds=1.0, max_requests_per_run=8, max_response_bytes=3_000_000,
                    max_bytes_per_run=12_000_000)
    initial_days = 5
    page_size = 50

    def run(self, ctx: RunContext) -> None:
        term = current_term(ctx)
        # A cursor mark must be a Warsaw wall time no later than now (+1 h of clock skew): a future-dated item would move
        # the cursor past every real change, a malformed one would break the next URL.
        ceiling = wall_ceiling(ctx.now())
        since = ctx.checkpoint("modified_since") or local_stamp(ctx.now() - timedelta(days=self.initial_days))
        offset = int(ctx.checkpoint("modified_offset") or 0)
        if not (isinstance(since, str) and _LOCAL_DATETIME.match(since) and since <= ceiling):
            ctx.notes["cursor_reset"] = True                   # a cursor stored before marks were validated
            since, offset = local_stamp(ctx.now() - timedelta(days=self.initial_days)), 0
            ctx.set_checkpoint("modified_since", since)
            ctx.set_checkpoint("modified_offset", 0)
        while True:
            if not ctx.can_fetch():
                ctx.mark_partial("REQUEST_BUDGET")
                return
            url = "%s/term%d/interpellations?modifiedSince=%s&limit=%d&offset=%d&sort_by=lastModified" % (
                API, term, quote(asked_since(since), safe=":"), self.page_size, offset)
            page, response = ctx.get_json(url)
            if not isinstance(page, list):
                raise SchemaError("ROOT_TYPE", "interpellations")
            listed: list[str] = []
            marks = []                                         # marks of accepted items only: the next cursor
            with ctx.unit():
                for position, item in enumerate(page):
                    where = "interpellations[%d]" % position
                    mark = require(item, "lastModified", str, where)
                    if not _LOCAL_DATETIME.match(mark):
                        ctx.reject(where, "CURSOR_VALUE")
                        continue
                    if listed and mark < listed[-1]:
                        raise SchemaError("SORT_ORDER", where)
                    listed.append(mark)
                    try:
                        if mark > ceiling:
                            raise SchemaError("CURSOR_VALUE", where + ".lastModified")
                        ctx.put_record(self._record(term, item, response.sha256, where))
                    except SchemaError as error:
                        ctx.reject(where, error.code)
                        continue
                    marks.append(mark)
                # Anything other than exactly one full page means the listing is exhausted
                # (a server that ignores the limit has, by definition, returned everything).
                last_page = len(page) != self.page_size
                if last_page:
                    if marks:
                        ctx.set_checkpoint("modified_since", marks[-1])
                    ctx.set_checkpoint("modified_offset", 0)
                elif marks and marks[-1] > since:
                    since, offset = marks[-1], 0
                    ctx.set_checkpoint("modified_since", since)
                    ctx.set_checkpoint("modified_offset", 0)
                else:
                    offset += self.page_size
                    ctx.set_checkpoint("modified_offset", offset)
            if last_page:
                return

    @staticmethod
    def _record(term: int, item: Any, response_sha256: str, where: str) -> Record:
        number = non_negative(item, "num", where)
        title = clean_text(require(item, "title", str, where), 600)
        replies = []
        for reply in item.get("replies") or []:
            if not isinstance(reply, dict):
                continue
            replies.append({"key": clean_text(reply.get("key"), 40),
                            "receipt_date": date_text(reply.get("receiptDate"), where + ".replies"),
                            "from": clean_text(reply.get("from"), 200),
                            # V51-RUN-11 (S2-196): no information stays None. It used to become False, that is "an answer".
                            "prolongation": said if isinstance(said := reply.get("prolongation"), bool) else None,
                            "only_attachment": reply.get("onlyAttachment") is True,
                            "url": links_by_rel(reply).get("web-body") or links_by_rel(reply).get("body")})
        told = {reply["prolongation"] for reply in replies}
        cut: dict[str, int] = {}
        status = "ANSWERED" if False in told else "UNKNOWN" if None in told else "PROLONGED" if replies else "AWAITING_REPLY"
        modified = require(item, "lastModified", str, where)
        rel = links_by_rel(item)
        api_url = "%s/term%d/interpellations/%d" % (API, term, number)
        payload = {"term": term, "number": number, "receipt_date": date_text(item.get("receiptDate"), where),
                   "sent_date": date_text(item.get("sentDate"), where),
                   # Measured 20 XII 2026: interpellations signed by 42-49 MPs (stored 40), 18055 addressed to 18 ministers
                   # with 25 replies (stored 12 and 20). Limits now: every MP of the Sejm, 60 addressees, 200 replies.
                   "from_mp_ids": capped([value for value in item.get("from") or [] if isinstance(value, str) and value.isdigit()],
                                         460, "from_mp_ids", cut),
                   "to": capped([clean_text(value, 200) for value in item.get("to") or [] if isinstance(value, str)], 60, "to", cut),
                   "replies": capped(replies, 200, "replies", cut),
                   "answer_delayed_days": item.get("answerDelayedDays") if isinstance(item.get("answerDelayedDays"), int) else None}
        if cut:
            payload["lists_cut"] = cut
        return Record(
            canonical_id=tid(term, "interpellation", number), record_type="sejm_interpellation",
            source_id="sejm-interpellations", source_record_id="%d/%d" % (term, number), payload=payload,
            response_sha256=response_sha256, title=title, document_url=rel.get("web-description") or api_url,
            api_url=api_url, occurred_at=payload["receipt_date"], published_at=payload["sent_date"],
            source_updated_at=warsaw_local_to_utc(modified, where + ".lastModified"), status=status)
