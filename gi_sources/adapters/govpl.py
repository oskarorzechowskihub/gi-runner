"""KPRM: the register of planned legislative and programme work of the Council of Ministers.

Official access is the CSV export offered on the register page itself
(https://www.gov.pl/web/premier/wplip-rm, "Pobierz dane do pliku csv"). There is no
documented API or feed; the export address is read from the page on every run,
so a republished register is followed without a code change.

Everything here is a declaration of the government: a plan or an adoption by the
Council of Ministers, never an enacted or binding law. The record status says so.

Not used on purpose: legislacja.rcl.gov.pl (Rządowy Proces Legislacyjny). Its
robots.txt disallows every client outside a named list, so the adapter does not
fetch it. The bridge between a register number (UD123) and the RM number that the
Sejm publishes exists only there; without it that link stays unresolved.
"""
from __future__ import annotations

import csv
import io
import re
from datetime import date, datetime
from typing import Any

from ..adapter import (Limits, Rights, RunContext, SchedulePolicy, SchemaError, SourceAdapter, clean_text,
                       https_url, warsaw_wall_to_utc)
from ..store import Record, utc_text
from ..transport import TransportError, is_markup

_REGISTER = re.compile(r"""["'](/register-file/Rejestr_(\d{4,12})\.csv)["']""")
_NUMBER = re.compile(r"^[A-Z]{1,5}\d{1,4}$")
_QUARTER = re.compile(r"\b(IV|III|II|I)\s+kwartał\s+(\d{4})", re.I)
_ADOPTED = re.compile(r"przyjęł[ao]\s+(\d{1,2})\s+([a-ząćęłńóśźż]+)\s+(\d{4})", re.I)
_PUBLISHED = re.compile(r"^(\d{4}-\d{2}-\d{2}) (\d{2}):(\d{2})$")
MONTHS = {"stycznia": 1, "lutego": 2, "marca": 3, "kwietnia": 4, "maja": 5, "czerwca": 6, "lipca": 7, "sierpnia": 8,
          "września": 9, "października": 10, "listopada": 11, "grudnia": 12}
QUARTERS = {"I": ("01-01", "03-31"), "II": ("04-01", "06-30"), "III": ("07-01", "09-30"), "IV": ("10-01", "12-31")}
STATUSES = {"zrealizowany": "ADOPTED", "wycofany": "WITHDRAWN", "": "ACTIVE"}
COLUMNS = {
    "number": "Numer projektu", "title": "Tytuł", "kind": "Rodzaj dokumentu", "type": "Typ dokumentu",
    "additional_info": "Informacja dodatkowa",
    "goals": "Cele projektu oraz informacja o przyczynach i potrzebie rozwiązań planowanych w projekcie",
    "essence": "Istota rozwiązań planowanych w projekcie, w tym proponowane środki realizacji",
    "responsible": "Organ odpowiedzialny za opracowanie projektu",
    "cooperating": "Organ współpracujący przy opracowaniu projektu",
    "responsible_person": "Osoba odpowiedzialna", "planned_adoption": "Planowane przyjęcie przez RM",
    "withdrawal_note": "Informacja o rezygnacji z prac nad projektem", "source_status": "Status realizacji",
    "published": "Data publikacji", "page": "Podgląd",
}

KPRM_RIGHTS = Rights(
    ref="official-terms:https://www.gov.pl/web/premier/ponowne-wykorzystywanie:CC-BY-3.0-PL:read-2026-11-25",
    attribution="Źródło: Kancelaria Prezesa Rady Ministrów, gov.pl (CC BY 3.0 PL)",
    terms_url="https://www.gov.pl/web/premier/ponowne-wykorzystywanie",
    public_projection="ALLOW",
    note=("KPRM states that public-sector information on its site may be reused free of charge under CC BY 3.0 PL "
          "unless stated otherwise; the gov.pl footer names CC BY-SA 4.0 for text content. Public projections carry "
          "register metadata only (number, title, kind, status, responsible body, plan, link); descriptive excerpts "
          "stay in the private application. No entry in the pinned source catalog yet."))


