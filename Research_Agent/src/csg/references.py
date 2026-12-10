"""The references behind each accepted fact, as a reader should see them.

For every fact: the evidence grade, who published each source and of what kind,
the URL, and where available a short passage and a date. Two different things
are called "excerpt" in stored evidence and they must not look alike:

* a **page passage** is text read from the cited page by the official-site
  crawl or by page confirmation: it can be quoted;
* a **grounding statement** is the search provider's own sentence, attributed to
  that source. The page was not read, so it is shown as what the provider said,
  never as a quotation.

Nothing here is generated: every field comes from stored evidence, and a passage
is shown only if a page read produced it.
"""

from __future__ import annotations

import re
from typing import Any, Optional

from . import evidence_strength, source_authority
from .aliases import stored_aliases

# evidence_strength class -> (grade, label). The grade is the policy's A-E.
GRADES: dict[str, tuple[str, str]] = {
    "page_confirmed_corroborated": ("corroborated", "Page read and independently corroborated"),
    "corroborated": ("corroborated", "Independently corroborated by two or more sources"),
    "page_confirmed": ("supported", "Supported: the cited page was read and states it"),
    "grounded_authoritative": ("supported", "Supported by one trustworthy source (search-grounded, page not read)"),
    "partly_unsupported": ("partial", "Partly supported: some values are not stated by the cited page"),
    "historical_only": ("historical", "Historical: only evidence too old for a present claim"),
    "unsupported": ("weak", "Not supported: the cited page does not state it"),
    "contested": ("weak", "Contested: grounding rejected it and another source supplied it"),
    "contradicted": ("contradicted", "Contradicted by a source"),
    "navigation_text": ("weak", "Weak: website menu text, not a fact"),
    "not_meaningful": ("weak", "Weak: says nothing about hiring need"),
    "weak": ("weak", "Weak or unverified"),
}

# Who is speaking: the company about itself, or someone else about the company.
REPORTED_BY = {"official": "company_reported", "independent": "independently_reported"}
ATTRIBUTION_LABELS = {
    "corroborated": "Corroborated: two or more independent sources agree",
    "independently_reported": "Independently reported: a source other than the company states it",
    "company_reported": "Company-reported: only the company's own pages state it",
    "none": "No source on file",
}

_TRAILING_URL = re.compile(r"\s*\((?:https?://)[^)\s]+\)\s*$")
_LEADING_LABEL = re.compile(r"^[A-Za-z ]{3,30}:\s+")


def grade_of(strength: str) -> tuple[str, str]:
    return GRADES.get(strength, ("weak", "Weak or unverified"))


def _statement(item: dict[str, Any]) -> Optional[str]:
    text = str(item.get("excerpt") or "").strip()
    if not text:
        return None
    return _LEADING_LABEL.sub("", _TRAILING_URL.sub("", text)).strip() or None


def _first(*values: Any) -> Any:
    return next((v for v in values if v), None)


def _item_reference(company: dict[str, Any], field: str, item: dict[str, Any]) -> dict[str, Any]:
    check = item.get("page_check") or {}
    rows = check.get("values") or []
    read_rows = [r for r in rows if r.get("excerpt") and r.get("result") in (
        "confirmed", "confirmed_historical", "stated_date_unknown", "stated_by_low_authority_source")]
    owned = tuple(d for d in (str(company.get("domain") or ""), *stored_aliases(company)) if d)
    url = item.get("source_url")
    kind = source_authority.kind_of(url, own_hosts=owned)
    tier = evidence_strength.item_tier(item, company)
    group = evidence_strength.independence_group(url, company)
    site_read = item.get("verification_method") == "official_site_fetch"
    passage = _first(*(r.get("excerpt") for r in read_rows)) or (
        str(item.get("excerpt") or "").strip() or None if site_read else None)
    grounding = None if passage else (_statement(item) if item.get("grounded_statement") else None)
    reason = _first(check.get("reason"),
                    "read from the company's own page" if site_read else None,
                    "the search provider attributed this statement to the source; the page was not read"
                    if grounding else None)
    return {
        "publisher": source_authority.host_of(url),
        "publisher_kind": kind,
        "publisher_kind_label": source_authority.label(kind),
        # Whoever the grading treats as the company speaking is company-reported: its own hosts, but
        # also a press release on a wire, an SEC filing or its LinkedIn page.
        "reported_by": REPORTED_BY["official"] if (kind == "official" or group == "company_controlled")
        else REPORTED_BY["independent"],
        "independence_group": group,
        "tier": tier,
        "url": url,
        "page_passage": passage,
        "grounding_statement": grounding,
        "published": _first(check.get("page_published"), *(r.get("evidence_date") for r in rows)),
        "updated": check.get("page_modified"),
        "read_at": _first(check.get("checked_at") if passage else None, item.get("retrieved_at")),
        "page_read": bool(passage),
        "check_result": check.get("result"),
        "currency": _first(*(r.get("currency") for r in rows)),
        "reason": reason,
    }


def field_references(company: dict[str, Any], field: str) -> dict[str, Any]:
    """Grade and references of one accepted field of a stored company."""
    outcome = (company.get("research_outcomes") or {}).get(field) or {}
    strength = evidence_strength.accepted_field_strength(company, field)
    grade, label = grade_of(strength)
    evidence = [e for e in evidence_strength._field_evidence(company, field, outcome)
                if not e.get("informational") or e.get("verification_method") == "official_site_fetch"]
    refs, seen, ungrounded = [], set(), []
    for item in evidence:
        ref = _item_reference(company, field, item)
        key = (ref["url"], ref["page_passage"] or ref["grounding_statement"])
        if key in seen or not ref["url"]:
            continue
        seen.add(key)
        refs.append(ref)
        if evidence_strength.ungrounded(item):
            ungrounded.append(ref)
    # Strongest first: a page that was read, then the better publisher.
    refs.sort(key=lambda r: (not r["page_read"], r["tier"] if isinstance(r["tier"], int) else 9))
    reporters = {r["reported_by"] for r in refs}
    independent = [r for r in refs if r["reported_by"] == REPORTED_BY["independent"]]
    # Distinct *voices*, not hosts: every company database counts as one, and a link that did not
    # resolve to a publisher counts as none.
    voices = {r["independence_group"] for r in independent
              if r["independence_group"] and r not in ungrounded}
    if grade == "corroborated" or len(voices) >= 2:
        attribution = "corroborated"
    elif independent:
        attribution = "independently_reported"
    elif reporters:
        attribution = "company_reported"
    else:
        attribution = "none"
    return {"evidence_class": strength, "grade": grade, "grade_label": label,
            "attribution": attribution, "attribution_label": ATTRIBUTION_LABELS[attribution],
            "references": refs[:6]}
