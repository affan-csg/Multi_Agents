"""Phase 1 of the deep-research upgrade.

Covers the five fixes that make stored research trustworthy and re-runnable:

* one canonical ``company_type`` vocabulary on write and read,
* per-field grounding verdicts instead of an all-or-nothing rollup,
* terminal gaps that the current request model may re-open,
* tier-based supersession so a stored value cannot shadow better evidence,
* multi-label practice classification (title + posting context).
"""

from __future__ import annotations

import asyncio
import json

import pytest

from csg import db, discover, gemini_queue
from csg.config import load_config
from csg.discovery import research
from csg.models import Company, JobPosting, ProvenanceValue
from csg.normalization import normalize_company_type, normalize_company_type_row

ABOUT_URL = "https://acme.com/about"


@pytest.fixture
def gemini_keys(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-1")
    monkeypatch.delenv("GEMINI_API_KEY_2", raising=False)
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)


# --- 1. company_type normalization -----------------------------------------

def test_company_type_wordings_resolve_to_one_vocabulary():
    assert normalize_company_type("small business") == "smb"
    assert normalize_company_type("SME") == "smb"
    assert normalize_company_type("Mid-Market Company") == "smb"
    assert normalize_company_type("Public Company") == "public_company"
    assert normalize_company_type("publicly traded company") == "public_company"
    assert normalize_company_type("Privately Held") == "private_company"
    assert normalize_company_type("Systems Integrator") == "system_integrator"
    assert normalize_company_type("system_integrator") == "system_integrator"
    assert normalize_company_type("early-stage startup") == "startup"


def test_unknown_company_type_is_kept_as_a_slug_not_dropped():
    assert normalize_company_type("Nonprofit Research Consortium") == (
        "nonprofit_research_consortium"
    )
    assert normalize_company_type("not a public company") == "not_a_public_company"
    assert normalize_company_type(None) is None
    assert normalize_company_type("   ") is None


def test_research_stores_the_canonical_company_type():
    company = Company(domain="acme.com", name="Acme")
    research._apply_firmographics(
        company,
        {
            "company_type": "small business",
            "company_type_source_url": ABOUT_URL,
            "company_type_excerpt": "Acme is a small business",
        },
        source="gemini_grounded_search",
        allowed_source_urls={ABOUT_URL},
        grounding_supports={ABOUT_URL: ["Acme is a small business"]},
        grounding_available=True,
    )

    assert company.company_type.value == "smb"
    outcome = company.research_outcomes["company_classification"]
    assert outcome["status"] == "accepted_and_mapped"
    # The source's own wording stays auditable rather than being rewritten.
    assert "small business" in outcome["note"]


def test_a_stored_row_is_normalized_when_it_is_read():
    row = {
        "domain": "acme.com",
        "company_type": {
            "value": "small business", "source": "gemini_grounded_search",
            "url": ABOUT_URL, "method": "reported", "confidence": "high",
        },
    }

    company = db._row_to_company(row)

    assert company.company_type.value == "smb"
    assert company.company_type.url == ABOUT_URL
    assert normalize_company_type_row(None) is None


# --- 2. per-field grounding rollup -----------------------------------------

def _apply_ungrounded(company: Company, data: dict) -> None:
    research._apply_firmographics(
        company, data, source="gemini_grounded_search",
        allowed_source_urls={ABOUT_URL}, grounding_available=False,
    )


def test_rejected_leadership_does_not_demote_the_whole_company():
    company = Company(domain="acme.com", name="Acme")
    # Headquarters is grounded; the leadership person cites a page that is not
    # in this response's grounding. One bad citation, two different verdicts.
    research._apply_firmographics(
        company,
        {
            "headquarters": {"city": "Austin", "state": "TX", "country": "United States"},
            "headquarters_source_url": ABOUT_URL,
            "headquarters_excerpt": "Acme is headquartered in Austin, TX, United States",
            "leadership": [{
                "name": "A. Example", "title": "CEO",
                "source_url": "https://not-grounded.example/team",
                "excerpt": "A. Example is the CEO of Acme",
            }],
        },
        source="gemini_grounded_search",
        allowed_source_urls={ABOUT_URL},
        grounding_supports={
            ABOUT_URL: ["Acme is headquartered in Austin, TX, United States"],
        },
        grounding_available=True,
    )

    assert company.research_outcomes["leadership"]["status"] == "found_but_rejected"
    assert company.research_outcomes["headquarters"]["status"] == "accepted_and_mapped"
    summary = research.enrichment_completeness(company)

    # Recorded, still a gap, but not a reason to doubt the whole record.
    assert "leadership" in summary["review_fields_nonblocking"]
    assert "leadership" not in summary["review_fields"]
    assert summary["status"] == "complete_with_gaps"


