"""Build a pending, delivery-specific view of the shared rights catalog."""

from bisect import bisect_right
from datetime import date, datetime, timezone
from hashlib import sha256
import json
import re


SIDECAR = "GI_SOURCE_RIGHTS.json"
CATALOG_PIN = "source_rights_catalog"
CATALOG_SCHEMA = "sd-ecosystem-rights/1"
VIEW_SCHEMA = "gi-source-rights/1"
SHA256 = re.compile(r"[a-f0-9]{64}")


def check_view(view):
    if (view.get("schema") != VIEW_SCHEMA
            or view.get("status") != "PENDING_OWNER"
            or view.get("grants") != []):
        raise ValueError("Widok praw GI nie ma oczekiwanego statusu bez zgód.")
    pin = view["view_of"]
    if (pin.get("schema") != CATALOG_SCHEMA or not pin.get("version")
            or not SHA256.fullmatch(pin.get("sha256_read", ""))):
        raise ValueError("Widok praw GI nie wskazuje dokładnej wersji katalogu.")
    sources = view["sources"]
    seen = set()
    for profile in sources:
        identifier = profile["source_id"]
        if (not identifier or identifier in seen or profile["scope"] != "GI_RECORDS_ONLY"
                or profile["stage"] not in {"PRODUCTION", "LAB"}
                or profile["grants"] != [] or profile["owner_decision"] is not None
                or not profile["rule_id"] or type(profile["version"]) is not int or profile["version"] < 1):
            raise ValueError("Widok praw GI zawiera niezgodną wersję lub zakres źródła.")
        seen.add(identifier)
    if not seen:
        raise ValueError("Widok praw GI wymaga profili źródeł.")


def from_catalog(raw, expected_sha):
    if sha256(raw).hexdigest() != expected_sha:
        raise ValueError("Katalog praw GI nie zgadza się z przypiętą sumą.")
    catalog = json.loads(raw)
    if catalog.get("schema") != CATALOG_SCHEMA or catalog.get("active_owner_decisions") != []:
        raise ValueError("Oczekiwano wspólnego katalogu praw bez aktywnych decyzji.")
    fields = ("source_id", "scope", "stage", "rule_id", "version", "owner_decision", "grants")
    sources = [{field: profile[field] for field in fields} for profile in catalog["gi_profiles"]]
    result = {
        "schema": VIEW_SCHEMA, "status": "PENDING_OWNER", "grants": [],
        "view_of": {"schema": CATALOG_SCHEMA, "version": catalog["version"], "sha256_read": expected_sha},
        "sources": sorted(sources, key=lambda profile: profile["source_id"]),
    }
    check_view(result)
    return result


def rights_status(view, edition):
    """INT-002: czytelny stan praw wydania w pakiecie (JSON i MD). Nie tworzy praw: katalog bez aktywnych decyzji
    właściciela nie daje zgód publicznych, a brak przypiętego katalogu nie jest zgodą. Zakres prywatnego wydania
    redakcyjnego i jego piny ustala wyłącznie private_editorial_scope (decyzja właściciela)."""
    from private_editorial_scope import FIRST_EDITION, LAST_EDITION, in_scope

    approved = {"first": FIRST_EDITION.isoformat(), "last": LAST_EDITION.isoformat()}
    span = "%s–%s" % (approved["first"], approved["last"])
    if view is not None:
        check_view(view)                      # widok bez zgód i bez decyzji; inny stan nie dostaje opisu, tylko błąd
        inside = in_scope(edition)
        note = ("Katalog praw przypięty (%s, sha256 %s…). Brak aktywnych decyzji właściciela: zgód publicznych %d; "
                "pakiet tylko do prywatnego przygotowania redakcji." % (view["view_of"]["version"],
                                                                        view["view_of"]["sha256_read"][:12],
                                                                        len(view["grants"])))
        if not inside:
            note += " Uwaga: wydanie poza zatwierdzonym zakresem %s." % span
        return {"status": "PINNED", "edition_in_approved_range": inside, "approved_private_range": approved,
                "catalog": view["view_of"], "public_grants": len(view["grants"]), "public_use": "HOLD", "note": note}
    if in_scope(edition):
        return {"status": "MISSING_PIN", "edition_in_approved_range": True, "approved_private_range": approved,
                "catalog": None, "public_grants": 0, "public_use": "HOLD",
                "note": "Wydanie w zatwierdzonym zakresie %s, ale bez przypiętego katalogu praw i pliku %s — nie publikować; "
                        "sprawdzić dostawę." % (span, SIDECAR)}
    return {"status": "OUT_OF_APPROVED_RANGE", "edition_in_approved_range": False, "approved_private_range": approved,
            "catalog": None, "public_grants": 0, "public_use": "HOLD",
            "note": "Wydanie poza zatwierdzonym zakresem prywatnego wydania redakcyjnego (%s): bez przypiętego katalogu praw "
                    "i bez pliku %s. Pakiet służy wyłącznie do prywatnego przygotowania redakcji (filtr praw źródeł GI "
                    "działa); publikacja i projekcja publiczna wymagają nowej decyzji właściciela." % (span, SIDECAR)}


