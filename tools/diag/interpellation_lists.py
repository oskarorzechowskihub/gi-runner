"""Jednorazowy pomiar: pełne długości list, które adaptery ucinają przy zapisie (interpelacje, akty ELI).

W kopii magazynu z 17 XII 2026 rekordy na limicie: interpelacja 18055 (odpowiedzi 20 = limit, adresaci 12 = limit),
interpelacje 19890, 20094, 21078, 21334, 21600 (autorzy 40 = limit), akty DU/2026/1324 i DU/2026/1421 (dyrektywy
20 = limit). Pomiar podaje pełne długości w źródle i kolejność dat odpowiedzi. Bez sekretów; odczyt publicznego API.
"""
import json
import time
import urllib.request

API = "https://api.sejm.gov.pl"


def get(url):
    request = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "gi-runner-diag"})
    with urllib.request.urlopen(request, timeout=40) as response:
        return json.loads(response.read().decode("utf-8"))


for number in (18055, 19890, 20094, 21078, 21334, 21600):
    time.sleep(0.3)
    try:
        item = get("%s/sejm/term10/interpellations/%d" % (API, number))
        replies = item.get("replies") or []
        print("INTERPELLATION", number, "from", len(item.get("from") or []), "to", len(item.get("to") or []),
              "replies", len(replies), "prolongations", sum(1 for r in replies if r.get("prolongation")),
              "lastModified", item.get("lastModified"))
        print("   reply dates in source order", [r.get("receiptDate") for r in replies])
    except Exception as error:
        print("INTERPELLATION", number, "ERROR", type(error).__name__)
for eli in ("DU/2026/1324", "DU/2026/1421"):
    time.sleep(0.3)
    try:
        item = get("%s/eli/acts/%s" % (API, eli))
        print("ACT", eli, "directives", len(item.get("directives") or []), "keywords", len(item.get("keywords") or []),
              "title", (item.get("title") or "")[:120])
    except Exception as error:
        print("ACT", eli, "ERROR", type(error).__name__)
