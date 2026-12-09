"""Company Research Dossier: the stored research, organized for a reader.

This module is a *presentation* layer. It reads what the research pipeline
already persisted -- field outcomes, evidence items, the run summary, the
reconciliation report, job postings -- and arranges it into sections. It never
calls a provider, never re-derives a fact, and never fills a gap with a guess:

* every fact carries its own status and, when one exists, the source URL,
  excerpt, source tier, confidence and retrieval date that back it;
* a field with no stored value is reported as unavailable/rejected/not
  applicable with the recorded reason, not silently omitted;
* conflicting candidates and superseded values are shown next to the value that
  currently stands, so a disagreement stays visible for review.

Dossier shape (versioned by ``DOSSIER_VERSION``)::

    {
      "domain", "name", "version", "generated_at",
      "sections": [{"id", "title", "subtitle", "entries": [...], "coverage": {...}}],
      "completeness": {...},
      "quality": {...},
      "sources": [...],
      "conflicts": [...],
      "limitations": [...],
    }
"""

from __future__ import annotations

from datetime import datetime, timezone
from urllib.parse import urlparse
from typing import Any, Iterable, Optional

from . import hiring_signals, references, research_fields
from .models import size_text
from .discovery import research
from .models import Company

DOSSIER_VERSION = "company_dossier_v1"

SECTION_OVERVIEW = "overview"
SECTION_OPERATIONS = "operations"
SECTION_LEADERSHIP = "leadership"
SECTION_FINANCIALS = "financials"
SECTION_HIRING = "hiring"
SECTION_QUALITY = "quality"

_SECTIONS: tuple[tuple[str, str, str], ...] = (
    (SECTION_OVERVIEW, "Company overview",
     "Identity, ownership, size and where the company operates."),
    (SECTION_OPERATIONS, "Business & operations",
     "What the company sells, to whom, and on what technology."),
    (SECTION_LEADERSHIP, "Leadership & people",
     "Named executives and founders, with biographies and profiles when the source states them."),
    (SECTION_FINANCIALS, "Financial intelligence",
     "Reported revenue, recurring revenue, capital raised, valuation and growth signals."),
    (SECTION_HIRING, "Hiring & workforce",
     "Size, open roles, hiring signals and service-delivery evidence."),
    (SECTION_QUALITY, "Research quality & evidence",
     "What was verified, what was carried forward, what failed, and which sources were used."),
)

