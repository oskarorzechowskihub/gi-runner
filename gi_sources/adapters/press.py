"""Official press releases of financial institutions (events, not statistics).

Federal Reserve Board — https://www.federalreserve.gov/feeds/press_all.xml (RSS 2.0, all recent press releases).
Rights (checked live 2026-11-25, https://www.federalreserve.gov/disclaimer.htm): "Unless otherwise indicated, information on
Board's website is in the public domain and may be copied and distributed without permission. Please cite to the Board as the
source"; the seal/insignia and the name may not be used to suggest endorsement. www.federalreserve.gov serves no robots.txt (404).
Only the title, category, link and publication time are stored (no page bodies). One request per run, every 30 minutes.

Each release is a record of type press_release; a changed title/category becomes a revision. The link must stay on the
official host; items without a stable link or with an unparseable date are rejected, never guessed.
"""
from __future__ import annotations

import xml.etree.ElementTree as ElementTree
from email.utils import parsedate_to_datetime
from xml.parsers import expat

from ..adapter import Limits, Rights, RunContext, SchedulePolicy, SchemaError, SourceAdapter, capped, clean_text, link_parts
from ..store import Record

SUPPLEMENT = "gi_sources/rights/SOURCE_RIGHTS_SUPPLEMENT_V1.json#"


class _DeclaresDtd(Exception):
    pass


def _declares_dtd(body: bytes) -> bool:
    """expat reports a DOCTYPE in every encoding it decodes (UTF-16 too, after any amount of comments), before any
    entity is declared or expanded; the byte search below sees only ASCII-compatible text."""
    def stop(*_: object) -> None:
        raise _DeclaresDtd

    probe = expat.ParserCreate()
    probe.StartDoctypeDeclHandler = stop
    probe.EntityDeclHandler = stop
    try:
        probe.Parse(body, True)
    except _DeclaresDtd:
        return True
    except (expat.ExpatError, ValueError, LookupError):
        return False                                                # malformed XML or an unreadable encoding: refused below
    return False


def rss_items(body: bytes, where: str) -> list[dict[str, str | None]]:
    if b"<!DOCTYPE" in body[:2000] or b"<!ENTITY" in body or _declares_dtd(body):
        raise SchemaError("XML_DTD_REFUSED", where)                 # no entity expansion from a feed
    try:
        root = ElementTree.fromstring(body)
    except (ElementTree.ParseError, ValueError, LookupError) as exc:   # unknown or multi-byte declared encoding
        raise SchemaError("XML_PARSE", where) from exc
    channel = root.find("channel")
    if root.tag != "rss" or channel is None:
        raise SchemaError("ROOT_TYPE", where)
    return [{tag: (item.findtext(tag) or "").strip() or None for tag in ("title", "link", "guid", "category", "pubDate", "description")}
            for item in channel.findall("item")]


def rfc822_utc(value: str | None) -> str | None:
    if not value:
        return None
    try:
        moment = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if moment is None or moment.tzinfo is None:
        return None
    try:
        return (moment - moment.utcoffset()).replace(tzinfo=None).isoformat(timespec="seconds") + "Z"
    except OverflowError:                                           # e.g. 31 Dec 9999 23:59 -0100: past the last UTC day
        return None


def note_feed_gap(ctx: RunContext, oldest: str | None) -> None:
    """V51 R39-02: a feed that holds only the newest items (EC 10, Fed 20, Japan 25, GOV.UK 50) shows nothing older than its
    oldest item. When even that item is newer than the last run that read anything (the app was off, the source failed or
    sent only rejected items), the items in between may never be read: the run says so (as FCDO_RECENT_FEED_LIMIT), nothing
    is invented. A silent source is not a gap: the number of items is fixed, so its old items stay in the feed (about 2450
    real runs, 25 XI – 10 XII 2026: no false gap; the 13-day break after them: EC and GOV.UK). Not every loss is seen: the EC
    dates some items at midnight and lists them half a day later, so a break shorter than a day often looks complete."""
    row = ctx.store.db.execute("SELECT finished_at FROM runs WHERE source_id=? AND records_seen>0 AND status IN "
                               "('OK','OK_NO_CHANGE','PARTIAL') ORDER BY started_at DESC LIMIT 1", (ctx.adapter.source_id,)).fetchone()
    last = row[0] if row else None
    if oldest and last and oldest > last:
        ctx.notes["feed_window_gap"] = {"oldest_in_feed": oldest, "previous_read_at": last}
        ctx.mark_partial("FEED_WINDOW_GAP", retry_early=False)       # reading again would not bring the older items back


