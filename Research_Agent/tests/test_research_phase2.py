"""Phase 2: staged research calls.

The mega-prompt meant one provider hiccup cost the company every field. These
tests lock in the staged behaviour: each field family is its own call, a failed
stage keeps the earlier ones, and the extra gap-fill call happens only when a
demoting field is still unverified.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from csg import gemini_queue
from csg.discovery import research
from csg.models import Company

ABOUT_URL = "https://acme.com/about"


@pytest.fixture
def gemini_keys(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-1")
    monkeypatch.delenv("GEMINI_API_KEY_2", raising=False)
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)


@pytest.fixture(autouse=True)
def quiet_logs(monkeypatch):
    monkeypatch.setattr(research, "log_event", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(gemini_queue, "log_event", lambda *_args, **_kwargs: None)


# One grounded response per field, so a stage returns exactly what it asked for.
_FIELD_DATA: dict[str, dict] = {
    "official_website": {
        "official_website": "https://acme.com",
        "official_website_source_url": ABOUT_URL,
        "official_website_excerpt": "Acme official website is https://acme.com",
    },
    "headquarters": {
        "headquarters": {"city": "Austin", "state": "TX", "country": "United States"},
        "headquarters_source_url": ABOUT_URL,
        "headquarters_excerpt": "Acme is headquartered in Austin, TX, United States",
    },
    "company_classification": {
        "company_type": "SMB",
        "company_type_source_url": ABOUT_URL,
        "company_type_excerpt": "Acme is an SMB",
    },
    "business_category": {
        "business_category": "SaaS",
        "business_category_source_url": ABOUT_URL,
        "business_category_excerpt": "Acme is a SaaS company",
    },
    "employee_range": {
        "employee_count": 500,
        "employee_count_source_url": ABOUT_URL,
        "employee_count_excerpt": "Acme has 500 employees",
        "employee_range": "500 employees",
        "employee_range_source_url": ABOUT_URL,
        "employee_range_excerpt": "Acme has 500 employees",
    },
    "revenue": {
        "revenue": "$50M",
        "revenue_source_url": ABOUT_URL,
        "revenue_excerpt": "Acme annual revenue is $50M",
    },
    "funding": {
        "funding": "$10M Series A",
        "funding_source_url": ABOUT_URL,
        "funding_excerpt": "Acme raised a $10M Series A",
    },
    "industry": {
        "industry": "Software",
        "industry_source_url": ABOUT_URL,
        "industry_excerpt": "Acme is in the Software industry",
    },
    "description": {
        "description": "Acme provides workflow software",
        "description_source_url": ABOUT_URL,
        "description_excerpt": "Acme provides workflow software",
    },
}

_PROMPT_KEY_TO_FIELD = {
    "company_type": "company_classification",
    "employee_count or employee_range": "employee_range",
}
# Response key each field is requested under.
_FIELD_TO_PROMPT_KEY = {
    field: key for key, field in _PROMPT_KEY_TO_FIELD.items()
}


def _requested_fields(prompt: str) -> list[str]:
    scope = prompt.split("ONLY these fields:", 1)[1].split(".", 1)[0]
    keys = [part.strip() for part in scope.split(",") if part.strip()]
    return [_PROMPT_KEY_TO_FIELD.get(key, key) for key in keys]


def _response_key(field: str) -> str:
    if field == "company_classification":
        return "company_type"
    if field == "employee_range":
        return "employee_count"
    return field


def _payload_for(prompt: str, *, omit: set[str] | None = None) -> dict:
    """A response that answers only the fields this prompt asked for.

    A field with nothing found still comes back as an explicit null, which is
    what a scoped response is expected to do.
    """
    omit = omit or set()
    data: dict = {"classification_evidence": [], "research_evidence": []}
    for field in _requested_fields(prompt):
        if field in omit:
            continue
        if field in _FIELD_DATA:
            data.update(_FIELD_DATA[field])
        else:
            data[_response_key(field)] = None
    return data


def _response(text: str):
    return SimpleNamespace(text=text, candidates=[SimpleNamespace(
        grounding_metadata=SimpleNamespace(
            grounding_chunks=[SimpleNamespace(web=SimpleNamespace(uri=ABOUT_URL))],
            grounding_supports=[SimpleNamespace(
                segment=SimpleNamespace(text=text), grounding_chunk_indices=[0],
            )],
        ),
    )])


def _install_client(monkeypatch, handler):
    """handler(prompt, call_index) -> response text."""
    prompts: list[str] = []

    class FakeClient:
        def __init__(self, *_args, **_kwargs):
            pass

        class models:
            @staticmethod
            def generate_content(**kwargs):
                prompt = kwargs.get("contents") or ""
                prompts.append(prompt)
                text = handler(prompt, len(prompts) - 1)
                if isinstance(text, Exception):
                    raise text
                return _response(text)

    monkeypatch.setattr(
        "csg.discovery.gemini_keys.make_gemini_client", lambda _key: FakeClient(),
    )
    return prompts


def test_each_stage_asks_only_for_its_own_fields(gemini_keys, monkeypatch):
    prompts = _install_client(
        monkeypatch, lambda prompt, _index: json.dumps(_payload_for(prompt)),
    )

    company = Company(domain="acme.com", name="Acme")
    assert asyncio.run(research.enrich_company_firmographics(company)) is None

    # Three families. Every core value is fully grounded, but Phase 4 depth
    # fields come back null in this fixture, so the one budgeted targeted call
    # is spent on those gaps -- still four calls per company at most.
    assert len(prompts) == 4
    identity_fields = _requested_fields(prompts[0])
    assert identity_fields[:4] == [
        "official_website", "headquarters",
        "company_classification", "business_category",
    ]
    # Phase 4 depth fields follow their own family, never another stage's.
    assert any(field.startswith("legal_name") for field in identity_fields)
    assert not any(field.startswith("revenue") for field in identity_fields)
    scope_line = prompts[1].split("THIS REQUEST'S SCOPE", 1)[1].split(".", 1)[0]
    assert "leadership" not in scope_line
    assert "revenue" in scope_line
    assert "arr" in scope_line
    stages = company.research_outcomes["_summary"]["research_stages"]
    assert stages[:3] == ["identity", "financials", "profile"]
    assert company.research_outcomes["_metrics"]["stages"] == len(stages)
    assert company.research_outcomes["_metrics"]["provider_calls"] == len(prompts) == 4
    assert company.company_type.value == "smb"
    assert company.revenue.value == "$50M"


def test_a_stage_failure_keeps_the_earlier_stages(gemini_keys, monkeypatch):
    def handler(prompt: str, index: int):
        if index == 1:
            raise RuntimeError("upstream connection reset")
        return json.dumps(_payload_for(prompt))

    prompts = _install_client(monkeypatch, handler)

    company = Company(domain="acme.com", name="Acme")
    assert asyncio.run(research.enrich_company_firmographics(company)) == "request_error"

    # The identity stage's verified facts survive the financials stage failing.
    assert len(prompts) == 2
    assert company.headquarters is not None
    assert company.company_type.value == "smb"
    assert company.research_outcomes["headquarters"]["status"] == "accepted_and_mapped"
    summary = company.research_outcomes["_summary"]
    assert summary["stage_failures"] == {"financials": "request_error"}
    assert summary["research_stages"] == ["identity", "financials"]
    assert summary["status"] != "complete"
    # A partial result is resumable, not terminal.
    assert not research.stored_enrichment_is_terminal(
        summary, request_version=research.ENRICH_REQUEST_VERSION,
    )
    assert company.research_outcomes["_metrics"]["provider_calls"] == 2


def test_gap_fill_runs_only_for_demoting_fields_still_missing(
    gemini_keys, monkeypatch,
):
    # The first pass reports revenue as unverifiable; the gap-fill call must
    # then ask for that field alone.
    def first_pass_handler(prompt: str, index: int):
        fields = _requested_fields(prompt)
        if index < 3:
            omit = {"revenue"} if any(f.startswith("employee_range") for f in fields) else set()
            return json.dumps(_payload_for(prompt, omit=omit))
        # The demoting core gap is asked first, and fields already verified in
        # the first pass are not re-asked; Phase 4 depth gaps may follow it.
        assert fields[0] == "revenue"
        assert "headquarters" not in fields
        return json.dumps(_payload_for(prompt))

    prompts = _install_client(monkeypatch, first_pass_handler)

    company = Company(domain="acme.com", name="Acme")
    assert asyncio.run(research.enrich_company_firmographics(company)) is None

    assert len(prompts) == 4
    assert company.research_outcomes["_summary"]["research_stages"][-1] == "gap_fill"
    assert company.revenue.value == "$50M"
    assert company.research_outcomes["_metrics"]["provider_calls"] == 4


def test_stage_missing_keys_ignores_other_stages_fields():
    data = {"revenue": "$50M", "revenue_source_url": ABOUT_URL, "revenue_excerpt": "x"}

    assert research._stage_missing_keys(
        data, ("revenue",),
    ) == []
    # employee_count satisfies the size band requirement.
    assert "employee_range" not in research._stage_missing_keys(
        {"employee_count": 500, "employee_count_source_url": ABOUT_URL,
         "employee_count_excerpt": "Acme has 500 employees"},
        ("employee_range",),
    )
    # A field of another stage is not this stage's problem.
    assert "headquarters" not in research._stage_missing_keys(data, ("revenue",))


def test_scope_text_names_the_requested_fields_only():
    scope = research._stage_scope_text(("revenue", "company_classification"))

    assert scope.startswith("Research and return ONLY these fields:")
    assert "revenue" in scope and "company_type" in scope
    assert "leadership" not in scope
