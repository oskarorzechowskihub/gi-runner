"""ELI: acts published in Dziennik Ustaw and Monitor Polski.

Official API: https://api.sejm.gov.pl/eli_pl.html (OpenAPI at /eli/openapi/).

Two bounded streams:
* new publications - acts/search by promulgation date for DU and MP,
* changes          - changes/acts since the last run, applied only to acts already tracked
                     or published inside the tracking window (the feed also reports
                     decades-old acts whose metadata changed).

Dates keep their roles: act date, promulgation (publication), entry into force, repeal.
Act texts are linked, never downloaded. Relations between acts and to Sejm processes
come only from identifiers present in the source record.
"""
from __future__ import annotations

import re
from datetime import date, timedelta
from typing import Any, Mapping
from urllib.parse import quote

from ..adapter import (NOT_KEPT, Limits, Rights, RunContext, SchedulePolicy, SchemaError, SourceAdapter, capped, clean_text, date_text,
                       optional, require, warsaw_local_to_utc)
from ..store import Link, Record
from .sejm import PRINTS_KEPT, asked_since, local_stamp, other_statement, tid, wall_ceiling

API = "https://api.sejm.gov.pl/eli"
PUBLISHERS = ("DU", "MP")
_ELI = re.compile(r"^(DU|MP)/\d{4}/\d{1,5}$")
_STAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}$")         # sejm.local_stamp: Warsaw wall time
_ADDRESS = re.compile(r"^W(DU|MP)\d{11}$")
_FILE = re.compile(r"^[0-9A-Za-z._-]{1,60}$")
_PRINT_NUMBER = re.compile(r"^[0-9A-Za-z-]{1,16}$")
REFERENCE_LINKS = 40        # links per reference group (act_record); a longer group is no complete list of them
IN_FORCE = frozenset({"IN_FORCE", "NOT_IN_FORCE", "UNKNOWN"})
RELATIONS = {"Akty zmienione": "AMENDS", "Akty uchylone": "REPEALS", "Akty zmieniające": "AMENDED_BY",
             "Akty uchylające": "REPEALED_BY", "Podstawa prawna": "HAS_LEGAL_BASIS",
             "Akty wykonawcze": "HAS_EXECUTIVE_ACT", "Tekst jednolity dla aktu": "CONSOLIDATES"}
TEXT_KINDS = {"O": "tekst ogłoszony", "T": "tekst aktu", "U": "tekst ujednolicony", "I": "tekst jednolity", "H": "HTML"}

ELI_RIGHTS = Rights(
    ref="reference/pinned/system/source_policy/SOURCE_INGESTION_CATALOG_V4.json#sejm-eli-legal-acts:ALLOW",
    attribution="Źródło: Kancelaria Sejmu, ELI. Informacja sektora publicznego (ustawa o otwartych danych, Dz.U. 2023 poz. 1524).", terms_url="https://api.sejm.gov.pl/eli_pl.html",
    public_projection="ALLOW",
    note="Official act metadata and identifiers only; texts are linked, not copied.")