# field -> (section, label). Ordered as a reader should read them.
FIELD_CATALOG: dict[str, tuple[str, str]] = {
    # --- overview ---
    "official_website": (SECTION_OVERVIEW, "Official website"),
    "legal_name": (SECTION_OVERVIEW, "Legal name"),
    "trading_name": (SECTION_OVERVIEW, "Trading name"),
    "company_classification": (SECTION_OVERVIEW, "Company type"),
    "business_category": (SECTION_OVERVIEW, "Business category"),
    "founded_year": (SECTION_OVERVIEW, "Founded"),
    "parent_company": (SECTION_OVERVIEW, "Parent company"),
    "subsidiaries": (SECTION_OVERVIEW, "Subsidiaries & brands"),
    "headquarters": (SECTION_OVERVIEW, "Headquarters"),
    "locations": (SECTION_OVERVIEW, "Operating locations"),
    "employee_range": (SECTION_OVERVIEW, "Company size"),
    "industry": (SECTION_OVERVIEW, "Industry"),
    "description": (SECTION_OVERVIEW, "Description"),
    # --- operations ---
    "business_model": (SECTION_OPERATIONS, "Business model"),
    "services": (SECTION_OPERATIONS, "Services"),
    "products": (SECTION_OPERATIONS, "Products"),
    "target_customers": (SECTION_OPERATIONS, "Target customers"),
    "target_industries": (SECTION_OPERATIONS, "Target industries"),
    "geographic_presence": (SECTION_OPERATIONS, "Geographic presence"),
    "customers": (SECTION_OPERATIONS, "Named customers"),
    "partnerships": (SECTION_OPERATIONS, "Partnerships"),
    "recent_news": (SECTION_OPERATIONS, "Recent news"),
    "initiatives": (SECTION_OPERATIONS, "Stated initiatives"),
    "stated_challenges": (SECTION_OPERATIONS, "Challenges the company states"),
    "operating_locations": (SECTION_OVERVIEW, "Operating locations (researched)"),
    "technology_stack": (SECTION_OPERATIONS, "Technology signals"),
    # --- leadership ---
    "founders": (SECTION_LEADERSHIP, "Founders"),
    "leadership": (SECTION_LEADERSHIP, "Executives"),
    "linkedin_url": (SECTION_LEADERSHIP, "Company LinkedIn"),
    "github_url": (SECTION_LEADERSHIP, "Company GitHub"),
    # --- financials ---
    "revenue": (SECTION_FINANCIALS, "Revenue"),
    "revenue_currency": (SECTION_FINANCIALS, "Revenue currency"),
    "revenue_period": (SECTION_FINANCIALS, "Reporting period"),
    "arr": (SECTION_FINANCIALS, "Annual recurring revenue (ARR)"),
    "funding": (SECTION_FINANCIALS, "Funding"),
    "total_funding": (SECTION_FINANCIALS, "Total funding raised"),
    "funding_rounds": (SECTION_FINANCIALS, "Funding rounds"),
    "investors": (SECTION_FINANCIALS, "Investors"),
    "valuation": (SECTION_FINANCIALS, "Valuation"),
    "market_cap": (SECTION_FINANCIALS, "Market capitalization"),
    "growth_signals": (SECTION_FINANCIALS, "Growth signals"),
    # --- hiring ---
    "careers_page": (SECTION_HIRING, "Careers page"),
    "job_links": (SECTION_HIRING, "Open job links"),
    "open_roles": (SECTION_HIRING, "Open roles"),
    "hiring_trends": (SECTION_HIRING, "Hiring trends"),
    "hiring_service_fit": (SECTION_HIRING, "Hiring & delivery signals"),
    "pricing_url": (SECTION_HIRING, "Pricing page"),
}

STATUS_LABELS = {
    "accepted_and_mapped": "Verified",
    "carried_forward": "Carried forward from an earlier run",
    "discovery_hint_unverified": "Unverified discovery hint",
    "found_but_rejected": "Found, but refused by validation",
    "searched_but_not_found": "Not found — searched, no supported value",
    "not_returned": "Provider failure — no answer received",
    "not_searched": "Not researched",
    "not_applicable": "Not applicable",
    "site_unreachable": "Unavailable — official site could not be read",
    "stored_legacy": "Stored from an earlier research model",
}
# Verified in different ways: kept apart so a reader can tell which is which.
LABEL_PAGE_VERIFIED = "Verified on the source page"
LABEL_OWN_SITE = "Verified on the company's own site"
LABEL_CANDIDATE = "Found — not yet verified"
# Accepted on the first answer: the model gave a value and a source URL, but the search
# grounding did not tie the one to the other. Shown, never called verified.
LABEL_MODEL_REPORTED = "Reported by the model — not verified"
LABEL_REFUSED = "Found — refused by validation"
LABEL_PROVIDER_FAILED = "Provider failure — research did not finish"

STATUS_TONES = {
    "accepted_and_mapped": "verified",
    "carried_forward": "carried",
    "discovery_hint_unverified": "hint",
    "found_but_rejected": "rejected",
    "searched_but_not_found": "unavailable",
    "not_returned": "provider_failed",
    "not_searched": "unavailable",
    "not_applicable": "not_applicable",
    "site_unreachable": "unavailable",
    "stored_legacy": "carried",
}

# A rejection for these reasons means the claim could not be tied to a source,
# not that it was wrong; the value is still worth a reviewer's time.
_UNVERIFIED_CODES = frozenset({
    "grounding_unavailable", "url_not_in_grounding", "segment_does_not_state_claim",
    "claim_not_in_excerpt", "validation_failed", "rejected",
})

TIER_LABELS = {
    1: "Tier 1 — the company itself",
    2: "Tier 2 — first-party disclosure",
    3: "Tier 3 — established business press / database",
    4: "Tier 4 — unclassified source",
}

_VERIFIED = {"accepted_and_mapped", "stored_legacy"}
_SUCCESS_STATUSES = {"accepted_and_mapped", "carried_forward", "stored_legacy"}


