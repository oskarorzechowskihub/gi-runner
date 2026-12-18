"""Kontrakt gi-portal-current/2 (etap 2) — nadzbiór gi-portal-current/1, publikowany OBOK v1 (v1 bez zmian pod tym samym adresem).

Dodaje to, czego odbiorcy (portal, Companion, Sergio) potrzebują, żeby nie zgadywać:
* `compatible_with` — v2 zawiera wszystkie pola v1 (starszy klient może czytać v2 jak v1; v1 nadal istnieje),
* `valid_until` — do kiedy migawka uchodzi za aktualną (po tym czasie odbiorca pokazuje ostrzeżenie i OSTATNI POPRAWNY stan),
* `freshness_summary` — ile źródeł świeżych/nieaktualnych i najstarszy udany odczyt,
* `markets` — stan danych EOD w Rynkach i prawa do ich wyświetlania (dziś: próbka syntetyczna, brak licencji),
* `relations` — powiązania rekord GI ↔ artykuł gazety (gi-relations/1: stały ID, typ relacji, dowód); tylko wydania PUBLICZNE
  (wydania w HOLD i prywatne rewizje trafiają wyłącznie do osobnego pliku właściciela, nigdy do tego kontraktu).
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlsplit

CONTRACT = "gi-portal-current/2"
COMPATIBLE_WITH = ["gi-portal-current/1"]
VALID_FOR = timedelta(hours=2)
RELATION_KINDS = {"REPORTED_IN", "BASED_ON", "MENTIONS"}
_ID = re.compile(r"^[a-z][a-z0-9_-]*:[A-Za-z0-9:_/.-]{1,160}$")
_REV = re.compile(r"^\d{4}-\d{2}-\d{2}/r\d+$")
_UTC = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")      # format, który odbiorcy (Sergio, Worker) przyjmują
MARKETS = {"eod_state": "SYNTHETIC_SAMPLE", "display_rights": "NO_LICENSE",
           "note": "Rynki pokazują próbkę syntetyczną; prawdziwe notowania EOD wymagają źródła z prawem prezentacji (decyzja właściciela)."}


def _utc(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def validate_relations(relations: list[dict[str, Any]], public_revisions: set[str]) -> list[dict[str, Any]]:
    out = []
    for r in relations:
        if not isinstance(r, dict) or not _ID.match(str(r.get("gi_id", ""))) or r.get("kind") not in RELATION_KINDS \
                or not _REV.match(str(r.get("edition_revision", ""))) or not re.match(r"^a\d{2}$", str(r.get("article_id", ""))) \
                or not _https(r.get("evidence_url")) \
                or ("format" in r and r["format"] not in ("Ekspres", "Koneser")) \
                or ("article_key" in r and not re.match(r"^[A-Za-z0-9_-]{1,100}$", str(r["article_key"]))):
            raise ValueError("relacja gi-relations/1 ma nieprawidłowe pola")
        if r["edition_revision"] in public_revisions:            # HOLD / prywatne rewizje nie wchodzą do kontraktu publicznego
            # od 27.XI opcjonalnie format i article_key (klucz artykułu w treści wydania) — portal wskazuje konkretny artykuł
            out.append({k: r[k] for k in ("gi_id", "kind", "edition_revision", "article_id", "article_title", "evidence_url", "basis",
                                          "format", "article_key") if k in r})
    return sorted(out, key=lambda r: (r["gi_id"], r["edition_revision"], r["article_id"], r.get("format", "")))


def upgrade(index_v1: dict[str, Any], *, now: datetime | None = None, relations: list[dict[str, Any]] | None = None,
            public_revisions: set[str] | None = None, markets: dict[str, Any] | None = None) -> dict[str, Any]:
    if index_v1.get("contract") != COMPATIBLE_WITH[0]:
        raise ValueError("oczekiwano gi-portal-current/1 jako podstawy v2")
    generated = _utc(index_v1["generated_at"])
    sources = index_v1.get("sources") or {}
    state = lambda s: (s.get("freshness") or {}).get("state") if isinstance(s.get("freshness"), dict) else s.get("freshness")  # noqa: E731
    fresh = sorted(k for k, s in sources.items() if state(s) == "FRESH")       # v1 zapisuje stan jako napis „FRESH”/„STALE”
    successes = [s["last_success_at"] for s in sources.values() if s.get("last_success_at")]
    v2 = {**index_v1, "contract": CONTRACT, "compatible_with": COMPATIBLE_WITH,
          "valid_until": (generated + VALID_FOR).strftime("%Y-%m-%dT%H:%M:%SZ"),
          "freshness_summary": {"sources": len(sources), "fresh": len(fresh), "not_fresh": sorted(set(sources) - set(fresh)),
                                "oldest_success_at": min(successes) if successes else None, "newest_success_at": max(successes) if successes else None},
          "markets": markets or MARKETS,
          "relations": {"contract": "gi-relations/1", "items": validate_relations(relations or [], public_revisions or set()),
                        "rule": "Powiązanie po stałym identyfikatorze rekordu GI i adresie dowodu z weryfikacji tez; tylko wydania publiczne."}}
    if now is not None:
        v2["stale_at_read"] = now > _utc(v2["valid_until"])
    return validate_v2(v2)


def _https(value: Any) -> bool:
    if not isinstance(value, str) or len(value) > 800 or any(ord(c) <= 32 or ord(c) == 127 for c in value) or "\\" in value:
        return False
    try:
        parts = urlsplit(value)
        _ = parts.port
    except ValueError:
        return False
    return parts.scheme == "https" and bool(parts.hostname) and not parts.username and not parts.password


def validate_v2(doc: Any) -> dict[str, Any]:
    """Odmowa zapisu v2, którego odbiorca nie przyjmie: lepiej brak v2 (odbiorca czyta v1) niż v2 wadliwe.

    Sprawdza to, na czym opierają się odbiorcy: kontrakt, znaczniki czasu UTC, ważność = wygenerowanie + 2 h, kształt
    przeglądu (tytuł, odnośniki https bez danych logowania, źródła) i relacje wyłącznie z wydań publicznych."""
    problems = []
    if not isinstance(doc, dict):
        raise ValueError("v2: dokument nie jest obiektem")
    if doc.get("contract") != CONTRACT or doc.get("compatible_with") != COMPATIBLE_WITH:
        problems.append("contract")
    stamps = [doc.get("generated_at"), doc.get("valid_until")]
    if not all(isinstance(v, str) and _UTC.fullmatch(v) for v in stamps):
        problems.append("timestamps")
    elif _utc(stamps[1]) - _utc(stamps[0]) != VALID_FOR:
        problems.append("valid_until")
    if "generation" in doc and (type(doc["generation"]) is not int or not 1 <= doc["generation"] < 2**53):
        problems.append("generation")
    overview = doc.get("overview", [])     # v1 bez przeglądu (np. sam stan źródeł) jest dozwolony; obecny musi być listą
    if not isinstance(overview, list):
        problems.append("overview")
    else:
        for item in overview:
            if not isinstance(item, dict) or ("title" in item and not isinstance(item["title"], str)) \
                    or not isinstance(item.get("links", []), list) or not isinstance(item.get("sources", []), list) \
                    or not all(_https(u) for u in item.get("links", [])) \
                    or not all(isinstance(s, str) for s in item.get("sources") or []):
                problems.append("overview_item")
                break
    relations = doc.get("relations")
    if not isinstance(relations, dict) or not isinstance(relations.get("items"), list):
        problems.append("relations")
    if problems:
        raise ValueError("v2 odrzucone: " + ",".join(problems))
    return doc
