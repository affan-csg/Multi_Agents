"""Recovery and idempotency guarantees of the staged research pipeline.

These cover the two failure modes a bulk re-research pass can hit in practice:
a provider call that times out mid-run, and a stage being paid for twice.
"""

from __future__ import annotations

import asyncio

import pytest

from csg.discovery import research
from csg.models import Company, ProvenanceValue


@pytest.fixture
def gemini_keys(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-1")
    monkeypatch.delenv("GEMINI_API_KEY_2", raising=False)


@pytest.fixture(autouse=True)
def quiet_logs(monkeypatch):
    monkeypatch.setattr(research, "log_event", lambda *_a, **_k: None)


def test_stage_timeout_stops_at_one_call_and_preserves_earlier_values(gemini_keys, monkeypatch):
    calls: list[str] = []

    async def fake_stage(company, stage, fields, prompt, **_kwargs):
        calls.append(stage)
        return research._stage_result("timeout", 1, set())

    monkeypatch.setattr(research, "_enrich_stage", fake_stage)
    company = Company(
        domain="acme.com",
        name="Acme",
        employee_count=ProvenanceValue(
            value=50, source="gemini_grounded_search",
            url="https://acme.com/about", confidence="high",
        ),
    )

    failure = asyncio.run(research.enrich_company_firmographics(company))

    assert failure == "timeout"
    # The run stops at the failed stage instead of spending the remaining calls.
    assert calls == ["identity"]
    assert company.research_outcomes["_metrics"]["provider_calls"] == 1
    assert company.research_outcomes["_summary"]["status"] == "research_incomplete"
    # A value established earlier is never lost by the failed re-run.
    assert company.employee_count.value == 50
    assert company.employee_count.source == "gemini_grounded_search"


def test_each_stage_runs_once_per_run(gemini_keys, monkeypatch):
    calls: list[str] = []

    async def fake_stage(company, stage, fields, prompt, **_kwargs):
        calls.append(stage)
        return research._stage_result(None, 1, set())

    monkeypatch.setattr(research, "_enrich_stage", fake_stage)
    company = Company(domain="acme.com", name="Acme")

    assert asyncio.run(research.enrich_company_firmographics(company)) is None

    staged = [stage for stage in calls if stage != research.GAP_FILL_STAGE]
    assert staged == list(research._STAGE_ORDER)
    assert company.research_outcomes["_metrics"]["provider_calls"] == len(calls)


def test_a_failed_run_does_not_reask_a_completed_stage(gemini_keys, monkeypatch):
    calls: list[str] = []

    async def fake_stage(company, stage, fields, prompt, **_kwargs):
        calls.append(stage)
        if stage == "financials":
            return research._stage_result("provider_unavailable", 1, set())
        return research._stage_result(None, 1, set())

    monkeypatch.setattr(research, "_enrich_stage", fake_stage)
    company = Company(domain="acme.com", name="Acme")

    asyncio.run(research.enrich_company_firmographics(company))

    assert calls == ["identity", "financials"]
    assert calls.count("identity") == 1


def test_metrics_carry_per_stage_diagnostics(gemini_keys, monkeypatch):
    async def fake_stage(company, stage, fields, prompt, **_kwargs):
        return research._stage_result(None, 1, set())

    monkeypatch.setattr(research, "_enrich_stage", fake_stage)
    company = Company(domain="acme.com", name="Acme")

    asyncio.run(research.enrich_company_firmographics(company))

    metrics = company.research_outcomes["_metrics"]
    stages = [item["stage"] for item in metrics["stage_metrics"]]
    assert stages[:len(research._STAGE_ORDER)] == list(research._STAGE_ORDER)
    assert set(stages) - set(research._STAGE_ORDER) <= {research.GAP_FILL_STAGE}
    for item in metrics["stage_metrics"]:
        assert item["calls"] == 1
        assert item["reason"] is None
        assert item["elapsed_ms"] >= 0
    assert "reconciliation" in metrics
    assert metrics["finished_at"]
    assert isinstance(metrics["gap_attempts"], dict)


def test_resume_skips_stages_an_earlier_attempt_completed(gemini_keys, monkeypatch):
    calls: list[str] = []

    async def fake_stage(company, stage, fields, prompt, **_kwargs):
        calls.append(stage)
        return research._stage_result(None, 1, set())

    monkeypatch.setattr(research, "_enrich_stage", fake_stage)
    company = Company(domain="acme.com", name="Acme")
    for field in research._STAGE_FIELDS["identity"]:
        company.research_outcomes[field] = {"status": "searched_but_not_found"}
    company.research_outcomes["official_website"] = {
        "status": "accepted_and_mapped", "criterion": "automatic_website",
    }
    company.research_outcomes["_metrics"] = {
        "request_version": research.ENRICH_REQUEST_VERSION,
        "stage_metrics": [
            {"stage": "identity", "calls": 2, "reason": None, "elapsed_ms": 4200},
            {"stage": "financials", "calls": 1, "reason": "timeout", "elapsed_ms": 180000},
        ],
    }

    completed = research.completed_enrichment_stages(company)
    assert completed == ["identity"]

    assert asyncio.run(
        research.enrich_company_firmographics(company, resume_stages=completed)
    ) is None

    # Only the stage that stopped the earlier attempt is paid for again.
    assert "identity" not in calls
    assert calls[0] == "financials"
    # The skipped stage keeps its facts and its recorded cost.
    assert company.research_outcomes["official_website"]["status"] == "accepted_and_mapped"
    metrics = company.research_outcomes["_metrics"]
    identity = metrics["stage_metrics"][0]
    assert identity["reused"] is True
    assert identity["calls"] == 2
    assert metrics["resumed_stages"] == ["identity"]
    assert company.research_outcomes["_summary"]["resumed_stages"] == ["identity"]


def test_a_stage_that_came_back_without_grounding_is_researched_again():
    company = Company(domain="acme.com", name="Acme")
    for stage in ("identity", "financials"):
        for field in research._STAGE_FIELDS[stage]:
            company.research_outcomes[field] = {"status": "searched_but_not_found"}
    company.research_outcomes["_metrics"] = {
        "request_version": research.ENRICH_REQUEST_VERSION,
        "stage_metrics": [
            {"stage": "identity", "calls": 1, "reason": None},
            {"stage": "financials", "calls": 1, "reason": None},
        ],
    }
    company.research_outcomes["_grounding"] = {
        "available": False, "unavailable_stages": ["financials"],
    }

    assert research.completed_enrichment_stages(company) == ["identity"]


def test_stages_from_an_older_research_version_are_not_reused():
    company = Company(domain="acme.com", name="Acme")
    for field in research._STAGE_FIELDS["identity"]:
        company.research_outcomes[field] = {"status": "searched_but_not_found"}
    company.research_outcomes["_metrics"] = {
        "request_version": "2026-10-older-prompts",
        "stage_metrics": [{"stage": "identity", "calls": 1, "reason": None}],
    }

    assert research.completed_enrichment_stages(company) == []


def test_a_completed_stage_whose_outcomes_were_reset_is_not_reused():
    company = Company(domain="acme.com", name="Acme")
    for field in research._STAGE_FIELDS["identity"]:
        company.research_outcomes[field] = {"status": "searched_but_not_found"}
    for field in research._STAGE_FIELDS["financials"]:
        company.research_outcomes[field] = {
            "status": "not_searched", "reason": "search did not complete",
        }
    company.research_outcomes["_metrics"] = {
        "request_version": research.ENRICH_REQUEST_VERSION,
        "stage_metrics": [
            {"stage": "identity", "calls": 1, "reason": None},
            {"stage": "financials", "calls": 1, "reason": None},
        ],
    }

    assert research.completed_enrichment_stages(company) == ["identity"]


def test_stage_callback_reports_every_stage_result(gemini_keys, monkeypatch):
    async def fake_stage(company, stage, fields, prompt, **_kwargs):
        return research._stage_result(
            "timeout" if stage == "financials" else None, 1, set(),
        )

    monkeypatch.setattr(research, "_enrich_stage", fake_stage)
    company = Company(domain="acme.com", name="Acme")
    events: list[tuple[str, str | None]] = []

    asyncio.run(research.enrich_company_firmographics(
        company, stage_callback=lambda stage, reason: events.append((stage, reason)),
    ))

    assert events == [("identity", None), ("financials", "timeout")]


def test_a_new_run_does_not_inherit_an_old_schema_gap_list(gemini_keys, monkeypatch):
    async def fake_stage(company, stage, fields, prompt, **_kwargs):
        return research._stage_result(None, 1, set())

    monkeypatch.setattr(research, "_enrich_stage", fake_stage)
    company = Company(domain="acme.com", name="Acme")
    company.research_outcomes["_missing_response_fields"] = {
        "missing": ["description", "services", "revenue"],
    }

    asyncio.run(research.enrich_company_firmographics(company))

    assert "_missing_response_fields" not in company.research_outcomes
