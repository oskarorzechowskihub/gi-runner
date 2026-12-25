"""NOAA SWPC geomagnetic storm watches and observed alerts (G1 and above)."""
from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
import re

from ..adapter import Limits, Rights, RunContext, SchedulePolicy, SchemaError, SourceAdapter
from ..store import Record, utc_text

FEED = "https://services.swpc.noaa.gov/products/alerts.json"
PRODUCTS = "https://www.swpc.noaa.gov/products/alerts-watches-and-warnings"
TERMS = "https://www.weather.gov/index.php/disclaimer"
# V51: each forecast category has its own message code: WATA20 (G1), WATA30 (G2), WATA50 (G3), WATA99 (G4 or greater), listed
# at www.swpc.noaa.gov/content/subscription-services. Serial numbers run separately (WATA30:250 is newer than many WATA20).
IDENTITY = re.compile(r"^Space Weather Message Code: (WATA(?:20|30|50|99)|ALTK0[5-9])\r?\nSerial Number: ([1-9]\d{0,9})\r?$", re.M)
WATCH_CODE = re.compile(r"^Space Weather Message Code:\s*WATA\d", re.M)      # also a code GI does not know: rejected, never lost silently
WATCH = re.compile(r"^WATCH: Geomagnetic Storm Category (G[1-5])( or Greater)? Predicted\s*$", re.M | re.I)
MAX_CONFLICTS = 3  # more conflicting identities than this = the feed itself changed: the whole run fails closed
OBSERVED = re.compile(r"^NOAA Scale: (G[1-5])(?:\s*[-–]|\s*$)", re.M | re.I)
# NOAA re-issues a corrected bulletin under the same code and serial with a line "CORRECTED" (WATA20:1143, 17 XII 2026:
# 08:36 original, 08:37 corrected; the later cancellation 1144 gives "Original Issue Time: 2026 Dec 17 0837 UTC").
CORRECTED = re.compile(r"^CORRECTED\s*$", re.M)
# A watch withdrawn or superseded (WATA20:1144 cancels 1143): its own message type, not a watch without a scale.
CANCEL = re.compile(r"^CANCEL WATCH: Geomagnetic Storm Category (G[1-5])(?: or Greater)? Predicted\s*$", re.M | re.I)
CANCEL_SERIAL = re.compile(r"^Cancel Serial Number: ([1-9]\d{0,9})\s*$", re.M)
# A watch says itself that it replaces the earlier ones "in effect" (template in NWS Instruction 10-1101) and lists the level
# expected for each of the next days. In effect = until the last day with a storm: a watch that ran out before is left alone.
REPLACES = re.compile(r"^THIS SUPERSEDES ANY/ALL PRIOR WATCHES IN EFFECT\s*$", re.M | re.I)
DAYS = re.compile(r"^Highest Storm Level Predicted by Day:\s*\r?\n(.+)$", re.M | re.I)
DAY = re.compile(r"\b([A-Z][a-z]{2}) +(\d{1,2}) *: *G[1-5]\b")
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
NOTE_LIMIT = 25
WATCH_TITLE = "Prognoza burzy geomagnetycznej "
CANCELLED_NOTE = " — odwołana"
WATCH_CANCELLED = "WATCH_CANCELLED"        # V51 R48-01: the state of a watch NOAA withdrew; its earlier versions stay in the history
SUPERSEDED_NOTE = " — zastąpiona nowszą"
WATCH_SUPERSEDED = "WATCH_SUPERSEDED"      # V51 GI-154 (owner's decision 14): NOAA issued a newer watch while this one was in effect


def last_storm_day(message: str, issued: datetime) -> str | None:
    """ISO date of the last day for which the watch expects a storm; None when the message does not say it readably."""
    listed = DAYS.search(message)
    found = DAY.findall(listed[1]) if listed else []
    if not found or found[-1][0] not in MONTHS:
        return None
    for year in (issued.year, issued.year + 1):        # the message gives no year: "Jan 02" in a watch of 31 December
        try:
            day = date(year, MONTHS.index(found[-1][0]) + 1, int(found[-1][1]))
        except ValueError:
            continue
        if 0 <= (day - issued.date()).days <= 7:
            return day.isoformat()
    return None


