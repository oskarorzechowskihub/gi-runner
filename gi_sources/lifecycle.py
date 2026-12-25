"""Legislative lifecycle (contract gi-legislative-lifecycle/1): one ordered list of phases for a Sejm process.

The phases keep apart what the sources keep apart: a government announcement (wykaz prac RM), a project adopted by the
Council of Ministers, the Sejm print, the work in the Sejm, the vote, the Senate, the President's signature or veto,
the publication in Dziennik Ustaw or Monitor Polski and the entry into force. Every phase says where its status comes from
(source id, stage name or identifier) and never infers a later phase from an earlier one: a law "passed" by the Sejm is not
"signed", a signed law is not "published" until ELI says so. Dziennik Ustaw names the day of the entry into force in advance:
until that day comes the phase is PENDING, with its date. The phases of a law alone (Senate, President) are NOT_APPLICABLE
to a process that is certainly not a law. Nothing here fetches data; it reads the normalized store.
"""
from __future__ import annotations

from datetime import date, datetime
from typing import Any, Mapping, Sequence

from .adapter import WARSAW

CONTRACT = "gi-legislative-lifecycle/1"

PHASES = (
    ("ANNOUNCED", "Zapowiedź w wykazie prac Rady Ministrów"),
    ("GOVERNMENT_ADOPTED", "Projekt przyjęty przez Radę Ministrów"),
    ("SUBMITTED", "Projekt wpłynął do Sejmu"),
    ("PRINT", "Druk sejmowy"),
    ("SEJM_WORK", "Przebieg prac w Sejmie (czytania, komisje)"),
    ("SEJM_VOTE", "Głosowanie końcowe w Sejmie"),
    ("SENATE", "Senat"),
    ("TO_PRESIDENT", "Ustawa przekazana Prezydentowi"),
    ("PRESIDENT_DECISION", "Podpis albo weto Prezydenta"),
    ("PUBLICATION", "Ogłoszenie w Dzienniku Ustaw (ELI)"),
    ("IN_FORCE", "Wejście w życie"),
)
LABELS = dict(PHASES)
MONITOR_POLSKI = "Ogłoszenie w Monitorze Polskim (ELI)"          # ustawy mają w ELI „DU/…”, uchwały Sejmu „MP/…”
# Procesy, które na pewno nie są ustawą: kod rodzaju dokumentu z API Sejmu, a gdy go nie ma, początek nazwy rodzaju.
NOT_A_LAW_CODES = {"DRAFT_RESOLUTION", "CONSTITUTIONAL_TRIBUNAL_RULING"}
NOT_A_LAW_KINDS = ("projekt uchwały", "wniosek", "informacja", "sprawozdanie", "zawiadomienie", "lista kandydatów")
WORK_TYPES = {"ReadingReferral", "Reading", "SejmReading", "CommitteeWork", "Opinion", "GovermentPosition",
              "GovernmentPosition", "SenatePositionConsideration", None, ""}
SEJM_SOURCE = "sejm-legislative-processes"
GOV_SOURCE = "gov-rm-legislative-agenda"
ELI_SOURCE = "sejm-eli-legal-acts"
VOTE_SOURCE = "sejm-votings"


def latest_stage(stages: Sequence[Mapping[str, Any]] | None) -> Mapping[str, Any] | None:
    """Ostatni etap procesu: etap z najpóźniejszą datą. Kilka etapów z tą samą datą (II i III czytanie jednego dnia,
    praca komisji nad stanowiskiem Senatu i jego rozpatrzenie) — ostatni w kolejności źródła spośród etapów najwyższego
    poziomu tego dnia; etap podrzędny ("Skierowanie", "Sprawozdanie komisji") tylko wtedy, gdy tego dnia nie ma etapu
    nadrzędnego. Wcześniej brany był pierwszy z równych dat: "II czytanie — niezwłocznie przystąpiono do III czytania"
    zamiast "III czytanie — uchwalono"."""
    dated = [stage for stage in stages or () if isinstance(stage, Mapping) and isinstance(stage.get("date"), str)
             and stage["date"]]
    if not dated:
        return None
    latest = max(stage["date"] for stage in dated)
    same_day = [stage for stage in dated if stage["date"] == latest]

    def depth(stage: Mapping[str, Any]) -> int:
        return stage["depth"] if isinstance(stage.get("depth"), int) else 0

    level = min(depth(stage) for stage in same_day)
    return [stage for stage in same_day if depth(stage) == level][-1]


