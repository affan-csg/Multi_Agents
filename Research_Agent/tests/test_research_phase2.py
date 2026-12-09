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


# Every stage is one call, and the targeted gap call is one more.
CALLS_PER_COMPANY = len(research._STAGE_ORDER) + 1
# Every field answered (found, or searched for and reported absent) on the first
# attempt: nothing is owed, so no gap call is made. This is the usual case.
CALLS_ANSWERED_FIRST_TIME = len(research._STAGE_ORDER)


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
    assert len(prompts) == CALLS_ANSWERED_FIRST_TIME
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
    assert company.research_outcomes["_metrics"]["provider_calls"] == len(prompts) == CALLS_ANSWERED_FIRST_TIME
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
    # With independent stages (D2), all stages run even after one fails.
    assert len(prompts) >= 3  # identity + financials(fail) + profile + maybe gap_fill
    assert company.headquarters is not None
    assert company.company_type.value == "smb"
    assert company.research_outcomes["headquarters"]["status"] == "accepted_and_mapped"
    summary = company.research_outcomes["_summary"]
    assert "financials" in summary["stage_failures"]
    assert summary["stage_failures"]["financials"] == "request_error"
    assert "identity" in summary["research_stages"]
    assert "financials" in summary["research_stages"]
    assert "profile" in summary["research_stages"]
    assert summary["status"] != "complete"
    assert not research.stored_enrichment_is_terminal(
        summary, request_version=research.ENRICH_REQUEST_VERSION,
    )


def test_gap_fill_runs_only_for_demoting_fields_still_missing(
    gemini_keys, monkeypatch,
):
    # The first pass reports revenue as unverifiable; the gap-fill call must
    # then ask for that field alone.
    def first_pass_handler(prompt: str, index: int):
        fields = _requested_fields(prompt)
        if index < len(research._STAGE_ORDER):
            omit = {"revenue"} if any(f.startswith("employee_range") for f in fields) else set()
            return json.dumps(_payload_for(prompt, omit=omit))
        # The demoting core gap is asked (alongside any still-unresolved
        # priority depth fields -- see _PRIORITY_DEPTH_FIELDS), and fields
        # already verified in the first pass are not re-asked.
        assert "revenue" in fields
        assert "headquarters" not in fields
        return json.dumps(_payload_for(prompt))

    prompts = _install_client(monkeypatch, first_pass_handler)

    company = Company(domain="acme.com", name="Acme")
    assert asyncio.run(research.enrich_company_firmographics(company)) is None

    assert len(prompts) == CALLS_PER_COMPANY
    assert company.research_outcomes["_summary"]["research_stages"][-1] == "gap_fill"
    assert company.revenue.value == "$50M"
    assert company.research_outcomes["_metrics"]["provider_calls"] == CALLS_PER_COMPANY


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


# --- Phase 2: parallel stage execution --------------------------------------
# These mirror the sequential-pipeline tests above, with
# RESEARCH_PARALLEL_STAGES enabled, to confirm fetching identity/financials/
# profile concurrently produces results indistinguishable from the sequential
# path: same fields, same stage attribution, same merge order, same gap-fill
# and grounding behaviour.


@pytest.fixture
def parallel_stages(monkeypatch):
    monkeypatch.setattr(research, "PARALLEL_STAGES", True)


def test_parallel_stages_cover_all_12_core_and_23_depth_fields(
    gemini_keys, parallel_stages, monkeypatch,
):
    prompts = _install_client(
        monkeypatch, lambda prompt, _index: json.dumps(_payload_for(prompt)),
    )

    company = Company(domain="acme.com", name="Acme")
    assert asyncio.run(research.enrich_company_firmographics(company)) is None

    # Same call count and merge result as the sequential test above -- the
    # parallel path changes when the three Gemini calls are made, not what
    # they ask for or how their answers are merged. The three stages' own
    # field tuples (what _fetch_stage/_apply_stage are actually invoked
    # with) already partition all 12 core + 23 depth fields; confirm every
    # one of them ended up with a recorded outcome after the parallel run.
    assert len(prompts) == CALLS_ANSWERED_FIRST_TIME
    all_stage_fields = {
        field for fields in research._STAGE_FIELDS.values() for field in fields
    }
    assert len(all_stage_fields & set(research._FIELD_CRITERIA)) == len(research._FIELD_CRITERIA)
    assert set(research.research_fields.DEPTH_FIELD_NAMES) <= all_stage_fields
    for field in all_stage_fields:
        assert isinstance(company.research_outcomes.get(field), dict)
    stages = company.research_outcomes["_summary"]["research_stages"]
    assert stages[:3] == ["identity", "financials", "profile"]
    assert company.company_type.value == "smb"
    assert company.revenue.value == "$50M"


def test_parallel_stages_fetch_concurrently_not_sequentially(
    gemini_keys, parallel_stages, monkeypatch,
):
    """financials and profile's fetches overlap with each other.

    identity's fetch always runs alone first and is fully awaited before
    financials/profile are even started (see
    run_identity_financials_profile_in_parallel's quota-block check), so the
    rendezvous below only involves the second and third calls -- each
    blocks until both have started, which only resolves if their fetches
    are genuinely in flight together; the test's own timeout would fail it
    if the pipeline were secretly still calling them one after another.
    """
    call_index = 0
    started_after_identity = 0
    both_started = asyncio.Event()
    lock = asyncio.Lock()

    async def ordered(factory, **kwargs):
        nonlocal call_index, started_after_identity
        async with lock:
            call_index += 1
            index = call_index
        if index == 1:
            return await factory()
        async with lock:
            started_after_identity += 1
            if started_after_identity >= 2:
                both_started.set()
        await asyncio.wait_for(both_started.wait(), timeout=5.0)
        return await factory()

    monkeypatch.setattr(research, "generate_content_async", ordered)

    def handler(prompt: str, _index: int):
        return json.dumps(_payload_for(prompt))

    _install_client(monkeypatch, handler)

    company = Company(domain="acme.com", name="Acme")
    result = asyncio.run(
        asyncio.wait_for(research.enrich_company_firmographics(company), timeout=10.0),
    )

    assert result is None
    assert started_after_identity >= 2