def test_an_identity_claim_not_tied_to_its_source_is_a_gap_not_a_review():
    company = Company(domain="acme.com", name="Acme")
    _apply_ungrounded(company, {
        "headquarters": {"city": "Austin", "state": "TX", "country": "United States"},
        "headquarters_source_url": ABOUT_URL,
        "headquarters_excerpt": "Headquartered in Austin, TX",
    })

    summary = research.enrichment_completeness(company)

    # Within _apply_firmographics the claim is a labelled candidate; the stage
    # promotes it to model_reported (see tests/test_model_reported.py).
    assert company.research_outcomes["headquarters"]["status"] == "found_but_rejected"
    assert "headquarters" not in summary["review_fields"]
    assert "headquarters" in summary["review_fields_nonblocking"]
    assert summary["status"] != "needs_review"


def test_an_identity_claim_judged_wrong_still_needs_review():
    company = Company(domain="acme.com", name="Acme")
    research._apply_firmographics(
        company,
        {"official_website": "https://unrelated-company.example",
         "official_website_source_url": ABOUT_URL,
         "official_website_excerpt": "Our website is https://unrelated-company.example"},
        source="gemini_grounded_search", allowed_source_urls={ABOUT_URL},
        searched_fields={"official_website"},
        # Nothing the provider found ties this host to the company.
        grounding_supports={ABOUT_URL: ["Acme builds software for hospitals"]},
        grounding_available=True,
    )

    summary = research.enrichment_completeness(company)

    assert company.research_outcomes["official_website"]["status"] == "found_but_rejected"
    assert company.research_outcomes["official_website"]["reason_code"] == "website_host_mismatch"
    assert "official_website" in summary["review_fields"]
    assert summary["status"] == "needs_review"


def test_grounding_rejections_are_reported_per_field():
    data = {
        "revenue": "$50M",
        "revenue_source_url": "https://not-grounded.example/acme",
        "leadership": [],
    }

    problems = research._grounding_rejections(
        data, {ABOUT_URL}, {ABOUT_URL: ["Acme annual revenue is $50M"]},
    )

    assert set(problems) == {"revenue"}
    assert "grounded sources" in problems["revenue"]
    assert research._gemini_fallback_required(
        data, {ABOUT_URL}, {ABOUT_URL: ["Acme annual revenue is $50M"]},
    ) is True


def test_every_field_rejection_carries_a_groupable_reason_code():
    company = Company(domain="acme.com", name="Acme")
    _apply_ungrounded(company, {
        "headquarters": {"city": "Austin", "state": "TX", "country": "United States"},
        "headquarters_source_url": ABOUT_URL,
        "headquarters_excerpt": "Headquartered in Austin, TX",
    })

    outcome = company.research_outcomes["headquarters"]
    assert outcome["reason_code"] == "grounding_unavailable"


# --- 3. re-openable gaps ----------------------------------------------------

def _summary(**overrides):
    summary = {
        "status": "complete_with_gaps",
        "request_version": research.ENRICH_REQUEST_VERSION,
        "missing_fields": {"revenue": "no supported revenue claim"},
        "blocking_fields": {},
        "review_fields": {},
    }
    summary.update(overrides)
    return summary


def test_a_not_found_recorded_by_the_current_model_is_final():
    summary = _summary()

    assert research.stored_enrichment_is_terminal(
        summary, request_version=research.ENRICH_REQUEST_VERSION,
    )
    assert not discover._needs_enrichment(Company(
        domain="acme.com", research_outcomes={"_summary": summary},
    ))