class NoaaSpaceWeather(SourceAdapter):
    source_id = "noaa-swpc-geomagnetic"
    title = "NOAA SWPC — burze geomagnetyczne"
    publisher = "NOAA / NWS Space Weather Prediction Center"
    homepage = PRODUCTS
    documentation_url = FEED
    allowed_hosts = ("services.swpc.noaa.gov",)
    parser_version = "noaa-swpc-geomagnetic/3"     # /2: cancellations, /3: superseded; the first run with it re-reads 21 days, no news
    domain = "space-weather"
    rights = Rights(
        ref="gi_sources/rights/SOURCE_RIGHTS_SUPPLEMENT_V1.json#noaa-swpc-geomagnetic",
        attribution="Źródło: NOAA / NWS Space Weather Prediction Center. Opracowanie GI.",
        terms_url=TERMS, public_projection="ALLOW",
        note="Factual metadata only. No message text, logo or implied endorsement.",
    )
    schedule = SchedulePolicy(interval_seconds=30 * 60, freshness_seconds=6 * 3600)
    limits = Limits(minimum_interval_seconds=1.0, timeout_seconds=15.0, max_requests_per_run=1, max_response_bytes=240_000)

    def run(self, ctx: RunContext) -> None:
        rows, receipt = ctx.get_json(FEED)
        if not isinstance(rows, list) or len(rows) > 250 or any(not isinstance(row, dict) for row in rows):
            raise SchemaError("NOAA_ALERTS_SHAPE", FEED)
        now = ctx.now()
        versions: dict[str, list[tuple[datetime, bool, Record, str]]] = {}
        in_effect: dict[tuple[str, str], tuple[str | None, bool]] = {}     # (identity, moment) -> last storm day, replaces the earlier
        withdrawn: dict[str, tuple[str, str]] = {}          # identity of a cancellation -> (moment, watch), its latest version
        for index, row in enumerate(rows):
            product, message = row.get("product_id"), row.get("message")
            watch = product == "A20F" or isinstance(message, str) and WATCH_CODE.search(message) is not None
            if not watch and (not isinstance(product, str) or not re.fullmatch(r"K0[5-9]A", product)):
                continue
            issued = row.get("issue_datetime")
            where = f"swpc[{index}]"
            if not isinstance(message, str) or not isinstance(issued, str) or not re.fullmatch(
                r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d(?:\.\d{1,6})?", issued
            ):
                ctx.reject(where, "NOAA_ALERT_FIELDS")
                continue
            try:
                moment = datetime.fromisoformat(issued).replace(tzinfo=timezone.utc)
            except ValueError:
                ctx.reject(where, "NOAA_ALERT_DATE")
                continue
            if moment > now:
                ctx.reject(where, "NOAA_ALERT_FUTURE")
                continue
            if moment < now - timedelta(days=21):
                continue
            identity = IDENTITY.search(message)
            scale = (WATCH if watch else OBSERVED).search(message)
            expected = identity is not None and (identity[1].startswith("WATA") if watch else identity[1] == "ALT" + product[:3])
            if watch and expected and not scale and CANCEL.search(message):
                # Not a defect of the row and not a bulletin of its own: a cancellation is noted and changes the state of the
                # watch it names (V51 R48-01). Without a serial number it cannot be tied to any watch and stays a note.
                cancelled = CANCEL_SERIAL.search(message)
                if cancelled:
                    own, entry = identity[1] + ":" + identity[2], (utc_text(moment), identity[1] + ":" + cancelled[1])
                    withdrawn[own] = max(withdrawn.get(own, entry), entry)
                notes = ctx.notes.setdefault("watch_cancellations", [])
                if len(notes) < NOTE_LIMIT:
                    notes.append({"code": identity[1], "serial": identity[2], "cancels": cancelled[1] if cancelled else None})
                continue
            if not identity or not expected or not scale:
                ctx.reject(where, "NOAA_ALERT_ID_OR_SCALE")
                continue
            category = scale[1].upper()
            identifier = identity[1] + ":" + identity[2]
            status = "WATCH" if watch else "OBSERVED_ALERT"
            name = (WATCH_TITLE if watch else "Komunikat o zaobserwowanej burzy geomagnetycznej ") + category
            if watch and scale[2]:
                name += " lub silniejszej"
            candidate = Record(
                canonical_id="noaa:swpc:" + identifier, record_type="noaa_geomagnetic_bulletin",
                source_id=self.source_id, source_record_id=identifier, title=name, document_url=PRODUCTS,
                api_url=FEED, occurred_at=utc_text(moment), published_at=utc_text(moment), status=status,
                payload={"code": identity[1], "serial": identity[2], "scale": category},
                response_sha256=receipt.sha256,
            )
            versions.setdefault(identifier, []).append((moment, bool(CORRECTED.search(message)), candidate, where))
            if watch:
                last, replaces = last_storm_day(message, moment), bool(REPLACES.search(message))
                in_effect[identifier, utc_text(moment)] = last, replaces
                notes = ctx.notes.get("watch_wording_unknown", [])
                if not (last and replaces) and identifier not in notes and len(notes) < NOTE_LIMIT:
                    # NOAA may have changed the template: visible in the run
                    ctx.notes["watch_wording_unknown"] = [*notes, identifier]
        seen: dict[str, Record] = {}
        conflicts = 0
        for identifier, group in versions.items():
            first = group[0][2]
            differing = [position for position, (_, _, candidate, _) in enumerate(group) if candidate != first]
            if not differing:
                seen[identifier] = first
                continue
            latest = max(group, key=lambda version: version[0])
            if latest[1] and all(moment < latest[0] for moment, _, candidate, _ in group if candidate != latest[2]):
                # The latest version is NOAA's own correction of the earlier ones: it supersedes them (a stored earlier
                # version becomes a revision of the same bulletin), nothing is rejected.
                seen[identifier] = latest[2]
                notes = ctx.notes.setdefault("superseded_by_correction", [])
                if len(notes) < NOTE_LIMIT:
                    notes.append(identifier)
                continue
            # Two different bulletins under one NOAA identity and no correction that settles them: neither version is
            # trusted or stored (the version already in the store stays untouched), both are reported; the other
            # bulletins still update, so one inconsistent identity no longer blocks the whole source for the 21-day window.
            for position, (_, _, _, where) in enumerate(group[differing[0]:]):
                ctx.reject(where, "NOAA_ALERT_CONFLICT")
                if position == 0:
                    ctx.reject(f"swpc[{identifier}]", "NOAA_ALERT_CONFLICT")
            conflicts += 1
            if conflicts > MAX_CONFLICTS:
                raise SchemaError("NOAA_ALERT_CONFLICT", identifier)
        cancellations: dict[str, list[tuple[str, str]]] = {}
        for own, (at, identifier) in withdrawn.items():
            cancellations.setdefault(identifier, []).append((at, own.partition(":")[2]))
        replacing = []
        for identifier, record in seen.items():
            if in_effect.get((identifier, record.published_at), (None, False))[1]:
                # A correction repeats the words of its first version, so it counts from that one: a late correction of an older
                # watch must not hide a newer, possibly stronger watch issued in between. Without a listed first version the
                # moment is unknown (the store may hold the correction alone), so a correction by itself replaces nothing.
                first = [utc_text(version[0]) for version in versions[identifier] if not version[1]]
                if first:
                    known = [version["published_at"] for version in ctx.store.record_history("noaa:swpc:" + identifier)]
                    replacing.append((min(first + known), identifier))
        replacing.sort()
        with ctx.unit():
            for identifier in {**seen, **cancellations}:
                issued = seen.get(identifier)
                last = in_effect.get((identifier, issued.published_at), (None, False))[0] if issued else None
                newer = [entry for entry in replacing if last and issued.published_at < entry[0] and entry[0][:10] <= last]
                record = self._as_left_by_noaa(ctx, identifier, issued, cancellations.get(identifier, []), newer, receipt.sha256)
                if record is not None:
                    ctx.put_record(record)

    def _as_left_by_noaa(self, ctx: RunContext, identifier: str, issued: Record | None, cancellations: list[tuple[str, str]],
                         newer: list[tuple[str, str]], response_sha256: str) -> Record | None:
        """V51 R48-01, GI-154: the bulletin as NOAA leaves it after this answer: as issued, withdrawn, or replaced by a newer watch.

        A cancelled watch is a new version of the same bulletin (the store keeps the earlier ones). The first cancellation
        stored settles it: the feed drops old messages one by one, so a watch still listed without its cancellation does not
        become current again. A version NOAA issued after the cancellation does, until that one is cancelled too.
        The same holds for the first newer watch issued while this one was in effect. A cancellation says more, so it goes first.
        None: a cancellation of a watch GI never had."""
        stored = ctx.store.record("noaa:swpc:" + identifier) if identifier.startswith("WATA") else None
        if issued is None and stored:
            payload = {name: stored["payload"][name] for name in ("code", "serial", "scale")}
            issued = Record(
                canonical_id=stored["canonical_id"], record_type=stored["record_type"], source_id=self.source_id,
                source_record_id=identifier, title=stored["title"].removesuffix(CANCELLED_NOTE).removesuffix(SUPERSEDED_NOTE),
                document_url=stored["document_url"], api_url=stored["api_url"], occurred_at=stored["occurred_at"],
                published_at=stored["published_at"], status="WATCH", payload=payload, response_sha256=response_sha256)
        if issued is None:
            return None
        known = sorted(cancellations)
        if stored and stored["status"] == WATCH_CANCELLED:
            known.insert(0, (stored["payload"]["cancelled_at"], stored["payload"]["cancelled_by"]))
        cancellation = next((entry for entry in known if entry[0] >= issued.published_at), None)
        if cancellation is not None:
            return replace(issued, status=WATCH_CANCELLED, title=issued.title + CANCELLED_NOTE,
                           payload={**issued.payload, "cancelled_at": cancellation[0], "cancelled_by": cancellation[1]})
        if stored and stored["status"] == WATCH_SUPERSEDED and stored["payload"]["superseded_at"] >= issued.published_at:
            newer = [(stored["payload"]["superseded_at"], stored["payload"]["superseded_by"])]
        if not newer:
            return issued
        return replace(issued, status=WATCH_SUPERSEDED, title=issued.title + SUPERSEDED_NOTE,
                       payload={**issued.payload, "superseded_at": newer[0][0], "superseded_by": newer[0][1]})