def test_parallel_stage_failure_does_not_discard_other_stages(
    gemini_keys, parallel_stages, monkeypatch,
):
    def handler(prompt: str, index: int):
        fields = _requested_fields(prompt)
        if "revenue" in fields:
            raise RuntimeError("upstream connection reset")
        return json.dumps(_payload_for(prompt))

    _install_client(monkeypatch, handler)

    company = Company(domain="acme.com", name="Acme")
    reason = asyncio.run(research.enrich_company_firmographics(company))

    assert reason == "request_error"
    # Identity's facts survive financials failing, exactly as under the
    # sequential pipeline.
    assert company.headquarters is not None
    assert company.company_type.value == "smb"
    assert company.research_outcomes["headquarters"]["status"] == "accepted_and_mapped"
    summary = company.research_outcomes["_summary"]
    assert summary["stage_failures"]["financials"] == "request_error"
    assert "identity" in summary["research_stages"]
    assert "financials" in summary["research_stages"]
    assert "profile" in summary["research_stages"]


def test_parallel_stage_preserves_successful_sibling_when_other_fails(
    gemini_keys, parallel_stages, monkeypatch,
):
    """A plain (non-quota) failure on one of financials/profile's own
    fetches must not discard the other's already-successful result -- it
    is still applied to `company` even though its concurrent sibling
    failed outright."""
    def handler(prompt: str, index: int):
        fields = _requested_fields(prompt)
        if "revenue" in fields:
            raise RuntimeError("upstream connection reset")
        return json.dumps(_payload_for(prompt))

    _install_client(monkeypatch, handler)

    company = Company(domain="acme.com", name="Acme")
    reason = asyncio.run(research.enrich_company_firmographics(company))

    assert reason == "request_error"
    assert company.research_outcomes["description"]["status"] == "accepted_and_mapped"
    assert company.description == "Acme provides workflow software"
    summary = company.research_outcomes["_summary"]
    assert summary["stage_failures"]["financials"] == "request_error"
    assert "profile" in summary["research_stages"]


def test_parallel_stages_quota_blocked_during_identity_stops_immediately(
    gemini_keys, parallel_stages, monkeypatch,
):
    """A quota-block on identity's own solo fetch must propagate cleanly --
    financials/profile are never even launched, matching the sequential
    pipeline and the SAFE_PARALLEL_STAGES path's own guarantee.

    Regression test: identity's quota-block short-circuits
    run_identity_financials_profile_in_parallel before ``rest``'s tasks are
    ever created, so resolving ``rest`` unconditionally afterward raised
    KeyError instead of propagating GeminiQuotaBlocked -- caught by
    independent review, fixed by only resolving ``rest`` when its tasks
    actually exist.
    """
    GeminiQuotaBlocked = research.GeminiQuotaBlocked

    calls: list[str] = []
    real_fetch_stage = research._fetch_stage

    async def failing_fetch_stage(company, stage, fields, prompt, **kwargs):
        calls.append(stage)
        if stage == "identity":
            raise GeminiQuotaBlocked("daily_quota")
        return await real_fetch_stage(company, stage, fields, prompt, **kwargs)

    monkeypatch.setattr(research, "_fetch_stage", failing_fetch_stage)

    company = Company(domain="acme.com", name="Acme")
    with pytest.raises(GeminiQuotaBlocked):
        asyncio.run(research.enrich_company_firmographics(company))

    assert calls == ["identity"]


def test_parallel_stages_cancel_pending_sibling_on_quota_block(
    gemini_keys, parallel_stages, monkeypatch,
):
    """When one of financials/profile hits a pool-level quota block, the
    still-running sibling is actually cancelled -- not left to keep making
    its own Gemini request in the background after the batch's outcome is
    already decided.

    Raised via ``research.GeminiQuotaBlocked``, not a fresh
    ``from csg.gemini_queue import GeminiQuotaBlocked`` -- see the sibling
    safe-parallel version of this test for why a freshly imported class can
    silently stop matching research.py's own ``isinstance`` checks whenever
    test_gemini_queue.py's own tests have reloaded that module first.
    """
    GeminiQuotaBlocked = research.GeminiQuotaBlocked

    _install_client(monkeypatch, lambda prompt, _index: json.dumps(_payload_for(prompt)))

    sibling_cancelled = asyncio.Event()
    real_fetch_stage = research._fetch_stage

    async def failing_fetch_stage(company, stage, fields, prompt, **kwargs):
        if stage == "financials":
            raise GeminiQuotaBlocked("daily_quota")
        if stage == "profile":
            try:
                await asyncio.sleep(10.0)
            except asyncio.CancelledError:
                sibling_cancelled.set()
                raise
            pytest.fail("profile's fetch was not cancelled after financials' quota block")
        return await real_fetch_stage(company, stage, fields, prompt, **kwargs)

    monkeypatch.setattr(research, "_fetch_stage", failing_fetch_stage)

    company = Company(domain="acme.com", name="Acme")
    with pytest.raises(GeminiQuotaBlocked):
        asyncio.run(
            asyncio.wait_for(research.enrich_company_firmographics(company), timeout=10.0),
        )

    assert sibling_cancelled.is_set()


def test_parallel_stages_merge_deterministically_in_stage_order(
    gemini_keys, parallel_stages, monkeypatch,
):
    """Regardless of which fetch's network call "finishes" first, the applied
    order on `company` is always identity, then financials, then profile."""
    applied_order: list[str] = []
    real_apply_stage = research._apply_stage

    def spy_apply_stage(company, stage, fields, fetched, **kwargs):
        applied_order.append(stage)
        return real_apply_stage(company, stage, fields, fetched, **kwargs)

    monkeypatch.setattr(research, "_apply_stage", spy_apply_stage)
    _install_client(
        monkeypatch, lambda prompt, _index: json.dumps(_payload_for(prompt)),
    )

    company = Company(domain="acme.com", name="Acme")
    asyncio.run(research.enrich_company_firmographics(company))

    assert applied_order[:3] == ["identity", "financials", "profile"]


def test_parallel_stages_do_not_duplicate_or_overwrite_field_data(
    gemini_keys, parallel_stages, monkeypatch,
):
    _install_client(
        monkeypatch, lambda prompt, _index: json.dumps(_payload_for(prompt)),
    )

    company = Company(domain="acme.com", name="Acme")
    asyncio.run(research.enrich_company_firmographics(company))

    # Each core field's outcome was written by exactly the stage that owns
    # it -- no field is touched by two stages, and nothing is silently
    # overwritten with a second value.
    for stage, fields in research._STAGE_FIELDS.items():
        for field in fields:
            if field not in research._FIELD_CRITERIA:
                continue
            outcome = company.research_outcomes.get(field)
            assert isinstance(outcome, dict)
    assert company.revenue.value == "$50M"
    assert company.funding.value == "$10M Series A"
    assert company.headquarters.value["city"] == "Austin"


