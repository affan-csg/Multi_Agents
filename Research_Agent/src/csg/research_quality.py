"""Research quality measurement (Phase 0) -- read-only, no behaviour change.

Builds a per-company and per-run *research quality report* from rows that
already exist (``companies``, ``job_postings``, ``scores``, ``qualifications``,
``contacts``, ``company_research_assessments``, ``api_usage``). It never calls
Gemini, Hunter or the network, never writes to the database, and is not wired
into discovery, scoring, qualification or hand-off.

The point is to separate *API success* (Gemini answered, a row was written)
from *research success* (the facts are specific, evidence-backed and usable
for outreach). Every finding is reported with the measurement that produced
it, so a reviewer can check it against the stored records.

Inputs are plain dicts shaped like PostgREST rows -- the same shape that
``scripts/export_quality_fixtures.py`` writes -- so the report runs the same
way on an offline fixture and on a fresh read-only export.

Google Search grounding is **not** confirmation: a grounded claim's excerpt is
the model's own sentence attributed to a search result, and the cited page is
never read. Only a deterministic read of the cited page counts as
confirmation, and corroboration requires the same value from independent
publishers (see ``independence_group``). Definitions and thresholds are
rendered by ``render_metric_definitions``.

Measurement rules reuse the production logic where one exists
(``Config.classify``, ``Config.has_urgency``, ``Config.has_contract_language``,
``posting_validation.is_current_validated_posting``). Heuristics that are new
here (navigation-label detection, benefits/EEO boilerplate detection, contact
relevance buckets, evidence-strength classes, the grade) are *measurement
only*: nothing reads them to change a score, a qualification or a hand-off.
"""

from __future__ import annotations

import re
import statistics
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable, Optional
from .urls import safe_urlparse as urlparse

from .config import Config
from . import evidence_strength as evidence_strength_mod
from .evidence_strength import (
    CORE_FIELDS,
    _ACCEPTED,
    _CARRIED,
    _LIST_PROFILE_FIELDS,
    SUPPORTED_CLASSES,
    BEYOND_GROUNDING_CLASSES,
    _WEBSITE_TAGS,
    navigation_values,
    _meaningless_hiring_fit,
    _unverified_customers,
    _host,
    _as_list,
    _strings,
    _field_evidence,
    _field_values,
    independence_group,
    independent_support,
    evidence_strength,
)
from .models import JobPosting
from .research_assessment import RETIRED_CRITERIA
from .nav_labels import is_navigation_label, normalize_label as _norm_label
from .posting_validation import MAX_CURRENT_POSTING_AGE_DAYS, is_current_validated_posting

REPORT_VERSION = "research-quality-v5"

# ---------------------------------------------------------------------------
# Field taxonomy: which stored field serves which intelligence area.
# ---------------------------------------------------------------------------


INTELLIGENCE_AREAS: dict[str, tuple[str, ...]] = {
    "company_profile": (
        "official_website", "headquarters", "company_classification", "business_category",
        "industry", "description", "services", "products", "customers", "target_customers",
        "target_industries", "business_model", "legal_name", "trading_name", "founded_year",
        "parent_company", "subsidiaries", "operating_locations", "locations",
        "geographic_presence", "linkedin_url",
    ),
    "financials_growth": (
        "employee_range", "revenue", "revenue_currency", "revenue_period", "arr", "funding",
        "total_funding", "funding_rounds", "investors", "valuation", "market_cap",
        "growth_signals",
    ),
    "leadership": ("leadership", "founders"),
    "hiring": ("open_roles", "hiring_trends", "hiring_service_fit"),
    "technology": ("technology_stack", "github_url"),
}

# Intelligence the user asked for that no stage, site extractor or field
# currently produces. Reported so coverage numbers are not read as complete.
NOT_COLLECTED: tuple[str, ...] = (
    "sub_industry", "company_history_milestones", "acquisitions_made",
    "former_names_rebrands", "competitors", "csg_staffing_opportunities",
    "target_role_executives_with_sources", "posting_derived_technology",
    "hard_to_fill_or_reposted_roles", "cross_run_hiring_trends",
)


_RESEARCH_CALL_KIND = "enrich_firmographics"

# ---------------------------------------------------------------------------
# Heuristic vocabularies (measurement only).
# ---------------------------------------------------------------------------


_BOILERPLATE = re.compile(
    r"401\s*\(?k\)?|vest(ing|ed)\b|equal (employment )?opportunit|\beeo\b|e-verify|"
    r"reasonable accommodation|paid time off|\bpto\b|parental leave|family leave|"
    r"medical,? dental|dental|vision (insurance|coverage|plans?)|health (insurance|benefits|plans?)|"
    r"insurance|wellness|stipend|compensation (range|package)|salary range|pay range|"
    r"base (salary|pay)|equity|stock options?|\brsus?\b|perks|benefits|pay transparency|"
    r"background check|applicant privacy|privacy (notice|policy)|gender identity|"
    r"sexual orientation|veteran status|protected (class|veteran)|disabilit|national origin|"
    r"genetic information|marital status",
    re.IGNORECASE,
)
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+|\n+|•|;\s+")
_TAG = re.compile(r"<[^>]+>")

# Target buyer roles for CSG outreach, word-boundary matched.
TARGET_ROLES: dict[str, re.Pattern[str]] = {
    "ceo": re.compile(r"\bceo\b|chief executive", re.I),
    "cto": re.compile(r"\bcto\b|chief technology", re.I),
    "cio": re.compile(r"\bcio\b|chief information officer", re.I),
    "ciso": re.compile(r"\bciso\b|chief (information )?security", re.I),
    "chro": re.compile(r"\bchro\b|\bcpo\b|chief (people|human resources|talent)", re.I),
    "vp_engineering": re.compile(
        r"\b(vp|vice president|svp|evp|head|director)\b.*\b(engineering|technology|r&d)\b|"
        r"\bengineering (vp|head|director)\b", re.I),
    "head_of_talent_acquisition": re.compile(
        r"\b(head|director|vp|vice president|lead|manager)\b.*\b(talent acquisition|recruiting|recruitment)\b|"
        r"\btalent acquisition (lead|head|director|manager)\b", re.I),
}

_CONTACT_BUCKETS: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    ("talent_acquisition_leader", "high", re.compile(
        r"\b(head|director|vp|vice president|lead|manager|chief)\b.*\b(talent|recruit\w*)\b|"
        r"\btalent acquisition\b.*\b(head|director|lead|manager)\b", re.I)),
    ("engineering_leader", "high", re.compile(
        r"\bcto\b|\bcio\b|\bciso\b|chief (technology|information|security)|"
        r"\b(vp|vice president|head|director|svp)\b.*\b(engineering|technology|it|data|security|platform)\b|"
        r"\bengineering manager\b", re.I)),
    ("executive", "high", re.compile(r"\bceo\b|chief executive|\bfounder\b|\bpresident\b|\bcoo\b", re.I)),
    ("recruiter", "medium", re.compile(r"\brecruit\w*|\bsourcer\b|talent (partner|acquisition)", re.I)),
    ("hr_operations", "irrelevant", re.compile(
        r"benefits|payroll|hris|coordinator|assistant|"
        r"\b(people|hr|human resources)\b.*\b(specialist|generalist|associate|administrator)\b", re.I)),
    ("people_leader", "low", re.compile(
        r"\b(chief|vp|vice president|head|director)\b.*\b(people|hr|human resources)\b|\bchro\b", re.I)),
    ("hr_manager", "low", re.compile(
        r"\bpeople\b|\bhr\b|human resources|people ops|enablement|business partner", re.I)),
)

