from datetime import datetime,timezone
from pathlib import Path
import runpy
import sys
import unittest
TOOLS=Path(__file__).resolve().parents[1]/'tools'
sys.path.insert(0,str(TOOLS))   # narzędzie importuje moduły ze swojego katalogu; bez tego test przechodził tylko po innym pliku testów
class GapPolicy(unittest.TestCase):
 def test_recent_success_cannot_hide_failed_or_partial(self):
    f=runpy.run_path(str(TOOLS/'Build-CloudGiPackage.py'))['is_source_gap']
    now=datetime(2026,12,16,19,45,tzinfo=timezone.utc)
    for status in ('PARTIAL','FAILED_SOURCE_UNAVAILABLE','FAILED_RATE_LIMITED','FAILED_SOURCE_FORMAT','FAILED_INTERNAL','FAILED_BLOCKED_BY_POLICY','FAILED_FUTURE_STATUS'):
        with self.subTest(status=status):self.assertEqual(f('2026-12-16T19:44:00Z',status,'2026-12-16T19:44:30Z',now,3600),(True,False))
    for status in ('OK','OK_NO_CHANGE'):
        self.assertEqual(f('2026-12-16T19:44:00Z',status,None,now,3600),(False,False))