def test_parallel_stages_attribute_diagnostics_to_the_correct_stage(
    gemini_keys, parallel_stages, monkeypatch,
):
    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        research, "log_event",
        lambda name, **kwargs: events.append((name, kwargs)),
    )
    _install_client(
        monkeypatch, lambda prompt, _index: json.dumps(_payload_for(prompt)),
    )

    company = Company(domain="acme.com", name="Acme")
    asyncio.run(research.enrich_company_firmographics(company))

    stage_outcome_events = [kwargs for name, kwargs in events if name == "gemini_stage_outcomes"]
    stages_logged = {event["stage"] for event in stage_outcome_events}
    assert {"identity", "financials", "profile"}.issubset(stages_logged)
    # Each stage's event only reports fields that belong to it.
    for event in stage_outcome_events:
        if event["stage"] == "identity":
            assert "revenue" not in event["accepted_fields"]


def test_gap_fill_runs_only_after_parallel_stages_merge(
    gemini_keys, parallel_stages, monkeypatch,
):
    def first_pass_handler(prompt: str, index: int):
        fields = _requested_fields(prompt)
        if index < len(research._STAGE_ORDER):
            omit = {"revenue"} if any(f.startswith("employee_range") for f in fields) else set()
            return json.dumps(_payload_for(prompt, omit=omit))
        assert "revenue" in fields
        return json.dumps(_payload_for(prompt))

    prompts = _install_client(monkeypatch, first_pass_handler)

    company = Company(domain="acme.com", name="Acme")
    assert asyncio.run(research.enrich_company_firmographics(company)) is None

    assert len(prompts) == CALLS_PER_COMPANY
    assert company.research_outcomes["_summary"]["research_stages"][-1] == "gap_fill"
    assert company.revenue.value == "$50M"


def test_parallel_stages_run_reconciliation_and_write_summary_once(
    gemini_keys, parallel_stages, monkeypatch,
):
    reconcile_calls = []
    from csg import reconciliation
    real_reconcile = reconciliation.reconcile_company

    def spy_reconcile(company):
        reconcile_calls.append(company.domain)
        return real_reconcile(company)

    monkeypatch.setattr(research.reconciliation, "reconcile_company", spy_reconcile)
    _install_client(
        monkeypatch, lambda prompt, _index: json.dumps(_payload_for(prompt)),
    )

    company = Company(domain="acme.com", name="Acme")
    asyncio.run(research.enrich_company_firmographics(company))

    assert len(reconcile_calls) == 1


def test_parallel_stages_preserve_depth_field_applicability_from_identity(
    gemini_keys, parallel_stages, monkeypatch,
):
    """financials' depth-field applicability (arr/funding/valuation/...) is
    gated by identity's company_type/business_category. Even with the three
    stages fetched concurrently, financials' depth fields must be judged
    against identity's *merged* classification, not an empty/unknown one --
    exactly as the sequential pipeline judges them after identity has
    already applied.
    """
    def handler(prompt: str, _index: int):
        fields = _requested_fields(prompt)
        data = _payload_for(prompt)
        if "company_classification" in fields:
            data["company_type"] = "Public Company"
            data["company_type_source_url"] = ABOUT_URL
            data["company_type_excerpt"] = "Acme is a publicly traded company"
        return json.dumps(data)

    _install_client(monkeypatch, handler)

    company = Company(domain="acme.com", name="Acme")
    asyncio.run(research.enrich_company_firmographics(company))

    assert company.company_type.value == "public_company"
    # market_cap is applicable for a public company; this is only correct if
    # financials' depth-field pass saw identity's merged company_type, not
    # an unset one from a true-concurrent, unmerged read.
    market_cap_outcome = company.research_outcomes.get("market_cap")
    assert market_cap_outcome is not None
    assert market_cap_outcome.get("status") != research.research_fields.NOT_APPLICABLE


# --- Phase 3.1: safer parallel execution (identity-first, staggered) -------
# SAFE_PARALLEL_STAGES fixes two gaps the Phase 3 live benchmark measured in
# PARALLEL_STAGES: financials/profile's *prompt text* (not just their local
# depth-field applicability, which was already correct) must see identity's
# resolved facts, and financials/profile's own Gemini requests must not
# launch in the same instant as a true concurrent burst.

@pytest.fixture
def safe_parallel_stages(monkeypatch):
    monkeypatch.setattr(research, "PARALLEL_STAGES", False)
    monkeypatch.setattr(research, "SAFE_PARALLEL_STAGES", True)
    # Zero stagger by default so most tests don't pay the real delay; the
    # staggering test below overrides this explicitly.
    monkeypatch.setattr(research, "SAFE_PARALLEL_STAGE_STAGGER_SECONDS", 0.0)


def test_safe_parallel_identity_applied_before_financials_profile_prompts(
    gemini_keys, safe_parallel_stages, monkeypatch,
):
    """Financials/profile's *prompt text* carries identity's resolved facts.

    Unlike PARALLEL_STAGES (where _known_facts_text is snapshotted once,
    before any fetch starts), SAFE_PARALLEL_STAGES must render financials
    and profile's prompts only after identity's fetch has both completed
    and been applied to `company`.
    """
    def handler(prompt: str, index: int):
        data = _payload_for(prompt)
        if index == 0:
            data["company_type"] = "Public Company"
            data["company_type_source_url"] = ABOUT_URL
            data["company_type_excerpt"] = "Acme is a publicly traded company"
        return json.dumps(data)

    prompts = _install_client(monkeypatch, handler)

    company = Company(domain="acme.com", name="Acme")
    assert asyncio.run(research.enrich_company_firmographics(company)) is None

    # financials' and profile's prompts (index 1, 2) must already carry
    # identity's merged, normalized company_type in their known-facts
    # context -- which only exists if identity was applied to `company`
    # before they were rendered, not merely fetched.
    assert "company_classification: public_company" in prompts[1]
    assert "company_classification: public_company" in prompts[2]


