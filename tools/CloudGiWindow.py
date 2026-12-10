from datetime import date, datetime, time, timedelta
import json
import os
from pathlib import Path
from zoneinfo import ZoneInfo


WARSAW = ZoneInfo('Europe/Warsaw')
CUTOFF = time(20, 45)
SCHEDULE_CLOCKS = {
    '54 20 * * *': time(20, 54),
    '11 21 * * *': time(21, 11),
    '12 22 * * *': time(22, 12),
    '12 0 * * *': time(0, 12),
    '12 8 * * *': time(8, 12),
}


def warsaw_timestamp(value):
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() is None:
        raise ValueError('Timestamp must include a UTC offset')
    return stamp.astimezone(WARSAW)


def planned_window(edition):
    """sd-planned-window/1: okno wydania D = (D−1 20:45, D 20:45] Europe/Warsaw, znacznik PLANNED_WINDOW.

    Granice liczone w czasie lokalnym, więc w dni zmiany czasu okno trwa 23 h albo 25 h. Zależy wyłącznie od daty D,
    nie od stanu wydania ani od ostatniego zatwierdzonego cutoffu publikacyjnego. Wektory: tests/OKNO_PLANOWANE_WEKTORY.json.
    """
    return datetime.combine(edition - timedelta(days=1), CUTOFF, WARSAW), datetime.combine(edition, CUTOFF, WARSAW)


def edition_is_open(now, day):
    """Keep the last closed edition eligible until the next editorial cutoff."""
    return (datetime.combine(day, CUTOFF, WARSAW) < now
            <= datetime.combine(day + timedelta(days=1), CUTOFF, WARSAW))


def edition_for(now, first_edition, trigger, created_at, source_run=None, requested_edition=None, schedule=None):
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
        if trigger == 'schedule':
            planned = SCHEDULE_CLOCKS.get(schedule)
            if planned is None:
                return None
            # A delayed run still belongs to the most recent occurrence of its original slot.
            if queued.time() < planned:
                day -= timedelta(days=1)
            if planned < CUTOFF:
                day -= timedelta(days=1)
        if trigger == 'workflow_dispatch' and requested_edition:
            day = date.fromisoformat(requested_edition)
            if requested_edition != day.isoformat():
                raise ValueError('Use YYYY-MM-DD for the edition date')
    else:
        return None
    return day if day >= first_edition and edition_is_open(now, day) else None


def main():
    trigger = os.environ.get('GITHUB_EVENT_NAME')
    event = json.loads(Path(os.environ['GITHUB_EVENT_PATH']).read_bytes())
    now = datetime.now(WARSAW)
    edition = edition_for(now, date.fromisoformat(os.environ['GI_DRIVE_FIRST_CLOUD_EDITION']),
                          trigger, os.environ.get('GI_DELIVERY_CREATED_AT'),
                          source_run=event.get('workflow_run'),
                          requested_edition=(event.get('inputs') or {}).get('edition_date'),
                          schedule=event.get('schedule'))
    if edition is None:
        print('ready=false')
        return
    # Okno planowane jest zawsze zdefiniowane przez datę wydania (planned_window), bez sekretu z początkiem okna.
    print(f'ready=true\nedition={edition.isoformat()}')


if __name__ == '__main__':
    main()
