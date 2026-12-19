"""Szczegóły, których źródło nie oddało mimo ponowień — dla redakcji, nie tylko w logu cyklu.

Odkładanie szczegółu (#42, procesy legislacyjne) i rezygnacja po ponowieniach (`<kod>:GIVEN_UP`, głosowania i procesy
Sejmu) chronią przebieg przed jednym niedostępnym szczegółem, ale nie odzyskują jego danych. Gdy źródło kończy kolejne
przebiegi jako OK, ani `source_gaps` pakietu, ani podsumowanie cyklu tych braków już nie pokazują. Ten moduł zbiera je
z magazynu, tylko do odczytu:

- rezygnacje zapisane w przebiegach zakończonych w oknie (since, until] (`runs.notes_json` → `rejections`, kod
  kończący się na `:GIVEN_UP`); ten sam identyfikator liczony raz, z ostatnim kodem;
- szczegóły nadal odłożone przy odczycie bazy (punkt kontrolny `deferred_details`, wpisy z terminem ponowienia).
  Wpisy porzucone (bez terminu) są w rezygnacjach okna, w którym je porzucono.

Bez treści rekordów: tylko identyfikatory ze źródła, kody i liczby. Zwykłe odrzucenia walidacji (rekord bez daty itp.)
nie są tu liczone — to inna klasa (jakość danych źródła, brief: needs_verification).
"""
from __future__ import annotations

import json
from typing import Any

GIVEN_UP = ":GIVEN_UP"
LIMIT = 30                       # identyfikatorów na źródło w każdej grupie; reszta tylko w liczbie


def _notes(text: str | None) -> dict[str, Any]:
    try:
        value = json.loads(text or "{}")
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def unrecovered_details(store, since: str, until: str, limit: int = LIMIT) -> list[dict[str, Any]]:
    """[{source_id, given_up: [{where, reason, at}], given_up_total, deferred: [{id, reason, attempts, next}],
    deferred_total}] — tylko źródła z brakami, posortowane po source_id. since/until: znaczniki UTC 'RRRR-MM-DDTHH:MM:SSZ'."""
    given: dict[str, dict[str, dict[str, Any]]] = {}
    rows = store.db.execute(
        "SELECT source_id, finished_at, notes_json FROM runs WHERE finished_at>? AND finished_at<=? AND rejected>0 "
        "ORDER BY finished_at, run_id", (since, until))
    for source_id, finished_at, notes_json in rows:
        for item in _notes(notes_json).get("rejections") or []:
            if not isinstance(item, dict):
                continue
            code = str(item.get("code") or "")
            if not code.endswith(GIVEN_UP):
                continue
            where = str(item.get("where") or "?")[:120]
            per_source = given.setdefault(source_id, {})
            per_source.pop(where, None)                       # ostatnie wystąpienie na końcu
            per_source[where] = {"where": where, "reason": code[:-len(GIVEN_UP)] or "?", "at": finished_at}
    deferred: dict[str, list[dict[str, Any]]] = {}
    for source_id, value_json in store.db.execute(
            "SELECT source_id, value_json FROM checkpoints WHERE name='deferred_details' ORDER BY source_id"):
        value = _notes(value_json)
        for key in sorted(value):
            entry = value[key]
            if isinstance(entry, dict) and entry.get("next") is not None:
                deferred.setdefault(source_id, []).append({"id": str(key)[:120], "reason": str(entry.get("error") or "?")[:60],
                                                           "attempts": entry.get("attempts"), "next": entry.get("next")})
    result = []
    for source_id in sorted(set(given) | set(deferred)):
        lost = list(given.get(source_id, {}).values())
        waiting = deferred.get(source_id, [])
        result.append({"source_id": source_id, "given_up": lost[-limit:], "given_up_total": len(lost),
                       "deferred": waiting[:limit], "deferred_total": len(waiting)})
    return result


def for_package(entries: list[dict[str, Any]], adapters) -> list[dict[str, Any]]:
    """Wpisy do pakietu redakcyjnego: tytuł źródła z adaptera, a dla źródeł bez prawa publicznej projekcji (README
    pakietu: tylko takie źródła) same liczby, bez identyfikatorów (`withheld`)."""
    result = []
    for entry in entries:
        adapter = adapters.get(entry["source_id"])
        item = {**entry, "title": adapter.title if adapter is not None else entry["source_id"]}
        if adapter is None or adapter.rights.public_projection != "ALLOW":
            item.update(given_up=[], deferred=[], withheld=True)
        result.append(item)
    return result