def _now(generated_at: Optional[datetime]) -> str:
    return (generated_at or datetime.now(timezone.utc)).isoformat()


def _status_label(status: str) -> str:
    return STATUS_LABELS.get(status, status.replace("_", " ").capitalize())


def _display(value: Any) -> Optional[str]:
    """A reader-facing rendering of a stored value. Never a new fact."""
    if value in (None, "", [], {}):
        return None
    if isinstance(value, dict):
        parts = [
            str(value[key]) for key in (
                "city", "state", "country", "addressLocality", "addressRegion",
                "addressCountry", "country_name",
            ) if value.get(key)
        ]
        if parts:
            return ", ".join(dict.fromkeys(parts))
        return "; ".join(f"{key}: {item}" for key, item in value.items() if item)
    if isinstance(value, (list, tuple)):
        rendered = []
        for item in value:
            if isinstance(item, dict):
                name = item.get("name") or ""
                title = item.get("title") or ""
                rendered.append(" — ".join(part for part in (name, title) if part) or _display(item))
            else:
                rendered.append(str(item))
        return "; ".join(part for part in rendered if part) or None
    text = str(value).strip()
    return text or None


def _provenance_value(company: Company, field: str) -> Any:
    attribute = research._PROVENANCE_OUTCOME_FIELDS.get(field)
    return getattr(company, attribute, None) if attribute else None


def _core_payload(company: Company, field: str) -> dict[str, Any]:
    """The stored value of a field that lives outside its outcome row."""
    if field == "industry":
        return {"value": company.industry} if company.industry else {}
    if field == "description":
        return {"value": company.description} if company.description else {}
    stored = _provenance_value(company, field)
    if stored is None:
        return {}
    payload: dict[str, Any] = {"value": getattr(stored, "value", None)}
    for key in ("source", "method", "confidence", "url", "fetched_at"):
        value = getattr(stored, key, None)
        if value:
            payload[key] = value
    return payload


def _evidence_items(company: Company, field: str) -> list[dict[str, Any]]:
    return [
        item for item in company.research_evidence
        if isinstance(item, dict) and item.get("field") == field and not item.get("informational")
    ]


def _claim_for(item: dict[str, Any], field: str) -> Any:
    claim = item.get("claim")
    if isinstance(claim, dict):
        if field in claim:
            return claim[field]
        values = [value for value in claim.values() if value not in (None, "", [], {})]
        if len(values) == 1:
            return values[0]
    return claim


def _best_evidence(items: Iterable[dict[str, Any]]) -> Optional[dict[str, Any]]:
    candidates = [item for item in items if isinstance(item, dict)]
    if not candidates:
        return None
    return min(
        candidates,
        key=lambda item: (
            item.get("source_tier") if isinstance(item.get("source_tier"), int) else 9,
            str(item.get("retrieved_at") or ""),
        ),
    )


def _claims(company: Company, field: str, limit: int = 12) -> list[dict[str, Any]]:
    claims: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in _evidence_items(company, field):
        claim = _claim_for(item, field)
        rendered = _display(claim)
        if not rendered:
            continue
        key = research_fields.canonical_value(claim)
        if key in seen:
            continue
        seen.add(key)
        tier = item.get("source_tier")
        claims.append({
            "value": claim,
            "display": rendered,
            "source_url": item.get("source_url"),
            "excerpt": item.get("excerpt"),
            "source_tier": tier,
            "source_tier_label": TIER_LABELS.get(tier) if isinstance(tier, int) else None,
            "confidence": item.get("confidence"),
            "retrieved_at": item.get("retrieved_at"),
        })
        if len(claims) >= limit:
            break
    return claims


def _conflicts(outcome: dict[str, Any]) -> list[dict[str, Any]]:
    conflicts = outcome.get("conflicts")
    if not isinstance(conflicts, list):
        return []
    rendered = []
    for conflict in conflicts:
        if not isinstance(conflict, dict):
            continue
        tier = conflict.get("source_tier")
        rendered.append({
            "value": conflict.get("value"),
            "display": _display(conflict.get("value")),
            "source_url": conflict.get("source_url"),
            "excerpt": conflict.get("excerpt"),
            "source_tier": tier,
            "source_tier_label": TIER_LABELS.get(tier) if isinstance(tier, int) else None,
            "retrieved_at": conflict.get("retrieved_at"),
            "reason": conflict.get("reason"),
        })
    return rendered