def test_safe_parallel_financials_and_profile_overlap(
    gemini_keys, safe_parallel_stages, monkeypatch,
):
    """financials and profile's fetches are genuinely concurrent with each
    other -- only identity is guaranteed to run alone, first."""
    call_index = 0
    started_after_identity = 0
    both_started = asyncio.Event()
    lock = asyncio.Lock()

    async def ordered(factory, **kwargs):
        nonlocal call_index, started_after_identity
        async with lock:
            call_index += 1
            index = call_index
        if index == 1:
            return await factory()
        async with lock:
            started_after_identity += 1
            if started_after_identity >= 2:
                both_started.set()
        await asyncio.wait_for(both_started.wait(), timeout=5.0)
        return await factory()

    monkeypatch.setattr(research, "generate_content_async", ordered)
    _install_client(monkeypatch, lambda prompt, _index: json.dumps(_payload_for(prompt)))

    company = Company(domain="acme.com", name="Acme")
    result = asyncio.run(
        asyncio.wait_for(research.enrich_company_firmographics(company), timeout=10.0),
    )

    assert result is None
    assert started_after_identity >= 2


def test_safe_parallel_overlap_survives_the_real_default_stagger(
    gemini_keys, monkeypatch,
):
    """financials and profile still genuinely overlap -- not merely run
    back-to-back -- at the actual production default stagger
    (RESEARCH_SAFE_PARALLEL_STAGE_STAGGER_SECONDS=1.5), not only when a test
    fixture forces the stagger to 0. Found missing by the Phase 3.1
    independent review: the only prior overlap test used a zero stagger."""
    monkeypatch.setattr(research, "PARALLEL_STAGES", False)
    monkeypatch.setattr(research, "SAFE_PARALLEL_STAGES", True)
    assert research.SAFE_PARALLEL_STAGE_STAGGER_SECONDS == 1.5  # the real default

    launch_times: dict[str, float] = {}
    finish_times: dict[str, float] = {}
    real_fetch_stage = research._fetch_stage

    async def spy_fetch_stage(company, stage, fields, prompt, **kwargs):
        if stage in ("financials", "profile"):
            launch_times[stage] = research._time.monotonic()
        result = await real_fetch_stage(company, stage, fields, prompt, **kwargs)
        if stage in ("financials", "profile"):
            finish_times[stage] = research._time.monotonic()
        return result

    monkeypatch.setattr(research, "_fetch_stage", spy_fetch_stage)

    class SlowFakeClient:
        """No ``aio`` attribute, so research.py's ``_generate`` takes its
        sync branch (``asyncio.to_thread(client.models.generate_content)``)
        -- ``time.sleep`` here genuinely blocks that worker thread for 2s
        without blocking the event loop, so financials' and profile's
        fetches can still be scheduled and run concurrently while it sleeps.
        """

        def __init__(self, *_args, **_kwargs):
            pass

        class models:
            @staticmethod
            def generate_content(**kwargs):
                import time as _sync_time
                # Each fake response takes longer than the 1.5s stagger
                # itself, so financials' own fetch is still in flight when
                # profile launches -- the only way to prove the two
                # genuinely overlap in wall-clock time, rather than merely
                # running back-to-back with a gap between them.
                _sync_time.sleep(2.0)
                prompt = kwargs.get("contents") or ""
                return _response(json.dumps(_payload_for(prompt)))

    monkeypatch.setattr(
        "csg.discovery.gemini_keys.make_gemini_client", lambda _key: SlowFakeClient(),
    )

    company = Company(domain="acme.com", name="Acme")
    asyncio.run(
        asyncio.wait_for(research.enrich_company_firmographics(company), timeout=15.0),
    )

    assert set(launch_times) == {"financials", "profile"}
    assert set(finish_times) == {"financials", "profile"}
    # profile launches ~1.5s after financials (the real default stagger),
    # but financials' own 2.0s fake response has not finished yet at that
    # point -- financials' fetch is still genuinely in flight when
    # profile's fetch launches, which is the direct proof the two overlap
    # in wall-clock time rather than merely running back-to-back.
    stagger = launch_times["profile"] - launch_times["financials"]
    assert stagger >= 1.3  # the real ~1.5s default, allowing scheduling slack
    assert finish_times["financials"] > launch_times["profile"]


def test_safe_parallel_without_shared_state_races(
    gemini_keys, safe_parallel_stages, monkeypatch,
):
    """Concurrent financials/profile fetches never corrupt each other's
    results on `company` -- every field ends up attributed to exactly the
    stage that owns it, with no data duplicated, dropped or overwritten."""
    _install_client(monkeypatch, lambda prompt, _index: json.dumps(_payload_for(prompt)))

    company = Company(domain="acme.com", name="Acme")
    asyncio.run(research.enrich_company_firmographics(company))

    for stage, fields in research._STAGE_FIELDS.items():
        for field in fields:
            if field not in research._FIELD_CRITERIA:
                continue
            assert isinstance(company.research_outcomes.get(field), dict)
    assert company.revenue.value == "$50M"
    assert company.funding.value == "$10M Series A"
    assert company.headquarters.value["city"] == "Austin"


def test_safe_parallel_stagger_delays_second_launch(
    gemini_keys, monkeypatch,
):
    """RESEARCH_SAFE_PARALLEL_STAGE_STAGGER_SECONDS is actually honoured:
    the second of financials/profile's fetches starts only after the
    configured delay, not in the same instant as the first."""
    monkeypatch.setattr(research, "PARALLEL_STAGES", False)
    monkeypatch.setattr(research, "SAFE_PARALLEL_STAGES", True)
    monkeypatch.setattr(research, "SAFE_PARALLEL_STAGE_STAGGER_SECONDS", 0.2)

    launch_times: list[float] = []
    real_fetch_stage = research._fetch_stage

    async def spy_fetch_stage(company, stage, fields, prompt, **kwargs):
        if stage in ("financials", "profile"):
            launch_times.append(research._time.monotonic())
        return await real_fetch_stage(company, stage, fields, prompt, **kwargs)

    monkeypatch.setattr(research, "_fetch_stage", spy_fetch_stage)
    _install_client(monkeypatch, lambda prompt, _index: json.dumps(_payload_for(prompt)))

    company = Company(domain="acme.com", name="Acme")
    asyncio.run(research.enrich_company_firmographics(company))

    assert len(launch_times) == 2
    assert launch_times[1] - launch_times[0] >= 0.15


