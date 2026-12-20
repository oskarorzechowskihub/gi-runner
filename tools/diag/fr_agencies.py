"""One-off measurement: how many agencies Federal Register documents list (the adapter stores at most 5, silently).

Reads only the public Federal Register API. Prints counts and examples; stores nothing."""
import json
import urllib.request
from collections import Counter

API = "https://www.federalregister.gov/api/v1/documents.json"
FIELDS = "&".join("fields[]=" + f for f in ("document_number", "type", "publication_date", "agencies", "title"))


def get(url):
    request = urllib.request.Request(url, headers={"User-Agent": "gi-diag/1 (one-off measurement)"})
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.load(response)


def names(row):
    return [a.get("name") or a.get("raw_name") for a in row.get("agencies") or [] if isinstance(a, dict)]


lengths, over, pages = Counter(), [], 0
url = "%s?per_page=1000&order=newest&conditions[publication_date][gte]=2026-06-01&%s" % (API, FIELDS)
while url and pages < 8:
    data = get(url)
    pages += 1
    for row in data.get("results") or []:
        found = [n for n in names(row) if n]
        lengths[len(found)] += 1
        if len(found) > 5:
            over.append({"number": row.get("document_number"), "date": row.get("publication_date"), "type": row.get("type"),
                         "agencies": len(found), "names": found, "title": (row.get("title") or "")[:90]})
    url = data.get("next_page_url")
print(json.dumps({"pages": pages, "documents": sum(lengths.values()), "length_histogram": dict(sorted(lengths.items())),
                  "over_5": len(over), "max": max(lengths) if lengths else None}, indent=1))
for item in over[:25]:
    print(json.dumps(item, ensure_ascii=False))
far = get("https://www.federalregister.gov/api/v1/documents/2026-25106,2026-25112.json?fields[]=document_number&fields[]=agencies")
for row in far.get("results") or []:
    print("FAR", row.get("document_number"), len([n for n in names(row) if n]), names(row))
