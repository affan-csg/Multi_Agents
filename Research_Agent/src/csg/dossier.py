"""Company Research Dossier: the stored research, organized for a reader.

This module is a *presentation* layer. It reads what the research pipeline
already persisted -- field outcomes, evidence items, the run summary, the
reconciliation report, job postings -- and arranges it into sections. It never
calls a provider, never re-derives a fact, and never fills a gap with a guess:

* every value research returned is shown as Verified (``csg/found_values.py``)
  with, when they exist, the source URL, excerpt, source tier, confidence and
  retrieval date that came with it;
* a field with no value is reported as Not Found (or Not applicable), not
  silently omitted;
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
from .urls import safe_urlparse as urlparse
from typing import Any, Iterable, Optional

from . import evidence_strength, consistency, found_values, hiring_signals, recency, references, research_fields, source_links, titles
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
     "What was found, what was not, and which sources were used."),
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

TIER_LABELS = {
    1: "Tier 1 — the company itself",
    2: "Tier 2 — first-party disclosure",
    3: "Tier 3 — established business press / database",
    4: "Tier 4 — unclassified source",
}

# A field in one of these states keeps its value in evidence when no outcome or
# company attribute holds it.
_STORED = {"accepted_and_mapped", "carried_forward", "stored_legacy"}
# tone -> label. These four are the only states a reader sees.
_TONE_LABELS = {
    "verified": found_values.VERIFIED,
    "unverified": found_values.UNVERIFIED,
    "unavailable": found_values.NOT_FOUND,
    "not_applicable": found_values.NOT_APPLICABLE,
}


def _now(generated_at: Optional[datetime]) -> str:
    return (generated_at or datetime.now(timezone.utc)).isoformat()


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


def _field_entry(company: Company, field: str,
                 support: Optional[dict[str, bool]] = None) -> Optional[dict[str, Any]]:
    """One dossier fact, with the evidence that came with it."""
    support = found_values.support(company) if support is None else support
    section, label = FIELD_CATALOG[field]
    outcome = company.research_outcomes.get(field)
    outcome = outcome if isinstance(outcome, dict) else {}
    status = str(outcome.get("status") or "")
    payload = _core_payload(company, field)
    found = found_values.candidate(outcome) or {}

    value = outcome.get("value")
    if value in (None, "", [], {}):
        value = payload.get("value")
    if value not in (None, "", [], {}) and not status:
        # A stored value with no outcome row predates per-field outcomes.
        status = "stored_legacy"
    if value in (None, "", [], {}):
        value = found.get("value")

    evidence = _evidence_items(company, field)
    best = _best_evidence(evidence)
    if value in (None, "", [], {}) and best is not None and status in _STORED:
        value = _claim_for(best, field)
    display = _display(value)
    if field == "employee_range" and company.employee_count is not None:
        # The stored integer is a band's lower bound when the source gave a band.
        shown = size_text(company.employee_count)
        if shown:
            display = f"{shown} employees" + (" (stated band)" if company.employee_count.range else "")
    # A newer funding event, a new owner or a differing live count is shown
    # beside the stored value, which stays as it was.
    display = recency.display_note(company, field, display)
    display = consistency.display_note(company, field, display)

    if status == "not_applicable":
        tone = "not_applicable"
    elif display:
        tone = "verified" if support.get(field) else "unverified"
    elif status:
        tone = "unavailable"
    else:
        return None
    if tone == "unavailable":
        return {
            "field": field, "label": label, "section": section,
            "status": status, "status_label": _TONE_LABELS[tone], "tone": tone,
            "value": None, "display": None, "reason": None,
            "source_url": None, "excerpt": None, "source_tier": None,
            "source_tier_label": None, "confidence": None, "retrieved_at": None,
            "evidence_count": len(evidence), "claims": [], "conflicts": [],
            "superseded": [], "conflict": False,
        }

    tier = outcome.get("source_tier")
    if not isinstance(tier, int):
        tier = (best or {}).get("source_tier") if isinstance((best or {}).get("source_tier"), int) else None
    confidence = outcome.get("confidence") or (best or {}).get("confidence") or payload.get("confidence")
    source_url = (
        outcome.get("source_url") or (best or {}).get("source_url") or payload.get("url")
        or found.get("source_url")
    )
    excerpt = (best or {}).get("excerpt") or outcome.get("excerpt") or found.get("excerpt")
    # A cited page that is gone is replaced by another source for the same field.
    # With no other, the value and its address stay, and the reader is told.
    gone = source_links.dead(company)
    broken = source_url in gone
    if broken:
        other = _best_evidence([item for item in evidence
                                if item.get("source_url") and item["source_url"] not in gone])
        if other is not None:
            source_url, excerpt, broken = other["source_url"], other.get("excerpt"), False
        elif display and field != "official_website":
            display = f"{display} · the cited page no longer opens"
    retrieved_at = (
        outcome.get("checked_at") or (best or {}).get("retrieved_at") or payload.get("fetched_at")
        or found.get("captured_at")
    )
    conflicts = _conflicts(outcome)
    return {
        **(_citations(company, field) if status in {"accepted_and_mapped", "carried_forward"} else {}),
        "field": field,
        "label": label,
        "section": section,
        "status": status or "stored_legacy",
        "status_label": _TONE_LABELS[tone],
        "tone": tone,
        "value": value,
        "display": display,
        "reason": outcome.get("reason") if tone == "not_applicable" else None,
        "source_url": source_url,
        "source_link_broken": broken,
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


def _citations(company: Company, field: str) -> dict[str, Any]:
    """Who published a fact and where, without grading how well it was checked."""
    cited = references.field_references(company.model_dump(mode="json"), field)
    gone = source_links.dead(company)
    return {
        "attribution": cited["attribution"],
        "attribution_label": cited["attribution_label"],
        # Pages that still open come first.
        "references": [
            {**ref, "reason": "This page no longer opens" if ref.get("url") in gone else None}
            for ref in sorted(cited["references"], key=lambda r: r.get("url") in gone)
        ],
    }


def _person_entry(name: str, title: str) -> tuple[str, tuple[str, ...]]:
    """One person in one role, however either is spelled."""
    return titles.person_key(name), tuple(sorted(titles.parts(title)))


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
            key = _person_entry(name, title)
            if key in seen:
                continue
            seen.add(key)
            tier = item.get("source_tier")
            # Someone announced but not yet in the job is never listed as current.
            incoming = field == "leadership" and not recency.has_started(item)
            if incoming:
                title = f"{title} (starts {item['starts']})".strip()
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
                "appointed": item.get("appointed"),
                **({"status": "incoming", "starts": item["starts"]} if incoming else {}),
            })
    found = found_values.candidate(company.research_outcomes.get(field)) or {}
    for candidate in found.get("people") or []:
        name = str(candidate.get("name") or "").strip()
        title = str(candidate.get("title") or "").strip()
        if not name or _person_entry(name, title) in seen:
            continue
        seen.add(_person_entry(name, title))
        people.append({
            "name": name, "title": title or None, "bio": None, "profile_url": None,
            "source_url": candidate.get("source_url"), "excerpt": candidate.get("excerpt"),
            "source_tier": None, "source_tier_label": None, "confidence": None,
            "retrieved_at": found.get("captured_at"),
        })
    gone = source_links.dead(company)
    people = _one_per_person(people, gone)
    for person in people:
        if person.get("source_url") in gone:
            person["source_link_broken"] = True
    return people


def _one_per_person(people: list[dict[str, Any]], gone: frozenset[str]) -> list[dict[str, Any]]:
    """One entry for each person, however many sources named them and however
    they spelled the name. The best-ranked source's spelling and citation lead,
    a page that still opens before one that does not; a role only another
    source gives is added to the title."""
    merged: list[dict[str, Any]] = []
    for person in people:
        index = next((
            i for i, held in enumerate(merged)
            if held.get("status") == person.get("status")
            and titles.same_person(held["name"], held["title"], person["name"], person["title"])), None)
        if index is None:
            merged.append(person)
            continue
        first, second = merged[index], person
        if ((second.get("source_url") in gone, second.get("source_tier") or 9)
                < (first.get("source_url") in gone, first.get("source_tier") or 9)):
            first, second = second, first
        keep = dict(first)
        keep["title"] = titles.combined_title(first["title"] or "", second["title"] or "") or None
        for field in ("bio", "profile_url", "appointed"):
            keep[field] = first.get(field) or second.get(field)
        merged[index] = keep
    return merged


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
    company: Company, section: str, postings: Iterable[Any], support: dict[str, bool],
) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for field, (field_section, _label) in FIELD_CATALOG.items():
        if field_section != section or field == "leadership":
            continue
        entry = _field_entry(company, field, support)
        if entry:
            entries.append(entry)
    if section == SECTION_LEADERSHIP:
        people = _people(company)
        if people:
            # One list, one label: Verified only if the field is supported and
            # nobody in it rests on a candidate or on the model's word.
            sound = bool(support.get("leadership")) and all(p.get("retrieved_at") is not None
                                                           and p.get("source_tier") is not None for p in people) \
                and not any(evidence_strength.ungrounded(item) for item in _evidence_items(company, "leadership"))
            entries.insert(0, {
                "field": "leadership_people",
                "label": "Executives",
                "section": SECTION_LEADERSHIP,
                "status": "accepted_and_mapped",
                "status_label": found_values.label(sound),
                "tone": "verified" if sound else "unverified",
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
    if section == SECTION_HIRING:
        areas = _practice_areas(postings)
        if areas:
            # A posting no employer page confirms is stored as source=web_search.
            sound = all(getattr(p, "source", None) != "web_search" for p in postings)
            entries.append({
                "field": "practice_areas",
                "label": "Practice areas in open roles",
                "section": SECTION_HIRING,
                "status": "accepted_and_mapped",
                "status_label": found_values.label(sound),
                "tone": "verified" if sound else "unverified",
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
    return {
        "considered": len(entries),
        **{tone: sum(1 for e in entries if e.get("tone") == tone) for tone in _TONE_LABELS},
        "conflicting": sum(1 for e in entries if e.get("conflict")),
    }


def _quality_section(company: Company, support: Optional[dict[str, bool]] = None) -> dict[str, Any]:
    """Every researched field, grouped, so nothing silently disappears."""
    support = found_values.support(company) if support is None else support
    groups: dict[str, list[dict[str, Any]]] = {}
    entries: list[dict[str, Any]] = []
    for field in FIELD_CATALOG:
        entry = _field_entry(company, field, support)
        if entry is None:
            continue
        entries.append(entry)
        groups.setdefault(entry["tone"], []).append({
            key: entry.get(key) for key in (
                "field", "label", "section", "reason", "source_url", "source_tier",
                "source_tier_label", "evidence_count", "conflict",
            )
        })
    return {
        "id": SECTION_QUALITY,
        "title": dict((s[0], s[1]) for s in _SECTIONS)[SECTION_QUALITY],
        "subtitle": dict((s[0], s[2]) for s in _SECTIONS)[SECTION_QUALITY],
        "entries": [],
        "groups": [
            {"status": tone, "label": label, "tone": tone, "fields": groups[tone]}
            for tone, label in _TONE_LABELS.items() if tone in groups
        ],
        "coverage": _coverage(entries),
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
    support = found_values.support(company)
    for section_id, title, subtitle in _SECTIONS:
        if section_id == SECTION_QUALITY:
            sections.append(_quality_section(company, support))
            continue
        entries = _section_entries(company, section_id, postings, support)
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
            "unverified": quality["coverage"]["unverified"],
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
