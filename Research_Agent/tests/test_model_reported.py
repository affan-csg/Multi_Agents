"""A value the model reports with a source URL is accepted on the first answer.

Nothing here makes a model call, fetches a page or touches a database.
"""

from __future__ import annotations

import asyncio

import pytest

from csg import discover, evidence_strength, handoff, reground, recovery
from csg.discovery import research
from csg.models import Company

URL = "https://acme.com/about"
EXCERPT = "Acme is headquartered in Austin, TX, United States"
HQ = {"city": "Austin", "state": "TX", "country": "United States"}


def _apply(company, data, fields, *, grounded=False, supports=None, urls=None):
    """One stage's response through the ordinary acceptance, then the stage's promotion."""
    research._apply_firmographics(
        company, data, source="gemini_grounded_search", allowed_source_urls=urls or set(),
        searched_fields=set(fields), grounding_supports=supports or {}, grounding_available=grounded,
    )
    recovery.capture_candidates(company, data, fields, {}, stage="identity")
    return recovery.accept_model_reported(company, data, fields, {})


def _hq_data(url=URL, excerpt=EXCERPT):
    data = {"headquarters": HQ}
    if url:
        data["headquarters_source_url"] = url
    if excerpt:
        data["headquarters_excerpt"] = excerpt
    return data


# --- accepted on the first answer ------------------------------------------------------

def test_a_value_grounding_could_not_tie_to_its_source_is_accepted_as_model_reported():
    company = Company(domain="acme.com", name="Acme")

    accepted = _apply(company, _hq_data(), ["headquarters"])

    assert accepted == ["headquarters"]
    outcome = company.research_outcomes["headquarters"]
    assert outcome["status"] == "accepted_and_mapped" and outcome["verification"] == "model_reported"
    assert outcome["confidence"] == "low"
    assert "grounding" in outcome["model_reported"]["grounding_reason"].lower()
    stored = company.headquarters
    assert stored.value == HQ and stored.source == "model_reported" and stored.confidence == "low"
    assert stored.url == URL                                  # the source URL is kept
    [evidence] = [e for e in company.research_evidence if e["field"] == "headquarters"]
    assert evidence["source_url"] == URL and evidence["excerpt"] == EXCERPT   # and the excerpt
    assert evidence["confidence"] == "low" and evidence["model_reported"] is True
    assert "grounded_statement" not in evidence
    assert "headquarters" not in company.research_outcomes.get("_candidates", {})


def test_a_url_outside_the_grounded_sources_is_kept_not_dropped():
    company = Company(domain="acme.com", name="Acme")
    other = "https://directory.example/acme"

    _apply(company, _hq_data(url=other), ["headquarters"], grounded=True,
           supports={URL: ["Something unrelated"]}, urls={URL})

    assert company.research_outcomes["headquarters"]["verification"] == "model_reported"
    assert company.headquarters.url == other


def test_a_descriptive_field_without_an_excerpt_is_still_accepted_with_its_url():
    company = Company(domain="acme.com", name="Acme")

    _apply(company, {"description": "Acme builds workflow software for hospitals.",
                     "description_source_url": URL}, ["description"])

    assert company.research_outcomes["description"]["verification"] == "model_reported"
    assert company.description == "Acme builds workflow software for hospitals."


def test_a_depth_field_is_accepted_the_same_way():
    company = Company(domain="acme.com", name="Acme")

    _apply(company, {"technology_stack": ["Python", "AWS"], "technology_stack_source_url": URL,
                     "technology_stack_excerpt": "Built on Python and AWS"}, ["technology_stack"])

    outcome = company.research_outcomes["technology_stack"]
    assert outcome["status"] == "accepted_and_mapped" and outcome["verification"] == "model_reported"
    assert outcome["confidence"] == "low" and outcome["source_url"] == URL
    assert "not tied to its source" in outcome["reason"]


def test_a_value_the_provider_grounded_stays_grounded():
    company = Company(domain="acme.com", name="Acme")

    accepted = _apply(company, _hq_data(), ["headquarters"], grounded=True,
                      supports={URL: [EXCERPT]}, urls={URL})

    assert accepted == []                                      # nothing to promote
    assert company.research_outcomes["headquarters"].get("verification") != "model_reported"
    assert company.headquarters.source == "gemini_grounded_search"


# --- never verified --------------------------------------------------------------------

def test_a_model_reported_value_is_counted_apart_and_never_as_verified():
    company = Company(domain="acme.com", name="Acme")
    _apply(company, _hq_data(), ["headquarters"])

    summary = research.enrichment_completeness(company)

    assert summary["counts"]["verified"] == 0 and summary["counts"]["model_reported"] == 1
    assert "headquarters" in summary["model_reported_fields"]
    assert "headquarters" not in summary["verified_fields"] and "headquarters" not in summary["strong_fields"]
    assert evidence_strength.accepted_field_strength(
        company.model_dump(mode="json"), "headquarters") not in evidence_strength.SUPPORTED_CLASSES


