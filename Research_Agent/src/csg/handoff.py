"""Whether a company's research is sound enough to act on automatically.

Two decisions use it: automatic qualification, and whether a company is
reported ready for the Outreach hand-off. Contacts alone never make a company
ready. A company that is held is left for a person to review; nothing here
changes a score, a stored record or the qualification criteria applied to
the companies that pass.

The evidence thresholds are the ones the research quality report uses for
"usable with review".
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable, Optional

from . import db, evidence_strength, snapshots
from .models import Company, JobPosting
from .nav_labels import is_navigation_label

MIN_CORE_COVERAGE = 0.75
MIN_SUPPORTED_SHARE = 0.40
_ACCEPTED = ("accepted_and_mapped", "carried_forward")


def _reason(code: str, detail: str) -> dict[str, str]:
    return {"code": code, "detail": detail}


def research_reasons(company: Company) -> list[dict[str, str]]:
    """Why the stored company research is not adequate evidence."""
    data = company.model_dump(mode="json")
    outcomes = data.get("research_outcomes") or {}
    status = {name: (row or {}).get("status") for name, row in outcomes.items()
              if not name.startswith("_") and isinstance(row, dict)}
    applicable = [f for f in evidence_strength.CORE_FIELDS if status.get(f) != "not_applicable"]
    # Reading the cited pages can refute an accepted field; it then counts
    # neither as covered nor as supported.
    refuted = {f: found for f, s in status.items() if s in _ACCEPTED
               and (found := evidence_strength.page_refutation(data, f))}
    accepted_core = [f for f in applicable if status.get(f) in _ACCEPTED and f not in refuted]
    coverage = len(accepted_core) / len(applicable) if applicable else 0.0
    accepted = [f for f, s in status.items() if s in _ACCEPTED]
    classes = {f: evidence_strength.accepted_field_strength(data, f) for f in accepted}
    supported = (sum(c in evidence_strength.SUPPORTED_CLASSES for c in classes.values()) / len(classes)
                 if classes else 0.0)
    reasons = []
    if coverage < MIN_CORE_COVERAGE:
        missing = sorted(set(applicable) - set(accepted_core))
        reasons.append(_reason("research_coverage_low",
                               f"{len(accepted_core)} of {len(applicable)} core facts are verified; "
                               f"missing: {', '.join(missing)}"))
    if supported < MIN_SUPPORTED_SHARE:
        dated = sorted(f for f, c in classes.items() if c == "historical_only")
        reasons.append(_reason("research_evidence_weak",
                               f"only {supported:.0%} of verified facts rest on authoritative or "
                               "confirmed sources"
                               + (f"; stated only by out-of-date sources: {', '.join(dated)}"
                                  if dated else "")))
    contradicted = sorted(f for f, found in refuted.items() if found == "contradicted")
    if contradicted:
        reasons.append(_reason("research_contradicted_by_source",
                               f"the cited page disagrees with the stored: {', '.join(contradicted)}"))
    navigation = sorted(f for f, c in classes.items() if c == "navigation_text")
    if navigation:
        reasons.append(_reason("navigation_text_in_research",
                               f"website menu text is stored as: {', '.join(navigation)}"))
    return reasons


def job_data_reasons(company: Company, current: Iterable[JobPosting]) -> list[dict[str, str]]:
    """Unresolved conflicts in the hiring data. Missing data is not a conflict."""
    current = list(current)
    junk = [p.title for p in current if is_navigation_label(p.title)]
    if junk:
        return [_reason("job_data_conflict", f"menu labels are counted as jobs: {', '.join(junk[:3])}")]
    if current:
        return []
    open_roles = (company.research_outcomes or {}).get("open_roles") or {}
    if "conflict:" in (company.job_discovery_notes or ""):
        return [_reason("job_data_conflict", company.job_discovery_notes or "")]
    if company.hiring_signal in ("none", "confirmed") and open_roles.get("status") in _ACCEPTED \
            and open_roles.get("value"):
        return [_reason("job_data_conflict",
                        "research reports open roles but no current posting was confirmed")]
    return []


def hold_reasons(conn: Any, company: Company, score_row: Optional[dict[str, Any]],
                 run_id: Optional[str] = None) -> list[dict[str, str]]:
    """Why this scored company must not be qualified or handed off automatically."""
    reasons = []
    if snapshots.lineage_missing(score_row):
        reasons.append(_reason("score_lineage_missing", "the score's input snapshot was not recorded"))
    reasons += research_reasons(company)
    reasons += job_data_reasons(company, db.get_validated_postings(conn, company.domain, run_id=run_id))
    return reasons


# Company facts a qualification summary may cite. People are left out: naming
# them is not needed to describe a hiring need.
_CITABLE_FIELDS = ("industry", "description", "services", "employee_range", "revenue", "funding",
                   "parent_company", "technology_stack", "growth_signals", "hiring_trends")


def citable_facts(company: Optional[Company]) -> Optional[dict[str, Any]]:
    """Research strong enough to inform a qualification: accepted fields on
    authoritative or confirmed evidence, plus what current postings state."""
    if company is None:
        return None
    data = company.model_dump(mode="json")
    outcomes = data.get("research_outcomes") or {}
    facts = []
    for name in _CITABLE_FIELDS:
        outcome = outcomes.get(name) or {}
        if outcome.get("status") not in _ACCEPTED:
            continue
        if evidence_strength.accepted_field_strength(data, name) not in evidence_strength.SUPPORTED_CLASSES:
            continue
        evidence = evidence_strength._field_evidence(data, name, outcome)
        values = evidence_strength._field_values(outcome, evidence, name)
        source = next((e.get("source_url") for e in evidence if e.get("source_url")), None)
        if values and source:
            facts.append({"field": name, "values": [v[:240] for v in values[:4]], "source_url": source})
    jobs = outcomes.get("_job_intelligence") or {}
    hiring = {key: jobs[key] for key in ("open_roles", "technical_roles", "practice_areas",
                                         "open_over_60_days") if key in jobs}
    if jobs.get("technologies"):
        hiring["technologies"] = [{"name": t["name"], "postings": t["postings"]}
                                  for t in jobs["technologies"][:10]]
    if not facts and not hiring:
        return None
    return {**({"facts": facts} if facts else {}), **({"from_current_postings": hiring} if hiring else {})}


@dataclass(frozen=True)
class Decision:
    ready: bool
    reasons: list[dict[str, str]]

    def payload(self) -> dict[str, Any]:
        return {"ready": self.ready, "reasons": self.reasons}


def decide(conn: Any, *, run_id: Optional[str], company: Optional[Company],
           score_row: Optional[dict[str, Any]], qualification: Optional[dict[str, Any]],
           contacts: Iterable[dict[str, Any]]) -> Decision:
    """Ready for Outreach in this run, with every reason if not."""
    reasons = []
    if not any(c.get("email") for c in contacts):
        reasons.append(_reason("no_contact_email", "no contact with an email address"))
    if score_row is None:
        reasons.append(_reason("not_scored_in_run",
                               "this run did not score the company (a matched company is not "
                               "handed over again)"))
    elif score_row.get("disqualified") or (score_row.get("metrics") or {}).get("disqualified"):
        reasons.append(_reason("disqualified", "the company is disqualified"))
    if qualification is None:
        reasons.append(_reason("not_qualified_in_run", "the company is not qualified in this run"))
    if company is None:
        reasons.append(_reason("company_missing", "no stored company record"))
    else:
        reasons += hold_reasons(conn, company, score_row, run_id)
    return Decision(not reasons, reasons)


# --- releasing contacts ---------------------------------------------------------
# Seeing a contact (a person reviewing in the Dashboard) and releasing one to
# Outreach are separate. The hand-off responses carry addresses only for a
# company that is ready; review has a route of its own.

WITHHELD = "[withheld: company held for review]"


@dataclass(frozen=True)
class Release:
    decision: Decision
    contacts: list[dict[str, Any]]     # what a hand-off artifact may carry
    blocked: Optional[dict[str, Any]]  # set when stored contacts are being withheld


def release(conn: Any, *, run_id: Optional[str], company: Optional[Company],
            score_row: Optional[dict[str, Any]], qualification: Optional[dict[str, Any]],
            contacts: Iterable[dict[str, Any]],
            lineage_row: Optional[dict[str, Any]] = None) -> Release:
    """Decide readiness and which contacts leave with it: all of them for a
    ready company, none otherwise. ``lineage_row`` is the company's latest
    score, which decides lineage for a run that has no score of its own."""
    contacts = list(contacts)
    decision = decide(conn, run_id=run_id, company=company, score_row=score_row,
                      qualification=qualification, contacts=contacts)
    unrecorded = bool(contacts) and snapshots.lineage_missing(score_row or lineage_row)
    if unrecorded and not any(r["code"] == "score_lineage_missing" for r in decision.reasons):
        decision = Decision(False, [_reason("score_lineage_missing",
                                            "the score's input snapshot was not recorded"),
                                    *decision.reasons])
    if decision.ready or not contacts:
        return Release(decision, contacts if decision.ready else [], None)
    codes = [r["code"] for r in decision.reasons]
    return Release(decision, [], {
        "reason": "score_lineage_missing" if unrecorded else codes[0], "reasons": codes,
        "contacts_withheld": len(contacts)})


def redact_addresses(payload: Any, addresses: Iterable[str]) -> Any:
    """Remove the given contact addresses wherever else a response repeats them
    (assessment decision makers, evidence text)."""
    wanted = sorted({a.strip() for a in addresses if a and a.strip()}, key=len, reverse=True)
    if not wanted:
        return payload
    pattern = re.compile("|".join(map(re.escape, wanted)), re.I)

    def walk(node: Any) -> Any:
        if isinstance(node, str):
            return pattern.sub(WITHHELD, node)
        if isinstance(node, dict):
            return {walk(k): (None if k == "hunter_email" else walk(v)) for k, v in node.items()}
        if isinstance(node, (list, tuple)):
            return [walk(v) for v in node]
        return node

    return walk(payload)