def _evidence_path(outcome: dict[str, Any]) -> str:
    """How an accepted field was established: by the search provider's grounding,
    by reading the page it cites, or by reading the company's own site."""
    verification = outcome.get("verification")
    if verification == "page_verified":
        return "page_verified"
    if verification == "official_site_fetch":
        return "official_site"
    if verification == "model_reported":
        return "model_reported"
    return "grounded"


def _candidate_view(outcome: dict[str, Any]) -> Optional[dict[str, Any]]:
    """A value that was found and not accepted, as a reviewer should see it."""
    found = outcome.get("candidate")
    if not isinstance(found, dict) or found.get("value") in (None, "", [], {}):
        return None
    check = found.get("verification") if isinstance(found.get("verification"), dict) else {}
    again = outcome.get("reground") if isinstance(outcome.get("reground"), dict) else {}
    second = [
        {"display": _display(a.get("value")), "source_url": a.get("source_url"), "excerpt": a.get("excerpt")}
        for a in (found.get("second_attempts") or [])
        if isinstance(a, dict) and a.get("value") not in (None, "", [], {})
    ]
    return {
        **({"reground": {"result": again.get("result"), "answers": second}} if again or second else {}),
        "value": found.get("value"),
        "display": _display(found.get("value")),
        "source_url": found.get("source_url"),
        "excerpt": found.get("excerpt"),
        "reason": found.get("reason") or outcome.get("reason"),
        "reason_code": found.get("reason_code") or outcome.get("reason_code") or "",
        "page_check": check.get("result"),
        "page_check_reason": check.get("reason"),
        "checked_at": check.get("checked_at") or found.get("captured_at"),
    }


def _provider_failed(company: Company) -> bool:
    """A stage never got its answer, so fields it owed are not researched, not absent."""
    summary = company.research_outcomes.get("_summary")
    summary = summary if isinstance(summary, dict) else {}
    return bool(summary.get("failure_reason") or summary.get("stage_failures"))


def _field_entry(company: Company, field: str) -> Optional[dict[str, Any]]:
    """One dossier fact, with the evidence that supports it."""
    section, label = FIELD_CATALOG[field]
    outcome = company.research_outcomes.get(field)
    outcome = outcome if isinstance(outcome, dict) else {}
    status = str(outcome.get("status") or "")
    payload = _core_payload(company, field)

    value = outcome.get("value")
    if value in (None, "", [], {}):
        value = payload.get("value")
    if value not in (None, "", [], {}) and not status:
        # A stored value with no outcome row predates per-field outcomes.
        status = "stored_legacy"

    evidence = _evidence_items(company, field)
    best = _best_evidence(evidence)
    if value in (None, "", [], {}) and best is not None and status in _VERIFIED:
        value = _claim_for(best, field)
    display = _display(value)
    if field == "employee_range" and company.employee_count is not None:
        # The stored integer is a band's lower bound when the source gave a band.
        shown = size_text(company.employee_count)
        if shown:
            display = f"{shown} employees" + (" (stated band)" if company.employee_count.range else "")

    if not display and status not in {"not_applicable"}:
        if status:
            label_text, tone = _status_label(status), STATUS_TONES.get(status, "unavailable")
            candidate = _candidate_view(outcome)
            if candidate is not None:
                # Found, not accepted: shown beside the verified facts, never as one of them.
                recoverable = candidate["reason_code"] in _UNVERIFIED_CODES
                label_text = LABEL_CANDIDATE if recoverable else LABEL_REFUSED
                tone = "candidate"
            elif status == "not_searched" and _provider_failed(company):
                label_text, tone = LABEL_PROVIDER_FAILED, "provider_failed"
            return {
                "field": field, "label": label, "section": section,
                "status": status, "status_label": label_text,
                "tone": tone,
                "value": None, "display": None, "reason": outcome.get("reason"),
                "source_url": None, "excerpt": None, "source_tier": None,
                "source_tier_label": None, "confidence": None, "retrieved_at": None,
                "evidence_count": len(evidence), "claims": [], "conflicts": [],
                "superseded": [], "conflict": False,
                **({"candidate": candidate} if candidate is not None else {}),
            }
        return None

    tier = outcome.get("source_tier")
    if not isinstance(tier, int):
        tier = (best or {}).get("source_tier") if isinstance((best or {}).get("source_tier"), int) else None
    confidence = outcome.get("confidence") or (best or {}).get("confidence") or payload.get("confidence")
    source_url = (
        outcome.get("source_url") or (best or {}).get("source_url") or payload.get("url")
    )
    excerpt = (best or {}).get("excerpt") or outcome.get("excerpt")
    retrieved_at = (
        outcome.get("checked_at") or (best or {}).get("retrieved_at") or payload.get("fetched_at")
    )
    conflicts = _conflicts(outcome)
    cited = (references.field_references(company.model_dump(mode="json"), field)
             if status in {"accepted_and_mapped", "carried_forward"} else {})
    path = _evidence_path(outcome) if status == "accepted_and_mapped" else None
    return {
        **cited,
        "field": field,
        "label": label,
        "section": section,
        "status": status or "stored_legacy",
        "status_label": {
            "page_verified": LABEL_PAGE_VERIFIED, "official_site": LABEL_OWN_SITE,
            "model_reported": LABEL_MODEL_REPORTED,
        }.get(path or "", _status_label(status or "stored_legacy")),
        "evidence_path": path,
        **({"regrounded": True} if isinstance(outcome.get("regrounded"), dict) else {}),
        "tone": "page_verified" if path in ("page_verified", "official_site")
        else "model_reported" if path == "model_reported"
        else STATUS_TONES.get(status or "stored_legacy", "carried"),
        "value": value,
        "display": display,
        "reason": outcome.get("reason") or payload.get("source"),
        "source_url": source_url,
        "excerpt": excerpt,
        "source_tier": tier,
        "source_tier_label": TIER_LABELS.get(tier) if isinstance(tier, int) else None,
        "confidence": confidence,
        "retrieved_at": retrieved_at,
        "evidence_count": len(evidence),
        "claims": _claims(company, field) if field in {"services", "products", "customers"} else [],
        "conflicts": conflicts,
        "superseded": outcome.get("superseded") or [],
        "conflict": bool(conflicts),
    }


