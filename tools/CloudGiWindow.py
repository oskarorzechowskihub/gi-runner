from datetime import date, datetime, time
import json
import os
from pathlib import Path
from zoneinfo import ZoneInfo


WARSAW = ZoneInfo('Europe/Warsaw')


def warsaw_timestamp(value):
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() is None:
        raise ValueError('Timestamp must include a UTC offset')
    return stamp.astimezone(WARSAW)


def edition_for(now, first_edition, trigger, created_at, source_run=None):
    day = now.date()
    cutoff = datetime.combine(day, time(20, 45), WARSAW)
    if day < first_edition or now <= cutoff:
        return None
    if trigger == 'workflow_run':
        started = warsaw_timestamp(source_run['run_started_at'])
        completed = warsaw_timestamp(source_run['updated_at'])
        first = datetime.combine(day, time(20, 51), WARSAW)
        last = datetime.combine(day, time(21, 29), WARSAW)
        if started.date() != day or not (started <= completed <= now and first <= completed < last):
            return None
    elif trigger in ('schedule', 'workflow_dispatch'):
        queued = warsaw_timestamp(created_at)
        if queued.date() != day or queued > now:
            return None
    else:
        return None
    return day


def main():
    trigger = os.environ.get('GITHUB_EVENT_NAME')
    source_run = None
    if trigger == 'workflow_run':
        source_run = json.loads(Path(os.environ['GITHUB_EVENT_PATH']).read_bytes())['workflow_run']
    now = datetime.now(WARSAW)
    edition = edition_for(now, date.fromisoformat(os.environ['GI_DRIVE_FIRST_CLOUD_EDITION']),
                          trigger, os.environ.get('GI_DELIVERY_CREATED_AT'), source_run)
    if edition is None:
        print('ready=false')
        return
    try:
        start = warsaw_timestamp(os.environ['GI_DRIVE_WINDOW_START'])
    except (KeyError, ValueError):
        raise SystemExit('Brak prawidłowego wcześniejszego zamknięcia redakcyjnego.') from None
    if start >= datetime.combine(edition, time(20, 45), WARSAW):
        raise SystemExit('Brak prawidłowego wcześniejszego zamknięcia redakcyjnego.')
    print(f'ready=true\nedition={edition.isoformat()}')


if __name__ == '__main__':
    main()
