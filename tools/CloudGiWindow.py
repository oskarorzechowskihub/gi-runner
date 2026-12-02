from datetime import date, datetime, time
import os
from zoneinfo import ZoneInfo


WARSAW = ZoneInfo('Europe/Warsaw')
now = datetime.now(WARSAW)
cutoff = datetime.combine(now.date(), time(20, 45), WARSAW)
if now.date() < date.fromisoformat(os.environ['GI_DRIVE_FIRST_CLOUD_EDITION']) or now <= cutoff:
    print('ready=false')
else:
    start = datetime.fromisoformat(os.environ['GI_DRIVE_WINDOW_START'])
    if start.tzinfo is None or start >= cutoff:
        raise SystemExit('Brak prawidłowego wcześniejszego zamknięcia redakcyjnego.')
    print(f'ready=true\nedition={now.date().isoformat()}')