def _people(company: Company, field: str = "leadership") -> list[dict[str, Any]]:
    """Named people as separate facts, each with its own citation."""
    people: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for item in _evidence_items(company, field):
        claim = item.get("claim") or {}
        # Production stores one person per evidence item as {"name", "title"};
        # an older shape nested a list of people under the field's own key.
        if isinstance(claim, dict) and claim.get("name"):
            candidates = [claim]
        else:
            person = claim.get(field) if isinstance(claim, dict) else None
            candidates = person if isinstance(person, list) else [person]
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            name = str(candidate.get("name") or "").strip()
            title = str(candidate.get("title") or "").strip()
            if not name:
                continue
            key = (name.casefold(), title.casefold())
            if key in seen:
                continue
            seen.add(key)
            tier = item.get("source_tier")
            people.append({
                "name": name,
                "title": title or None,
                "bio": candidate.get("bio") or None,
                "profile_url": candidate.get("profile_url") or None,
                "source_url": item.get("source_url"),
                "excerpt": item.get("excerpt"),
                "source_tier": tier,
                "source_tier_label": TIER_LABELS.get(tier) if isinstance(tier, int) else None,
                "confidence": item.get("confidence"),
                "retrieved_at": item.get("retrieved_at"),
            })
    return people


def _practice_areas(postings: Iterable[Any]) -> list[dict[str, Any]]:
    counts: dict[str, int] = {}
    for posting in postings or []:
        areas = getattr(posting, "practice_areas", None) or []
        if not areas and getattr(posting, "practice_area", None):
            areas = [posting.practice_area]
        for area in areas:
            name = str(area or "").strip()
            if name:
                counts[name] = counts.get(name, 0) + 1
    return [
        {"area": name, "open_roles": count}
        for name, count in sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    ]


