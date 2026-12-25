#!/usr/bin/env python3
"""Samokontrola jakości pakietu redakcyjnego GI po każdej dostawie — raport, nigdy bramka.

Te same kontrole, którymi odbiór ręczny (odbior_3bc v7.1) wykrył w pakietach 17–18 XII błędy generatora, poprawione
w gi-runner #22–#34: terminy po zamknięciu wydania i bez powtórzeń, jedna kropka w zdaniu szkicu, zdanie o głosowaniu,
potwierdzenia raz na źródło, Ekspres bez obwieszczeń niezmieniających prawa, korekta z tą samą wartością oznaczona
value_changed, sprawy bez powtórzonych pozycji, faktów i odsyłaczy, ważność sprawy jako suma różnych rekordów, aneks
danych z polskim zapisem liczb, jednostką zgodną z liczbą i krajem po polsku, „Źródła: Źródło:”, porównanie
z poprzednim pakietem (z niezależnym przeliczeniem, gdy jest jego oryginał) i reguła _https dla każdego odnośnika.

Reguły są liczone niezależnie od generatora; z gi_sources brany jest tylko słownik polskich nazw krajów i, do porównania,
funkcja _https kontraktu portalu. Wynik: jeden wiersz JSON `{"package_quality": …}` z liczbami znalezisk według kodu,
bez identyfikatorów, tytułów i adresów (log repozytorium jest publiczny), oraz ::warning:: na każdy kod. Kod wyjścia
zawsze 0: dostawa jest już zakończona, a zgłoszenie otwiera tools/gi_dispatcher_watch.py (PACKAGE_QUALITY).

Użycie: python tools/gi_package_quality.py --dir <katalog pakietu> [--previous <GI_PAKIET.json poprzedniego wydania>]
"""
from __future__ import annotations

import argparse
import collections
import json
import re
import sys
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
WARSAW = ZoneInfo("Europe/Warsaw")

PLAIN_NUMBER = re.compile(r"-?\d+(?:\.\d+)?")
# Jednostki-rzeczowniki policzalne: forma przy 1, 2–4 (bez 12–14), pozostałych liczbach całkowitych i przy ułamku.
COUNT_NOUNS = {"identyfikatory": ("identyfikator", "identyfikatory", "identyfikatorów", "identyfikatora"),
               "lata": ("rok", "lata", "lat", "roku"), "osób": ("osoba", "osoby", "osób", "osoby")}


def unit_form(raw: str, unit: str) -> str | None:
    forms = COUNT_NOUNS.get(unit)
    if forms is None or not PLAIN_NUMBER.fullmatch(raw):
        return None
    if "." in raw:
        return forms[3]
    n = abs(int(raw))
    return forms[0] if n == 1 else forms[1] if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14) else forms[2]


def https_ok(value) -> bool:
    """Niezależny odpowiednik _https z gi_sources/portal_contract_v2.py; main porównuje oba dla każdego odnośnika pakietu."""
    if not isinstance(value, str) or len(value) > 800 or any(ord(c) <= 32 or ord(c) == 127 for c in value) or "\\" in value:
        return False
    try:
        parts = urlsplit(value)
        _ = parts.port
    except ValueError:
        return False
    return parts.scheme == "https" and bool(parts.hostname) and not parts.username and not parts.password


def pl_number(raw: str) -> str:
    """Zapis liczby w zdaniu: więcej niż 2 cyfry po kropce → 2 miejsca, połówki od zera (decyzja właściciela 19 XII 2026);
    zero bez minusa. Liczone niezależnie od newsroom._pl_number: cyfry dodawane ręcznie zamiast decimal.quantize."""
    if not PLAIN_NUMBER.fullmatch(raw):
        return raw
    whole, _, fraction = raw.partition(".")
    if len(fraction) > 2:
        sign, digits = ("-", whole[1:]) if whole.startswith("-") else ("", whole)
        cents = int(digits + fraction[:2]) + (1 if fraction[2] >= "5" else 0)
        text = str(cents).rjust(3, "0")
        raw = ("" if cents == 0 else sign) + text[:-2] + "." + text[-2:]
    sign, digits = ("-", raw[1:]) if raw.startswith("-") else ("", raw)
    whole, _, fraction = digits.partition(".")
    if len(whole) > 4:
        whole = "\u00a0".join(whole[max(0, end - 3):end] for end in range(len(whole) % 3 or 3, len(whole) + 1, 3))
    return sign + whole + ("," + fraction if fraction else "")


