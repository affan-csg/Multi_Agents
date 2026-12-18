"""Phase 4: when a company may be qualified or reported ready. Invented data."""

from __future__ import annotations

import pytest

from csg import db, handoff, research_quality, snapshots
from csg.models import Company, JobPosting

CONTACTS = [{"email": "pat@acme.example", "first_name": "Pat", "last_name": "Lee"}]
# The readiness rules below apply to a company that is not Tier A/B in the run:
# a Tier A/B score advances on its tier (see test_tier_advancement.py).
SCORE = {"domain": "acme.example", "tier": "C", "metrics": {}}
QUALIFICATION = {"pain_summary": "x", "recommended_angle": "y"}
CORE = handoff.evidence_strength.CORE_FIELDS


def _company(verified=len(CORE), tier=1, **extra):
    fields = CORE[:verified]
    return Company(domain="acme.example", name="Acme", research_outcomes={
        f: {"status": "accepted_and_mapped"} for f in fields}, research_evidence=[
        {"field": f, "claim": {f: "Acme builds data platforms"}, "source_url": "https://acme.example/about",
         "source_tier": tier, "confidence": "high", "evidence_type": "direct"} for f in fields], **extra)


@pytest.fixture
def postings(monkeypatch):
    current: list[JobPosting] = []
    monkeypatch.setattr(db, "get_validated_postings", lambda *args, **kwargs: current)
    return current


def _decide(company=None, score=SCORE, qualification=QUALIFICATION, contacts=CONTACTS):
    return handoff.decide(None, run_id="r1", company=company or _company(), score_row=score,
                          qualification=qualification, contacts=contacts)


def _codes(decision):
    return {r["code"] for r in decision.reasons}


def test_sound_research_with_score_qualification_and_contact_is_ready(postings):
    assert _decide().ready


def test_contacts_alone_never_make_a_company_ready(postings):
    got = _decide(company=Company(domain="acme.example"), score=None, qualification=None)
    assert not got.ready
    assert {"not_scored_in_run", "not_qualified_in_run"} <= _codes(got)
    # Thin research is an advisory: visible, never a reason to hold.
    assert "research_coverage_low" in {a["code"] for a in got.advisories}
    assert "research_coverage_low" not in _codes(got)


@pytest.mark.parametrize("change,code", [
    ({"score": None}, "not_scored_in_run"),
    ({"qualification": None}, "not_qualified_in_run"),
    ({"score": {**SCORE, "disqualified": True}}, "disqualified"),
    ({"score": {**SCORE, "metrics": {"lineage": {"status": snapshots.MISSING}}}}, "score_lineage_missing"),
])
def test_each_missing_requirement_blocks_with_its_reason(postings, change, code):
    got = _decide(**change)
    assert not got.ready and code in _codes(got)


def test_a_missing_contact_is_a_note_never_a_block(postings):
    """Research, scoring and qualification do not depend on Hunter having found an address: a company with no
    contact is ready for Outreach (where it waits in Manual Review as "Contact needed"), with the note beside it."""
    got = _decide(contacts=[])
    assert got.ready and got.reasons == []
    assert "no_contact_email" in {a["code"] for a in got.advisories}
    assert got.review_required is False       # a missing contact is not weak research


@pytest.mark.parametrize("change,code", [
    ({"company": _company(verified=6)}, "research_coverage_low"),
    ({"company": _company(tier=4)}, "research_evidence_weak"),
])
def test_thin_or_weakly_sourced_research_is_an_advisory_never_a_block(postings, change, code):
    got = _decide(**change)
    assert got.ready and got.reasons == []
    assert code in {a["code"] for a in got.advisories}
    assert got.review_required is True         # but Outreach is still asked to hold the drafts for a person
    assert got.payload()["advisories"] and got.payload()["review_required"] is True


def test_job_data_conflicts_block_but_missing_job_data_does_not(postings):
    unknown = _company(hiring_signal="unknown", job_discovery_notes="careers page reachable but no jobs found")
    assert _decide(company=unknown).ready
    conflict = _company(hiring_signal="unknown",
                        job_discovery_notes="conflict: research reports open roles but the board is empty")
    assert "job_data_conflict" in _codes(_decide(company=conflict))
    postings.append(JobPosting(domain="acme.example", external_id="1", title="Open Roles"))
    assert "job_data_conflict" in _codes(_decide())


def test_menu_text_in_research_blocks(postings):
    company = _company()
    company.research_outcomes["services"] = {"status": "accepted_and_mapped", "value": "Solutions; Log in"}
    assert "navigation_text_in_research" in _codes(_decide(company=company))


def test_thresholds_are_the_approved_quality_report_ones():
    approved = research_quality.GRADE_THRESHOLDS["usable_with_review"]
    assert (handoff.MIN_CORE_COVERAGE, handoff.MIN_SUPPORTED_SHARE) == (
        approved["core_coverage"], approved["supported_share"])


def test_only_strong_research_and_current_postings_reach_qualification():
    company = _company(verified=0)
    company.research_outcomes.update({
        "industry": {"status": "accepted_and_mapped"}, "funding": {"status": "accepted_and_mapped"},
        "revenue": {"status": "found_but_rejected"}, "leadership": {"status": "accepted_and_mapped"},
        "_job_intelligence": {"open_roles": 4, "technologies": [{"name": "Python", "postings": 3}]}})
    company.research_evidence = [
        {"field": f, "claim": {f: value}, "source_url": "https://acme.example/a", "source_tier": tier,
         "confidence": "high", "evidence_type": "direct"}
        for f, value, tier in (("industry", "Data software", 1), ("funding", "Rumoured round", 4),
                               ("revenue", "$9M", 1), ("leadership", "Ira Vale", 1))]
    facts = handoff.citable_facts(company)
    assert [f["field"] for f in facts["facts"]] == ["industry"]
    assert facts["from_current_postings"]["technologies"] == [{"name": "Python", "postings": 3}]
    assert handoff.citable_facts(Company(domain="acme.example")) is None


def test_a_contact_named_by_public_evidence_is_linked_and_validated_only_for_that_source():
    from csg.research_assessment import CompanyEvidence, DecisionMaker
    from csg.research_assessment_generation import _link_people_to_evidence

    def evidence(evidence_id, name, source_type):
        return CompanyEvidence(
            evidence_id=evidence_id, criterion="company_leadership", claim={"name": name, "title": "CTO"},
            source_name="s", source_url="https://acme.example/team", source_type=source_type,
            evidence_status="verified", confidence="high", retrieved_at="2026-03-01T00:00:00+00:00")

    people = [DecisionMaker(decision_maker_id=i, name=n, title="CTO", persona="technical_executive")
              for i, n in (("1", "Ira Vale"), ("2", "Noa Penn"), ("3", "Ira Valentine"))]
    linked = _link_people_to_evidence(people, [evidence("e1", "Ira Vale", "official_company")])
    assert linked[0].evidence_ids == ["e1"] and linked[0].official_site_validation == "validated"
    assert linked[0].linkedin_validation == "not_validated"
    assert linked[1].evidence_ids == [] and linked[2].evidence_ids == []