def test_a_model_reported_depth_field_is_counted_apart_too():
    company = Company(domain="acme.com", name="Acme")
    _apply(company, {"technology_stack": ["Python"], "technology_stack_source_url": URL,
                     "technology_stack_excerpt": "Built on Python"}, ["technology_stack"])

    summary = research.enrichment_completeness(company)

    assert summary["depth_counts"]["verified"] == 0 and summary["depth_counts"]["model_reported"] == 1


def test_assessment_evidence_for_a_model_reported_value_is_inferred_never_verified():
    from csg import research_assessment_generation as gen

    company = Company(domain="acme.com", name="Acme")
    _apply(company, _hq_data(), ["headquarters"])

    row = gen._company_fact(company, "headquarters", "headquarters")

    assert row is not None and row.evidence_status == "inferred"


def test_the_dossier_shows_it_as_unverified_without_changing_what_is_stored():
    from csg import dossier

    company = Company(domain="acme.com", name="Acme")
    _apply(company, _hq_data(), ["headquarters"])
    stored = company.model_dump(mode="json")

    built = dossier.build_dossier(company)
    entry = next(e for s in built["sections"] for e in s["entries"] if e["field"] == "headquarters")
    assert entry["tone"] == "unverified" and entry["status_label"] == "Unverified"
    coverage = next(s for s in built["sections"] if s["id"] == dossier.SECTION_QUALITY)["coverage"]
    assert coverage["verified"] == 0 and coverage["unverified"] == 1
    # Display only: scoring and the hand-off still read how it was established.
    assert company.model_dump(mode="json") == stored
    assert company.research_outcomes["headquarters"]["verification"] == "model_reported"


def test_a_company_with_only_model_reported_values_is_not_flagged_research_incomplete():
    from csg import scoring

    summary = {"status": "partial", "counts": {"verified": 0, "model_reported": 3}}
    company = Company(domain="acme.com", name="Acme", research_outcomes={"_summary": summary})
    result = scoring.rescore_company(_cfg(), company, [], _now())
    assert not result.metrics.get("research_incomplete")


def _cfg():
    from csg.config import load_config
    return load_config()


def _now():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc)


# --- soft failures never send a company to review ---------------------------------------

def test_soft_grounding_failures_alone_do_not_force_review():
    company = Company(domain="acme.com", name="Acme")
    _apply(company, {**_hq_data(), "revenue": "$50M", "revenue_source_url": URL,
                     "revenue_excerpt": "Acme revenue is $50M"}, ["headquarters", "revenue"])

    summary = research.enrichment_completeness(company)

    assert summary["status"] != "needs_review" and summary["review_fields"] == {}


def test_a_value_with_no_source_url_stays_a_candidate_and_never_forces_review():
    company = Company(domain="acme.com", name="Acme")

    accepted = _apply(company, _hq_data(url=None), ["headquarters"])

    assert accepted == []
    outcome = company.research_outcomes["headquarters"]
    assert outcome["status"] == "found_but_rejected" and company.headquarters is None
    assert outcome["candidate"]["value"] == HQ
    summary = research.enrichment_completeness(company)
    assert "headquarters" not in summary["review_fields"] and summary["status"] != "needs_review"
    assert summary["counts"]["verified"] == 0 and summary["counts"]["model_reported"] == 0
    assert "headquarters" not in research._gap_fill_fields(company)      # and it is not asked again


# --- hard safeguards still apply --------------------------------------------------------

def test_a_financial_concept_mismatch_is_still_refused_and_still_needs_review():
    company = Company(domain="acme.com", name="Acme")

    accepted = _apply(company, {"funding": "$2B valuation", "funding_source_url": URL,
                                "funding_excerpt": "Acme is valued at $2B in a recent round"}, ["funding"])

    assert accepted == [] and company.funding is None
    assert company.research_outcomes["funding"]["status"] == "found_but_rejected"
    summary = research.enrichment_completeness(company)
    assert "funding" in summary["review_fields"] and summary["status"] == "needs_review"


def test_a_website_on_an_unrelated_host_is_still_refused_and_still_needs_review():
    company = Company(domain="acme.com", name="Acme")

    _apply(company, {"official_website": "https://unrelated-company.example",
                     "official_website_source_url": URL,
                     "official_website_excerpt": "Visit https://unrelated-company.example"},
           ["official_website"])

    assert company.website is None
    summary = research.enrichment_completeness(company)
    assert "official_website" in summary["review_fields"] and summary["status"] == "needs_review"