class FedPressReleases(SourceAdapter):
    source_id = "fed-press-releases"
    title = "Rezerwa Federalna (USA) — komunikaty prasowe"
    publisher = "Board of Governors of the Federal Reserve System"
    homepage = "https://www.federalreserve.gov/newsevents/pressreleases.htm"
    documentation_url = "https://www.federalreserve.gov/feeds/feeds.htm"
    allowed_hosts = ("www.federalreserve.gov",)
    parser_version = "fed-press/1"
    domain = "finance-institutions"
    rights = Rights(ref=SUPPLEMENT + "fed-press-releases", attribution="Źródło: Board of Governors of the Federal Reserve System (domena publiczna)",
                    terms_url="https://www.federalreserve.gov/disclaimer.htm", public_projection="ALLOW",
                    note="Public domain (Board website notice); cite the Board; no seal/insignia, no implied endorsement.")
    schedule = SchedulePolicy(interval_seconds=30 * 60, freshness_seconds=3 * 86400)
    limits = Limits(minimum_interval_seconds=1.0, timeout_seconds=30.0, max_requests_per_run=1, max_response_bytes=1_000_000)
    FEED = "https://www.federalreserve.gov/feeds/press_all.xml"

    def run(self, ctx: RunContext) -> None:
        response = ctx.get_bytes(self.FEED, accept="application/rss+xml, application/xml, text/xml")
        items = rss_items(response.body, "fed")
        if not items:
            raise SchemaError("EMPTY_FEED", "fed")                   # the Board always lists recent releases
        now = ctx.now_text()
        accepted, oldest = 0, None
        with ctx.unit():
            for index, item in enumerate(items):
                where = "fed[%d]" % index
                link = item["link"] or item["guid"]
                parts = link_parts(link)
                if parts.scheme != "https" or parts.hostname not in self.allowed_hosts or not parts.path.startswith("/newsevents/"):
                    ctx.reject(where, "LINK")
                    continue
                published = rfc822_utc(item["pubDate"])
                if published is None or published > now:
                    ctx.reject(where, "DATE")
                    continue
                slug = parts.path.rsplit("/", 1)[-1].removesuffix(".htm")
                title = clean_text(item["title"], 300)
                if not slug or not title:
                    ctx.reject(where, "IDENTITY")
                    continue
                accepted += 1
                oldest = min(oldest or published, published)
                ctx.put_record(Record(canonical_id="fed:press:" + slug, record_type="press_release", source_id=self.source_id,
                                      source_record_id=slug, payload={"category": clean_text(item["category"], 80), "geo": "US",
                                                                      "institution": "Federal Reserve Board"},
                                      response_sha256=response.sha256, title=title, document_url=link, api_url=self.FEED,
                                      published_at=published, occurred_at=published, status=clean_text(item["category"], 80)))
        note_feed_gap(ctx, oldest)
        if not accepted:
            ctx.mark_partial("ALL_ROWS_REJECTED", retry_early=False)   # V51 R39-01: as GOV.UK — a feed of nothing usable is not "no news"


EC_KINDS = {"ip": "komunikat prasowy", "speech": "wystąpienie", "statement": "oświadczenie", "qanda": "pytania i odpowiedzi",
            "mex": "notatka dzienna", "ac": "zapowiedź", "read": "odczyt", "daily": "notatka dzienna", "inf": "informacja"}


