"""Synthetic research snapshot for the quality-report tests.

Every company, person-free contact title, URL and number here is invented
(``.example`` domains). Each company reproduces one defect pattern that was
hand-verified in production data, without containing any of that data. The
shape matches PostgREST rows, as written by export_quality_fixtures.py.
"""

from __future__ import annotations

from typing import Any

RUN_ID = "disc-synthetic-0001"
READ_AT = "2026-03-01T12:05:00+00:00"   # the run read every board
_SCORED_AT = "2026-03-01T12:20:00+00:00"
_RECENT = "2026-02-20T00:00:00+00:00"
_OLD = "2025-11-01T00:00:00+00:00"


def _outcome(value: Any = None, *, keys: list[str] | None = None, **extra: Any) -> dict[str, Any]:
    out: dict[str, Any] = {"status": "accepted_and_mapped", "evidence_keys": keys or [], **extra}
    if value is not None:
        out["value"] = value
    return out


def _evidence(key: str, field: str, claim: Any, url: str, *, tier: int = 1, confidence: str = "high",
              kind: str = "direct") -> dict[str, Any]:
    return {"evidence_key": key, "field": field, "claim": claim, "source_url": url, "source_tier": tier,
            "confidence": confidence, "evidence_type": kind}


def _posting(domain: str, ident: str, title: str, description: str = "", *, posted_at: str = _RECENT,
             source: str = "live_ats_board", department: str = "", url: str | None = None,
             dated: bool = True) -> dict[str, Any]:
    ats = source == "live_ats_board"
    return {
        "domain": domain, "ats_provider": "greenhouse" if ats else "careers_page",
        "source": "ats" if ats else "careers_page",
        "external_id": ident, "title": title, "department": department, "location": "Remote",
        "url": url or f"https://{domain}/jobs/{ident}",
        "posted_at": posted_at if dated else None, "first_seen": posted_at,
        "description": description,
        "raw_json": {"_csg_validation": {"ownership": "verified", "current": "verified",
                                         "active_source": source, "run_id": RUN_ID,
                                         "retrieved_at": READ_AT}},
    }


def _company(domain: str, name: str, outcomes: dict[str, Any], evidence: list[dict[str, Any]] | None = None,
             *, finished_at: str = "2026-03-01T12:10:00+00:00", **extra: Any) -> dict[str, Any]:
    outcomes = {**outcomes, "_metrics": {
        "provider_calls": 2, "finished_at": finished_at,
        "stage_metrics": [{"stage": "identity", "calls": 1, "reason": None},
                          {"stage": "profile", "calls": 1, "reason": None}],
    }}
    return {"domain": domain, "name": name, "website": f"https://{domain}", "status": "scored",
            "research_outcomes": outcomes, "research_evidence": evidence or [], **extra}


def _empty_board_company() -> dict[str, Any]:
    domain = "northwind.example"
    return _company(domain, "Northwind Labs", {
        "services": {**_outcome(["Research", "Resources", "Log in"]),
                     "verification": "official_site_fetch",
                     "previous_rejection": "provider grounding text does not state the claim"},
        "open_roles": _outcome(["Engineering"]),
        "_site_profile": {"job_link_count": 5},
    }, ats_provider="workable", ats_token="northwind", ats_detected_by="token_probe", hiring_signal="none")


def _inflated_company() -> tuple[dict[str, Any], list[dict[str, Any]]]:
    domain = "bluepeak.example"
    company = _company(domain, "Bluepeak", {"parent_company": _outcome("Granite Holdings")},
                       ats_provider="greenhouse", hiring_signal="confirmed")
    blurb = "We build AI products on cloud infrastructure."
    titles = ["Account Executive", "Events Marketing Manager", "Finance Operations Lead",
              "Communications Manager", "Customer Success Manager", "Business Development Rep"]
    postings = [_posting(domain, f"b{i}", title, blurb) for i, title in enumerate(titles)]
    postings += [_posting(domain, f"old{i}", "Software Engineer", posted_at=_OLD) for i in range(2)]
    return company, postings


def _boilerplate_company() -> tuple[dict[str, Any], list[dict[str, Any]]]:
    domain = "cobalt-ledger.example"
    company = _company(domain, "Cobalt Ledger", {}, ats_provider="greenhouse", hiring_signal="confirmed")
    description = ("You will own compliance reporting. "
                   "Benefits include matching 401(k) contribution with immediate vesting.")
    postings = [_posting(domain, f"c{i}", "Account Executive", description) for i in range(6)]
    return company, postings


def _navigation_postings_company() -> tuple[dict[str, Any], list[dict[str, Any]]]:
    domain = "harbor-secure.example"
    company = _company(domain, "Harbor Secure", {"open_roles": _outcome(["Engineering"])},
                       hiring_signal="confirmed")
    company.update(status="disqualified", dq_reason="no reqs in enabled practice areas (0 of 2)")
    postings = [
        _posting(domain, "n1", "Open Roles", source="live_careers_listing", dated=False,
                 url=f"https://{domain}/careers/open-roles"),
        _posting(domain, "n2", "Stories", source="live_careers_listing", dated=False,
                 url=f"https://{domain}/careers/stories"),
    ]
    return company, postings


