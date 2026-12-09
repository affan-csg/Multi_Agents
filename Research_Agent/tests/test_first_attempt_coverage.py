"""Phase 3: what the first research attempt asks for and reads. Invented data."""

from __future__ import annotations

from datetime import datetime, timedelta

from csg import job_intelligence, research_fields
from csg.discovery import research
from csg.models import Company, JobPosting

NOW = datetime(2026, 3, 10)


def _posting(i, title, description="", areas=("software_dev",), days=5, department="Engineering"):
    return JobPosting(domain="acme.example", external_id=str(i), title=title, description=description,
                      practice_areas=list(areas), posted_at=NOW - timedelta(days=days),
                      url=f"https://acme.example/jobs/{i}", department=department, location="Austin, TX")


def test_technology_and_hiring_facts_come_from_current_postings_with_examples():
    summary = job_intelligence.build([
        _posting(1, "Senior Data Engineer", "Build pipelines in Python and Snowflake on AWS.", days=90),
        _posting(2, "Platform Engineer", "Run Kubernetes on AWS with Terraform. Python helps."),
        _posting(3, "Account Executive", "Sell to Kubernetes and Salesforce users.",
                 areas=("non_tech_ops",), department="Sales"),
        _posting(4, "Rust Engineer", "Systems work."),
        _posting(5, "Engineer", "We go above and beyond and react quickly."),
    ], NOW)
    tech = {t["name"]: t for t in summary["technologies"]}
    assert tech["Python"]["postings"] == 2 and tech["AWS"]["postings"] == 2
    assert tech["AWS"]["examples"] == ["https://acme.example/jobs/1", "https://acme.example/jobs/2"]
    assert "Rust" in tech                                   # named in a title
    assert not {"Salesforce", "Go", "React", "Snowflake"} & set(tech)   # sales post, English words, one mention
    assert summary["open_roles"] == 5 and summary["technical_roles"] == 4
    assert summary["open_over_60_days"] == 1 and summary["longest_open"][0]["days"] == 90
    assert summary["seniority"]["senior"] == 1
    assert job_intelligence.build([], NOW) is None


def test_benefits_text_does_not_become_a_technology():
    posting = [_posting(i, "Engineer", "Our benefits include a Salesforce wellness stipend.") for i in (1, 2)]
    assert job_intelligence.build(posting, NOW)["technologies"] == []


def test_profile_prompt_asks_for_the_buying_roles():
    prompt = research._render_prompt("acme.example", "Acme", research._STAGE_FIELDS["profile"])
    for role in ("CTO", "CIO", "CISO", "CHRO", "Head of Engineering", "Head of Talent Acquisition"):
        assert role in prompt
    identity = research._render_prompt("acme.example", "Acme", research._STAGE_FIELDS["identity"])
    assert "formerly known as" in identity or "parent_company" not in research._STAGE_FIELDS["identity"]


def test_the_single_gap_call_asks_about_people_ownership_and_hiring_first():
    gaps = research._gap_fill_fields(Company(domain="acme.example"))
    assert gaps[:4] == ("leadership", "parent_company", "hiring_trends", "technology_stack")
    assert len(gaps) <= research.RESEARCH_GAP_FIELD_LIMIT
    assert research.RESEARCH_GAP_CALL_BUDGET == 1 and len(research._STAGE_ORDER) == 4     # the market stage is the only addition
    assert "Head of Talent" in research_fields.question_for("leadership")
    done = Company(domain="acme.example", research_outcomes={"leadership": {"status": "accepted_and_mapped"}})
    assert "leadership" not in research._gap_fill_fields(done)