class EcPressCorner(SourceAdapter):
    """European Commission Press Corner (RSS, latest 10 items).

    Rights (checked live 2026-11-25, https://commission.europa.eu/legal-notice_en): Commission reuse policy (Decision 2011/833/EU);
    content owned by the EU is CC BY 4.0 unless otherwise indicated — attribution and indication of changes required; logos and
    third-party works excluded. ec.europa.eu/robots.txt does not disallow /commission/presscorner. The feed returns only the 10
    newest items, so it is polled every 15 minutes; title, type, policy area, link, time and a description excerpt are stored.
    """
    source_id = "ec-press-corner"
    title = "Komisja Europejska — komunikaty, wystąpienia, oświadczenia"
    publisher = "European Commission, DG COMM"
    homepage = "https://ec.europa.eu/commission/presscorner/home/en"
    documentation_url = "https://ec.europa.eu/commission/presscorner/api/rss?language=en"
    allowed_hosts = ("ec.europa.eu",)
    parser_version = "ec-press/2"   # /2: policy areas as a sorted set (the feed reorders them between fetches)
    domain = "eu-institutions"
    rights = Rights(ref=SUPPLEMENT + "ec-press-corner", attribution="Źródło: Komisja Europejska, Press Corner (© Unia Europejska, CC BY 4.0)",
                    terms_url="https://commission.europa.eu/legal-notice_en", public_projection="ALLOW",
                    note="CC BY 4.0 (Commission reuse policy); attribution + indicate changes; no logos.")
    schedule = SchedulePolicy(interval_seconds=15 * 60, freshness_seconds=2 * 86400, dispatch_grace_seconds=60)
    limits = Limits(minimum_interval_seconds=1.0, timeout_seconds=30.0, max_requests_per_run=1, max_response_bytes=1_000_000)
    FEED = "https://ec.europa.eu/commission/presscorner/api/rss?language=en"
    accept_encoding = "identity"           # the gzip+chunked answer of this endpoint breaks off without a clean TLS close

    def run(self, ctx: RunContext) -> None:
        response = ctx.get_bytes(self.FEED, accept="application/rss+xml, application/xml, text/xml")
        items = rss_items(response.body, "ec")
        if not items:
            raise SchemaError("EMPTY_FEED", "ec")
        now = ctx.now_text()
        accepted, oldest = 0, None
        with ctx.unit():
            for index, item in enumerate(items):
                where = "ec[%d]" % index
                link = item["link"] or item["guid"]
                parts = link_parts(link)
                if parts.scheme != "https" or parts.hostname != "ec.europa.eu" or "/presscorner/detail/" not in parts.path:
                    ctx.reject(where, "LINK")
                    continue
                published = rfc822_utc(item["pubDate"])
                if published is None or published > now:
                    ctx.reject(where, "DATE")
                    continue
                slug = parts.path.rstrip("/").rsplit("/", 1)[-1]
                title = clean_text(item["title"], 300)
                if not slug or not title:
                    ctx.reject(where, "IDENTITY")
                    continue
                accepted += 1
                oldest = min(oldest or published, published)
                kind = slug.split("_", 1)[0].lower()
                # The feed gives the same areas in a different order from one fetch to the next (ip_26_2617: DIGAG,AI,TECH
                # then AI,DIGAG,TECH on 1 XII 2026): stored in feed order, that was a false REVISED and an "update" of the
                # release in the edition. The order carries nothing, so the areas are kept sorted (GI-KOLEJNOSC-ZBIORU).
                cut: dict[str, int] = {}
                areas = capped(sorted({a for a in (item["category"] or "").replace("POLICY_AREA=", "").split(",") if a}), 8,
                               "policy_areas", cut)
                ctx.put_record(Record(canonical_id="ec:press:" + slug, record_type="eu_press_release", source_id=self.source_id,
                                      source_record_id=slug, payload={"institution": "Komisja Europejska", "geo": "EU", "kind": EC_KINDS.get(kind, kind),
                                                                      "policy_areas": areas, "excerpt": clean_text(item["description"], 400),
                                                                      **({"lists_cut": cut} if cut else {})},
                                      response_sha256=response.sha256, title=title, document_url=link, api_url=self.FEED,
                                      published_at=published, occurred_at=published, status=EC_KINDS.get(kind, kind)))
        note_feed_gap(ctx, oldest)
        if not accepted:
            ctx.mark_partial("ALL_ROWS_REJECTED", retry_early=False)   # V51 R39-01: as GOV.UK — a feed of nothing usable is not "no news"
