"""Pakiet GI → proces redakcyjny (gi-editorial-handoff/1): zwięzła, publicznie dozwolona projekcja planu GI
dla redakcji Świata Dzisiaj — właściciel razem z Claude (czat „gazety” w Claude). Automatyzacje zewnętrzne (np. ChatGPT) mogą
czytać pakiet tylko jako dodatkowe źródło; redakcja od nich nie zależy.

  python tools/gi_editorial_handoff.py --date 2026-11-25 [--source-dir DIR] [--local-dir DIR] [--drive-dir DIR] [--allow-preview]

* Wejście: newsroom_<data>.json (gi-newsroom-feed/1) i EDITION_STATUS.json z private-local/editions/<data>/ (zadanie 20:46).
* Filtr praw: tylko źródła, których adapter GI ma public_projection == ALLOW (prawa z kodu pracy ciągłej, nie z treści pliku);
  sprawa z choćby jednym elementem bez prawa jest pomijana w całości (liczona w `excluded`). Bez surowych `payload`, bez ścieżek lokalnych.
* Pakiet (stałe nazwy; data w nazwie folderu i w treści): GI_PAKIET.json, GI_PAKIET.md, MANIFEST.json (SHA-256 plików, zapisywany na końcu — konsument czyta MANIFEST).
* Dostarczenie: zawsze lokalnie (--local-dir, domyślnie private-local/editorial-handoff/<data>); na Drive (--drive-dir/<data> oraz
  --drive-dir/NAJNOWSZY) wyłącznie po cutoffie (status GI_PACKAGE_READY). Podgląd sprzed cutoffu nigdy nie opuszcza komputera.
  Zapis atomowy (plik tymczasowy → os.replace). Nic nie jest usuwane. To nie jest wydanie: approval_required=true, published=false.
* R42 (ED-D02–05, port z portalu): wcześniej zapieczętowana data zachowuje swoje bajty po ponowieniu; inna treść tej daty = odmowa (3);
  wejście sprawdzane przed pierwszym zapisem (data, zamknięte okno, cutoff = koniec okna; REFUSED_INVALID_INPUT, 2); NAJNOWSZY nie cofa się;
  stan materiału GI (GI_PACKAGE_READY) i ręczna budowa gazety (edition_build.status) to osobne pola.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GI_CODE = ROOT / "private-local" / "gi-continuous-20261125" / "code"
from edition_standard import STANDARD, coverage_seed

CONTRACT = "gi-editorial-handoff/1"
SEALED_STATUSES = {"GI_PACKAGE_READY", "EDITION_READY_HOLD", "PLAN_READY_HOLD_BUILD_FAILED"}   # the last two: sealed before R42
PACKAGE_NAMES = {"GI_PAKIET.json", "GI_PAKIET.md"}
MATERIAL_READY = "GI_PACKAGE_READY"
# ED-D05: before R42 a manual newspaper build overwrote the GI material status. Those files are still read: material ready + build outcome.
LEGACY_BUILD_STATUS = {"EDITION_READY_HOLD": "BUILT_HOLD", "PLAN_READY_HOLD_BUILD_FAILED": "BUILD_FAILED"}
BUILD_STATES = {"NOT_REQUESTED", "BUILT_HOLD", "BUILD_FAILED"}
EVENT_KEYS = ("canonical_id", "title", "record_type", "event_kind", "topic", "geo", "importance", "occurred_at", "published_at", "detected_at",
              "official_url", "source", "source_id", "status", "change_kind", "draft_sentence", "importance_reasons")
STAT_KEYS = ("series_id", "name", "geo", "unit", "period", "value", "status_flag", "previous_period", "previous_value", "official_url",
             "human_url", "source", "source_id", "draft_sentence", "headline", "before", "after",
             "status_before", "status_after", "value_changed", "revisions_count")   # V51 GI-059: ile rewizji ma seria w oknie
AHEAD_KEYS = ("canonical_id", "title", "record_type", "occurred_at", "published_at", "official_url", "source_id", "status", "date_note")
RULES = [
    "Pakiet jest wejściem dla redakcji, nie wydaniem. Plan i szkice wymagają zatwierdzenia; niezatwierdzone wydanie pozostaje prywatne (HOLD).",
    "Wiadomością dnia może być tylko zdarzenie z okna wydania (EVENT/EVENT_UPDATE) albo nowy odczyt statystyki z nagłówkiem.",
    "Korekta danych historycznych, uzupełnienie starszych okresów i pierwszy import NIE są wiadomościami dnia (najwyżej aneks danych).",
    "Każdy fakt podawać z atrybucją źródła (pole `source`) i odsyłaczem do strony oficjalnej (`official_url`).",
    "Źródła bez prawa publicznej projekcji (np. NBP, IMF) są wyłączone z pakietu; nie uzupełniać ich z innych miejsc bez zgody właściciela.",
    "Zdarzenia po cutoffie należą do następnego wydania.",
    "Pakiet GI nie zastępuje gazety ani pełnego researchu: ważne wydarzenia spoza GI redakcja znajduje i weryfikuje niezależnie.",
]
_LOCAL_PATH = re.compile(r"[A-Za-z]:\\|/Users/|\\Users\\")
README = """# Pakiet GI dla redakcji Świata Dzisiaj (gi-editorial-handoff/1)

Codziennie ok. 20:46 (po cutoffie 20:45 Europe/Warsaw) komputer właściciela zapisuje tu pakiet GI:
`<RRRR-MM-DD>/` oraz kopię `NAJNOWSZY/`. Każdy folder: `GI_PAKIET.md` (do czytania), `GI_PAKIET.json` (pełne dane), `MANIFEST.json`.

Jak korzystać (redakcja: właściciel + Claude, czat „gazety”; automatyzacje zewnętrzne tylko jako dodatkowe źródło):
1. Otwórz `NAJNOWSZY/MANIFEST.json`. Użyj pakietu tylko, gdy `edition_date` = dzisiejsza data, a `edition_status` = `GI_PACKAGE_READY`.
   W przeciwnym razie pakietu dziś nie ma — redakcja pracuje na pełnym researchu i zaznacza brak danych GI.
2. Czytaj `GI_PAKIET.md`; szczegóły i odsyłacze w `GI_PAKIET.json` (`cases`, `events`, `statistics`, `dates_ahead`).
3. Przestrzegaj sekcji „Zasady” w pakiecie: plan wymaga zatwierdzenia, korekty danych historycznych nie są wiadomościami dnia,
   każdy fakt z atrybucją i odsyłaczem do źródła oficjalnego.