def act_record(item: Any, response_sha256: str, where: str) -> tuple[Record, list[Link]]:
    eli = require(item, "ELI", str, where)
    if not _ELI.match(eli):
        raise SchemaError("ELI_FORMAT", where)
    publisher, year_text, position_text = eli.split("/")
    address = require(item, "address", str, where)
    if not _ADDRESS.match(address):
        raise SchemaError("ADDRESS_FORMAT", where)
    title = clean_text(require(item, "title", str, where), 700)
    raw_in_force = item.get("inForce")
    # a value of another type (a list, an object) is unknown, not a TypeError that would end the whole source
    in_force = raw_in_force if isinstance(raw_in_force, str) and raw_in_force in IN_FORCE else "UNKNOWN"
    change_local = optional(item, "changeDate", str, where)
    base = "%s/acts/%s/%s/%s" % (API, publisher, year_text, position_text)
    texts = []
    for text in item.get("texts") or []:
        if isinstance(text, dict) and isinstance(text.get("fileName"), str) and _FILE.match(text["fileName"]):
            kind = text.get("type")
            if not isinstance(kind, str) or kind not in TEXT_KINDS:
                continue
            texts.append({"kind": kind, "label": TEXT_KINDS[kind], "file": text["fileName"],
                          "url": "%s/text/%s/%s" % (base, kind, quote(text["fileName"], safe=""))})
    references: dict[str, Any] = {}
    links: list[Link] = []
    canonical = "eli:" + eli
    raw_references = item.get("references") if isinstance(item.get("references"), dict) else {}
    for group in sorted(raw_references):
        entries = raw_references[group]
        if not isinstance(entries, list):
            continue
        ids = []
        for entry in entries:
            if isinstance(entry, dict) and isinstance(entry.get("id"), str) and _ELI.match(entry["id"]):
                ids.append({"eli": entry["id"], "date": date_text(entry.get("date"), where + ".references") if entry.get("date") else None,
                            "article": clean_text(entry.get("art"), 80)})
        references[clean_text(group, 80) or "?"] = {"count": len(entries), "items": ids[:40]}
        relation = RELATIONS.get(group)
        if relation:
            for entry in ids[:REFERENCE_LINKS]:
                links.append(Link(canonical, relation, "eli:" + entry["eli"],
                                  {"basis": "reference group in the ELI act record", "group": group,
                                   "date": entry["date"], "article": entry["article"]}))
    prints = []
    for entry in item.get("prints") or []:
        if not isinstance(entry, dict):
            continue
        term, number = entry.get("term"), entry.get("number")
        if _print_reference(entry):
            prints.append({"term": term, "number": number, "process_id": tid(term, "process", number)})
            links.append(Link(tid(term, "process", number), "PUBLISHED_AS", canonical,
                              {"basis": "print reference in the ELI act record", "term": term, "print": number}))
    directives: list[dict[str, Any]] = []
    cut: dict[str, int] = {}
    for entry in item.get("directives") or []:
        if isinstance(entry, dict):
            directives.append({"address": clean_text(entry.get("address"), 40), "title": clean_text(entry.get("title"), 300),
                               "date": entry.get("date") if isinstance(entry.get("date"), str) else None})
    payload: dict[str, Any] = {
        "eli": eli, "address": address, "publisher": publisher, "year": int(year_text), "position": int(position_text),
        "display_address": clean_text(item.get("displayAddress"), 60), "type": clean_text(item.get("type"), 80),
        "source_status": clean_text(item.get("status"), 120), "in_force": in_force,
        "act_date": date_text(item.get("announcementDate"), where + ".announcementDate"),
        "promulgation_date": date_text(item.get("promulgation"), where + ".promulgation"),
        "entry_into_force": date_text(item.get("entryIntoForce"), where + ".entryIntoForce"),
        "valid_from": date_text(item.get("validFrom"), where + ".validFrom"),
        "repeal_date": date_text(item.get("repealDate"), where + ".repealDate"),
        "expiration_date": date_text(item.get("expirationDate"), where + ".expirationDate"),
        "legal_status_date": date_text(item.get("legalStatusDate"), where + ".legalStatusDate"),
        "released_by": [clean_text(value, 120) for value in item.get("releasedBy") or [] if isinstance(value, str)][:8],
        "keywords": [clean_text(value, 80) for value in item.get("keywords") or [] if isinstance(value, str)][:30],
        "comments": clean_text(item.get("comments"), 700), "texts": texts[:8],
        "has_pdf": item.get("textPDF") is True, "has_html": item.get("textHTML") is True,
        "pdf_url": base + "/text.pdf" if item.get("textPDF") is True else None,
        # DU/2026/1324 and DU/2026/1421 (consolidated texts) list 25 and 38 directives (API, 20 XII 2026); 20 were stored.
        "prints": prints[:PRINTS_KEPT], "references": references, "directives": capped(directives, 200, "directives", cut),
    }
    if cut:
        payload["lists_cut"] = cut
    record = Record(
        canonical_id=canonical, record_type="legal_act", source_id="sejm-eli-legal-acts", source_record_id=eli,
        payload=payload, response_sha256=response_sha256, title=title,
        document_url="https://isap.sejm.gov.pl/isap.nsf/DocDetails.xsp?id=" + address, api_url=base,
        occurred_at=payload["act_date"], published_at=payload["promulgation_date"],
        source_updated_at=warsaw_local_to_utc(change_local, where + ".changeDate") if change_local else None,
        effective_from=payload["entry_into_force"], effective_to=payload["repeal_date"] or payload["expiration_date"],
        status=in_force)
    return record, links


def _print_reference(entry: Any) -> bool:
    if not isinstance(entry, dict):
        return False
    term, number = entry.get("term"), entry.get("number")
    return isinstance(term, int) and not isinstance(term, bool) and isinstance(number, str) and _PRINT_NUMBER.match(number) is not None


