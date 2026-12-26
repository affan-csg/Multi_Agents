"""Token extraction and cost-estimate tests for csg.cost.

These pin the non-double-counting billing formula against the confirmed Gemini
usage_metadata semantics (cached is a subset of prompt; thinking is separate from
candidates; tool_use is additive input). A regression in the formula fails here.
"""

from __future__ import annotations

import textwrap
from types import SimpleNamespace

import pytest

from csg import cost


@pytest.fixture
def pricing_file(tmp_path, monkeypatch):
    """Point cost.py at a fixed price list so a real-config edit never moves a
    test's expected numbers. Round rates make the arithmetic checkable by hand."""
    p = tmp_path / "pricing.yaml"
    p.write_text(textwrap.dedent("""
        pricing_version: "test-1"
        default_model: "gemini-3.8-flash"
        models:
          gemini-3.8-flash:
            input_per_million: 1.0
            output_per_million: 10.0
            cached_input_per_million: 0.1
        grounding:
          free_requests_per_month: 5000
          per_thousand_after: 14.0
    """), encoding="utf-8")
    monkeypatch.setenv("CSG_PRICING_FILE", str(p))
    cost.reset_pricing_cache()
    yield p
    cost.reset_pricing_cache()


def _meta(**kw):
    base = dict(prompt_token_count=None, candidates_token_count=None,
                total_token_count=None, thoughts_token_count=None,
                cached_content_token_count=None, tool_use_prompt_token_count=None)
    base.update(kw)
    return SimpleNamespace(**base)


# --- extraction -------------------------------------------------------------

def test_extract_maps_every_field():
    meta = _meta(prompt_token_count=1000, candidates_token_count=200,
                 total_token_count=1260, thoughts_token_count=50,
                 cached_content_token_count=300, tool_use_prompt_token_count=10)
    t = cost.extract_tokens(meta)
    assert t.prompt_tokens == 1000
    assert t.completion_tokens == 200
    assert t.total_tokens == 1260
    assert t.thinking_tokens == 50
    assert t.cached_tokens == 300
    assert t.tool_tokens == 10


def test_missing_fields_are_none_never_zero():
    t = cost.extract_tokens(_meta(prompt_token_count=100))
    assert t.prompt_tokens == 100
    assert t.completion_tokens is None
    assert t.thinking_tokens is None
    assert t.cached_tokens is None


def test_extract_none_meta_is_empty():
    t = cost.extract_tokens(None)
    assert t.prompt_tokens is None and t.total_tokens is None


def test_grounding_request_count_from_candidates():
    resp = SimpleNamespace(candidates=[
        SimpleNamespace(grounding_metadata=SimpleNamespace(web_search_queries=["a", "b"])),
        SimpleNamespace(grounding_metadata=SimpleNamespace(web_search_queries=["c"])),
    ])
    t = cost.extract_tokens(_meta(prompt_token_count=1), resp)
    assert t.grounding_requests == 3


def test_grounding_none_when_no_metadata_but_zero_when_grounded_empty():
    # No grounding metadata at all -> None (not grounded).
    resp_plain = SimpleNamespace(candidates=[SimpleNamespace(grounding_metadata=None)])
    assert cost.extract_tokens(_meta(), resp_plain).grounding_requests is None
    # Grounded but no queries -> 0 (distinguishable from "not grounded").
    resp_empty = SimpleNamespace(candidates=[
        SimpleNamespace(grounding_metadata=SimpleNamespace(web_search_queries=[]))])
    assert cost.extract_tokens(_meta(), resp_empty).grounding_requests == 0


# --- cost formula -----------------------------------------------------------

def test_cost_no_double_counting(pricing_file):
    # prompt=1000 INCLUDES cached=300; tool=10 is additive; thinking=50 adds to output=200.
    # input billed = (1000-300) + 10 = 710 @ 1.0/M = 0.000710
    # cached       = 300 @ 0.1/M                    = 0.000030
    # output       = (200+50)=250 @ 10.0/M          = 0.002500
    # total                                          = 0.003240
    t = cost.TokenCounts(prompt_tokens=1000, completion_tokens=200, total_tokens=1260,
                         thinking_tokens=50, cached_tokens=300, tool_tokens=10)
    assert cost.estimate_cost(t, "gemini-3.8-flash") == pytest.approx(0.003240, abs=1e-9)