def _section_entries(
    company: Company, section: str, postings: Iterable[Any],
) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for field, (field_section, _label) in FIELD_CATALOG.items():
        if field_section != section or field == "leadership":
            continue
        entry = _field_entry(company, field)
        if entry:
            entries.append(entry)
    if section == SECTION_LEADERSHIP:
        people = _people(company)
        if people:
            entries.insert(0, {
                "field": "leadership_people",
                "label": "Executives",
                "section": SECTION_LEADERSHIP,
                "status": "accepted_and_mapped",
                "status_label": _status_label("accepted_and_mapped"),
                "tone": "verified",
                "value": people,
                "display": f"{len(people)} named executive(s)",
                "reason": None,
                "source_url": people[0].get("source_url"),
                "excerpt": people[0].get("excerpt"),
                "source_tier": min(
                    (p["source_tier"] for p in people if isinstance(p["source_tier"], int)),
                    default=None,
                ),
                "confidence": people[0].get("confidence"),
                "retrieved_at": people[0].get("retrieved_at"),
                "evidence_count": len(people),
                "claims": [], "conflicts": [], "superseded": [], "conflict": False,
                "people": people,
            })
    if section == SECTION_LEADERSHIP:
        candidate = _candidate_view(company.research_outcomes.get("leadership") or {})
        if candidate is not None:
            entries.insert(1 if _people(company) else 0, {
                "field": "leadership_candidates",
                "label": "Executives named, not yet verified",
                "section": SECTION_LEADERSHIP,
                "status": "found_but_rejected",
                "status_label": LABEL_CANDIDATE if candidate["reason_code"] in _UNVERIFIED_CODES else LABEL_REFUSED,
                "tone": "candidate",
                "value": None, "display": None, "reason": candidate["reason"],
                "source_url": candidate["source_url"], "excerpt": candidate["excerpt"],
                "source_tier": None, "source_tier_label": None, "confidence": None,
                "retrieved_at": candidate["checked_at"], "evidence_count": 0,
                "claims": [], "conflicts": [], "superseded": [], "conflict": False,
                "candidate": candidate,
            })
    if section == SECTION_HIRING:
        areas = _practice_areas(postings)
        if areas:
            entries.append({
                "field": "practice_areas",
                "label": "Practice areas in open roles",
                "section": SECTION_HIRING,
                "status": "accepted_and_mapped",
                "status_label": "Derived from stored job postings",
                "tone": "carried",
                "value": areas,
                "display": ", ".join(f"{item['area']} ({item['open_roles']})" for item in areas),
                "reason": "counted from job postings already stored for this company",
                "source_url": None, "excerpt": None, "source_tier": None,
                "source_tier_label": None, "confidence": None, "retrieved_at": None,
                "evidence_count": 0, "claims": [], "conflicts": [], "superseded": [],
                "conflict": False,
            })
    return entries


def _coverage(entries: list[dict[str, Any]]) -> dict[str, int]:
    coverage = {
        "considered": len(entries), "verified": 0, "page_verified": 0, "model_reported": 0,
        "carried": 0, "candidate": 0, "rejected": 0, "unavailable": 0, "provider_failed": 0,
        "not_applicable": 0, "conflicting": 0,
    }
    for entry in entries:
        tone = entry.get("tone")
        if tone == "model_reported":
            coverage["model_reported"] += 1      # accepted, but never counted as verified
        elif tone == "verified":
            coverage["verified"] += 1
        elif tone == "page_verified":
            coverage["page_verified"] += 1
            coverage["verified"] += 1            # still verified; the key says how
        elif tone == "carried":
            coverage["carried"] += 1
        elif tone == "candidate":
            coverage["candidate"] += 1
        elif tone == "rejected":
            coverage["rejected"] += 1
        elif tone == "provider_failed":
            coverage["provider_failed"] += 1
        elif tone == "not_applicable":
            coverage["not_applicable"] += 1
        elif tone == "unavailable":
            coverage["unavailable"] += 1
        if entry.get("conflict"):
            coverage["conflicting"] += 1
    return coverage


