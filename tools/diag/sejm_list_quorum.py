"""Jednorazowy pomiar: surowe pola głosowań na liście (ON_LIST) i głosowań kworum w API Sejmu.

Pakiet z 18 XII 2026 opisał głosowanie 72/129 (status ON_LIST, wybór przedstawiciela w KRUC) i głosowanie kworum jako
„za 0, przeciw 0, wstrzymało się 0”. Ten skrypt wypisuje, jakie pola API podaje dla takich głosowań (bez listy
imiennej), żeby zdanie w pakiecie oprzeć na rzeczywistym kształcie danych. Bez sekretów; tylko odczyt publicznego API.
"""
import json
import urllib.request

API = "https://api.sejm.gov.pl/sejm/term10"


def get(url):
    request = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "gi-runner-diag"})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.loads(response.read().decode("utf-8"))


def short(item):
    return {key: value for key, value in item.items() if key not in ("votes", "links")}


# Pomiar 2: wartości głosów imiennych przy kworum i przy liście (tabela klubów w aplikacji GI liczy kolumny YES/NO/...).
for sitting, number in ((72, 28), (70, 12), (72, 129)):
    try:
        detail = get("%s/votings/%d/%d" % (API, sitting, number))
        votes = detail.get("votes") or []
        values = {}
        for vote in votes:
            values[str(vote.get("vote"))] = values.get(str(vote.get("vote")), 0) + 1
        filled = [v.get("listVotes") for v in votes if v.get("listVotes")]
        print("DETAIL %d/%d" % (sitting, number), "kind", detail.get("kind"), "topic", detail.get("topic"),
              "present", detail.get("present"), "votes", len(votes), "values", json.dumps(values, sort_keys=True))
        print("  listVotes filled", len(filled), "sample", json.dumps(filled[:2], ensure_ascii=False))
    except Exception as error:
        print("DETAIL %d/%d ERROR" % (sitting, number), type(error).__name__, error)
