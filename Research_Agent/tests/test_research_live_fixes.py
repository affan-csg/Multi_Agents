"""Regressions found by controlled live validation.

Three defects, all of them about *honesty of the record* rather than the value
of a single field:

1. The provider sometimes returns a response with no grounding metadata. That
   was stored as a pseudo-field named ``_grounding`` inside ``rejected_fields``,
   so every consumer saw a "rejected company field" that does not exist.
2. Depth fields had no JSON shape in the prompt, so the model answered them as
   prose without a ``_source_url`` key and every depth claim was refused.
3. An ungrounded response described each field as "failed validation" instead of
   the true reason (no provider grounding), which hides a provider problem as a
   data problem.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from csg import gemini_queue, research_fields
from csg.discovery import research
from csg.models import Company

ABOUT_URL = "https://acme.com/about"


@pytest.fixture
def gemini_keys(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-1")
    monkeypatch.delenv("GEMINI_API_KEY_2", raising=False)


@pytest.fixture(autouse=True)
def quiet(monkeypatch):
    monkeypatch.setattr(research, "log_event", lambda *_a, **_k: None)
    monkeypatch.setattr(gemini_queue, "log_event", lambda *_a, **_k: None)


def _response_without_grounding(text: str):
    """A response the provider returned without any grounding metadata."""
    return SimpleNamespace(text=text, candidates=[SimpleNamespace()])


def test_depth_fields_have_a_json_shape_in_the_prompt():
    prompt = research._render_prompt(
        "acme.com", "Acme", research._STAGE_FIELDS["identity"], "",
    )

    assert '"legal_name": "<short factual value' in prompt
    assert '"legal_name_source_url"' in prompt
    assert '"founded_year": "<4-digit year' in prompt
    # A field outside this stage's scope is not given a shape.
    assert '"arr_source_url"' not in prompt
    # The generated block keeps the JSON skeleton valid: `]` then `,`.
    assert '    ],\n    "legal_name"' in prompt


def test_a_grounding_less_response_is_a_stage_finding_not_a_field(monkeypatch):
    # Hermetic: the fake client needs a key to be reached, and CI has no .env.
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-1")
    monkeypatch.delenv("GEMINI_API_KEY_2", raising=False)
    payload = {
        "official_website": "https://acme.com",
        "official_website_source_url": ABOUT_URL,
        "official_website_excerpt": "Acme official website is https://acme.com",
        "headquarters": {"city": "Austin", "state": "TX", "country": "United States"},
        "headquarters_source_url": ABOUT_URL,
        "headquarters_excerpt": "Acme is headquartered in Austin, TX, United States",
        "company_type": "SMB",
        "company_type_source_url": ABOUT_URL,
        "company_type_excerpt": "Acme is an SMB",
        "business_category": "SaaS",
        "business_category_source_url": ABOUT_URL,
        "business_category_excerpt": "Acme is a SaaS company",
        "classification_evidence": [],
        "research_evidence": [],
    }

    class FakeClient:
        def __init__(self, *_args, **_kwargs):
            pass

        class models:
            @staticmethod
            def generate_content(**_kwargs):
                return _response_without_grounding(json.dumps(payload))

    monkeypatch.setattr(
        "csg.discovery.gemini_keys.make_gemini_client", lambda _key: FakeClient(),
    )

    company = Company(domain="acme.com", name="Acme")
    asyncio.run(research.enrich_company_firmographics(company))

    grounding = company.research_outcomes["_grounding"]
    assert "_grounding" not in grounding["rejected_fields"]
    # Every stage that came back without grounding metadata is recorded, as answered:
    # nothing in it is re-bought or re-asked, and it does not send the company to review.
    assert grounding["model_reported_stages"][0] == "identity"
    assert {"identity", "financials", "profile"} <= set(grounding["model_reported_stages"])
    assert not grounding["unavailable_stages"]
    assert grounding["unavailable_reason"]
    # The values the model gave with a source URL are kept, labelled, never verified.
    hq = company.research_outcomes["headquarters"]
    assert hq["status"] == "accepted_and_mapped" and hq["verification"] == "model_reported"
    assert "grounding" in hq["model_reported"]["grounding_reason"].lower()
    assert company.headquarters.source == "model_reported"
    assert company.headquarters.confidence == "low"
    assert company.headquarters.url == ABOUT_URL
    # A provider problem is not reported as a rejected company field.
    assert company.research_outcomes["_metrics"]["grounding_rejected_fields"] == []


def test_an_ungrounded_depth_claim_reports_the_provider_reason():
    company = Company(domain="acme.com", name="Acme")

    research._apply_firmographics(
        company,
        {
            "legal_name": "Acme Security Technologies, Inc.",
            "legal_name_source_url": ABOUT_URL,
            "legal_name_excerpt": "Acme Security Technologies, Inc.",
        },
        source="gemini_grounded_search",
        allowed_source_urls={ABOUT_URL},
        searched_fields={"legal_name"},
        grounding_supports={},
        grounding_redirects={},
        grounding_available=False,
    )

    outcome = company.research_outcomes["legal_name"]
    assert outcome["status"] == research_fields.REJECTED
    assert "grounding support was unavailable" in outcome["reason"]
    assert "value" not in outcome


def test_growth_signal_requires_an_explicit_indicator():
    assert research._growth_signal_has_explicit_indicator(
        "We expanded into three new markets and doubled headcount."
    ) is True
    assert research._growth_signal_has_explicit_indicator(
        "Acme is a cybersecurity company serving mid-market enterprises."
    ) is False
    assert research._growth_signal_has_explicit_indicator("") is False
    assert research._growth_signal_has_explicit_indicator(None) is False


def test_growth_signal_rejected_without_indicator_in_apply_depth():
    company = Company(domain="acme.com", name="Acme")
    hooks = {
        "now": "2026-01-01T00:00:00+00:00",
        "grounding_available": True,
        "fact_source_url": lambda _field: "https://acme.com/about",
        "best_grounded_support": lambda _claim: (1, 0, "https://acme.com/about", "Acme is a cybersecurity company."),
        "stored_source": lambda url: url,
        "tier_for": lambda _url: 2,
        "tiered_confidence": lambda _url, _stated: "medium",
        "evidence_key": lambda *_a, **_k: "ek-1",
        "financial_valid": lambda *_a, **_k: (True, None),
        "financial_context": lambda _f: {},
        "fact_source_is_valid": lambda *_a, **_k: True,
        "fact_source_rejection_reason": lambda *_a, **_k: "bad source",
    }
    research._apply_depth_fields(
        company,
        {
            "growth_signals": "Acme is a cybersecurity company serving mid-market enterprises.",
            "growth_signals_source_url": "https://acme.com/about",
            "growth_signals_excerpt": "Acme is a cybersecurity company serving mid-market enterprises.",
        },
        searched_fields={"growth_signals"},
        source="other",
        hooks=hooks,
    )
    outcome = company.research_outcomes["growth_signals"]
    assert outcome["status"] == research_fields.REJECTED
    assert "explicit growth indicator" in outcome["reason"]


def test_missing_response_keys_are_scoped_to_the_stage():
    company = Company(domain="acme.com", name="Acme")
    research._merge_missing_response_keys(
        company,
        {
            "official_website": "https://acme.com",
            "official_website_source_url": "https://acme.com",
            "official_website_excerpt": "Acme builds things.",
        },
        research._STAGE_FIELDS["identity"],
    )
    missing = company.research_outcomes["_missing_response_fields"]["missing"]
    # Keys this stage was asked for and did receive are not missing.
    assert "official_website" not in missing
    # Keys that belong to other stages are never reported as schema violations.
    for key in ("description", "description_source_url", "services", "revenue", "leadership"):
        assert key not in missing


def test_missing_response_keys_accumulate_only_asked_keys():
    company = Company(domain="acme.com", name="Acme")
    research._merge_missing_response_keys(company, {}, research._STAGE_FIELDS["identity"])
    first = set(company.research_outcomes["_missing_response_fields"]["missing"])
    assert "official_website" in first
    assert "description" not in first

    research._merge_missing_response_keys(company, {}, research._STAGE_FIELDS["financials"])
    combined = set(company.research_outcomes["_missing_response_fields"]["missing"])
    assert first < combined
    assert "revenue" in combined