def test_cost_thinking_billed_at_output_rate(pricing_file):
    # 100 thinking tokens at output rate 10/M = 0.001; vs 0 if ignored.
    with_thinking = cost.TokenCounts(prompt_tokens=0, completion_tokens=0, thinking_tokens=100)
    assert cost.estimate_cost(with_thinking, "gemini-3.8-flash") == pytest.approx(0.001, abs=1e-9)


def test_cost_all_cached_prompt_is_cheap(pricing_file):
    # Entire prompt cached: nothing at input rate, all at cached rate.
    t = cost.TokenCounts(prompt_tokens=500, cached_tokens=500, completion_tokens=0)
    assert cost.estimate_cost(t, "gemini-3.8-flash") == pytest.approx(500 * 0.1 / 1e6, abs=1e-9)


def test_cost_none_without_price(pricing_file):
    t = cost.TokenCounts(prompt_tokens=100, completion_tokens=10)
    assert cost.estimate_cost(t, "some-unpriced-model") is not None  # falls back to default_model
    # but with no token data at all, cost is None, not 0.0
    assert cost.estimate_cost(cost.TokenCounts(), "gemini-3.8-flash") is None


def test_cost_prefix_fallback(pricing_file):
    t = cost.TokenCounts(prompt_tokens=1_000_000, completion_tokens=0)
    # a preview suffix falls back to the base model's input rate (1.0/M)
    assert cost.estimate_cost(t, "gemini-3.8-flash-preview-0514") == pytest.approx(1.0, abs=1e-9)


def test_cost_none_when_no_pricing_file(monkeypatch, tmp_path):
    monkeypatch.setenv("CSG_PRICING_FILE", str(tmp_path / "does-not-exist.yaml"))
    cost.reset_pricing_cache()
    try:
        t = cost.TokenCounts(prompt_tokens=100, completion_tokens=10)
        assert cost.estimate_cost(t, "gemini-3.8-flash") is None
        assert cost.pricing_version() is None
    finally:
        cost.reset_pricing_cache()


def test_negative_guard_when_cached_exceeds_prompt(pricing_file):
    # Defensive: a bogus cached > prompt must not make uncached input negative.
    t = cost.TokenCounts(prompt_tokens=100, cached_tokens=200, completion_tokens=0)
    c = cost.estimate_cost(t, "gemini-3.8-flash")
    assert c is not None and c >= 0


# --- grounding cost ---------------------------------------------------------

def test_grounding_rates_read_from_pricing(pricing_file):
    r = cost.grounding_rates()
    assert r == {"free_requests_per_month": 5000.0, "per_thousand_after": 14.0}


def test_grounding_cost_applies_free_allowance_once(pricing_file):
    # 12,000 queries, 5,000 free, 7,000 billable at $14/1,000 = $98.00
    assert cost.grounding_cost(12000) == pytest.approx(98.0)


def test_grounding_cost_zero_at_or_below_free(pricing_file):
    assert cost.grounding_cost(5000) == 0.0
    assert cost.grounding_cost(0) == 0.0
    assert cost.grounding_cost(4999) == 0.0


def test_grounding_cost_none_inputs(pricing_file):
    assert cost.grounding_cost(None) is None


def test_grounding_cost_none_without_pricing(monkeypatch, tmp_path):
    monkeypatch.setenv("CSG_PRICING_FILE", str(tmp_path / "missing.yaml"))
    cost.reset_pricing_cache()
    try:
        assert cost.grounding_rates() is None
        assert cost.grounding_cost(99999) is None
    finally:
        cost.reset_pricing_cache()


