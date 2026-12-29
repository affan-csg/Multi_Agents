"""Flex processing: off by default, waited for long enough, and priced from what actually served."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from google.genai import types

from csg import cost, usage_tracker
from csg.discovery import research

MILLION = 1_000_000


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for name in (research.FLEX_SWITCH, research.FLEX_TIMEOUT, "CSG_PRICING_FILE"):
        monkeypatch.delenv(name, raising=False)
    cost.reset_pricing_cache()


def response(traffic):
    meta = types.GenerateContentResponseUsageMetadata(
        prompt_token_count=MILLION, candidates_token_count=MILLION, thoughts_token_count=MILLION,
        traffic_type=traffic)
    return SimpleNamespace(usage_metadata=meta, text="{}", candidates=[], model_version="gemini-3.8-flash")


def recorded(traffic):
    usage = usage_tracker._Usage(provider="gemini", call_kind="enrich_firmographics",
                                        model="gemini-3.8-flash")
    usage.record_response_meta(response(traffic))
    return usage


def test_off_by_default_the_request_is_as_before():
    assert not research.flex_enabled()
    assert research._request_config() == {"temperature": 0.1, "tools": [{"google_search": {}}]}


def test_on_it_changes_only_how_the_request_is_served(monkeypatch):
    before = research._request_config()
    monkeypatch.setenv(research.FLEX_SWITCH, "true")
    config = research._request_config()
    options = config.pop("http_options")
    assert config == before                       # same model input, tools and temperature
    assert options["headers"]["X-Vertex-AI-LLM-Shared-Request-Type"] == "flex"
    assert options["timeout"] > research.flex_timeout_seconds() * 1000
    types.HttpOptions.model_validate(options)


@pytest.mark.parametrize("raw, seconds", [
    ("", 900.0), ("1200", 1200.0), ("99999", 1800.0), ("0", 900.0), ("-5", 900.0), ("soon", 900.0)])
def test_the_wait_is_bounded(monkeypatch, raw, seconds):
    monkeypatch.setenv(research.FLEX_TIMEOUT, raw)
    assert research.flex_timeout_seconds() == seconds


def test_a_flex_reply_costs_half_and_is_marked():
    standard, flex = recorded(types.TrafficType.ON_DEMAND), recorded(types.TrafficType.ON_DEMAND_FLEX)
    assert standard.est_cost_usd == pytest.approx(1.50 + 7.50 * 2)
    assert flex.est_cost_usd == pytest.approx(standard.est_cost_usd / 2)
    assert flex.pricing_version == f"{standard.pricing_version}+flex"
    assert flex.total_tokens == standard.total_tokens      # tokens are recorded as reported


def test_the_switch_alone_never_discounts(monkeypatch):
    monkeypatch.setenv(research.FLEX_SWITCH, "true")
    for traffic in (types.TrafficType.ON_DEMAND, None):
        usage = recorded(traffic)
        assert usage.est_cost_usd == pytest.approx(16.5)
        assert "+flex" not in usage.pricing_version


def test_searches_are_not_discounted():
    assert cost.grounding_cost(6000) == pytest.approx(14.0)


@pytest.mark.parametrize("on, waited", [(False, 300.0), (True, 900.0)])
def test_the_research_call_waits_as_long_as_flex_needs(monkeypatch, on, waited):
    if on:
        monkeypatch.setenv(research.FLEX_SWITCH, "true")
    seen = {}

    async def fake(request, **kwargs):
        seen.update(kwargs)
        raise TimeoutError("stop here")

    monkeypatch.setattr(research, "generate_content_async", fake)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    pool = research.GeminiKeyPool.from_env()
    company = research.Company(domain="example.com", name="Example", status="discovered")
    reply = asyncio.run(research._fetch_stage(
        company, "search", ("description",), "prompt", pool=pool, timeout_seconds=300.0))
    assert reply["failed"] and seen["timeout_seconds"] == waited


def test_deadline_is_the_flex_wait_only_when_flex_is_on(monkeypatch):
    monkeypatch.delenv(research.FLEX_SWITCH, raising=False)
    assert research.flex_deadline(300.0) == 300.0
    monkeypatch.setenv(research.FLEX_SWITCH, "true")
    monkeypatch.delenv(research.FLEX_TIMEOUT, raising=False)
    assert research.flex_deadline(300.0) == research.FLEX_TIMEOUT_DEFAULT
    assert research.flex_deadline(2000.0) == 2000.0


def test_http_limit_is_never_shorter_than_a_longer_stage_allowance(monkeypatch):
    monkeypatch.setenv(research.FLEX_SWITCH, "true")
    monkeypatch.setenv("RESEARCH_ENRICH_TIMEOUT_SECONDS", "1200")
    limit = research._request_config()["http_options"]["timeout"]
    assert limit == int((1200 + research.LATE_RESPONSE_GRACE_SECONDS) * 1000)