def planned_period(text: str | None) -> dict[str, str] | None:
    """The first quarter named in the plan, as a period. A quarter is not turned into a day."""
    match = _QUARTER.search(text or "")
    if not match:
        return None
    quarter, year = match.group(1).upper(), int(match.group(2))
    if not 2000 <= year <= 2100:
        return None
    start, end = QUARTERS[quarter]
    return {"label": "%s kwartał %d" % (quarter, year), "start": "%d-%s" % (year, start), "end": "%d-%s" % (year, end)}


def adopted_on(text: str | None) -> str | None:
    """Date on which the Council of Ministers adopted the item, when the register states it."""
    match = _ADOPTED.search(text or "")
    if not match:
        return None
    month = MONTHS.get(match.group(2).lower())
    if not month:
        return None
    try:
        return date(int(match.group(3)), month, int(match.group(1))).isoformat()
    except ValueError:
        return None


def parse_register(body: bytes) -> tuple[list[dict[str, str]], list[str]]:
    try:
        text = body.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise TransportError("MALFORMED_RESPONSE") from exc
    csv.field_size_limit(600_000)
    try:
        rows = list(csv.reader(io.StringIO(text, newline=""), delimiter=";", quotechar='"', strict=True))
    except csv.Error as exc:
        raise TransportError("MALFORMED_RESPONSE") from exc
    if not rows:
        raise SchemaError("CSV_EMPTY", "register")
    header = [cell.strip() for cell in rows[0]]
    missing = [name for name in COLUMNS.values() if name not in header]
    if missing:
        raise SchemaError("CSV_HEADER", missing[0][:60])
    positions = {key: header.index(name) for key, name in COLUMNS.items()}
    items = []
    problems = []
    for line, row in enumerate(rows[1:], start=2):
        if not row or all(not cell.strip() for cell in row):
            continue
        if len(row) != len(header):
            problems.append("row %d" % line)
            continue
        items.append({key: row[position] for key, position in positions.items()})
    if not items and not problems:
        raise SchemaError("CSV_EMPTY", "register rows")      # V51 R39-06: a header alone is an empty register, not "no change"
    return items, problems


def project_record(source_id: str, item: dict[str, str], response_sha256: str, where: str, fallback_url: str) -> Record:
    number = item["number"].strip()
    if not _NUMBER.match(number):
        raise SchemaError("PROJECT_NUMBER", where)
    title = clean_text(item["title"], 700)
    if not title:
        raise SchemaError("FIELD_MISSING", where + ".title")
    source_status = clean_text(item["source_status"], 40) or ""
    status = STATUSES.get(source_status.lower())
    validation = "VALID"
    if status is None:
        status, validation = "UNKNOWN", "PARTIAL"       # a status the register did not use before: shown, flagged
    plan = clean_text(item["planned_adoption"], 500)
    period = planned_period(plan) if status == "ACTIVE" else None
    adopted = adopted_on(plan) if status == "ADOPTED" else None
    published = None
    match = _PUBLISHED.match(item["published"].strip())
    if match:
        try:
            published = utc_text(warsaw_wall_to_utc(datetime.fromisoformat("%sT%s:%s:00" % match.groups())))
        except (ValueError, OverflowError):            # OverflowError: year 0001 is before UTC day one in Warsaw time
            validation = "PARTIAL"
    elif item["published"].strip():
        validation = "PARTIAL"
    payload: dict[str, Any] = {
        "number": number, "kind": clean_text(item["kind"], 80), "type": clean_text(item["type"], 80),
        "additional_info": clean_text(item["additional_info"], 300),
        "goals": clean_text(item["goals"], 1500), "essence": clean_text(item["essence"], 1500),
        "responsible": clean_text(item["responsible"], 160), "cooperating": clean_text(item["cooperating"], 160),
        "responsible_person": clean_text(item["responsible_person"], 200),
        "planned_adoption": plan, "planned_period": period, "adopted_by_council_on": adopted,
        "withdrawal_note": clean_text(item["withdrawal_note"], 700), "source_status": source_status or None,
        "statement_nature": "INSTITUTION_DECLARATION",
    }
    page = https_url(item["page"].strip(), ("gov.pl",), where + ".page")
    return Record(
        canonical_id="rm:agenda:" + number, record_type="government_project", source_id=source_id,
        source_record_id=number, payload=payload, response_sha256=response_sha256, title=title,
        document_url=page or fallback_url, api_url=None, occurred_at=adopted, published_at=published,
        effective_from=period["start"] if period else None, effective_to=period["end"] if period else None,
        status=status, validation_status=validation)