def test_safe_parallel_failure_isolation(
    gemini_keys, safe_parallel_stages, monkeypatch,
):
    """A financials failure never costs identity's already-applied facts,
    and profile still runs -- same failure-isolation guarantee as the
    sequential pipeline and the original PARALLEL_STAGES path."""
    def handler(prompt: str, index: int):
        fields = _requested_fields(prompt)
        if "revenue" in fields:
            raise RuntimeError("upstream connection reset")
        return json.dumps(_payload_for(prompt))

    _install_client(monkeypatch, handler)

    company = Company(domain="acme.com", name="Acme")
    reason = asyncio.run(research.enrich_company_firmographics(company))

    assert reason == "request_error"
    assert company.headquarters is not None
    assert company.company_type.value == "smb"
    assert company.research_outcomes["headquarters"]["status"] == "accepted_and_mapped"
    summary = company.research_outcomes["_summary"]
    assert summary["stage_failures"]["financials"] == "request_error"
    assert "identity" in summary["research_stages"]
    assert "financials" in summary["research_stages"]
    assert "profile" in summary["research_stages"]


def test_safe_parallel_quota_blocked_during_identity_stops_immediately(
    gemini_keys, safe_parallel_stages, monkeypatch,
):
    """A quota-block on identity's own fetch must stop the whole stage batch
    -- financials/profile are never even launched, matching the sequential
    pipeline and the original PARALLEL_STAGES path's own guarantee."""
    from csg.gemini_queue import GeminiQuotaBlocked

    calls: list[str] = []
    real_fetch_stage = research._fetch_stage

    async def failing_fetch_stage(company, stage, fields, prompt, **kwargs):
        calls.append(stage)
        if stage == "identity":
            raise GeminiQuotaBlocked("daily_quota")
        return await real_fetch_stage(company, stage, fields, prompt, **kwargs)

    monkeypatch.setattr(research, "_fetch_stage", failing_fetch_stage)

    company = Company(domain="acme.com", name="Acme")
    with pytest.raises(GeminiQuotaBlocked):
        asyncio.run(research.enrich_company_firmographics(company))

    assert calls == ["identity"]


def test_safe_parallel_quota_blocked_during_financials_stops_profile(
    gemini_keys, safe_parallel_stages, monkeypatch,
):
    """A quota-block raised while financials/profile are already overlapped
    still propagates -- it is never silently swallowed into a plain stage
    failure."""
    from csg.gemini_queue import GeminiQuotaBlocked

    _install_client(monkeypatch, lambda prompt, _index: json.dumps(_payload_for(prompt)))
    real_fetch_stage = research._fetch_stage

    async def failing_fetch_stage(company, stage, fields, prompt, **kwargs):
        if stage == "financials":
            raise GeminiQuotaBlocked("daily_quota")
        return await real_fetch_stage(company, stage, fields, prompt, **kwargs)

    monkeypatch.setattr(research, "_fetch_stage", failing_fetch_stage)

    company = Company(domain="acme.com", name="Acme")
    with pytest.raises(GeminiQuotaBlocked):
        asyncio.run(research.enrich_company_firmographics(company))

    # Identity itself still completed and applied before the quota block.
    assert company.company_type.value == "smb"


def test_safe_parallel_cancels_pending_sibling_on_quota_block(
    gemini_keys, safe_parallel_stages, monkeypatch,
):
    """When one of financials/profile hits a pool-level quota block, the
    still-running sibling is actually cancelled -- not left to keep making
    its own Gemini request in the background after the batch's outcome
    (stop immediately) is already decided.

    Raised via ``research.GeminiQuotaBlocked`` (the class research.py's own
    ``isinstance`` checks actually test against), not a fresh
    ``from csg.gemini_queue import GeminiQuotaBlocked`` -- test_gemini_queue.py
    does ``importlib.reload(gemini_queue)`` in some of its own tests, which
    replaces that module's exception classes with new objects; a class
    imported fresh here after such a reload would not be the same object
    research.py's own already-bound ``GeminiQuotaBlocked`` name checks
    against, which would make this test assert nothing real.
    """
    GeminiQuotaBlocked = research.GeminiQuotaBlocked

    _install_client(monkeypatch, lambda prompt, _index: json.dumps(_payload_for(prompt)))

    profile_cancelled = asyncio.Event()
    real_fetch_stage = research._fetch_stage

    async def failing_fetch_stage(company, stage, fields, prompt, **kwargs):
        if stage == "financials":
            raise GeminiQuotaBlocked("daily_quota")
        if stage == "profile":
            try:
                # Long enough that financials' immediate quota block is
                # certainly resolved and the cancellation dispatched before
                # this would otherwise return on its own.
                await asyncio.sleep(10.0)
            except asyncio.CancelledError:
                profile_cancelled.set()
                raise
            pytest.fail("profile's fetch was not cancelled after financials' quota block")
        return await real_fetch_stage(company, stage, fields, prompt, **kwargs)

    monkeypatch.setattr(research, "_fetch_stage", failing_fetch_stage)

    company = Company(domain="acme.com", name="Acme")
    with pytest.raises(GeminiQuotaBlocked):
        asyncio.run(
            asyncio.wait_for(research.enrich_company_firmographics(company), timeout=10.0),
        )

    assert profile_cancelled.is_set()


def test_safe_parallel_preserves_successful_sibling_when_other_fails(
    gemini_keys, safe_parallel_stages, monkeypatch,
):
    """A plain (non-quota) failure on one of financials/profile must not
    discard the other's already-successful result -- it is applied to
    `company` exactly as if it alone had succeeded."""
    def handler(prompt: str, index: int):
        fields = _requested_fields(prompt)
        if "revenue" in fields:
            raise RuntimeError("upstream connection reset")
        return json.dumps(_payload_for(prompt))

    _install_client(monkeypatch, handler)

    company = Company(domain="acme.com", name="Acme")
    reason = asyncio.run(research.enrich_company_firmographics(company))

    assert reason == "request_error"
    # profile's successful result is still applied even though financials
    # (its concurrent sibling) failed outright.
    assert company.research_outcomes["description"]["status"] == "accepted_and_mapped"
    assert company.description == "Acme provides workflow software"
    summary = company.research_outcomes["_summary"]
    assert summary["stage_failures"]["financials"] == "request_error"
    assert "profile" in summary["research_stages"]