SEVERITY_DEFINITIONS: dict[str, str] = {
    "critical": ("The stored data would produce a wrong decision, or put a false statement in front "
                 "of outreach: a false disqualification, page junk accepted as a company fact, a "
                 "hiring status that other stored evidence contradicts, or a qualification number "
                 "the postings do not support. Any critical issue grades the company unreliable."),
    "major": ("Materially degrades accuracy, coverage or targeting, but does not by itself assert a "
              "falsehood: inflated relevance, boilerplate urgency, lost postings, missing hiring "
              "data, unusable contacts. A major issue blocks the strong grade only."),
    "minor": "Information a reviewer should see, with no effect on the grade.",
}

# code -> (severity, exact trigger)
ISSUE_DEFINITIONS: dict[str, tuple[str, str]] = {
    "hiring_evidence_conflict": ("critical",
        "hiring_signal is 'none' or 'confirmed', no credible current posting exists, and the site "
        "crawl found job links or research accepted open_roles"),
    "disqualified_on_suspect_postings": ("critical",
        "company status is disqualified, a navigation-label posting was scored, and no credible "
        "current posting exists"),
    "suspect_postings_scored": ("critical",
        "a current (scoreable) posting's title is a site navigation label"),
    "navigation_text_accepted": ("critical",
        "an accepted services/products/customers/target_customers/technology_stack value is a "
        "navigation, menu or cookie-banner label"),
    "qualification_unsupported_claim": ("critical",
        "a number in the qualification text exceeds the count from title+department (practice "
        "areas) or from role text without benefits/EEO sentences (urgency)"),
    "unconfirmed_postings_scored": ("major",
        "a scored careers-page listing has a title taken from its URL slug or has no posting date"),
    "hiring_data_missing": ("major",
        "no credible current posting and hiring_signal is neither 'none' nor 'confirmed', although "
        "the site crawl or research indicates open roles"),
    "empty_ats_board_accepted": ("major",
        "an ATS provider is recorded for the company, no stored posting came from it, and "
        "hiring_signal is 'none', 'confirmed' or empty (the board is not re-fetched)"),
    "live_postings_excluded_by_age": ("major",
        "a posting stamped as on a live ATS board is excluded only because it is older than the "
        "45-day limit"),
    "practice_relevance_inflated": ("major",
        "technology-relevant reqs fall by at least max(2, 25% of current reqs) when description "
        "text is ignored, or a technology practice area has 3 or more extra reqs from description "
        "text and its title+department count is at most half the full-text count"),
    "urgency_from_boilerplate": ("major",
        "urgency hits fall by at least max(2, 25% of current reqs) when benefits/EEO sentences are "
        "removed"),
    "grounding_rejection_overridden": ("major",
        "a field rejected by grounding validation was later accepted from the site crawl"),
    "website_tags_as_tech_stack": ("major",
        "technology_stack contains marketing-site instrumentation (e.g. tag managers, CMS)"),
    "qualification_unsupported_area_mention": ("major",
        "the pain summary names a practice area that has no current req by title+department"),
    "qualified_without_verified_assessment": ("major",
        "the company was qualified while its assessment was needs_review or unverified_pipeline, "
        "or had no assessment"),
    "irrelevant_contacts": ("major", "at least one contact falls in an irrelevant role bucket"),
    "no_relevant_contact": ("major", "contacts exist but none is rated high or medium relevance"),
    "contradicted_field": ("minor", "reconciliation recorded sources disagreeing on an accepted field"),
    "structurally_unreachable_readiness": ("minor",
        "the assessment cannot reach a higher readiness because no code path sets a required state"),
    "persona_substring_mislabel": ("minor",
        "a decision-maker is labelled technical_executive without a CTO/CIO title"),
    "parent_or_acquirer_present": ("minor", "research accepted a parent company"),
    "empty_grounding_stage": ("minor",
        "a research stage's final result was ungrounded or empty (after any retry)"),
}
_SEVERITY: dict[str, str] = {code: severity for code, (severity, _) in ISSUE_DEFINITIONS.items()}

# ---------------------------------------------------------------------------
# Evidence classes and grade thresholds.
# ---------------------------------------------------------------------------

# In precedence order: the first matching class wins.
EVIDENCE_CLASSES: dict[str, str] = {
    "navigation_text": "an accepted list value is a navigation, menu or cookie label",
    "not_meaningful": ("a hiring-fit statement that names no hiring in a specific function and no "
                       "staffing arrangement: careers-page copy or a count of remote roles. It is "
                       "not counted as a verified or supported fact"),
    "contradicted": "reconciliation or the outcome records disagreeing sources",
    "contested": "grounding validation rejected the field; the site crawl accepted it afterwards",
    "historical_only": ("a present-tense fact that only evidence older than its freshness window "
                        "states (see csg.freshness). The fact is kept; it does not count as "
                        "supported"),
    "page_confirmed_corroborated": "meets both page_confirmed and corroborated",
    "page_confirmed": ("the cited page was read and states every value: read deterministically by "
                       "the official-site crawl, or confirmed by page confirmation on a page of a "
                       "publisher of tier 3 or better (or the employer's own current postings). It "
                       "confirms the page says it, not that a third party agrees"),
    "corroborated": ("search-grounded only, but every accepted value is stated by sources from 2 or "
                     "more independent publishers, each tier 3 or better"),
    "unsupported": ("page confirmation read the cited pages and none of them states any of the "
                    "values"),
    "partly_unsupported": "page confirmation read the cited pages and some values are not stated",
    "grounded_authoritative": ("search-grounded only: one stored evidence item is tier 1-2, "
                               "medium or high confidence and direct. NOT confirmed against the "
                               "cited page"),
    "weak": ("anything else, including website instrumentation tags offered as a tech stack and "
             "customer names that nothing on the page ties to a customer relationship"),
}