def number_in(sentence: str, number: str, after: str = "") -> bool:
    """Cała liczba w zdaniu, nie jej fragment: „209,33” nie znajduje się w „209,3333”, „2,00 roku” nie w „12,00 roku”."""
    return re.search(r"(?<![-\d,\u00a0])" + re.escape(number + after) + (r"(?![\d,])" if not after else ""), sentence) is not None


def ahead_day(value) -> str:
    """Dzień terminu tak, jak porządkuje terminy generator (newsroom.classify: effective_from — dzień lokalny posiedzenia,
    w obrębie dnia canonical_id, nie godzina). Pakiet niesie tylko occurred_at: data bez godziny zostaje, chwila UTC
    (posiedzenie komisji ze startDateTime) to data w Europe/Warsaw — 00:30 21 XII to w occurred_at 20 XII 23:30Z."""
    text = str(value or "")
    if len(text) <= 10:
        return text
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text
    return (moment.astimezone(WARSAW) if moment.tzinfo else moment).date().isoformat()


def dupes(values) -> list:
    return [v for v, n in collections.Counter(values).items() if n > 1]


ISO2 = re.compile(r"[A-Z]{2}")


def expected_label(r: dict, pl: dict, with_geo: bool) -> str:
    """Etykieta zdania aneksu wg kontraktu #31: zamieniany tylko człon kraju (kod ISO albo — dla Banku Światowego —
    nazwa gospodarki); kod bez polskiej nazwy zostaje; przy powtórzonej nazwie kraj w nawiasie."""
    name, geo = r["name"], r.get("geo")
    country = pl.get(geo) if geo else None
    if country and " — " in name:
        head, _, tail = name.rpartition(" — ")
        if tail == geo or str(r.get("source_id") or "").startswith("worldbank-"):
            return f"{head} — {country}"
    if with_geo and geo:
        return f"{name} ({country or geo})"
    return name


OMITTED = re.compile(r"- … pominięto tu: (\d+) z (\d+) ")
EMPTY_ITEMS = {"- brak", "- brak nowych odczytów"}


def md_list(md: str, heading: str) -> list[str] | None:
    """Wiersze listy („- …”) zaraz pod nagłówkiem zaczynającym się od `heading`; None, gdy nagłówka nie ma."""
    lines = md.splitlines()
    start = next((i for i, line in enumerate(lines) if line.startswith(heading)), None)
    if start is None:
        return None
    items, i = [], start + 1
    while i < len(lines) and not lines[i].strip():
        i += 1
    while i < len(lines) and lines[i].startswith("- "):
        items.append(lines[i])
        i += 1
    return items


def md_list_findings(pkg: dict, md: str) -> list[dict]:
    """Lista w Markdownie krótsza niż w JSON bez podanej liczby pominiętych (gi-runner #47; 17 XII: 40 z 65 odczytów
    i 30 z 42 terminów bez słowa o reszcie)."""
    plan = pkg.get("edition_plan") or {}
    others = [i for i in plan.get("koneser_candidates", []) if i not in plan.get("ekspres_candidates", [])]
    out = []
    # Pasy „tylko aplikacja” i „wstrzymane” (20 XII, gen 2035: sprawa z Polski niewidoczna w MD): sekcja jest, gdy pas niepusty.
    lanes = (("## Poza kandydatami — tylko w aplikacji", len(plan.get("app_only", [])), "edition_plan.app_only"),
             ("## Wstrzymane do sprawdzenia", len(plan.get("held_for_check", [])), "edition_plan.held_for_check"))
    for heading, total, name in (("## Dane (aneks", len((pkg.get("statistics") or {}).get("releases", [])), "statistics.releases"),
                                 ("## Terminy w najbliższych dniach", len(pkg.get("dates_ahead", [])), "dates_ahead"),
                                 ("## Pozostali kandydaci do Konesera", len(others), "edition_plan.koneser_candidates")) + lanes:
        items = md_list(md, heading)
        if items is None:
            if total or (heading, total, name) not in lanes:
                out.append({"list": name, "total": total, "section": "missing"})
            continue
        notes = [OMITTED.match(item) for item in items if item.startswith("- … pominięto tu:")]
        listed = sum(1 for item in items if not item.startswith("- … pominięto tu:") and item not in EMPTY_ITEMS)
        omitted = sum(int(m.group(1)) for m in notes if m and int(m.group(2)) == total)
        if listed + omitted != total or len(notes) > 1 or (notes and not all(notes)):
            out.append({"list": name, "total": total, "listed": listed, "omitted_stated": omitted})
    return out