def test_a_blocking_or_review_gap_recorded_by_the_current_model_can_be_researched_again():
    for override in ({"blocking_fields": {"revenue": "provider omitted this field"}},
                     {"review_fields": {"funding": "conflicting claims"}}):
        summary = _summary(**override)
        assert not research.stored_enrichment_is_terminal(
            summary, request_version=research.ENRICH_REQUEST_VERSION,
        )
        assert discover._needs_enrichment(Company(
            domain="acme.com", research_outcomes={"_summary": summary},
        ))


def test_a_gap_recorded_by_an_older_model_keeps_its_historical_meaning():
    summary = _summary(request_version="2026-11-async-grounded-v1")

    assert research.stored_enrichment_is_terminal(
        summary, request_version=research.ENRICH_REQUEST_VERSION,
    )
    assert not discover._needs_enrichment(Company(
        domain="acme.com", research_outcomes={"_summary": summary},
    ))


def test_complete_research_stays_terminal_and_carries_its_version():
    completed = Company(domain="acme.com")
    completed.research_outcomes = {
        field: {"status": "accepted_and_mapped", "criterion": criterion}
        for field, criterion in research._FIELD_CRITERIA.items()
    }
    summary = research.enrichment_completeness(completed)

    assert summary["status"] == "complete"
    assert summary["request_version"] == research.ENRICH_REQUEST_VERSION
    assert research.stored_enrichment_is_terminal(
        summary, request_version=research.ENRICH_REQUEST_VERSION,
    )


# --- 4. tier-based supersession --------------------------------------------

def _grounded_apply(company: Company, data: dict, supports: list[str]) -> None:
    research._apply_firmographics(
        company, data, source="gemini_grounded_search",
        allowed_source_urls={ABOUT_URL},
        grounding_supports={ABOUT_URL: supports},
        grounding_available=True,
    )


def _revenue_data(value: str) -> dict:
    return {
        "revenue": value,
        "revenue_source_url": ABOUT_URL,
        "revenue_excerpt": f"Acme annual revenue is {value}",
    }


def test_better_source_supersedes_the_stored_value_and_keeps_the_old_one():
    company = Company(domain="acme.com", name="Acme")
    company.revenue = ProvenanceValue(
        value="$12M", source="gemini_grounded_search",
        url="https://aggregator.example/acme",
        method="estimated", confidence="low",
    )

    _grounded_apply(company, _revenue_data("$50M"), ["Acme annual revenue is $50M"])

    assert company.revenue.value == "$50M"
    assert company.revenue.url == ABOUT_URL
    superseded = [
        item for item in company.research_evidence
        if isinstance(item, dict) and item.get("field") == "superseded:revenue"
    ]
    assert len(superseded) == 1
    assert superseded[0]["claim"] == {"revenue": "$12M"}
    assert superseded[0]["source_url"] == "https://aggregator.example/acme"
    assert company.research_outcomes["revenue"]["status"] == "accepted_and_mapped"
    assert "weaker source tier" in company.research_outcomes["revenue"]["note"]


def test_an_equal_source_tier_keeps_the_stored_value():
    company = Company(domain="acme.com", name="Acme")
    company.revenue = ProvenanceValue(
        value="$40M", source="gemini_grounded_search", url=ABOUT_URL,
        method="reported", confidence="high",
    )

    _grounded_apply(company, _revenue_data("$50M"), ["Acme annual revenue is $50M"])

    assert company.revenue.value == "$40M"
    assert not any(
        isinstance(item, dict) and item.get("field") == "superseded:revenue"
        for item in company.research_evidence
    )


def test_an_operator_entered_value_is_never_replaced():
    company = Company(domain="acme.com", name="Acme")
    company.revenue = ProvenanceValue(
        value="$40M", source="manual", method="reported", confidence="high",
    )

    _grounded_apply(company, _revenue_data("$50M"), ["Acme annual revenue is $50M"])

    assert company.revenue.value == "$40M"
    assert company.revenue.source == "manual"


# --- 5. multi-label practice classification --------------------------------

