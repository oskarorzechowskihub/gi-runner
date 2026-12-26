"""Government announcements outside Poland (current events, not statistics).

* GOV.UK search API — press releases of UK government departments (https://www.gov.uk/api/search.json).
  Rights (checked live 2026-11-25, https://www.gov.uk/help/terms-conditions): Crown copyright content published under the Open
  Government Licence (OGL) — reuse incl. commercial with attribution. robots.txt disallows only /search/all*, /*/print.
* Federal Register API v1 (https://www.federalregister.gov/api/v1/documents.json) — Presidential documents, rules, proposed rules
  and notices of US federal agencies, no API key. Works of the US government are not subject to copyright (17 U.S.C. §105);
  robots.txt disallows the HTML search pages, not /api/v1.
* Prime Minister of Australia — media (https://www.pm.gov.au/rss.xml, RSS 2.0, 50 newest items: media releases, press
  conferences, interviews, speeches). Rights (checked live 2026-11-25, https://www.pm.gov.au/copyright): website licensed under
  Creative Commons Attribution 4.0 International, except the Coat of Arms and all photos and graphics (never fetched).
  robots.txt disallows only /core/, /profiles/, /admin/, /search/ and similar; /rss.xml is allowed. pubDate is a calendar day in
  Australian time, so the item is stored as a day (no invented clock time) and "future" is judged against the Sydney date.
  NOT SCHEDULED (registry): after a few requests on 2026-11-25 the site served an Imperva bot challenge instead of the feed.
Only titles, types, agencies/departments, links, dates and a ≤400-character description/abstract are stored.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from urllib.parse import parse_qs, urlencode, urlsplit
from zoneinfo import ZoneInfo

from ..adapter import WARSAW, Limits, Rights, RunContext, SchedulePolicy, SchemaError, SourceAdapter, clean_text, date_text, link_parts
from ..store import Record, parse_utc, utc_text
from .press import note_feed_gap, rss_items

SUPPLEMENT = "gi_sources/rights/SOURCE_RIGHTS_SUPPLEMENT_V1.json#"
_ISO_ZONED = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,9})?(Z|[+-]\d{2}:\d{2})$")


class GovUkPressReleases(SourceAdapter):
    source_id = "govuk-press-releases"
    title = "GOV.UK — komunikaty prasowe rządu Wielkiej Brytanii"
    publisher = "UK Government (GOV.UK)"
    homepage = "https://www.gov.uk/search/news-and-communications"
    documentation_url = "https://www.gov.uk/api/search.json"
    allowed_hosts = ("www.gov.uk",)
    parser_version = "govuk-press/1"
    domain = "governments"
    rights = Rights(ref=SUPPLEMENT + "govuk-press-releases", attribution="Źródło: GOV.UK, Crown copyright. Contains public sector information licensed under the Open Government Licence v3.0.",
                    terms_url="https://www.gov.uk/help/terms-conditions", public_projection="ALLOW",
                    note="OGL: reuse incl. commercial with attribution; content not under OGL is excluded by GOV.UK itself.")
    schedule = SchedulePolicy(interval_seconds=30 * 60, freshness_seconds=2 * 86400)
    limits = Limits(minimum_interval_seconds=1.0, timeout_seconds=30.0, max_requests_per_run=1, max_response_bytes=3_000_000)
    API = "https://www.gov.uk/api/search.json"

    def run(self, ctx: RunContext) -> None:
        query = urlencode({"filter_format": "press_release", "order": "-public_timestamp", "count": 50,
                           "fields": "title,link,public_timestamp,organisations,description"})
        data, response = ctx.get_json(self.API + "?" + query)
        rows = data.get("results") if isinstance(data, dict) else None
        if not isinstance(rows, list) or not rows:
            raise SchemaError("ROOT_TYPE", "govuk")
        now = ctx.now_text()
        accepted, oldest = 0, None
        with ctx.unit():
            for index, row in enumerate(rows):
                where = "govuk[%d]" % index
                link, when = row.get("link") if isinstance(row, dict) else None, row.get("public_timestamp") if isinstance(row, dict) else None
                if not (isinstance(link, str) and link.startswith("/government/news/")):
                    ctx.reject(where, "LINK")
                    continue
                published = _utc_timestamp(when)                   # any ISO 8601 time with a zone ("Z" or "+01:00"), as UTC
                if published is None or published > now:
                    ctx.reject(where, "DATE")
                    continue
                title = clean_text(row.get("title"), 300)
                if not title:
                    ctx.reject(where, "IDENTITY")
                    continue
                slug = link.rsplit("/", 1)[-1]
                orgs = [clean_text(o.get("acronym") or o.get("title"), 60) for o in row.get("organisations") or [] if isinstance(o, dict)]
                accepted += 1
                oldest = min(oldest or published, published)
                ctx.put_record(Record(canonical_id="govuk:news:" + slug, record_type="gov_press_release", source_id=self.source_id,
                                      source_record_id=slug, payload={"institution": "Rząd Wielkiej Brytanii", "geo": "GB",
                                                                      "organisations": [o for o in orgs if o][:6],
                                                                      "excerpt": clean_text(row.get("description"), 400)},
                                      response_sha256=response.sha256, title=title, document_url="https://www.gov.uk" + link,
                                      api_url=self.API, published_at=published, occurred_at=published, status="komunikat prasowy"))
        note_feed_gap(ctx, oldest)
        if not accepted:
            ctx.mark_partial("ALL_ROWS_REJECTED", retry_early=False)   # a page of nothing usable is not "no news"


def _utc_timestamp(value: object) -> str | None:
    """An ISO 8601 date-time that states its zone ('Z' or an offset), as canonical UTC text; anything else None."""
    if not isinstance(value, str) or not _ISO_ZONED.match(value):
        return None
    try:
        moment = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    except ValueError:
        return None
    if moment.tzinfo is None:
        return None
    try:
        return utc_text(moment)
    except OverflowError:                                           # 9999-12-31T23:59-01:00 or 0001-01-01T00:00+01:00
        return None


class FederalRegisterDocuments(SourceAdapter):
    source_id = "us-federal-register"
    title = "Federal Register (USA) — dokumenty prezydenta, przepisy i ogłoszenia agencji"
    publisher = "Office of the Federal Register (NARA) / GPO"
    homepage = "https://www.federalregister.gov/"
    documentation_url = "https://www.federalregister.gov/developers/documentation/api/v1"
    allowed_hosts = ("www.federalregister.gov",)
    parser_version = "us-fr/1"
    domain = "governments"
    rights = Rights(ref=SUPPLEMENT + "us-federal-register", attribution="Źródło: Federal Register (USA), domena publiczna (17 U.S.C. §105)",
                    terms_url="https://www.federalregister.gov/reader-aids/using-federalregister-gov/understanding-the-federal-register",
                    public_projection="ALLOW", note="US government works; legal status: official edition is the PDF/GPO version.")
    schedule = SchedulePolicy(interval_seconds=2 * 3600, freshness_seconds=4 * 86400)
    limits = Limits(minimum_interval_seconds=1.0, timeout_seconds=40.0, max_requests_per_run=5, max_response_bytes=4_000_000)
    API = "https://www.federalregister.gov/api/v1/documents.json"
    TYPES = {"Presidential Document": "dokument prezydenta", "Rule": "przepis", "Proposed Rule": "projekt przepisu", "Notice": "ogłoszenie"}
    DAYS = 2
    CATCH_UP_DAYS = 14

    def run(self, ctx: RunContext) -> None:
        # Snapshot the day once. A run crossing midnight must keep the same bounds and completion mark.
        day_now = ctx.today_warsaw()
        today = day_now.isoformat()
        since = (day_now - timedelta(days=self.DAYS)).isoformat()
        floor = (day_now - timedelta(days=self.CATCH_UP_DAYS)).isoformat()
        # Before R61 even a completed pass stored next_page_url = null, with no dates.
        # A missing row is a new installation and must keep the normal two-day window.
        missing = object()
        cursor = ctx.checkpoint("next_page_url", missing)
        resume = None if cursor is missing else cursor
        window = self._window_start(resume) if self._page_url(resume) else ""
        read, gap = ctx.checkpoint("read_through"), None
        legacy_gap = ctx.pending_notice("legacy_window_gap")
        if cursor is None and read is None and ctx.checkpoint("pass_started") is None and ctx.checkpoint("pending_from") is None:
            # Recover the bounded range once, without inventing a last successful day.
            since = floor
            ctx.notes["legacy_window_recovery_from"] = floor
            # A null may also mean that an old resume point was consumed.
            # Its write time is evidence of activity, not of complete coverage.
            row = ctx.store.db.execute("SELECT updated_at FROM checkpoints WHERE source_id=? AND name='next_page_url'",
                                       (self.source_id,)).fetchone()
            stamp = row[0] if row else None
            try:
                written = parse_utc(stamp).astimezone(WARSAW).date()
            except (TypeError, ValueError, OverflowError):
                written = None
            if written is None or written > day_now or written.isoformat() < floor:
                legacy_gap = {"cursor_updated_at": stamp if written and written <= day_now else None,
                              "restarted_from": floor}
            # A failed resume also wrote null, possibly days after the first
            # incomplete pass. Its timestamp alone hides that pass's older pages.
            unverified = self._legacy_unverified_from(ctx, day_now)
            if unverified and unverified < floor:
                if not legacy_gap:
                    legacy_gap = {"cursor_updated_at": stamp, "restarted_from": floor}
                legacy_gap["unverified_from"] = unverified
        # Persist before pending_from or the next cursor can hide the legacy state.
        if legacy_gap:
            ctx.report_notice("legacy_window_gap", legacy_gap, "FEED_WINDOW_GAP")
        # A first pass cut by the page budget has no completed day. Account for the whole
        # pending window. Never follow a future/impossible window or subtract from date.min.
        if resume is not None and (not window or window > today):
            ctx.notes["invalid_resume_window"] = True
            ctx.mark_partial("INVALID_RESUME_WINDOW", retry_early=False)
            since, window = floor, ""
        if read is not None and (not self._valid_day(read) or read > today):
            ctx.mark_partial("INVALID_READ_THROUGH", retry_early=False)
            # With no usable history keep the configured first-run window.
            # A pending range, if present, still takes precedence.
            read = None
            ctx.set_checkpoint("read_through", None)
        # A first pass has no completed issue yet. Persist its lower bound
        # BEFORE consuming the URL or fetching page one. A transport failure
        # must neither lose this range nor advance the completion mark.
        if not self._valid_day(read):
            pending = ctx.checkpoint("pending_from")
            if not self._valid_day(pending) or pending > today:
                pending = window if window and window <= today else since
                ctx.set_checkpoint("pending_from", pending)
            if pending < floor:
                # Discard an expired cursor, not the recoverable part of its
                # range. A legacy cursor may be the only trace of a first pass.
                gap = {"read_through": (date.fromisoformat(pending) - timedelta(days=1)).isoformat(),
                       "restarted_from": floor}
                since = floor
            else:
                since = min(since, pending)
        # After a break, re-read the last complete issue. Report any days beyond the 14-day bound.
        if self._valid_day(read) and read < since:
            if read < floor:
                gap = {"read_through": read, "restarted_from": floor}
            since = max(read, floor)
        params = [("per_page", "100"), ("order", "newest"), ("conditions[publication_date][gte]", since)] + \
                 [("fields[]", f) for f in ("title", "type", "document_number", "html_url", "publication_date", "agencies", "abstract")]
        url, pages = self.API + "?" + urlencode(params), 0
        # Resume point of an unfinished pass (newest first: later inserts only shift older documents further back, so
        # continuing on the next page re-reads some, never skips). Consumed here, so a resume page that keeps failing
        # is not retried forever; rewritten after every page; None once the pass reaches its last page. A pass whose
        # window began long before the current one (the app was closed for days) starts over instead.
        if resume is not None:
            ctx.set_checkpoint("next_page_url", None)
            if floor <= window <= today:
                url = resume
                ctx.notes["resumed"] = True
                started = ctx.checkpoint("pass_started")
                if not self._valid_day(started) or not window <= started <= today:
                    # Legacy or damaged mark: certify at most the start of the query.
                    ctx.set_checkpoint("pass_started", window)
            else:
                ctx.notes["resume_dropped"] = True
        notice = ctx.pending_notice("feed_window_gap")
        if url == self.API + "?" + urlencode(params):
            ctx.set_checkpoint("pass_started", today)                # a new pass: what it reads ends at today's issue
            if gap:
                notice = self._pending_gaps(notice, gap)
        # R52-GI-173: even when page one or the whole pass is already committed,
        # an interrupted run may never have logged the hole in the time range.
        if notice:
            ctx.report_notice("feed_window_gap", notice, "FEED_WINDOW_GAP")
        cut = False
        while url and pages < self.limits.max_requests_per_run:
            data, response = ctx.get_json(url)
            pages += 1
            rows = data.get("results") if isinstance(data, dict) else None
            if not isinstance(rows, list):
                raise SchemaError("ROOT_TYPE", "fr")
            with ctx.unit():
                for index, row in enumerate(rows):
                    where = "fr[%d.%d]" % (pages, index)
                    if not isinstance(row, dict):
                        ctx.reject(where, "ROW_TYPE")         # one entry that is not an object, not an AttributeError
                        continue
                    number, kind, link = row.get("document_number"), row.get("type"), row.get("html_url")
                    try:
                        day = date_text(row.get("publication_date"), where + ".publication_date")
                    except SchemaError as error:
                        ctx.reject(where, error.code)
                        continue
                    parts = link_parts(link)
                    if (not (isinstance(number, str) and number) or parts.hostname != "www.federalregister.gov"
                            or not isinstance(kind, str) or kind not in self.TYPES):
                        ctx.reject(where, "IDENTITY")
                        continue
                    if day is None:
                        ctx.reject(where, "DATE")
                        continue
                    if day > today:
                        # The next issue is listed before its publication date (19 XII, Saturday: 117 documents of Monday's
                        # issue). Not a defect of the row: it is stored once its date comes (the window covers today − 2 days),
                        # so it is counted here, not as a rejection — rejections are for rows the source got wrong.
                        ctx.notes["not_yet_published"] = ctx.notes.get("not_yet_published", 0) + 1
                        continue
                    agencies = [clean_text(a.get("name") or a.get("raw_name"), 80) for a in row.get("agencies") or [] if isinstance(a, dict)]
                    ctx.put_record(Record(canonical_id="usfr:" + number, record_type="us_federal_register", source_id=self.source_id,
                                          source_record_id=number, payload={"institution": "Rząd federalny USA", "geo": "US", "type": kind,
                                                                            "agencies": [a for a in agencies if a][:5],
                                                                            "excerpt": clean_text(row.get("abstract"), 400)},
                                          response_sha256=response.sha256, title=clean_text(row.get("title"), 400), document_url=link,
                                          api_url=self.API, published_at=day, occurred_at=day, status=self.TYPES[kind]))
            nxt = data.get("next_page_url")
            url = nxt if self._page_url(nxt) else None
            if nxt and url is None:
                ctx.reject("fr.next_page_url", "URL")              # not followed and not stored; reported, not silent
                cut = True                                       # V51 R63-02: the pages after it were not read
            ctx.set_checkpoint("next_page_url", url)
        if url and ctx.partial_reason == "FEED_WINDOW_GAP":
            # V51 R63-01: the gap stays the reason (CHECK_PROVIDER, not "the next run finishes it"); the pages left are
            # still fetched after partial_retry_seconds
            ctx.notes["more_pages"] = True
            ctx.mark_partial("FEED_WINDOW_GAP", retry_early=True)
        elif url:
            ctx.mark_partial("MORE_PAGES")                       # continues next run; never skips silently
        elif not cut:
            with ctx.unit():
                ctx.set_checkpoint("read_through", ctx.checkpoint("pass_started") or today)
                ctx.set_checkpoint("pending_from", None)

    def _legacy_unverified_from(self, ctx: RunContext, today: date) -> str | None:
        """Bound the final series of incomplete attempts, once on migration."""
        first = None
        last_full = None
        for row in ctx.store.db.execute("SELECT status, started_at FROM runs WHERE source_id=? AND status<>'RUNNING' "
                                        "ORDER BY rowid DESC", (self.source_id,)):
            if row[0] in ("OK", "OK_NO_CHANGE"):
                last_full = row[1]
                break
            first = row[1]
        if first is None:
            return None
        try:
            start = parse_utc(first).astimezone(WARSAW).date()
            if start > today:
                return None
            lower = start - timedelta(days=self.DAYS)
            if last_full:
                complete = parse_utc(last_full).astimezone(WARSAW).date()
                if complete <= start:
                    lower = complete
            return lower.isoformat()
        except (TypeError, ValueError, OverflowError):
            return None

    @classmethod
    def _pending_gaps(cls, notice: object, gap: dict[str, str]) -> dict:
        """Keep disjoint unacknowledged gaps when read_through advanced before a failed run end."""
        spans = [(gap["read_through"], gap["restarted_from"])]
        if isinstance(notice, dict):
            earlier = notice.get("earlier")
            for item in [notice] + (earlier if isinstance(earlier, list) else []):
                if isinstance(item, dict):
                    start, end = item.get("read_through"), item.get("restarted_from")
                    if cls._valid_day(start) and cls._valid_day(end) and start < end:
                        spans.append((start, end))
        merged = []
        for start, end in sorted(spans):
            # Both endpoints are excluded. Equal endpoints leave a recovered day between gaps.
            if merged and start < merged[-1]["restarted_from"]:
                merged[-1]["restarted_from"] = max(end, merged[-1]["restarted_from"])
            else:
                merged.append({"read_through": start, "restarted_from": end})
        # Preserve the single-gap format and the latest pair for existing readers.
        return dict(merged[-1], earlier=merged[:-1]) if len(merged) > 1 else merged[-1]

    @staticmethod
    def _valid_day(value: object) -> bool:
        if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
            return False
        try:
            return date.fromisoformat(value) > date.min
        except ValueError:
            return False

    @classmethod
    def _window_start(cls, url: str) -> str:
        values = parse_qs(urlsplit(url).query).get("conditions[publication_date][gte]") or [""]
        return values[0] if len(values) == 1 and cls._valid_day(values[0]) else ""

    @staticmethod
    def _page_url(value: object) -> bool:
        """A next-page link of this API on its own host: https, no credentials, port or fragment, documents path only."""
        if not isinstance(value, str) or len(value) > 2000 or any(ord(c) < 0x21 or ord(c) > 0x7E for c in value):
            return False
        try:
            parts = urlsplit(value)
            port = parts.port
        except ValueError:
            return False
        return (parts.scheme == "https" and parts.hostname == "www.federalregister.gov" and port in (None, 443)
                and not parts.username and not parts.password and not parts.fragment
                and parts.path.startswith("/api/v1/documents"))


AU_MONTHS = {m: i for i, m in enumerate(("january", "february", "march", "april", "may", "june", "july", "august", "september",
                                         "october", "november", "december"), start=1)}
AU_KINDS = (("press conference", "konferencja prasowa"), ("doorstop", "konferencja prasowa"), ("joint press conference", "konferencja prasowa"),
            ("radio interview", "wywiad"), ("television interview", "wywiad"), ("interview", "wywiad"), ("speech", "wystąpienie"),
            ("address", "wystąpienie"), ("remarks", "wystąpienie"), ("statement", "oświadczenie"), ("joint statement", "oświadczenie"))
SYDNEY = ZoneInfo("Australia/Sydney")


def au_day(value: str | None) -> str | None:
    """'Wednesday 25 November 2026' → '2026-11-25' (English month names parsed explicitly, independent of the locale)."""
    match = re.fullmatch(r"(?:[A-Za-z]+,?\s+)?(\d{1,2})\s+([A-Za-z]+)\s+(\d{4})", (value or "").strip())
    if not match or match.group(2).lower() not in AU_MONTHS:
        return None
    try:
        return date(int(match.group(3)), AU_MONTHS[match.group(2).lower()], int(match.group(1))).isoformat()
    except ValueError:
        return None


class AustraliaPmMedia(SourceAdapter):
    source_id = "au-pm-media"
    title = "Premier Australii — komunikaty, konferencje i wystąpienia"
    publisher = "Prime Minister of Australia (Department of the Prime Minister and Cabinet)"
    homepage = "https://www.pm.gov.au/media"
    documentation_url = "https://www.pm.gov.au/rss.xml"
    allowed_hosts = ("www.pm.gov.au",)
    parser_version = "au-pm/1"
    domain = "governments"
    rights = Rights(ref=SUPPLEMENT + "au-pm-media", attribution="Źródło: Prime Minister of Australia (pm.gov.au), © Commonwealth of Australia, CC BY 4.0",
                    terms_url="https://www.pm.gov.au/copyright", public_projection="ALLOW",
                    note="CC BY 4.0 except the Coat of Arms, photos and graphics (not fetched); attribution required.")
    schedule = SchedulePolicy(interval_seconds=60 * 60, freshness_seconds=3 * 86400)
    limits = Limits(minimum_interval_seconds=1.0, timeout_seconds=30.0, max_requests_per_run=1, max_response_bytes=1_000_000)
    FEED = "https://www.pm.gov.au/rss.xml"

    def run(self, ctx: RunContext) -> None:
        response = ctx.get_bytes(self.FEED, accept="application/rss+xml, application/xml, text/xml")
        if response.body.lstrip()[:5].lower() == b"<html":
            raise SchemaError("HTML_INSTEAD_OF_FEED", "aupm")       # bot challenge page; never worked around
        items = rss_items(response.body, "aupm")
        if not items:
            raise SchemaError("EMPTY_FEED", "aupm")
        today = datetime.fromisoformat(ctx.now_text().replace("Z", "+00:00")).astimezone(SYDNEY).date().isoformat()
        with ctx.unit():
            for index, item in enumerate(items):
                where = "aupm[%d]" % index
                link, guid = item["link"], item["guid"] or ""
                parts = link_parts(link)
                node = re.fullmatch(r"https://www\.pm\.gov\.au/node/(\d{1,9})", guid)
                if parts.scheme != "https" or parts.hostname != "www.pm.gov.au" or not parts.path.startswith("/media/") or not node:
                    ctx.reject(where, "LINK")
                    continue
                day = au_day(item["pubDate"])
                if day is None or day > today:
                    ctx.reject(where, "DATE")
                    continue
                title = clean_text(item["title"], 300)
                if not title:
                    ctx.reject(where, "IDENTITY")
                    continue
                lowered = title.lower()
                kind = next((pl for en, pl in AU_KINDS if lowered.startswith(en)), "komunikat")
                ctx.put_record(Record(canonical_id="aupm:node:" + node.group(1), record_type="gov_press_release", source_id=self.source_id,
                                      source_record_id=node.group(1), payload={"institution": "Premier Australii", "geo": "AU",
                                                                               "kind": kind, "excerpt": clean_text(re.sub(r"<[^>]+>", " ", item["description"] or ""), 400)},
                                      response_sha256=response.sha256, title=title, document_url=link, api_url=self.FEED,
                                      published_at=day, occurred_at=day, status=kind))


JP_KINDS = {"actions": "działania premiera", "diplomatic": "dyplomacja", "statement": "oświadczenie", "speech": "przemówienie",
            "pressconference": "konferencja prasowa", "decisions": "decyzja"}


class JapanPmNews(SourceAdapter):
    """Prime Minister's Office of Japan — English news feed (https://japan.kantei.go.jp/index-e2.rdf; RSS 2.0 despite the name).

    Rights (checked live 2026-11-25, https://japan.kantei.go.jp/policies/terms_e.html): unless otherwise specified the Public Data
    License (Version 1.0, Digital Agency) applies — reuse with source citation (site name + page URL), edits must be indicated;
    symbols, logos and character designs are excluded (never fetched). Older archive pages carrying "All Rights Reserved" are not
    used: only items of the current cabinet listed in the feed are stored, as title, kind, time and link. No robots.txt (404).
    The feed `guid` is a position ("item_1"), so the identity is the page path, never the position.
    """
    source_id = "jp-pm-news"
    title = "Premier Japonii — działania, dyplomacja, oświadczenia"
    publisher = "Prime Minister's Office of Japan (Cabinet Public Affairs Office)"
    homepage = "https://japan.kantei.go.jp/"
    documentation_url = "https://japan.kantei.go.jp/index-e2.rdf"
    allowed_hosts = ("japan.kantei.go.jp",)
    parser_version = "jp-pm/1"
    domain = "governments"
    rights = Rights(ref=SUPPLEMENT + "jp-pm-news", attribution="Źródło: Official Website of the Prime Minister's Office of Japan (japan.kantei.go.jp), Public Data License 1.0",
                    terms_url="https://japan.kantei.go.jp/policies/terms_e.html", public_projection="ALLOW",
                    note="PDL1.0: cite site + page URL, indicate edits; no symbols/logos.")
    schedule = SchedulePolicy(interval_seconds=60 * 60, freshness_seconds=4 * 86400)
    limits = Limits(minimum_interval_seconds=1.0, timeout_seconds=30.0, max_requests_per_run=1, max_response_bytes=1_000_000)
    FEED = "https://japan.kantei.go.jp/index-e2.rdf"

    def run(self, ctx: RunContext) -> None:
        response = ctx.get_bytes(self.FEED, accept="application/rss+xml, application/xml, text/xml, application/octet-stream")
        if response.body.lstrip()[:5].lower() == b"<html":
            raise SchemaError("HTML_INSTEAD_OF_FEED", "jppm")
        items = rss_items(response.body, "jppm")
        if not items:
            raise SchemaError("EMPTY_FEED", "jppm")
        now = ctx.now_text()
        accepted, oldest = 0, None
        with ctx.unit():
            for index, item in enumerate(items):
                where = "jppm[%d]" % index
                parts = link_parts(item["link"])
                path = re.fullmatch(r"/(\d{2,3})/([a-z_]+)/(\d{6})/([A-Za-z0-9_\-]+)\.html", parts.path or "")
                if parts.scheme != "https" or parts.hostname != "japan.kantei.go.jp" or not path:
                    ctx.reject(where, "LINK")
                    continue
                try:
                    moment = datetime.fromisoformat(item["pubDate"] or "")
                    published = (moment - moment.utcoffset()).replace(tzinfo=None).isoformat(timespec="seconds") + "Z" \
                        if moment.tzinfo is not None else None
                except (ValueError, OverflowError):                  # OverflowError: a time past either end of the calendar
                    published = None
                if published is None:
                    ctx.reject(where, "DATE")
                    continue
                if published > now:
                    ctx.reject(where, "DATE")
                    continue
                title = clean_text(item["title"], 300)
                if not title:
                    ctx.reject(where, "IDENTITY")
                    continue
                accepted += 1
                oldest = min(oldest or published, published)
                key = "%s/%s/%s/%s" % path.groups()
                kind = JP_KINDS.get(path.group(2), path.group(2))
                ctx.put_record(Record(canonical_id="jppm:" + key, record_type="gov_press_release", source_id=self.source_id,
                                      source_record_id=key, payload={"institution": "Premier Japonii", "geo": "JP", "kind": kind, "cabinet": path.group(1)},
                                      response_sha256=response.sha256, title=title, document_url=item["link"], api_url=self.FEED,
                                      published_at=published, occurred_at=published, status=kind))
        note_feed_gap(ctx, oldest)
        if not accepted:
            ctx.mark_partial("ALL_ROWS_REJECTED", retry_early=False)   # V51 R39-01: as GOV.UK — a feed of nothing usable is not "no news"