def strong_company() -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Meets every threshold for the 'strong' grade."""
    domain = "meadowfield.example"
    evidence, outcomes = [], {}
    page_read = ("official_website", "headquarters", "description", "services", "industry")
    for index, name in enumerate(("official_website", "headquarters", "employee_range",
                                  "company_classification", "business_category", "services",
                                  "hiring_service_fit", "revenue", "funding", "industry", "description")):
        key = f"m{index}"
        outcomes[name] = _outcome(f"Meadowfield value {index}", keys=[key])
        if name in page_read:
            outcomes[name]["verification"] = "official_site_fetch"
        evidence.append(_evidence(key, name, {name: f"Meadowfield value {index}"},
                                  f"https://{domain}/about"))
    outcomes["leadership"] = _outcome(keys=["l1", "l2"])
    for key, title in (("l1", "Chief Executive Officer"), ("l2", "Chief Technology Officer")):
        evidence.append(_evidence(key, "leadership", {"name": f"Invented {key}", "title": title},
                                  f"https://{domain}/team"))
    company = _company(domain, "Meadowfield", outcomes, evidence,
                       ats_provider="greenhouse", hiring_signal="confirmed")
    return company, [_posting(domain, "s1", "Senior Machine Learning Engineer", "Build models.")]


def _overwritten_company() -> dict[str, Any]:
    return _company("quartz.example", "Quartz", {}, finished_at="2026-03-03T09:00:00+00:00",
                    hiring_signal="unknown")


def _usage(domain: str | None, kind: str, *, success: bool = True) -> dict[str, Any]:
    return {"run_id": RUN_ID, "domain": domain, "provider": "gemini", "call_kind": kind, "success": success,
            "latency_ms": 1000, "prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 400,
            "created_at": "2026-03-01T12:05:00+00:00"}


def synthetic_bundle() -> dict[str, Any]:
    bluepeak, bluepeak_postings = _inflated_company()
    cobalt, cobalt_postings = _boilerplate_company()
    harbor, harbor_postings = _navigation_postings_company()
    meadow, meadow_postings = strong_company()
    companies = [_empty_board_company(), bluepeak, cobalt, harbor, meadow, _overwritten_company()]
    usage = [_usage(None, "discovery_search"), _usage("cobalt-ledger.example", "qualify")]
    for company in companies:
        usage += [_usage(company["domain"], "enrich_firmographics") for _ in range(2)]
    usage.append(_usage("quartz.example", "enrich_firmographics", success=False))
    return {
        "runs": [{"run_id": RUN_ID, "label": "Synthetic", "started_at": "2026-03-01T12:15:00+00:00",
                  "finished_at": "2026-03-01T12:30:00+00:00"}],
        "companies": companies,
        "job_postings": bluepeak_postings + cobalt_postings + harbor_postings + meadow_postings,
        "scores": [{"domain": c["domain"], "run_id": RUN_ID, "scored_at": _SCORED_AT, "score": 50,
                    "tier": "B", "metrics": {}} for c in companies],
        "qualifications": [{
            "domain": "cobalt-ledger.example", "run_id": RUN_ID, "model": "synthetic",
            "pain_summary": ("Hiring concentrates in Cybersecurity/GRC (6 reqs). Urgency language "
                             "appears in 6 of the 6 postings."),
            "recommended_angle": "Lead with direct hire.",
        }],
        "contacts": [
            {"domain": "cobalt-ledger.example", "position": "Director of Talent Acquisition"},
            {"domain": "cobalt-ledger.example", "position": "Benefits Specialist"},
        ],
        "assessments": [{
            "domain": "cobalt-ledger.example", "source_run_id": RUN_ID, "assessment_version": 1,
            "readiness_status": "unverified_pipeline", "prospecting_disposition": "needs_review",
            "criteria_assessments": [{"criterion": "decision_maker", "result": "unknown"}],
            "decision_makers": [],
        }],
        "api_usage": usage,
    }


EXPECTED_ISSUES: dict[str, set[str]] = {
    "northwind.example": {"hiring_evidence_conflict", "empty_ats_board_accepted",
                          "navigation_text_accepted", "grounding_rejection_overridden"},
    "bluepeak.example": {"practice_relevance_inflated", "live_postings_excluded_by_age",
                         "parent_or_acquirer_present"},
    "cobalt-ledger.example": {"qualification_unsupported_claim", "urgency_from_boilerplate",
                              "irrelevant_contacts", "qualified_without_verified_assessment",
                              "practice_relevance_inflated"},
    "harbor-secure.example": {"suspect_postings_scored", "disqualified_on_suspect_postings",
                              "hiring_evidence_conflict"},
    "meadowfield.example": set(),
}