GRADE_THRESHOLDS: dict[str, dict[str, float]] = {
    "strong": {"core_coverage": 0.90, "supported_share": 0.60, "beyond_grounding_share": 0.30,
               "target_roles": 2},
    "usable_with_review": {"core_coverage": 0.75, "supported_share": 0.40},
}


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _parse_dt(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _plain_text(html_or_text: str) -> str:
    return _TAG.sub(" ", html_or_text or "")


def split_boilerplate(description: str) -> tuple[str, str]:
    """Split a posting description into (role_text, boilerplate_text).

    A sentence is boilerplate when it carries benefits / compensation / EEO /
    legal-notice markers. Measurement only: scoring still reads the full text.
    """
    role, boiler = [], []
    for sentence in _SENTENCE_SPLIT.split(_plain_text(description)):
        sentence = sentence.strip()
        if not sentence:
            continue
        (boiler if _BOILERPLATE.search(sentence) else role).append(sentence)
    return " ".join(role), " ".join(boiler)


def _row_to_posting(row: dict[str, Any]) -> JobPosting:
    raw = row.get("raw_json") or row.get("raw") or {}
    practice_areas = raw.get("practice_areas") if isinstance(raw, dict) else None
    source = row.get("source") or "ats"
    return JobPosting(
        domain=row["domain"], ats_provider=row.get("ats_provider") if source == "ats" else None,
        source=source, external_id=str(row.get("external_id") or ""),
        title=row.get("title") or "", location=row.get("location"), department=row.get("department"),
        employment_type=row.get("employment_type"), url=row.get("url"),
        posted_at=_parse_dt(row.get("posted_at")), first_seen=_parse_dt(row.get("first_seen")),
        description=row.get("description") or "", raw=raw if isinstance(raw, dict) else {},
        delivery_fit=row.get("delivery_fit"), practice_area=row.get("practice_area"),
        practice_areas=[k for k in (practice_areas or []) if isinstance(k, str)],
    )


def _validation(row: dict[str, Any]) -> dict[str, Any]:
    raw = row.get("raw_json") or row.get("raw") or {}
    return (raw.get("_csg_validation") or {}) if isinstance(raw, dict) else {}


# ---------------------------------------------------------------------------
# Inputs
# ---------------------------------------------------------------------------

@dataclass
class CompanyInputs:
    """Everything stored about one company for one run."""

    company: dict[str, Any]
    run_id: Optional[str] = None
    postings: list[dict[str, Any]] = field(default_factory=list)
    postings_scope: str = "run"
    score: Optional[dict[str, Any]] = None
    qualification: Optional[dict[str, Any]] = None
    contacts: list[dict[str, Any]] = field(default_factory=list)
    assessment: Optional[dict[str, Any]] = None
    usage: list[dict[str, Any]] = field(default_factory=list)
    # "run": stored research state belongs to this run. "overwritten_after_run":
    # a later pass replaced it. "not_researched_in_run" / "unknown" otherwise.
    state_attribution: str = "unknown"


def state_attribution(company: dict[str, Any], run_usage: list[dict[str, Any]],
                      run_end: Optional[datetime]) -> str:
    """Whether the company row's research state can be attributed to a run.

    The ``companies`` row holds only the latest research, so a later pass
    silently replaces what a run produced.
    """
    finished = _parse_dt(((company.get("research_outcomes") or {}).get("_metrics") or {}).get("finished_at"))
    if finished and run_end and finished > run_end:
        return "overwritten_after_run"
    if not any(r.get("call_kind") == _RESEARCH_CALL_KIND for r in run_usage):
        return "not_researched_in_run"
    return "run" if finished and run_end else "unknown"


def call_breakdown(rows: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """Gemini usage rows counted by call type."""
    gemini = [r for r in rows if r.get("provider") == "gemini"]
    by_kind: dict[str, int] = {}
    for row in gemini:
        kind = row.get("call_kind") or "unknown"
        by_kind[kind] = by_kind.get(kind, 0) + 1
    return {"total": len(gemini), "by_call_kind": dict(sorted(by_kind.items())),
            "research_calls": by_kind.get(_RESEARCH_CALL_KIND, 0),
            "failed": sum(1 for r in gemini if r.get("success") is False)}


def inputs_from_bundle(bundle: dict[str, Any], run_id: str) -> list[CompanyInputs]:
    """Group snapshot rows into per-company inputs for one run.

    A company belongs to the run when it has a score row, an assessment or
    api_usage rows under that run_id, or postings stamped with it.
    """
    def by_domain(rows: Iterable[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
        grouped: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            if row.get("domain"):
                grouped.setdefault(row["domain"], []).append(row)
        return grouped

    scores = {r["domain"]: r for r in bundle.get("scores", []) if r.get("run_id") == run_id}
    quals = {r["domain"]: r for r in bundle.get("qualifications", []) if r.get("run_id") == run_id}
    assessments: dict[str, dict[str, Any]] = {}
    for row in sorted(bundle.get("assessments", []), key=lambda r: r.get("assessment_version") or 0):
        if row.get("source_run_id") == run_id:
            assessments[row["domain"]] = row
    usage = by_domain(r for r in bundle.get("api_usage", []) if r.get("run_id") == run_id)
    postings = by_domain(bundle.get("job_postings", []))
    contacts = by_domain(bundle.get("contacts", []))

    run = next((r for r in bundle.get("runs", []) if r.get("run_id") == run_id), {})
    run_end = _parse_dt(run.get("finished_at")) or max(
        (t for r in bundle.get("api_usage", []) if r.get("run_id") == run_id
         if (t := _parse_dt(r.get("created_at")))), default=None)

    run_postings = {
        domain: [p for p in rows if _validation(p).get("run_id") == run_id]
        for domain, rows in postings.items()
    }
    members = set(scores) | set(assessments) | set(usage) | {d for d, rows in run_postings.items() if rows}

    out: list[CompanyInputs] = []
    for company in bundle.get("companies", []):
        domain = company.get("domain")
        if domain not in members:
            continue
        stamped = run_postings.get(domain) or []
        out.append(CompanyInputs(
            company=company, run_id=run_id,
            postings=stamped or postings.get(domain, []),
            postings_scope="run" if stamped else "domain_all_runs",
            score=scores.get(domain), qualification=quals.get(domain),
            contacts=contacts.get(domain, []), assessment=assessments.get(domain),
            usage=usage.get(domain, []),
            state_attribution=state_attribution(company, usage.get(domain, []), run_end),
        ))
    return out


# ---------------------------------------------------------------------------
# Section builders
# ---------------------------------------------------------------------------


def _coverage_and_evidence(company: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    outcomes = company.get("research_outcomes") or {}
    reconciliation = (outcomes.get("_metrics") or {}).get("reconciliation") or {}
    conflict_fields = set(reconciliation.get("conflict_fields") or [])
    site_fields = ((outcomes.get("_site_profile") or {}).get("fields") or {})

    fields: dict[str, dict[str, Any]] = {}
    issues: list[dict[str, Any]] = []
    for name, outcome in outcomes.items():
        if name.startswith("_") or not isinstance(outcome, dict):
            continue
        status = outcome.get("status") or "unknown"
        entry: dict[str, Any] = {"status": status}
        if status in (_ACCEPTED, _CARRIED):
            evidence = _field_evidence(company, name, outcome)
            conflicted = evidence_strength_mod.real_conflict(
                company, name, outcome, evidence, name in conflict_fields or bool(outcome.get("conflict")))
            strength = evidence_strength(outcome, evidence, field_name=name, company=company,
                                         conflicted=conflicted)
            support = independent_support(company, name, outcome, evidence)
            values = _field_values(outcome, evidence, name)
            nav = navigation_values(values) if name in _LIST_PROFILE_FIELDS else []
            website_tags = [v for v in values if _norm_label(v) in _WEBSITE_TAGS] \
                if name == "technology_stack" else []
            if nav:
                strength = "navigation_text"
            elif name == "customers" and _unverified_customers(company, evidence, values):
                strength = "weak"
            elif name == "hiring_service_fit" and _meaningless_hiring_fit(outcome, evidence):
                strength = "not_meaningful"
            elif website_tags and len(website_tags) == len(values) and not conflicted:
                strength = "weak"
            entry.update({
                "strength": strength,
                "source_tier": outcome.get("source_tier") or min(
                    (e["source_tier"] for e in evidence if isinstance(e.get("source_tier"), int)), default=None),
                "verification": outcome.get("verification") or "gemini_grounded_search",
                "confirmation": ("page_read" if outcome.get("verification") == "official_site_fetch"
                                 or strength.startswith("page_confirmed")
                                 else "search_grounded_only"),
                "independent_support": support,
                "carried_forward": status == _CARRIED,
                "values_sample": values[:6],
            })
            if nav:
                entry["navigation_values"] = nav
                issues.append(_issue("navigation_text_accepted", field=name, values=nav,
                                     source=outcome.get("verification")))
            if website_tags:
                entry["website_tags"] = website_tags
                issues.append(_issue("website_tags_as_tech_stack", field=name, values=website_tags,
                                     only_tags=len(website_tags) == len(values)))
            if outcome.get("previous_rejection"):
                issues.append(_issue("grounding_rejection_overridden", field=name,
                                     previous_rejection=outcome.get("previous_rejection")))
            if conflicted:
                issues.append(_issue("contradicted_field", field=name))
        elif outcome.get("reason"):
            entry["reason"] = outcome.get("reason")
        if name in site_fields:
            entry["site_profile"] = site_fields[name]
        fields[name] = entry

    def area_summary(names: Iterable[str]) -> dict[str, Any]:
        names = list(names)
        present = [n for n in names if n in fields]
        accepted = [n for n in present if fields[n]["status"] in (_ACCEPTED, _CARRIED)]
        not_applicable = [n for n in present if fields[n]["status"] == "not_applicable"]
        strength_counts: dict[str, int] = {}
        for n in accepted:
            strength_counts[fields[n]["strength"]] = strength_counts.get(fields[n]["strength"], 0) + 1
        applicable = len(names) - len(not_applicable)
        return {
            "fields": len(names), "applicable": applicable, "accepted": len(accepted),
            "never_researched": [n for n in names if n not in fields],
            "missing_or_rejected": [n for n in present if n not in accepted and n not in not_applicable],
            "strength": strength_counts,
            "coverage": round(len(accepted) / applicable, 3) if applicable else None,
        }

    coverage = {
        "core": area_summary(CORE_FIELDS),
        "areas": {area: area_summary(names) for area, names in INTELLIGENCE_AREAS.items()},
        "not_collected": list(NOT_COLLECTED),
    }
    accepted_entries = [f for f in fields.values() if f["status"] in (_ACCEPTED, _CARRIED)]
    strength_total: dict[str, int] = {}
    for entry in accepted_entries:
        strength_total[entry["strength"]] = strength_total.get(entry["strength"], 0) + 1
    total = len(accepted_entries)

    def share(classes: tuple[str, ...]) -> Optional[float]:
        return round(sum(strength_total.get(c, 0) for c in classes) / total, 3) if total else None

    evidence = {
        "accepted_fields": total,
        "strength": strength_total,
        "supported_share": share(SUPPORTED_CLASSES),
        "beyond_grounding_share": share(BEYOND_GROUNDING_CLASSES),
        "page_read_fields": sum(1 for f in accepted_entries if f["confirmation"] == "page_read"),
        "search_grounded_only_fields": sum(
            1 for f in accepted_entries if f["confirmation"] == "search_grounded_only"),
        "corroborated_fields": sum(1 for f in accepted_entries if f["independent_support"]["corroborated"]),
        "pipeline_reported_verified": ((outcomes.get("_summary") or {}).get("counts") or {}).get("verified"),
        "pipeline_summary_status": (outcomes.get("_summary") or {}).get("status"),
        "note": ("Search-grounded fields rest on the model's own sentence attributed to a search "
                 "result. Only page_read fields were confirmed against their cited page."),
        "fields": fields,
    }
    return coverage, evidence, issues


def _issue(code: str, **detail: Any) -> dict[str, Any]:
    return {"code": code, "severity": _SEVERITY.get(code, "minor"), **detail}


def _classify_title_department(cfg: Config, posting: JobPosting) -> list[str]:
    return cfg.classify(posting.title, posting.department or "")


def _hiring(cfg: Config, inputs: CompanyInputs, as_of: datetime) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    company = inputs.company
    outcomes = company.get("research_outcomes") or {}
    site = outcomes.get("_site_profile") or {}
    issues: list[dict[str, Any]] = []

    postings = [_row_to_posting(r) for r in inputs.postings]
    current = [p for p in postings if is_current_validated_posting(p, now=as_of)]

    aged_out_live: list[JobPosting] = []
    for posting in postings:
        if posting in current:
            continue
        validation = posting.raw.get("_csg_validation") or {}
        if validation.get("active_source") != "live_ats_board":
            continue
        reference = posting.posted_at or posting.first_seen
        if reference is None:
            continue
        # Normalise both sides: a live ATS/JSON-LD posting date is often
        # tz-aware while as_of may be naive -- a mix raises TypeError and would
        # crash the quality report for the whole company.
        ref_naive = reference.replace(tzinfo=None) if reference.tzinfo is not None else reference
        as_of_naive = as_of.replace(tzinfo=None) if as_of.tzinfo is not None else as_of
        age = (as_of_naive - ref_naive).total_seconds() / 86400
        stripped = posting.model_copy(update={"posted_at": None, "first_seen": None})
        if age > MAX_CURRENT_POSTING_AGE_DAYS and is_current_validated_posting(stripped, now=as_of):
            aged_out_live.append(posting)

    suspects = []
    for posting in postings:
        validation = posting.raw.get("_csg_validation") or {}
        slug = (posting.url or "").rstrip("/").rsplit("/", 1)[-1]
        slug_title = _norm_label(slug.replace("-", " ").replace("_", " "))
        reasons = []
        if is_navigation_label(posting.title):
            reasons.append("title_is_navigation_label")
        if validation.get("active_source") == "live_careers_listing":
            if slug_title and slug_title == _norm_label(posting.title) and not re.search(r"\d{3,}", slug):
                reasons.append("title_derived_from_url_slug")
            if posting.posted_at is None:
                reasons.append("no_posting_date")
        if reasons:
            suspects.append({"title": posting.title, "url": posting.url, "reasons": reasons,
                             "scored": posting in current})

    nav_urls = {s["url"] for s in suspects if s["scored"] and "title_is_navigation_label" in s["reasons"]}

    stored_relevant = [p for p in current if cfg.classify(p.title, f"{p.department or ''} {p.description or ''}")]
    title_relevant = [p for p in current if _classify_title_department(cfg, p)]
    tech_title_relevant = [p for p in current
                           if [k for k in _classify_title_department(cfg, p) if k != "non_tech_ops"]]
    description_driven = [
        {"title": p.title, "full_text_areas": cfg.classify(p.title, f"{p.department or ''} {p.description or ''}"),
         "title_department_areas": _classify_title_department(cfg, p)}
        for p in current
        if cfg.classify(p.title, f"{p.department or ''} {p.description or ''}") != _classify_title_department(cfg, p)
    ]
    area_counts_title: dict[str, int] = {}
    area_counts_full: dict[str, int] = {}
    for posting in current:
        for key in _classify_title_department(cfg, posting):
            area_counts_title[key] = area_counts_title.get(key, 0) + 1
        for key in cfg.classify(posting.title, f"{posting.department or ''} {posting.description or ''}"):
            area_counts_full[key] = area_counts_full.get(key, 0) + 1
    tech_full_relevant = [p for p in current if [
        k for k in cfg.classify(p.title, f"{p.department or ''} {p.description or ''}") if k != "non_tech_ops"]]
    overstated_areas = {
        key: {"full_text": count, "title_department": area_counts_title.get(key, 0)}
        for key, count in area_counts_full.items()
        if key != "non_tech_ops" and count - area_counts_title.get(key, 0) >= 3
        and area_counts_title.get(key, 0) <= count / 2
    }

    urgency_full = [p for p in current if cfg.has_urgency(f"{p.title} {p.description}")]
    urgency_role = [p for p in current if cfg.has_urgency(f"{p.title} {split_boilerplate(p.description)[0]}")]
    contract_full = [p for p in current
                     if cfg.has_contract_language(f"{p.title} {p.employment_type or ''} {p.description}")]
    contract_role = [p for p in current if cfg.has_contract_language(
        f"{p.title} {p.employment_type or ''} {split_boilerplate(p.description)[0]}")]

    job_link_count = site.get("job_link_count") or 0
    open_roles = outcomes.get("open_roles") or {}
    open_roles_accepted = open_roles.get("status") in (_ACCEPTED, _CARRIED)
    hiring_signal = company.get("hiring_signal")
    credible_current = [p for p in current if p.url not in nav_urls]

    other_evidence = []
    if job_link_count:
        other_evidence.append(f"site crawl found {job_link_count} job links")
    if open_roles_accepted:
        other_evidence.append("grounded research accepted open_roles")
    if not credible_current and other_evidence:
        # "none"/"confirmed" assert something about hiring that other evidence
        # contradicts; "unknown" only fails to find it.
        code = "hiring_evidence_conflict" if hiring_signal in ("none", "confirmed") else "hiring_data_missing"
        issues.append(_issue(code, hiring_signal=hiring_signal,
                             credible_current_postings=0, other_evidence=other_evidence))
    scored_nav = [s for s in suspects if s["scored"] and s["url"] in nav_urls]
    scored_unconfirmed = [s for s in suspects if s["scored"] and s["url"] not in nav_urls]
    if scored_nav:
        issues.append(_issue("suspect_postings_scored", postings=[s["title"] for s in scored_nav]))
    if scored_unconfirmed:
        issues.append(_issue("unconfirmed_postings_scored",
                             postings=[s["title"] for s in scored_unconfirmed]))
    if company.get("status") == "disqualified" and scored_nav and not credible_current:
        issues.append(_issue("disqualified_on_suspect_postings", dq_reason=company.get("dq_reason")))
    if aged_out_live:
        issues.append(_issue("live_postings_excluded_by_age", count=len(aged_out_live),
                             max_age_days=MAX_CURRENT_POSTING_AGE_DAYS))
    provider = company.get("ats_provider")
    # Only a concern when the recorded board is actually the basis of the
    # signal. A company confirmed hiring from its careers page (or a grounded
    # search) can also carry a detected ATS provider that happened to list
    # nothing -- that empty board is irrelevant to the signal and not a quality
    # problem, so do not flag it when another source produced counted openings.
    method = company.get("job_discovery_method")
    confirmed_elsewhere = hiring_signal == "confirmed" and method not in (None, "ats")
    if (provider and not any(p.ats_provider == provider for p in postings)
            and hiring_signal in ("none", "confirmed", None)
            and not confirmed_elsewhere):
        issues.append(_issue("empty_ats_board_accepted", ats_provider=provider,
                             ats_token=company.get("ats_token"), detected_by=company.get("ats_detected_by")))
    tech_drop = len(tech_full_relevant) - len(tech_title_relevant)
    if current and (tech_drop >= max(2, round(0.25 * len(current))) or overstated_areas):
        issues.append(_issue("practice_relevance_inflated", req_count=len(current),
                             tech_relevant_full_text=len(tech_full_relevant),
                             tech_relevant_title_department=len(tech_title_relevant),
                             overstated_areas=overstated_areas))
    if len(urgency_full) - len(urgency_role) >= max(2, round(0.25 * len(current) if current else 2)):
        issues.append(_issue("urgency_from_boilerplate", urgency_hits_full_text=len(urgency_full),
                             urgency_hits_role_text=len(urgency_role)))

    dated = [p for p in current if p.posted_at is not None]
    hiring = {
        "hiring_signal": hiring_signal,
        "job_source": company.get("job_source"),
        "ats_provider": provider,
        "ats_token": company.get("ats_token"),
        "ats_detected_by": company.get("ats_detected_by"),
        "job_discovery_method": company.get("job_discovery_method"),
        "careers_url": company.get("careers_url"),
        "postings_scope": inputs.postings_scope,
        "stored_postings": len(postings),
        "current_validated": len(current),
        "credible_current": len(credible_current),
        "live_but_excluded_by_age": len(aged_out_live),
        "dated_share": round(len(dated) / len(current), 3) if current else None,
        "suspect_postings": suspects,
        "site_profile_job_links": job_link_count,
        "grounded_open_roles": _strings(open_roles.get("value")) if open_roles_accepted else [],
        "relevance": {
            "relevant_full_text": len(stored_relevant),
            "relevant_title_department": len(title_relevant),
            "tech_relevant_full_text": len(tech_full_relevant),
            "tech_relevant_title_department": len(tech_title_relevant),
            "practice_counts_full_text": area_counts_full,
            "practice_counts_title_department": area_counts_title,
            "description_driven_classifications": description_driven,
        },
        "signals": {
            "urgency_hits_full_text": len(urgency_full),
            "urgency_hits_role_text": len(urgency_role),
            "contract_hits_full_text": len(contract_full),
            "contract_hits_role_text": len(contract_role),
        },
        "as_of": as_of.isoformat(),
    }
    return hiring, issues


def _people(inputs: CompanyInputs) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    company = inputs.company
    issues: list[dict[str, Any]] = []
    leaders: list[dict[str, Any]] = []
    for item in company.get("research_evidence") or []:
        if item.get("field") not in ("leadership", "founders"):
            continue
        claim = item.get("claim") or {}
        people = claim.get("founders") if isinstance(claim, dict) and "founders" in claim else [claim]
        for person in _as_list(people):
            if isinstance(person, dict) and person.get("title"):
                leaders.append({"title": person.get("title"), "source_tier": item.get("source_tier"),
                                "confidence": item.get("confidence"), "source_host": _host(item.get("source_url"))})
    roles_found = sorted({role for role, pattern in TARGET_ROLES.items()
                          for leader in leaders if pattern.search(leader["title"] or "")})

    contacts = []
    for contact in inputs.contacts:
        position = contact.get("position") or ""
        bucket, relevance = "other", "irrelevant"
        for name, level, pattern in _CONTACT_BUCKETS:
            if pattern.search(position):
                bucket, relevance = name, level
                break
        contacts.append({"position": position, "bucket": bucket, "relevance": relevance,
                         "seniority": contact.get("seniority"), "verification": contact.get("verification"),
                         "confidence": contact.get("confidence")})
    relevant = [c for c in contacts if c["relevance"] in ("high", "medium")]
    irrelevant = [c for c in contacts if c["relevance"] == "irrelevant"]
    if contacts and irrelevant:
        issues.append(_issue("irrelevant_contacts", count=len(irrelevant), of=len(contacts),
                             positions=[c["position"] for c in irrelevant]))
    if contacts and not relevant:
        issues.append(_issue("no_relevant_contact", contacts=len(contacts)))

    mislabels = []
    assessment = inputs.assessment or {}
    for person in assessment.get("decision_makers") or []:
        title = person.get("title") or ""
        if person.get("persona") == "technical_executive" and not TARGET_ROLES["cto"].search(title) \
                and not TARGET_ROLES["cio"].search(title):
            mislabels.append({"title": title, "persona": person.get("persona")})
    if mislabels:
        issues.append(_issue("persona_substring_mislabel", people=mislabels))

    people = {
        "leaders_found": len(leaders),
        "leaders": leaders[:12],
        "target_roles_found": roles_found,
        "target_roles_missing": [r for r in TARGET_ROLES if r not in roles_found],
        "contacts": contacts,
        "contacts_relevant": len(relevant),
        "contacts_total": len(contacts),
    }
    return people, issues


def _assessment(inputs: CompanyInputs) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    assessment = inputs.assessment
    if not assessment:
        return {"present": False}, []
    issues: list[dict[str, Any]] = []
    criteria = {row.get("criterion"): row.get("result") for row in assessment.get("criteria_assessments") or []
                if row.get("criterion") not in RETIRED_CRITERIA}
    people = assessment.get("decision_makers") or []
    unreachable = []
    if not any(p.get("linkedin_validation") == "validated" and p.get("official_site_validation") == "validated"
               for p in people):
        unreachable.append("fully_researched: no decision-maker is LinkedIn- and official-site-validated "
                           "(no code path sets these states)")
    if unreachable:
        issues.append(_issue("structurally_unreachable_readiness", reasons=unreachable))
    return {
        "present": True,
        "assessment_version": assessment.get("assessment_version"),
        "readiness_status": assessment.get("readiness_status"),
        "prospecting_disposition": assessment.get("prospecting_disposition"),
        "criteria": criteria,
        "unmet_required": sorted(k for k, v in criteria.items() if v != "met"),
        "structurally_unreachable": unreachable,
    }, issues


_AREA_CLAIM = re.compile(r"([A-Z][A-Za-z/&\- ]{1,40}?)\s*\((\d+)\s+(?:open\s+)?(?:reqs?|roles?|requisitions?|postings?)\)")
_URGENCY_CLAIM = re.compile(r"urgency language (?:appears )?in (\d+)", re.I)
# Named practice areas a qualification narrative can assert as a hiring focus.
_AREA_MENTIONS: dict[str, re.Pattern[str]] = {
    "ai_ml": re.compile(r"\bAI/ML\b|\bmachine learning\b", re.I),
    "cybersecurity_grc": re.compile(r"\bcybersecurity\b|\bGRC\b", re.I),
    "data_engineering": re.compile(r"\bdata engineering\b", re.I),
    "cloud": re.compile(r"\bcloud\b(?!-native)", re.I),
    "devops": re.compile(r"\bdevops\b|\bSRE\b|site reliability", re.I),
    "devsecops_platform": re.compile(r"\bdevsecops\b|\bplatform engineering\b", re.I),
}


def _area_key(cfg: Config, display: str) -> Optional[str]:
    target = re.sub(r"[^a-z0-9]", "", display.lower())
    for area in cfg.practice_areas:
        key = area.key.replace("_", "")
        if target and (target == key or target.startswith(key) or key.startswith(target)):
            return area.key
    return None


def _qualification(cfg: Config, inputs: CompanyInputs, hiring: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    qualification = inputs.qualification
    if not qualification:
        return {"qualified": False}, []
    issues: list[dict[str, Any]] = []
    text = f"{qualification.get('pain_summary') or ''} {qualification.get('recommended_angle') or ''}"
    title_counts = hiring["relevance"]["practice_counts_title_department"]
    checks = []
    for display, number in _AREA_CLAIM.findall(text):
        key = _area_key(cfg, display.strip())
        if key is None:
            continue
        claimed, supported = int(number), title_counts.get(key, 0)
        checks.append({"claim": f"{display.strip()} ({number} reqs)", "practice_area": key,
                       "claimed": claimed, "title_department_count": supported,
                       "supported": claimed <= supported})
    for number in _URGENCY_CLAIM.findall(text):
        supported = hiring["signals"]["urgency_hits_role_text"]
        checks.append({"claim": f"urgency language in {number} postings", "claimed": int(number),
                       "role_text_count": supported, "supported": int(number) <= supported})
    counted = {c.get("practice_area") for c in checks}
    pain = qualification.get("pain_summary") or ""
    mentions = []
    for key, pattern in _AREA_MENTIONS.items():
        if key in counted or not pattern.search(pain):
            continue
        mentions.append({"practice_area": key, "title_department_count": title_counts.get(key, 0),
                         "supported": title_counts.get(key, 0) > 0})
    unsupported = [c for c in checks if not c["supported"]]
    if unsupported:
        issues.append(_issue("qualification_unsupported_claim", claims=[c["claim"] for c in unsupported]))
    unsupported_mentions = [m["practice_area"] for m in mentions if not m["supported"]]
    if unsupported_mentions:
        issues.append(_issue("qualification_unsupported_area_mention", practice_areas=unsupported_mentions))
    assessment = inputs.assessment or {}
    if assessment.get("prospecting_disposition") == "needs_review" or \
            assessment.get("readiness_status") in (None, "unverified_pipeline"):
        issues.append(_issue("qualified_without_verified_assessment",
                             readiness=assessment.get("readiness_status"),
                             disposition=assessment.get("prospecting_disposition")))
    return {"qualified": True, "model": qualification.get("model"),
            "claim_checks": checks, "area_mentions": mentions,
            "unsupported_claims": len(unsupported) + len(unsupported_mentions)}, issues


def _gemini(inputs: CompanyInputs) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    outcomes = inputs.company.get("research_outcomes") or {}
    metrics = outcomes.get("_metrics") or {}
    issues: list[dict[str, Any]] = []
    stage_metrics = metrics.get("stage_metrics") or []
    empty = [s.get("stage") for s in stage_metrics
             if s.get("reason") in ("ungrounded_response", "empty_response")]
    if empty:
        issues.append(_issue("empty_grounding_stage", stages=empty))
    rows = [r for r in inputs.usage if r.get("provider") == "gemini"]
    calls = call_breakdown(rows)
    latencies = [r["latency_ms"] for r in rows
                 if r.get("call_kind") == _RESEARCH_CALL_KIND and isinstance(r.get("latency_ms"), (int, float))]

    def total(key: str) -> int:
        return sum(r.get(key) or 0 for r in rows)

    prompt, completion, total_tokens = total("prompt_tokens"), total("completion_tokens"), total("total_tokens")
    fresh_accepted = sum(1 for name, o in outcomes.items()
                         if not name.startswith("_") and isinstance(o, dict) and o.get("status") == _ACCEPTED
                         and o.get("verification") != "official_site_fetch")
    return {
        "calls": calls,
        "research_state_counter": metrics.get("provider_calls"),
        "research_state_finished_at": metrics.get("finished_at"),
        "stages": [{"stage": s.get("stage"), "calls": s.get("calls"), "elapsed_ms": s.get("elapsed_ms"),
                    "reason": s.get("reason")} for s in stage_metrics],
        "empty_grounding_stages": empty,
        "research_elapsed_ms": metrics.get("elapsed_ms"),
        "research_latency_ms": {"median": statistics.median(latencies) if latencies else None,
                                "max": max(latencies) if latencies else None},
        "tokens": {"prompt": prompt, "completion": completion, "total": total_tokens,
                   "unattributed": max(total_tokens - prompt - completion, 0),
                   "note": "this company's calls in the run; unattributed = total - prompt - "
                           "completion (thinking + search-tool tokens, not recorded before Phase 0)"},
        "accepted_fields_from_gemini": fresh_accepted,
        "accepted_fields_per_research_call": (
            round(fresh_accepted / calls["research_calls"], 2)
            if inputs.state_attribution == "run" and calls["research_calls"] else None),
    }, issues


def _parent_flag(company: dict[str, Any]) -> list[dict[str, Any]]:
    outcome = (company.get("research_outcomes") or {}).get("parent_company") or {}
    if outcome.get("status") not in (_ACCEPTED, _CARRIED):
        return []
    evidence = _field_evidence(company, "parent_company", outcome)
    values = _field_values(outcome, evidence, "parent_company")
    return [_issue("parent_or_acquirer_present", parent=values[:3],
                   note="targeting and company type do not consider the parent today")]


# ---------------------------------------------------------------------------
# Grade
# ---------------------------------------------------------------------------

_S, _U = GRADE_THRESHOLDS["strong"], GRADE_THRESHOLDS["usable_with_review"]
GRADE_RULES = {
    "unreliable": "any critical issue",
    "strong": (f"no critical and no major issue; core coverage >= {_S['core_coverage']:.2f}; supported "
               f"share >= {_S['supported_share']:.2f}; beyond-grounding share >= "
               f"{_S['beyond_grounding_share']:.2f}; at least 1 credible current posting or "
               f"hiring_signal 'none'; at least {_S['target_roles']:.0f} target roles identified"),
    "usable_with_review": (f"no critical issue; core coverage >= {_U['core_coverage']:.2f}; supported "
                           f"share >= {_U['supported_share']:.2f}"),
    "weak": "everything else",
}


def grade(coverage: dict[str, Any], evidence: dict[str, Any], hiring: dict[str, Any],
          people: dict[str, Any], issues: list[dict[str, Any]]) -> dict[str, Any]:
    critical = [i["code"] for i in issues if i["severity"] == "critical"]
    major = [i["code"] for i in issues if i["severity"] == "major"]
    core = coverage["core"]["coverage"] or 0.0
    supported = evidence["supported_share"] or 0.0
    beyond = evidence["beyond_grounding_share"] or 0.0
    roles = len(people["target_roles_found"])
    hiring_ok = hiring["credible_current"] > 0 or hiring["hiring_signal"] == "none"
    if critical:
        label = "unreliable"
    elif (not major and core >= _S["core_coverage"] and supported >= _S["supported_share"]
          and beyond >= _S["beyond_grounding_share"] and hiring_ok and roles >= _S["target_roles"]):
        label = "strong"
    elif core >= _U["core_coverage"] and supported >= _U["supported_share"]:
        label = "usable_with_review"
    else:
        label = "weak"
    return {
        "grade": label,
        "components": {"core_coverage": core, "supported_share": supported,
                       "beyond_grounding_share": beyond,
                       "credible_current_postings": hiring["credible_current"],
                       "target_roles_found": roles},
        "critical_issues": sorted(set(critical)),
        "major_issues": sorted(set(major)),
    }


def render_metric_definitions() -> str:
    """The definitions document, generated from the constants the report uses
    so the two cannot drift."""
    lines = [
        f"# Research quality metric definitions ({REPORT_VERSION})", "",
        "Generated from `csg.research_quality`; do not edit by hand. **Diagnostic only:** no "
        "production code reads these metrics, and they do not affect scoring, qualification or "
        "hand-off.", "",
        "## Grounding is not confirmation", "",
        "- **Search-grounded:** Gemini returned a source URL and a support segment. The segment is "
        "the model's own wording; grounding alone never reads the cited page.",
        "- **Page-confirmed:** the cited page was read and states the value: by the official-site "
        "crawl, or by page confirmation (leadership, identity, funding, headcount, hiring and "
        "technology claims). A page that merely loads confirms nothing.",
        "- **Claim grades:** contradicted, page_confirmed, corroborated, date_unknown (a page states "
        "a present-tense claim but gives no date), grounded_only (unread or undecidable), "
        "historical (only out-of-date evidence states a present-tense claim) and unsupported "
        "(read, and not stated).",
        "- **Freshness:** present-tense claims need evidence within a per-field window: leadership, "
        "headcount, revenue, ARR and total funding 365 days; headquarters, legal name, website, "
        "unstaged funding and technology 730; hiring statements 180; open roles 45. Founders, "
        "funding rounds, acquisitions and claims that name their own period are historical facts "
        "and do not expire.",
        "- **Corroborated:** the identical normalized value is stated by 2 or more independent "
        "publishers, each tier 3 or better. Company-authored sources (own and parent domains, "
        "hosts sharing the company's name stem, press wires, SEC filings, LinkedIn company pages) "
        "count as ONE publisher. Unresolved redirect links never count. Free-text values rarely "
        "match exactly, so they are rarely corroborated. Syndication or copying between "
        "publishers cannot be detected because page text is not stored.", "",
        "## Evidence classes (first match wins)", "", "| Class | Definition |", "|---|---|",
    ]
    lines += [f"| {name} | {text} |" for name, text in EVIDENCE_CLASSES.items()]
    lines += [
        "", "## Coverage and shares", "",
        "- **Accepted fields:** status accepted_and_mapped or carried_forward.",
        f"- **Core coverage:** accepted core fields / applicable core fields. Core fields: "
        f"{', '.join(CORE_FIELDS)}. Not-applicable fields leave the denominator; never-researched "
        "fields stay in it.",
        f"- **Supported share:** accepted fields in {', '.join(SUPPORTED_CLASSES)} / accepted fields.",
        f"- **Beyond-grounding share:** accepted fields in {', '.join(BEYOND_GROUNDING_CLASSES)} / "
        "accepted fields.",
        "- **Credible current posting:** passes the production current-posting rules and its title "
        "is not a navigation label.",
        f"- **Target roles:** {', '.join(TARGET_ROLES)} (matched against research leadership titles).", "",
        "## Grades", "", "| Grade | Rule (checked in this order) |", "|---|---|",
    ]
    lines += [f"| {name} | {GRADE_RULES[name]} |" for name in ("unreliable", "strong", "usable_with_review", "weak")]
    lines += ["", "## Severity", "", "| Severity | Definition |", "|---|---|"]
    lines += [f"| {name} | {text} |" for name, text in SEVERITY_DEFINITIONS.items()]
    lines += ["", "## Issue codes", "", "| Code | Severity | Exact trigger |", "|---|---|---|"]
    order = {"critical": 0, "major": 1, "minor": 2}
    lines += [f"| {code} | {severity} | {trigger} |"
              for code, (severity, trigger) in sorted(ISSUE_DEFINITIONS.items(), key=lambda kv: order[kv[1][0]])]
    lines += ["", "## State attribution", "",
              "The `companies` row keeps only the latest research. Each company report says whether "
              "that state belongs to the run (`run`), was replaced by a later pass "
              "(`overwritten_after_run`), had no research calls in the run "
              "(`not_researched_in_run`), or cannot be determined (`unknown`). Run-level grade and "
              "issue counts include only `run`."]
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Public entry points
# ---------------------------------------------------------------------------

def company_quality_report(cfg: Config, inputs: CompanyInputs, *, as_of: Optional[datetime] = None) -> dict[str, Any]:
    company = inputs.company
    reference = as_of or _parse_dt((inputs.score or {}).get("scored_at")) or \
        _parse_dt(company.get("last_checked")) or datetime.now(timezone.utc)

    coverage, evidence, issues = _coverage_and_evidence(company)
    hiring, hiring_issues = _hiring(cfg, inputs, reference)
    people, people_issues = _people(inputs)
    assessment, assessment_issues = _assessment(inputs)
    qualification, qualification_issues = _qualification(cfg, inputs, hiring)
    gemini, gemini_issues = _gemini(inputs)
    issues = (issues + hiring_issues + people_issues + assessment_issues
              + qualification_issues + gemini_issues + _parent_flag(company))

    score = inputs.score or {}
    metrics = score.get("metrics") or {}
    return {
        "report_version": REPORT_VERSION,
        "domain": company.get("domain"),
        "name": company.get("name"),
        "run_id": inputs.run_id,
        "state_attribution": inputs.state_attribution,
        "company_status": company.get("status"),
        "score": {"score": score.get("score"), "tier": score.get("tier"),
                  "req_count": metrics.get("req_count"), "relevant_reqs": metrics.get("relevant_reqs"),
                  "urgency_hits": metrics.get("urgency_hits")} if score else None,
        "grade": grade(coverage, evidence, hiring, people, issues),
        "coverage": coverage,
        "evidence": evidence,
        "hiring": hiring,
        "people": people,
        "assessment": assessment,
        "qualification": qualification,
        "gemini": gemini,
        "issues": issues,
    }


def run_quality_report(cfg: Config, bundle: dict[str, Any], run_id: str) -> dict[str, Any]:
    companies = [company_quality_report(cfg, inputs) for inputs in inputs_from_bundle(bundle, run_id)]
    attributable = [r for r in companies if r["state_attribution"] == "run"]
    grades: dict[str, int] = {}
    issue_counts: dict[str, int] = {}
    for report in attributable:
        grades[report["grade"]["grade"]] = grades.get(report["grade"]["grade"], 0) + 1
        for code in {i["code"] for i in report["issues"]}:
            issue_counts[code] = issue_counts.get(code, 0) + 1
    run = next((r for r in bundle.get("runs", []) if r.get("run_id") == run_id), {})
    return {
        "report_version": REPORT_VERSION,
        "run_id": run_id,
        "run_label": run.get("label"),
        "companies": len(companies),
        "attributable_companies": len(attributable),
        "not_attributable": {r["domain"]: r["state_attribution"] for r in companies
                             if r["state_attribution"] != "run"},
        "grades": grades,
        "api_success_vs_research_success": {
            "companies_with_successful_research_calls": sum(
                1 for r in companies
                if r["gemini"]["calls"]["research_calls"] > r["gemini"]["calls"]["failed"]),
            "attributable_companies_graded_strong_or_usable":
                grades.get("strong", 0) + grades.get("usable_with_review", 0),
        },
        "issue_counts": dict(sorted(issue_counts.items(), key=lambda kv: (-kv[1], kv[0]))),
        "gemini_calls": call_breakdown(r for r in bundle.get("api_usage", []) if r.get("run_id") == run_id),
        "grade_rules": GRADE_RULES,
        "company_reports": companies,
    }


def render_markdown(run_report: dict[str, Any]) -> str:
    """Human-readable summary of a run report (the JSON stays the source of truth)."""
    calls = run_report["gemini_calls"]
    lines = [f"# Research quality -- {run_report.get('run_label') or run_report['run_id']}",
             "", f"Run `{run_report['run_id']}` | companies: {run_report['companies']} "
             f"(research state attributable to this run: {run_report['attributable_companies']})", "",
             f"Gemini calls: {calls['total']} {calls['by_call_kind']}, failed: {calls['failed']}", "",
             f"Grades (attributable companies only): {run_report['grades']}", ""]
    lines.append("| Company | State | Grade | Core cov. | Supported | Beyond grounding | Current reqs (credible) | "
                 "Relevant full-text -> title/dept | Urgency full -> role | Target roles | "
                 "Relevant contacts | Critical issues |")
    lines.append("|---|---|---|---|---|---|---|---|---|---|---|---|")
    for r in run_report["company_reports"]:
        h, g = r["hiring"], r["grade"]
        lines.append(
            f"| {r['domain']} | {r['state_attribution']} | {g['grade']} | {g['components']['core_coverage']} | "
            f"{g['components']['supported_share']} | {g['components']['beyond_grounding_share']} | "
            f"{h['current_validated']} ({h['credible_current']}) | "
            f"{h['relevance']['relevant_full_text']} -> {h['relevance']['relevant_title_department']} | "
            f"{h['signals']['urgency_hits_full_text']} -> {h['signals']['urgency_hits_role_text']} | "
            f"{', '.join(r['people']['target_roles_found']) or '-'} | "
            f"{r['people']['contacts_relevant']}/{r['people']['contacts_total']} | "
            f"{', '.join(g['critical_issues']) or '-'} |")
    lines += ["", "## Issue counts (attributable companies affected)", ""]
    lines += [f"- {code}: {count}" for code, count in run_report["issue_counts"].items()]
    return "\n".join(lines) + "\n"