Pakiet to wejście dla redakcji, nie wydanie. Zawiera wyłącznie źródła z prawem publicznej projekcji (bez NBP i IMF) i dane publiczne.
"""


def split_status(status: dict) -> tuple[str | None, str]:
    """ED-D05: (GI material status, private newspaper build) — two separate facts read the same way by the tool, the verifier and
    the central status. The build never changes the material status and never the publication decision (HOLD)."""
    raw = status.get("status")
    build = status.get("edition_build")
    build = build.get("status") if isinstance(build, dict) else None
    if raw in LEGACY_BUILD_STATUS:
        return MATERIAL_READY, build if build in BUILD_STATES else LEGACY_BUILD_STATUS[raw]
    return raw, build if build in BUILD_STATES else "NOT_REQUESTED"


def _instant(text):
    value = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    if value.tzinfo is None:
        raise ValueError("naive time")
    return value.astimezone(timezone.utc)


def input_problem(feed: dict, status: dict, day: str, ready: bool) -> str | None:
    """ED-D04: the checks of the scheduled path (edition_cutoff) repeated at the entry of the standalone tool, before the first write.
    A mismatch leaves every folder and the last receipt untouched. A preview (not ready) is only checked for its date: it stays local."""
    if feed.get("edition_date") != day:
        return "feed_date_mismatch"
    if status.get("edition_date") not in (None, day):
        return "status_date_mismatch"
    if not ready:
        return None
    window = feed.get("window")
    if feed.get("plan_status") != "CUTOFF_REACHED":
        return "feed_plan_not_closed"
    try:
        since, until = _instant(window["since"]), _instant(window["until"])
        effective = _instant(window.get("effective_until", window["until"]))
        cutoff = _instant(status["cutoff"])
    except (KeyError, TypeError, ValueError):
        return "feed_window_invalid"
    if not since < until or effective != until:
        return "feed_window_invalid"
    from zoneinfo import ZoneInfo
    if cutoff != until or cutoff.astimezone(ZoneInfo("Europe/Warsaw")).date().isoformat() != day:
        return "feed_window_cutoff_mismatch"
    # Older statuses have no plan. When a plan is present both boundaries are required.
    if "window" in status:
        planned = status["window"]
        try:
            bounds = _instant(planned["since_utc"]), _instant(planned["until_utc"])
        except (KeyError, TypeError, ValueError, OverflowError):
            return "feed_window_invalid"
        if bounds != (since, until):
            return "feed_window_mismatch"
    return None


def public_rights() -> dict[str, dict]:
    """source_id -> {public: bool, attribution} from the adapters of the continuous-run code (single source of truth)."""
    sys.path.insert(0, str(GI_CODE))
    try:
        from gi_sources.registry import build_adapters
        return {sid: {"public": a.rights.public_projection == "ALLOW", "attribution": a.rights.attribution} for sid, a in build_adapters().items()}
    finally:
        sys.path.remove(str(GI_CODE))


def source_gaps(at_text: str | None) -> list[dict] | None:
    """Scheduled GI sources that were not fresh (or were in backoff) at the cutoff — places where GI may have missed news.
    GI-I14: the whole configured population (an adapter without a state row was never read, so it is a gap too; a source
    switched off is not scheduled) and the state AT the cutoff (SourceStore.source_states_at: a failure or a recovery after
    the cutoff does not change it), as in Build-CloudGiPackage. Read-only from the continuous-run store; None when the store
    cannot be read (never guessed)."""
    from contextlib import closing
    store = GI_CODE.parent / "data" / "gi_sources.sqlite3"
    if not store.exists() or not at_text:
        return None
    sys.path.insert(0, str(GI_CODE))
    try:
        from gi_sources.registry import build_adapters
        from gi_sources.runner import freshness_limit
        from gi_sources.store import SourceStore
        adapters = build_adapters()
    finally:
        sys.path.remove(str(GI_CODE))
    # finished_at is stored as UTC seconds. SQLite compares these stamps as text.
    at = _instant(at_text)
    at_text = at.isoformat(timespec="seconds").replace("+00:00", "Z")
    with closing(SourceStore(store, readonly=True)) as source_store:
        states = {state["source_id"]: state for state in source_store.source_states_at(at_text)}
    gaps = []
    for sid, adapter in sorted(adapters.items()):
        state = states.get(sid) or {}
        if state and not state["enabled"]:
            continue
        # V51 GI-068: jak Build-CloudGiPackage.is_source_gap — dowodem świeżości jest ostatni PEŁNY sukces (OK/OK_NO_CHANGE)
        # do chwili cutoffu; PARTIAL i porażka w chwili cutoffu są luką, nawet gdy częściowe dane są świeże.
        last_ok, status, backoff = state.get("last_full_success_at"), state.get("last_status"), state.get("backoff_until")
        age = (at - datetime.fromisoformat(last_ok.replace("Z", "+00:00"))).total_seconds() if last_ok else None
        in_backoff = bool(backoff) and datetime.fromisoformat(backoff.replace("Z", "+00:00")) > at
        if age is None or age > freshness_limit(state, adapter) or in_backoff or status == "PARTIAL" \
                or str(status or "").startswith("FAILED"):
            gaps.append({"source_id": sid, "title": adapter.title, "last_success_at": last_ok, "last_status": status,
                         **({"error_code": state["error_code"]} if "error_code" in state else {}),
                         "in_backoff": in_backoff, **({"state_missing": True} if sid not in states else {})})
    return gaps


# Markdown pokazuje początek długich list; pominięcie zawsze podane z liczbą (forma niezależna od liczebnika).
MD_RELEASES, MD_DATES_AHEAD, MD_KONESER = 40, 30, 80


def omitted_line(total: int, shown: int, where: str) -> list[str]:
    """'- … pominięto tu: 25 z 65 (pełna lista w GI_PAKIET.json: statistics.releases)' albo nic, gdy lista jest cała."""
    return [f"- … pominięto tu: {total - shown} z {total} (pełna lista w GI_PAKIET.json: {where})"] if total > shown else []


WITHHELD_DETAILS = {   # GI-I11: powód, dla którego szczegóły źródła są w pakiecie tylko liczbami (gi_sources.incomplete.for_package)
    "CODE_RIGHTS": "źródło bez prawa publicznej projekcji",
    "RIGHTS_LEDGER": "źródło wstrzymane w tej dostawie przez rejestr praw",
    "CATALOG_STAGE": "źródło bez profilu PRODUCTION w przypiętym katalogu praw",
}


def unrecovered_lines(pkg: dict) -> list[str]:
    """Sekcja Markdown: szczegóły porzucone po ponowieniach w oknie i nadal odłożone (gi_sources.incomplete).
    Brak klucza (pakiet lokalny, starszy generator) = brak sekcji; None = stan nieznany, podany wprost."""
    if "unrecovered_details" not in pkg:
        return []
    details = pkg["unrecovered_details"]
    if details is None:
        return ["## Szczegóły niepobrane mimo ponowień", "",
                "- Stan nieznany (błąd odczytu: %s) — braki po awariach źródeł sprawdzić w aplikacji GI." % pkg.get("unrecovered_details_error", "?"), ""]
    if not details:
        return []
    lines = ["## Szczegóły niepobrane mimo ponowień (uzupełnić researchem)", ""]
    for entry in details:
        parts = []
        if entry.get("withheld"):
            parts.append("porzucone w oknie: %d; odłożone, czekają na ponowienie: %d (bez identyfikatorów: %s)"
                         % (entry["given_up_total"], entry["deferred_total"],
                            WITHHELD_DETAILS.get(entry.get("withheld_reason"), WITHHELD_DETAILS["CODE_RIGHTS"])))
            lines.append("- %s (`%s`): %s" % (entry.get("title") or entry["source_id"], entry["source_id"], "; ".join(parts)))
            continue
        if entry["given_up_total"]:
            shown = ", ".join("%s (%s)" % (item["where"], item["reason"]) for item in entry["given_up"])
            more = entry["given_up_total"] - len(entry["given_up"])
            parts.append("porzucone w oknie: %d — %s%s" % (entry["given_up_total"], shown, " (pominięto tu: %d)" % more if more > 0 else ""))
        if entry["deferred_total"]:
            shown = ", ".join("%s (%s, próba %s)" % (item["id"], item["reason"], item["attempts"]) for item in entry["deferred"])
            more = entry["deferred_total"] - len(entry["deferred"])
            parts.append("odłożone, czekają na ponowienie: %d — %s%s" % (entry["deferred_total"], shown, " (pominięto tu: %d)" % more if more > 0 else ""))
        lines.append("- %s (`%s`): %s" % (entry.get("title") or entry["source_id"], entry["source_id"], "; ".join(parts)))
    return lines + [""]


LEDGER_CLASSES = (("collection", "zbieranie"), ("private_use", "prywatne użycie"), ("editorial", "opracowanie redakcyjne"),
                  ("public", "publikacja publiczna"))


def ledger_alert_line(alert: dict) -> str:
    """Jeden wiersz alarmu rejestru praw (ten sam tekst sprawdza samokontrola pakietu)."""
    where = alert["source_id"] + ("/" + alert["use"] if alert.get("use") else "")
    detail = {"EXPIRING": lambda a: "zgoda wygasa %s (za %d dni)" % (a["valid_until"], a["days_left"]),
              "EXPIRED": lambda a: "zgoda wygasła %s — to użycie zablokowane" % a["valid_until"],
              "TERMS_CHANGED": lambda a: "zmienione warunki źródła — użycie zablokowane do ponownej decyzji",
              "TERMS_CHANGED_REVIEW": lambda a: "zmienione warunki źródła — do przeglądu",
              "TERMS_EVIDENCE_MISSING": lambda a: "warunki bez dowodu (brak sumy) — publikacja niemożliwa do czasu uzupełnienia",
              "LICENSE_EXPIRING": lambda a: "zweryfikowana licencja terminowa wygasa %s (za %d dni)" % (a["valid_until"], a["days_left"]),
              "LICENSE_EXPIRED": lambda a: "zweryfikowana licencja terminowa wygasła %s — zgody oparte na niej nie obowiązują" % a["valid_until"],
              }.get(alert["code"], lambda a: "alarm rejestru praw %s" % a["code"])(alert)   # nowy kod nie wywraca dostawy
    return "- %s `%s`: %s." % (alert["level"].upper(), where, detail)


def ledger_knowledge_line(ledger: dict) -> str | None:
    """GI-I04: chwila wiedzy rejestru praw (ten sam tekst sprawdza samokontrola). Pakiety sprzed R42 nie mają tych pól."""
    if "knowledge" not in ledger:
        return None
    counts = "zdarzeń znanych %d z %d" % (ledger["events_known"], ledger["events"])
    if ledger["knowledge"] == "AT_EDITION_CLOSE":
        return ("- Wiedza rejestru: stan na zamknięcie wydania %s UTC (%s; zapisane później: %d — nie zmieniają tego stanu)."
                % (ledger["known_as_of"], counts, ledger["events"] - ledger["events_known"]))
    if ledger["knowledge"] == "LATER_RECONSTRUCTION":
        return ("- UWAGA — rekonstrukcja z wiedzą późniejszą niż zamknięcie wydania (%s UTC): stan rejestru na %s UTC (%s)."
                % (ledger["edition_close"], ledger["known_as_of"], counts))
    return ("- Wiedza rejestru: stan sprzed zamknięcia wydania (%s UTC): na %s UTC (%s)."
            % (ledger["edition_close"], ledger["known_as_of"], counts))


def ledger_lines(ledger: dict | None) -> list[str]:
    """Rejestr praw źródeł (sd-source-rights-ledger/1): klasy użycia dla źródeł pakietu i alarmy wygasania."""
    if not ledger:
        return []
    total = len(ledger["sources"])
    lines = ["## Rejestr praw źródeł", "",
             "- Rejestr %s: zdarzeń %d, sha256 %s…, stan na %s." % (ledger["schema"], ledger["events"], ledger["sha256_read"][:12],
                                                                   ledger["edition_date"]),
             "- Źródła pakietu z pełną zgodą: " + ", ".join("%s %d/%d" % (label, ledger["allowed_sources"][name], total)
                                                          for name, label in LEDGER_CLASSES) + "."]
    knowledge = ledger_knowledge_line(ledger)
    if knowledge:
        lines.append(knowledge)
    if ledger.get("withheld_sources"):
        lines.append("- Wstrzymane w tej dostawie (brak zgody na zbieranie lub prywatne użycie): %s." % ", ".join(ledger["withheld_sources"]))
    if ledger.get("withheld_after_close"):
        lines.append("- W tym wstrzymane wyłącznie na podstawie wiedzy późniejszej niż zamknięcie wydania (rekonstrukcja, "
                     "np. odwołanie): %s." % ", ".join(ledger["withheld_after_close"]))
    shown = [a for a in ledger["alerts"] if a["level"] != "info"]
    lines += [ledger_alert_line(a) for a in shown]
    unverified = sum(1 for a in ledger["alerts"] if a["code"] == "UNVERIFIED_TERMS")
    if unverified:
        lines.append("- Warunki niezweryfikowane (stan z katalogu, bez terminu): źródeł %d." % unverified)
    if not shown:
        lines.append("- Brak wygasających i wygasłych zgód w horyzoncie %d dni." % ledger["horizon_days"])
    return lines + [""]


def pick(item: dict, keys) -> dict:
    return {k: item[k] for k in keys if k in item and item[k] is not None}


def build(feed: dict, rights: dict[str, dict], production: set[str] | None = None) -> dict:
    """production: źródła z profilem PRODUCTION w przypiętym katalogu praw (None = bez katalogu). Rekordy źródeł spoza niego
    są wyłączane i liczone, a pieczęć (gi_source_rights.seal) sprawdza wynik jeszcze raz."""
    def allowed(sid):                   # unknown source = not allowed
        return bool(rights.get(sid, {}).get("public")) and (production is None or sid in production)

    events = {e["canonical_id"]: e for e in feed["events"]}
    releases = feed["statistics"]["releases"]
    stats_by_id = {s["series_id"]: s for s in releases}
    excluded = {"events_without_rights": 0, "cases_with_restricted_items": 0, "statistics_without_rights": 0, "dates_ahead_without_rights": 0}
    kept_events = []
    for e in feed["events"]:
        if allowed(e["source_id"]) and e["verification"]["status"] != "BLOCKED_RIGHTS":
            kept_events.append({**pick(e, EVENT_KEYS), "verification": e["verification"]["status"]})
        else:
            excluded["events_without_rights"] += 1

    def giver(case, key):               # źródło z prawem, od którego pakiet zna ten rekord
        return next((sid for sid in case["_record_sources"].get(key) or () if allowed(sid)), None)

    context_sources, anchors_outside = set(), set()
    kept_cases = []
    for c in feed["cases"]:
        members = [events.get(i) or stats_by_id.get(i) for i in c["items"]]
        # GI-I07: the anchor of a case (its identifier and title) follows the same rule as its items
        if c["verification"] == "BLOCKED_RIGHTS" or any(m is None or not allowed(m["source_id"]) for m in members) \
                or c.get("anchor_public") is False:
            excluded["cases_with_restricted_items"] += 1
            continue
        sources = c.get("_record_sources")
        if sources is not None and c.get("anchor") in sources:
            anchor_source = giver(c, c["anchor"])
            if anchor_source is None:
                anchors_outside.update(sources[c["anchor"]] or ())
                excluded["cases_with_restricted_items"] += 1
                continue
            context_sources.add(anchor_source)
        kept = pick(c, ("case_id", "title", "topic", "geo", "importance", "why", "related_earlier", "related_withheld", "verification",
                        "items", "linked_records", "linked_withheld", "draft"))
        if "related_earlier" in kept:   # history: only records of sources this package may carry (rights of the package, not of the feed)
            shown = [r for r in kept["related_earlier"] if allowed(r.get("source_id"))]
            kept["related_withheld"] = kept.get("related_withheld", 0) + len(kept["related_earlier"]) - len(shown)
            kept["related_earlier"] = shown
            context_sources.update(r["source_id"] for r in shown)
        if sources is not None and kept.get("linked_records"):
            links = []
            for key in kept["linked_records"]:
                if sid := giver(c, key):
                    links.append(key)
                    context_sources.add(sid)
            kept["linked_withheld"] = kept.get("linked_withheld", 0) + len(kept["linked_records"]) - len(links)
            kept["linked_records"] = links
        kept_cases.append(kept)
    kept_ids = {c["case_id"] for c in kept_cases}
    plan = feed["edition_plan"]

    def stats(rows):
        out = []
        for s in rows:
            if allowed(s["source_id"]):
                out.append({**pick(s, STAT_KEYS), **({"verification": s["verification"]["status"]} if "verification" in s else {})})
            else:
                excluded["statistics_without_rights"] += 1
        return out
    ahead = []
    for a in feed["dates_ahead"]:
        if allowed(a["source_id"]):
            ahead.append(pick(a, AHEAD_KEYS))
        else:
            excluded["dates_ahead_without_rights"] += 1
    revisions = feed["statistics"]["revisions_not_news"]
    if production is not None:
        excluded["revisions_without_production_profile"] = sum(1 for s in revisions if s["source_id"] not in production)
        revisions = [s for s in revisions if s["source_id"] in production]
        # Pominięte źródło ma nazwę: sama liczba nie mówi redakcji, czego dziś brakuje ani że katalog praw może być nieaktualny.
        rows = (*feed["events"], *releases, *feed["dates_ahead"], *feed["statistics"]["revisions_not_news"])
        if outside := sorted({sid for sid in ({r["source_id"] for r in rows} | anchors_outside) - production if rights.get(sid, {}).get("public")}):
            excluded["sources_without_production_profile"] = outside
    kept_revisions = stats(revisions)
    used_sources = sorted(context_sources | {e["source_id"] for e in kept_events} | {s["source_id"] for s in releases if allowed(s["source_id"])}
                          | {s["source_id"] for s in kept_revisions} | {a["source_id"] for a in ahead})
    return {
        "contract": CONTRACT, "role": "Wejście GI dla redakcji Świata Dzisiaj (właściciel + Claude, czat „gazety”; cutoff 20:45 Europe/Warsaw). Nie jest wydaniem ani pełnym researchem.",
        "edition_date": feed["edition_date"], "feed_generated_at": feed["generated_at"], "window": feed["window"], "plan_status": feed["plan_status"],
        "approval": {"required": True, "approved": False, "published": False, "by": "redakcja/właściciel"},
        "rules": RULES,
        "edition_plan": {"ekspres_candidates": [i for i in plan["ekspres_candidates"] if i in kept_ids],
                         "koneser_candidates": [i for i in plan["koneser_candidates"] if i in kept_ids],
                         "app_only": [i for i in plan["app_only"] if i in kept_ids],
                         "held_for_check": [h for h in plan["held_for_check"] if h["case_id"] in kept_ids]},
        "production_standard": STANDARD,
        "research_coverage_seed": coverage_seed(),
        "research_coverage_note": "Siatka startowa redakcji. Rekordy GI zawierają daty z dostawcy i wykrycie przez GI. Żadna komórka nie jest przez to odebrana.",
        "cases": kept_cases, "events": kept_events,
        "statistics": {"releases": stats(releases), "revisions_not_news": kept_revisions,
                       "older_periods_backfilled": feed["statistics"]["older_periods_backfilled"]},
        "dates_ahead": ahead,
        "excluded": {**excluded, **feed["excluded"]},
        # GI-I14: stan bieżący źródeł inny niż w chwili cutoffu — ostrzeżenie dla redakcji, bez wpływu na ocenę wydania
        "source_state_after_cutoff": feed.get("source_state_after_cutoff", []),
        "sources": [{"source_id": sid, "attribution": rights[sid]["attribution"]} for sid in used_sources],
    }


REVISED_MARK = " — KOREKTA wcześniejszej informacji"


def marked_title(case: dict, revised: set) -> str:
    """Q-02 (V51): sprawa ze zdarzeniem REVISED jest w MD odróżnialna od nowej informacji (JSON ma change_kind, MD go nie miał)."""
    return case["title"] + (REVISED_MARK if revised & set(case.get("items") or []) else "")


def revised_ids(pkg: dict) -> set:
    """Rekord wykryty i poprawiony w tym samym oknie ma w pakiecie dwa wpisy (NEW i REVISED; 22 i 23 XII: wszystkie nowe ustawy
    w Ekspresie). Dla redakcji to nowa informacja, nie korekta."""
    kinds = lambda kind: {e["canonical_id"] for e in pkg.get("events", []) if e.get("change_kind") == kind}  # noqa: E731
    return kinds("REVISED") - kinds("NEW")


def _gap_status(gap: dict) -> str:
    """GI-195: describe what GI observed without blaming the source or echoing arbitrary diagnostics."""
    status, code = gap["last_status"], gap.get("error_code")
    if status == "FAILED_SOURCE_UNAVAILABLE":
        if code in ("DNS_FAILURE", "DNS_TIMEOUT"):
            return "GI nie ustaliło adresu źródła"
        if code == "NETWORK_UNAVAILABLE":
            return "GI nie uzyskało połączenia lub je utraciło"
        if code == "TIMEOUT":
            return "GI nie zakończyło odczytu w dostępnym czasie"
    return status or ("brak wpisu w magazynie" if gap.get("state_missing") else "nieznany")


def render(pkg: dict) -> str:
    revised = revised_ids(pkg)
    cases = {c["case_id"]: dict(c, title=marked_title(c, revised)) for c in pkg["cases"]}
    w = pkg["window"]
    lines = [f"# GI → redakcja: pakiet na wydanie {pkg['edition_date']}", "",
             f"Okno {w['since']} → {w['until']} (UTC), cutoff {w['cutoff_local']}. Stan planu: **{pkg['plan_status']}**. "
             "To nie jest wydanie — wymaga zatwierdzenia redakcji; nic nie zostało opublikowane.", "", "## Zasady", ""]
    lines += ["- " + r for r in pkg["rules"]] + [""]
    rights = pkg.get("rights_catalog_status")
    if rights:          # INT-002: stan praw wydania widoczny na początku pakietu, także gdy katalogu praw nie przypięto
        lines += ["## Prawa źródeł", "", "- Stan: **%s** — %s" % (rights["status"], rights["note"])]
        if outside := pkg["excluded"].get("sources_without_production_profile"):
            lines += ["- Bez rekordów z tych źródeł, bo katalog praw nie ma dla nich profilu produkcyjnego: %s." % ", ".join(outside)]
        lines += [""]
    lines += ledger_lines(pkg.get("source_rights_ledger"))
    repeated = pkg.get("repeated_from_earlier") or []
    if repeated:        # P2-1 (V51): po odtworzeniu starszej kopii bazy zdarzenie albo korekta już dostarczone wracają w pakiecie
        lines += ["## UWAGA: zdarzenia już dostarczone we wcześniejszym wydaniu (%d)" % len(repeated), "",
                  "- Nie podawać ich ponownie jako nowości ani ponownie jako korekty: usunąć z planu albo opisać jako kontynuację."]
        # Prawdziwe dane z 22 i 23 XII: trzy akty z ELI poprawione drugi raz w polu spoza pakietu, bez żadnego odtworzenia bazy
        lines += [text for kind, text in (
            ("NEW", "- Ponowna nowość: prawdopodobnie baza odtworzona z kopii starszej niż zamknięcie wcześniejszego wydania (README IND-009)."),
            ("REVISED", "- Ponowna korekta bez widocznej różnicy: źródło zmieniło pole, którego pakiet nie pokazuje, albo bazę odtworzono "
                        "ze starszej kopii.")) if any(r["change_kind"] == kind for r in repeated)]
        lines += ["- %s (`%s`, %s) — było w wydaniu %s%s" % (r["title"], r["canonical_id"], r["change_kind"], r["earlier_edition"],
                                                         ", bez widocznej różnicy" if r["change_kind"] == "REVISED" else "")
                  for r in repeated] + [""]
    ch = pkg.get("changes_vs_previous") or {}
    if ch.get("previous_date"):
        lines += ["## Zmiany względem poprzedniego pakietu (%s)" % ch["previous_date"], "",
                  "- Sprawy: nowe %d, kontynuowane %d, zakończone %d." % (ch["new_cases"], ch["continuing_cases"], ch["ended_cases"])]
        lines += ["- Nowe (najważniejsze): " + "; ".join(ch["new_top"][:6])] if ch["new_top"] else []
        lines += ["- Kontynuowane: " + "; ".join(ch["continuing_top"])] if ch["continuing_top"] else []
        if ch["countries_gone"] or ch["topics_gone"]:
            lines.append("- **Do sprawdzenia (możliwe pominięcie):** zniknęły kraje %s; tematy %s — koniec sprawy czy cisza źródła? Uzupełnić researchem." % (
                ", ".join(ch["countries_gone"]) or "—", ", ".join(ch["topics_gone"]) or "—"))
        if ch["countries_new"]:
            lines.append("- Nowe kraje w pakiecie: " + ", ".join(ch["countries_new"]))
        lines.append("")
    elif ch.get("note"):
        # Redakcja czyta Markdown: brak porównania musi być widoczny, a nie wyglądać jak dzień bez zmian.
        lines += ["## Zmiany względem poprzedniego pakietu", "",
                  "- Porównanie niedostępne: %s. Nowe i zakończone sprawy ocenić bez porównania." % ch["note"], ""]
    gaps = pkg.get("source_gaps")
    if gaps is None:
        lines += ["## Luki w źródłach GI", "", "- Stan źródeł nieznany (magazyn GI nieczytelny) — traktować pakiet jako niepełny.", ""]
    elif gaps:
        lines += ["## Luki w źródłach GI w chwili cutoffu (uzupełnić researchem)", ""]
        lines += ["- %s (`%s`): ostatni sukces %s, stan %s%s" % (g["title"], g["source_id"], g["last_success_at"] or "nigdy",
                                                                 _gap_status(g),
                                                                 ", odroczone" if g["in_backoff"] else "") for g in gaps] + [""]
    breaks = pkg.get("collection_breaks")
    if breaks:          # IND-008: tylko pakiet z lokalnego harmonogramu; źródło świeże według swojego rytmu nie jest luką
        lines += ["## Przerwy w zbieraniu (uzupełnić researchem)", ""]
        lines += ["- %s → %s (UTC): %s" % (b["from"], b["to"], {"NOT_RUNNING": "komputer nie pobierał danych", "NO_ANSWER": "nie odpowiedziało żadne źródło"}[b["cause"]])
                  for b in breaks] + [""]
    if pkg.get("replaces_lost_delivery"):
        lines += ["## UWAGA: to nie jest dostarczony oryginał tego wydania", "",
                  "- Oryginał zaginął z folderu dostaw (był dostarczony: porównano z nim pakiet z %s). Ten pakiet zbudowano od nowa z "
                  "bazy w chwili budowy: informacji usuniętych od tamtej pory ze źródła ani danych sprzed odtworzenia bazy ze starszej "
                  "kopii w nim nie ma. Różnice z oryginałem rozstrzyga tylko jego kopia." % pkg["replaces_lost_delivery"]["attested_by"], ""]
    if pkg.get("read_after_cutoff"):
        lines += ["## Pakiet zbudowany po późniejszych odczytach", "",
                  "- Baza ma już odczyty po zamknięciu wydania (ostatni %s, UTC). Wydarzenia i dane są z okna wydania, ale terminy, które "
                  "źródło skreśliło po zamknięciu, nie są wymienione, a szczegóły odłożone są według stanu z chwili budowy."
                  % pkg["read_after_cutoff"], ""]
    later = pkg.get("source_state_after_cutoff") or []
    if later:
        lines += ["## Stan źródeł GI po cutoffie (bieżący; ocena wydania pozostaje według stanu w chwili cutoffu)", ""]
        lines += ["- `%s`: w chwili cutoffu %s, teraz %s (stan %s, ostatni sukces %s)" % (
            s["source_id"], s["at_cutoff"], s["current"], s["current_status"] or "brak", s["current_last_success_at"] or "nigdy")
            for s in later] + [""]
    lines += unrecovered_lines(pkg)
    lines += ["## Kandydaci do Ekspresu", ""]
    if not pkg["edition_plan"]["ekspres_candidates"]:
        lines += ["- brak", ""]
    for case_id in pkg["edition_plan"]["ekspres_candidates"]:
        c = cases[case_id]
        lines.append(f"### {c['title']}  \n*{c['topic']} · ważność {c['importance']} · {', '.join(c['geo']) or '—'} · {c['verification']}*")
        lines += ["- " + f for f in c["draft"]["facts"]]
        lines += ["- Źródła: " + "; ".join(src.removeprefix("Źródło: ") for src in c["draft"]["sources"])] + [f"- [odsyłacz]({u})" for u in c["draft"]["links"][:3]] + [""]
    others = [i for i in pkg["edition_plan"]["koneser_candidates"] if i not in pkg["edition_plan"]["ekspres_candidates"]]
    lines += [f"## Pozostali kandydaci do Konesera ({len(others)})", ""]
    lines += [f"- {cases[i]['title']} ({cases[i]['topic']}, {', '.join(cases[i]['geo']) or '—'}) — {cases[i]['draft']['links'][0] if cases[i]['draft']['links'] else 'bez odsyłacza'}"
              for i in others[:MD_KONESER]]
    lines += omitted_line(len(others), min(len(others), MD_KONESER), "edition_plan.koneser_candidates")
    # 20 XII (gen 2035): sprawy z pasów „tylko aplikacja” i „wstrzymane” nie były w MD — „nowe 12”, wypisane 11, jedyna sprawa
    # z Polski niewidoczna. Każda sprawa planu jest w MD albo policzona w „pominięto tu”.
    app_only = pkg["edition_plan"].get("app_only", [])
    if app_only:
        lines += ["", f"## Poza kandydatami — tylko w aplikacji ({len(app_only)})", ""]
        lines += [f"- {cases[i]['title']} ({cases[i]['topic']}, {', '.join(cases[i]['geo']) or '—'}, ważność {cases[i]['importance']}) — "
                  f"{cases[i]['draft']['links'][0] if cases[i]['draft']['links'] else 'bez odsyłacza'}" for i in app_only[:MD_KONESER]]
        lines += omitted_line(len(app_only), min(len(app_only), MD_KONESER), "edition_plan.app_only")
    held = pkg["edition_plan"].get("held_for_check", [])
    if held:
        lines += ["", f"## Wstrzymane do sprawdzenia ({len(held)})", ""]
        lines += [f"- {cases[h['case_id']]['title']} ({cases[h['case_id']]['topic']}, {', '.join(cases[h['case_id']]['geo']) or '—'}) — "
                  f"weryfikacja {h['verification']}" for h in held[:MD_KONESER]]
        lines += omitted_line(len(held), min(len(held), MD_KONESER), "edition_plan.held_for_check")
    st = pkg["statistics"]
    lines += ["", "## Dane (aneks — nie są wiadomościami dnia, chyba że oznaczono nagłówek)", ""]
    lines += ["- " + s.get("draft_sentence", s.get("name", s["series_id"])) for s in st["releases"][:MD_RELEASES]] or ["- brak nowych odczytów"]
    lines += omitted_line(len(st["releases"]), min(len(st["releases"]), MD_RELEASES), "statistics.releases")
    same = sum(1 for r in st["revisions_not_news"] if r.get("value_changed") is False)   # tylko oznaczenie u źródła (p → ostateczna)
    lines += ["", f"Korekty danych historycznych (nie są wiadomościami): {len(st['revisions_not_news'])}"
                  + (f" (w tym {same} to tylko zmiana oznaczenia u źródła, wartość bez zmian)" if same else "") + ". "
                  f"Uzupełnione starsze okresy: {st['older_periods_backfilled']}.", "", "## Terminy w najbliższych dniach", ""]
    lines += [f"- {a.get('occurred_at', '?')}: {a['title']}" + (f" (**{a['date_note']}**)" if a.get("date_note") else "")
              for a in sorted(pkg["dates_ahead"], key=lambda a: "date_note" not in a)[:MD_DATES_AHEAD]] or ["- brak"]   # ostrzeżenia pierwsze: nie wypadną za limitem
    lines += omitted_line(len(pkg["dates_ahead"]), min(len(pkg["dates_ahead"]), MD_DATES_AHEAD), "dates_ahead")
    ex = pkg["excluded"]
    lines += ["", "## Wyłączone z pakietu", "",
              f"- bez prawa publicznej projekcji{' albo profilu w katalogu praw' if 'sources_without_production_profile' in ex else ''}: "
              f"zdarzenia {ex['events_without_rights']}, sprawy {ex['cases_with_restricted_items']}, "
              f"statystyki {ex['statistics_without_rights']}, terminy {ex['dates_ahead_without_rights']}"
              + (f", korekty danych bez profilu produkcyjnego w katalogu praw {ex['revisions_without_production_profile']}"
                 if 'revisions_without_production_profile' in ex else ""),
              f"- pierwszy import (nie wiadomość): {ex.get('backfill_first_import', 0)}; po cutoffie (następne wydanie): {ex.get('after_cutoff_next_edition', 0)}",
              "", "## Źródła i atrybucje", ""]
    lines += [f"- `{s['source_id']}` — {s['attribution']}" for s in pkg["sources"]]
    return "\n".join(lines) + "\n"


def changes_vs_previous(pkg: dict, packages_root: Path, date_text: str) -> dict:
    """Compare with the most recent earlier package (same local root): new / continuing / ended cases (stable case ids) and the countries
    and topics that disappeared — a prompt for the editors to check whether a story ended or a source went quiet, not a verdict."""
    earlier = sorted(p for p in packages_root.glob("20??-??-??") if p.name < date_text and (p / "GI_PAKIET.json").exists()) if packages_root.exists() else []
    if not earlier:
        return {"previous_date": None, "note": "brak wcześniejszego pakietu"}
    prev = json.loads((earlier[-1] / "GI_PAKIET.json").read_text(encoding="utf-8"))
    return compare_packages(pkg, prev, earlier[-1].name)


REPEAT_DAYS = 7     # jak porównanie z poprzednim pakietem i sprawdz_powtorzenia.py
SHOWN_KEYS = ("title", "occurred_at", "published_at", "status", "official_url", "draft_sentence")


def repeated_from_earlier(pkg: dict, packages_root: Path, date_text: str, days: int = REPEAT_DAYS) -> list[dict]:
    """P2-1 (V51): powtórzenia wobec pakietów z poprzednich `days` dni w folderze dostaw (późniejsze wydanie wygrywa).
    Tylko odczyt; nieczytelny wcześniejszy pakiet jest pomijany, nigdy nie zatrzymuje dostawy."""
    try:
        day = date.fromisoformat(date_text)
    except ValueError:
        return []
    earlier: dict[str, tuple[str, dict]] = {}
    for back in range(days, 0, -1):
        path = packages_root / (day - timedelta(days=back)).isoformat() / "GI_PAKIET.json"
        try:
            events = json.loads(path.read_text(encoding="utf-8")).get("events", []) if path.is_file() else []
            earlier.update({e["canonical_id"]: (path.parent.name, e) for e in events})
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
    return repeated_events(pkg, earlier)


def repeated_events(pkg: dict, earlier: dict[str, tuple[str, dict]]) -> list[dict]:
    """earlier: canonical_id → (data wcześniejszego wydania, zdarzenie z tamtego pakietu). Powtórzenie: zdarzenie już dostarczone
    wraca jako NEW albo jako korekta (REVISED) z tymi samymi polami widocznymi co ostatnio dostarczona wersja (odtworzona kopia
    sprzed korekty). Korekta, która zmienia pole widoczne, nie jest powtórzeniem. Nic nie jest usuwane z pakietu."""
    found = []
    for e in pkg["events"]:
        if e["canonical_id"] not in earlier:
            continue
        edition, before = earlier[e["canonical_id"]]
        if e.get("change_kind") == "REVISED" and any(e.get(k) != before.get(k) for k in SHOWN_KEYS):
            continue
        found.append({"canonical_id": e["canonical_id"], "title": e.get("title"), "change_kind": e.get("change_kind"),
                      "earlier_edition": edition})
    return found


def compare_packages(pkg: dict, prev: dict, previous_date: str, *, ended_titles: bool = True) -> dict:
    """Porównanie z poprzednim pakietem po stałych case_id. ended_titles=False: bez tytułów spraw z poprzedniego pakietu
    (dostawa chmurowa — tamte tytuły przeszły bramkę praw poprzedniego dnia, nie dzisiejszą); zostają liczby, kody krajów i tematy."""
    revised = revised_ids(pkg)
    cur_cases = {c["case_id"]: dict(c, title=marked_title(c, revised)) for c in pkg["cases"]}
    prev_cases = {c["case_id"]: c for c in prev.get("cases", [])}
    geo = lambda cases: {g for c in cases.values() for g in c.get("geo") or []}  # noqa: E731
    topics = lambda cases: {c.get("topic") for c in cases.values() if c.get("topic")}  # noqa: E731
    # Klucz z case_id: przy równej wadze kolejność zbioru zależy od PYTHONHASHSEED, a ponowienie musi dać ten sam pakiet.
    rank = lambda cases: lambda i: (-cases[i].get("importance", 0), i)  # noqa: E731
    new = sorted(set(cur_cases) - set(prev_cases), key=rank(cur_cases))
    cont = sorted(set(cur_cases) & set(prev_cases), key=rank(cur_cases))
    ended = sorted(set(prev_cases) - set(cur_cases), key=rank(prev_cases))
    result = {"previous_date": previous_date, "new_cases": len(new), "continuing_cases": len(cont), "ended_cases": len(ended),
              "new_top": [cur_cases[i]["title"] for i in new[:10]], "continuing_top": [cur_cases[i]["title"] for i in cont[:5]],
              "ended_top": [prev_cases[i]["title"] for i in ended[:5]],
              "countries_gone": sorted(geo(prev_cases) - geo(cur_cases)), "countries_new": sorted(geo(cur_cases) - geo(prev_cases)),
              "topics_gone": sorted(topics(prev_cases) - topics(cur_cases))}
    if not ended_titles:
        del result["ended_top"]
    return result


def write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name("." + path.name + ".tmp")
    with open(tmp, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def deliver(target: Path, files: dict[str, bytes], manifest: bytes) -> None:
    for name, data in files.items():
        write_atomic(target / name, data)
    write_atomic(target / "MANIFEST.json", manifest)      # last: a consumer that sees the manifest sees complete files


@contextmanager
def delivery_lock(target: Path):
    key = hashlib.sha256(os.fsencode(os.path.normcase(str(target.resolve())))).hexdigest()
    lock_dir = Path(tempfile.gettempdir()) / "sd-gi-delivery"
    lock_dir.mkdir(exist_ok=True)
    with (lock_dir / key).open("a+b") as lock:
        if os.name == "nt":
            import msvcrt
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def read_sealed_manifest(target: Path):
    manifest_path = target / "MANIFEST.json"
    if not manifest_path.exists():
        return None
    raw = manifest_path.read_bytes()
    manifest = json.loads(raw)
    if manifest["edition_status"] == "PREVIEW_LOCAL_ONLY":
        return None
    entries = manifest["files"]
    day = date.fromisoformat(manifest["edition_date"])
    if (manifest["contract"] != CONTRACT or manifest["edition_status"] not in SEALED_STATUSES
            or manifest["published"] is not False or manifest["edition_date"] != day.isoformat()
            or not isinstance(entries, list) or len(entries) != len(PACKAGE_NAMES)
            or {row["name"] for row in entries} != PACKAGE_NAMES
            or any(type(row["bytes"]) is not int or row["bytes"] < 0 or not re.fullmatch(r"[a-f0-9]{64}", row["sha256"])
                   for row in entries)):
        raise ValueError("invalid_sealed_manifest")
    return manifest, raw


def sealed_payload(target: Path, manifest: dict):
    payload = {}
    for entry in manifest["files"]:
        name = entry["name"]
        data = (target / name).read_bytes()
        if len(data) != entry["bytes"] or hashlib.sha256(data).hexdigest() != entry["sha256"]:
            raise ValueError("invalid_sealed_payload")
        payload[name] = data
    return payload


def deliver_drive(target: Path, day: str, files: dict, raw: bytes, *, latest=False):
    with delivery_lock(target):
        previous = read_sealed_manifest(target)
        if previous is not None:
            manifest, original = previous
            previous_day = date.fromisoformat(manifest["edition_date"])
            delivery_day = date.fromisoformat(day)
            if latest and previous_day > delivery_day:
                return
            if original == raw:
                sealed_payload(target, manifest)
                return
            if not latest or previous_day == delivery_day:
                raise ValueError("different_sealed_delivery")
            # Only the rolling alias may be resumed from a partially written older snapshot.
            # The caller has already verified the canonical dated copy of the new package.
        deliver(target, files, raw)


def create_package(feed_bytes: bytes, ready: bool, status: dict, local: Path, day: str):
    pkg = build(json.loads(feed_bytes), public_rights())
    pkg["changes_vs_previous"] = changes_vs_previous(pkg, local.parent, day)
    pkg["repeated_from_earlier"] = repeated_from_earlier(pkg, local.parent, day)
    try:
        pkg["source_gaps"] = source_gaps((pkg.get("window") or {}).get("until"))
    except Exception as exc:  # noqa: BLE001 — the receipt reports unavailable source status
        pkg["source_gaps"] = None
        pkg["source_gaps_error"] = type(exc).__name__
    files = {"GI_PAKIET.json": (json.dumps(pkg, ensure_ascii=False, indent=1) + "\n").encode("utf-8"),
             "GI_PAKIET.md": render(pkg).encode("utf-8")}
    if any(_LOCAL_PATH.search(data.decode("utf-8")) for data in files.values()):
        raise ValueError("REFUSED_LOCAL_PATH_IN_PACKAGE")
    manifest = {"contract": CONTRACT, "edition_date": day, "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "edition_status": MATERIAL_READY if ready else "PREVIEW_LOCAL_ONLY", "cutoff": status.get("cutoff"),
                "approval_required": True, "published": False, "feed_sha256": hashlib.sha256(feed_bytes).hexdigest(),
                "files": [{"name": n, "bytes": len(d), "sha256": hashlib.sha256(d).hexdigest()} for n, d in files.items()],
                "counts": {"cases": len(pkg["cases"]), "ekspres": len(pkg["edition_plan"]["ekspres_candidates"]), "events": len(pkg["events"]),
                           "stat_releases": len(pkg["statistics"]["releases"]), "excluded": pkg["excluded"]}}
    raw = (json.dumps(manifest, ensure_ascii=False, indent=1) + "\n").encode("utf-8")
    return manifest, raw, files


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", required=True)
    ap.add_argument("--source-dir", type=Path)
    ap.add_argument("--local-dir", type=Path)
    ap.add_argument("--drive-dir", type=Path)
    ap.add_argument("--allow-preview", action="store_true", help="build a local package from a pre-cutoff preview (never sent to Drive)")
    ap.add_argument("--result-file", type=Path, help="also write the result JSON here (read by edition_cutoff.py)")
    a = ap.parse_args(argv)
    try:
        if date.fromisoformat(a.date).isoformat() != a.date:
            raise ValueError
    except ValueError:
        ap.error("--date must have format YYYY-MM-DD")
    src = a.source_dir or ROOT / "private-local" / "editions" / a.date
    status = json.loads((src / "EDITION_STATUS.json").read_text(encoding="utf-8"))
    ready = split_status(status)[0] == MATERIAL_READY
    if not ready and not a.allow_preview:
        print(json.dumps({"status": "REFUSED_NOT_AFTER_CUTOFF", "edition_status": status.get("status")}, ensure_ascii=False))
        return 2
    feed_bytes = (src / f"newsroom_{a.date}.json").read_bytes()
    try:
        problem = input_problem(json.loads(feed_bytes), status, a.date, ready)
    except ValueError:
        problem = "feed_unreadable"
    if problem:
        print(json.dumps({"status": "REFUSED_INVALID_INPUT", "error": problem}))
        return 2
    local = a.local_dir or ROOT / "private-local" / "editorial-handoff" / a.date
    try:
        with delivery_lock(local):
            previous = read_sealed_manifest(local)
            if previous is None:
                manifest, manifest_bytes, files = create_package(feed_bytes, ready, status, local, a.date)
                deliver(local, files, manifest_bytes)
            else:
                manifest, manifest_bytes = previous
                if (not ready or manifest["edition_date"] != a.date or manifest["cutoff"] != status.get("cutoff")
                        or manifest["feed_sha256"] != hashlib.sha256(feed_bytes).hexdigest()):
                    raise ValueError("different_sealed_delivery")
                files = sealed_payload(local, manifest)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        if str(exc) == "REFUSED_LOCAL_PATH_IN_PACKAGE":
            print(json.dumps({"status": "REFUSED_LOCAL_PATH_IN_PACKAGE"}))
        else:
            print(json.dumps({"status": "REFUSED_PACKAGE_WRITE", "error": str(exc) if type(exc) is ValueError else type(exc).__name__}))
        return 3
    result = {"status": "LOCAL_ONLY_PREVIEW" if not ready else "LOCAL_ONLY", "local_dir": str(local), "counts": manifest["counts"],
              "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest()}
    if ready and a.drive_dir:
        if not a.drive_dir.anchor or not Path(a.drive_dir.anchor).exists():
            result["status"] = "LOCAL_ONLY_DRIVE_UNAVAILABLE"
        else:
            try:
                deliver_drive(a.drive_dir / a.date, a.date, files, manifest_bytes)
                deliver_drive(a.drive_dir / "NAJNOWSZY", a.date, files, manifest_bytes, latest=True)
                readme = a.drive_dir / "README_DLA_AUTOMATYZACJI.md"
                if not readme.exists() or readme.read_bytes() != README.encode("utf-8"):
                    write_atomic(readme, README.encode("utf-8"))
                result.update(status="DELIVERED_TO_DRIVE", drive_dir=str(a.drive_dir / a.date))
            except (OSError, ValueError, KeyError, TypeError) as exc:
                result.update(status="LOCAL_ONLY_DRIVE_WRITE_FAILED", error=type(exc).__name__)
    # The result also goes to a file: under the Windows task (pythonw, no console) stdout of a child may be lost (25.11.2026 20:46:
    # delivery succeeded, stdout came back empty). The file is the contract; stdout is a convenience. ASCII-escaped, encoding-proof.
    if a.result_file:
        write_atomic(a.result_file, (json.dumps(result, ensure_ascii=True) + "\n").encode("ascii"))
    print(json.dumps(result, ensure_ascii=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
