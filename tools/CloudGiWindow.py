from datetime import date, datetime, time, timedelta
import json
import os
from pathlib import Path
from zoneinfo import ZoneInfo


WARSAW = ZoneInfo('Europe/Warsaw')
CUTOFF = time(20, 45)


def warsaw_timestamp(value):
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() is None:
        raise ValueError('Timestamp must include a UTC offset')
    return stamp.astimezone(WARSAW)


def edition_is_open(now, day):
    """Keep the last closed edition eligible until the next editorial cutoff."""
    return (datetime.combine(day, CUTOFF, WARSAW) < now
            <= datetime.combine(day + timedelta(days=1), CUTOFF, WARSAW))


def edition_for(now, first_edition, trigger, created_at, source_run=None, requested_edition=None):
    if trigger == 'workflow_run':
        started = warsaw_timestamp(source_run['run_started_at'])
        completed = warsaw_timestamp(source_run['updated_at'])
        day = completed.date()
        first = datetime.combine(day, time(20, 51), WARSAW)
        last = datetime.combine(day, time(21, 29), WARSAW)
        if started.date() != day or not (started <= completed <= now and first <= completed < last):
            return None
    elif trigger in ('schedule', 'workflow_dispatch'):
        queued = warsaw_timestamp(created_at)
        if queued > now:
            return None
        day = queued.date()
        if trigger == 'schedule' and queued.time() <= CUTOFF:
            return None
        if trigger == 'workflow_dispatch' and requested_edition:
            day = date.fromisoformat(requested_edition)
            if requested_edition != day.isoformat():
                raise ValueError('Use YYYY-MM-DD for the edition date')
    else:
        return None
    return day if day >= first_edition and edition_is_open(now, day) else None


def main():
    trigger = os.environ.get('GITHUB_EVENT_NAME')
    source_run = None
    requested_edition = None
    if trigger == 'workflow_run':
        source_run = json.loads(Path(os.environ['GITHUB_EVENT_PATH']).read_bytes())['workflow_run']
    if trigger == 'workflow_dispatch':
        event = json.loads(Path(os.environ['GITHUB_EVENT_PATH']).read_bytes())
        requested_edition = (event.get('inputs') or {}).get('edition_date')
    now = datetime.now(WARSAW)
    edition = edition_for(now, date.fromisoformat(os.environ['GI_DRIVE_FIRST_CLOUD_EDITION']),
                          trigger, os.environ.get('GI_DELIVERY_CREATED_AT'), source_run, requested_edition)
    if edition is None:
        print('ready=false')
        return
    try:
        start = warsaw_timestamp(os.environ['GI_DRIVE_WINDOW_START'])
    except (KeyError, ValueError):
        raise SystemExit('Brak prawidłowego wcześniejszego zamknięcia redakcyjnego.') from None
    if start >= datetime.combine(edition, CUTOFF, WARSAW):
        raise SystemExit('Brak prawidłowego wcześniejszego zamknięcia redakcyjnego.')
    print(f'ready=true\nedition={edition.isoformat()}')


if __name__ == '__main__':
    main()
