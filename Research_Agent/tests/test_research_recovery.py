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
    # Independent stages continue after a failure (D2). All stages attempt.
    assert calls == ["identity", "financials", "profile", "gap_fill"]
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

    # With independent stages (D2), all stages run even when one fails.
    assert "identity" in calls
    assert "financials" in calls
    assert "profile" in calls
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

    # With independent stages (D2), all stages run. financials fails, others succeed.
    assert ("identity", None) in events
    assert ("financials", "timeout") in events
    assert ("profile", None) in events
    assert len(events) >= 3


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


# ---------------------------------------------------------------------------
# D1 regression: ungrounded and empty stages report honest failure reasons
# ---------------------------------------------------------------------------

def test_empty_response_stage_reports_empty_response_reason(gemini_keys, monkeypatch):
    """D1: a stage returning no text must report 'empty_response', not None."""
    reasons: dict[str, str | None] = {}

    async def fake_stage(company, stage, fields, prompt, **_kwargs):
        if stage == "identity":
            return research._stage_result("empty_response", 1, set())
        return research._stage_result(None, 1, set())

    monkeypatch.setattr(research, "_enrich_stage", fake_stage)
    company = Company(domain="acme.com", name="Acme")

    result = asyncio.run(research.enrich_company_firmographics(
        company, stage_callback=lambda s, r: reasons.__setitem__(s, r),
    ))

    assert result == "empty_response"
    assert reasons["identity"] == "empty_response"
    assert reasons["financials"] is None
    assert reasons["profile"] is None


def test_ungrounded_response_stage_reports_ungrounded_reason(gemini_keys, monkeypatch):
    """D1: a stage with webSearchQueries but no grounding supports must report
    'ungrounded_response', not None."""
    reasons: dict[str, str | None] = {}

    async def fake_stage(company, stage, fields, prompt, **_kwargs):
        if stage == "financials":
            return research._stage_result("ungrounded_response", 1, set())
        return research._stage_result(None, 1, set())

    monkeypatch.setattr(research, "_enrich_stage", fake_stage)
    company = Company(domain="acme.com", name="Acme")

    result = asyncio.run(research.enrich_company_firmographics(
        company, stage_callback=lambda s, r: reasons.__setitem__(s, r),
    ))

    assert result == "ungrounded_response"
    assert reasons["identity"] is None
    assert reasons["financials"] == "ungrounded_response"
    assert reasons["profile"] is None


# ---------------------------------------------------------------------------
# D2 regression: independent stages continue after ordinary failures
# ---------------------------------------------------------------------------

def test_independent_stages_continue_after_ordinary_failure(gemini_keys, monkeypatch):
    """D2: a failure in an earlier stage must not prevent later stages from
    running. Only GeminiQuotaBlocked/GeminiRetryLater abort the loop."""
    stages_run: list[str] = []

    async def fake_stage(company, stage, fields, prompt, **_kwargs):
        stages_run.append(stage)
        if stage == "identity":
            return research._stage_result("request_error", 1, set())
        return research._stage_result(None, 1, set())

    monkeypatch.setattr(research, "_enrich_stage", fake_stage)
    company = Company(domain="acme.com", name="Acme")

    result = asyncio.run(research.enrich_company_firmographics(company))

    assert result == "request_error"
    assert "identity" in stages_run
    assert "financials" in stages_run
    assert "profile" in stages_run
    summary = company.research_outcomes["_summary"]
    assert summary["stage_failures"]["identity"] == "request_error"
    assert "financials" not in summary.get("stage_failures", {})
    assert "profile" not in summary.get("stage_failures", {})


def test_gap_fill_runs_even_after_stage_failure(gemini_keys, monkeypatch):
    """D2: gap-fill must run when gaps remain, regardless of earlier failures."""
    stages_run: list[str] = []

    async def fake_stage(company, stage, fields, prompt, **_kwargs):
        stages_run.append(stage)
        if stage == "financials":
            return research._stage_result("timeout", 1, set())
        return research._stage_result(None, 1, set())

    monkeypatch.setattr(research, "_enrich_stage", fake_stage)
    company = Company(domain="acme.com", name="Acme")

    asyncio.run(research.enrich_company_firmographics(company))

    assert "gap_fill" in stages_run


# ---------------------------------------------------------------------------
# Single-key quota regression: both daily and monthly/project quota errors
# propagate (pause the job) rather than attempting any key rotation --
# there is exactly one GEMINI_API_KEY in this architecture.
# ---------------------------------------------------------------------------

def test_daily_quota_error_propagates_for_queue_to_pause(gemini_keys, monkeypatch):
    """A daily-quota GeminiQuotaBlocked must propagate out of
    enrich_company_firmographics so the caller (discover.py/worker) can
    checkpoint the job as queued and retry after quota resets -- single-key
    architecture has no second key to try."""
    from csg.gemini_queue import GeminiQuotaBlocked
    stages_run: list[str] = []

    async def fake_stage(company, stage, fields, prompt, **_kwargs):
        stages_run.append(stage)
        raise GeminiQuotaBlocked("daily_quota")

    monkeypatch.setattr(research, "_enrich_stage", fake_stage)
    company = Company(domain="acme.com", name="Acme")

    with pytest.raises(GeminiQuotaBlocked, match="daily"):
        asyncio.run(research.enrich_company_firmographics(company))
    # Only the first stage is attempted -- no retry against a second key.
    assert stages_run == ["identity"]


def test_monthly_quota_error_reraises_immediately(gemini_keys, monkeypatch):
    """A GeminiQuotaBlocked with classification='monthly_quota' (project-level)
    must re-raise immediately -- there is no key to rotate to."""
    from csg.gemini_queue import GeminiQuotaBlocked

    async def fake_stage(company, stage, fields, prompt, **_kwargs):
        raise GeminiQuotaBlocked("monthly_quota")

    monkeypatch.setattr(research, "_enrich_stage", fake_stage)
    company = Company(domain="acme.com", name="Acme")

    with pytest.raises(GeminiQuotaBlocked, match="monthly"):
        asyncio.run(research.enrich_company_firmographics(company))


def test_quota_pause_preserves_earlier_verified_stage_values(gemini_keys, monkeypatch):
    """When quota is exhausted mid-run, facts verified by earlier stages in
    this same attempt must survive the pause -- resuming after quota reset
    must not have to re-pay for already-verified fields."""
    from csg.gemini_queue import GeminiQuotaBlocked

    async def fake_stage(company, stage, fields, prompt, **_kwargs):
        if stage == "identity":
            company.employee_count = ProvenanceValue(
                value=50, source="gemini_grounded_search",
                url="https://acme.com/about", confidence="high",
            )
            return research._stage_result(None, 1, set())
        raise GeminiQuotaBlocked("daily_quota")

    monkeypatch.setattr(research, "_enrich_stage", fake_stage)
    company = Company(domain="acme.com", name="Acme")

    with pytest.raises(GeminiQuotaBlocked):
        asyncio.run(research.enrich_company_firmographics(company))

    assert company.employee_count.value == 50
    assert company.employee_count.source == "gemini_grounded_search"


def test_single_key_pool_has_no_second_key_to_rotate_to(gemini_keys):
    """Confirms the key pool built from env in this test fixture holds
    exactly one key -- the architectural invariant this whole file assumes."""
    from csg.discovery.gemini_keys import GeminiKeyPool

    pool = GeminiKeyPool.from_env()
    assert len(pool) == 1
    assert not pool.should_advance(Exception("daily quota exceeded"))