def check(pkg: dict, md: str, module_https=None, pl=None, previous=None) -> dict:
    """Niezależne przeliczenie niezmienników pakietu (kopia kontroli odbioru odbior_3bc v7.1, bez porównania z 17 XII)."""
    findings: dict[str, list] = collections.defaultdict(list)
    until = pkg["window"]["until"]

    # --- 3b: terminy
    ahead = pkg.get("dates_ahead", [])
    past = [a["canonical_id"] for a in ahead if not (a.get("occurred_at") or "") > until]
    days = [ahead_day(a.get("occurred_at")) for a in ahead]
    if past:
        findings["dates_ahead_not_after_until"] = past
    # Kolejność po dniu: tego samego dnia posiedzenia komisji stoją według canonical_id, więc godziny mogą nie rosnąć.
    if days != sorted(days):
        findings["dates_ahead_not_chronological"] = [i for i in range(1, len(days)) if days[i] < days[i - 1]]
    # v3 (18 XII): ten sam rekord jako dwa terminy (NOWY i POPRAWIONY w oknie) — gi-runner PR #26
    if dupes([a["canonical_id"] for a in ahead]):
        findings["dates_ahead_duplicate_record"] = dupes([a["canonical_id"] for a in ahead])
    # v3 (18 XII): zdanie szkicu z podwójną kropką („… 2026 r..”) — gi-runner PR #26
    double = [e["canonical_id"] for e in pkg.get("events", []) if (e.get("draft_sentence") or "").rstrip().endswith("..")
              and not (e.get("draft_sentence") or "").rstrip().endswith("...")]
    if double:
        findings["event_sentence_double_period"] = double
    # v5 (18 XII): zdanie o głosowaniu z kropką przed myślnikiem („… projektu. — za 419”) — gi-runner, gałąź
    # claude/gi-glosowanie-zdanie-20261218; potwierdzenia liczone raz na źródło (bez „źródło/źródła”)
    dash = [e["canonical_id"] for e in pkg.get("events", []) if re.search(r"[.!?…] — za \d", e.get("draft_sentence") or "")]
    if dash:
        findings["voting_sentence_period_before_dash"] = dash
    hedged = [e["canonical_id"] for e in pkg.get("events", []) if any("źródło/źródła" in r for r in e.get("importance_reasons") or [])]
    if hedged:
        findings["confirmation_reason_hedged_plural"] = hedged

    # v6 (18 XII): w Ekspresie dwa sprostowania błędu i tekst jednolity, a trzy ustawy poza nim (remis ważności +3
    # rozstrzygał numer pozycji); 13 z 416 „korekt danych” brzmiało „5.1 → 5.1” (zmiana samego oznaczenia) — gi-runner PR #29
    notice = re.compile(r"\bo\s+sprostowaniu\s+błęd|\bw\s+sprawie\s+ogłoszenia\s+jednolitego\s+tekstu\b", re.IGNORECASE)
    titles = {c["case_id"]: c.get("title") or "" for c in pkg.get("cases", [])}
    in_ekspres = [cid for cid in pkg.get("edition_plan", {}).get("ekspres_candidates", []) if notice.search(titles.get(cid, ""))]
    if in_ekspres:
        findings["ekspres_notice_without_new_law"] = in_ekspres
    unlabelled = ["%s@%s" % (r.get("series_id"), r.get("period")) for r in pkg.get("statistics", {}).get("revisions_not_news", [])
                  if r.get("before") == r.get("after") and "value_changed" not in r]
    if unlabelled:
        findings["revision_same_value_without_flag_info"] = unlabelled

    # --- 3b: sprawy
    # Ważność rekordu = najwyższa z jego wersji w oknie (NOWY i POPRAWIONY to jeden rekord), jak w newsroom.build_feed.
    best: dict[str, int] = {}
    for e in pkg.get("events", []):
        best[e["canonical_id"]] = max(best.get(e["canonical_id"], e["importance"]), e["importance"])
    importance_checked = 0
    for c in pkg.get("cases", []):
        cid = c["case_id"]
        for key, values in (("items", c.get("items", [])), ("facts", c["draft"].get("facts", [])), ("links", c["draft"].get("links", []))):
            if dupes(values):
                findings["case_duplicate_" + key].append(cid)
        n = c.get("why", {}).get("items_in_window")
        if n is not None and n != len(set(c.get("items", []))):
            findings["case_items_in_window_counts_versions"].append(cid)
        members = list(dict.fromkeys(c.get("items", [])))
        if members and all(m in best for m in members):
            importance_checked += 1
            expected = sum(best[m] for m in members)
            if c["importance"] != expected:
                findings["case_importance_not_sum_of_distinct_records"].append({"case": cid, "importance": c["importance"], "distinct_sum": expected})

    # --- 3b: aneks danych
    releases = pkg.get("statistics", {}).get("releases", [])
    names = collections.Counter(r["name"] for r in releases)
    for r in releases:
        sentence = r.get("draft_sentence", "")
        # Powtórzona nazwa w pakiecie = kraj obowiązkowy. Przy nazwie jedynej w pakiecie kraj w nawiasie jest dopuszczalny: generator liczy
        # powtórzenia przed odfiltrowaniem serii bez prawa projekcji (newsroom.build_feed, stat_names), więc bliźniacza seria mogła wypaść.
        if pl is None:      # do v6: etykiety surowe (sprzed #31)
            with_geo = f"{r['name']} ({r['geo']}):" if r.get("geo") else None
            allowed = [with_geo] if names[r["name"]] > 1 and with_geo else [f"{r['name']}:"] + ([with_geo] if with_geo else [])
        else:
            plain, paren = expected_label(r, pl, False) + ":", expected_label(r, pl, True) + ":"
            allowed = [paren] if names[r["name"]] > 1 and r.get("geo") else list(dict.fromkeys([plain, paren]))
        if not any(sentence.startswith(label) for label in allowed):
            findings["stat_sentence_label"].append({"series": r["series_id"], "expected_start": allowed[0]})
        if pl is not None:
            # v7: niezależnie od reguły — kod ISO z polską nazwą w etykiecie albo angielska nazwa gospodarki Banku Światowego
            label = sentence.split(": ", 1)[0]
            codes = re.findall(r"(?: — |\()([A-Z]{2})(?:\)|$)", label)
            geo = r.get("geo")
            wb_english = (str(r.get("source_id") or "").startswith("worldbank-") and geo in pl and " — " in r["name"]
                          and not label.endswith(" — " + pl[geo]) and not label.endswith(f"({pl[geo]})"))
            if [c for c in codes if c in pl] or wb_english:
                findings["stat_country_not_polish"].append({"series": r["series_id"], "label": label})
        for field in ("value", "previous_value"):
            raw = r.get(field)
            if raw is None:
                continue
            raw = str(raw)
            if not number_in(sentence, pl_number(raw)):
                findings["stat_sentence_not_polish_number"].append({"series": r["series_id"], "field": field})
        expected_unit = unit_form(str(r.get("value")), r.get("unit") or "")
        if expected_unit and not number_in(sentence, pl_number(str(r["value"])), f" {expected_unit} "):
            findings["stat_sentence_unit_not_agreeing"].append({"series": r["series_id"], "expected": f"{r['value']} {expected_unit}"})
    if pl is not None:
        for c in pkg.get("cases", []):
            if str(c.get("case_id", "")).startswith("gi-case:stat:"):
                for text in (c.get("title"), (c.get("draft") or {}).get("headline_suggestion")):
                    tail = str(text or "").rpartition(" — ")[2]
                    if tail in pl:
                        findings["stat_country_not_polish"].append({"case": c["case_id"], "label": text})
    if "Źródła: Źródło:" in md:
        findings["md_duplicated_source_prefix"].append(md.count("Źródła: Źródło:"))
    # v8 (19 XII): listy w Markdownie obcinane po cichu — każde pominięcie ma być podane z liczbą (gi-runner #47)
    for problem in md_list_findings(pkg, md):
        findings["md_list_incomplete_without_note"].append(problem)

    # --- V51 INT-002: stan praw wydania w JSON zgodny z przypięciem katalogu i podany redakcji w Markdownie
    rights = pkg.get("rights_catalog_status")
    if rights is not None:
        status = rights.get("status") if isinstance(rights, dict) else None
        pin = pkg.get("source_rights_catalog")
        if status not in ("PINNED", "MISSING_PIN", "OUT_OF_APPROVED_RANGE"):
            findings["rights_status_unknown"].append(repr(status))
        else:
            if (status == "PINNED") != (pin is not None) or (pin is not None and rights.get("catalog") != pin):
                findings["rights_status_disagrees_with_pin"].append(status)
            if rights.get("public_use") != "HOLD" or rights.get("public_grants") != 0:
                findings["rights_status_claims_public_use"].append(status)
            if f"- Stan: **{status}** — {rights.get('note')}" not in md:
                findings["rights_status_missing_in_md"].append(status)

    # --- Wydanie niepełne: źródła, którym katalog praw odebrał profil, nie są w pakiecie. Przyczyna jest w katalogu, nie w generatorze.
    if outside := pkg.get("excluded", {}).get("sources_without_production_profile"):
        findings["sources_without_production_profile"] = outside

    # --- R39: rejestr praw źródeł — każdy alarm (poza informacyjnymi) podany redakcji w Markdownie
    ledger = pkg.get("source_rights_ledger")
    if ledger is not None:
        from gi_editorial_handoff import ledger_alert_line, ledger_knowledge_line

        for alert in ledger.get("alerts", []):
            if alert.get("level") != "info" and ledger_alert_line(alert) not in md:
                findings["rights_ledger_alert_missing_in_md"].append(alert.get("code"))
        knowledge = ledger_knowledge_line(ledger)       # GI-I04: chwila wiedzy (i rekonstrukcja) jawnie w Markdownie
        if knowledge is not None and knowledge not in md:
            findings["rights_ledger_knowledge_missing_in_md"].append(ledger.get("knowledge"))

    # --- v7: porównanie z poprzednim pakietem (gi-runner #32)
    comparison = None
    if previous is not None or pl is not None:
        ch = pkg.get("changes_vs_previous")
        cases = pkg.get("cases", [])
        if not isinstance(ch, dict):
            findings["changes_vs_previous_missing"].append(repr(ch))
        elif not ch.get("previous_date"):
            findings["changes_vs_previous_unavailable"].append(ch.get("note"))
            # gi-runner #34: brak porównania podany redakcji w Markdownie z powodem
            if not ch.get("note") or f"- Porównanie niedostępne: {ch['note']}." not in md:
                findings["changes_vs_previous_missing_reason_in_md"].append(ch.get("note"))
        else:
            comparison = {k: ch.get(k) for k in ("previous_date", "new_cases", "continuing_cases", "ended_cases")}
            if not ch["previous_date"] < str(pkg.get("edition_date")):
                findings["changes_vs_previous_not_earlier"].append(ch["previous_date"])
            if "ended_top" in ch:
                findings["changes_vs_previous_carries_previous_titles"].append(len(ch["ended_top"]))
            if ch.get("new_cases", 0) + ch.get("continuing_cases", 0) != len({c["case_id"] for c in cases}):
                findings["changes_vs_previous_counts_disagree"].append(comparison)
            if f"## Zmiany względem poprzedniego pakietu ({ch['previous_date']})" not in md:
                findings["changes_vs_previous_section_missing_in_md"].append(ch["previous_date"])
            if previous is not None:
                cur = {c["case_id"]: c for c in cases}
                old = {c["case_id"]: c for c in previous.get("cases", [])}
                geo = lambda cs: {g for c in cs.values() for g in c.get("geo") or []}  # noqa: E731
                topics = lambda cs: {c.get("topic") for c in cs.values() if c.get("topic")}  # noqa: E731
                expected = {"previous_date": previous.get("edition_date"), "new_cases": len(set(cur) - set(old)),
                            "continuing_cases": len(set(cur) & set(old)), "ended_cases": len(set(old) - set(cur)),
                            "countries_gone": sorted(geo(old) - geo(cur)), "countries_new": sorted(geo(cur) - geo(old)),
                            "topics_gone": sorted(topics(old) - topics(cur))}
                differs = {k: {"pakiet": ch.get(k), "przeliczone": v} for k, v in expected.items() if ch.get(k) != v}
                if differs:
                    findings["changes_vs_previous_differs_from_previous_original"].append(differs)
                comparison["verified_against_previous_original"] = not differs

    # --- 3c: odnośniki
    links = []
    for c in pkg.get("cases", []):
        links += [("cases.draft.links", c["case_id"], u) for u in c["draft"].get("links", [])]
    links += [("events.official_url", e["canonical_id"], e.get("official_url")) for e in pkg.get("events", [])]
    links += [("dates_ahead.official_url", a["canonical_id"], a.get("official_url")) for a in ahead]
    for r in releases:
        links.append(("statistics.official_url", r["series_id"], r.get("official_url")))
        if r.get("human_url") is not None:
            links.append(("statistics.human_url", r["series_id"], r.get("human_url")))
    bad = [{"field": f, "id": i, "url": u if isinstance(u, str) else repr(u)} for f, i, u in links if not https_ok(u)]
    if bad:
        findings["links_failing_https_rule"] = bad
    module_disagrees = []
    if module_https is not None:
        module_disagrees = [u for _, _, u in links if bool(module_https(u)) != https_ok(u)]
        if module_disagrees:
            findings["https_rule_differs_from_module"] = module_disagrees[:20]
    longest = max((len(u) for _, _, u in links if isinstance(u, str)), default=0)

    return {
        "status": "PASS" if not findings else "FINDINGS",
        "edition_date": pkg.get("edition_date"),
        "window_until": until,
        "gi_generation": pkg.get("delivery_snapshot", {}).get("gi_generation"),
        "sizes": {"cases": len(pkg.get("cases", [])), "events": len(pkg.get("events", [])), "dates_ahead": len(ahead),
                  "stat_releases": len(releases), "cases_importance_checked": importance_checked},
        "links": {"total": len(links), "failing": len(bad), "longest": longest, "checked_against_module": module_https is not None},
        "countries_checked": pl is not None,
        "comparison": comparison,
        "findings": {k: (v if len(v) <= 50 else v[:50] + [f"... +{len(v) - 50}"]) for k, v in findings.items()},
        "finding_counts": {k: len(v) for k, v in findings.items()},
    }