def test_classification_returns_every_practice_and_uses_posting_context():
    cfg = load_config()
    enabled = {area.key for area in cfg.enabled_areas}

    keys = cfg.classify(
        "Member of Technical Staff",
        "Data Platform team building ETL pipelines; cloud infrastructure",
    )

    assert {"data_engineering", "cloud"} & enabled <= set(keys)
    assert len(keys) > 1
    # A configured title pattern still wins outright, and an empty title with
    # no context stays unclassified rather than matching a broad keyword.
    assert cfg.classify("Chief Revenue Officer") == []
    assert cfg.classify("") == []


def test_practice_areas_survive_the_posting_round_trip():
    class _Conn:
        def __init__(self) -> None:
            self.rows: list[dict] = []

        def select(self, *_args, **_kwargs):
            return []

        def upsert(self, _table, rows, **_kwargs) -> None:
            self.rows.extend(rows)

    conn = _Conn()
    db.upsert_postings(conn, [JobPosting(
        domain="acme.com", ats_provider="greenhouse", external_id="1",
        title="Member of Technical Staff", practice_area="cloud",
        practice_areas=["cloud", "devops"],
    )])

    assert conn.rows[0]["raw_json"]["practice_areas"] == ["cloud", "devops"]
    stored = db._row_to_posting(conn.rows[0])
    assert stored.practice_area == "cloud"
    assert stored.practice_areas == ["cloud", "devops"]


# --- 6. per-company call accounting ---------------------------------------

def _fake_response(text: str):
    from types import SimpleNamespace

    return SimpleNamespace(text=text, candidates=[SimpleNamespace(
        grounding_metadata=SimpleNamespace(
            grounding_chunks=[SimpleNamespace(web=SimpleNamespace(uri=ABOUT_URL))],
            grounding_supports=[SimpleNamespace(
                segment=SimpleNamespace(text=text), grounding_chunk_indices=[0],
            )],
        ),
    )])


_FIRMOGRAPHICS_JSON = json.dumps({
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
    "employee_count": 500,
    "employee_count_source_url": ABOUT_URL,
    "employee_count_excerpt": "Acme has 500 employees",
    "revenue": "$50M",
    "revenue_source_url": ABOUT_URL,
    "revenue_excerpt": "Acme annual revenue is $50M",
    "funding": None, "funding_source_url": None, "funding_excerpt": None,
    "industry": "Software",
    "industry_source_url": ABOUT_URL,
    "industry_excerpt": "Acme is in the Software industry",
    "description": "Acme provides workflow software",
    "description_source_url": ABOUT_URL,
    "description_excerpt": "Acme provides workflow software",
    "employee_range": "500 employees",
    "employee_range_source_url": ABOUT_URL,
    "employee_range_excerpt": "Acme has 500 employees",
    "services": "Acme provides implementation services",
    "services_source_url": ABOUT_URL,
    "services_excerpt": "Acme provides implementation services",
    "leadership": [],
    "hiring_service_fit": None,
    "hiring_service_fit_source_url": None,
    "hiring_service_fit_excerpt": None,
    "classification_evidence": [],
    "research_evidence": [],
})


def test_enrichment_records_its_provider_cost_on_the_company(
    gemini_keys, monkeypatch,
):
    class FakeClient:
        def __init__(self, *_args, **_kwargs):
            pass

        class models:
            @staticmethod
            def generate_content(**_kwargs):
                return _fake_response(_FIRMOGRAPHICS_JSON)

    monkeypatch.setattr(
        "csg.discovery.gemini_keys.make_gemini_client", lambda _key: FakeClient(),
    )
    monkeypatch.setattr(research, "log_event", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(gemini_queue, "log_event", lambda *_args, **_kwargs: None)

    company = Company(domain="acme.com", name="Acme")
    assert asyncio.run(research.enrich_company_firmographics(company)) is None

    metrics = company.research_outcomes["_metrics"]
    # Every field family; the nulls in this payload are "searched for and not found",
    # which is a finished answer, so no gap-fill call is made.
    assert metrics["provider_calls"] == len(research._STAGE_ORDER)
    assert metrics["stages"] == len(research._STAGE_ORDER)
    assert metrics["model"] == "gemini-3.8-flash"
    assert metrics["elapsed_ms"] >= 0
    assert metrics["request_version"] == research.ENRICH_REQUEST_VERSION
    assert company.research_outcomes["_summary"]["request_version"] == (
        research.ENRICH_REQUEST_VERSION
    )