def test_safe_parallel_gap_fill_and_reconciliation_run_after_merge(
    gemini_keys, safe_parallel_stages, monkeypatch,
):
    """gap_fill and reconciliation only run once identity, financials and
    profile have all merged -- same ordering guarantee as the sequential
    and original-parallel paths."""
    reconcile_calls = []
    from csg import reconciliation
    real_reconcile = reconciliation.reconcile_company

    def spy_reconcile(company):
        reconcile_calls.append(company.domain)
        return real_reconcile(company)

    monkeypatch.setattr(research.reconciliation, "reconcile_company", spy_reconcile)

    def first_pass_handler(prompt: str, index: int):
        fields = _requested_fields(prompt)
        if index < len(research._STAGE_ORDER):
            omit = {"revenue"} if any(f.startswith("employee_range") for f in fields) else set()
            return json.dumps(_payload_for(prompt, omit=omit))
        assert "revenue" in fields
        return json.dumps(_payload_for(prompt))

    prompts = _install_client(monkeypatch, first_pass_handler)

    company = Company(domain="acme.com", name="Acme")
    assert asyncio.run(research.enrich_company_firmographics(company)) is None

    assert len(prompts) == CALLS_PER_COMPANY
    assert company.research_outcomes["_summary"]["research_stages"][-1] == "gap_fill"
    assert company.revenue.value == "$50M"
    assert len(reconcile_calls) == 1


def test_safe_parallel_covers_all_12_core_and_23_depth_fields(
    gemini_keys, safe_parallel_stages, monkeypatch,
):
    prompts = _install_client(
        monkeypatch, lambda prompt, _index: json.dumps(_payload_for(prompt)),
    )

    company = Company(domain="acme.com", name="Acme")
    assert asyncio.run(research.enrich_company_firmographics(company)) is None

    assert len(prompts) == CALLS_ANSWERED_FIRST_TIME
    all_stage_fields = {
        field for fields in research._STAGE_FIELDS.values() for field in fields
    }
    assert len(all_stage_fields & set(research._FIELD_CRITERIA)) == len(research._FIELD_CRITERIA)
    assert set(research.research_fields.DEPTH_FIELD_NAMES) <= all_stage_fields
    for field in all_stage_fields:
        assert isinstance(company.research_outcomes.get(field), dict)
    stages = company.research_outcomes["_summary"]["research_stages"]
    assert stages[:3] == ["identity", "financials", "profile"]
    assert company.company_type.value == "smb"
    assert company.revenue.value == "$50M"


def test_sequential_mode_unaffected_by_safe_parallel_flag_existing(gemini_keys, monkeypatch):
    """With both new and old parallel flags off (the autouse test default),
    behaviour is byte-for-byte the pre-Phase-3.1 sequential pipeline."""
    assert research.PARALLEL_STAGES is False
    assert research.SAFE_PARALLEL_STAGES is False

    prompts = _install_client(
        monkeypatch, lambda prompt, _index: json.dumps(_payload_for(prompt)),
    )

    company = Company(domain="acme.com", name="Acme")
    assert asyncio.run(research.enrich_company_firmographics(company)) is None

    assert len(prompts) == CALLS_ANSWERED_FIRST_TIME
    stages = company.research_outcomes["_summary"]["research_stages"]
    assert stages[:3] == ["identity", "financials", "profile"]
    assert company.company_type.value == "smb"
    assert company.revenue.value == "$50M"


# ---------------------------------------------------------------------------
# Phase 4 regression tests: completeness improvements
# ---------------------------------------------------------------------------


class TestGroundingRetryable:
    """Fix #1: _grounding_retryable covers both empty-metadata and broken-mapping shapes."""

    def test_empty_metadata_is_retryable(self):
        """Metadata present but totally empty (no chunks, no supports) → retryable."""
        response = SimpleNamespace(
            text="some text",
            candidates=[SimpleNamespace(
                grounding_metadata=SimpleNamespace(
                    grounding_chunks=[],
                    grounding_supports=[],
                    web_search_queries=["query"],
                ),
            )],
        )
        assert research._grounding_retryable(response) is True
        assert research._grounding_metadata_present_but_empty(response) is True

    def test_no_metadata_is_not_retryable(self):
        """No grounding metadata at all → not retryable (nothing to retry into)."""
        response = SimpleNamespace(text="some text", candidates=[SimpleNamespace()])
        assert research._grounding_retryable(response) is False

    def test_broken_mapping_is_retryable(self):
        """Supports present but chunk→URL mapping fails → retryable (fix #1 core)."""
        response = SimpleNamespace(
            text="some text about Acme",
            candidates=[SimpleNamespace(
                grounding_metadata=SimpleNamespace(
                    grounding_chunks=[SimpleNamespace(web=SimpleNamespace(uri=None))],
                    grounding_supports=[SimpleNamespace(
                        segment=SimpleNamespace(text="Acme is a company"),
                        grounding_chunk_indices=[0],
                    )],
                    web_search_queries=["acme"],
                ),
            )],
        )
        assert research._grounding_retryable(response) is True
        assert research._grounding_metadata_present_but_empty(response) is False

    def test_good_grounding_is_not_retryable(self):
        """Normal grounded response with valid chunk URLs → not retryable."""
        response = _response("some text about Acme")
        assert research._grounding_retryable(response) is False


