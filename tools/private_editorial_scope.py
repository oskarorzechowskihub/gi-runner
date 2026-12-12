"""Date and catalog pins for the proposed 13–22 December private editorial run."""

import argparse
from datetime import date, datetime, time, timedelta
import os
from zoneinfo import ZoneInfo


FIRST_EDITION = date(2026, 12, 13)
LAST_EDITION = date(2026, 12, 22)
CATALOG_COMMIT = "2087af46d8cac0991ccd00a920cdba27701e2b45"
CATALOG_SHA256 = "e8696c37fee590ed9dd7f23414bb805e797edf275ee57896ea69dbdfa39fe439"
WARSAW = ZoneInfo("Europe/Warsaw")
CUTOFF = time(20, 45)
REGULAR_DEADLINE = time(6)


def canonical_date(value):
    day = date.fromisoformat(value)
    if str(day) != value:
        raise ValueError("Edition date must use YYYY-MM-DD")
    return day


def in_scope(day):
    return FIRST_EDITION <= day <= LAST_EDITION


def edition_for(now):
    local = now.astimezone(WARSAW)
    return local.date() - timedelta(days=local.hour < 12)


def regular_window(day, now):
    if now.utcoffset() is None:
        raise ValueError("An aware timestamp is required")
    start = datetime.combine(day, CUTOFF, WARSAW)
    close = datetime.combine(day + timedelta(days=1), REGULAR_DEADLINE, WARSAW)
    return in_scope(day) and start < now < close


def producer_pins(day, provided_commit, provided_sha256):
    if not in_scope(day):
        return ()
    if (provided_commit, provided_sha256) != (CATALOG_COMMIT, CATALOG_SHA256):
        raise ValueError("Private editorial catalog pins do not match the authorized package")
    return (f"commit={CATALOG_COMMIT}", f"sha256={CATALOG_SHA256}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    producer = commands.add_parser("producer")
    producer.add_argument("--date", required=True, type=canonical_date)
    commands.add_parser("regular")
    args = parser.parse_args()
    if args.command == "producer":
        rows = producer_pins(args.date, os.getenv("RIGHTS_CATALOG_COMMIT"), os.getenv("RIGHTS_CATALOG_SHA256"))
        for row in rows:
            print(row)
        return 0
    now = datetime.now(WARSAW)
    day = edition_for(now)
    print(f"date={day}\nregular={'OPEN' if regular_window(day, now) else 'HOLD'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
