"""Phase 4: expanded company intelligence, applicability and gap investigation.

All provider access is stubbed; the depth applier is exercised through the same
public entry point the staged calls use (``research._apply_firmographics``).
"""

from __future__ import annotations

import asyncio

import pytest

from csg import research_fields
from csg.discovery import research
from csg.models import Company, ProvenanceValue

ABOUT_URL = "https://acme.com/about"
SEGMENT = (
    "Acme Security Technologies, Inc. was founded in 2014 by Alex Kim and is "
    "owned by Acme Holdings."
)


@pytest.fixture
def gemini_keys(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-1")
    monkeypatch.delenv("GEMINI_API_KEY_2", raising=False)


@pytest.fixture(autouse=True)
def quiet_logs(monkeypatch):
    monkeypatch.setattr(research, "log_event", lambda *_a, **_k: None)


def _apply(
    company: Company,
    data: dict,
    searched: set[str],
    *,
    grounded: bool = True,
    segment: str = SEGMENT,
) -> None:
    research._apply_firmographics(
        company,
        data,
        source="gemini_grounded_search",
        allowed_source_urls={ABOUT_URL} if grounded else set(),
        searched_fields=searched,
        grounding_supports={ABOUT_URL: [segment]} if grounded else {},
        grounding_redirects={},
        grounding_available=grounded,
    )


# --- registry ---------------------------------------------------------------

def test_registry_covers_the_approved_field_families():
    specs = research_fields.DEPTH_FIELD_SPECS
    names = [spec.name for spec in specs]
    assert len(names) == len(set(names))
    assert set(names) >= {
        "legal_name", "trading_name", "founded_year", "parent_company",
        "subsidiaries", "operating_locations",
        "business_model", "target_customers", "target_industries",
        "geographic_presence", "technology_stack",
        "revenue_currency", "revenue_period", "arr", "total_funding",
        "funding_rounds", "investors", "valuation", "market_cap", "growth_signals",
        "founders", "open_roles", "hiring_trends",
    }
    # News, partners, customers and initiatives are researched by the market
    # stage; competitors remain out of scope.
    assert not {name for name in names if "competitor" in name}
    assert {"partnerships", "recent_news", "customers", "products", "initiatives",
            "stated_challenges"} <= set(names)
    for spec in specs:
        assert spec.criterion
        assert spec.stage in research._STAGE_ORDER
        assert spec.family in {
            research_fields.FAMILY_IDENTITY, research_fields.FAMILY_BUSINESS,
            research_fields.FAMILY_FINANCIAL, research_fields.FAMILY_LEADERSHIP,
            research_fields.FAMILY_HIRING, research_fields.FAMILY_MARKET,
        }


def test_depth_fields_join_their_own_stage_and_scope_text():
    for stage in research._STAGE_ORDER:
        expected = research_fields.fields_for_stage(stage)
        assert set(expected) <= set(research._STAGE_FIELDS[stage])
    prompt = research._render_prompt(
        "acme.com", "Acme", research._STAGE_FIELDS["financials"], "",
    )
    assert "arr (annual recurring revenue" in prompt
    assert "Keep reported" in prompt
    # A stage never asks for another family's depth field.
    assert "legal_name" not in prompt


# --- value shaping and financial separation --------------------------------

def test_money_and_year_shapes_reject_what_is_not_a_fact():
    arr = research_fields.DEPTH_FIELDS_BY_NAME["arr"]
    assert research_fields.normalize_value(arr, "no numbers here")[0] is None
    assert research_fields.normalize_value(arr, "$12M ARR")[0] == "$12M ARR"
    founded = research_fields.DEPTH_FIELDS_BY_NAME["founded_year"]
    assert research_fields.normalize_value(founded, "founded in 2014")[0] == 2014
    assert research_fields.normalize_value(founded, "soon")[0] is None


def test_financial_concepts_stay_separate():
    # A valuation is never funding, and ARR is never total revenue.
    assert research._financial_value_is_valid(
        "total_funding", "$4.8B valuation", "$4.8B valuation",
    )[0] is False
    assert research._financial_value_is_valid(
        "arr", "$200M revenue", "$200M revenue",
    )[0] is False
    assert research._financial_value_is_valid(
        "valuation", "$4.8B valuation", "$4.8B valuation",
    )[0] is True
    assert research._financial_value_is_valid(
        "market_cap", "$2.1T market cap", "$2.1T market cap",
    )[0] is True
    # A bare amount with the right concept named in the value is accepted.
    ok, reason = research._financial_value_is_valid("total_funding", "$50M", "$50M")
    assert ok is True and reason == ""


def test_depth_money_claims_are_rejected_when_the_concept_is_wrong():
    company = Company(domain="acme.com", name="Acme")

    _apply(company, {
        "total_funding": "$4.8B valuation",
        "total_funding_source_url": ABOUT_URL,
        "total_funding_excerpt": SEGMENT,
    }, {"total_funding"})

    outcome = company.research_outcomes["total_funding"]
    assert outcome["status"] == research_fields.REJECTED
    assert "financial" in outcome["reason"].lower()
    assert "value" not in outcome


# --- applicability ----------------------------------------------------------

def test_applicability_is_decided_from_verified_facts():
    public = Company(domain="acme.com", name="Acme", company_type=ProvenanceValue(
        value="Public Company", source="gemini_grounded_search", method="reported",
        confidence="high",
    ))
    rules = research_fields.applicability(public)
    assert rules["market_cap"] is True
    assert rules["funding_rounds"] is False
    assert rules["valuation"] is False

    integrator = Company(domain="acme.com", name="Acme", company_type=ProvenanceValue(
        value="System Integrator", source="gemini_grounded_search", method="reported",
        confidence="high",
    ))
    assert research_fields.applicability(integrator)["market_cap"] is False
    assert research_fields.applicability(integrator)["arr"] is False
    assert research_fields.applicability(integrator)["total_funding"] is True

    unknown = Company(domain="acme.com", name="Acme")
    assert all(value is not False for value in research_fields.applicability(unknown).values())


def test_not_applicable_is_recorded_instead_of_missing():
    public = Company(domain="acme.com", name="Acme", company_type=ProvenanceValue(
        value="Public Company", source="gemini_grounded_search", method="reported",
        confidence="high",
    ))

    _apply(public, {}, {"market_cap", "funding_rounds"})

    assert public.research_outcomes["funding_rounds"]["status"] == research_fields.NOT_APPLICABLE
    assert "public company" in public.research_outcomes["funding_rounds"]["reason"]
    assert public.research_outcomes["market_cap"]["status"] == research_fields.NOT_FOUND
    summary = research.enrichment_completeness(public)
    assert "funding_rounds" in summary["depth_fields"]["not_applicable"]


# --- accepted and rejected depth claims ------------------------------------

def test_a_grounded_depth_claim_is_stored_with_evidence():
    company = Company(domain="acme.com", name="Acme")

    _apply(company, {
        "legal_name": "Acme Security Technologies, Inc.",
        "legal_name_source_url": ABOUT_URL,
        "legal_name_excerpt": SEGMENT,
        "founded_year": 2014,
        "founded_year_source_url": ABOUT_URL,
        "founded_year_excerpt": SEGMENT,
    }, {"legal_name", "founded_year"})

    legal = company.research_outcomes["legal_name"]
    assert legal["status"] == research_fields.ACCEPTED
    assert legal["value"] == "Acme Security Technologies, Inc."
    assert legal["criterion"] == "company_legal_name"
    assert legal["source_tier"] == 1
    assert legal["verification"] == "gemini_grounded_search"
    assert company.research_outcomes["founded_year"]["value"] == 2014
    evidence = [item for item in company.research_evidence if item["field"] == "legal_name"]
    assert evidence and evidence[0]["excerpt"] == SEGMENT
    assert evidence[0]["source_url"] == ABOUT_URL


def test_an_ungrounded_depth_claim_is_never_stored():
    company = Company(domain="acme.com", name="Acme")

    _apply(company, {
        "legal_name": "Acme Security Technologies, Inc.",
        "legal_name_source_url": ABOUT_URL,
        "legal_name_excerpt": SEGMENT,
    }, {"legal_name"}, grounded=False)

    outcome = company.research_outcomes["legal_name"]
    assert outcome["status"] == research_fields.REJECTED
    assert "value" not in outcome
    assert not [item for item in company.research_evidence if item["field"] == "legal_name"]


def test_a_depth_claim_the_grounding_segment_does_not_state_is_rejected():
    company = Company(domain="acme.com", name="Acme")

    # The cited page is grounded, but the provider segment never states the
    # claim, so the model's own excerpt cannot carry it.
    _apply(company, {
        "legal_name": "Acme Security Technologies, Inc.",
        "legal_name_source_url": ABOUT_URL,
        "legal_name_excerpt": SEGMENT,
    }, {"legal_name"}, segment="Acme builds security tooling for mid-market teams.")

    outcome = company.research_outcomes["legal_name"]
    assert outcome["status"] == research_fields.REJECTED
    assert "grounding text does not state" in outcome["reason"]
    assert "value" not in outcome


def test_a_depth_field_outside_the_stage_scope_is_not_written():
    company = Company(domain="acme.com", name="Acme")

    _apply(company, {
        "legal_name": "Acme Security Technologies, Inc.",
        "legal_name_source_url": ABOUT_URL,
        "legal_name_excerpt": SEGMENT,
        "trading_name": "AcmeSec",
        "trading_name_source_url": ABOUT_URL,
        "trading_name_excerpt": SEGMENT,
    }, {"legal_name"})

    assert company.research_outcomes["legal_name"]["status"] == research_fields.ACCEPTED
    assert "trading_name" not in company.research_outcomes


def test_depth_fields_never_demote_the_core_verdict():
    company = Company(domain="acme.com", name="Acme", description="Acme does things.")
    company.research_outcomes.update({
        "description": {
            "status": "accepted_and_mapped", "criterion": "company_description",
            "checked_at": "2026-11-01T00:00:00+00:00",
        },
    })

    summary = research.enrichment_completeness(company)

    assert summary["status"] in {"complete", "complete_with_gaps", "partial"}
    assert summary["depth_counts"]["verified"] == 0
    assert "legal_name" in summary["depth_fields"]["missing"]
    assert "legal_name" not in summary["blocking_fields"]
    assert summary["request_version"] == research.ENRICH_REQUEST_VERSION


# --- targeted gap investigation --------------------------------------------

def _company_with_gaps() -> Company:
    company = Company(domain="acme.com", name="Acme")
    settled = {
        field: {"status": "accepted_and_mapped", "criterion": research._field_criterion(field)}
        for field in research._GAP_FILL_FIELDS
    }
    # An answer that was owed and never arrived: the one status the gap call asks about.
    settled["revenue"] = {"status": "not_returned", "criterion": "company_revenue"}
    settled["legal_name"] = {
        "status": research_fields.NOT_APPLICABLE, "criterion": "company_legal_name",
    }
    company.research_outcomes.update(settled)
    return company


def test_gap_fields_are_core_first_and_skip_settled_fields():
    gaps = research._gap_fill_fields(_company_with_gaps())

    # Priority depth fields are reserved consideration ahead of the single
    # remaining core gap (see _GAP_FILL_PRIORITY_RESERVED_SLOTS), but the
    # core gap is still included and never re-asked for twice.
    assert "revenue" in gaps
    assert gaps.count("revenue") == 1
    assert "headquarters" not in gaps
    assert "legal_name" not in gaps
    assert len(gaps) <= research.RESEARCH_GAP_FIELD_LIMIT


def test_a_field_searched_for_and_not_found_is_never_asked_again():
    company = _company_with_gaps()
    company.research_outcomes["revenue"]["status"] = "searched_but_not_found"
    company.research_outcomes["funding"] = {"status": "found_but_rejected", "reason": "supporting URL missing"}
    company.research_outcomes["industry"] = {"status": "discovery_hint_unverified"}

    gaps = research._gap_fill_fields(company)

    # Found-nothing, a kept candidate and a discovery hint are all answers.
    assert not {"revenue", "funding", "industry"} & set(gaps)
    # lost_only no longer widens or narrows the question: it is always only owed answers.
    assert research._gap_fill_fields(company, lost_only=True) == gaps
    assert research.RESEARCH_GAP_RECOVERY_CALLS == 0


def test_an_owed_answer_still_missing_after_one_gap_call_is_final_not_found():
    company = _company_with_gaps()
    gaps = research._gap_fill_fields(company)
    research._record_gap_attempt(company, gaps)

    research._record_gap_results(company, gaps)

    outcome = company.research_outcomes["revenue"]
    assert outcome["status"] == "searched_but_not_found"
    assert "after one targeted question" in outcome["reason"]
    summary = research.enrichment_completeness(company)
    assert "revenue" in summary["missing_fields"] and "revenue" not in summary["blocking_fields"]


def test_gap_attempts_persist_and_are_not_repeated():
    company = _company_with_gaps()
    first = research._gap_fill_fields(company)
    assert first

    research._record_gap_attempt(company, first)
    assert company.research_outcomes["_gap_attempts"]["revenue"]["attempts"] == 1
    assert company.research_outcomes["_gap_attempts"]["revenue"]["last_status"] == "in_flight"

    # A resumed run does not spend the budget on a question already asked.
    resumed = research._gap_fill_fields(company)
    assert "revenue" not in resumed
    for field in first:
        assert field not in resumed

    research._record_gap_results(company, first)
    assert company.research_outcomes["_gap_attempts"]["revenue"]["last_status"] == "searched_but_not_found"


def test_a_gap_call_that_never_completed_releases_its_attempts():
    company = _company_with_gaps()
    gaps = research._gap_fill_fields(company)
    research._record_gap_attempt(company, gaps)

    research._record_gap_results(company, gaps, completed=False)

    assert company.research_outcomes["_gap_attempts"]["revenue"]["attempts"] == 0
    assert company.research_outcomes["_gap_attempts"]["revenue"]["last_status"] == "not_completed"
    # The question is still owed an answer, so it stays eligible.
    assert "revenue" in research._gap_fill_fields(company)


def test_gap_stage_is_one_budgeted_call_with_focused_questions(gemini_keys, monkeypatch):
    calls: list[str] = []

    async def fake_stage(company, stage, fields, prompt, **_kwargs):
        calls.append(prompt)
        return research._stage_result(None, 1, set())

    monkeypatch.setattr(research, "_enrich_stage", fake_stage)
    monkeypatch.setattr(research, "RESEARCH_GAP_RECOVERY_CALLS", 0)
    company = Company(domain="acme.com", name="Acme")

    assert asyncio.run(research.enrich_company_firmographics(company)) is None

    gap_prompts = [prompt for prompt in calls if "TARGETED GAP INVESTIGATION" in prompt]
    assert len(gap_prompts) == 1  # RESEARCH_GAP_CALL_BUDGET
    assert "Is there a documented" in gap_prompts[0]
    assert research.RESEARCH_GAP_CALL_BUDGET == 1
    assert company.research_outcomes["_metrics"]["provider_calls"] == len(calls)
    assert len(calls) == len(research._STAGE_ORDER) + 1