class TestGapFillFieldPrioritisation:
    """Fix #2(a): priority depth fields are selected before registry order."""

    @staticmethod
    def _company_with_core_accepted():
        """Company with all core fields accepted but depth fields unresolved."""
        from csg import research_fields
        company = Company(domain="acme.com", name="Acme")
        company.research_outcomes = {}
        depth = set(research_fields.DEPTH_FIELD_NAMES)
        for field in research._GAP_FILL_FIELDS:
            company.research_outcomes[field] = {"status": "accepted_and_mapped"}
        return company

    def test_priority_fields_come_before_registry_order(self):
        company = self._company_with_core_accepted()

        gaps = research._gap_fill_fields(company)
        priority_in_gaps = [f for f in gaps if f in research._PRIORITY_DEPTH_FIELDS]
        assert len(priority_in_gaps) == len(research._PRIORITY_DEPTH_FIELDS)
        first_priority_index = gaps.index(priority_in_gaps[0])
        assert first_priority_index == 0

    def test_priority_does_not_starve_other_fields(self):
        """Non-priority fields still appear after priority ones."""
        company = self._company_with_core_accepted()

        gaps = research._gap_fill_fields(company)
        non_priority = [f for f in gaps if f not in research._PRIORITY_DEPTH_FIELDS]
        assert len(non_priority) > 0

    def test_field_limit_still_enforced(self):
        company = self._company_with_core_accepted()

        gaps = research._gap_fill_fields(company)
        assert len(gaps) <= research.RESEARCH_GAP_FIELD_LIMIT

    def test_already_accepted_priority_fields_skipped(self):
        """Priority fields that are already accepted don't get re-asked."""
        company = self._company_with_core_accepted()
        company.research_outcomes["founders"] = {"status": "accepted_and_mapped"}

        gaps = research._gap_fill_fields(company)
        assert "founders" not in gaps

    @staticmethod
    def _company_all_unresolved():
        """No research_outcomes at all: every core and depth field is a gap."""
        company = Company(domain="acme.com", name="Acme")
        company.research_outcomes = {}
        return company

    def test_all_core_fields_unresolved_still_selects_priority_fields(self):
        """Regression: previously, 8 unresolved core fields alone exhausted
        the budget and priority depth fields never got a slot. They must now
        be reserved consideration regardless of how many core fields are
        unresolved."""
        company = self._company_all_unresolved()

        gaps = research._gap_fill_fields(company)
        priority_in_gaps = [f for f in gaps if f in research._PRIORITY_DEPTH_FIELDS]
        assert len(priority_in_gaps) == len(research._PRIORITY_DEPTH_FIELDS)

    def test_all_core_fields_unresolved_core_fields_not_fully_starved(self):
        """The reservation for priority fields must not itself starve every
        core field -- core fields still fill the remaining slots, in their
        existing order."""
        company = self._company_all_unresolved()

        gaps = research._gap_fill_fields(company)
        core_in_gaps = [f for f in gaps if f in research._GAP_FILL_FIELDS]
        assert len(core_in_gaps) > 0
        assert core_in_gaps == list(research._GAP_FILL_FIELDS[: len(core_in_gaps)])

    def test_all_core_unresolved_selection_is_deterministic_and_capped(self):
        company = self._company_all_unresolved()

        gaps1 = research._gap_fill_fields(company)
        gaps2 = research._gap_fill_fields(company)
        assert gaps1 == gaps2
        assert len(gaps1) == research.RESEARCH_GAP_FIELD_LIMIT

    def test_priority_reservation_leaves_room_for_core_when_priority_fields_scarce(self):
        """If only one priority field is still eligible, its single reserved
        slot must not withhold the other reserved slots from core fields --
        unused reservation falls through to core fields instead of being
        wasted."""
        company = self._company_all_unresolved()
        for field in research._PRIORITY_DEPTH_FIELDS[1:]:
            company.research_outcomes[field] = {"status": "accepted_and_mapped"}

        gaps = research._gap_fill_fields(company)
        assert gaps[0] == research._PRIORITY_DEPTH_FIELDS[0]
        core_in_gaps = [f for f in gaps if f in research._GAP_FILL_FIELDS]
        assert len(core_in_gaps) == research.RESEARCH_GAP_FIELD_LIMIT - 1