def stated_links(item: Mapping[str, Any]) -> dict[tuple[str, str], frozenset[str]]:
    """GI-I38: the relations this act record states in full, {(side, relation): ids at the other end}, for
    RunContext.settle_links. `prints` (PUBLISHED_AS from the Sejm processes to the act) counts when the field is a list
    of well-formed entries; the reference relations (links from the act) when `references` is an object and the group
    is absent (none) or a list of well-formed entries no longer than the links act_record writes. A field the answer
    lacks, of another type, with an entry not understood, or cut, says nothing about the links: none is retracted."""
    stated: dict[tuple[str, str], frozenset[str]] = {}
    prints = item.get("prints")
    if isinstance(prints, list) and all(_print_reference(entry) for entry in prints):
        stated[("to", "PUBLISHED_AS")] = frozenset(tid(entry["term"], "process", entry["number"]) for entry in prints)
    references = item.get("references")
    if isinstance(references, dict):
        for group, relation in RELATIONS.items():
            entries = references.get(group, [])
            if (isinstance(entries, list) and len(entries) <= REFERENCE_LINKS and
                    all(isinstance(entry, dict) and isinstance(entry.get("id"), str) and _ELI.match(entry["id"]) for entry in entries)):
                stated[("from", relation)] = frozenset("eli:" + entry["id"] for entry in entries)
    return stated