def test_grounding_cost_by_month_applies_allowance_per_month(pricing_file):
    # Fixture: 5,000 free/month, $14/1,000. Two months, each 8,000 queries ->
    # each month 3,000 billable -> 6,000 billable total -> $84.00.
    cost_val = cost.grounding_cost_by_month({"2026-11": 8000, "2026-12": 8000})
    assert cost_val == pytest.approx(84.0)


def test_grounding_by_month_differs_from_single_window(pricing_file):
    # 16,000 queries in ONE month: (16,000-5,000) = 11,000 billable -> $154.
    # The SAME 16,000 split 8k/8k over two months: 6,000 billable -> $84.
    # This is the whole point of per-month: the two-month split frees 2x.
    one_month = cost.grounding_cost_by_month({"2026-12": 16000})
    two_months = cost.grounding_cost_by_month({"2026-11": 8000, "2026-12": 8000})
    assert one_month == pytest.approx(154.0)
    assert two_months == pytest.approx(84.0)
    assert cost.grounding_cost(16000) == pytest.approx(one_month)  # single-month helper agrees


def test_grounding_by_month_partial_month_still_frees_full_allowance(pricing_file):
    # A sub-month window still gets the whole monthly allowance (not pro-rated).
    assert cost.grounding_cost_by_month({"2026-12": 4000}) == 0.0
    assert cost.grounding_cost_by_month({"2026-12": 5000}) == 0.0
    assert cost.grounding_cost_by_month({"2026-12": 6000}) == pytest.approx(14.0)


def test_grounding_by_month_empty_and_unpriced(pricing_file, monkeypatch, tmp_path):
    assert cost.grounding_cost_by_month({}) == 0.0
    monkeypatch.setenv("CSG_PRICING_FILE", str(tmp_path / "none.yaml"))
    cost.reset_pricing_cache()
    try:
        assert cost.grounding_cost_by_month({"2026-12": 9999}) is None
    finally:
        cost.reset_pricing_cache()


def test_reproduces_actual_vertex_bill(tmp_path, monkeypatch):
    """Regression guard: the CONFIRMED Nov-Dec 2026 Vertex rates must reproduce
    the real two-month bill. Grounding: 85,880 queries billed $1,062.32, which is
    5,000 free PER MONTH x 2 months (Nov + Dec, both fully used) = 10,000 free ->
    75,880 billable @ $14/1,000. Tokens: output 97,808,886 @ $7.50/M + input
    16,263,729 @ $1.50/M + cached 25,659 @ $0.15/M. Uses the confirmed rates with
    the published 5,000/month allowance applied per calendar month."""
    p = tmp_path / "pricing.yaml"
    p.write_text(textwrap.dedent("""
        pricing_version: "vertex-confirmed-test"
        default_model: "gemini-3.8-flash"
        models:
          gemini-3.8-flash:
            input_per_million: 1.5
            output_per_million: 7.5
            cached_input_per_million: 0.15
        grounding:
          free_requests_per_month: 5000
          per_thousand_after: 14.0
    """), encoding="utf-8")
    monkeypatch.setenv("CSG_PRICING_FILE", str(p))
    cost.reset_pricing_cache()
    try:
        # The bill spans two calendar months; both had >=5,000 grounding queries,
        # so each month's 5,000 allowance is fully consumed. Any split summing to
        # 85,880 with both months >= 5,000 reconciles to the bill; use the chart's
        # near-even split as a representative example.
        by_month = {"2026-11": 40000, "2026-12": 45880}
        assert cost.grounding_cost_by_month(by_month) == pytest.approx(1062.32, abs=0.01)
        t = cost.TokenCounts(
            prompt_tokens=16_263_729 + 25_659, completion_tokens=97_808_886,
            cached_tokens=25_659, thinking_tokens=0, tool_tokens=0)
        tokens_cost = cost.estimate_cost(t, "gemini-3.8-flash")
        assert tokens_cost == pytest.approx(757.96, abs=0.01)
    finally:
        cost.reset_pricing_cache()