def _phase(code: str, state: str, *, label: str | None = None, date: str | None = None, source_id: str | None = None,
           **evidence: Any) -> dict[str, Any]:
    return {"phase": code, "label": label or LABELS[code], "state": state, "date": date, "source_id": source_id,
            "evidence": {k: v for k, v in evidence.items() if v not in (None, "", [], {})}}


def build_lifecycle(process: Mapping[str, Any], *, government: Sequence[Mapping[str, Any]] = (),
                    government_ids: Sequence[str] = (), acts: Sequence[Mapping[str, Any]] = (),
                    votings: Sequence[Mapping[str, Any]] = (), today: date | None = None) -> dict[str, Any]:
    """process: store record of a sejm_process (payload parsed); government: linked RM agenda records;
    government_ids: identifiers named by the Sejm without a fetched RM record; acts: ELI records linked by PUBLISHED_AS;
    votings: [{"canonical_id", "stage", "date"}] linked by DECIDED_IN_VOTING; today: the Polish day the phases describe."""
    payload = process["payload"]
    top = [s for s in payload.get("stages") or [] if s.get("depth") == 0]
    by_type: dict[str, list[Mapping[str, Any]]] = {}
    for stage in top:
        by_type.setdefault(stage.get("type") or "", []).append(stage)
    doc_type = (payload.get("document_type") or "").casefold()
    governmental = "rządow" in doc_type or bool(government) or bool(government_ids)
    phases: list[dict[str, Any]] = []

    # 1–2: government agenda (only for government projects; others are NOT_APPLICABLE, not "missing")
    if government:
        rm = sorted(government, key=lambda r: r.get("published_at") or "")[0]
        phases.append(_phase("ANNOUNCED", "CONFIRMED", date=(rm.get("published_at") or "")[:10] or None, source_id=GOV_SOURCE,
                             identifier=rm.get("canonical_id"), url=rm.get("document_url")))
        state = {"ADOPTED": "CONFIRMED", "ACTIVE": "PENDING", "WITHDRAWN": "WITHDRAWN"}.get(rm.get("status") or "", "NOT_IN_SOURCE")
        phases.append(_phase("GOVERNMENT_ADOPTED", state, date=rm.get("occurred_at") if state == "CONFIRMED" else None,
                             source_id=GOV_SOURCE, identifier=rm.get("canonical_id"), rm_status=rm.get("status")))
    elif government_ids:
        note = ("Sejm podaje numer projektu rządowego (RM-0610-…), a wykaz prac RM numeruje pozycje inaczej (UD…, ID…). "
                "Wiarygodne powiązanie wymaga RCL, którego robots.txt zabrania automatom — GI nie łączy po podobieństwie tytułów. "
                "Odsyłacz RCL otwiera czytelnik.")
        phases.append(_phase("ANNOUNCED", "IDENTIFIER_ONLY", source_id=SEJM_SOURCE, identifier=list(government_ids),
                             url=payload.get("rcl_url"), note=note))
        phases.append(_phase("GOVERNMENT_ADOPTED", "IDENTIFIER_ONLY", source_id=SEJM_SOURCE, identifier=list(government_ids),
                             url=payload.get("rcl_url"), note="Projekt rządowy wniesiony do Sejmu — data przyjęcia przez RM nie jest "
                             "podana w danych Sejmu."))
    else:
        state = "NOT_IN_SOURCE" if governmental else "NOT_APPLICABLE"
        phases.append(_phase("ANNOUNCED", state, note="Projekt spoza wykazu RM (poselski, senacki, obywatelski, prezydencki)."
                             if state == "NOT_APPLICABLE" else "Brak identyfikatora RM w danych Sejmu."))
        phases.append(_phase("GOVERNMENT_ADOPTED", state))

    start = (by_type.get("Start") or [None])[0]
    phases.append(_phase("SUBMITTED", "CONFIRMED" if start else "NOT_IN_SOURCE", date=start.get("date") if start else
                         payload.get("process_start_date"), source_id=SEJM_SOURCE, stage=start.get("name") if start else None))
    phases.append(_phase("PRINT", "CONFIRMED", date=payload.get("document_date"), source_id=SEJM_SOURCE,
                         identifier="druk " + str(payload.get("number")), url=process.get("document_url")))

    # Prace w Sejmie przed głosowaniem końcowym = etapy przed stanowiskiem Senatu. Etapy po nim („Praca w komisjach nad
    # stanowiskiem Senatu”, rozpatrzenie stanowiska) dawały fazie SEJM_WORK datę późniejszą niż głosowanie i Senat
    # (43 z 206 procesów); są dowodem fazy SENATE.
    senate_at = next((i for i, s in enumerate(top) if s.get("type") == "SenatePosition"), len(top))
    work = [s for s in top[:senate_at] if (s.get("type") or "") in WORK_TYPES and (s.get("type") or "") != "SenatePositionConsideration"]
    after_senate = [{"name": s.get("name"), "date": s.get("date")} for s in top[senate_at + 1:] if (s.get("type") or "") in WORK_TYPES]
    # Etap „Uchwalono” (End) mają ustawy. Uchwałę kończy decyzja „uchwalono” w czytaniu, a wniosku, informacji ani sprawozdania nie
    # kończy żaden etap: z procesu wiadomo wtedy tylko, że go zamknięto. Zamknięty nie jest ani „w toku”, ani przed głosowaniem.
    end = (by_type.get("End") or [None])[-1] or next(
        (s for s in by_type.get("SejmReading") or [] if (s.get("decision") or "").casefold() == "uchwalono"), None)
    closed = payload.get("closure_date") or payload.get("passed")
    work_state = "CONFIRMED" if end or (closed and work) else "NOT_IN_SOURCE" if closed else "IN_PROGRESS" if work else "NOT_REACHED"
    phases.append(_phase("SEJM_WORK", work_state, date=max((s["date"] for s in work if s.get("date")), default=None),
                         source_id=SEJM_SOURCE, stages=len(work), last_stage=work[-1]["name"] if work else None))

    if end:
        decision = (end.get("decision") or end.get("name") or "")
        rejected = "odrzuc" in decision.casefold()
        # The "Uchwalono" stage often has no date; the third-reading stage that precedes it carries the vote date.
        third = [s for s in top if s.get("date") and (s.get("type") == "SejmReading") and "III czytanie" in (s.get("name") or "")]
        vote_date, basis = end.get("date"), "data etapu „%s”" % end.get("name")
        if not vote_date and third:
            vote_date, basis = third[-1]["date"], "data etapu „III czytanie na posiedzeniu Sejmu” (etap „Uchwalono” bez daty)"
        phases.append(_phase("SEJM_VOTE", "REJECTED" if rejected else "CONFIRMED", date=vote_date, source_id=SEJM_SOURCE,
                             stage=end.get("name"), decision=end.get("decision"), date_basis=basis if vote_date else None,
                             votings=[v["canonical_id"] for v in votings], votings_source=VOTE_SOURCE if votings else None))
    else:
        # NOT_IN_SOURCE: źródło nie podaje tego etapu ani jego daty, a dzień zamknięcia procesu nie jest dniem głosowania.
        state = "NOT_REACHED" if not closed else "CLOSED_WITHOUT_ADOPTION" if payload.get("passed") is False else "NOT_IN_SOURCE"
        phases.append(_phase("SEJM_VOTE", state, date=payload.get("closure_date") if state == "CLOSED_WITHOUT_ADOPTION" else None,
                             source_id=SEJM_SOURCE, votings=[v["canonical_id"] for v in votings]))

    # Gdy wyniku nie ma w źródle, nie wiadomo też, czy będą dalsze etapy: „nieosiągnięty” zapowiadałby Senat i podpis.
    later = "NOT_IN_SOURCE" if phases[-1]["state"] == "NOT_IN_SOURCE" else "NOT_REACHED"
    # Uchwała, wniosek, informacja ani sprawozdanie nie idą do Senatu i Prezydenta; proces nieznanego rodzaju może tam pójść.
    # Wyjątek: Sejm powołuje za zgodą Senatu m.in. Prezesa NIK i Rzecznika Praw Obywatelskich, a Prezesa IPN także za nią odwołuje.
    # O jakie stanowisko chodzi, mówi tylko tytuł wniosku, więc „nie dotyczy” byłoby przy takich wnioskach domysłem.
    code, title = payload.get("document_type_code"), (process.get("title") or "").casefold()
    not_a_law = code in NOT_A_LAW_CODES or (code != "BILL" and doc_type.startswith(NOT_A_LAW_KINDS))
    appointment = doc_type.startswith("lista kandydatów") or (doc_type.startswith("wniosek") and ("powoła" in title or "odwoła" in title))
    law_only = "NOT_APPLICABLE" if not_a_law else later
    senate = by_type.get("SenatePosition") or []
    phases.append(_phase("SENATE", "CONFIRMED" if senate else later if appointment else law_only,
                         date=senate[-1].get("date") if senate else None,
                         source_id=SEJM_SOURCE, stage=senate[-1].get("name") if senate else None,
                         decision=senate[-1].get("decision") if senate else None, sejm_after_senate=after_senate))
    to_president = by_type.get("ToPresident") or []
    phases.append(_phase("TO_PRESIDENT", "CONFIRMED" if to_president else law_only,
                         date=to_president[-1].get("date") if to_president else None, source_id=SEJM_SOURCE))
    signed, veto = by_type.get("PresidentSignature") or [], by_type.get("Veto") or []
    if veto:
        phases.append(_phase("PRESIDENT_DECISION", "VETOED", date=veto[-1].get("date"), source_id=SEJM_SOURCE, stage=veto[-1].get("name")))
    elif signed:
        phases.append(_phase("PRESIDENT_DECISION", "SIGNED", date=signed[-1].get("date"), source_id=SEJM_SOURCE, stage=signed[-1].get("name")))
    else:
        phases.append(_phase("PRESIDENT_DECISION", "PENDING" if to_president else law_only, source_id=SEJM_SOURCE))

    act = sorted(acts, key=lambda a: a.get("published_at") or "")[0] if acts else None
    eli = act.get("canonical_id") if act else "eli:" + payload["eli"] if payload.get("eli") else None
    journal = MONITOR_POLSKI if (eli or "").startswith("eli:MP/") else None
    if act:
        phases.append(_phase("PUBLICATION", "CONFIRMED", label=journal, date=act.get("published_at"), source_id=ELI_SOURCE,
                             identifier=eli, url=act.get("document_url")))
        starts, day = act.get("effective_from"), (today or datetime.now(WARSAW).date()).isoformat()
        phases.append(_phase("IN_FORCE", "NOT_STATED_IN_SOURCE" if not starts else "PENDING" if starts > day else "CONFIRMED",
                             date=starts, source_id=ELI_SOURCE, identifier=eli))
    else:
        reached = bool(signed) and not veto
        # Zamknięta sprawa, która nie jest ustawą, nie czeka już na ogłoszenie: bez ELI źródło go po prostu nie podaje.
        missing = "NOT_IN_SOURCE" if not_a_law and closed else later
        phases.append(_phase("PUBLICATION", "IDENTIFIER_ONLY" if eli else ("PENDING" if reached else missing), label=journal,
                             source_id=SEJM_SOURCE if eli else ELI_SOURCE, identifier=eli))
        phases.append(_phase("IN_FORCE", "NOT_STATED_IN_SOURCE" if eli else missing, source_id=ELI_SOURCE))

    done = [p for p in phases if p["state"] in ("CONFIRMED", "SIGNED", "VETOED", "REJECTED", "WITHDRAWN", "CLOSED_WITHOUT_ADOPTION")]
    current = done[-1] if done else None
    return {"contract": CONTRACT, "process_id": process["canonical_id"], "governmental": governmental,
            "current_phase": current["phase"] if current else None,
            "current_label": current["label"] if current else None,
            "current_state": current["state"] if current else None,
            "current_date": current["date"] if current else None,
            "phases": phases,
            "rule": "Każdy etap ma własne źródło; późniejszy etap nigdy nie jest wnioskowany z wcześniejszego."}
