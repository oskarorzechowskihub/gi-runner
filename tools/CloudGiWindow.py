from datetime import date, datetime, time
import os
from zoneinfo import ZoneInfo


WARSAW = ZoneInfo('Europe/Warsaw')
now = datetime.now(WARSAW)
cutoff = datetime.combine(now.date(), time(20, 45), WARSAW)
backstop = os.environ.get('GI_TRIGGER_EVENT') == 'workflow_run'
local_time = now.time()
if (now.date() < date.fromisoformat(os.environ['GI_DRIVE_FIRST_CLOUD_EDITION']) or now <= cutoff
        or backstop and not time(20, 51) <= local_time <= time(21, 28)):
    print('ready=false')
else:
    start = datetime.fromisoformat(os.environ['GI_DRIVE_WINDOW_START'])
    if start.tzinfo is None or start >= cutoff:
        raise SystemExit('Brak prawidłowego wcześniejszego zamknięcia redakcyjnego.')
    print(f'ready=true\nedition={now.date().isoformat()}')
