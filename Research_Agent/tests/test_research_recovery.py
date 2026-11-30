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
