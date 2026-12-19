"""Jednorazowy pomiar (gałąź diagnostyczna, bez PR), 19 XII ok. 23:35Z: czy przy HTTP 500 listy interpelacji
(od ok. 21:59Z, wszystkie warianty zapytania) odpowiadają szczegóły pojedynczej interpelacji po numerze i pokrewne listy.
Rozstrzyga, czy zapasowa ścieżka „po numerze” miałaby dane, czy awaria obejmuje cały zasób. Tylko publiczne GET."""
import json
import time
import urllib.error
import urllib.request

BASE = "https://api.sejm.gov.pl/sejm/term10"


def get(path):
    request = urllib.request.Request(BASE + path, headers={"Accept": "application/json", "User-Agent": "gi-runner-diag/1"})
    t0 = time.monotonic()
    out = {"path": path}
    try:
        with urllib.request.urlopen(request, timeout=25) as response:
            body = response.read()
            out["status"] = response.status
    except urllib.error.HTTPError as error:
        body = error.read()
        out["status"] = error.code
    except Exception as error:
        out["error"] = type(error).__name__
        body = b""
    out["ms"] = round((time.monotonic() - t0) * 1000)
    out["bytes"] = len(body)
    try:
        data = json.loads(body) if body else None
        if isinstance(data, list):
            out["items"] = len(data)
            marks = [item.get("lastModified") for item in data if isinstance(item, dict)]
            nums = [item.get("num") for item in data if isinstance(item, dict)]
            out["marks"] = [marks[0], marks[-1]] if marks else None
            out["nums"] = [min(n for n in nums if isinstance(n, int)), max(n for n in nums if isinstance(n, int))] \
                if any(isinstance(n, int) for n in nums) else None
        elif isinstance(data, dict):
            out["num"] = data.get("num")
            out["lastModified"] = data.get("lastModified")
            out["receiptDate"] = data.get("receiptDate")
            out["replies"] = len(data.get("replies") or [])
    except ValueError:
        out["text"] = body[:120].decode("utf-8", "replace")
    print(json.dumps(out, ensure_ascii=False), flush=True)
    time.sleep(1.2)
    return out


def main():
    for path in ("/interpellations?limit=5", "/interpellations", "/writtenQuestions?limit=5&sort_by=-lastModified",
                 "/interpellations/1", "/interpellations/21800", "/interpellations/21830", "/interpellations/21900",
                 "/interpellations/22000", "/interpellations/22100", "/interpellations/22200", "/interpellations/22300",
                 "/interpellations/21830/body", "/interpellations?limit=5&offset=0&sort_by=-lastModified"):
        get(path)


if __name__ == "__main__":
    main()
