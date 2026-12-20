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
from typing import Any, Mapping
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


RELATIONS_CONTRACT = "gi-relations/1"
RELATION_FIELDS = ("gi_id", "kind", "edition_revision", "article_id", "article_title", "evidence_url", "basis", "format", "article_key")
# V51 GI-064: pola przeglądu, które czytają odbiorcy (portal: lib/gi-overview-query.ts GiOverviewItem; Sergio: title, links,
# sources). Wszystkie obowiązkowe; pusta lista (geo, facts, links) jest jawnym „brak”, nie brakiem pola.
OVERVIEW_FIELDS = ("case_id", "title", "topic", "geo", "facts", "links", "sources")
_CASE = re.compile(r"^gi-case:[A-Za-z0-9:_/.+-]{1,200}$")
_TOPIC = re.compile(r"^[a-z0-9-]{1,100}$")                       # ten sam wzorzec co filtr tematu w portalu
_GEO = re.compile(r"^[A-Z][A-Z0-9_-]{1,15}$")                    # PL, EU, EA20, PL-18 (województwa)


_ARTICLE = re.compile(r"a\d{2}")
_ARTICLE_KEY = re.compile(r"[A-Za-z0-9_-]{1,100}")


def _full(pattern: re.Pattern[str], value: Any) -> bool:
    """Napis w całości zgodny ze wzorcem (re.match z „$” przepuszczał końcowy znak nowej linii)."""
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _text(value: Any, limit: int) -> bool:
    return isinstance(value, str) and bool(value.strip()) and len(value) <= limit


def relation_problem(r: Any) -> str | None:
    """V51 GI-063: jedna specyfikacja elementu gi-relations/1 dla producenta (validate_relations) i bramki (validate_v2)."""
    if not isinstance(r, dict):
        return "relation_item"
    if set(r) - set(RELATION_FIELDS):
        return "relation_field"
    if not _full(_ID, r.get("gi_id")) or r.get("kind") not in RELATION_KINDS \
            or not _full(_REV, r.get("edition_revision")) or not _full(_ARTICLE, r.get("article_id")) \
            or not _https(r.get("evidence_url")) \
            or ("format" in r and r["format"] not in ("Ekspres", "Koneser")) \
            or ("article_key" in r and not _full(_ARTICLE_KEY, r["article_key"])) \
            or any(k in r and not (isinstance(r[k], str) and len(r[k]) <= 500) for k in ("article_title", "basis")):
        return "relation_item"
    return None


def _relation_key(r: Mapping[str, Any]) -> tuple[str, str, str, str]:
    return (r["gi_id"], r["edition_revision"], r["article_id"], r.get("format", ""))


def validate_relations(relations: list[dict[str, Any]], public_revisions: set[str]) -> list[dict[str, Any]]:
    out = []
    for r in relations:
        if isinstance(r, dict):
            r = {k: v for k, v in r.items() if k in RELATION_FIELDS}       # producent przenosi tylko pola kontraktu
        if relation_problem(r):
            raise ValueError("relacja gi-relations/1 ma nieprawidłowe pola")
        if r["edition_revision"] in public_revisions:            # HOLD / prywatne rewizje nie wchodzą do kontraktu publicznego
            # od 27.XI opcjonalnie format i article_key (klucz artykułu w treści wydania) — portal wskazuje konkretny artykuł
            out.append(r)
    out.sort(key=_relation_key)
    if len({_relation_key(r) for r in out}) != len(out):
        raise ValueError("relacja gi-relations/1 powtórzona")
    return out


def overview_problem(item: Any) -> str | None:
    """V51 GI-064: kompletny element przeglądu albo nazwa usterki."""
    if not isinstance(item, dict):
        return "overview_item"
    if any(k not in item for k in OVERVIEW_FIELDS):
        return "overview_field"
    if not _full(_CASE, item["case_id"]) or not _text(item["title"], 1000) or not _full(_TOPIC, item["topic"]):
        return "overview_item"
    lists = [item[k] for k in ("geo", "facts", "links", "sources")]
    if not all(isinstance(v, list) and len(v) <= 50 for v in lists):
        return "overview_item"
    if not all(_full(_GEO, g) for g in item["geo"]) \
            or not all(_text(f, 2000) for f in item["facts"]) \
            or not all(_https(u) for u in item["links"]) \
            or not all(_text(s, 300) for s in item["sources"]):
        return "overview_item"
    return None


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
          # V51 GI-068: `partial` — źródła ze świeżymi danymi tylko z częściowego przebiegu (FRESH ≠ pełne pokrycie)
          "freshness_summary": {"sources": len(sources), "fresh": len(fresh), "not_fresh": sorted(set(sources) - set(fresh)),
                                "partial": sorted(k for k, s in sources.items() if isinstance(s, dict) and s.get("coverage") == "PARTIAL"),
                                "oldest_success_at": min(successes) if successes else None, "newest_success_at": max(successes) if successes else None},
          "markets": markets or MARKETS,
          "relations": {"contract": RELATIONS_CONTRACT, "items": validate_relations(relations or [], public_revisions or set()),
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

    Sprawdza to, na czym opierają się odbiorcy: kontrakt, znaczniki czasu UTC, ważność = wygenerowanie + 2 h, pełny kształt
    przeglądu (OVERVIEW_FIELDS, odnośniki https bez danych logowania, jeden element na case_id) i relacje gi-relations/1
    (ten sam opis elementu co u producenta: relation_problem, bez powtórzeń)."""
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
            problem = overview_problem(item)
            if problem:
                problems.append(problem)
                break
        else:
            ids = [item["case_id"] for item in overview]
            if len(set(ids)) != len(ids):                # jeden case_id = jedna sprawa (sprzeczna treść pod tym samym ID)
                problems.append("overview_duplicate")
    relations = doc.get("relations")
    if not isinstance(relations, dict) or relations.get("contract") != RELATIONS_CONTRACT \
            or not isinstance(relations.get("items"), list):
        problems.append("relations")
    else:
        for r in relations["items"]:
            problem = relation_problem(r)
            if problem:
                problems.append(problem)
                break
        else:
            keys = [_relation_key(r) for r in relations["items"]]
            if len(set(keys)) != len(keys):
                problems.append("relation_duplicate")
    if problems:
        raise ValueError("v2 odrzucone: " + ",".join(problems))
    return doc