class EliLegalActs(SourceAdapter):
    source_id = "sejm-eli-legal-acts"
    title = "ELI — Dziennik Ustaw i Monitor Polski"
    publisher = "Kancelaria Sejmu"
    homepage = "https://eli.gov.pl/"
    documentation_url = "https://api.sejm.gov.pl/eli_pl.html"
    allowed_hosts = ("api.sejm.gov.pl",)
    parser_version = "eli-acts/2"   # /2: full list of implemented directives (up to 200)
    rights = ELI_RIGHTS
    domain = "poland-law"
    schedule = SchedulePolicy(interval_seconds=2 * 3600, freshness_seconds=3 * 86400, partial_retry_seconds=600)
    limits = Limits(minimum_interval_seconds=1.0, max_requests_per_run=30, max_response_bytes=8_000_000,
                    max_bytes_per_run=40_000_000)
    initial_days = 30
    overlap_days = 5
    tracking_days = 180
    page_size = 50
    change_page_size = 25
    max_change_lookback_days = 3

    def run(self, ctx: RunContext) -> None:
        today = ctx.today_warsaw()
        for publisher in PUBLISHERS:
            key = "published_until." + publisher
            last = ctx.checkpoint(key)
            start = (today - timedelta(days=self.initial_days)) if last is None or _date(last) > today else \
                max(today - timedelta(days=self.tracking_days), _date(last) - timedelta(days=self.overlap_days))
            offset = 0
            complete = True
            while True:
                if not ctx.can_fetch():
                    ctx.mark_partial("REQUEST_BUDGET")
                    return
                url = "%s/acts/search?publisher=%s&pubDateFrom=%s&pubDateTo=%s&limit=%d&offset=%d&sortBy=position&sortDir=asc" % (
                    API, publisher, start.isoformat(), today.isoformat(), self.page_size, offset)
                data, response = ctx.get_json(url)
                items, total = self._page(data, offset, "search")
                with ctx.unit():
                    self._store(ctx, items, response.sha256, "search", track_all=True)
                offset += len(items)
                if offset >= total:
                    break
                if not items:
                    # GI-I37: an empty page before the declared end is no end of the listing: the publications not read
                    # are read again next run (the position of this publisher stays), the run is PARTIAL.
                    ctx.notes.setdefault("search_incomplete", {})[publisher] = {"offset": offset, "total": total}
                    ctx.mark_partial("SEARCH_INCOMPLETE")
                    complete = False
                    break
            if complete:
                ctx.set_checkpoint(key, today.isoformat())
        self._changes(ctx)

    def _changes(self, ctx: RunContext) -> None:
        floor = local_stamp(ctx.now() - timedelta(days=self.max_change_lookback_days))
        unfinished = ctx.checkpoint("changes_pass")
        if _valid_pass(unfinished) and unfinished["pass_started"] >= floor:
            # A pass the budget cut short continues where it stopped, with its own `since`: re-deriving it from the
            # floor and restarting at offset 0 would re-read the same oldest entries every run and never reach the rest.
            since, started, offset = unfinished["pass_since"], unfinished["pass_started"], unfinished["offset"]
        else:
            last = ctx.checkpoint("changes_since")
            if last and last > wall_ceiling(ctx.now()):         # GI-I43: a cursor of a clock that ran ahead skips real changes
                last = None
            if _valid_pass(unfinished):
                # The floor overtook an unfinished pass: what it had not read before the floor is not read any more.
                ctx.notes["changes_gap"] = {"pass_since": unfinished["pass_since"], "offset": unfinished["offset"],
                                            "restarted_from": floor}
            elif last and last < floor:
                ctx.notes["changes_gap"] = {"changes_since": last, "restarted_from": floor}
            since = max(last or floor, floor)
            started = local_stamp(ctx.now())
            offset = 0
        skipped = 0
        while True:
            if not ctx.can_fetch():
                ctx.mark_partial("REQUEST_BUDGET")
                ctx.notes["changes_out_of_scope"] = skipped
                return
            url = "%s/changes/acts?since=%s&limit=%d&offset=%d" % (API, asked_since(since), self.change_page_size, offset)
            data, response = ctx.get_json(url)
            items, total = self._page(data, offset, "changes")
            with ctx.unit():
                skipped += self._store(ctx, items, response.sha256, "changes", track_all=False)
                ctx.set_checkpoint("changes_pass", {"pass_since": since, "pass_started": started,
                                                    "offset": offset + len(items)})
            offset += len(items)
            if offset >= total:
                break
            if not items:
                # GI-I37: an empty page before the declared end (no progress) is not the end of the feed. The pass is
                # not committed: changes_since stays, changes_pass keeps its position and the next run continues it.
                ctx.notes["changes_incomplete"] = {"offset": offset, "total": total}
                ctx.notes["changes_out_of_scope"] = skipped
                ctx.mark_partial("CHANGES_INCOMPLETE")
                return
        ctx.notes["changes_out_of_scope"] = skipped
        with ctx.unit():
            ctx.set_checkpoint("changes_since", started)
            ctx.set_checkpoint("changes_pass", None)

    @staticmethod
    def _items(data: Any, where: str) -> list[Any]:
        if not isinstance(data, dict):
            raise SchemaError("ROOT_TYPE", where)
        return require(data, "items", list, where)

    @classmethod
    def _page(cls, data: Any, offset: int, where: str) -> tuple[list[Any], int]:
        """GI-I37: (items, totalCount) of one page, checked before anything of it is stored. The listing's end is known
        only from a numeric totalCount; a page for another offset than asked, or whose count is not its number of items,
        is not this page. Each is a format error of the source (FAILED_SOURCE_FORMAT): no cursor moves."""
        items = cls._items(data, where)
        total = data.get("totalCount")
        if type(total) is not int or total < 0:
            raise SchemaError("PAGE_TOTAL", where)
        stated = data.get("offset")
        if stated is not None and (type(stated) is not int or stated != offset):
            raise SchemaError("PAGE_OFFSET", where)
        count = data.get("count")
        if count is not None and (type(count) is not int or count != len(items)):
            raise SchemaError("PAGE_COUNT", where)
        return items, total

    def _store(self, ctx: RunContext, items: list[Any], response_sha256: str, where: str, *, track_all: bool) -> int:
        cutoff = (ctx.today_warsaw() - timedelta(days=self.tracking_days)).isoformat()
        skipped = 0
        for position, item in enumerate(items):
            spot = "%s[%d]" % (where, position)
            try:
                record, links = act_record(item, response_sha256, spot)
            except SchemaError as error:
                ctx.reject(spot, error.code)
                continue
            if not track_all:
                tracked = ctx.store.record(record.canonical_id) is not None
                recent = (record.published_at or "") >= cutoff
                if not (tracked or recent):
                    skipped += 1
                    continue
            if ctx.put_record(record) in NOT_KEPT:
                continue                                       # links of a version that was not kept
            for link in links:
                ctx.put_link(link)
            for (side, relation), keep in stated_links(item).items():
                ctx.settle_links(record.canonical_id, side, relation, keep,
                                 {"basis": "complete list in the ELI act record", "relation": relation,
                                  "response_sha256": response_sha256},
                                 other_statement(ctx, record.canonical_id, side) if relation == "PUBLISHED_AS" else None)
        return skipped


def _date(text: str) -> date:
    return date.fromisoformat(text)


def _valid_pass(value: Any) -> bool:
    """The `changes_pass` checkpoint of an unfinished change-feed pass, as _changes writes it."""
    return (isinstance(value, dict) and isinstance(value.get("pass_since"), str) and isinstance(value.get("pass_started"), str)
            and _STAMP.match(value["pass_since"]) is not None and _STAMP.match(value["pass_started"]) is not None
            and type(value.get("offset")) is int and value["offset"] >= 0)
