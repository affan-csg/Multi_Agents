"""Gemini token accounting and cost ESTIMATES, from measured usage metadata.

This module is byte-identical in the Research and Outreach agents (a parity
test in Server/ keeps them in step), so neither agent imports the other. It has
two jobs:

1. ``extract_tokens(meta)`` -- pull the token breakdown out of a Gemini
   ``usage_metadata`` object into a plain, JSON-safe ``TokenCounts``. Every
   field Gemini did not report stays ``None`` (never 0), so "unavailable" is
   never confused with "zero".

2. ``estimate_cost(...)`` -- turn measured token counts into a dollar ESTIMATE
   using a configurable price list (``config/pricing.yaml``). The estimate is
   only as good as the list prices; it is always labelled an estimate upstream.

Token semantics, confirmed from the installed google-genai SDK
(``GenerateContentResponseUsageMetadata`` docstrings), so cost never
double-counts:

* ``prompt_token_count`` INCLUDES ``cached_content_token_count`` -- cached is a
  subset of the prompt, billed at the (cheaper) cached rate.
* ``candidates_token_count`` EXCLUDES ``thoughts_token_count`` -- thinking is a
  separate field, billed at the output rate.
* ``tool_use_prompt_token_count`` is ADDITIVE input (tool results fed back to
  the model), its own term in the total.
* ``total_token_count`` = prompt + candidates + tool_use + thoughts.

So the billed breakdown is:
    input  = (prompt - cached) + tool_use   @ input_per_million
    cached =  cached                         @ cached_input_per_million
    output = (candidates + thoughts)         @ output_per_million

A reply served by Flex PayGo (``traffic_type`` ON_DEMAND_FLEX) has its token cost
multiplied by ``flex_price_multiplier``; searches are not discounted.

Grounding (Google Search) is billed per REQUEST per month with a free tier,
NOT per token; its count comes from ``grounding_request_count`` (read from the
candidate's ``grounding_metadata.web_search_queries``), and the per-call cost is
left out of ``estimate_cost`` -- the dashboard reconciles grounding once a month
against the free allowance. ``tool_use`` tokens and grounding requests are kept
distinct on purpose.

Nothing here raises into a caller: a malformed metadata object or a missing
price list yields ``None`` costs, never an exception.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, asdict
from functools import lru_cache
from pathlib import Path
from typing import Any, Optional


# --- token extraction -------------------------------------------------------

@dataclass(frozen=True)
class TokenCounts:
    """A JSON-safe breakdown of one Gemini call's token usage. Every field is
    ``None`` when the provider did not report it -- never coerced to 0."""

    prompt_tokens: Optional[int] = None          # total input (incl. cached)
    completion_tokens: Optional[int] = None       # candidates, excl. thoughts
    total_tokens: Optional[int] = None
    thinking_tokens: Optional[int] = None         # thoughts_token_count
    cached_tokens: Optional[int] = None           # subset of prompt_tokens
    tool_tokens: Optional[int] = None             # tool_use_prompt_token_count
    grounding_requests: Optional[int] = None      # web_search_queries count

    def as_row(self) -> dict[str, Optional[int]]:
        return asdict(self)


def _int_or_none(value: Any) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _grounding_request_count(response: Any) -> Optional[int]:
    """Number of Google Search grounding requests on a response: the count of
    ``web_search_queries`` across its candidates' ``grounding_metadata``. This
    is NOT in ``usage_metadata`` (that only has tool-use *tokens*), so it is read
    from the candidate. Returns None when there is no grounding metadata at all
    (so "not grounded" and "grounded, 0 queries" stay distinguishable: a grounded
    call with an empty query list returns 0)."""
    candidates = getattr(response, "candidates", None)
    if not candidates:
        return None
    seen_metadata = False
    total = 0
    for cand in candidates:
        gm = getattr(cand, "grounding_metadata", None)
        if gm is None:
            continue
        seen_metadata = True
        queries = getattr(gm, "web_search_queries", None)
        if queries:
            total += len(queries)
    return total if seen_metadata else None


def extract_tokens(meta: Any, response: Any = None) -> TokenCounts:
    """Build a ``TokenCounts`` from a Gemini ``usage_metadata`` object (``meta``)
    and, when given, the full ``response`` (for the grounding-request count).
    Never raises: anything unreadable becomes ``None``."""
    if meta is None and response is None:
        return TokenCounts()
    try:
        grounding = _grounding_request_count(response) if response is not None else None
        if meta is None:
            return TokenCounts(grounding_requests=grounding)
        return TokenCounts(
            prompt_tokens=_int_or_none(getattr(meta, "prompt_token_count", None)),
            completion_tokens=_int_or_none(getattr(meta, "candidates_token_count", None)),
            total_tokens=_int_or_none(getattr(meta, "total_token_count", None)),
            thinking_tokens=_int_or_none(getattr(meta, "thoughts_token_count", None)),
            cached_tokens=_int_or_none(getattr(meta, "cached_content_token_count", None)),
            tool_tokens=_int_or_none(getattr(meta, "tool_use_prompt_token_count", None)),
            grounding_requests=grounding,
        )
    except Exception:
        return TokenCounts()


# --- pricing ----------------------------------------------------------------

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_SOURCE_PRICING_PATH = _PROJECT_ROOT / "config" / "pricing.yaml"
# An installed wheel (the production image) has no project root: pricing.yaml is
# packaged beside this module (pyproject.toml force-include).
_PACKAGED_PRICING_PATH = Path(__file__).resolve().parent / "config" / "pricing.yaml"
_DEFAULT_PRICING_PATH = (
    _SOURCE_PRICING_PATH if _SOURCE_PRICING_PATH.is_file() else _PACKAGED_PRICING_PATH
)


def _pricing_path() -> Path:
    """The pricing file. ``CSG_PRICING_FILE`` overrides it (tests point this at a
    fixture so the real list never drives a test's expected numbers)."""
    override = os.environ.get("CSG_PRICING_FILE")
    return Path(override) if override else _DEFAULT_PRICING_PATH


@lru_cache(maxsize=4)
def _load_pricing_cached(path_str: str, mtime: float) -> dict[str, Any]:
    import yaml

    with open(path_str, "r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    return data if isinstance(data, dict) else {}


def load_pricing() -> dict[str, Any]:
    """Load the price list, cached by path+mtime so an edit is picked up without
    a restart and a missing file degrades to an empty dict (no cost estimates,
    never an error)."""
    path = _pricing_path()
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return {}
    try:
        return _load_pricing_cached(str(path), mtime)
    except Exception:
        return {}


def pricing_version() -> Optional[str]:
    v = load_pricing().get("pricing_version")
    return v if isinstance(v, str) else None


def _model_rates(pricing: dict[str, Any], model: Optional[str]) -> Optional[dict[str, float]]:
    """Pick the rate block for ``model``: exact match, then longest prefix match
    (so a dated/preview suffix falls back to its base model), then the configured
    ``default_model``."""
    models = pricing.get("models")
    if not isinstance(models, dict) or not models:
        return None
    if model:
        if model in models and isinstance(models[model], dict):
            return models[model]
        prefix_hits = sorted(
            (name for name in models if isinstance(name, str) and model.startswith(name)),
            key=len, reverse=True,
        )
        if prefix_hits:
            return models[prefix_hits[0]]
    default = pricing.get("default_model")
    if isinstance(default, str) and isinstance(models.get(default), dict):
        return models[default]
    return None


FLEX_PRICE_MULTIPLIER = 0.5      # Flex PayGo: half the standard token price


def is_flex(traffic_type: Any) -> bool:
    """Whether a response's ``usage_metadata.traffic_type`` says Flex served it. Read from the
    reply, never from a setting: a request served at the standard rate is priced at it."""
    return str(getattr(traffic_type, "value", traffic_type) or "").upper() == "ON_DEMAND_FLEX"


def estimate_cost(tokens: TokenCounts, model: Optional[str],
                  traffic_type: Any = None) -> Optional[float]:
    """Dollar ESTIMATE for one call's TOKEN cost (grounding excluded -- it is a
    monthly, per-request charge reconciled elsewhere). Returns ``None`` when
    there is no price for the model or no token data to price, so the caller can
    store NULL rather than a misleading 0.0.

    Uses the non-double-counting breakdown documented at the top of this module.
    """
    rates = _model_rates(load_pricing(), model)
    if not rates:
        return None
    prompt = tokens.prompt_tokens
    completion = tokens.completion_tokens
    if prompt is None and completion is None and tokens.total_tokens is None:
        return None

    cached = tokens.cached_tokens or 0
    thinking = tokens.thinking_tokens or 0
    tool = tokens.tool_tokens or 0
    # Uncached input: prompt already includes cached, so subtract it; tool-use
    # input is additive. Guard against a negative if a provider ever reports
    # cached > prompt.
    uncached_input = max((prompt or 0) - cached, 0) + tool
    output = (completion or 0) + thinking

    in_rate = float(rates.get("input_per_million", 0.0))
    out_rate = float(rates.get("output_per_million", 0.0))
    cache_rate = float(rates.get("cached_input_per_million", in_rate))

    cost = (
        uncached_input * in_rate / 1_000_000
        + cached * cache_rate / 1_000_000
        + output * out_rate / 1_000_000
    )
    if is_flex(traffic_type):
        cost *= float(load_pricing().get("flex_price_multiplier", FLEX_PRICE_MULTIPLIER))
    return round(cost, 6)


# --- grounding (Google Search) cost -----------------------------------------
#
# Grounding is billed per GROUNDING QUERY, with a free allowance of N queries per
# CALENDAR MONTH (5,000 for Gemini 3, shared across models), not per token and
# not per call. Each query is billed once that month's allowance is spent. The
# allowance is granted per month, so cost must be computed month-by-month:
# ``grounding_cost`` prices ONE month; ``grounding_cost_by_month`` prices a map
# of month -> count and applies the allowance once per month (the right figure
# for any window, including multi-month). Callers that only have a single-month
# window may use ``grounding_cost`` directly.


def grounding_rates() -> Optional[dict[str, float]]:
    """The configured grounding price block ({free_requests_per_month,
    per_thousand_after}) from pricing.yaml, or None when absent."""
    g = load_pricing().get("grounding")
    if not isinstance(g, dict):
        return None
    free = g.get("free_requests_per_month")
    rate = g.get("per_thousand_after")
    if not isinstance(free, (int, float)) or isinstance(free, bool):
        free = 0
    if not isinstance(rate, (int, float)) or isinstance(rate, bool):
        return None
    return {"free_requests_per_month": float(free), "per_thousand_after": float(rate)}


def grounding_cost(total_grounding_requests: Optional[int]) -> Optional[float]:
    """Dollar ESTIMATE for ONE calendar month's grounding queries: billable
    queries (those beyond the free monthly allowance) times the per-1,000 rate.
    Returns None when there is no grounding price or no request count to price,
    so the caller can show nothing rather than a misleading $0.

    This applies the free allowance EXACTLY ONCE, so it is correct only for a
    single calendar month. For a window that spans several months, use
    ``grounding_cost_by_month`` -- the allowance is granted per month, so a
    two-month window frees twice as much as one month."""
    if total_grounding_requests is None:
        return None
    rates = grounding_rates()
    if not rates:
        return None
    billable = max(int(total_grounding_requests) - rates["free_requests_per_month"], 0.0)
    return round(billable / 1000.0 * rates["per_thousand_after"], 6)


def grounding_cost_by_month(requests_by_month: dict[str, int]) -> Optional[float]:
    """Dollar ESTIMATE for grounding across one or more calendar months, applying
    the free monthly allowance SEPARATELY to each month. ``requests_by_month``
    maps a month key (any stable per-month label, e.g. ``"2026-11"``) to that
    month's grounding-request count; the split across agents must already be
    summed per month by the caller so the shared allowance is not double-counted.

    Returns None when there is no grounding price. An empty map is $0.00. This is
    the correct figure for any window: a single month matches ``grounding_cost``;
    a two-month window frees 2x the monthly allowance; a sub-month window still
    frees one month's allowance (the allowance is not pro-rated by Google)."""
    rates = grounding_rates()
    if not rates:
        return None
    free = rates["free_requests_per_month"]
    rate = rates["per_thousand_after"]
    total = 0.0
    for count in requests_by_month.values():
        if not isinstance(count, (int, float)) or isinstance(count, bool):
            continue
        billable = max(int(count) - free, 0.0)
        total += billable / 1000.0 * rate
    return round(total, 6)


def reset_pricing_cache() -> None:
    """Drop the cached price list. For tests that rewrite the fixture in place."""
    _load_pricing_cached.cache_clear()
