"""How strong the evidence behind one accepted research field is.

Used by the research summary, the qualification gate and the quality report,
so all three mean the same thing by "authoritative", "corroborated" and
"weak". It classifies stored evidence; it never accepts or rejects a claim.
"""

from __future__ import annotations

import hashlib
import re
from datetime import date, datetime, timezone
from typing import Any, Iterable, Optional
from .urls import safe_urlparse as urlparse

from . import claim_quality, freshness, geo_scope, headcount, source_authority
from .aliases import stored_aliases
from .nav_labels import is_navigation_label, normalize_label as _norm_label

# The company facts a usable research row should hold.
CORE_FIELDS: tuple[str, ...] = (
    "official_website", "headquarters", "employee_range", "company_classification",
    "business_category", "leadership", "services", "hiring_service_fit",
    "revenue", "funding", "industry", "description",
)

_ACCEPTED = "accepted_and_mapped"

# What a claim's own cited page said when it was read (see page_confirmation).
PAGE_CONFIRMED_RESULT = "confirmed"
PAGE_CONTRADICTED_RESULT = "contradicted"
PAGE_HISTORICAL_RESULT = "confirmed_historical"
PAGE_UNDATED_RESULT = "stated_date_unknown"
PAGE_REFUTED_RESULTS = ("not_stated", "irrelevant_page", PAGE_CONTRADICTED_RESULT)
# The grade of one claimed value, strongest statement first.
CLAIM_GRADES = ("contradicted", "page_confirmed", "corroborated", "date_unknown", "grounded_only",
                "historical", "unsupported")
# Facts with one stored value: other evidence items are alternatives, not parts.
_SINGLE_VALUE_ATTRIBUTES = {
    "official_website": "website", "headquarters": "headquarters",
    "employee_range": "employee_count", "funding": "funding", "revenue": "revenue",
}

_CARRIED = "carried_forward"

# Fields whose values are lists of offerings/customers -- where navigation
# text leaking from a site crawl shows up.
_LIST_PROFILE_FIELDS = ("services", "products", "customers", "target_customers", "technology_stack")
# How the site crawl establishes a customer name today (site_profile.CUSTOMER_BASIS).
VERIFIED_CUSTOMER_BASIS = "case_study_link_and_image"

SUPPORTED_CLASSES = ("page_confirmed_corroborated", "page_confirmed", "corroborated", "grounded_authoritative")

BEYOND_GROUNDING_CLASSES = ("page_confirmed_corroborated", "page_confirmed", "corroborated")

# Publishers whose content about a company is written by that company.
DATABASE_GROUP = "company_databases"
_COMPANY_AUTHORED_HOSTS = frozenset({
    "prnewswire.com", "businesswire.com", "globenewswire.com", "accesswire.com", "newswire.com",
    "prweb.com", "einpresswire.com", "sec.gov",
})

_SECOND_LEVEL = frozenset({"co", "com", "org", "net", "ac", "gov"})

# Website-instrumentation tags: evidence of the marketing site's build, not of
# the engineering stack a staffing pitch could reference. Single source of
# truth lives in claim_quality (imported above); re-exported here under the
# name the quality report already reads.
_WEBSITE_TAGS = claim_quality.WEBSITE_TAGS


def navigation_values(values: Iterable[str]) -> list[str]:
    """Navigation labels among ``values``; joined strings ("Research;
    Resources; Log in") are split first."""
    out = []
    for value in values:
        parts = [p.strip() for p in re.split(r"[;|\u2022]", value or "")] if re.search(r"[;|\u2022]", value or "") else [value]
        out.extend(p for p in parts if p and is_navigation_label(p))
    return out


def _host(url: Any) -> str:
    try:
        host = urlparse(str(url or "")).netloc.lower()
    except ValueError:
        return ""
    return host[4:] if host.startswith("www.") else host


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def _strings(value: Any) -> list[str]:
    """Flatten a claim value into its human-readable strings."""
    out: list[str] = []
    for item in _as_list(value):
        if isinstance(item, str):
            out.append(item)
        elif isinstance(item, dict):
            for key in ("name", "title", "value", "label"):
                if isinstance(item.get(key), str):
                    out.append(item[key])
                    break
    return out