class RmLegislativeAgenda(SourceAdapter):
    source_id = "gov-rm-legislative-agenda"
    title = "KPRM — wykaz prac legislacyjnych i programowych Rady Ministrów"
    publisher = "Kancelaria Prezesa Rady Ministrów"
    homepage = "https://www.gov.pl/web/premier"
    documentation_url = "https://www.gov.pl/web/premier/wplip-rm"
    allowed_hosts = ("www.gov.pl",)
    parser_version = "gov-rm-agenda/1"
    rights = KPRM_RIGHTS
    domain = "poland-government"
    schedule = SchedulePolicy(interval_seconds=6 * 3600, freshness_seconds=2 * 86400)
    limits = Limits(minimum_interval_seconds=2.0, timeout_seconds=45.0, max_requests_per_run=4,
                    max_response_bytes=30_000_000, max_bytes_per_run=40_000_000)
    page_url = "https://www.gov.pl/web/premier/wplip-rm"

    def run(self, ctx: RunContext) -> None:
        page = ctx.get_bytes(self.page_url, accept="text/html", max_response_bytes=1_000_000)
        found = _REGISTER.findall(page.body.decode("utf-8", "replace"))
        paths = sorted({path for path, _number in found})
        if len(paths) != 1:
            raise SchemaError("REGISTER_LINK", "%d export links on the register page" % len(paths))
        url = "https://www.gov.pl" + paths[0]
        response = ctx.get_bytes(url, accept="text/csv")
        ctx.notes["register_url"] = url
        if is_markup(response.body):
            # V51 R47-01: an HTML page where the CSV file should be (a firewall or maintenance page answered with HTTP 200) is
            # the provider refusing, not a changed register format: as transport.is_markup for JSON (CHECK_PROVIDER, not
            # REVIEW_PARSER), without a retry in this run.
            raise TransportError("MARKUP_INSTEAD_OF_CSV", status=response.status, attempts=response.attempts)
        if response.sha256 == ctx.checkpoint("register_sha256"):
            ctx.notes["unchanged_export"] = True
            return
        items, problems = parse_register(response.body)
        for problem in problems:
            ctx.reject(problem, "CSV_ROW_WIDTH")
        seen: set[str] = set()
        with ctx.unit():
            for index, item in enumerate(items):
                where = "register[%d]" % index
                try:
                    record = project_record(self.source_id, item, response.sha256, where, self.page_url)
                except SchemaError as error:
                    ctx.reject(where, error.code)
                    continue
                if record.canonical_id in seen:
                    ctx.reject(where, "DUPLICATE_NUMBER")
                    continue
                seen.add(record.canonical_id)
                ctx.put_record(record)
            if not seen and (items or problems):
                # V51 R39-04: an export of which no row was accepted is not the register read: not "no change", and its digest
                # is not kept, so the same file is read again (e.g. by a corrected parser) instead of being skipped as known.
                ctx.mark_partial("ALL_ROWS_REJECTED", retry_early=False)
                return
            ctx.set_checkpoint("register_sha256", response.sha256)
            ctx.set_checkpoint("register_rows", len(seen))