def report(result: dict) -> dict:
    """Publiczny skrót: liczby i kody, bez identyfikatorów spraw, tytułów i adresów."""
    return {"edition_date": result.get("edition_date"), "gi_generation": result.get("gi_generation"), "status": result["status"],
            "finding_counts": result["finding_counts"], "sizes": result["sizes"],
            "links": {"total": result["links"]["total"], "failing": result["links"]["failing"],
                      "checked_against_module": result["links"]["checked_against_module"]},
            "countries_checked": result["countries_checked"],
            "comparison_verified": (result.get("comparison") or {}).get("verified_against_previous_original")}


def main(argv=None, out=None) -> int:
    out = out or sys.stdout
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dir", required=True, type=Path)
    ap.add_argument("--previous", type=Path, help="GI_PAKIET.json poprzedniego wydania; brak pliku = bez przeliczenia")
    args = ap.parse_args(argv)
    try:
        sys.path.insert(0, str(ROOT))
        from gi_sources.country_names import PL
        from gi_sources.portal_contract_v2 import _https
        pkg = json.loads((args.dir / "GI_PAKIET.json").read_text(encoding="utf-8"))
        md = (args.dir / "GI_PAKIET.md").read_text(encoding="utf-8")
        previous = None
        if args.previous is not None and args.previous.is_file() and args.previous.stat().st_size:
            previous = json.loads(args.previous.read_text(encoding="utf-8"))
        summary = report(check(pkg, md, _https, dict(PL), previous))
    except Exception as error:  # noqa: BLE001 — raport nigdy nie zmienia wyniku dostawy
        print(json.dumps({"package_quality": {"error": type(error).__name__}}), file=out)
        print(f"::warning::Samokontrola pakietu nie wykonała sprawdzenia: {type(error).__name__}", file=out)
        return 0
    print(json.dumps({"package_quality": summary}, ensure_ascii=False), file=out)
    for code, count in sorted(summary["finding_counts"].items()):
        print(f"::warning::Jakość pakietu {summary['edition_date']}: {code} × {count}", file=out)
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")      # zachodnia strona kodowa Windows nie ma polskich liter
    sys.exit(main())