def _field_evidence(company: dict[str, Any], field_name: str, outcome: dict[str, Any]) -> list[dict[str, Any]]:
    evidence = company.get("research_evidence") or []
    keys = set(outcome.get("evidence_keys") or [])
    matched = [e for e in evidence if keys and e.get("evidence_key") in keys]
    return matched or [e for e in evidence if e.get("field") == field_name]


def _field_values(outcome: dict[str, Any], evidence: list[dict[str, Any]], field_name: str) -> list[str]:
    if "value" in outcome:
        return _strings(outcome.get("value"))
    values: list[str] = []
    for item in evidence:
        claim = item.get("claim") or {}
        value = claim.get(field_name, claim) if isinstance(claim, dict) else claim
        if isinstance(value, dict) and field_name in ("leadership", "founders"):
            value = value.get("founders", value)
        values.extend(_strings(value))
    return values


def _registrable(host: str) -> str:
    parts = host.split(":")[0].split(".")
    if len(parts) >= 3 and len(parts[-1]) == 2 and parts[-2] in _SECOND_LEVEL:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def _label(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


def _company_labels(company: dict[str, Any]) -> set[str]:
    """Name stems that mark a host as controlled by the company or its parent."""
    labels = set()
    for url in (company.get("website"), company.get("careers_url"), f"https://{company.get('domain') or ''}"):
        host = _host(url)
        if host:
            labels.add(_label(_registrable(host).split(".")[0]))
    labels.add(_label(company.get("name") or ""))
    for alias in stored_aliases(company):
        labels.add(_label(_registrable(alias).split(".")[0]))
    parent = (company.get("research_outcomes") or {}).get("parent_company") or {}
    if parent.get("status") in (_ACCEPTED, _CARRIED):
        for value in _strings(parent.get("value")):
            labels.add(_label(re.sub(r"\b(inc|llc|ltd|corp|corporation|plc)\b\.?", "", value, flags=re.I)))
    return {label for label in labels if len(label) >= 4}


def item_tier(item: dict[str, Any], company: dict[str, Any]) -> Optional[int]:
    """The source tier of an evidence item. A page on the company's own domain
    or on a rebrand proven by its redirect is the company itself (tier 1), even
    when the item was stored before that proof existed."""
    tier = item.get("source_tier") if isinstance(item.get("source_tier"), int) else None
    host = _host(item.get("source_url"))
    # The company's own domain was tiered correctly when stored; a rebrand
    # domain was not, if the proof of it came later.
    if host and any(host == d or host.endswith("." + d) for d in stored_aliases(company)):
        return 1
    # A publisher recognised since the item was stored may rank better than it
    # did then; the stored tier is never made worse.
    current = source_authority.tier_of(item.get("source_url"))
    return min(tier, current) if tier is not None else tier


def independence_group(url: Any, company: dict[str, Any]) -> Optional[str]:
    """The publisher a source counts as, for corroboration.

    Everything the company writes about itself is one group,
    ``company_controlled``: its own and parent domains, hosts sharing its name
    stem (a rebrand on another TLD), press wires, SEC filings and LinkedIn
    company pages. All company databases are one group, ``company_databases``.
    Other sources group by registrable domain. Unresolved
    grounding-redirect links have no identifiable publisher and never count.

    The name-stem rule errs toward *less* corroboration. Limitation: page text
    is not stored, so syndication or one publisher copying another cannot be
    detected.
    """
    host = _host(url)
    if not host or host.startswith("vertexaisearch."):
        return None
    registrable = _registrable(host)
    if registrable in _COMPANY_AUTHORED_HOSTS:
        return "company_controlled"
    if registrable == "linkedin.com" and "/company/" in str(url):
        return "company_controlled"
    stem = _label(registrable.split(".")[0])
    if any(stem.startswith(label) or (len(stem) >= 4 and label.startswith(stem))
           for label in _company_labels(company)):
        return "company_controlled"
    # Company databases (Crunchbase, ZoomInfo, Owler, Wikipedia ...) copy and aggregate one another,
    # so any number of them is one voice, never independent corroboration of each other.
    if source_authority.kind_of(url) == source_authority.DATABASE:
        return DATABASE_GROUP
    return registrable


def _claim_atoms(value: Any) -> set[str]:
    """Comparable atomic values; two sources agree only on an identical atom."""
    if value is None:
        return set()
    if isinstance(value, list):
        return set().union(*[_claim_atoms(v) for v in value]) if value else set()
    if isinstance(value, dict):
        if "founders" in value:
            return _claim_atoms(value["founders"])
        if value.get("name"):
            return {_norm_label(str(value["name"]))} - {""}
        return {_norm_label(" ".join(str(value[k]) for k in sorted(value) if value[k]))} - {""}
    return {_norm_label(str(value))} - {""}


def _evidence_atoms(item: dict[str, Any], field_name: str) -> set[str]:
    claim = item.get("claim")
    if isinstance(claim, dict) and field_name in claim:
        claim = claim[field_name]
    return _claim_atoms(claim)


def ungrounded(item: dict[str, Any]) -> bool:
    """The model's word alone: no grounding, and no page read has confirmed it.

    Such a claim is never one of the sources that corroborate a value, whatever
    website it cites.
    """
    return bool(item.get("model_reported")) and (
        (item.get("page_check") or {}).get("result") != PAGE_CONFIRMED_RESULT)


def independent_support(company: dict[str, Any], field_name: str, outcome: dict[str, Any],
                        evidence: list[dict[str, Any]]) -> dict[str, Any]:
    """Which independent publishers state each accepted value."""
    eligible = [
        (item, group) for item in evidence
        if isinstance(tier := item_tier(item, company), int) and tier <= 3
        and not page_refuted(item) and not ungrounded(item)
        and (group := independence_group(item.get("source_url"), company))
    ]
    if "value" in outcome:
        values = _claim_atoms(outcome.get("value"))
    else:
        values = set().union(*[_evidence_atoms(item, field_name) for item in evidence]) if evidence else set()
    agreeing = [v for v in values
                if len({group for item, group in eligible if v in _evidence_atoms(item, field_name)
                        and _value_result(item, v, field_name) not in PAGE_REFUTED_RESULTS
                        and not _stale_for(item, v, field_name)}) >= 2]
    return {
        "publishers": sorted({group for _, group in eligible}),
        "values": len(values),
        "values_corroborated": len(agreeing),
        "corroborated": bool(values) and len(agreeing) == len(values),
    }


def value_id(atom: str) -> str:
    """Identifies one claimed value inside a page check without repeating it."""
    return hashlib.sha256(atom.encode("utf-8")).hexdigest()[:16]


def page_refuted(item: dict[str, Any]) -> bool:
    """The item's cited page was read and backs none of its claim."""
    return (item.get("page_check") or {}).get("result") in PAGE_REFUTED_RESULTS


def _today() -> date:
    return datetime.now(timezone.utc).date()


def _expired(row: dict[str, Any]) -> bool:
    try:
        return _today() > date.fromisoformat(str(row.get("valid_until")))
    except ValueError:
        return False  # age does not matter for this value


def _row_stale(row: dict[str, Any]) -> bool:
    """A checked value whose evidence is too old to speak for the present."""
    if row.get("claim_kind") == freshness.HISTORICAL_FACT:
        return False
    if row.get("result") == PAGE_HISTORICAL_RESULT or row.get("currency") == freshness.HISTORICAL:
        return True
    return _expired(row)  # recent when it was read, and since lapsed


def _row_of(item: dict[str, Any], atom: str) -> Optional[dict[str, Any]]:
    for row in (item.get("page_check") or {}).get("values") or []:
        if row.get("id") == value_id(atom):
            return row
    return None


def _url_stale(item: dict[str, Any], field_name: str) -> bool:
    return freshness.url_is_stale(field_name, item.get("claim"), item.get("source_url"), _today())


def _stale_for(item: dict[str, Any], atom: str, field_name: str) -> bool:
    row = None if item.get("verification_method") == "official_site_fetch" else _row_of(item, atom)
    return _row_stale(row) if row else _url_stale(item, field_name)


def item_stale(item: dict[str, Any], field_name: str) -> bool:
    """Everything this item says is too old for a present-tense claim."""
    rows = (item.get("page_check") or {}).get("values") or []
    if rows and item.get("verification_method") != "official_site_fetch":
        return all(_row_stale(row) for row in rows)
    return _url_stale(item, field_name)


def unverified_customer_item(item: dict[str, Any]) -> bool:
    """A customer list the site crawl read as any short line under a heading:
    it was on the page, which says nothing about who the customers are."""
    return (item.get("field") == "customers" and item.get("verification_method") == "official_site_fetch"
            and item.get("extraction") != VERIFIED_CUSTOMER_BASIS)


def _unverified_customers(company: dict[str, Any], evidence: list[dict[str, Any]],
                          values: list[str]) -> bool:
    if any(unverified_customer_item(e) for e in evidence):
        return True
    name = str(company.get("name") or "")
    return any(claim_quality.customer_name_problem(v, name) for v in values)


def hiring_statement(claim: Any) -> str:
    """The words of one hiring-fit claim, whatever key it was filed under."""
    if isinstance(claim, dict):
        return " ".join(filter(None, (hiring_statement(v) for v in claim.values())))
    if isinstance(claim, list):
        return " ".join(filter(None, (hiring_statement(v) for v in claim)))
    return claim if isinstance(claim, str) else ""


def _meaningless_hiring_fit(outcome: dict[str, Any], evidence: list[dict[str, Any]]) -> bool:
    claims = [outcome["value"]] if "value" in outcome else [e.get("claim") for e in evidence]
    statements = [s for s in map(hiring_statement, claims) if s]
    return bool(statements) and all(claim_quality.hiring_fit_problem(s) for s in statements)


def _value_result(item: dict[str, Any], atom: str, field_name: str) -> Optional[str]:
    if unverified_customer_item(item):
        return None
    if item.get("verification_method") == "official_site_fetch":
        return PAGE_HISTORICAL_RESULT if _url_stale(item, field_name) else PAGE_CONFIRMED_RESULT
    row = _row_of(item, atom)
    if row is None:
        return None
    if row.get("result") == PAGE_CONFIRMED_RESULT and _row_stale(row):
        return PAGE_HISTORICAL_RESULT
    return row.get("result")


def _standing(company: dict[str, Any], field_name: str, outcome: dict[str, Any],
              evidence: list[dict[str, Any]]) -> tuple[set[str], list[dict[str, Any]]]:
    """The values the field stands for, and the evidence that asserts them."""
    attribute = _SINGLE_VALUE_ATTRIBUTES.get(field_name)
    if attribute:
        url = (company.get(attribute) or {}).get("url") if isinstance(company.get(attribute), dict) else None
        evidence = [e for e in evidence if url and e.get("source_url") == url] or evidence
    if "value" in outcome:
        values = _claim_atoms(outcome.get("value"))
    else:
        values = set().union(*[_evidence_atoms(e, field_name) for e in evidence]) if evidence else set()
    return values, evidence


def _place(item: dict[str, Any]) -> Optional[tuple[str, str]]:
    """(city, state code) of a headquarters claim, or None without both."""
    claim = item.get("claim")
    hq = claim.get("headquarters") if isinstance(claim, dict) else None
    if not isinstance(hq, dict):
        return None
    city, state = _norm_label(str(hq.get("city") or "")), geo_scope.normalize_state(hq.get("state"))
    return (city, state) if city and state else None


def _own_page_states(company: dict[str, Any], field_name: str, atom: str,
                     asserting: list[dict[str, Any]], evidence: list[dict[str, Any]]) -> bool:
    """The company's own page, read by code, states this headquarters.

    Without this, the one URL the value was stored with decides alone: a press release
    that does not repeat the address outweighed the structured address on the company's
    own "about" page. The city and the state must both match; a page that contradicts
    the value is still decisive (checked first)."""
    if field_name != "headquarters":
        return False
    wanted = {place for e in asserting if (place := _place(e))}
    owned = [d for d in (str(company.get("domain") or "").lower(), *stored_aliases(company)) if d]
    return any(
        e.get("verification_method") == "official_site_fetch"
        and any((host := _host(e.get("source_url"))) == d or host.endswith("." + d) for d in owned)
        and not item_stale(e, field_name) and _place(e) in wanted
        for e in evidence)


def claim_grades(company: dict[str, Any], field_name: str, outcome: dict[str, Any],
                 evidence: list[dict[str, Any]]) -> dict[str, str]:
    """Grade of every standing value of one accepted field (CLAIM_GRADES)."""
    values, standing = _standing(company, field_name, outcome, evidence)
    grades = {}
    for atom in values:
        asserting = [e for e in standing if atom in _evidence_atoms(e, field_name)]
        results = [_value_result(e, atom, field_name) for e in asserting]
        live = [e for e, result in zip(asserting, results) if result not in PAGE_REFUTED_RESULTS]
        publishers = {
            group for e in live
            if not _stale_for(e, atom, field_name) and not ungrounded(e)
            and isinstance(tier := item_tier(e, company), int) and tier <= 3
            and (group := independence_group(e.get("source_url"), company))
        }
        if PAGE_CONTRADICTED_RESULT in results:
            grades[atom] = "contradicted"
        elif PAGE_CONFIRMED_RESULT in results or _own_page_states(company, field_name, atom, asserting, evidence):
            grades[atom] = "page_confirmed"
        elif len(publishers) >= 2:
            grades[atom] = "corroborated"
        elif results and all(r in PAGE_REFUTED_RESULTS for r in results):
            grades[atom] = "unsupported"
        elif live and all(_stale_for(e, atom, field_name) for e in live):
            grades[atom] = "historical"
        elif PAGE_UNDATED_RESULT in results:
            grades[atom] = "date_unknown"
        else:
            grades[atom] = "grounded_only"
    return grades


def _page_class(company: dict[str, Any], field_name: str, outcome: dict[str, Any],
                evidence: list[dict[str, Any]]) -> Optional[str]:
    """The class page reading decides, or None when it settles nothing."""
    if not any(e.get("page_check") or item_stale(e, field_name) for e in evidence):
        return None
    grades = list(claim_grades(company, field_name, outcome, evidence).values())
    if not grades:
        return None
    if "contradicted" in grades:
        return "contradicted"
    if all(g == "page_confirmed" for g in grades):
        return "page_confirmed"
    if all(g == "unsupported" for g in grades):
        return "unsupported"
    if all(g in ("historical", "unsupported") for g in grades) and "historical" in grades:
        return "historical_only"
    if "unsupported" in grades:
        return "partly_unsupported"
    return None


def historical_fields(company: dict[str, Any], fields: Iterable[str]) -> list[str]:
    """Accepted fields about the present that only older evidence states."""
    return sorted(f for f in fields if accepted_field_strength(company, f) == "historical_only")


def page_refutation(company: dict[str, Any], field_name: str) -> Optional[str]:
    """Why an accepted field is not a verified fact: reading the cited pages
    refuted it ("contradicted", "unsupported"), or what it says establishes
    nothing ("not_meaningful")."""
    outcome = (company.get("research_outcomes") or {}).get(field_name) or {}
    evidence = _field_evidence(company, field_name, outcome)
    found = _page_class(company, field_name, outcome, evidence)
    if found in ("contradicted", "unsupported"):
        return found
    if field_name == "hiring_service_fit" and _meaningless_hiring_fit(outcome, evidence):
        return "not_meaningful"
    return None


def single_source_supports(item: dict[str, Any], field_name: str, company: dict[str, Any]) -> bool:
    """One trustworthy source, of a kind that can settle this claim, states it.

    The statement is the provider's grounding segment for that source (or, for
    the company's own pages, the page itself); it is never the model's own
    assertion. A second source is welcome (``corroborated``) but not required.
    The source must be the company itself, a wire or filing, or -- for claims a
    newsroom reports, such as funding and headcount -- a publisher that edits
    what it prints. A database or review site never settles a claim alone.
    """
    tier = item_tier(item, company)
    if not isinstance(tier, int) or tier > 3:
        return False
    if item.get("confidence") not in ("high", "medium"):
        return False
    if item.get("evidence_type") != "direct" and not item.get("grounded_statement"):
        return False
    if page_refuted(item) or item_stale(item, field_name):
        return False
    if item.get("source_text") == "search_snippet":
        return False    # a line quoted by a search engine, not a page anyone here has read
    owned = (str(company.get("domain") or ""), *stored_aliases(company))
    kind = source_authority.kind_of(item.get("source_url"), own_hosts=tuple(d for d in owned if d))
    if tier <= 2:
        return True
    return source_authority.settles_alone(kind, field_name)


def evidence_strength(outcome: dict[str, Any], evidence: list[dict[str, Any]], *, field_name: str,
                      company: dict[str, Any], conflicted: bool) -> str:
    """Class of one accepted field; see EVIDENCE_CLASSES (navigation_text is
    applied by the caller, which inspects the values)."""
    # A headcount band that overlaps another statement of it is not a conflict;
    # ``conflicted`` already carries that judgement (see real_conflict, which
    # also says whether two headquarters are one place in other words).
    if conflicted or (outcome.get("conflict") and field_name != "employee_range"
                      and real_conflict(company, field_name, outcome, evidence, True)):
        return "contradicted"
    if outcome.get("previous_rejection"):
        return "contested"
    page_read = outcome.get("verification") == "official_site_fetch"
    if page_read and evidence and all(item_stale(e, field_name) for e in evidence):
        return "historical_only"
    corroborated = independent_support(company, field_name, outcome, evidence)["corroborated"]
    checked = None if page_read else _page_class(company, field_name, outcome, evidence)
    if checked and checked != "page_confirmed":
        return checked
    if page_read or checked:
        return "page_confirmed_corroborated" if corroborated else "page_confirmed"
    if corroborated:
        return "corroborated"
    # A source that was read and did not state the claim casts doubt on its
    # unread siblings: one supporting source is enough only if none failed.
    if not any(page_refuted(e) for e in evidence) and any(
            single_source_supports(e, field_name, company) for e in evidence):
        return "grounded_authoritative"
    return "weak"


def real_conflict(company: dict[str, Any], field_name: str, outcome: dict[str, Any],
                  evidence: list[dict[str, Any]], flagged: bool) -> bool:
    """A recorded conflict that still stands. Headcount bands that overlap were
    flagged by an older rule that compared a band with its own lower bound, and
    headquarters by one that read "US" and "United States" as two places."""
    if flagged and field_name == "headquarters":
        accepted = (company.get("headquarters") or {}).get("value") if isinstance(company.get("headquarters"), dict) else None
        others = [(c or {}).get("value") for c in outcome.get("conflicts") or []]
        return not others or not all(geo_scope.same_place(accepted, other) for other in others)
    if not flagged or field_name != "employee_range":
        return flagged
    stated = [outcome.get("value"), (company.get("employee_count") or {}).get("value")
              if isinstance(company.get("employee_count"), dict) else None]
    stated += [(c or {}).get("value") for c in outcome.get("conflicts") or []]
    stated += [(e.get("claim") or {}).get("employee_range") for e in evidence]
    bounds = [b for b in (headcount.range_bounds(v) for v in stated if v not in (None, "")) if b]
    return any(headcount.bounds_disagree(x, y) for i, x in enumerate(bounds) for y in bounds[i + 1:])


def accepted_field_strength(company: dict[str, Any], field_name: str) -> str:
    """Evidence class of one accepted field of a stored company."""
    outcomes = company.get("research_outcomes") or {}
    outcome = outcomes.get(field_name) or {}
    reconciliation = (outcomes.get("_metrics") or {}).get("reconciliation") or {}
    evidence = _field_evidence(company, field_name, outcome)
    values = _field_values(outcome, evidence, field_name)
    if field_name in _LIST_PROFILE_FIELDS and navigation_values(values):
        return "navigation_text"
    if field_name == "customers" and _unverified_customers(company, evidence, values):
        return "weak"
    if field_name == "hiring_service_fit" and _meaningless_hiring_fit(outcome, evidence):
        return "not_meaningful"
    flagged = field_name in set(reconciliation.get("conflict_fields") or []) or bool(outcome.get("conflict"))
    return evidence_strength(
        outcome, evidence, field_name=field_name, company=company,
        conflicted=real_conflict(company, field_name, outcome, evidence, flagged))


def parent_values(company: dict[str, Any]) -> list[str]:
    """The accepted parent or acquirer names, if any."""
    outcome = (company.get("research_outcomes") or {}).get("parent_company") or {}
    if outcome.get("status") not in (_ACCEPTED, _CARRIED):
        return []
    return _field_values(outcome, _field_evidence(company, "parent_company", outcome), "parent_company")[:3]