def test_corrupted_text_is_still_refused_and_still_needs_review():
    company = Company(domain="acme.com", name="Acme")

    _apply(company, {"headquarters": {"city": "S�o Paulo", "country": "Brazil"},
                     "headquarters_source_url": URL, "headquarters_excerpt": "Sao Paulo, Brazil"},
           ["headquarters"])

    assert company.headquarters is None
    assert "headquarters" in research.enrichment_completeness(company)["review_fields"]


def test_conflicting_claims_are_still_refused():
    company = Company(domain="acme.com", name="Acme")

    _apply(company, {
        "employee_range": "10-50", "employee_range_source_url": URL,
        "employee_range_excerpt": "Acme has 10-50 employees",
        "research_evidence": [{
            "field": "employee_range", "criterion": research._FIELD_CRITERIA["employee_range"],
            "claim": {"employee_range": "500-1000"}, "source_url": URL,
            "excerpt": "Acme has 500-1000 employees",
            "evidence_type": "direct", "confidence": "high",
        }],
    }, ["employee_range"])

    outcome = company.research_outcomes["employee_range"]
    assert outcome["status"] == "found_but_rejected" and outcome["reason_code"] == "conflicting_claims"
    assert company.employee_count is None
    assert "employee_range" in research.enrichment_completeness(company)["review_fields"]


# --- no repeated requests ---------------------------------------------------------------

def test_reground_is_off_by_default():
    assert reground.ENABLED is False and reground.MAX_CALLS == 0
    assert recovery.MODEL_REPORTED_ENABLED is True


def test_gap_fill_is_one_call_and_never_asks_about_a_field_searched_for_and_not_found():
    company = Company(domain="acme.com", name="Acme")
    for field in research._GAP_FILL_FIELDS:
        company.research_outcomes[field] = {"status": "searched_but_not_found"}

    assert not set(research._GAP_FILL_FIELDS) & set(research._gap_fill_fields(company))
    assert research.RESEARCH_GAP_CALL_BUDGET == 1 and research.RESEARCH_GAP_RECOVERY_CALLS == 0


def test_a_company_costs_four_stage_calls_plus_at_most_one_gap_call(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    calls: list[str] = []

    async def fake_stage(company, stage, fields, prompt, **_kwargs):
        calls.append(prompt)
        return research._stage_result(None, 1, set())    # nothing recorded: every field is owed

    monkeypatch.setattr(research, "_enrich_stage", fake_stage)
    monkeypatch.setattr(research, "log_event", lambda *a, **k: None)
    company = Company(domain="acme.com", name="Acme")

    asyncio.run(research.enrich_company_firmographics(company))

    gap = [p for p in calls if "TARGETED GAP INVESTIGATION" in p]
    reasked = [p for p in calls if "INDEPENDENT RE-VERIFICATION" in p]
    assert len(calls) == len(research._STAGE_ORDER) + 1 and len(gap) == 1 and reasked == []


# --- not_found is final -----------------------------------------------------------------

def test_not_found_is_terminal_on_rediscovery_for_this_request_version():
    company = Company(domain="acme.com", name="Acme")
    for field in research._FIELD_CRITERIA:
        company.research_outcomes[field] = {"status": "accepted_and_mapped", "criterion": "c"}
    company.research_outcomes["revenue"] = {
        "status": "searched_but_not_found", "criterion": "company_revenue", "reason": "not public"}
    summary = research.enrichment_completeness(company)
    company.research_outcomes["_summary"] = summary

    assert summary["status"] == "complete_with_gaps" and "revenue" in summary["missing_fields"]
    assert research.stored_enrichment_is_terminal(summary, request_version=research.ENRICH_REQUEST_VERSION)
    assert not discover._needs_enrichment(company)

    # A new research version is still a deliberate way to refresh it.
    refreshed = {**summary, "request_version": "an-older-or-newer-version"}
    assert research.stored_enrichment_is_terminal(refreshed, request_version=research.ENRICH_REQUEST_VERSION)


# --- advisories stay visible without blocking -------------------------------------------

def test_thin_research_codes_are_advisories_not_blockers():
    assert handoff.ADVISORY_ONLY_CODES == {"research_coverage_low", "research_evidence_weak"}
    # human-review signals: they hold the drafts in Outreach, never advancement or readiness
    assert handoff.ADVISORY_ONLY_CODES <= handoff.EVIDENCE_REVIEW_CODES
    assert {"research_contradicted_by_source", "navigation_text_in_research",
            "job_data_conflict", "company_missing"} <= handoff.EVIDENCE_REVIEW_CODES
