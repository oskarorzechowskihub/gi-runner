"""Jednorazowy pomiar: ile linii porządku obrad podaje API Sejmu dla posiedzeń komisji (cała kadencja 10).

Adapter sejm-proceedings zapisuje porządek obrad komisji przez html_to_lines(max_lines=30); w kopii magazynu z 17 XII
2026 dwa posiedzenia (PET 159, PET 164) mają dokładnie 30 linii, a ostatnia urywa się w środku listy. Pomiar liczy linie
tą samą funkcją bez limitu. Bez sekretów; tylko odczyt publicznego API.
"""
import json
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from gi_sources.adapter import html_to_lines  # noqa: E402

API = "https://api.sejm.gov.pl/sejm/term10"


def get(url):
    request = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "gi-runner-diag"})
    with urllib.request.urlopen(request, timeout=40) as response:
        return json.loads(response.read().decode("utf-8"))


committees = get(API + "/committees")
counts, over, errors, total = {}, [], [], 0
for committee in committees:
    code = committee.get("code")
    time.sleep(0.3)
    try:
        sittings = get("%s/committees/%s/sittings" % (API, code))
    except Exception as error:
        errors.append("%s %s" % (code, type(error).__name__))
        continue
    for sitting in sittings:
        total += 1
        lines = len(html_to_lines(sitting.get("agenda"), max_lines=100000, max_length=500))
        bucket = "0-12" if lines <= 12 else "13-30" if lines <= 30 else "31-80" if lines <= 80 else "81-140" if lines <= 140 else ">140"
        counts[bucket] = counts.get(bucket, 0) + 1
        if lines > 30:
            over.append((lines, code, sitting.get("num"), sitting.get("date")))
print("committees", len(committees), "sittings", total, "errors", errors)
print("buckets", json.dumps(counts, sort_keys=True))
over.sort(reverse=True)
print("over30", len(over), "max", over[0] if over else None)
for row in over[:40]:
    print("  ", row)
for code, number in (("PET", 159), ("PET", 164)):
    time.sleep(0.3)
    try:
        item = get("%s/committees/%s/sittings/%d" % (API, code, number))
        print("DETAIL", code, number, "lines", len(html_to_lines(item.get("agenda"), max_lines=100000, max_length=500)))
    except Exception as error:
        print("DETAIL", code, number, "ERROR", type(error).__name__)