def _quality_section(company: Company) -> dict[str, Any]:
    """Every recorded status, grouped, so nothing silently disappears."""
    groups: dict[str, list[dict[str, Any]]] = {}
    for field, (section, label) in FIELD_CATALOG.items():
        outcome = company.research_outcomes.get(field)
        outcome = outcome if isinstance(outcome, dict) else {}
        status = str(outcome.get("status") or "")
        payload = _core_payload(company, field)
        if not status and payload.get("value") in (None, "", [], {}):
            continue
        if not status:
            status = "stored_legacy"
        evidence = _evidence_items(company, field)
        best = _best_evidence(evidence)
        tier = outcome.get("source_tier")
        if not isinstance(tier, int):
            tier = (best or {}).get("source_tier")
        groups.setdefault(status, []).append({
            "field": field,
            "label": label,
            "section": section,
            "reason": outcome.get("reason") or payload.get("source"),
            "source_url": outcome.get("source_url") or (best or {}).get("source_url"),
            "source_tier": tier,
            "source_tier_label": TIER_LABELS.get(tier) if isinstance(tier, int) else None,
            "evidence_count": len(evidence),
            "conflict": bool(outcome.get("conflicts")),
            "model_reported": outcome.get("verification") == "model_reported",
        })
    model_reported = sum(1 for f in groups.get("accepted_and_mapped", []) if f.get("model_reported"))
    return {
        "id": SECTION_QUALITY,
        "title": dict((s[0], s[1]) for s in _SECTIONS)[SECTION_QUALITY],
        "subtitle": dict((s[0], s[2]) for s in _SECTIONS)[SECTION_QUALITY],
        "entries": [],
        "groups": [
            {
                "status": status,
                "label": _status_label(status),
                "tone": STATUS_TONES.get(status, "unavailable"),
                "fields": fields,
            }
            for status, fields in sorted(groups.items(), key=lambda item: item[0])
        ],
        "coverage": {
            "considered": sum(len(fields) for fields in groups.values()),
            "verified": len(groups.get("accepted_and_mapped", [])) - model_reported,
            "model_reported": model_reported,
            "carried": len(groups.get("carried_forward", [])) + len(groups.get("stored_legacy", [])),
            "rejected": len(groups.get("found_but_rejected", [])),
            "not_applicable": len(groups.get("not_applicable", [])),
            "unavailable": sum(
                len(groups.get(status, [])) for status in (
                    "searched_but_not_found", "not_returned", "not_searched",
                    "site_unreachable", "discovery_hint_unverified",
                )
            ),
            "conflicting": sum(1 for fields in groups.values() for f in fields if f["conflict"]),
        },
    }


def _sources(company: Company) -> list[dict[str, Any]]:
    """Unique cited sources, strongest first, with the fields each one backs."""
    by_url: dict[str, dict[str, Any]] = {}
    for item in company.research_evidence:
        if not isinstance(item, dict):
            continue
        url = item.get("source_url")
        if not isinstance(url, str) or not url:
            continue
        tier = item.get("source_tier") if isinstance(item.get("source_tier"), int) else None
        record = by_url.setdefault(url, {
            "url": url,
            "title": urlparse(url).netloc.removeprefix("www.") or url,
            "source_tier": tier,
            "source_tier_label": TIER_LABELS.get(tier) if tier else None,
            "fields": [],
            "excerpt": item.get("excerpt"),
            "retrieved_at": item.get("retrieved_at"),
        })
        field = str(item.get("field") or "")
        if field and field not in record["fields"]:
            record["fields"].append(field)
        if tier is not None and (record["source_tier"] is None or tier < record["source_tier"]):
            record["source_tier"] = tier
            record["source_tier_label"] = TIER_LABELS.get(tier)
    for record in by_url.values():
        record["count"] = len(record["fields"])
    return sorted(
        by_url.values(),
        key=lambda record: (
            record["source_tier"] if record["source_tier"] is not None else 9,
            record["url"],
        ),
    )


def _conflict_index(company: Company) -> list[dict[str, Any]]:
    conflicts: list[dict[str, Any]] = []
    for field, (section, label) in FIELD_CATALOG.items():
        outcome = company.research_outcomes.get(field)
        if not isinstance(outcome, dict):
            continue
        entries = _conflicts(outcome)
        if not entries:
            continue
        conflicts.append({
            "field": field,
            "label": label,
            "section": section,
            "standing_value": _display(outcome.get("value")),
            "conflicts": entries,
        })
    report = company.research_outcomes.get("_reconciliation") or {}
    for field in report.get("conflict_fields") or []:
        if any(item["field"] == field for item in conflicts):
            continue
        label = FIELD_CATALOG.get(field, (None, field))[1]
        conflicts.append({
            "field": field, "label": label,
            "section": FIELD_CATALOG.get(field, (None,))[0],
            "standing_value": None,
            "conflicts": [],
            "note": "reconciliation recorded competing claims for this field",
        })
    return conflicts


