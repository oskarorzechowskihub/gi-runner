"""NOAA SWPC geomagnetic storm watches and observed alerts (G1 and above)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import re

from ..adapter import Limits, Rights, RunContext, SchedulePolicy, SchemaError, SourceAdapter
from ..store import Record, utc_text

FEED = "https://services.swpc.noaa.gov/products/alerts.json"
PRODUCTS = "https://www.swpc.noaa.gov/products/alerts-watches-and-warnings"
TERMS = "https://www.weather.gov/index.php/disclaimer"
IDENTITY = re.compile(r"^Space Weather Message Code: (WATA20|ALTK0[5-9])\r?\nSerial Number: ([1-9]\d{0,9})\r?$", re.M)
WATCH = re.compile(r"^WATCH: Geomagnetic Storm Category (G[1-5]) Predicted\s*$", re.M)
MAX_CONFLICTS = 3  # more conflicting identities than this = the feed itself changed: the whole run fails closed
OBSERVED = re.compile(r"^NOAA Scale: (G[1-5])(?:\s*[-–]|\s*$)", re.M | re.I)
# NOAA re-issues a corrected bulletin under the same code and serial with a line "CORRECTED" (WATA20:1143, 17 XII 2026:
# 08:36 original, 08:37 corrected; the later cancellation 1144 gives "Original Issue Time: 2026 Dec 17 0837 UTC").
CORRECTED = re.compile(r"^CORRECTED\s*$", re.M)
# A watch withdrawn or superseded (WATA20:1144 cancels 1143): its own message type, not a watch without a scale.
CANCEL = re.compile(r"^CANCEL WATCH: Geomagnetic Storm Category (G[1-5]) Predicted\s*$", re.M)
CANCEL_SERIAL = re.compile(r"^Cancel Serial Number: ([1-9]\d{0,9})\s*$", re.M)
NOTE_LIMIT = 25


class NoaaSpaceWeather(SourceAdapter):
    source_id = "noaa-swpc-geomagnetic"
    title = "NOAA SWPC — burze geomagnetyczne"
    publisher = "NOAA / NWS Space Weather Prediction Center"
    homepage = PRODUCTS
    documentation_url = FEED
    allowed_hosts = ("services.swpc.noaa.gov",)
    parser_version = "noaa-swpc-geomagnetic/1"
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
        for index, row in enumerate(rows):
            product = row.get("product_id")
            if not isinstance(product, str) or not re.fullmatch(r"A20F|K0[5-9]A", product):
                continue
            message = row.get("message")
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
            watch = product == "A20F"
            identity = IDENTITY.search(message)
            scale = (WATCH if watch else OBSERVED).search(message)
            expected_code = "WATA20" if watch else "ALT" + product[:3]
            if watch and identity and identity[1] == expected_code and not scale and CANCEL.search(message):
                # Not a defect of the row: a cancellation is counted, not stored (the cancelled watch stays as issued).
                cancelled = CANCEL_SERIAL.search(message)
                notes = ctx.notes.setdefault("watch_cancellations", [])
                if len(notes) < NOTE_LIMIT:
                    notes.append({"serial": identity[2], "cancels": cancelled[1] if cancelled else None})
                continue
            if not identity or identity[1] != expected_code or not scale:
                ctx.reject(where, "NOAA_ALERT_ID_OR_SCALE")
                continue
            category = scale[1].upper()
            identifier = identity[1] + ":" + identity[2]
            status = "WATCH" if watch else "OBSERVED_ALERT"
            name = ("Prognoza burzy geomagnetycznej " if watch else "Komunikat o zaobserwowanej burzy geomagnetycznej ") + category
            candidate = Record(
                canonical_id="noaa:swpc:" + identifier, record_type="noaa_geomagnetic_bulletin",
                source_id=self.source_id, source_record_id=identifier, title=name, document_url=PRODUCTS,
                api_url=FEED, occurred_at=utc_text(moment), published_at=utc_text(moment), status=status,
                payload={"code": identity[1], "serial": identity[2], "scale": category},
                response_sha256=receipt.sha256,
            )
            versions.setdefault(identifier, []).append((moment, bool(CORRECTED.search(message)), candidate, where))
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
        with ctx.unit():
            for record in seen.values():
                ctx.put_record(record)
