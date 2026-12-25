"""Powiązania „wpis GI ↔ artykuł gazety” (gi-relations/1) z publicznego API portalu, bez ręcznych list.

Dowód jest jeden: sprawdzone źródło opublikowanego artykułu ma ten sam adres co dokument dokładnie jednego wpisu GI. Adres
wspólny dla kilku wpisów (lista głosowań, strona z alertami) niczego nie dowodzi i nie daje powiązania; podobnego tytułu ani
daty program nie bierze pod uwagę. API portalu pokazuje tylko wydania publiczne, więc wydanie w HOLD nie może tu trafić.

  python -m gi_sources.press_relations --portal http://127.0.0.1:8790 --data-dir DANE --out powiazania.json --cache odczytane.json

Na wyjściu są numery publicznych rewizji, po jednym w wierszu: `portal_export --relations powiazania.json --public-revision NUMER`.
Gdy portal nie odpowiada, program kończy się kodem 1 i nie zostawia pliku; dawne powiązania mogłyby wskazywać wycofane wydanie.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlsplit, urlunsplit

from .portal_contract_v2 import relation_problem
from .registry import store_path
from .store import SourceStore, StoreError

API = "/api/portal/v1"
EDITIONS = 60                                                    # ok. miesiąca, Ekspres i Koneser
NEW_ARTICLES = 400                                               # tyle nieznanych artykułów czyta jedno uruchomienie, od najnowszych
MAX_BODY = 4 * 1024 * 1024
BASIS = "Ten dokument jest sprawdzonym źródłem artykułu."


class PortalUnavailable(RuntimeError):
    pass


def address(url: Any) -> str | None:
    """Adres w postaci do porównania. Portal zapisuje go regułami przeglądarki (host małymi literami, „/” w pustej ścieżce,
    znaki spoza ASCII procentami), GI tak, jak podało źródło; poza tym adresy muszą być identyczne."""
    try:
        parts = urlsplit(url)
        if parts.scheme.lower() not in ("http", "https") or not parts.hostname or parts.username or parts.password:
            return None
        port = parts.port if parts.port not in (None, 443 if parts.scheme.lower() == "https" else 80) else None
        host = parts.hostname.encode("idna").decode() + (f":{port}" if port else "")
        safe = "%/:?#[]@!$&'()*+,;=~-._|"
        return urlunsplit((parts.scheme.lower(), host, quote(parts.path or "/", safe), quote(parts.query, safe), quote(parts.fragment, safe)))
    except (ValueError, TypeError, AttributeError):
        return None


def portal_reader(base: str, timeout: float = 20) -> Callable[[str], Any]:
    parts = urlsplit(base)
    if parts.scheme != "https" and not (parts.scheme == "http" and parts.hostname in ("127.0.0.1", "::1", "localhost")):
        raise ValueError("Adres portalu musi zaczynać się od https:// (http tylko na tym samym komputerze).")
    opener = urllib.request.build_opener(*([urllib.request.ProxyHandler({})] if parts.scheme == "http" else []))

    def read(path: str) -> Any:
        """Treść odpowiedzi albo None, gdy portal odmawia tej jednej rzeczy (kod błędu). Brak odpowiedzi to PortalUnavailable."""
        try:
            with opener.open(urllib.request.Request(base.rstrip("/") + API + path, headers={"Accept": "application/json"}), timeout=timeout) as answer:
                raw = answer.read(MAX_BODY + 1)
            body = json.loads(raw) if len(raw) <= MAX_BODY else None
        except urllib.error.HTTPError as error:
            error.close()
            return None
        except (OSError, ValueError) as error:
            raise PortalUnavailable(f"portal nie odpowiada: {type(error).__name__}") from None
        if not isinstance(body, dict):
            raise PortalUnavailable("odpowiedź portalu nie jest listą ani wpisem")
        return body
    return read


def _all(read: Callable[[str], Any], path: str, most: int) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    offset: Any = 0
    while isinstance(offset, int) and len(found) < most:
        page = read(f"{path}?limit=50&offset={offset}")
        if page is None or not isinstance(page.get("items"), list):
            raise PortalUnavailable("portal nie podał spisu " + path)
        found += [item for item in page["items"] if isinstance(item, dict)]
        offset = page.get("next_offset") if page["items"] else None
    return found[:most]


def published(read: Callable[[str], Any], known: dict[str, Any], *, editions: int = EDITIONS, new: int = NEW_ARTICLES
              ) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, int]]:
    """(artykuły ze źródłami, odczytane na następny raz, liczby). `known`: {artykuł: [wersja, adresy]}."""
    articles, seen, count = [], {}, {"editions": 0, "articles": 0, "read": 0, "refused": 0, "later": 0}
    for edition in _all(read, "/editions", editions):
        name = f"{edition.get('issue_date')}/r{edition.get('revision')}"
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}/r[0-9]+", name) or not isinstance(edition.get("edition_id"), str):
            continue
        count["editions"] += 1
        for number, row in enumerate(_all(read, f"/editions/{quote(edition['edition_id'], '')}/articles", 200), 1):
            ident, version = row.get("article_id"), [row.get("revision"), row.get("updated_at"), row.get("link_url")]
            if not isinstance(ident, str):
                continue
            count["articles"] += 1
            if known.get(ident, [None])[0] != version:
                if count["read"] + count["refused"] >= new:
                    count["later"] += 1
                    continue
                answer = read("/articles/" + quote(ident, ""))
                item = answer.get("item") if answer else None
                if not isinstance(item, dict) or not isinstance(item.get("sources"), list):
                    count["refused"] += 1                        # portal nie pokazuje tego artykułu; następnym razem zapytamy znowu
                    continue
                count["read"] += 1
                seen[ident] = [version, sorted({a for s in item["sources"] if isinstance(s, dict) and (a := address(s.get("canonical_url")))})]
            else:
                seen[ident] = known[ident]
            articles.append({"edition_revision": name, "format": edition.get("format"), "number": number, "title": row.get("title"),
                             "link": row.get("link_url"), "sources": seen[ident][1]})
    return articles, seen, count


def relations(articles: Iterable[dict[str, Any]], records: Iterable[tuple[str, str]]) -> list[dict[str, Any]]:
    """Elementy gi-relations/1. `records`: (numer wpisu, adres dokumentu) całej bazy, bo tylko wtedy widać adresy wspólne."""
    articles, cited = list(articles), {}
    wanted = {url for article in articles for url in article["sources"]}
    for ident, url in records:
        if (key := address(url)) in wanted:
            cited.setdefault(key, []).append((ident, url))
    found = {}
    for article in articles:
        anchor = unquote(str(article["link"] or "").partition("#")[2])   # „page=4” (sam PDF) nie jest kluczem artykułu
        for key in article["sources"]:
            if len(cited.get(key, ())) != 1:
                continue
            ident, url = cited[key][0]
            link = {"gi_id": ident, "kind": "REPORTED_IN", "edition_revision": article["edition_revision"],
                    "article_id": f"a{article['number']:02}",     # kolejny artykuł w publicznym spisie wydania
                    "evidence_url": url, "basis": BASIS}
            if isinstance(article["title"], str) and article["title"].strip():
                link["article_title"] = article["title"].strip()[:500]
            if article["format"] in ("Ekspres", "Koneser"):
                link["format"] = article["format"]
            if re.fullmatch(r"[A-Za-z0-9_-]{1,100}", anchor):
                link["article_key"] = anchor
            if relation_problem(link) is None:
                found[(ident, link["edition_revision"], link["article_id"], link.get("format", ""))] = link
    return [found[key] for key in sorted(found)]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m gi_sources.press_relations", description="Powiązania wpisów GI z artykułami opublikowanych wydań.")
    parser.add_argument("--portal", required=True, help="adres portalu, np. http://127.0.0.1:8790")
    parser.add_argument("--data-dir", help="katalog z bazą GI (tylko odczyt)")
    parser.add_argument("--out", type=Path, required=True, help="plik z listą gi-relations/1")
    parser.add_argument("--cache", type=Path, help="odczytane artykuły, żeby następnym razem pytać tylko o zmienione")
    args = parser.parse_args(argv)
    args.out.unlink(missing_ok=True)
    known: Any = {}
    if args.cache:
        try:
            known = json.loads(args.cache.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass                                                 # brak albo uszkodzenie: czytamy od nowa
    known = {k: v for k, v in known.items() if isinstance(v, list) and len(v) == 2 and isinstance(v[1], list)} if isinstance(known, dict) else {}
    try:
        store = SourceStore(store_path(args.data_dir), readonly=True)
        try:
            articles, seen, count = published(portal_reader(args.portal), known)
            links = relations(articles, store.db.execute("SELECT canonical_id, document_url FROM records WHERE document_url IS NOT NULL"))
        finally:
            store.close()
    except (PortalUnavailable, StoreError, ValueError) as error:
        print(json.dumps({"status": "UNAVAILABLE", "reason": str(error)}, ensure_ascii=False), file=sys.stderr)
        return 1
    for path, value in ((args.cache, seen), (args.out, links)):
        if path:
            staged = path.with_name(path.name + ".nowy")
            staged.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
            staged.replace(path)
    print(json.dumps({"status": "WRITTEN", "relations": len(links), **count}), file=sys.stderr)
    for name in sorted({link["edition_revision"] for link in links}):
        print(name)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