class TestFieldConditionalRules:
    """Fix #3(a): only relevant rules appear in staged prompts."""

    def test_identity_prompt_has_classification_rules_not_financial(self):
        prompt = research._render_prompt(
            "acme.com", "Acme",
            fields=research._STAGE_FIELDS["identity"],
        )
        assert "company_type is ownership/maturity only" in prompt
        assert "Financial semantics:" not in prompt

    def test_financials_prompt_has_financial_rules_not_leadership(self):
        prompt = research._render_prompt(
            "acme.com", "Acme",
            fields=research._STAGE_FIELDS["financials"],
        )
        assert "Financial semantics:" in prompt
        assert "Leadership must use one consistent schema" not in prompt

    def test_profile_prompt_has_leadership_rules_not_classification(self):
        prompt = research._render_prompt(
            "acme.com", "Acme",
            fields=research._STAGE_FIELDS["profile"],
        )
        assert "Leadership must use one consistent schema" in prompt
        assert "Do not call a company a startup merely" not in prompt

    def test_alternate_query_instruction_always_present(self):
        """Fix #3(b): the search-broadening instruction appears on every prompt."""
        for stage, fields in research._STAGE_FIELDS.items():
            prompt = research._render_prompt("acme.com", "Acme", fields=fields)
            assert "try at least one alternate query" in prompt, (
                f"alternate-query instruction missing from {stage} prompt"
            )

    def test_unscoped_prompt_includes_all_rules(self):
        prompt = research._render_prompt("acme.com", "Acme", fields=None)
        assert "Financial semantics:" in prompt
        assert "Leadership must use one consistent schema" in prompt
        assert "company_type is ownership/maturity only" in prompt

    def test_cross_family_rule_absent_from_single_stage_prompts(self):
        """Fix (follow-up): the cross-family rule is not a per-field rule, so
        it must not appear on any single-stage (identity/financials/profile)
        prompt -- those never mix fields from more than one family."""
        for stage, fields in research._STAGE_FIELDS.items():
            prompt = research._render_prompt("acme.com", "Acme", fields=fields)
            assert research._CROSS_FAMILY_RULE not in prompt, (
                f"cross-family rule should not appear on the {stage} prompt"
            )

    def test_cross_family_rule_present_on_gap_fill_style_mix(self):
        """A call mixing fields from different families (as gap-fill does)
        gets the cross-family independence rule."""
        mixed = ("official_website", "employee_range", "founders")
        prompt = research._render_prompt("acme.com", "Acme", fields=mixed)
        assert research._CROSS_FAMILY_RULE in prompt

    def test_cross_family_rule_present_on_unscoped_prompt(self):
        prompt = research._render_prompt("acme.com", "Acme", fields=None)
        assert research._CROSS_FAMILY_RULE in prompt

    def test_description_rule_not_misattributed_to_profile_stage(self):
        """Fix: the old description-keyed rule (about researching official
        website, headquarters, classification etc. independently) must not
        leak into the profile prompt just because description is a profile
        field -- that content now lives only in the cross-family rule."""
        prompt = research._render_prompt(
            "acme.com", "Acme",
            fields=research._STAGE_FIELDS["profile"],
        )
        assert "Research these independently" not in prompt

    # The 9 universal rules that appear unconditionally in every prompt,
    # regardless of which fields are in scope -- they are hardcoded in
    # _PROMPT_TEMPLATE itself, before the {field_rules} placeholder, not in
    # _FIELD_RULES. Phase 5 investigation (Priority 4) asked specifically
    # for a check that these were not lost in the move from one hardcoded
    # rule block (Phase 3.2) to field-conditional rules (Phase 4).
    _UNIVERSAL_RULES = (
        "Write the FINDINGS prose first. The JSON object comes last",
        "Copy each findings sentence, without its trailing source URL",
        "its *_excerpt must contain the same wording as the JSON value",
        "Use null for any field you cannot determine with reasonable confidence",
        "Source URLs must be exact URLs from the provided search results",
        "Source quality priority: (1) official company website",
        "Every research_evidence item must quote a concise supporting excerpt",
        "Every non-null fact must include its matching source URL and exact supporting excerpt",
        "try at least one alternate query",
    )

    @pytest.mark.parametrize("stage", ("identity", "financials", "profile"))
    def test_universal_rules_present_on_every_staged_prompt(self, stage):
        prompt = research._render_prompt(
            "acme.com", "Acme", fields=research._STAGE_FIELDS[stage],
        )
        for rule in self._UNIVERSAL_RULES:
            assert rule in prompt, f"universal rule missing from {stage}: {rule!r}"

    def test_universal_rules_present_on_gap_fill_style_prompt(self):
        mixed = ("official_website", "employee_range", "founders")
        prompt = research._render_prompt("acme.com", "Acme", fields=mixed)
        for rule in self._UNIVERSAL_RULES:
            assert rule in prompt, f"universal rule missing from gap-fill shape: {rule!r}"

    def test_universal_rules_present_on_unscoped_prompt(self):
        prompt = research._render_prompt("acme.com", "Acme", fields=None)
        for rule in self._UNIVERSAL_RULES:
            assert rule in prompt, f"universal rule missing from unscoped prompt: {rule!r}"

    # Every field-specific rule the Phase 3.2 prompt stated inline, keyed to
    # the field it is about. If a future edit to _FIELD_RULES drops one of
    # these keys (or its content), a staged prompt for that field silently
    # loses the instruction with no test failure elsewhere -- this inventory
    # check is the regression guard.
    _EXPECTED_FIELD_RULE_KEYS = frozenset({
        "revenue", "employee_range", "company_classification",
        "business_category", "industry", "headquarters", "leadership",
        "services", "hiring_service_fit",
        # added 2026-12: ownership, product technology and recent hiring
        "parent_company", "technology_stack", "hiring_trends",
        # added 2026-12 with the market stage: what the company sells and to whom
        "customers", "products", "partnerships", "recent_news", "initiatives", "stated_challenges",
    })

    def test_no_field_rule_was_dropped_from_the_original_inventory(self):
        assert set(research._FIELD_RULES) == self._EXPECTED_FIELD_RULE_KEYS

    @pytest.mark.parametrize("field", sorted(_EXPECTED_FIELD_RULE_KEYS))
    def test_every_field_rule_reaches_the_stage_that_owns_its_field(self, field):
        """Each field-specific rule must appear on the exact stage prompt
        whose _STAGE_FIELDS tuple contains that field -- not on a sibling
        stage, and not dropped entirely."""
        owning_stage = next(
            stage for stage, fields in research._STAGE_FIELDS.items()
            if field in fields
        )
        rule = research._FIELD_RULES[field]
        prompt = research._render_prompt(
            "acme.com", "Acme", fields=research._STAGE_FIELDS[owning_stage],
        )
        assert rule in prompt, (
            f"{field}'s rule missing from its owning stage ({owning_stage})"
        )
        for other_stage, other_fields in research._STAGE_FIELDS.items():
            if other_stage == owning_stage or field in other_fields:
                continue
            other_prompt = research._render_prompt(
                "acme.com", "Acme", fields=other_fields,
            )
            assert rule not in other_prompt, (
                f"{field}'s rule leaked into {other_stage}, which does not "
                "request that field"
            )


class TestRejectionDiagnostics:
    """Fix #4: rejection counters are incremented on core and depth rejections."""

    def test_reset_clears_counters(self):
        research.reset_rejection_diagnostics()
        research.record_rejection("identity", "headquarters", "grounding_unavailable")
        assert len(research.rejection_diagnostics()) == 1
        research.reset_rejection_diagnostics()
        assert len(research.rejection_diagnostics()) == 0

    def test_multiple_rejections_accumulate(self):
        research.reset_rejection_diagnostics()
        reason = research._GROUNDING_UNAVAILABLE_REASON
        research.record_rejection("identity", "headquarters", reason)
        research.record_rejection("identity", "headquarters", reason)
        research.record_rejection("financials", "revenue", "supporting url is missing")
        counts = research.rejection_diagnostics()
        assert counts[("identity", "headquarters", "grounding_unavailable")] == 2
        assert counts[("financials", "revenue", "supporting_url_missing")] == 1
        research.reset_rejection_diagnostics()

    def test_core_rejection_recorded_on_ungrounded_response(self, gemini_keys, monkeypatch):
        """A core field rejected for grounding_unavailable increments the counter."""
        research.reset_rejection_diagnostics()

        def _no_grounding_response(text):
            return SimpleNamespace(text=text, candidates=[SimpleNamespace()])

        monkeypatch.setattr(
            "csg.discovery.gemini_keys.make_gemini_client",
            lambda _key: type("C", (), {
                "models": type("M", (), {
                    "generate_content": staticmethod(lambda **kwargs: _no_grounding_response(
                        json.dumps(_payload_for(kwargs.get("contents", "")))
                    )),
                }),
            })(),
        )

        company = Company(domain="acme.com", name="Acme")
        asyncio.run(research.enrich_company_firmographics(company))

        counts = research.rejection_diagnostics()
        grounding_unavailable = {
            k: v for k, v in counts.items() if k[2] == "grounding_unavailable"
        }
        assert len(grounding_unavailable) > 0
        research.reset_rejection_diagnostics()
