"""Build a pending, delivery-specific view of the shared rights catalog."""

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
    if not record_sources <= allowed_sources:
        raise ValueError("Paczka GI zawiera rekord bez zgodnego produkcyjnego profilu praw.")
    data = {
        **view, "generation": snapshot["gi_generation"],
        "feed_sha256": snapshot["feed_sha256"], "payload_sha256": sha256(payload).hexdigest(),
    }
    return (json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode()


def verify_sidecar(raw, payload):
    if seal(json.loads(raw), payload) != raw:
        raise ValueError("Widok praw GI nie odpowiada dokładnej generacji, feedowi lub treści paczki.")