def _limitations(company: Company) -> list[str]:
    """Honest, stored-reason limitations -- never invented caveats."""
    notes: list[str] = []
    site = company.research_outcomes.get("_site_profile") or {}
    if isinstance(site, dict) and site.get("status") and site.get("status") != "ok":
        notes.append(
            f"Official site could not be fully read ({site.get('status')}); "
            "site-derived facts rely on grounded search instead."
        )
    if isinstance(site, dict) and site.get("crawl_stopped"):
        notes.append(f"Site crawl stopped early ({site.get('crawl_stopped')}).")
    summary = company.research_outcomes.get("_summary") or {}
    for stage, reason in (summary.get("stage_failures") or {}).items():
        notes.append(f"Research stage '{stage}' did not complete: {reason}.")
    attempts = company.research_outcomes.get("_gap_attempts") or {}
    parked = [field for field, spent in attempts.items()
              if isinstance(spent, dict) and spent.get("last_status") == "not_completed"]
    if parked:
        notes.append(
            "Targeted gap investigation did not complete for: " + ", ".join(sorted(parked)) + "."
        )
    if company.employee_count is None and not company.research_outcomes.get("employee_range"):
        notes.append("No employee count or size band is stored for this company.")
    return notes


def build_dossier(
    company: Company,
    *,
    postings: Optional[Iterable[Any]] = None,
    generated_at: Optional[datetime] = None,
) -> dict[str, Any]:
    """Assemble the dossier from persisted research only."""
    postings = list(postings or [])
    sections: list[dict[str, Any]] = []
    for section_id, title, subtitle in _SECTIONS:
        if section_id == SECTION_QUALITY:
            sections.append(_quality_section(company))
            continue
        entries = _section_entries(company, section_id, postings)
        sections.append({
            "id": section_id,
            "title": title,
            "subtitle": subtitle,
            "entries": entries,
            "coverage": _coverage(entries),
        })

    summary = company.research_outcomes.get("_summary") or {}
    reconciliation = company.research_outcomes.get("_reconciliation") or {}
    depth_counts = summary.get("depth_counts") or {}
    quality = _quality_section(company)
    conflicts = _conflict_index(company)
    return {
        "domain": company.domain,
        "name": company.name,
        "version": DOSSIER_VERSION,
        "generated_at": _now(generated_at),
        "sections": sections,
        "completeness": {
            "summary_status": summary.get("status"),
            "core_counts": summary.get("counts"),
            "depth_counts": depth_counts or None,
            "verified_fields": summary.get("verified_fields") or {},
            "carried_fields": summary.get("carried_fields") or {},
            "hint_fields": summary.get("hint_fields") or {},
            "coverage": quality["coverage"],
            "request_version": summary.get("request_version"),
            "research_stages": summary.get("research_stages") or [],
            "stage_failures": summary.get("stage_failures") or {},
        },
        "quality": {
            "groups": quality["groups"],
            "conflicts": conflicts,
            "reconciliation": reconciliation.get("counts") or {},
            "evidence_items": len(company.research_evidence),
            "site_status": (company.research_outcomes.get("_site_profile") or {}).get("status"),
        },
        "sources": _sources(company),
        "hiring_signals": hiring_signals.summarize(postings, generated_at),
        "conflicts": conflicts,
        "limitations": _limitations(company),
        "counts": {
            "sections": len(sections),
            "facts": sum(len(section.get("entries") or []) for section in sections),
            "verified": quality["coverage"]["verified"],
            "conflicting": len(conflicts),
            "sources": len(_sources(company)),
        },
    }


def dossier_summary(dossier: dict[str, Any]) -> dict[str, Any]:
    """The compact block the company-detail API can carry."""
    return {
        "version": dossier.get("version"),
        "generated_at": dossier.get("generated_at"),
        "counts": dossier.get("counts") or {},
        "coverage": (dossier.get("completeness") or {}).get("coverage") or {},
        "conflicts": len(dossier.get("conflicts") or []),
        "limitations": dossier.get("limitations") or [],
    }