def seal(view, payload):
    check_view(view)
    package = json.loads(payload)
    if package.get(CATALOG_PIN) != view["view_of"]:
        raise ValueError("Paczka GI wskazuje inną wersję wspólnego katalogu praw.")
    snapshot = package["delivery_snapshot"]
    allowed_sources = {profile["source_id"] for profile in view["sources"] if profile["stage"] == "PRODUCTION"}
    statistics = package.get("statistics", {})
    record_sources = {row["source_id"] for rows in (package.get("events", []), package.get("dates_ahead", []),
                                                    statistics.get("releases", []), statistics.get("revisions_not_news", []))
                      for row in rows}
    record_sources.update(row["source_id"] for case in package.get("cases", [])
                          for row in case.get("related_earlier", []))
    # Źródło kotwicy lub powiązania poza pokazaną historią może wystąpić tylko w atrybucji.
    record_sources.update(row["source_id"] for row in package.get("sources", []))
    if not record_sources <= allowed_sources:
        raise ValueError("Paczka GI zawiera rekord bez zgodnego produkcyjnego profilu praw.")
    # GI-I11: identyfikatory szczegółów niepobranych podlegają tej samej regule co rekordy (same liczby nie są rekordem)
    detail_sources = {item["source_id"] for item in package.get("unrecovered_details") or []
                      if item.get("given_up") or item.get("deferred")}
    if not detail_sources <= allowed_sources:
        raise ValueError("Paczka GI zawiera identyfikatory szczegółów źródła bez zgodnego produkcyjnego profilu praw.")
    data = {
        **view, "generation": snapshot["gi_generation"],
        "feed_sha256": snapshot["feed_sha256"], "payload_sha256": sha256(payload).hexdigest(),
    }
    return (json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode()


def verify_sidecar(raw, payload):
    if seal(json.loads(raw), payload) != raw:
        raise ValueError("Widok praw GI nie odpowiada dokładnej generacji, feedowi lub treści paczki.")


# --- Rejestr praw źródeł (sd-source-rights-ledger/1) -----------------------------------------------------------------
# Indywidualna ewidencja warunków każdego źródła i decyzji o każdym użyciu, jako dopisywany łańcuch zdarzeń (JSONL,
# kanoniczny JSON, każde zdarzenie wskazuje SHA-256 poprzedniego wiersza). Nowa wersja rejestru musi być przedłużeniem
# poprzedniej (check_extension) — historia decyzji, dowodów i zmian warunków nie może zniknąć ani zostać przepisana.
# Silnik nie tworzy praw: zgoda redakcyjna i publiczna istnieje wyłącznie jako jawna decyzja właściciela (OWNER_DECISION).
# Dane rejestru leżą w prywatnym repozytorium (jak katalog); tu jest tylko kod i dane syntetyczne w testach.
LEDGER_SCHEMA = "sd-source-rights-ledger/1"
USE_CLASSES = {                       # cztery klasy użycia właściciela → kanały katalogu sd-ecosystem-rights/1
    "collection": ("automatic_fetch", "storage", "history"),
    "private_use": ("processing", "combining", "derived_analysis"),
    "editorial": ("editorial_use",),
    "public": ("public_display", "redistribution", "customer_export", "paid_gi_use"),
}
USE_CLASS = {use: name for name, uses in USE_CLASSES.items() for use in uses}
OUTWARD = frozenset({"editorial", "public"})
BASES = frozenset({"CATALOG_IN_FORCE", "VERIFIED_TERMS", "OWNER_DECISION"})
GENESIS = "0" * 64
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")                    # [0-9], nie \d: \d przepuszcza cyfry spoza ASCII
_INSTANT = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
_INSTANT_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
KNOWLEDGE = ("AT_EDITION_CLOSE", "BEFORE_EDITION_CLOSE", "LATER_RECONSTRUCTION")
_COMMON = {"seq", "at", "actor", "kind", "prev"}
_FIELDS = {
    "LEDGER": {"schema", "note"},
    "TERMS_OBSERVED": {"source_id", "url", "terms_sha256", "checked_at", "assessment", "attribution", "obligations",
                       "basis_kind", "evidence"},
    "TERMS_VERIFIED": {"source_id", "terms_sha256", "license", "perpetual", "valid_until", "evidence"},
    "PERMISSION": {"source_id", "use", "allowed", "basis", "decision_ref", "terms_sha256", "valid_from", "valid_until",
                   "conditions"},
    "REVOCATION": {"source_id", "use", "decision_ref", "reason"},
}
_LEVELS = {"error": 0, "warning": 1, "info": 2}


def canonical(event):
    """canonical-json-sorted-keys-compact-ascii-v1 (ten sam zapis co katalog praw)."""
    return json.dumps(event, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _strict_object(pairs):
    keys = [key for key, _ in pairs]
    if len(keys) != len(set(keys)):
        raise ValueError("Rejestr praw: powtórzony klucz w zdarzeniu.")
    return dict(pairs)


def _reject_constant(name):
    raise ValueError("Rejestr praw: niedozwolona wartość %s." % name)


def _shown(value):
    return repr(value)[:40]


def _day(value, what):
    """Data RRRR-MM-DD istniejąca w kalendarzu (GI-I03: sam wzorzec przepuszczał np. 31 lutego)."""
    if not isinstance(value, str) or not _DATE.fullmatch(value):
        raise ValueError("Rejestr praw: %s musi być datą RRRR-MM-DD (jest %s)." % (what, _shown(value)))
    try:
        return date(int(value[:4]), int(value[5:7]), int(value[8:]))
    except ValueError:
        raise ValueError("Rejestr praw: %s %s nie istnieje w kalendarzu." % (what, value)) from None


def _instant(value, what):
    """Chwila UTC RRRR-MM-DDTGG:MM:SSZ istniejąca w kalendarzu i na zegarze (GI-I03: sam wzorzec przepuszczał
    2027-02-31T12:00:00Z i godzinę 28). Wspólna dla zapisu (append/record/observe), odczytu (load) i importu (bootstrap)."""
    if not isinstance(value, str) or not _INSTANT.fullmatch(value):
        raise ValueError("Rejestr praw: %s musi być chwilą UTC RRRR-MM-DDTGG:MM:SSZ (jest %s)." % (what, _shown(value)))
    try:
        return datetime(int(value[:4]), int(value[5:7]), int(value[8:10]), int(value[11:13]), int(value[14:16]),
                        int(value[17:19]), tzinfo=timezone.utc)
    except ValueError:
        raise ValueError("Rejestr praw: %s %s nie istnieje w kalendarzu UTC (dzień, godzina, minuta lub sekunda poza "
                         "zakresem)." % (what, value)) from None


def _moment(value, what):
    """Chwila jako tekst rejestru albo datetime ze strefą (zamieniana na UTC)."""
    if isinstance(value, datetime):
        if value.utcoffset() is None:
            raise ValueError("Rejestr praw: %s bez strefy czasowej." % what)
        return value.astimezone(timezone.utc)
    return _instant(value, what)


def _text(value, what):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Rejestr praw: brak pola %s." % what)
    return value


def load_ledger(raw, expected_sha=None):
    """Weryfikuje cały rejestr (suma pliku, kanoniczność, numeracja, łańcuch, czas, reguły) i zwraca jego stan."""
    if expected_sha is not None and sha256(raw).hexdigest() != expected_sha:
        raise ValueError("Rejestr praw nie zgadza się z przypiętą sumą.")
    if not raw.endswith(b"\n"):
        raise ValueError("Rejestr praw: plik musi kończyć się znakiem nowego wiersza.")
    lines = raw[:-1].split(b"\n")
    events, times, prev, last_at = [], [], GENESIS, None
    for seq, line in enumerate(lines):
        try:
            text = line.decode("ascii")
            event = json.loads(text, object_pairs_hook=_strict_object, parse_constant=_reject_constant)
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ValueError("Rejestr praw: wiersz %d nieczytelny (%s)." % (seq, type(error).__name__)) from None
        if not isinstance(event, dict) or canonical(event) != text:
            raise ValueError("Rejestr praw: wiersz %d nie jest kanonicznym obiektem JSON." % seq)
        kind = event.get("kind")
        if kind not in _FIELDS or set(event) != _COMMON | _FIELDS[kind]:
            raise ValueError("Rejestr praw: wiersz %d ma nieznany rodzaj lub niezgodny zestaw pól." % seq)
        if (kind == "LEDGER") != (seq == 0):
            raise ValueError("Rejestr praw: nagłówek LEDGER tylko jako pierwsze zdarzenie.")
        if type(event["seq"]) is not int or event["seq"] != seq or event["prev"] != prev:
            raise ValueError("Rejestr praw: przerwany łańcuch w wierszu %d (numer lub poprzednik)." % seq)
        moment = _instant(event["at"], "czas zdarzenia w wierszu %d" % seq)      # czytelny błąd także dla starszych wpisów
        if last_at is not None and moment < last_at:                                # równe chwile są dozwolone
            raise ValueError("Rejestr praw: czas zdarzenia w wierszu %d (%s) cofnięty względem poprzedniego (%s)."
                             % (seq, event["at"], last_at.strftime(_INSTANT_FORMAT)))
        _text(event["actor"], "actor")
        events.append(event)
        times.append(moment)
        prev, last_at = sha256(line).hexdigest(), moment
    if not events or events[0]["schema"] != LEDGER_SCHEMA:
        raise ValueError("Rejestr praw: oczekiwano schematu %s." % LEDGER_SCHEMA)
    state = fold(events)
    state["sha256_read"] = sha256(raw).hexdigest()
    state["log"], state["times"] = events, times
    return state


def edition_close(day):
    """Chwila zamknięcia wydania `day` w UTC: koniec okna planowanego (D 20:45 Europe/Warsaw, włącznie) —
    ta sama granica co okno treści (CloudGiWindow.planned_window), więc także w dni zmiany czasu."""
    if __package__:
        from .CloudGiWindow import planned_window
    else:
        from CloudGiWindow import planned_window

    return planned_window(day)[1].astimezone(timezone.utc)


def knowledge_at(state, as_of):
    """GI-I04: stan rejestru z wiedzą dostępną w chwili as_of — tylko zdarzenia zapisane nie później niż as_of
    (granica włącznie, jak okno wydania). Zdarzenia rejestru mają niemalejący czas, więc to zawsze początek pliku;
    starsza wersja rejestru (prefiks) daje ten sam stan co nowsza z dopisanymi później zdarzeniami."""
    known = state["log"][:bisect_right(state["times"], _moment(as_of, "as_of"))]
    if not known:
        return {"schema": LEDGER_SCHEMA, "events": 0, "head": None, "sources": {}}
    return fold(known)


def check_extension(previous_raw, raw):
    """Nowa wersja rejestru = poprzednia bajt w bajt + nowe zdarzenia. Usunięcie lub zmiana historii to błąd."""
    load_ledger(previous_raw)
    state = load_ledger(raw)
    if not raw.startswith(previous_raw):
        raise ValueError("Rejestr praw: nowa wersja nie zachowuje historii poprzedniej.")
    return state


def fold(events):
    sources = {}
    genesis, bootstrap_open = events[0], True
    for event in events[1:]:
        kind, sid = event["kind"], _text(event["source_id"], "source_id")
        # R40: blok bootstrapu = nieprzerwany początek rejestru z czasem i wykonawcą nagłówka. Tylko w nim wolno zapisać
        # stan obowiązujący z katalogu (CATALOG_IN_FORCE); każda późniejsza zgoda wymaga weryfikacji albo decyzji właściciela.
        bootstrap_open = bootstrap_open and event["at"] == genesis["at"] and event["actor"] == genesis["actor"]
        src = sources.setdefault(sid, {"terms": None, "terms_since": None, "verified": None, "licences": {},
                                       "permissions": {}, "history": []})
        if kind == "TERMS_OBSERVED":
            if not isinstance(event["url"], str) or not event["url"].startswith("https://"):
                raise ValueError("Rejestr praw: warunki %s bez adresu https." % sid)
            if event["terms_sha256"] is not None and (                 # None = warunki bez dowodu (jawny brak)
                    not isinstance(event["terms_sha256"], str) or not SHA256.fullmatch(event["terms_sha256"])):
                raise ValueError("Rejestr praw: warunki %s z nieprawidłową sumą SHA-256." % sid)
            _day(event["checked_at"], "checked_at")
            assessment = event["assessment"]
            if not isinstance(assessment, dict) or not set(assessment) <= set(USE_CLASS) or not all(
                    isinstance(value, str) for value in assessment.values()):
                raise ValueError("Rejestr praw: ocena warunków %s zawiera nieznane użycie." % sid)
            for field in ("attribution", "obligations", "basis_kind", "evidence"):
                if not isinstance(event[field], str):
                    raise ValueError("Rejestr praw: pole %s źródła %s musi być tekstem." % (field, sid))
            _text(event["evidence"], "evidence")
            if src["verified"] is not None and src["verified"]["terms_sha256"] != event["terms_sha256"]:
                src["verified"] = None            # weryfikacja dotyczyła poprzednich warunków
            if src["terms"] is None or src["terms"]["terms_sha256"] != event["terms_sha256"]:
                # GI-I02: nowa epoka warunków. Zgody zapisane wcześniej wymagają ponownego potwierdzenia także wtedy,
                # gdy później wraca dawna treść (ta sama suma co przed zmianą).
                src["terms_since"] = event["seq"]
            src["terms"] = event
        elif kind == "TERMS_VERIFIED":
            if (src["terms"] is None or src["terms"]["terms_sha256"] is None
                    or event["terms_sha256"] != src["terms"]["terms_sha256"]):
                raise ValueError("Rejestr praw: weryfikacja %s nie dotyczy ostatnio zaobserwowanych warunków z dowodem." % sid)
            _text(event["license"], "license")
            _text(event["evidence"], "evidence")
            if type(event["perpetual"]) is not bool:
                raise ValueError("Rejestr praw: perpetual musi być true albo false.")
            if event["perpetual"] and event["valid_until"] is not None:
                raise ValueError("Rejestr praw: licencja bezterminowa %s nie może mieć daty końca." % sid)
            if not event["perpetual"]:
                _day(event["valid_until"], "valid_until licencji terminowej")
            src["verified"] = event
            src["licences"][event["terms_sha256"]] = event     # GI-I01: termin licencji tych warunków ogranicza każdą zgodę
        elif kind == "PERMISSION":
            _check_permission(event, src, sid)
            if event["basis"] == "CATALOG_IN_FORCE" and event["allowed"] and not bootstrap_open:   # odmowa zawsze wolno
                raise ValueError("Rejestr praw: podstawa CATALOG_IN_FORCE tylko w bloku bootstrapu z przypiętego katalogu (%s/%s)."
                                 % (sid, event["use"]))
            src["permissions"][event["use"]] = event
        else:                                 # REVOCATION
            if event["use"] not in src["permissions"]:
                raise ValueError("Rejestr praw: odwołanie użycia %s/%s bez wcześniejszego wpisu." % (sid, event["use"]))
            _text(event["decision_ref"], "decision_ref")
            _text(event["reason"], "reason")
            src["permissions"][event["use"]] = event
        src["history"].append(event["seq"])
    return {"schema": LEDGER_SCHEMA, "events": len(events), "head": sha256(canonical(events[-1]).encode()).hexdigest(),
            "sources": sources}


def _check_permission(event, src, sid):
    use = event["use"]
    if use not in USE_CLASS:
        raise ValueError("Rejestr praw: nieznane użycie %s." % use)
    if type(event["allowed"]) is not bool or event["basis"] not in BASES:
        raise ValueError("Rejestr praw: zgoda %s/%s bez rozstrzygnięcia lub podstawy." % (sid, use))
    _text(event["decision_ref"], "decision_ref")
    if not isinstance(event["conditions"], str):
        raise ValueError("Rejestr praw: warunki zgody muszą być tekstem.")
    start = _day(event["valid_from"], "valid_from")
    if event["valid_until"] is not None and _day(event["valid_until"], "valid_until") < start:
        raise ValueError("Rejestr praw: zgoda %s/%s kończy się przed początkiem." % (sid, use))
    if src["terms"] is None or event["terms_sha256"] != src["terms"]["terms_sha256"]:
        raise ValueError("Rejestr praw: zgoda %s/%s nie wskazuje ostatnio zaobserwowanych warunków." % (sid, use))
    if event["allowed"] and USE_CLASS[use] in OUTWARD:
        if event["basis"] != "OWNER_DECISION":
            raise ValueError("Rejestr praw: użycie redakcyjne i publiczne wyłącznie jawną decyzją właściciela (%s/%s)." % (sid, use))
        if event["terms_sha256"] is None:
            raise ValueError("Rejestr praw: zgoda zewnętrzna %s/%s wymaga warunków z dowodem (suma SHA-256)." % (sid, use))
    if event["basis"] == "VERIFIED_TERMS":
        verified = src["verified"]
        if verified is None or verified["terms_sha256"] != event["terms_sha256"]:
            raise ValueError("Rejestr praw: podstawa VERIFIED_TERMS bez weryfikacji tych warunków (%s)." % sid)
        if verified["perpetual"] and event["valid_until"] is not None:
            raise ValueError("Rejestr praw: sztuczny termin dla zweryfikowanej licencji bezterminowej (%s/%s)." % (sid, use))
        if not verified["perpetual"] and (event["valid_until"] is None or event["valid_until"] > verified["valid_until"]):
            raise ValueError("Rejestr praw: zgoda %s/%s wykracza poza termin licencji." % (sid, use))
    licence = src["licences"].get(event["terms_sha256"])
    if event["allowed"] and licence is not None and not licence["perpetual"] and (
            event["valid_until"] is None or event["valid_until"] > licence["valid_until"]):
        # GI-I01: termin użycia wynika z zatwierdzonych warunków — także decyzja właściciela nie wykracza poza licencję
        raise ValueError("Rejestr praw: zgoda %s/%s wykracza poza termin licencji %s tych warunków."
                         % (sid, use, licence["valid_until"]))


def evaluate(state, source_id, use, day):
    """Czy dane użycie źródła jest dozwolone w danym dniu. Blokuje tylko to użycie, którego dotyczy przyczyna."""
    src = state["sources"].get(source_id)
    record = src["permissions"].get(use) if src else None
    out = {"use": use, "class": USE_CLASS[use], "allowed": False}
    if record is None:
        return {**out, "reason": "NO_RECORD"}
    out.update(seq=record["seq"], decision_ref=record["decision_ref"])
    if record["kind"] == "REVOCATION":
        return {**out, "reason": "REVOKED"}
    out.update(basis=record["basis"], valid_until=record["valid_until"])
    if not record["allowed"]:
        return {**out, "reason": "DENIED"}
    if day < _day(record["valid_from"], "valid_from"):
        return {**out, "reason": "NOT_YET_VALID"}
    if record["valid_until"] is not None and day > _day(record["valid_until"], "valid_until"):
        return {**out, "reason": "EXPIRED"}
    licence = src["licences"].get(record["terms_sha256"])
    if licence is not None and not licence["perpetual"]:      # GI-I01: zgoda nie trwa dłużej niż licencja jej warunków
        out["licence_until"] = licence["valid_until"]
        if day > _day(licence["valid_until"], "valid_until"):
            return {**out, "reason": "LICENSE_EXPIRED"}
    if src["terms"]["terms_sha256"] != record["terms_sha256"] or record["seq"] < src["terms_since"]:   # GI-I02
        if USE_CLASS[use] in OUTWARD:           # na zewnątrz tylko na warunkach, które oceniono przy decyzji
            return {**out, "reason": "TERMS_CHANGED"}
        return {**out, "allowed": True, "reason": "ALLOWED_TERMS_CHANGED_REVIEW"}
    return {**out, "allowed": True, "reason": "ALLOWED"}


def class_status(state, source_id, day):
    result = {}
    for name, uses in USE_CLASSES.items():
        checks = {use: evaluate(state, source_id, use, day) for use in uses}
        granted = [use for use, check in checks.items() if check["allowed"]]
        result[name] = {"state": "ALLOWED" if len(granted) == len(uses) else "PARTIAL" if granted else "BLOCKED",
                        "uses": {use: check["reason"] for use, check in checks.items()}}
    return result


def watch(state, day, horizon_days=14):
    """Automatyczne wykrywanie: zgody wygasające w horyzoncie, wygasłe, zmienione warunki, warunki niezweryfikowane.
    error = dozwolone dotąd użycie zewnętrzne stanęło na zmienionych warunkach (wymaga działania); wygaśnięcie zgodnie
    z terminem to warning — samo użycie jest już zablokowane."""
    alerts = []
    for sid, src in sorted(state["sources"].items()):
        changed_reported = False
        for use in sorted(src["permissions"]):
            check = evaluate(state, sid, use, day)
            until = min(filter(None, (check.get("valid_until"), check.get("licence_until"))), default=None) \
                if check.get("valid_until") else None              # termin własny zgody, skrócony przez licencję
            if check["allowed"] and until:
                left = (_day(until, "valid_until") - day).days
                if left <= horizon_days:
                    alerts.append({"level": "warning", "code": "EXPIRING", "source_id": sid, "use": use,
                                   "valid_until": until, "days_left": left})
            elif check["reason"] == "EXPIRED":
                alerts.append({"level": "warning", "code": "EXPIRED", "source_id": sid, "use": use,
                               "valid_until": check["valid_until"]})
            elif check["reason"] == "TERMS_CHANGED":
                alerts.append({"level": "error", "code": "TERMS_CHANGED", "source_id": sid, "use": use})
                changed_reported = True
            if check["reason"] == "ALLOWED_TERMS_CHANGED_REVIEW" and not changed_reported:
                alerts.append({"level": "warning", "code": "TERMS_CHANGED_REVIEW", "source_id": sid,
                               "terms_sha256": src["terms"]["terms_sha256"]})
                changed_reported = True
        # R40: termin samej zweryfikowanej licencji — obecnych warunków i warunków, na których stoją zapisane zgody (GI-I01)
        shas = {src["terms"]["terms_sha256"]} | {record["terms_sha256"] for record in src["permissions"].values()
                                                 if record["kind"] == "PERMISSION" and record["allowed"]}
        ends = sorted({src["licences"][sha]["valid_until"] for sha in shas
                       if sha in src["licences"] and not src["licences"][sha]["perpetual"]})
        for end in ends:
            left = (_day(end, "valid_until") - day).days
            if left < 0:
                alerts.append({"level": "warning", "code": "LICENSE_EXPIRED", "source_id": sid, "valid_until": end})
            elif left <= horizon_days:
                alerts.append({"level": "warning", "code": "LICENSE_EXPIRING", "source_id": sid, "valid_until": end,
                               "days_left": left})
        if src["terms"] is not None and src["terms"]["terms_sha256"] is None:
            alerts.append({"level": "warning", "code": "TERMS_EVIDENCE_MISSING", "source_id": sid})
        if src["verified"] is None and any(
                record["kind"] == "PERMISSION" and record["allowed"] and record["basis"] == "CATALOG_IN_FORCE"
                for record in src["permissions"].values()):
            alerts.append({"level": "info", "code": "UNVERIFIED_TERMS", "source_id": sid,
                           "checked_at": src["terms"]["checked_at"]})
    return sorted(alerts, key=lambda alert: (_LEVELS[alert["level"]], alert["source_id"], alert.get("use", "")))


def ledger_report(state, day, used_sources, horizon_days=14, as_of=None):
    """Sekcja pakietu: stan klas użycia dla źródeł pakietu i alarmy całego rejestru (bez treści warunków).

    GI-I04: wiedza na chwilę known_as_of — domyślnie zamknięcie wydania `day` (edition_close). Zdarzenie zapisane później
    nie zmienia tego raportu. Jawne as_of po zamknięciu to rekonstrukcja z późniejszą wiedzą (knowledge
    LATER_RECONSTRUCTION). Pola sha256_read i events opisują odczytany plik (pochodzenie); wszystkie pozostałe są funkcją
    wyłącznie wiedzy na known_as_of i nie zmieniają się po dopisaniu późniejszych zdarzeń."""
    close = edition_close(day)
    as_of = close if as_of is None else _moment(as_of, "as_of")
    known = knowledge_at(state, as_of)
    sources = [{"source_id": sid, "classes": {name: status["state"] for name, status in class_status(known, sid, day).items()}}
               for sid in sorted(used_sources)]
    alerts = watch(known, day, horizon_days)
    return {"schema": LEDGER_SCHEMA, "sha256_read": state["sha256_read"], "events": state["events"],
            "edition_date": day.isoformat(), "horizon_days": horizon_days,
            "edition_close": close.strftime(_INSTANT_FORMAT), "known_as_of": as_of.strftime(_INSTANT_FORMAT),
            "knowledge": KNOWLEDGE[0] if as_of == close else KNOWLEDGE[1] if as_of < close else KNOWLEDGE[2],
            "events_known": known["events"], "head_known": known["head"],
            "allowed_sources": {name: sum(1 for row in sources if row["classes"][name] == "ALLOWED") for name in USE_CLASSES},
            "sources": sources, "alerts": alerts}


def private_permitted(state, day, as_of=None):
    """Źródła, których rekordy mogą trafić do prywatnej dostawy: zbieranie i prywatne użycie dozwolone w całości —
    według wiedzy na chwilę as_of (domyślnie zamknięcie wydania `day`)."""
    known = knowledge_at(state, edition_close(day) if as_of is None else as_of)
    return {sid for sid in known["sources"]
            if all(class_status(known, sid, day)[name]["state"] == "ALLOWED" for name in ("collection", "private_use"))}


def delivery_permitted(state, day):
    """Prywatna dostawa wydania `day`: źródła dozwolone według wiedzy na zamknięcie wydania, zawężone — nigdy
    rozszerzone — przez zdarzenia zapisane później (odwołanie po zamknięciu wstrzymuje źródło, późniejsza zgoda nie działa
    wstecz). Zwraca (dozwolone, wstrzymane wyłącznie na podstawie wiedzy późniejszej niż zamknięcie)."""
    at_close = private_permitted(state, day)
    latest = private_permitted(state, day, as_of=state["times"][-1]) if state["times"][-1] > edition_close(day) else at_close
    return at_close & latest, sorted(at_close - latest)


def public_permitted(adapters, rights_view, ledger, day, *, build_day=None):
    """GI-I10. Wspólna ocena dla eksportu lokalnego i chmurowego.
    Po zamknięciu wydania rejestr może jedynie zawęzić jego zakres (GI-I04).
    Przy generowaniu w innym dniu uwzględniamy także wygaśnięcie zgody."""
    if ledger is None:
        return set()
    known = knowledge_at(ledger, edition_close(day))
    private, _ = delivery_permitted(ledger, day)
    if build_day is not None and build_day != day:
        private &= private_permitted(ledger, build_day, as_of=ledger["times"][-1])
    allowed = {sid for sid, adapter in adapters.items()
               if sid in private and adapter.rights.public_projection == "ALLOW"
               and evaluate(known, sid, "public_display", day)["allowed"]
               and evaluate(ledger, sid, "public_display", day)["allowed"]
               and evaluate(ledger, sid, "public_display", build_day or day)["allowed"]}
    if rights_view is not None:
        allowed &= {p["source_id"] for p in rights_view["sources"] if p["stage"] == "PRODUCTION"}
    return allowed


def append_event(raw, event, at, actor):
    """Dopisuje jedno zdarzenie na końcu zweryfikowanego rejestru (numer i poprzednik liczone tutaj). Wejście nie jest
    zmieniane: przy błędzie (np. chwila spoza kalendarza, cofnięty czas) nie powstaje żadna nowa wersja."""
    _instant(at, "at")
    _text(actor, "actor")
    load_ledger(raw)
    lines = raw[:-1].split(b"\n")
    full = {**event, "seq": len(lines), "prev": sha256(lines[-1]).hexdigest(), "at": at, "actor": actor}
    new = raw + canonical(full).encode() + b"\n"
    check_extension(raw, new)
    return new


RECORDABLE = frozenset({"TERMS_OBSERVED", "TERMS_VERIFIED", "PERMISSION", "REVOCATION"})


def record_event(raw, event, at, actor):
    """Jawny zapis jednego zdarzenia (obserwacja, weryfikacja, decyzja, odwołanie) z pełną walidacją rejestru.
    Nie nadaje niczego sam: zgoda redakcyjna/publiczna nadal tylko decyzją właściciela na warunkach z dowodem,
    VERIFIED_TERMS tylko po weryfikacji tych warunków, a stan z katalogu (CATALOG_IN_FORCE) tylko w bootstrapie."""
    if not isinstance(event, dict) or event.get("kind") not in RECORDABLE:
        raise ValueError("Rejestr praw: zapis tylko zdarzeń %s." % ", ".join(sorted(RECORDABLE)))
    if set(event) & (_COMMON - {"kind"}):
        raise ValueError("Rejestr praw: pola %s nadaje zapis, nie zdarzenie." % ", ".join(sorted(_COMMON - {"kind"})))
    return append_event(raw, event, at, actor)


def observe_terms(raw, source_id, url, terms_bytes, checked_at, at, actor):
    """Automatyczna obserwacja warunków źródła z pobranego dokumentu. Zapisuje TERMS_OBSERVED tylko wtedy, gdy suma
    różni się od ostatnio zaobserwowanej (idempotentnie). Ocena, uznanie autorstwa i obowiązki przechodzą bez zmian
    z poprzedniej obserwacji; skutki zmiany liczy silnik: użycia zewnętrzne stają (TERMS_CHANGED), wewnętrzne trwają
    z alarmem przeglądu, weryfikacja poprzednich warunków przestaje obowiązywać. Niczego nie nadaje."""
    state = load_ledger(raw)
    src = state["sources"].get(source_id)
    if src is None or src["terms"] is None:
        raise ValueError("Rejestr praw: pierwszą obserwację nowego źródła zapisuje się jawnie (append), nie automatycznie.")
    digest = sha256(terms_bytes).hexdigest()
    if src["terms"]["terms_sha256"] == digest and src["terms"]["url"] == url:
        return raw, False
    previous = src["terms"]
    event = {"kind": "TERMS_OBSERVED", "source_id": source_id, "url": url, "terms_sha256": digest,
             "checked_at": checked_at, "assessment": previous["assessment"], "attribution": previous["attribution"],
             "obligations": previous["obligations"], "basis_kind": previous["basis_kind"],
             "evidence": "automatic-fetch:%s@sha256:%s (poprzednio %s)" % (url, digest, previous["terms_sha256"] or "brak sumy")}
    return append_event(raw, event, at, actor), True


def verify_bootstrap(raw, catalog_raw, expected_sha):
    """Początek rejestru musi być dokładnie bootstrapem z przypiętego katalogu (ten sam czas i wykonawca nagłówka)."""
    lines = raw[:-1].split(b"\n")
    first = json.loads(lines[0])
    expected = bootstrap_ledger(catalog_raw, expected_sha, first["at"], first["actor"])
    block = 0                     # długość bloku bootstrapu tak, jak liczy ją fold (ten sam czas i wykonawca nagłówka)
    for line in lines:
        event = json.loads(line)
        if event["at"] != first["at"] or event["actor"] != first["actor"]:
            break
        block += 1
    if not raw.startswith(expected) or block != expected.count(b"\n"):
        raise ValueError("Rejestr praw: blok bootstrapu nie odpowiada przypiętemu katalogowi.")
    return block


def bootstrap_ledger(catalog_raw, expected_sha, at, actor):
    """Pierwsza wersja rejestru z katalogu sd-ecosystem-rights/1: obserwacje warunków każdego źródła i stan
    obowiązujący dla zbierania i prywatnego użycia (profile PRODUCTION). Żadnych zgód redakcyjnych ani publicznych,
    żadnych weryfikacji — tych katalog nie zawiera i silnik ich nie wymyśla."""
    _instant(at, "at")
    if sha256(catalog_raw).hexdigest() != expected_sha:
        raise ValueError("Katalog praw GI nie zgadza się z przypiętą sumą.")
    catalog = json.loads(catalog_raw)
    if catalog.get("schema") != CATALOG_SCHEMA or catalog.get("active_owner_decisions") != []:
        raise ValueError("Bootstrap tylko z katalogu bez aktywnych decyzji (decyzje wpisuje się jawnie).")
    version = _text(catalog.get("version"), "version")
    events = [{"kind": "LEDGER", "schema": LEDGER_SCHEMA,
               "note": "Bootstrap z %s %s (sha256 %s): obserwacje warunków i stan obowiązujący zbierania oraz prywatnego "
                       "użycia; zero zgód redakcyjnych i publicznych, zero weryfikacji." % (CATALOG_SCHEMA, version, expected_sha)}]
    for profile in sorted(catalog["gi_profiles"], key=lambda item: item["source_id"]):
        sid, terms = profile["source_id"], profile["publisher_terms"]
        events.append({"kind": "TERMS_OBSERVED", "source_id": sid, "url": terms["url"], "terms_sha256": terms["sha256"],
                       "checked_at": terms["checked_at"],
                       "assessment": {use: text for use, text in (terms.get("assessment") or {}).items() if use in USE_CLASS},
                       "attribution": profile.get("attribution") or "", "obligations": profile.get("obligations") or "",
                       "basis_kind": profile.get("basis") or "",
                       "evidence": "%s@sha256:%s#%s%s" % (CATALOG_SCHEMA, expected_sha, sid,
                                                          "" if terms["sha256"] else " (katalog: brak sumy warunków)")})
        if profile["stage"] != "PRODUCTION":
            continue
        for use in sorted(set(profile["in_force_today"]["allowed"])):
            if use in USE_CLASS and USE_CLASS[use] not in OUTWARD:
                events.append({"kind": "PERMISSION", "source_id": sid, "use": use, "allowed": True,
                               "basis": "CATALOG_IN_FORCE", "decision_ref": "%s:in_force_today" % version,
                               "terms_sha256": terms["sha256"], "valid_from": terms["checked_at"], "valid_until": None,
                               "conditions": profile.get("obligations") or ""})
    lines, prev = [], GENESIS
    for seq, event in enumerate(events):
        line = canonical({**event, "seq": seq, "prev": prev, "at": at, "actor": actor})
        lines.append(line)
        prev = sha256(line.encode()).hexdigest()
    raw = ("\n".join(lines) + "\n").encode()
    load_ledger(raw)
    return raw


def main(argv=None):
    import argparse
    from pathlib import Path

    parser = argparse.ArgumentParser(description="Rejestr praw źródeł GI (sd-source-rights-ledger/1).")
    sub = parser.add_subparsers(dest="command", required=True)
    boot = sub.add_parser("bootstrap", help="Pierwsza wersja rejestru z katalogu (wynik na stdout).")
    boot.add_argument("--catalog", type=Path, required=True)
    boot.add_argument("--catalog-sha256", required=True)
    boot.add_argument("--at", required=True)
    boot.add_argument("--actor", required=True)
    for name in ("check", "watch", "append", "observe"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--ledger", type=Path, required=True)
        cmd.add_argument("--sha256", required=True)
        if name in ("check", "watch"):
            cmd.add_argument("--previous", type=Path, help="Poprzednia przypięta wersja: nowa musi ją przedłużać.")
        if name == "check":
            cmd.add_argument("--catalog", type=Path, help="Katalog, z którego powstał bootstrap (porównanie bajt w bajt).")
            cmd.add_argument("--catalog-sha256")
        if name == "watch":
            cmd.add_argument("--date", type=date.fromisoformat, required=True)
            cmd.add_argument("--horizon-days", type=int, default=14)
            cmd.add_argument("--as-of", help="Chwila wiedzy RRRR-MM-DDTGG:MM:SSZ (domyślnie zamknięcie wydania --date); "
                                             "późniejsza = jawnie oznaczona rekonstrukcja.")
        if name in ("append", "observe"):
            cmd.add_argument("--at", required=True)
            cmd.add_argument("--actor", required=True)
            cmd.add_argument("--out", type=Path, required=True, help="Nowa wersja rejestru (stara zostaje nietknięta).")
        if name == "append":
            cmd.add_argument("--event", type=Path, required=True, help="Jedno zdarzenie JSON bez seq/prev/at/actor.")
        if name == "observe":
            cmd.add_argument("--source-id", required=True)
            cmd.add_argument("--url", required=True)
            cmd.add_argument("--terms-file", type=Path, required=True)
            cmd.add_argument("--checked-at", required=True)
    args = parser.parse_args(argv)
    if args.command == "bootstrap":
        import sys

        sys.stdout.buffer.write(bootstrap_ledger(args.catalog.read_bytes(), args.catalog_sha256, args.at, args.actor))
        return 0
    raw = args.ledger.read_bytes()
    if sha256(raw).hexdigest() != args.sha256:
        raise SystemExit("Rejestr praw nie zgadza się z przypiętą sumą.")
    if args.command in ("append", "observe"):
        if args.out.resolve() == args.ledger.resolve():
            raise SystemExit("Nowa wersja rejestru musi trafić do innego pliku niż przypięta.")
        if args.command == "append":
            new, changed = record_event(raw, json.loads(args.event.read_bytes(), object_pairs_hook=_strict_object,
                                                        parse_constant=_reject_constant), args.at, args.actor), True
        else:
            new, changed = observe_terms(raw, args.source_id, args.url, args.terms_file.read_bytes(), args.checked_at,
                                         args.at, args.actor)
        check_extension(raw, new)
        args.out.write_bytes(new)
        print(json.dumps({"changed": changed, "events": new.count(b"\n"), "sha256": sha256(new).hexdigest()}))
        return 0
    state = check_extension(args.previous.read_bytes(), raw) if args.previous else load_ledger(raw)
    if args.command == "check":
        if bool(args.catalog) != bool(args.catalog_sha256):
            raise SystemExit("Katalog i jego suma SHA-256 są wymagane razem.")
        bootstrap = verify_bootstrap(raw, args.catalog.read_bytes(), args.catalog_sha256) if args.catalog else None
        print(json.dumps({"schema": LEDGER_SCHEMA, "sha256_read": state["sha256_read"], "events": state["events"],
                          "sources": len(state["sources"]), "bootstrap_events": bootstrap}, ensure_ascii=False))
        return 0
    report = ledger_report(state, args.date, [], args.horizon_days, as_of=args.as_of)
    alerts = report["alerts"]
    print(json.dumps({"date": args.date.isoformat(), **{key: report[key] for key in (
        "edition_close", "known_as_of", "knowledge", "events_known")}, "events": state["events"], "alerts": alerts},
                     ensure_ascii=False))
    return 1 if any(alert["level"] == "error" for alert in alerts) else 0


if __name__ == "__main__":
    import sys
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")      # zachodnia strona kodowa Windows nie ma polskich liter
    raise SystemExit(main())
