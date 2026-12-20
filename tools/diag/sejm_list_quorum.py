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


for sitting in (72, 71, 70, 69, 68):
    try:
        votings = get("%s/votings/%d" % (API, sitting))
    except Exception as error:  # pomiar: zapisz i idź dalej
        print("sitting", sitting, "ERROR", type(error).__name__, error)
        continue
    kinds = {}
    for item in votings:
        kinds[item.get("kind")] = kinds.get(item.get("kind"), 0) + 1
    print("sitting", sitting, "votings", len(votings), "kinds", kinds)
    for item in votings:
        unusual = item.get("kind") != "ELECTRONIC" or not (item.get("yes") or item.get("no") or item.get("abstain"))
        if unusual:
            print(json.dumps(short(item), ensure_ascii=False, sort_keys=True))
for number in (129,):
    try:
        detail = get("%s/votings/72/%d" % (API, number))
        votes = detail.get("votes") or []
        print("DETAIL 72/%d" % number, json.dumps(short(detail), ensure_ascii=False, sort_keys=True))
        print("DETAIL votes", len(votes), "sample keys", sorted(votes[0].keys()) if votes else None,
              "vote values", sorted({str(v.get("vote")) for v in votes}),
              "listVotes sample", json.dumps(votes[0].get("listVotes"), ensure_ascii=False) if votes else None)
    except Exception as error:
        print("DETAIL ERROR", type(error).__name__, error)
